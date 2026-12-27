import json

import pytest
from aiohttp import web

import bridge
from bridge import Watchtower, make_app, to_filament, to_spool

SPOOL = {
    "id": 17,
    "material_type": "PLA",
    "variant": "Matte",
    "color": "Charcoal",
    "color_hex": "#2b2b2f",
    "manufacturer": "Bambu Lab",
    "sku": "A01-K1",
    "initial_weight": 1000.0,
    "remaining_weight": 612.4,
    "percentage_remaining": 61.24,
    "diameter": 1.75,
    "density": 1.24,
    "cost": 19.99,
    "location": "RepRack",
    "status": "available",
    "quantity": 1,
    "rfid": False,
    "qr_token": "k3Fq9xVb",
    "purchase_date": "2026-11-02",
    "notes": "Dry before use",
    "tare_weight": 212.0,
}


def spool(**changes):
    return {**SPOOL, **changes}


class FakeWatchtower:
    def __init__(self):
        self.spools = [
            spool(),
            spool(id=18, remaining_weight=900.0, location="Shelf"),
            spool(id=19, manufacturer="Polymaker", material_type="PETG", variant=None),
            spool(id=20, status="empty", remaining_weight=0.0),
        ]
        self.requests = []
        self.response = None

    async def handle(self, request):
        self.requests.append(request)
        if self.response:
            return self.response()
        return web.json_response({"success": True, "data": {"spools": self.spools}})


@pytest.fixture
def fake():
    return FakeWatchtower()


@pytest.fixture
async def watchtower(fake, aiohttp_server):
    app = web.Application()
    app.router.add_get("/api/public/v1/spools", fake.handle)
    server = await aiohttp_server(app)
    return Watchtower(str(server.make_url("/")), "wt_test")


@pytest.fixture
async def client(watchtower, aiohttp_client):
    return await aiohttp_client(make_app(watchtower, "USD"))


async def get(client, path, status=200):
    response = await client.get(path)
    assert response.status == status, await response.text()
    return await response.json()


# Conversion


def test_spool_fields():
    result = to_spool(SPOOL)
    assert result["id"] == 17
    assert result["remaining_weight"] == 612.4
    assert result["initial_weight"] == 1000
    assert result["used_weight"] == pytest.approx(387.6)
    assert result["spool_weight"] == 212
    assert result["price"] == 19.99
    assert result["location"] == "RepRack"
    assert result["comment"] == "Dry before use"
    assert result["registered"] == "2026-11-02T00:00:00Z"
    assert result["archived"] is False
    # A full kilogram of 1.75 mm PLA is about 335 m.
    assert to_spool(spool(remaining_weight=1000))["remaining_length"] == pytest.approx(335280, 1e-3)


def test_filament_fields():
    result = to_spool(SPOOL)["filament"]
    assert result["material"] == "PLA"
    assert result["name"] == "Matte Charcoal"
    assert result["color_hex"] == "2B2B2F"
    assert result["vendor"]["name"] == "Bambu Lab"
    assert json.loads(result["extra"]["color_name"]) == "Charcoal"
    # HelixScreen falls back to its own temperatures for the material.
    assert "settings_extruder_temp" not in result


def test_fiber_filled_variant_becomes_the_material():
    result = to_filament(spool(variant="CF"))
    assert (result["material"], result["name"]) == ("PLA-CF", "Charcoal")


def test_nulls_everywhere():
    result = to_spool({**dict.fromkeys(SPOOL), "id": 5, "material_type": "PLA", "status": "sealed"})
    assert result["filament"]["name"] == "PLA"
    assert "vendor" not in result["filament"]
    assert "remaining_weight" not in result
    json.dumps(result, allow_nan=False)


def test_ids_are_stable_and_shared():
    one, other = to_filament(SPOOL), to_filament(spool(id=99, remaining_weight=1, notes=None))
    assert one["id"] == other["id"]
    # Pinned: an id that changes between releases would break saved slot links.
    assert one["vendor"]["id"] == bridge.stable_id("vendor", "bambu lab") == 714143783
    assert to_filament(spool(color="Red"))["id"] != one["id"]
    assert to_filament(spool(manufacturer="BAMBU LAB"))["vendor"]["id"] == one["vendor"]["id"]


# Reading


async def test_list_hides_finished_spools(client):
    assert [s["id"] for s in await get(client, "/api/v1/spool?limit=1000")] == [17, 18, 19]
    everything = await get(client, "/api/v1/spool?allow_archived=true")
    assert [s["id"] for s in everything] == [17, 18, 19, 20]


async def test_filters_and_paging(client):
    filament_id = to_filament(SPOOL)["id"]
    found = await get(client, f"/api/v1/spool?filament.id={filament_id}&allow_archived=true")
    assert [s["id"] for s in found] == [17, 18, 20]
    assert [s["id"] for s in await get(client, "/api/v1/spool?location=shelf")] == [18]
    response = await client.get("/api/v1/spool?limit=1&offset=1")
    assert [s["id"] for s in await response.json()] == [18]
    assert response.headers["X-Total-Count"] == "3"
    await get(client, "/api/v1/spool?limit=lots", 422)


async def test_one_spool(client):
    assert (await get(client, "/api/v1/spool/17"))["id"] == 17
    # A finished spool still answers, or Moonraker would drop the active spool.
    assert (await get(client, "/api/v1/spool/20"))["archived"] is True
    await get(client, "/api/v1/spool/999", 404)


async def test_filaments_and_vendors(client):
    filaments = await get(client, "/api/v1/filament?limit=1000")
    vendors = await get(client, "/api/v1/vendor?limit=1000")
    assert len(filaments) == 2
    assert {v["name"] for v in vendors} == {"Bambu Lab", "Polymaker"}
    vendor = vendors[0]
    assert await get(client, f"/api/v1/vendor/{vendor['id']}") == vendor
    mine = await get(client, f"/api/v1/filament?vendor.id={vendor['id']}")
    assert mine == [filaments[0]]
    assert await get(client, f"/api/v1/filament/{filaments[0]['id']}") == filaments[0]


async def test_small_endpoints(client):
    assert await get(client, "/api/v1/health") == {"status": "healthy"}
    assert (await get(client, "/api/v1/info"))["version"] == bridge.SPOOLMAN_VERSION
    assert json.loads((await get(client, "/api/v1/setting/currency"))["value"]) == "USD"
    assert await get(client, "/api/v1/field/filament") == []
    await get(client, "/api/v1/external/filament/search?query=pla", 404)


# Read-only


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("PATCH", "/api/v1/spool/17"),
        ("DELETE", "/api/v1/spool/17"),
        ("POST", "/api/v1/spool"),
        ("POST", "/api/v1/vendor"),
        ("PATCH", "/api/v1/filament/1"),
        ("POST", "/api/v1/field/filament/pressure_advance"),
    ],
)
async def test_changes_are_refused(client, fake, method, path):
    response = await client.request(method, path, json={"remaining_weight": 1})
    assert response.status == 403
    assert response.reason == bridge.READ_ONLY
    assert fake.requests == []


async def test_usage_is_accepted_but_not_forwarded(client, fake):
    response = await client.put("/api/v1/spool/17/use", json={"use_length": 500})
    assert response.status == 200
    assert (await response.json())["remaining_weight"] == 612.4
    assert {r.method for r in fake.requests} == {"GET"}
    assert (await client.put("/api/v1/spool/999/use", json={"use_length": 5})).status == 404


# Talking to Watchtower


async def test_sends_the_key_and_caches(client, fake):
    for _ in range(5):
        await get(client, "/api/v1/spool")
    assert len(fake.requests) == 1
    assert fake.requests[0].headers["Authorization"] == "Bearer wt_test"


async def test_new_spool_is_found_before_the_cache_expires(client, fake, watchtower):
    await get(client, "/api/v1/spool")
    fake.spools.append(spool(id=21))
    watchtower._fetched_at -= 3
    assert (await get(client, "/api/v1/spool/21"))["id"] == 21


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (
            lambda: web.json_response(
                {"success": False, "error": "no", "error_code": "UNAUTHENTICATED"}, status=401
            ),
            "Watchtower answered 401 UNAUTHENTICATED",
        ),
        (lambda: web.Response(status=502, text="<html>"), "Watchtower answered 502"),
        (lambda: web.Response(text="<html>"), "Watchtower sent an unexpected answer"),
        (
            lambda: web.json_response({"success": True, "data": {}}),
            "Watchtower sent an unexpected answer",
        ),
        (
            lambda: web.json_response({"success": True, "data": {"spools": [{"id": None}]}}),
            "Watchtower sent an unexpected answer",
        ),
        (
            lambda: web.Response(status=302, headers={"Location": "http://192.0.2.1/"}),
            "Watchtower redirected the request, check WATCHTOWER_URL",
        ),
    ],
)
async def test_failures_are_never_reported_as_a_missing_spool(client, fake, response, message):
    fake.response = response
    for path in ("/api/v1/spool/17", "/api/v1/spool/999", "/api/v1/spool", "/api/v1/health"):
        answer = await client.get(path)
        assert (answer.status, answer.reason) == (503, message)
    assert (await client.put("/api/v1/spool/17/use", json={"use_length": 5})).status == 503
    assert len(fake.requests) == 1


async def test_recovers_after_a_failure(client, fake, watchtower):
    fake.response = lambda: web.Response(status=503)
    await get(client, "/api/v1/spool", 503)
    fake.response = None
    watchtower._fetched_at -= 60
    assert len(await get(client, "/api/v1/spool")) == 3


async def test_unreachable(aiohttp_client, unused_tcp_port):
    client = await aiohttp_client(make_app(Watchtower(f"http://127.0.0.1:{unused_tcp_port}", "k")))
    response = await client.get("/api/v1/spool/17")
    assert (response.status, response.reason) == (503, "Cannot reach Watchtower")


async def test_websocket_stays_open(client):
    async with client.ws_connect("/api/v1/spool") as socket:
        await socket.ping()
        with pytest.raises(TimeoutError):
            await socket.receive(timeout=0.2)
        assert not socket.closed
