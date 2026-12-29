"""PrusaLink driver for FilaMan (Prusa MK4/MK4S/MK3.9/XL/Core One, MMU3).

Talks to the local PrusaLink REST API of the printer:

* ``GET /api/v1/info``   once: MMU yes/no, printer name
* ``GET /api/v1/status`` every poll: printer state, job id/progress, temperatures
* ``GET /api/v1/job``    while a job runs: file name, download path, slicer meta

Slots
    One slot per tool (MMU3: five). ``slot_index`` is ``"0-<tool>"`` with the
    tool counted from 0 (ams_id 0, tray_id tool), the same convention the
    OctoPrint and Moonraker drivers use for toolheads; the user sees "Slot 1"
    to "Slot 5". PrusaLink cannot store spool assignments, so they live in
    FilaMan as driver-managed slot locations (see ``slot_locations.py``).

Consumption
    When a print ends the driver books the grams the slicer planned (per tool)
    to the spools in the slots: the full weight for a finished job, weight x
    progress for a stopped / failed / vanished one. The planned weight comes,
    in this order, from PrusaLink's ``file.meta``, the file API, the matching
    pending Slicer-Link job in FilaMan, or the print file itself
    (``gcode_meta.py``). Booking is skipped when the printer is set
    to "FilaMan books the planned weight" (it would be counted twice).

Print jobs
    After booking, the driver reports the end of the print to FilaMan, which
    closes the matching pending Slicer-Link job (FilaMan versions without
    ``print_job_tracking`` are skipped). A print that vanished below 99 % has
    an unknown outcome and leaves the job open.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote, urlparse

import httpx
from sqlalchemy import select

from app.models.print_job import PrintJob
from app.models.printer import Printer
from app.models.spool import Spool
from app.plugins.base import BaseDriver
from app.services.print_job_service import consumption_mode
from app.services.spool_service import SpoolService

try:
    from app.services.print_job_tracking import (
        FinishedPrint,
        close_finished_print,
        normalize_print_name,
        spools_booked_by_filaman,
    )
except ImportError:  # FilaMan without automatic job closing
    FinishedPrint = close_finished_print = spools_booked_by_filaman = None
    normalize_print_name = None

from . import gcode_meta
from .client import PrusaLinkClient, PrusaLinkError, scrub
from .slot_locations import (
    SlotLocationMixin,
    open_session,
    slot_index_for_tool,
    tool_from_slot_index,
)

logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL = 5
MIN_POLL_INTERVAL = 3
MAX_POLL_INTERVAL = 300
DEFAULT_REQUEST_TIMEOUT = 10
MIN_REQUEST_TIMEOUT = 1
MAX_REQUEST_TIMEOUT = 120
MAX_TOOLS = 8  # INDX toolchanger; not detected, set via slot_count
MMU_TOOLS = 5

# Files bigger than this are not downloaded to read the filament weight.
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
# A file download may take this many times the request timeout.
DOWNLOAD_TIMEOUT_FACTOR = 12
# A bgcode file whose metadata is not within this many bytes is abandoned.
MAX_BGCODE_SCAN_BYTES = 4 * 1024 * 1024
# Retries of a booking that failed with an unexpected error.
MAX_BOOKING_ATTEMPTS = 5
# A job counted as complete when it vanished at or above this progress.
VANISHED_COMPLETE_PERCENT = 99.0
# Polls between checks that assigned spools still sit in their slot location.
ASSIGNMENT_CHECK_EVERY = 12
# Weights below this are not booked.
MIN_BOOKING_GRAMS = 0.005

ACTIVE_STATES = {"PRINTING", "PAUSED"}
ENDED_STATES = {"FINISHED", "STOPPED", "ERROR"}
IDLE_STATES = {"IDLE", "READY"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _grams_from_mapping(meta: Any) -> list[float] | None:
    """Grams per tool from a Slicer-Link job's mapping; None if anything is off."""
    mapping = meta.get("mapping") if isinstance(meta, dict) else None
    if not isinstance(mapping, list) or not mapping:
        return None
    grams: dict[int, float] = {}
    for item in mapping:
        if not isinstance(item, dict):
            return None
        index = item.get("index")
        weight = _as_float(item.get("weight_g"))
        if type(index) is not int or not 0 <= index <= 63 or index in grams:
            return None
        if weight is None or weight <= 0:
            return None
        grams[index] = weight
    return [grams.get(tool, 0.0) for tool in range(max(grams) + 1)]


@dataclass
class JobTrack:
    """What the driver knows about the print it is following."""

    job_id: int | None
    file_name: str = ""
    file_path: str = ""
    download_ref: str = ""
    meta: dict[str, Any] | None = None
    info_loaded: bool = False
    progress: float = 0.0
    finalized: bool = False
    attempts: int = 0
    grams: list[float] | None = None
    grams_resolved: bool = False
    booked_tools: set[int] = field(default_factory=set)
    # spool_id -> grams this driver actually booked for the print.
    booked_grams: dict[int, float] = field(default_factory=dict)
    # When this driver instance first saw the print. Part of the booking key:
    # job ids can repeat after a printer reboot, and the same file printed
    # again must still be booked. A driver restart mid-print gets a new value,
    # which is safe because nothing was booked for that print yet.
    started_at: datetime = field(default_factory=_now)

    @property
    def followed_since(self) -> str:
        return self.started_at.strftime("%Y%m%dT%H%M%S")

    @property
    def print_name(self) -> str:
        """File name of the print, empty when the printer never told us."""
        return self.file_name or self.file_path.rsplit("/", 1)[-1]

    def used_fraction(self, completed: bool) -> float:
        return 1.0 if completed else max(0.0, min(1.0, self.progress / 100.0))


class Driver(SlotLocationMixin, BaseDriver):
    driver_key = "prusalink"

    # Tests inject an httpx transport (MockTransport) here.
    _transport: httpx.AsyncBaseTransport | None = None

    def __init__(
        self,
        printer_id: int,
        config: dict[str, Any],
        emitter: Callable[[dict[str, Any]], None],
    ):
        super().__init__(printer_id, config, emitter)
        self._url = str(config.get("printer_url") or "").strip().rstrip("/")
        self._username = str(config.get("username") or "maker").strip() or "maker"
        self._password = str(config.get("password") or "")
        self._api_key = str(config.get("api_key") or "").strip()
        verify = config.get("verify_tls", True)
        self._verify_tls = verify if isinstance(verify, bool) else True
        book = config.get("book_consumption", True)
        self._book_consumption = book if isinstance(book, bool) else True
        self._cfg_slot_count = _clamp_int(config.get("slot_count"), 0, 0, MAX_TOOLS)
        self._poll_interval = _clamp_int(
            config.get("poll_interval_seconds"),
            DEFAULT_POLL_INTERVAL,
            MIN_POLL_INTERVAL,
            MAX_POLL_INTERVAL,
        )
        self._request_timeout = _clamp_int(
            config.get("request_timeout_seconds"),
            DEFAULT_REQUEST_TIMEOUT,
            MIN_REQUEST_TIMEOUT,
            MAX_REQUEST_TIMEOUT,
        )

        self._client: PrusaLinkClient | None = None
        self._printer_name: str | None = None
        # From /api/v1/info
        self._mmu: bool | None = None
        self._device_name: str | None = None
        # Tool count remembered from the persisted slot locations, used until
        # the printer has told us whether it has an MMU.
        self._restored_tool_count: int | None = None

        # tool -> spool id; the truth is kept in FilaMan slot locations.
        self._assignments: dict[int, int] = {}
        self._retired: set[int] = set()
        self._emitted_tools: set[int] = set()
        self._last_signature: tuple | None = None
        self._need_emit = True
        self._last_reported_connected: bool | None = None

        self._connected = False
        self._last_error: str | None = None
        self._last_success_at: str | None = None
        self._consecutive_failures = 0
        self._poll_count = 0

        # Cached for get_display_state().
        self._printer_state: str | None = None
        self._temps: dict[str, float | None] = {}
        self._job_progress: float | None = None
        self._job_remaining: int | None = None
        self._job_name: str = ""

        self._track: JobTrack | None = None
        self._poll_task: asyncio.Task | None = None
        self._poll_lock = asyncio.Lock()
        self._assign_lock = asyncio.Lock()

    # ------------------------------------------------------------ config

    def validate_config(self) -> None:
        parsed = urlparse(self._url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("printer_url must be a valid http(s) URL, e.g. http://192.168.1.50")
        if parsed.username or parsed.password:
            raise ValueError(
                "printer_url must not contain credentials; use the username and password fields"
            )
        if not self._password and not self._api_key:
            raise ValueError(
                "Enter the PrusaLink password (printer: Settings > Network > PrusaLink) "
                "or an API key"
            )

    def _sanitize(self, text: str) -> str:
        if self._client is not None:
            return self._client.sanitize(text)
        for secret in (self._password, self._api_key):
            if secret:
                text = text.replace(secret, "***")
        return text

    def _get_client(self) -> PrusaLinkClient:
        if self._client is None:
            self._client = PrusaLinkClient(
                self._url,
                username=self._username,
                password=self._password,
                api_key=self._api_key,
                verify_tls=self._verify_tls,
                timeout=self._request_timeout,
                transport=self._transport,
            )
        return self._client

    async def _get(self, path: str) -> tuple[int, Any]:
        self.log_debug("out", f"GET {path}", None)
        status, payload = await self._get_client().get_json(path)
        self.log_debug(
            "in", f"GET {path} -> {status}", scrub(payload, (self._password, self._api_key))
        )
        return status, payload

    # -------------------------------------------------------------- slots

    def _tool_count(self) -> int | None:
        if self._cfg_slot_count > 0:
            return self._cfg_slot_count
        if self._mmu is not None:
            return MMU_TOOLS if self._mmu else 1
        return self._restored_tool_count

    def _slot_label(self, tool: int) -> str:
        count = self._tool_count() or 1
        return f"Slot {tool + 1}" if count > 1 else "Tool 1"

    def _build_slots(self) -> list[dict[str, Any]]:
        count = self._tool_count() or 0
        slots: list[dict[str, Any]] = []
        for tool in range(count):
            spool_id = self._assignments.get(tool)
            slots.append(
                {
                    "slot_index": slot_index_for_tool(tool),
                    "slot_name": self._slot_label(tool),
                    "slot_kind": "toolhead",
                    "tray_info_idx": "",
                    "tray_type": "",
                    "tray_color": "",
                    "present": spool_id is not None,
                    "spool_id": spool_id,
                }
            )
        for tool in sorted(self._retired):
            slots.append(
                {
                    "slot_index": slot_index_for_tool(tool),
                    "slot_name": f"Slot {tool + 1}",
                    "slot_kind": "toolhead",
                    "tray_info_idx": "",
                    "tray_type": "",
                    "tray_color": "",
                    "present": False,
                    "spool_id": None,
                    "is_active": False,
                }
            )
        return slots

    def _build_ams_info(self) -> dict[str, Any]:
        # Tools are not AMS units: an empty unit list is the correct snapshot.
        return {
            "ams_count": 0,
            "ams_type": "PrusaLink",
            "slot_count": self._tool_count() or 0,
            "external_spool": False,
            "ams_units": [],
        }

    def _emit_slots_update(self) -> None:
        slots = self._build_slots()
        if not slots:
            return
        self.emit(
            {
                "event_type": "slots_update",
                "slots": slots,
                "ams_info": self._build_ams_info(),
                "active_spool_id": None,
            }
        )

    def _apply_slots(self, force: bool = False) -> None:
        """Emit slots_update when the slots, their spools or the count changed."""
        count = self._tool_count()
        if count is None:
            return
        current = set(range(count))
        self._retired |= self._emitted_tools - current
        self._retired -= current
        self._emitted_tools = current
        signature = (
            count,
            tuple(sorted((t, s) for t, s in self._assignments.items() if t < count)),
            tuple(sorted(self._retired)),
        )
        if force or self._need_emit or signature != self._last_signature:
            self._last_signature = signature
            self._need_emit = False
            self._emit_slots_update()

    # --------------------------------------------------------- connection

    def _emit_connection(self) -> None:
        if self._last_reported_connected == self._connected:
            return
        self._last_reported_connected = self._connected
        self.emit(
            {
                "event_type": "printer_status",
                "connected": self._connected,
                "timestamp": _now_iso(),
            }
        )

    def _mark_ok(self) -> None:
        if not self._connected:
            # Back after an outage: publish the slots again, FilaMan may have
            # missed updates meanwhile.
            self._need_emit = True
        self._connected = True
        self._last_error = None
        self._last_success_at = _now_iso()
        self._consecutive_failures = 0

    def _mark_failed(self, message: str) -> None:
        self._connected = False
        self._last_error = self._sanitize(message)
        self._consecutive_failures += 1
        self._emit_connection()

    # ------------------------------------------------------------- polling

    async def _ensure_info(self) -> None:
        if self._mmu is not None:
            return
        _status, info = await self._get("/api/v1/info")
        if not isinstance(info, dict):
            raise PrusaLinkError("PrusaLink returned an unexpected /api/v1/info answer")
        self._mmu = bool(info.get("mmu"))
        name = info.get("name") or info.get("hostname")
        self._device_name = str(name) if name else None

    async def _poll_once(self) -> None:
        """One poll. Raises PrusaLinkError when the printer cannot be read."""
        await self._ensure_info()
        _status, status = await self._get("/api/v1/status")
        if not isinstance(status, dict) or not isinstance(status.get("printer"), dict):
            raise PrusaLinkError("PrusaLink returned an unexpected /api/v1/status answer")

        printer = status["printer"]
        job = status.get("job") if isinstance(status.get("job"), dict) else {}
        state = str(printer.get("state") or "").upper()
        self._printer_state = state or None
        self._temps = {
            "nozzle": _as_float(printer.get("temp_nozzle")),
            "nozzle_target": _as_float(printer.get("target_nozzle")),
            "bed": _as_float(printer.get("temp_bed")),
            "bed_target": _as_float(printer.get("target_bed")),
        }
        self._job_progress = _as_float(job.get("progress"))
        remaining = _as_float(job.get("time_remaining"))
        self._job_remaining = int(remaining) if remaining is not None else None

        self._mark_ok()
        self._emit_connection()
        self._apply_slots()

        self._poll_count += 1
        if self._poll_count % ASSIGNMENT_CHECK_EVERY == 0:
            await self._drop_stale_assignments()

        await self._follow_job(state, job)

    async def _poll_guarded(self) -> None:
        """A poll that never raises; failures are recorded and logged once."""
        async with self._poll_lock:
            try:
                await self._poll_once()
            except PrusaLinkError as exc:
                message = str(exc)
                first = self._last_error != self._sanitize(message)
                self._mark_failed(message)
                if first:
                    logger.warning("PrusaLink printer %s: %s", self.printer_id, message)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                self._mark_failed(f"Unexpected error: {exc}")
                logger.exception("PrusaLink printer %s: unexpected poll error", self.printer_id)

    def _next_delay(self) -> float:
        """Poll interval, backed off while the printer is unreachable."""
        if self._consecutive_failures <= 1:
            return float(self._poll_interval)
        factor = 2 ** min(self._consecutive_failures - 1, 4)
        return float(min(self._poll_interval * factor, max(self._poll_interval, 60)))

    async def _sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    async def _poll_loop(self) -> None:
        while self._running:
            await self._sleep(self._next_delay())
            if not self._running:
                break
            await self._poll_guarded()

    async def refresh_status(self) -> dict[str, Any]:
        await self._poll_guarded()
        return {
            "connected": self._connected,
            "state": self._printer_state,
            "last_error": self._last_error,
            "last_success_at": self._last_success_at,
        }

    # ---------------------------------------------------------- job tracking

    async def _follow_job(self, state: str, job: dict[str, Any]) -> None:
        """Follow the current print and book its consumption when it ends."""
        job_id = job.get("id") if isinstance(job.get("id"), int) and not isinstance(
            job.get("id"), bool
        ) else None
        progress = _as_float(job.get("progress"))
        track = self._track

        # A different job id means the previous print is over.
        if (
            track is not None
            and job_id is not None
            and track.job_id is not None
            and job_id != track.job_id
        ):
            if not track.finalized:
                completed = track.progress >= VANISHED_COMPLETE_PERCENT
                await self._finish_job(track, completed=completed, outcome_known=completed)
            track = self._track = None

        # A new print on a finished track.
        if track is not None and track.finalized and state in ACTIVE_STATES:
            track = self._track = None

        if track is None:
            if state not in ACTIVE_STATES:
                # Nothing running now; a FINISHED/STOPPED left over from before
                # the driver started is deliberately not booked.
                self._job_name = ""
                return
            track = self._track = JobTrack(job_id=job_id)
            await self._load_job_info(track)
            logger.info(
                "PrusaLink printer %s: following job %s (%s)",
                self.printer_id,
                track.job_id,
                track.file_name or "unknown file",
            )

        if track.job_id is None and job_id is not None:
            track.job_id = job_id
        if progress is not None and (state in ACTIVE_STATES or progress > track.progress):
            track.progress = max(0.0, min(100.0, progress))
        self._job_name = track.file_name

        if state in ACTIVE_STATES:
            if not track.info_loaded:
                await self._load_job_info(track)
                self._job_name = track.file_name
            return

        if state in ENDED_STATES:
            if not track.finalized:
                await self._finish_job(track, completed=state == "FINISHED")
            return

        if state in IDLE_STATES:
            # Back to idle without ever reporting FINISHED/STOPPED to us: the
            # job vanished (e.g. polling gap, or the user confirmed on screen).
            if not track.finalized:
                completed = track.progress >= VANISHED_COMPLETE_PERCENT
                await self._finish_job(track, completed=completed, outcome_known=completed)
            self._track = None
            self._job_name = ""
        # BUSY / ATTENTION: wait, the print may still continue.

    async def _load_job_info(self, track: JobTrack) -> None:
        """Fill the track from GET /api/v1/job (best effort)."""
        try:
            status, payload = await self._get("/api/v1/job")
        except PrusaLinkError as exc:
            logger.debug("PrusaLink printer %s: no job info yet: %s", self.printer_id, exc)
            return
        if status == 204 or not isinstance(payload, dict):
            return
        file_info = payload.get("file") if isinstance(payload.get("file"), dict) else {}
        refs = file_info.get("refs") if isinstance(file_info.get("refs"), dict) else {}
        name = str(file_info.get("display_name") or file_info.get("name") or "")
        path = str(file_info.get("path") or "")
        short = str(file_info.get("name") or "")
        track.file_name = name or track.file_name
        track.download_ref = str(refs.get("download") or "") or track.download_ref
        if path or short:
            track.file_path = f"{path.rstrip('/')}/{short}" if short else path
        if isinstance(file_info.get("meta"), dict) and file_info["meta"]:
            track.meta = file_info["meta"]
        if track.job_id is None and isinstance(payload.get("id"), int):
            track.job_id = payload["id"]
        track.info_loaded = True

    # ------------------------------------------------------- planned weight

    def _file_api_path(self, track: JobTrack) -> str | None:
        base = track.download_ref or track.file_path
        if not base or base.startswith("/api/"):
            return None
        return "/api/v1/files" + quote(base if base.startswith("/") else f"/{base}", safe="/~")

    def _download_path(self, track: JobTrack) -> str | None:
        ref = track.download_ref
        if ref:
            return quote(ref if ref.startswith("/") else f"/{ref}", safe="/~%")
        if track.file_path:
            raw = track.file_path.lstrip("/")
            return "/usb/" + quote(raw[4:] if raw.startswith("usb/") else raw, safe="/~")
        return None

    async def _resolve_grams(self, track: JobTrack) -> list[float] | None:
        """Planned grams per tool: file.meta, file API, Slicer-Link job, then the file."""
        values = gcode_meta.grams_from_meta(track.meta)
        if values is not None:
            return values

        # The job may still be known to the printer (finished, not yet idle).
        if track.meta is None:
            await self._load_job_info(track)
            values = gcode_meta.grams_from_meta(track.meta)
            if values is not None:
                return values

        api_path = self._file_api_path(track)
        if api_path:
            try:
                _status, info = await self._get(api_path)
            except PrusaLinkError as exc:
                logger.debug("PrusaLink printer %s: no file meta: %s", self.printer_id, exc)
            else:
                if isinstance(info, dict):
                    values = gcode_meta.grams_from_meta(info.get("meta"))
                    if values is not None:
                        return values

        values = await self._grams_from_print_job(track)
        if values is not None:
            return values

        return await self._grams_from_file(track)

    async def _grams_from_print_job(self, track: JobTrack) -> list[float] | None:
        """Planned grams of the one pending Slicer-Link job of this print.

        Spares the download of a big file. Matches like ``close_finished_print``;
        list position is the G-code tool number.
        """
        if normalize_print_name is None or not track.print_name:
            return None
        try:
            wanted = normalize_print_name(track.print_name)
            async with open_session() as db:
                pending = await db.execute(
                    select(PrintJob.id, PrintJob.name, PrintJob.meta).where(
                        PrintJob.status == "pending",
                        PrintJob.source == "slicer_link",
                        PrintJob.printer_id == self.printer_id,
                        PrintJob.created_at <= track.started_at.astimezone(timezone.utc),
                    )
                )
                matches = [
                    (job_id, meta)
                    for job_id, name, meta in pending
                    if wanted and normalize_print_name(name) == wanted
                ]
            if len(matches) != 1:
                return None
            job_id, meta = matches[0]
            values = _grams_from_mapping(meta)
        except Exception:  # noqa: BLE001
            logger.exception(
                "PrusaLink printer %s: looking up the print job of '%s' failed",
                self.printer_id,
                track.print_name,
            )
            return None
        if values is not None:
            logger.info(
                "PrusaLink printer %s: using the planned weight of '%s' from print job %s",
                self.printer_id,
                track.print_name,
                job_id,
            )
        return values

    async def _grams_from_file(self, track: JobTrack) -> list[float] | None:
        path = self._download_path(track)
        if path is None:
            logger.warning(
                "PrusaLink printer %s: no file to read the filament weight from", self.printer_id
            )
            return None

        state = {"abandoned": False, "need": 0}
        walk = gcode_meta.BgcodeWalk()

        def enough(buffer: bytearray) -> bool:
            # A bgcode file is decided by its first blocks: stop reading there.
            # Only block headers are walked, and only when the buffer has grown
            # to the length the last walk asked for.
            if len(buffer) < 4 or bytes(buffer[:4]) != gcode_meta.BGCODE_MAGIC:
                return False
            if len(buffer) < state["need"]:
                return False
            try:
                need = gcode_meta.bgcode_needed_length(buffer, walk)
            except gcode_meta.BgcodeTooManyBlocks:
                state["abandoned"] = True
                return True
            except gcode_meta.BgcodeUnsupported:
                return True  # parsed (and reported) after the download
            if need == 0:
                return True
            if need > MAX_BGCODE_SCAN_BYTES or len(buffer) > MAX_BGCODE_SCAN_BYTES:
                state["abandoned"] = True
                return True
            state["need"] = need
            return False

        try:
            data = await self._get_client().download(
                path,
                max_bytes=MAX_DOWNLOAD_BYTES,
                timeout=self._request_timeout * DOWNLOAD_TIMEOUT_FACTOR,
                stop=enough,
            )
        except PrusaLinkError as exc:
            logger.warning(
                "PrusaLink printer %s: could not download %s: %s", self.printer_id, path, exc
            )
            return None
        if state["abandoned"]:
            logger.warning(
                "PrusaLink printer %s: no usable metadata within %d MB or the block limit "
                "of %s, giving up",
                self.printer_id,
                MAX_BGCODE_SCAN_BYTES // (1024 * 1024),
                path,
            )
            return None
        if data is None:
            logger.warning(
                "PrusaLink printer %s: %s is larger than %d MB, not reading it",
                self.printer_id,
                path,
                MAX_DOWNLOAD_BYTES // (1024 * 1024),
            )
            return None
        try:
            # Regex scan / inflate of a big file must not block the event loop.
            values = await asyncio.to_thread(gcode_meta.parse_print_file, data)
        except gcode_meta.BgcodeIncomplete:
            logger.warning(
                "PrusaLink printer %s: %s ended inside its metadata", self.printer_id, path
            )
            return None
        except gcode_meta.BgcodeUnsupported as exc:
            logger.warning(
                "PrusaLink printer %s: cannot read the filament weight of %s (%s)",
                self.printer_id,
                path,
                exc,
            )
            return None
        if values is None:
            logger.warning(
                "PrusaLink printer %s: %s has no 'filament used [g]' value",
                self.printer_id,
                path,
            )
        return values

    # ------------------------------------------------------------ booking

    async def _finish_job(
        self, track: JobTrack, completed: bool, outcome_known: bool = True
    ) -> None:
        """Book the print once; retried a few times when something unexpected fails.

        Afterwards the print job is closed, unless the booking was given up or
        it is unknown how the print ended.
        """
        if track.finalized:
            return
        booked = True
        try:
            await self._book_job(track, completed)
        except Exception:  # noqa: BLE001
            track.attempts += 1
            logger.exception(
                "PrusaLink printer %s: booking job %s failed (attempt %d)",
                self.printer_id,
                track.job_id,
                track.attempts,
            )
            if track.attempts < MAX_BOOKING_ATTEMPTS:
                return
            booked = False
        track.finalized = True
        if booked and outcome_known:
            await self._close_print_job(track, completed)

    async def _close_print_job(self, track: JobTrack, completed: bool) -> None:
        """Let FilaMan close the matching print job; never affects the booking."""
        if close_finished_print is None or not track.print_name:
            return
        try:
            # Own session: the service commits and rolls back by itself.
            async with open_session() as db:
                job_id = await close_finished_print(
                    db,
                    FinishedPrint(
                        printer_id=self.printer_id,
                        file_name=track.print_name,
                        success=completed,
                        fraction=track.used_fraction(completed),
                        started_at=track.started_at,
                        booked=dict(track.booked_grams),
                        source=self.driver_key,
                    ),
                )
        except Exception:  # noqa: BLE001
            logger.exception(
                "PrusaLink printer %s: closing the print job of '%s' failed",
                self.printer_id,
                track.print_name,
            )
            return
        if job_id is not None:
            logger.info(
                "PrusaLink printer %s: closed print job %s for '%s'",
                self.printer_id,
                job_id,
                track.print_name,
            )

    async def _book_job(self, track: JobTrack, completed: bool) -> None:
        if not self._book_consumption:
            return
        label = track.file_name or track.file_path or f"job {track.job_id}"

        async with open_session() as db:
            printer = await db.get(Printer, self.printer_id)
        if consumption_mode(printer) == "filaman":
            logger.info(
                "PrusaLink printer %s: FilaMan books the planned weight of '%s' itself, "
                "not booking it from the driver",
                self.printer_id,
                label,
            )
            return

        if not track.grams_resolved:
            track.grams = await self._resolve_grams(track)
            track.grams_resolved = True
        if track.grams is None:
            logger.warning(
                "PrusaLink printer %s: no filament weight known for '%s', nothing booked",
                self.printer_id,
                label,
            )
            return

        fraction = track.used_fraction(completed)
        count = self._tool_count() or MAX_TOOLS
        per_tool = gcode_meta.assign_tools(track.grams, count)
        file_key = track.file_path or track.download_ref or track.file_name
        # Spools whose job was confirmed by hand during the print are done.
        booked_elsewhere: set[int] = set()
        if spools_booked_by_filaman is not None and track.print_name:
            async with open_session() as db:
                booked_elsewhere = await spools_booked_by_filaman(
                    db, self.printer_id, track.print_name, since=track.started_at
                )
        errors = 0
        for tool, grams in sorted(per_tool.items()):
            if tool in track.booked_tools:
                continue
            amount = grams * fraction
            if amount < MIN_BOOKING_GRAMS:
                track.booked_tools.add(tool)
                continue
            spool_id = self._assignments.get(tool)
            if spool_id is None:
                logger.info(
                    "PrusaLink printer %s: %.2f g of '%s' used on %s, which has no spool "
                    "assigned; not booked",
                    self.printer_id,
                    amount,
                    label,
                    self._slot_label(tool),
                )
                track.booked_tools.add(tool)
                continue
            if spool_id in booked_elsewhere:
                logger.info(
                    "PrusaLink printer %s: spool %s already booked by FilaMan for '%s', "
                    "not booking it again",
                    self.printer_id,
                    spool_id,
                    label,
                )
                track.booked_tools.add(tool)
                continue
            try:
                await self._record(spool_id, amount, track, label, file_key, tool)
            except Exception:  # noqa: BLE001
                errors += 1
                logger.exception(
                    "PrusaLink printer %s: booking %.2f g to spool %s failed",
                    self.printer_id,
                    amount,
                    spool_id,
                )
            else:
                track.booked_tools.add(tool)
        if errors:
            raise RuntimeError(f"{errors} booking(s) failed")

    async def _record(
        self,
        spool_id: int,
        grams: float,
        track: JobTrack,
        label: str,
        file_key: str,
        tool: int,
    ) -> None:
        async with open_session() as db:
            spool = await db.get(Spool, spool_id)
            if spool is None:
                logger.warning(
                    "PrusaLink printer %s: spool %s no longer exists, not booked",
                    self.printer_id,
                    spool_id,
                )
                return
            await SpoolService(db).record_consumption(
                spool,
                grams,
                _now(),
                source="prusalink",
                note=f"PrusaLink: {label}",
                source_event_key=(
                    f"prusalink:{self.printer_id}:{track.job_id}:{track.followed_since}:{file_key}:{tool}"
                ),
            )
        track.booked_grams[spool_id] = track.booked_grams.get(spool_id, 0.0) + grams
        logger.info(
            "PrusaLink printer %s: booked %.2f g of '%s' to spool %s (%s)",
            self.printer_id,
            grams,
            label,
            spool_id,
            self._slot_label(tool),
        )

    # ------------------------------------------------------------ actions

    def _tool_from_ids(self, ams_id: Any, tray_id: Any) -> int:
        for value in (ams_id, tray_id):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("ams_id and tray_id must be integers")
        if ams_id != 0:
            raise ValueError(f"Unknown slot '{ams_id}-{tray_id}': tools use ams_id 0")
        limit = self._tool_count() or MAX_TOOLS
        if not 0 <= tray_id < limit:
            raise ValueError(f"Unknown slot '{ams_id}-{tray_id}': this printer has {limit} slot(s)")
        return tray_id

    async def send_filament_to_tray(
        self,
        ams_id: int,
        tray_id: int,
        filament_data: dict | None = None,
        spool_id: int | None = None,
        **_ignored: Any,
    ) -> None:
        """Assign ``spool_id`` to tool ``tray_id`` (kept as a FilaMan slot location)."""
        if spool_id is None and isinstance(filament_data, dict):
            spool_id = filament_data.get("id")
        if isinstance(spool_id, bool) or not isinstance(spool_id, int) or spool_id <= 0:
            raise ValueError("spool_id must be a positive integer (use clear_tray to unassign)")
        tool = self._tool_from_ids(ams_id, tray_id)

        if self._printer_name is None:
            await self._load_printer_name()
        async with self._assign_lock:
            for other, assigned in list(self._assignments.items()):
                if assigned == spool_id and other != tool:
                    # One spool can only sit in one slot.
                    await self._restore_spool_location(spool_id, other)
                    self._assignments.pop(other, None)
            previous = self._assignments.get(tool)
            if previous is not None and previous != spool_id:
                await self._restore_spool_location(previous, tool)
                self._assignments.pop(tool, None)
            await self._cache_original_location(spool_id)
            if not await self._move_spool_to_slot_location(spool_id, tool):
                raise RuntimeError(
                    f"Could not assign spool {spool_id} to {self._slot_label(tool)} "
                    "(spool not found or database error, see the log)"
                )
            self._assignments[tool] = spool_id
            self._apply_slots()

    async def clear_tray(self, ams_id: int, tray_id: int, **_ignored: Any) -> None:
        """Remove the spool from tool ``tray_id`` and send it back to its old location."""
        tool = self._tool_from_ids(ams_id, tray_id)
        async with self._assign_lock:
            spool_id = self._assignments.pop(tool, None)
            if spool_id is not None:
                await self._restore_spool_location(spool_id, tool)
            self._apply_slots()

    async def _drop_stale_assignments(self) -> None:
        """Forget spools that were moved out of their slot location in FilaMan."""
        async with self._assign_lock:
            for tool, spool_id in list(self._assignments.items()):
                if not await self._assignment_still_valid(spool_id, tool):
                    logger.info(
                        "PrusaLink printer %s: spool %s left %s in FilaMan, assignment removed",
                        self.printer_id,
                        spool_id,
                        self._slot_label(tool),
                    )
                    self._assignments.pop(tool, None)
            self._apply_slots()

    # --------------------------------------------------------- lifecycle

    async def start(self) -> None:
        self.validate_config()
        self._running = True
        self._need_emit = True
        self._last_signature = None
        self._last_reported_connected = None
        self._track = None
        self._consecutive_failures = 0

        await self._load_printer_name()
        restored = await self._restore_assignments_from_locations()
        async with self._assign_lock:
            self._assignments = restored
        if restored:
            self._restored_tool_count = min(MAX_TOOLS, max(restored) + 1)
            logger.info(
                "PrusaLink printer %s: restored %d slot assignment(s) from FilaMan",
                self.printer_id,
                len(restored),
            )

        await self._poll_guarded()
        # Publish what is known even when the printer is offline, otherwise
        # FilaMan would blank the persisted assignments.
        self._apply_slots()
        self._poll_task = asyncio.create_task(self._poll_loop())
        logger.info("PrusaLink driver started for printer %s (%s)", self.printer_id, self._url)

    async def stop(self) -> None:
        self._running = False
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
        self._poll_task = None
        self._connected = False
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None

    async def reconnect(self) -> None:
        await self.stop()
        await self.start()

    # ------------------------------------------------------------ status

    async def get_display_state(self) -> dict[str, Any] | None:
        """Cached values only; called on every Display API poll."""
        state: dict[str, Any] = {
            "connected": self._connected,
            "state": self._printer_state or "unknown",
            "temperatures": {
                key: value for key, value in self._temps.items() if value is not None
            },
        }
        if self._printer_state in ACTIVE_STATES or self._track is not None:
            job: dict[str, Any] = {"name": self._job_name}
            if self._job_progress is not None:
                job["progress"] = max(0, min(100, int(round(self._job_progress))))
            if self._job_remaining is not None:
                job["remaining_seconds"] = self._job_remaining
            state["job"] = job
        return state

    def health(self) -> dict[str, Any]:
        track = self._track
        return {
            "driver_key": self.driver_key,
            "printer_id": self.printer_id,
            "running": self._running,
            "connected": self._connected,
            "printer_url": self._sanitize(self._url),
            "printer_name": self._device_name,
            "mmu": self._mmu,
            "printer_state": self._printer_state,
            "last_error": self._last_error,
            "last_success_at": self._last_success_at,
            "book_consumption": self._book_consumption,
            "job": (
                {
                    "id": track.job_id,
                    "file": track.file_name,
                    "progress": track.progress,
                    "finalized": track.finalized,
                }
                if track is not None
                else None
            ),
            "slot_count": self._tool_count() or 0,
            "slots": self._build_slots(),
            "ams_info": self._build_ams_info(),
        }


# Re-exported for tests and tooling.
__all__ = ["Driver", "JobTrack", "PrusaLinkError", "tool_from_slot_index"]
