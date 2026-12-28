import logging

import aiohttp
import pytest
from aiohttp import web

from bridge import PRINTERS_FILE, PrinterSync, Watchtower, make_app, read_printers
from test_bridge import FakeWatchtower, spool


class FakeMoonraker:
    def __init__(self):
        self.active = None
        self.db_type = "watchtower"
        self.failure = None
        self.changes = []
        self.requests = []

    def app(self):
        app = web.Application()
        app.router.add_route("*", "/server/spoolman/{what}", self.handle)
        return app

    async def handle(self, request):
        self.requests.append(request)
        if self.failure:
            return web.json_response({"error": {}}, status=self.failure)
        if request.match_info["what"] == "proxy":
            return web.json_response({"result": {"version": "1", "db_type": self.db_type}})
        if request.method == "POST":
            self.active = (await request.json()).get("spool_id")
            self.changes.append(self.active)
        return web.json_response({"result": {"spool_id": self.active}})


class Rig:
    """One printer called Trident, and a way to say what is loaded on it."""

    def __init__(self, fake, moonraker, watchtower, url, session):
        self.fake, self.moonraker, self.watchtower = fake, moonraker, watchtower
        self.url, self.session = url, session
        self.restart()

    def restart(self):
        self.sync = PrinterSync(self.watchtower, {"Trident": self.url})

    async def load(self, *ids, location="Trident"):
        self.fake.spools = [
            spool(id=i, status="in_use", location=location) if i in ids else spool(id=i)
            for i in (17, 18, 19)
        ]
        await self.check()

    async def check(self):
        self.watchtower._fetched_at -= 60
        await self.sync.check(self.session)


@pytest.fixture
async def rig(aiohttp_server):
    fake, moonraker = FakeWatchtower(), FakeMoonraker()
    app = web.Application()
    app.router.add_get("/api/public/v1/spools", fake.handle)
    upstream = await aiohttp_server(app)
    printer = await aiohttp_server(moonraker.app())
    watchtower = Watchtower(str(upstream.make_url("/")), "wt_test")
    await watchtower.start()
    async with aiohttp.ClientSession() as session:
        yield Rig(fake, moonraker, watchtower, str(printer.make_url("")).rstrip("/"), session)
    await watchtower.close()


async def test_load_swap_and_unload(rig):
    await rig.load()
    await rig.load(17)
    await rig.load(18)
    await rig.load()
    assert rig.moonraker.changes == [17, 18, None]


async def test_location_ignores_case_and_spacing(rig):
    await rig.load(17, location="  tRIDENT ")
    assert rig.moonraker.active == 17


async def test_only_loaded_spools_at_this_printer_count(rig):
    await rig.load(17, location="Office RepRack")
    rig.fake.spools = [spool(id=18, status="available", location="Trident")]
    await rig.check()
    assert rig.moonraker.requests == []


async def test_spool_picked_on_the_printer_is_kept(rig):
    await rig.load(17)
    rig.moonraker.active = 19
    await rig.check()
    assert rig.moonraker.active == 19
    # Unloading 17 says nothing about 19.
    await rig.load()
    assert rig.moonraker.active == 19
    # A new assignment does.
    await rig.load(18)
    assert rig.moonraker.active == 18


async def test_restart_fills_a_gap_but_overrides_nothing(rig):
    await rig.load(17)
    rig.moonraker.active = 19
    rig.restart()
    await rig.check()
    assert rig.moonraker.active == 19
    rig.moonraker.active = None
    rig.restart()
    await rig.check()
    assert rig.moonraker.active == 17


async def test_restart_with_nothing_loaded_leaves_the_printer_alone(rig):
    rig.moonraker.active = 19
    await rig.load()
    assert rig.moonraker.requests == []


async def test_change_made_while_the_printer_was_off(rig):
    rig.moonraker.active = 17
    rig.moonraker.failure = 502
    await rig.load(17)
    await rig.load(18)
    assert rig.moonraker.active == 17
    rig.moonraker.failure = None
    await rig.check()
    assert rig.moonraker.active == 18


async def test_two_spools_at_once_change_nothing(rig, caplog):
    await rig.load(17)
    await rig.load(17, 18)
    await rig.check()
    assert rig.moonraker.changes == [17]
    assert caplog.text.count("spools 17, 18 are all loaded there") == 1
    await rig.load(18)
    assert rig.moonraker.changes == [17, 18]


async def test_watchtower_outage_does_not_unload(rig):
    await rig.load(17)
    rig.fake.response = lambda: web.Response(status=503)
    await rig.check()
    assert rig.moonraker.active == 17


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"db_type": "sqlite"}, "uses another Spoolman server"),
        ({"failure": 404}, "has no Spoolman set up"),
        ({"failure": 503}, "is not connected to this bridge"),
        ({"failure": 401}, "answered 401"),
    ],
)
async def test_refusals(rig, caplog, change, message):
    vars(rig.moonraker).update(change)
    await rig.load(17)
    await rig.check()
    assert rig.moonraker.changes == []
    assert caplog.text.count(message) == 1


async def test_unreachable_printer(rig, caplog, unused_tcp_port):
    rig.sync = PrinterSync(rig.watchtower, {"Trident": f"http://127.0.0.1:{unused_tcp_port}"})
    await rig.load(17)
    assert "no usable answer from Moonraker" in caplog.text


async def test_runs_with_the_app_and_keeps_the_key_private(rig, aiohttp_client, caplog):
    caplog.set_level(logging.INFO)
    rig.fake.spools = [spool(status="in_use", location="Trident")]
    watchtower = Watchtower(rig.watchtower._url.split("/api/")[0], "wt_test")
    client = await aiohttp_client(make_app(watchtower, printers={"Trident": rig.url}))
    for _ in range(100):
        if rig.moonraker.active:
            break
        assert (await client.get("/api/v1/health")).status == 200
    assert rig.moonraker.active == 17
    assert all("Authorization" not in r.headers for r in rig.moonraker.requests)
    await client.close()
    assert "Traceback" not in caplog.text


def test_read_printers(tmp_path):
    path = tmp_path / "printers.toml"
    assert read_printers(path) == {}
    path.write_text('[printers]\nTrident = "http://192.0.2.20:7125/"\n"Mini 2" = "http://mini.local:7125"\n')
    assert read_printers(path) == {
        "Trident": "http://192.0.2.20:7125",
        "Mini 2": "http://mini.local:7125",
    }


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ('Trident = "http://a"', r"under a \[printers\] line"),
        ('printers = "http://a"', r"under a \[printers\] line"),
        ('[printers]\nTrident = "192.0.2.20:7125"', "'Trident' needs an address"),
        ("[printers]\nTrident = 7125", "'Trident' needs an address"),
        ('[printers]\n"" = "http://a"', "needs an address"),
        ('[printers]\nA = "http://a"\na = "http://b"', "'a' is listed twice"),
        ("[printers]\nTrident = http://a", "line 2"),
    ],
)
def test_bad_printers_file(tmp_path, content, message):
    path = tmp_path / "printers.toml"
    path.write_text(content)
    with pytest.raises(ValueError, match=message):
        read_printers(path)


def test_unreadable_printers_file(tmp_path):
    with pytest.raises(ValueError, match="cannot be read"):
        read_printers(tmp_path)


def test_example_printers_file():
    example = PRINTERS_FILE.with_name("printers.example.toml")
    assert list(read_printers(example)) == ["Trident", "Voron 0"]
