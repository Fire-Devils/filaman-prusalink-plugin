"""Shared fixtures: a fake PrusaLink (httpx.MockTransport) and an in-memory FilaMan DB.

Run with the FilaMan backend on PYTHONPATH (see README).
"""

from __future__ import annotations

import base64
import json
import zlib
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base, Filament, Location, Manufacturer, Printer, Spool, SpoolStatus
from prusalink import slot_locations
from prusalink.driver import Driver

PASSWORD = "SECRET-PRUSALINK-PASSWORD-123"
API_KEY = "SECRET-PRUSALINK-API-KEY-456"


class Seen:
    """Snapshot of a request (the auth flow mutates the original afterwards)."""

    def __init__(self, request: httpx.Request):
        self.url = request.url
        self.method = request.method
        self.headers = httpx.Headers(request.headers)


class FakePrusaLink:
    """Minimal stand-in for the PrusaLink API of a Buddy printer."""

    def __init__(self, mmu: bool = False):
        self.mmu = mmu
        self.state = "IDLE"
        self.job: dict[str, Any] | None = None  # status.job (id, progress)
        self.job_doc: dict[str, Any] | None = None  # GET /api/v1/job body
        self.files: dict[str, bytes] = {}  # GET /usb/... bodies
        self.file_meta: dict[str, dict[str, Any]] = {}  # GET /api/v1/files/usb/... meta
        self.offline = False
        self.digest = False  # demand HTTP Digest (needs PASSWORD)
        self.requests: list[httpx.Request] = []
        self.temp_nozzle = 215.0
        self.temp_bed = 60.0

    # -- helpers used by tests ---------------------------------------------

    def start_job(self, job_id=1, name="part.bgcode", meta=None, progress=0.0, sfn="/usb/PART~1.BGC"):
        self.state = "PRINTING"
        self.job = {"id": job_id, "progress": progress}
        self.job_doc = {
            "id": job_id,
            "state": "PRINTING",
            "progress": progress,
            "file": {
                "name": sfn.rsplit("/", 1)[1],
                "display_name": name,
                "path": sfn.rsplit("/", 1)[0],
                "refs": {"download": sfn},
            },
        }
        if meta is not None:
            self.job_doc["file"]["meta"] = meta

    def progress(self, value: float):
        self.job["progress"] = value
        self.job_doc["progress"] = value

    def end_job(self, state="FINISHED", progress=None):
        self.state = state
        if progress is not None:
            self.progress(progress)
        self.job_doc["state"] = state

    def clear_job(self):
        self.state = "IDLE"
        self.job = None
        self.job_doc = None

    def count(self, path: str) -> int:
        return sum(1 for r in self.requests if r.url.path == path)

    # -- the transport ------------------------------------------------------

    def _authorized(self, request: httpx.Request) -> bool:
        if self.digest:
            return request.headers.get("authorization", "").startswith("Digest ")
        return True

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(Seen(request))
        if self.offline:
            raise httpx.ConnectError("connection refused", request=request)
        if self.digest and not self._authorized(request):
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="Printer API", nonce="abc123", '
                    'qop="auth", algorithm=MD5, opaque="op"'
                },
            )
        path = request.url.path
        if path == "/api/v1/info":
            return httpx.Response(200, json={"mmu": self.mmu, "name": "MK4S", "nozzle_diameter": 0.4})
        if path == "/api/v1/status":
            body: dict[str, Any] = {
                "printer": {
                    "state": self.state,
                    "temp_nozzle": self.temp_nozzle,
                    "target_nozzle": 215.0,
                    "temp_bed": self.temp_bed,
                    "target_bed": 60.0,
                }
            }
            if self.job is not None:
                body["job"] = dict(self.job)
            return httpx.Response(200, json=body)
        if path == "/api/v1/job":
            if self.job_doc is None:
                return httpx.Response(204)
            return httpx.Response(200, json=self.job_doc)
        if path.startswith("/api/v1/files/"):
            meta = self.file_meta.get("/" + path[len("/api/v1/files/"):])
            if meta is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"name": "x", "meta": meta})
        if path in self.files:
            return httpx.Response(200, content=self.files[path])
        return httpx.Response(404, text="nope")


@pytest.fixture
def printer_api():
    return FakePrusaLink()


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    original = slot_locations.async_session_maker
    slot_locations.async_session_maker = sessions
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions() as session:
        manufacturer = Manufacturer(name="Test")
        status = SpoolStatus(key="active", label="Active")
        archived = SpoolStatus(key="archived", label="Archived")
        printer = Printer(name="MK4S", driver_key="prusalink")
        shelf = Location(name="Shelf")
        session.add_all([manufacturer, status, archived, printer, shelf])
        await session.flush()
        filament = Filament(
            manufacturer_id=manufacturer.id, designation="PLA", material_type="PLA", diameter_mm=1.75
        )
        session.add(filament)
        await session.flush()
        spools = [
            Spool(
                filament_id=filament.id,
                status_id=status.id,
                location_id=shelf.id,
                remaining_weight_g=1000.0,
            )
            for _ in range(3)
        ]
        session.add_all(spools)
        await session.commit()

        class Env:
            pass

        env = Env()
        env.sessions = sessions
        env.printer_id = printer.id
        env.shelf_id = shelf.id
        env.spool_ids = [s.id for s in spools]
        env.archived_status_id = archived.id
        yield env
    slot_locations.async_session_maker = original
    await engine.dispose()


@pytest.fixture
def make_driver(printer_api, db):
    """Driver wired to the fake printer and the in-memory DB; returns (driver, events)."""
    created: list[Driver] = []

    def factory(api: FakePrusaLink | None = None, **overrides):
        api = api or printer_api
        events: list[dict] = []
        config = {
            "printer_url": "http://printer.test",
            "username": "maker",
            "password": PASSWORD if api.digest else "",
            "api_key": API_KEY,
            "poll_interval_seconds": 3,
            "request_timeout_seconds": 5,
        }
        config.update(overrides)
        driver = Driver(db.printer_id, config, events.append)
        driver._transport = httpx.MockTransport(api.handle)
        created.append(driver)
        return driver, events

    yield factory


# ---------------------------------------------------------------- bgcode


def _block(block_type, data: bytes, *, compression=0, uncompressed=None, params=b"\x00\x00", crc=True):
    uncompressed = len(data) if uncompressed is None else uncompressed
    header = (
        block_type.to_bytes(2, "little")
        + compression.to_bytes(2, "little")
        + uncompressed.to_bytes(4, "little")
    )
    if compression:
        header += len(data).to_bytes(4, "little")
    payload = header + params + data
    if crc:
        payload += zlib.crc32(payload).to_bytes(4, "little")
    return payload


def hs_encode(items, window_bits=11, lookahead_bits=4) -> bytes:
    """Tiny heatshrink encoder for tests: items are bytes (literal) or (offset, count)."""
    bits: list[int] = []

    def put(value, count):
        for i in range(count - 1, -1, -1):
            bits.append((value >> i) & 1)

    for item in items:
        if isinstance(item, int):
            put(1, 1)
            put(item, 8)
        else:
            offset, count = item
            put(0, 1)
            put(offset - 1, window_bits)
            put(count - 1, lookahead_bits)
    while len(bits) % 8:
        bits.append(0)
    return bytes(
        int("".join(map(str, bits[i : i + 8])), 2) for i in range(0, len(bits), 8)
    )


def hs_literals(data: bytes, **kw) -> bytes:
    return hs_encode(list(data), **kw)


def make_bgcode(
    grams="1.50, 0.00, 3.25",
    *,
    compression=0,
    in_block=4,
    checksum=True,
    thumbnail=True,
    key="filament used [g]",
) -> bytes:
    ini = f"{key}={grams}\nfilament used [mm]=100.0\n".encode()
    if compression == 1:
        body = zlib.compress(ini)
    elif compression == 2:
        body = hs_literals(ini, window_bits=11)
    elif compression == 3:
        body = hs_literals(ini, window_bits=12)
    else:
        body = ini
    out = b"GCDE" + (1).to_bytes(4, "little") + (1 if checksum else 0).to_bytes(2, "little")
    out += _block(3, b"printer_model=MK4S\n", crc=checksum)
    if thumbnail:
        out += _block(5, b"\x89PNG-fake" * 20, params=b"\x00\x00\x10\x00\x10\x00", crc=checksum)
    out += _block(in_block, body, compression=compression, uncompressed=len(ini), crc=checksum)
    out += _block(2, b"layer_height=0.2\n", crc=checksum)
    out += _block(1, b"G1 X1 Y1\n" * 50, crc=checksum)
    return out


def dump(data: Any) -> str:
    return json.dumps(data, default=str)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()
