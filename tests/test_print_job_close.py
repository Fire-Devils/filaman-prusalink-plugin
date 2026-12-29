"""Closing the matching FilaMan print job when a print ends."""

import logging

import pytest
from sqlalchemy import select

from app.models import PrintJob, SpoolEvent
from app.services import print_job_service as svc
from app.services.spool_service import SpoolService
from prusalink import driver as drv

from .conftest import make_bgcode
from .test_consumption import META, events_of, set_mode, setup_mmu


async def add_job(db, grams=(10.0, 20.0), name="part"):
    """A pending Slicer-Link job on the two loaded spools, created before the print."""
    async with db.sessions() as session:
        job = PrintJob(name=name, status="pending", source="slicer_link", printer_id=db.printer_id)
        job.usages = await svc.build_usages(
            session,
            db.printer_id,
            [svc.UsageInput(spool_id=s, planned_weight_g=g) for s, g in zip(db.spool_ids, grams)],
        )
        session.add(job)
        await session.commit()
        return job.id


async def get_job(db, job_id):
    async with db.sessions() as session:
        return await svc.get_job(session, job_id)


def used(job):
    return {u.spool_id: u.used_weight_g for u in job.usages}


async def all_events(db):
    async with db.sessions() as session:
        rows = await session.scalars(
            select(SpoolEvent)
            .where(SpoolEvent.event_type == "print_consumption")
            .order_by(SpoolEvent.id)
        )
        return [(e.spool_id, e.source, e.delta_weight_g) for e in rows]


async def start_print(printer_api, make_driver, db, progress=0.0, **config):
    driver, _ = await setup_mmu(printer_api, make_driver, db, **config)
    printer_api.start_job(5, "part.bgcode", meta=META)
    await driver.refresh_status()
    if progress:
        printer_api.progress(progress)
        await driver.refresh_status()
    return driver


async def test_finished_print_closes_job(printer_api, make_driver, db):
    job_id = await add_job(db)
    driver = await start_print(printer_api, make_driver, db)
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    await driver.refresh_status()

    job = await get_job(db, job_id)
    first, second = db.spool_ids[0], db.spool_ids[1]
    assert job.status == "completed"
    assert used(job) == {first: 10.0, second: 20.0}
    assert job.meta["auto_completed_by"] == "prusalink"
    assert await all_events(db) == [(first, "prusalink", -10.0), (second, "prusalink", -20.0)]


async def test_stopped_print_marks_failed(printer_api, make_driver, db):
    job_id = await add_job(db)
    driver = await start_print(printer_api, make_driver, db, progress=50)
    printer_api.end_job("STOPPED")
    await driver.refresh_status()

    job = await get_job(db, job_id)
    assert job.status == "failed"
    assert used(job) == {db.spool_ids[0]: 5.0, db.spool_ids[1]: 10.0}


@pytest.mark.parametrize("new_job", [False, True])
async def test_vanished_print_leaves_job_open(printer_api, make_driver, db, new_job):
    job_id = await add_job(db)
    driver = await start_print(printer_api, make_driver, db, progress=40)
    if new_job:
        printer_api.start_job(6, "other.bgcode", meta=META)
    else:
        printer_api.clear_job()
    await driver.refresh_status()

    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[0])] == [-4.0]
    assert (await get_job(db, job_id)).status == "pending"


async def test_vanished_at_99_percent_closes(printer_api, make_driver, db):
    job_id = await add_job(db)
    driver = await start_print(printer_api, make_driver, db, progress=99)
    printer_api.clear_job()
    await driver.refresh_status()

    job = await get_job(db, job_id)
    assert job.status == "completed"
    assert used(job) == {db.spool_ids[0]: 10.0, db.spool_ids[1]: 20.0}


async def test_filaman_mode_closes_job(printer_api, make_driver, db):
    job_id = await add_job(db, grams=(12.0, 22.0))
    await set_mode(db, False)
    driver = await start_print(printer_api, make_driver, db)
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()

    first, second = db.spool_ids[0], db.spool_ids[1]
    assert (await get_job(db, job_id)).status == "completed"
    assert await all_events(db) == [(first, "print_job", -12.0), (second, "print_job", -22.0)]


async def complete_by_hand(db, job_id):
    async with db.sessions() as session:
        await svc.complete_job(session, await svc.get_job(session, job_id))


async def test_manual_completion_during_print_is_not_booked_twice(
    printer_api, make_driver, db, caplog
):
    job_id = await add_job(db)
    driver = await start_print(printer_api, make_driver, db, progress=60)
    await complete_by_hand(db, job_id)
    with caplog.at_level(logging.INFO):
        printer_api.end_job("FINISHED", 100)
        await driver.refresh_status()

    first, second = db.spool_ids[0], db.spool_ids[1]
    assert await all_events(db) == [(first, "print_job", -10.0), (second, "print_job", -20.0)]
    assert "already booked" in caplog.text
    assert driver._track.finalized is True


async def test_manual_completion_of_one_spool_leaves_the_other_to_the_driver(
    printer_api, make_driver, db
):
    job_id = await add_job(db, grams=(10.0,))
    driver = await start_print(printer_api, make_driver, db)
    await complete_by_hand(db, job_id)
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()

    first, second = db.spool_ids[0], db.spool_ids[1]
    assert await all_events(db) == [(first, "print_job", -10.0), (second, "prusalink", -20.0)]


async def test_close_error_does_not_repeat_booking(
    printer_api, make_driver, db, monkeypatch, caplog
):
    calls = []

    async def broken(session, finished):
        calls.append(finished)
        raise RuntimeError("boom")

    monkeypatch.setattr(drv, "close_finished_print", broken)
    await add_job(db)
    driver = await start_print(printer_api, make_driver, db)
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    await driver.refresh_status()

    assert len(calls) == 1
    assert len(await all_events(db)) == 2
    assert driver._track.finalized is True
    assert "boom" in caplog.text
    assert driver.health()["connected"] is True


async def test_retried_booking_counts_every_gram_once(printer_api, make_driver, db, monkeypatch):
    original = SpoolService.record_consumption
    failures = [db.spool_ids[1]]

    async def flaky(self, spool, *args, **kwargs):
        if spool.id in failures:
            failures.remove(spool.id)
            raise RuntimeError("database is locked")
        return await original(self, spool, *args, **kwargs)

    monkeypatch.setattr(SpoolService, "record_consumption", flaky)
    job_id = await add_job(db)
    driver = await start_print(printer_api, make_driver, db)
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    assert (await get_job(db, job_id)).status == "pending"
    await driver.refresh_status()

    job = await get_job(db, job_id)
    assert job.status == "completed"
    assert used(job) == {db.spool_ids[0]: 10.0, db.spool_ids[1]: 20.0}
    assert len(await all_events(db)) == 2


async def test_failed_booking_does_not_close_the_job(printer_api, make_driver, db, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(SpoolService, "record_consumption", broken)
    job_id = await add_job(db)
    driver = await start_print(printer_api, make_driver, db)
    printer_api.end_job("FINISHED", 100)
    for _ in range(drv.MAX_BOOKING_ATTEMPTS + 1):
        await driver.refresh_status()

    assert driver._track.finalized is True
    assert (await get_job(db, job_id)).status == "pending"


async def test_missing_spool_is_not_reported_as_booked(printer_api, make_driver, db):
    job_id = await add_job(db)
    driver = await start_print(printer_api, make_driver, db)
    driver._assignments = {0: 9999, 2: 9998}
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()

    assert driver._track.booked_grams == {}
    assert (await get_job(db, job_id)).status == "pending"


async def test_old_filaman_without_tracking(printer_api, make_driver, db, monkeypatch):
    for name in (
        "FinishedPrint",
        "close_finished_print",
        "spools_booked_by_filaman",
        "normalize_print_name",
    ):
        monkeypatch.setattr(drv, name, None)
    job_id = await add_job(db)
    driver = await start_print(printer_api, make_driver, db)
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()

    assert len(await all_events(db)) == 2
    assert driver._track.finalized is True
    assert (await get_job(db, job_id)).status == "pending"


# ------------------------------------------- planned weight from the print job


def entry(index, weight):
    return {"index": index, "slot_no": 9, "weight_g": weight}


MAPPING = [entry(0, 10.0), entry(2, 20.0)]


async def add_mapped_job(db, mapping=MAPPING, **kwargs):
    job_id = await add_job(db, **kwargs)
    async with db.sessions() as session:
        job = await session.get(PrintJob, job_id)
        job.meta = {"mapping": mapping}
        await session.commit()
    return job_id


async def start_without_meta(printer_api, make_driver, db, progress=0.0):
    """Like Prusa firmware: no file.meta, the file itself has 1 g and 2 g."""
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.files["/usb/PART~1.BGC"] = make_bgcode("1.0, 0.0, 2.0")
    printer_api.start_job(5, "part.bgcode")
    await driver.refresh_status()
    if progress:
        printer_api.progress(progress)
        await driver.refresh_status()
    return driver


async def finish(printer_api, driver):
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()


async def booked(db):
    return [(spool, delta) for spool, _, delta in await all_events(db)]


async def test_job_weight_is_used_without_download(printer_api, make_driver, db, caplog):
    job_id = await add_mapped_job(db)
    driver = await start_without_meta(printer_api, make_driver, db)
    with caplog.at_level(logging.INFO):
        await finish(printer_api, driver)

    first, second = db.spool_ids[0], db.spool_ids[1]
    assert await booked(db) == [(first, -10.0), (second, -20.0)]
    assert (await get_job(db, job_id)).status == "completed"
    assert printer_api.count("/usb/PART~1.BGC") == 0
    assert f"from print job {job_id}" in caplog.text


async def test_job_weight_of_stopped_print(printer_api, make_driver, db):
    job_id = await add_mapped_job(db)
    driver = await start_without_meta(printer_api, make_driver, db, progress=50)
    printer_api.end_job("STOPPED")
    await driver.refresh_status()

    first, second = db.spool_ids[0], db.spool_ids[1]
    assert await booked(db) == [(first, -5.0), (second, -10.0)]
    assert (await get_job(db, job_id)).status == "failed"
    assert printer_api.count("/usb/PART~1.BGC") == 0


async def test_job_weight_with_unused_tools(printer_api, make_driver, db):
    await add_mapped_job(db, mapping=[entry(3, 7.0), entry(0, 4.0)])
    driver = await start_without_meta(printer_api, make_driver, db)
    await driver.send_filament_to_tray(0, 3, spool_id=db.spool_ids[2])
    await finish(printer_api, driver)

    assert await booked(db) == [(db.spool_ids[0], -4.0), (db.spool_ids[2], -7.0)]


async def assert_file_was_used(printer_api, db):
    first, second = db.spool_ids[0], db.spool_ids[1]
    assert await booked(db) == [(first, -1.0), (second, -2.0)]
    assert printer_api.count("/usb/PART~1.BGC") == 1


async def test_two_matching_jobs_fall_back_to_the_file(printer_api, make_driver, db):
    await add_mapped_job(db)
    await add_mapped_job(db, name="PART.gcode")
    driver = await start_without_meta(printer_api, make_driver, db)
    await finish(printer_api, driver)

    await assert_file_was_used(printer_api, db)


@pytest.mark.parametrize(
    "mapping",
    [
        [],
        None,
        ["x"],
        [entry(True, 1.0)],
        [entry(-1, 1.0)],
        [entry(64, 1.0)],
        [entry("0", 1.0)],
        [entry(0, 0)],
        [entry(0, "10")],
        [entry(0, float("inf"))],
        [entry(0, 10**400)],
        [entry(0, 10.0), entry(0, 20.0)],
        [entry(0, 10.0), {"index": 2}],
    ],
)
async def test_malformed_mapping_falls_back_to_the_file(printer_api, make_driver, db, mapping):
    await add_mapped_job(db, mapping=mapping)
    driver = await start_without_meta(printer_api, make_driver, db)
    await finish(printer_api, driver)

    await assert_file_was_used(printer_api, db)


async def test_job_lookup_error_falls_back_to_the_file(
    printer_api, make_driver, db, monkeypatch, caplog
):
    def broken(*args):
        raise RuntimeError("database is locked")

    await add_mapped_job(db)
    driver = await start_without_meta(printer_api, make_driver, db)
    monkeypatch.setattr(drv, "select", broken)
    await finish(printer_api, driver)

    await assert_file_was_used(printer_api, db)
    assert "looking up the print job" in caplog.text
