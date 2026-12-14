"""Spool assignments survive restarts as driver-managed slot locations."""

from sqlalchemy import select

from app.models import Location, Spool
from app.models.printer_params import SpoolPrinterParam


async def spool_location(db, spool_id):
    async with db.sessions() as session:
        spool = await session.get(Spool, spool_id)
        location = await session.get(Location, spool.location_id) if spool.location_id else None
        return spool.location_id, location


async def test_assign_moves_spool_and_clear_restores_it(printer_api, make_driver, db):
    driver, events = make_driver()
    await driver.refresh_status()
    spool = db.spool_ids[0]

    await driver.send_filament_to_tray(0, 0, {"id": spool})
    location_id, location = await spool_location(db, spool)
    assert location.identifier == f"prusalink_{db.printer_id}_0-0"
    assert location.custom_fields == {
        "managed_by": "prusalink_plugin",
        "printer_id": db.printer_id,
        "slot_index": "0-0",
    }
    assert location.is_driver_managed
    assert location.name == "MK4S - Tool 1"
    slot = slot_events(events)[-1]["slots"][0]
    assert slot["spool_id"] == spool and slot["present"] is True

    await driver.clear_tray(0, 0)
    location_id, _ = await spool_location(db, spool)
    assert location_id == db.shelf_id
    assert slot_events(events)[-1]["slots"][0]["spool_id"] is None
    async with db.sessions() as session:
        params = (await session.execute(select(SpoolPrinterParam))).scalars().all()
        assert params == []


def slot_events(events):
    return [e for e in events if e["event_type"] == "slots_update"]


async def test_assignment_is_restored_after_restart(printer_api, make_driver, db):
    printer_api.mmu = True
    driver, _events = make_driver()
    await driver.refresh_status()
    await driver.send_filament_to_tray(0, 2, spool_id=db.spool_ids[0])
    await driver.send_filament_to_tray(0, 4, spool_id=db.spool_ids[1])
    await driver.stop()

    # new driver instance, printer offline: slots come from FilaMan alone
    printer_api.offline = True
    fresh, events = make_driver()
    await fresh.start()
    try:
        updates = slot_events(events)
        assert updates, "slots must be published even while the printer is offline"
        slots = {s["slot_index"]: s for s in updates[0]["slots"]}
        assert slots["0-2"]["spool_id"] == db.spool_ids[0]
        assert slots["0-4"]["spool_id"] == db.spool_ids[1]
        assert len(slots) == 5
    finally:
        await fresh.stop()

    # printer back: the count comes from /info, assignments stay
    printer_api.offline = False
    again, events = make_driver()
    await again.start()
    try:
        slots = {s["slot_index"]: s for s in slot_events(events)[-1]["slots"]}
        assert slots["0-2"]["spool_id"] == db.spool_ids[0]
    finally:
        await again.stop()


async def test_replacing_a_spool_sends_the_old_one_home(printer_api, make_driver, db):
    driver, _events = make_driver()
    await driver.refresh_status()
    first, second = db.spool_ids[:2]
    await driver.send_filament_to_tray(0, 0, spool_id=first)
    await driver.send_filament_to_tray(0, 0, spool_id=second)
    assert (await spool_location(db, first))[0] == db.shelf_id
    assert (await spool_location(db, second))[1].identifier.endswith("_0-0")
    assert driver._assignments == {0: second}


async def test_same_spool_cannot_sit_in_two_slots(printer_api, make_driver, db):
    printer_api.mmu = True
    driver, _events = make_driver()
    await driver.refresh_status()
    spool = db.spool_ids[0]
    await driver.send_filament_to_tray(0, 0, spool_id=spool)
    await driver.send_filament_to_tray(0, 3, spool_id=spool)
    assert driver._assignments == {3: spool}
    assert (await spool_location(db, spool))[1].identifier.endswith("_0-3")


async def test_unknown_spool_raises_and_assigns_nothing(printer_api, make_driver, db):
    driver, _events = make_driver()
    await driver.refresh_status()
    try:
        await driver.send_filament_to_tray(0, 0, spool_id=9999)
    except RuntimeError as exc:
        assert "9999" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")
    assert driver._assignments == {}


async def test_spool_moved_away_in_filaman_drops_the_assignment(printer_api, make_driver, db):
    driver, events = make_driver()
    await driver.refresh_status()
    spool = db.spool_ids[0]
    await driver.send_filament_to_tray(0, 0, spool_id=spool)
    async with db.sessions() as session:
        row = await session.get(Spool, spool)
        row.location_id = db.shelf_id
        await session.commit()
    await driver._drop_stale_assignments()
    assert driver._assignments == {}
    assert slot_events(events)[-1]["slots"][0]["spool_id"] is None


async def test_restore_ignores_other_printers_and_archived_spools(printer_api, make_driver, db):
    async with db.sessions() as session:
        other = Location(
            name="other",
            identifier="prusalink_999_0-0",
            custom_fields={"managed_by": "prusalink_plugin", "printer_id": 999, "slot_index": "0-0"},
        )
        session.add(other)
        await session.flush()
        spool = await session.get(Spool, db.spool_ids[2])
        spool.location_id = other.id
        await session.commit()
    driver, _events = make_driver()
    await driver._load_printer_name()
    assert await driver._restore_assignments_from_locations() == {}
