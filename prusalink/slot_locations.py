"""Spool assignments of a PrusaLink printer, kept in FilaMan as locations.

PrusaLink cannot store which spool sits in which tool, so the driver keeps it
in FilaMan itself (the same pattern the Moonraker driver uses):

* every assigned tool owns a driver-managed Location
  ``prusalink_<printer id>_0-<tool>`` (custom_fields.managed_by ends in
  ``_plugin``, which FilaMan honours as "owned by a driver");
* the assigned spool is moved into that location while it is loaded;
* the location the spool came from is remembered in a SpoolPrinterParam and
  used again when the spool is removed;
* after a restart the assignment is read back from the spools that sit in the
  slot locations.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_maker
from app.models.location import Location
from app.models.printer import Printer
from app.models.printer_params import SpoolPrinterParam
from app.models.spool import Spool, SpoolStatus
from app.services.spool_service import SpoolService

logger = logging.getLogger(__name__)

SLOT_LOCATION_OWNER = "prusalink_plugin"
ORIGINAL_LOCATION_PARAM_KEY = "prusalink_original_location_id"
NONE_LOCATION_SENTINEL = "__none__"


def open_session() -> AsyncSession:
    """The only place that touches ``async_session_maker`` (tests patch it)."""
    return async_session_maker()


def slot_index_for_tool(tool: int) -> str:
    return f"0-{tool}"


def tool_from_slot_index(slot_index: Any) -> int | None:
    match = re.fullmatch(r"0-(\d+)", str(slot_index or ""))
    return int(match.group(1)) if match else None


class SlotLocationMixin:
    """Needs ``printer_id``, ``driver_key`` and ``_printer_name`` on the driver."""

    printer_id: int
    driver_key: str
    _printer_name: str | None

    # ------------------------------------------------------------ naming

    def _slot_location_prefix(self) -> str:
        return f"prusalink_{self.printer_id}_"

    def _slot_location_identifier(self, slot_index: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", slot_index).strip("_") or "slot"
        return f"{self._slot_location_prefix()}{safe}"[:100]

    def _slot_location_name(self, tool: int) -> str:
        printer_name = self._printer_name or f"Printer {self.printer_id}"
        return f"{printer_name} - {self._slot_label(tool)}"

    def _slot_label(self, tool: int) -> str:  # overridden by the driver
        return f"Slot {tool + 1}"

    def _owns_slot_location(self, location: Location | None, slot_index: str | None = None) -> bool:
        """True for a location this driver created for this printer (that slot)."""
        if location is None:
            return False
        fields = location.custom_fields
        if (
            not isinstance(fields, dict)
            or fields.get("managed_by") != SLOT_LOCATION_OWNER
            or type(fields.get("printer_id")) is not int
            or fields["printer_id"] != self.printer_id
            or not isinstance(fields.get("slot_index"), str)
        ):
            return False
        if slot_index is not None and fields["slot_index"] != slot_index:
            return False
        return (location.identifier or "").startswith(self._slot_location_prefix())

    async def _slot_locations(self, db: AsyncSession, *, lock: bool = False) -> list[Location]:
        query = (
            select(Location)
            .where(
                func.lower(func.trim(Location.identifier)).startswith(
                    self._slot_location_prefix(), autoescape=True
                )
            )
            .order_by(Location.id.asc())
        )
        if lock:
            # SQLite ignores FOR UPDATE: take the write lock before reading.
            if db.get_bind().dialect.name == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            query = query.with_for_update()
        return list(await db.scalars(query))

    async def _load_printer_name(self) -> None:
        try:
            async with open_session() as db:
                printer = await db.get(Printer, self.printer_id)
                name = str(printer.name).strip() if printer and printer.name else ""
                self._printer_name = name or f"Printer {self.printer_id}"
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not load the name of PrusaLink printer %s: %s", self.printer_id, exc
            )
            self._printer_name = f"Printer {self.printer_id}"

    # --------------------------------------------------- original location

    @staticmethod
    def _param_to_location(raw: str | None) -> int | None:
        value = (raw or "").strip()
        if not value or value == NONE_LOCATION_SENTINEL:
            return None
        try:
            return int(value)
        except ValueError:
            return None

    async def _original_param(self, db: AsyncSession, spool_id: int) -> SpoolPrinterParam | None:
        return (
            await db.execute(
                select(SpoolPrinterParam)
                .where(
                    SpoolPrinterParam.spool_id == spool_id,
                    SpoolPrinterParam.printer_id == self.printer_id,
                    SpoolPrinterParam.param_key == ORIGINAL_LOCATION_PARAM_KEY,
                )
                .limit(1)
            )
        ).scalars().first()

    async def _cache_original_location(self, spool_id: int) -> None:
        """Remember where the spool was before it entered a slot (once)."""
        try:
            async with open_session() as db:
                if await self._original_param(db, spool_id) is not None:
                    return
                spool = await db.get(Spool, spool_id)
                if spool is None:
                    return
                location_id = spool.location_id
                if location_id is not None:
                    # Already inside one of our slots (lost bookkeeping): there
                    # is no real origin to go back to.
                    current = await db.get(Location, location_id)
                    if self._owns_slot_location(current):
                        location_id = None
                db.add(
                    SpoolPrinterParam(
                        spool_id=spool_id,
                        printer_id=self.printer_id,
                        param_key=ORIGINAL_LOCATION_PARAM_KEY,
                        param_value=(
                            NONE_LOCATION_SENTINEL if location_id is None else str(location_id)
                        ),
                    )
                )
                await db.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to remember the original location of spool %s: %s", spool_id, exc
            )

    # ------------------------------------------------------------- moving

    async def _move_spool_to_slot_location(self, spool_id: int, tool: int) -> bool:
        """Put the spool into the tool's slot location. True when it is there."""
        slot_index = slot_index_for_tool(tool)
        location_name = self._slot_location_name(tool)
        base_identifier = self._slot_location_identifier(slot_index)
        try:
            async with open_session() as db:
                locations = await self._slot_locations(db, lock=True)
                spool = await db.get(Spool, spool_id)
                if spool is None:
                    logger.warning("Spool %s not found while assigning it to a slot", spool_id)
                    await db.rollback()
                    return False

                location = next(
                    (item for item in locations if self._owns_slot_location(item, slot_index)),
                    None,
                )
                desired = {
                    "managed_by": SLOT_LOCATION_OWNER,
                    "printer_id": self.printer_id,
                    "slot_index": slot_index,
                }
                changed = False
                if location is None:
                    taken = {i.identifier.strip().lower() for i in locations if i.identifier}
                    identifier = base_identifier
                    number = 2
                    while identifier.lower() in taken:
                        suffix = f"-{number}"
                        identifier = f"{base_identifier[: 100 - len(suffix)]}{suffix}"
                        number += 1
                    location = Location(
                        name=location_name, identifier=identifier, custom_fields=desired
                    )
                    db.add(location)
                    await db.flush()
                    changed = True
                else:
                    if location.name != location_name:
                        location.name = location_name
                        changed = True
                    merged = {**(location.custom_fields or {}), **desired}
                    if merged != (location.custom_fields or {}):
                        location.custom_fields = merged
                        changed = True

                if spool.location_id == location.id:
                    if changed:
                        await db.commit()
                    else:
                        await db.rollback()
                    return True

                await SpoolService(db).move_location(
                    spool,
                    location.id,
                    datetime.now(timezone.utc),
                    source="driver",
                    note=f"Assigned to {location_name}",
                )
                return True
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Failed to move spool %s into PrusaLink slot %s: %s",
                spool_id,
                slot_index,
                exc,
                exc_info=True,
            )
        return False

    async def _restore_spool_location(self, spool_id: int, tool: int | None = None) -> None:
        """Send a spool back where it came from after it left a slot.

        Only a spool that still sits in one of this printer's slot locations is
        touched: if the user moved it elsewhere in the meantime, that wins.
        """
        try:
            async with open_session() as db:
                spool = await db.get(Spool, spool_id)
                param = await self._original_param(db, spool_id)
                if spool is not None and spool.location_id is not None:
                    current = await db.get(Location, spool.location_id)
                    in_slot = self._owns_slot_location(
                        current, slot_index_for_tool(tool) if tool is not None else None
                    )
                    if in_slot:
                        target = self._param_to_location(param.param_value) if param else None
                        await SpoolService(db).move_location(
                            spool,
                            target,
                            datetime.now(timezone.utc),
                            source="driver",
                            note="Removed from PrusaLink slot",
                        )
                if param is not None:
                    await db.delete(param)
                    await db.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to restore the location of spool %s after removing it: %s",
                spool_id,
                exc,
            )

    async def _restore_assignments_from_locations(self) -> dict[int, int]:
        """tool -> spool id for every spool that sits in one of our slot locations."""
        assignments: dict[int, int] = {}
        try:
            async with open_session() as db:
                locations = await self._slot_locations(db)
                for location in locations:
                    if not self._owns_slot_location(location):
                        continue
                    tool = tool_from_slot_index(location.custom_fields.get("slot_index"))
                    if tool is None:
                        continue
                    rows = (
                        await db.scalars(
                            select(Spool)
                            .where(
                                Spool.location_id == location.id,
                                Spool.status.has(SpoolStatus.key != "archived"),
                            )
                            .order_by(Spool.id.desc())
                            .limit(2)
                        )
                    ).all()
                    if not rows:
                        continue
                    if len(rows) > 1:
                        logger.warning(
                            "PrusaLink printer %s: slot %s holds %d spools, using the newest",
                            self.printer_id,
                            location.identifier,
                            len(rows),
                        )
                    assignments[tool] = rows[0].id
        except Exception:  # noqa: BLE001
            logger.warning(
                "Could not read the PrusaLink slot assignments of printer %s",
                self.printer_id,
                exc_info=True,
            )
        return assignments

    async def _assignment_still_valid(self, spool_id: int, tool: int) -> bool:
        """False when the spool no longer sits in the tool's slot location."""
        try:
            async with open_session() as db:
                spool = await db.get(Spool, spool_id)
                if spool is None or spool.location_id is None:
                    return False
                location = await db.get(Location, spool.location_id)
                return self._owns_slot_location(location, slot_index_for_tool(tool))
        except Exception:  # noqa: BLE001
            return True  # a database hiccup must not drop assignments
