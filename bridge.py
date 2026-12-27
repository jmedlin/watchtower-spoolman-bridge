"""A read-only Spoolman server backed by the Watchtower public API.

Moonraker, and through it HelixScreen, talks to this service as if it were
Spoolman. Every answer comes from Watchtower's GET /api/public/v1/spools.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import time
import weakref
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import WSCloseCode, web

log = logging.getLogger("bridge")

# HelixScreen writes NFC tag links to Spoolman 0.27.0 and later. This bridge
# cannot store them, so it reports a version from before they existed and
# HelixScreen keeps its tag pairings on the printer instead.
SPOOLMAN_VERSION = "0.22.1"

# Spoolman requires a density. PLA's is used when Watchtower has none.
FALLBACK_DENSITY = 1.24
FALLBACK_DIAMETER = 1.75

ARCHIVED_STATUSES = {"empty", "scrapped"}
READ_ONLY = "Read-only: make this change in Watchtower"


class UpstreamError(Exception):
    """Watchtower gave no usable answer. The message is safe to show a user."""


# Watchtower spool -> Spoolman spool


def stable_id(*parts: Any) -> int:
    """A positive 31-bit id that is the same for the same parts on every run.

    Watchtower has no vendor or filament records, but Spoolman clients expect
    both to have ids.
    """
    digest = hashlib.sha256(json.dumps(parts).encode()).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF or 1


def text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def to_vendor(name: str) -> dict:
    return {"id": stable_id("vendor", name.casefold()), "name": name, "extra": {}}


def to_filament(spool: dict) -> dict:
    material = text(spool.get("material_type"))
    variant = text(spool.get("variant"))
    color = text(spool.get("color"))
    color_hex = text(spool.get("color_hex")).removeprefix("#").upper()
    maker = text(spool.get("manufacturer"))
    density = number(spool.get("density")) or FALLBACK_DENSITY
    diameter = number(spool.get("diameter")) or FALLBACK_DIAMETER
    weight = number(spool.get("initial_weight"))

    # HelixScreen picks temperatures by exact material name, and a fiber-filled
    # filament prints at different ones than its base material.
    if material and variant.upper() in {"CF", "GF"}:
        material, variant = f"{material}-{variant.upper()}", ""

    filament = {
        "id": stable_id(
            "filament",
            *(s.casefold() for s in (maker, material, variant, color, color_hex)),
            density,
            diameter,
            weight,
        ),
        "name": " ".join(filter(None, (variant, color))) or material,
        "material": material,
        "density": density,
        "diameter": diameter,
        "extra": {},
    }
    if maker:
        filament["vendor"] = to_vendor(maker)
    if weight:
        filament["weight"] = weight
    if color_hex:
        filament["color_hex"] = color_hex
    if color and not color.startswith("#"):
        # Spoolman stores every extra field as JSON text.
        filament["extra"]["color_name"] = json.dumps(color)
    if sku := text(spool.get("sku")):
        filament["article_number"] = sku
    return filament


def to_spool(spool: dict) -> dict:
    filament = to_filament(spool)
    remaining = number(spool.get("remaining_weight"))
    initial = number(spool.get("initial_weight"))
    result = {
        "id": spool["id"],
        "filament": filament,
        "archived": spool.get("status") in ARCHIVED_STATUSES,
        "extra": {},
    }
    optional = {
        "initial_weight": initial,
        "spool_weight": number(spool.get("tare_weight")),
        "price": number(spool.get("cost")),
        "location": text(spool.get("location")) or None,
        "comment": text(spool.get("notes")) or None,
    }
    result.update({k: v for k, v in optional.items() if v is not None})
    if purchased := text(spool.get("purchase_date")):
        result["registered"] = f"{purchased}T00:00:00Z"

    # Grams to millimetres of filament.
    area = math.pi * (filament["diameter"] / 2) ** 2
    mm_per_gram = 1000 / (filament["density"] * area)
    if remaining is not None:
        result["remaining_weight"] = remaining
        result["remaining_length"] = remaining * mm_per_gram
    used = max(0.0, initial - remaining) if None not in (initial, remaining) else 0.0
    result["used_weight"] = used
    result["used_length"] = used * mm_per_gram
    return result


# Watchtower client


class Watchtower:
    """Watchtower's spool list, cached so that polling stays under its rate limit."""

    def __init__(self, url: str, api_key: str, *, verify_tls: bool = True, ttl: float = 10):
        self._url = url.rstrip("/") + "/api/public/v1/spools"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._verify_tls = verify_tls
        self._ttl = ttl
        self._lock = asyncio.Lock()
        self._session: aiohttp.ClientSession | None = None
        self._spools: dict[int, dict] = {}
        self._error: UpstreamError | None = None
        self._fetched_at = -math.inf

    async def start(self) -> None:
        self._session = aiohttp.ClientSession(
            headers=self._headers, timeout=aiohttp.ClientTimeout(total=8)
        )

    async def close(self) -> None:
        if self._session:
            await self._session.close()

    async def spools(self, max_age: float | None = None) -> dict[int, dict]:
        """Every spool by id, in Spoolman's shape. Raises UpstreamError."""
        max_age = self._ttl if max_age is None else max_age
        async with self._lock:
            if time.monotonic() - self._fetched_at > max_age:
                await self._refresh()
            if self._error:
                raise self._error
            return self._spools

    async def spool(self, spool_id: int) -> dict | None:
        """One spool, or None when Watchtower does not have it.

        Moonraker drops the active spool when it is told a spool is missing, so
        None is only returned on the word of a recent, successful answer.
        """
        found = (await self.spools()).get(spool_id)
        return found or (await self.spools(max_age=2)).get(spool_id)

    async def _refresh(self) -> None:
        previous = self._error
        try:
            self._spools = {s["id"]: to_spool(s) for s in await self._fetch()}
            self._error = None
        except UpstreamError as err:
            self._error = err
        # Failures are cached too, so an outage does not queue up requests.
        self._fetched_at = time.monotonic()

        if self._error and str(self._error) != str(previous):
            log.warning("%s", self._error)
        elif previous and not self._error:
            log.info("Watchtower is answering again")

    async def _fetch(self) -> list[dict]:
        assert self._session
        try:
            # A redirect is refused so the key only goes to the configured address.
            async with self._session.get(
                self._url, ssl=self._verify_tls, allow_redirects=False
            ) as response:
                status = response.status
                try:
                    body = await response.json(content_type=None)
                except ValueError:
                    body = None
        except aiohttp.ClientSSLError as err:
            raise UpstreamError("Watchtower's TLS certificate was not accepted") from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpstreamError("Cannot reach Watchtower") from err

        if 300 <= status < 400:
            raise UpstreamError("Watchtower redirected the request, check WATCHTOWER_URL")
        if status != 200:
            code = text(body.get("error_code")) if isinstance(body, dict) else ""
            raise UpstreamError(f"Watchtower answered {status} {code}".strip())

        data = body.get("data") if isinstance(body, dict) and body.get("success") else None
        spools = data.get("spools") if isinstance(data, dict) else None
        # An unreadable answer must not pass for an empty inventory.
        if not isinstance(spools, list) or not all(
            isinstance(s, dict) and type(s.get("id")) is int for s in spools
        ):
            raise UpstreamError("Watchtower sent an unexpected answer")
        return spools


# Spoolman HTTP API

WATCHTOWER = web.AppKey("watchtower", Watchtower)
SOCKETS = web.AppKey("sockets", weakref.WeakSet)
CURRENCY = web.AppKey("currency", str)

routes = web.RouteTableDef()


def failure(status: int, message: str) -> web.Response:
    # Moonraker passes on the status line's reason and drops the body, so the
    # reason is the only text that reaches the printer's screen.
    return web.json_response({"message": message}, status=status, reason=message)


@web.middleware
async def errors(request: web.Request, handler) -> web.StreamResponse:
    try:
        return await handler(request)
    except UpstreamError as err:
        return failure(503, str(err))


def unique(items) -> list[dict]:
    return list({item["id"]: item for item in items}.values())


def page(request: web.Request, items: list[dict]) -> web.Response:
    try:
        offset = max(0, int(request.query.get("offset", 0)))
        limit = int(request.query["limit"]) if "limit" in request.query else None
    except ValueError:
        return failure(422, "limit and offset must be whole numbers")
    end = None if limit is None or limit < 0 else offset + limit
    return web.json_response(items[offset:end], headers={"X-Total-Count": str(len(items))})


def matches(request: web.Request, key: str, value: Any) -> bool:
    """Spoolman's filter: a comma-separated list, any of which may match."""
    if key not in request.query:
        return True
    wanted = request.query[key].casefold().split(",")
    return str(value if value is not None else "").casefold() in wanted


async def all_filaments(request: web.Request) -> list[dict]:
    spools = await request.app[WATCHTOWER].spools()
    return unique(s["filament"] for s in spools.values())


async def all_vendors(request: web.Request) -> list[dict]:
    return unique(f["vendor"] for f in await all_filaments(request) if "vendor" in f)


def by_id(request: web.Request, items: list[dict]) -> web.Response:
    wanted = int(request.match_info["id"])
    for item in items:
        if item["id"] == wanted:
            return web.json_response(item)
    return failure(404, "Not Found")


@routes.get("/api/v1/health")
async def health(request: web.Request) -> web.Response:
    # HelixScreen's Connect button checks this, so a bad key fails right there.
    await request.app[WATCHTOWER].spools()
    return web.json_response({"status": "healthy"})


@routes.get("/api/v1/info")
async def info(_request: web.Request) -> web.Response:
    return web.json_response({"version": SPOOLMAN_VERSION, "db_type": "watchtower"})


@routes.get("/api/v1/spool")
async def list_spools(request: web.Request) -> web.StreamResponse:
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return await spool_events(request)
    archived_too = request.query.get("allow_archived", "").lower() in {"true", "1"}
    spools = [
        s
        for s in (await request.app[WATCHTOWER].spools()).values()
        if (archived_too or not s["archived"])
        and matches(request, "filament.id", s["filament"]["id"])
        and matches(request, "filament.material", s["filament"]["material"])
        and matches(request, "filament.vendor.id", s["filament"].get("vendor", {}).get("id"))
        and matches(request, "location", s.get("location"))
    ]
    return page(request, spools)


async def spool_events(request: web.Request) -> web.WebSocketResponse:
    """Moonraker counts Spoolman as connected while this socket is open.

    No events are sent. Moonraker only acts on deletions, and it also notices
    those by itself the next time it reports usage.
    """
    socket = web.WebSocketResponse(heartbeat=30)
    await socket.prepare(request)
    request.app[SOCKETS].add(socket)
    log.info("Moonraker connected from %s", request.remote)
    async for _ in socket:
        pass
    log.info("Moonraker disconnected from %s", request.remote)
    return socket


async def one_spool(request: web.Request) -> web.Response:
    spool = await request.app[WATCHTOWER].spool(int(request.match_info["id"]))
    return web.json_response(spool) if spool else failure(404, "Not Found")


routes.get(r"/api/v1/spool/{id:\d+}")(one_spool)

# Moonraker reports extruded filament here every few seconds. The amount is
# deliberately dropped: Watchtower deducts filament for the prints it tracks, and
# counting it here as well would charge the spool twice. It has to look like a
# success, or Moonraker keeps the amount and sends it again.
routes.put(r"/api/v1/spool/{id:\d+}/use")(one_spool)


@routes.get("/api/v1/filament")
async def list_filaments(request: web.Request) -> web.Response:
    filaments = [
        f
        for f in await all_filaments(request)
        if matches(request, "vendor.id", f.get("vendor", {}).get("id"))
        and matches(request, "material", f["material"])
    ]
    return page(request, filaments)


@routes.get(r"/api/v1/filament/{id:\d+}")
async def one_filament(request: web.Request) -> web.Response:
    return by_id(request, await all_filaments(request))


@routes.get("/api/v1/vendor")
async def list_vendors(request: web.Request) -> web.Response:
    return page(request, await all_vendors(request))


@routes.get(r"/api/v1/vendor/{id:\d+}")
async def one_vendor(request: web.Request) -> web.Response:
    return by_id(request, await all_vendors(request))


@routes.get("/api/v1/field/{entity}")
async def list_fields(_request: web.Request) -> web.Response:
    return web.json_response([])


@routes.get("/api/v1/setting/currency")
async def currency(request: web.Request) -> web.Response:
    # Spoolman stores every setting as JSON text.
    code = request.app[CURRENCY]
    return web.json_response({"value": json.dumps(code), "is_set": bool(code), "type": "string"})


@routes.route("*", "/api/v1/{rest:.*}")
async def anything_else(request: web.Request) -> web.Response:
    if request.method in {"GET", "HEAD"}:
        return failure(404, "Not Found")
    log.info("Refused %s %s", request.method, request.path)
    return failure(403, READ_ONLY)


# Startup


def make_app(watchtower: Watchtower, currency_code: str = "") -> web.Application:
    app = web.Application(middlewares=[errors])
    app[WATCHTOWER] = watchtower
    app[SOCKETS] = weakref.WeakSet()
    app[CURRENCY] = currency_code

    async def on_startup(_app: web.Application) -> None:
        await watchtower.start()

    async def on_shutdown(app: web.Application) -> None:
        for socket in set(app[SOCKETS]):
            await socket.close(code=WSCloseCode.GOING_AWAY, message=b"Bridge stopping")

    async def on_cleanup(_app: web.Application) -> None:
        await watchtower.close()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)
    app.add_routes(routes)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    url = os.environ.get("WATCHTOWER_URL", "").strip()
    api_key = os.environ.get("WATCHTOWER_API_KEY", "").strip()
    if urlsplit(url).scheme not in {"http", "https"} or not urlsplit(url).hostname:
        raise SystemExit("Set WATCHTOWER_URL to Watchtower's address, such as https://192.0.2.10")
    if not api_key:
        raise SystemExit("Set WATCHTOWER_API_KEY to a Watchtower API key with the read scope")
    verify_tls = os.environ.get("WATCHTOWER_VERIFY_TLS", "true").strip().lower() != "false"
    if not verify_tls:
        log.warning("Watchtower's TLS certificate is not being checked")

    watchtower = Watchtower(url, api_key, verify_tls=verify_tls)
    app = make_app(watchtower, os.environ.get("CURRENCY", "").strip().upper())
    port = int(os.environ.get("PORT", "7912"))
    log.info("Serving Watchtower's spools as Spoolman on port %d", port)
    web.run_app(app, port=port, access_log=None, print=None, shutdown_timeout=5)


if __name__ == "__main__":
    main()
