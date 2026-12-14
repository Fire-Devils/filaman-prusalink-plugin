"""Booking of filament consumption when a print ends."""

import logging

import pytest
from sqlalchemy import select

from app.models import Printer, Spool, SpoolEvent

from .conftest import make_bgcode

META = {"filament used [g]": "10.0, 0.0, 20.0"}


async def events_of(db, spool_id):
    async with db.sessions() as session:
        rows = await session.scalars(
            select(SpoolEvent)
            .where(SpoolEvent.spool_id == spool_id, SpoolEvent.event_type == "print_consumption")
            .order_by(SpoolEvent.id)
        )
        return list(rows)


async def remaining(db, spool_id):
    async with db.sessions() as session:
        return (await session.get(Spool, spool_id)).remaining_weight_g


async def set_mode(db, consumption_by_printer):
    async with db.sessions() as session:
        printer = await session.get(Printer, db.printer_id)
        printer.consumption_by_printer = consumption_by_printer
        await session.commit()


async def setup_mmu(printer_api, make_driver, db, **config):
    printer_api.mmu = True
    driver, events = make_driver(**config)
    await driver.refresh_status()
    await driver.send_filament_to_tray(0, 0, spool_id=db.spool_ids[0])
    await driver.send_filament_to_tray(0, 2, spool_id=db.spool_ids[1])
    return driver, events


async def test_finished_job_books_each_tool_once(printer_api, make_driver, db):
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(5, "part.bgcode", meta=META)
    await driver.refresh_status()
    printer_api.progress(60)
    await driver.refresh_status()
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()

    first, second = db.spool_ids[0], db.spool_ids[1]
    ev0 = await events_of(db, first)
    ev2 = await events_of(db, second)
    assert [e.delta_weight_g for e in ev0] == [-10.0]
    assert [e.delta_weight_g for e in ev2] == [-20.0]
    assert ev0[0].source == "prusalink"
    assert ev0[0].note == "PrusaLink: part.bgcode"
    key = ev0[0].meta["source_event_key"]
    assert key.startswith(f"prusalink:{db.printer_id}:5:")
    assert key.endswith(":/usb/PART~1.BGC:0")
    assert await remaining(db, first) == pytest.approx(990.0)
    assert await remaining(db, second) == pytest.approx(980.0)

    # more polls while the printer still says FINISHED, then idle: no second booking
    await driver.refresh_status()
    await driver.refresh_status()
    printer_api.clear_job()
    await driver.refresh_status()
    assert len(await events_of(db, first)) == 1
    assert len(await events_of(db, second)) == 1


async def test_same_job_after_driver_restart_is_not_booked_twice(printer_api, make_driver, db):
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(5, "part.bgcode", meta=META)
    await driver.refresh_status()
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    await driver.stop()

    # a fresh driver sees FINISHED only: nothing to follow
    fresh, _ = make_driver()
    await fresh.start()
    await fresh.stop()
    assert len(await events_of(db, db.spool_ids[0])) == 1

    # even if it did follow the same job id again, the idempotency key holds
    again, _ = make_driver()
    await again.start()
    printer_api.state = "PRINTING"
    await again.refresh_status()
    printer_api.end_job("FINISHED", 100)
    await again.refresh_status()
    await again.stop()
    assert len(await events_of(db, db.spool_ids[0])) == 1
    assert await remaining(db, db.spool_ids[0]) == pytest.approx(990.0)


async def test_stopped_job_books_pro_rata(printer_api, make_driver, db):
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(6, "part.bgcode", meta=META)
    await driver.refresh_status()
    printer_api.progress(25)
    await driver.refresh_status()
    printer_api.end_job("STOPPED")
    await driver.refresh_status()
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[0])] == [-2.5]
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[1])] == [-5.0]


async def test_error_state_books_pro_rata_and_zero_progress_books_nothing(printer_api, make_driver, db):
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(6, "part.bgcode", meta=META, progress=0)
    await driver.refresh_status()
    printer_api.end_job("ERROR")
    await driver.refresh_status()
    assert await events_of(db, db.spool_ids[0]) == []


async def test_vanished_job_books_pro_rata(printer_api, make_driver, db):
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(7, "part.bgcode", meta=META)
    await driver.refresh_status()
    printer_api.progress(50)
    await driver.refresh_status()
    printer_api.clear_job()  # straight to IDLE, never FINISHED/STOPPED
    await driver.refresh_status()
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[0])] == [-5.0]


async def test_new_job_id_closes_the_previous_one(printer_api, make_driver, db):
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(7, "a.bgcode", meta=META)
    await driver.refresh_status()
    printer_api.progress(40)
    await driver.refresh_status()
    printer_api.start_job(8, "b.bgcode", meta={"filament used [g]": "1.0"})
    await driver.refresh_status()
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[0])] == [-4.0]


async def test_driver_restart_mid_print_still_books_at_the_end(printer_api, make_driver, db):
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(9, "part.bgcode", meta=META, progress=30)
    await driver.refresh_status()
    await driver.stop()

    fresh, _ = make_driver()
    await fresh.start()  # printer is PRINTING: job is followed, meta refetched
    printer_api.end_job("FINISHED", 100)
    await fresh.refresh_status()
    await fresh.stop()
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[0])] == [-10.0]


async def test_already_finished_at_start_books_nothing(printer_api, make_driver, db):
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    await driver.stop()
    printer_api.start_job(3, "old.bgcode", meta=META)
    printer_api.end_job("FINISHED", 100)  # finished before the driver (re)started
    fresh, _ = make_driver()
    await fresh.start()
    await fresh.refresh_status()
    await fresh.stop()
    assert await events_of(db, db.spool_ids[0]) == []
    assert await events_of(db, db.spool_ids[1]) == []


async def test_no_booking_without_assigned_spool(printer_api, make_driver, db, caplog):
    printer_api.mmu = True
    driver, _ = make_driver()
    await driver.refresh_status()
    await driver.send_filament_to_tray(0, 0, spool_id=db.spool_ids[0])  # tool 2 empty
    printer_api.start_job(1, "part.bgcode", meta=META)
    await driver.refresh_status()
    with caplog.at_level(logging.INFO):
        printer_api.end_job("FINISHED", 100)
        await driver.refresh_status()
    assert len(await events_of(db, db.spool_ids[0])) == 1
    assert await events_of(db, db.spool_ids[2]) == []
    assert "no spool" in caplog.text


async def test_book_consumption_off(printer_api, make_driver, db):
    driver, _ = await setup_mmu(printer_api, make_driver, db, book_consumption=False)
    printer_api.start_job(1, "part.bgcode", meta=META)
    await driver.refresh_status()
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    assert await events_of(db, db.spool_ids[0]) == []
    assert printer_api.count("/usb/PART~1.BGC") == 0


@pytest.mark.parametrize("by_printer, expected", [(True, 1), (None, 1), (False, 0)])
async def test_consumption_mode(printer_api, make_driver, db, by_printer, expected):
    await set_mode(db, by_printer)
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(1, "part.bgcode", meta=META)
    await driver.refresh_status()
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    assert len(await events_of(db, db.spool_ids[0])) == expected


async def test_single_value_single_slot_is_tool_zero(printer_api, make_driver, db):
    driver, _ = make_driver()
    await driver.refresh_status()
    await driver.send_filament_to_tray(0, 0, spool_id=db.spool_ids[0])
    printer_api.start_job(1, "p.gcode", meta={"filament used [g]": 12.5})
    await driver.refresh_status()
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[0])] == [-12.5]


async def test_per_tool_meta_key_is_used(printer_api, make_driver, db):
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(1, "p.bgcode", meta={"filament used [g] per tool": [3.0, 0, 4.0]})
    await driver.refresh_status()
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[1])] == [-4.0]


# --------------------------------------------------- reading the file itself


async def test_missing_meta_is_read_from_the_bgcode_file(printer_api, make_driver, db):
    printer_api.files["/usb/PART~1.BGC"] = make_bgcode("10.0, 0.0, 20.0", compression=1)
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(1, "part.bgcode")  # no meta
    await driver.refresh_status()
    assert printer_api.count("/usb/PART~1.BGC") == 0  # nothing downloaded while printing
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[0])] == [-10.0]
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[1])] == [-20.0]
    assert printer_api.count("/usb/PART~1.BGC") == 1


async def test_missing_meta_is_read_from_a_plain_gcode_file(printer_api, make_driver, db):
    printer_api.files["/usb/PART~1.GCO"] = (
        b"G1 X1\n" * 1000 + b"; filament used [g] = 7.5, 0.0, 2.5\n; foo\n"
    )
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(1, "part.gcode", sfn="/usb/PART~1.GCO")
    await driver.refresh_status()
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[0])] == [-7.5]
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[1])] == [-2.5]


async def test_meta_from_the_files_api_avoids_the_download(printer_api, make_driver, db):
    printer_api.file_meta["/usb/PART~1.BGC"] = {"filament used [g]": "4.0, 0.0, 6.0"}
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(1, "part.bgcode")
    await driver.refresh_status()
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[1])] == [-6.0]
    assert printer_api.count("/usb/PART~1.BGC") == 0


async def test_heatshrink_metadata_block_is_decoded(printer_api, make_driver, db):
    printer_api.files["/usb/PART~1.BGC"] = make_bgcode("8.0, 0.0, 9.0", compression=2)
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(1, "part.bgcode")
    await driver.refresh_status()
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    assert [e.delta_weight_g for e in await events_of(db, db.spool_ids[0])] == [-8.0]


async def test_unreadable_file_gives_up_gracefully(printer_api, make_driver, db, caplog):
    printer_api.files["/usb/PART~1.BGC"] = b"GCDE" + b"\x01\x00\x00\x00\x00\x00" + b"\x09\x00" * 10
    driver, _ = await setup_mmu(printer_api, make_driver, db)
    printer_api.start_job(1, "part.bgcode")
    await driver.refresh_status()
    with caplog.at_level(logging.WARNING):
        printer_api.end_job("FINISHED", 100)
        await driver.refresh_status()
    assert await events_of(db, db.spool_ids[0]) == []
    assert driver.health()["connected"] is True
    assert "cannot read" in caplog.text or "no filament weight" in caplog.text


async def test_oversized_download_is_skipped(printer_api, make_driver, db, monkeypatch):
    import prusalink.driver as drv

    monkeypatch.setattr(drv, "MAX_DOWNLOAD_BYTES", 100)
    printer_api.files["/usb/PART~1.GCO"] = b"G1 X1\n" * 100 + b"; filament used [g] = 7.5\n"
    driver, _ = make_driver()
    await driver.refresh_status()
    await driver.send_filament_to_tray(0, 0, spool_id=db.spool_ids[0])
    printer_api.start_job(1, "part.gcode", sfn="/usb/PART~1.GCO")
    await driver.refresh_status()
    printer_api.end_job("FINISHED", 100)
    await driver.refresh_status()
    assert await events_of(db, db.spool_ids[0]) == []


async def test_bgcode_download_stops_after_the_metadata(printer_api, make_driver, db):
    big = make_bgcode("5.0") + b"\x00" * (3 * 1024 * 1024)
    printer_api.files["/usb/PART~1.BGC"] = big
    driver, _ = make_driver()
    await driver.refresh_status()
    track_path = "/usb/PART~1.BGC"
    from prusalink import gcode_meta

    data = await driver._get_client().download(
        track_path,
        max_bytes=10**9,
        timeout=5,
        stop=lambda b: gcode_meta.looks_like_bgcode(b) and _parses(b),
    )
    assert len(data) < len(big)
    assert gcode_meta.parse_bgcode(data) == [5.0]


def _parses(buffer):
    from prusalink import gcode_meta

    try:
        gcode_meta.parse_bgcode(buffer)
    except gcode_meta.BgcodeIncomplete:
        return False
    except gcode_meta.BgcodeUnsupported:
        return True
    return True


async def test_bgcode_without_metadata_in_first_4_mb_is_abandoned(
    printer_api, make_driver, db, caplog
):
    from .conftest import _block

    head = b"GCDE" + (1).to_bytes(4, "little") + (0).to_bytes(2, "little")
    huge_thumbnail = _block(
        5, b"\x00" * (6 * 1024 * 1024), params=b"\x00\x00\x10\x00\x10\x00", crc=False
    )
    printer_api.files["/usb/PART~1.BGC"] = head + huge_thumbnail + make_bgcode()[10:]
    driver, _ = make_driver()
    await driver.refresh_status()
    await driver.send_filament_to_tray(0, 0, spool_id=db.spool_ids[0])
    printer_api.start_job(1, "part.bgcode")
    await driver.refresh_status()
    with caplog.at_level(logging.WARNING):
        printer_api.end_job("FINISHED", 100)
        await driver.refresh_status()
    assert await events_of(db, db.spool_ids[0]) == []
    assert "giving up" in caplog.text
    assert driver.health()["connected"] is True


async def test_bgcode_with_too_many_blocks_is_abandoned(printer_api, make_driver, db, caplog):
    from prusalink import gcode_meta

    from .conftest import _block

    head = b"GCDE" + (1).to_bytes(4, "little") + (0).to_bytes(2, "little")
    blocks = b"".join(_block(0, b"a=1\n", crc=False) for _ in range(gcode_meta.MAX_BLOCKS_BEFORE_METADATA + 10))
    printer_api.files["/usb/PART~1.BGC"] = (
        head + blocks + _block(4, b"filament used [g]=9.0\n", crc=False) + _block(1, b"G1\n", crc=False)
    )
    driver, _ = make_driver()
    await driver.refresh_status()
    await driver.send_filament_to_tray(0, 0, spool_id=db.spool_ids[0])
    printer_api.start_job(1, "part.bgcode")
    await driver.refresh_status()
    with caplog.at_level(logging.WARNING):
        printer_api.end_job("FINISHED", 100)
        await driver.refresh_status()
    assert await events_of(db, db.spool_ids[0]) == []
    assert "giving up" in caplog.text
