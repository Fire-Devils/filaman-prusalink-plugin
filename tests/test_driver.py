"""Driver tests: auth, slots, polling, offline handling, secrets."""

import asyncio
import logging

import httpx
import pytest

from prusalink.client import PrusaLinkClient, PrusaLinkError
from prusalink.driver import Driver

from .conftest import API_KEY, PASSWORD, FakePrusaLink


def slot_events(events):
    return [e for e in events if e["event_type"] == "slots_update"]


def status_events(events):
    return [e for e in events if e["event_type"] == "printer_status"]


# ------------------------------------------------------------------ auth


async def test_api_key_header_is_sent(printer_api, make_driver):
    driver, _events = make_driver()
    await driver.refresh_status()
    assert printer_api.requests
    assert all(r.headers.get("x-api-key") == API_KEY for r in printer_api.requests)
    assert all("authorization" not in r.headers for r in printer_api.requests)


async def test_digest_auth_when_password_set():
    api = FakePrusaLink()
    api.digest = True
    client = PrusaLinkClient(
        "http://printer.test",
        username="maker",
        password=PASSWORD,
        api_key=API_KEY,
        transport=httpx.MockTransport(api.handle),
    )
    status, payload = await client.get_json("/api/v1/info")
    await client.aclose()
    assert status == 200 and payload["name"] == "MK4S"
    # first request unauthenticated, then the digest answer
    assert "authorization" not in api.requests[0].headers
    auth = api.requests[1].headers["authorization"]
    assert auth.startswith("Digest ") and 'username="maker"' in auth
    # with a password the API key is not sent
    assert all("x-api-key" not in r.headers for r in api.requests)
    assert PASSWORD not in auth


async def test_driver_with_digest(make_driver):
    api = FakePrusaLink()
    api.digest = True
    driver, _events = make_driver(api)
    await driver.refresh_status()
    assert driver.health()["connected"] is True
    assert any(r.headers.get("authorization", "").startswith("Digest ") for r in api.requests)


async def test_wrong_credentials_report_an_error(make_driver):
    class Denied(FakePrusaLink):
        def handle(self, request):
            return httpx.Response(401)

    driver, events = make_driver(Denied())
    await driver.refresh_status()
    health = driver.health()
    assert health["connected"] is False
    assert "credentials" in health["last_error"]
    assert status_events(events)[-1]["connected"] is False


def test_validate_config():
    def make(**cfg):
        return Driver(1, cfg, lambda e: None)

    make(printer_url="http://1.2.3.4", password="x").validate_config()
    make(printer_url="https://h", api_key="k").validate_config()
    for bad in (
        {"printer_url": "1.2.3.4", "password": "x"},
        {"printer_url": "http://u:p@1.2.3.4", "password": "x"},
        {"printer_url": "http://1.2.3.4"},
        {},
    ):
        with pytest.raises(ValueError):
            make(**bad).validate_config()


# ----------------------------------------------------------------- slots


async def test_single_tool_printer(printer_api, make_driver):
    driver, events = make_driver()
    await driver.refresh_status()
    updates = slot_events(events)
    assert len(updates) == 1
    assert [s["slot_index"] for s in updates[0]["slots"]] == ["0-0"]
    slot = updates[0]["slots"][0]
    assert slot["slot_name"] == "Tool 1" and slot["slot_kind"] == "toolhead"
    assert slot["present"] is False and slot["spool_id"] is None
    assert updates[0]["ams_info"]["ams_units"] == []
    assert updates[0]["ams_info"]["slot_count"] == 1
    assert updates[0]["active_spool_id"] is None
    assert status_events(events)[0]["connected"] is True


async def test_mmu_auto_five_slots(printer_api, make_driver):
    printer_api.mmu = True
    driver, events = make_driver()
    await driver.refresh_status()
    slots = slot_events(events)[0]["slots"]
    assert [s["slot_index"] for s in slots] == [f"0-{n}" for n in range(5)]
    assert [s["slot_name"] for s in slots] == [f"Slot {n}" for n in range(1, 6)]


async def test_configured_slot_count_overrides_auto(printer_api, make_driver):
    printer_api.mmu = True
    driver, events = make_driver(slot_count=3)
    await driver.refresh_status()
    assert len(slot_events(events)[0]["slots"]) == 3
    driver2, events2 = make_driver(slot_count=99)
    await driver2.refresh_status()
    assert len(slot_events(events2)[0]["slots"]) == 8


async def test_eight_toolheads_without_mmu(printer_api, make_driver):
    driver, events = make_driver(slot_count=8)
    await driver.refresh_status()
    slots = slot_events(events)[0]["slots"]
    assert [s["slot_index"] for s in slots] == [f"0-{n}" for n in range(8)]
    assert slots[7]["slot_name"] == "Slot 8"


async def test_unchanged_polls_do_not_emit_again(printer_api, make_driver):
    driver, events = make_driver()
    for _ in range(3):
        await driver.refresh_status()
    assert len(slot_events(events)) == 1
    assert printer_api.count("/api/v1/info") == 1
    assert printer_api.count("/api/v1/status") == 3


async def test_invalid_slot_ids_rejected(printer_api, make_driver):
    driver, _events = make_driver()
    await driver.refresh_status()
    with pytest.raises(ValueError):
        await driver.send_filament_to_tray(0, 1, spool_id=1)  # only 1 tool
    with pytest.raises(ValueError):
        await driver.send_filament_to_tray(2, 0, spool_id=1)
    with pytest.raises(ValueError):
        await driver.send_filament_to_tray(0, 0, spool_id=None)
    with pytest.raises(ValueError):
        await driver.clear_tray(0, 7)


# --------------------------------------------------------------- offline


async def test_offline_printer_reports_error_and_recovers(printer_api, make_driver):
    driver, events = make_driver()
    printer_api.offline = True
    await driver.refresh_status()
    assert driver.health()["connected"] is False
    assert status_events(events)[-1]["connected"] is False
    assert "not reachable" in driver.health()["last_error"]
    await driver.refresh_status()  # still no exception
    assert len(status_events(events)) == 1  # reported once, on the flip

    printer_api.offline = False
    await driver.refresh_status()
    assert driver.health()["connected"] is True
    assert status_events(events)[-1]["connected"] is True
    assert slot_events(events)  # slots published once the printer is back


async def test_loop_survives_offline_and_unexpected_errors(printer_api, make_driver, caplog):
    driver, _events = make_driver()
    printer_api.offline = True
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            printer_api.offline = False
        if len(sleeps) == 5:
            driver._running = False
        await asyncio.sleep(0)

    driver._sleep = fake_sleep
    driver._running = True
    with caplog.at_level(logging.WARNING):
        await driver._poll_loop()
    assert len(sleeps) == 5
    assert driver.health()["connected"] is True
    # failures back off, success returns to the normal interval
    assert sleeps[0] == 3 and sleeps[2] > sleeps[0]
    assert sleeps[-1] == 3

    async def boom():
        raise RuntimeError("kaboom")

    driver._poll_once = boom
    await driver._poll_guarded()  # swallowed
    assert driver.health()["connected"] is False


async def test_start_offline_keeps_task_alive_and_stop_is_clean(printer_api, make_driver):
    printer_api.offline = True
    driver, _events = make_driver()
    await driver.start()
    assert driver._poll_task is not None and not driver._poll_task.done()
    await driver.stop()
    assert driver._poll_task is None and driver.health()["running"] is False


# -------------------------------------------------------------- display


async def test_display_state_uses_cache_only(printer_api, make_driver):
    from app.services.display_service import normalize_driver_state

    driver, _events = make_driver()
    printer_api.start_job(7, "benchy.bgcode", progress=42.0)
    printer_api.job["time_remaining"] = 600
    await driver.refresh_status()
    before = len(printer_api.requests)
    state = await driver.get_display_state()
    assert len(printer_api.requests) == before
    live = normalize_driver_state(state)
    assert live["connected"] is True
    assert live["state"] == "PRINTING"
    assert live["job"]["name"] == "benchy.bgcode"
    assert live["job"]["progress"] == 42
    assert live["job"]["remaining_seconds"] == 600
    assert live["temperatures"]["nozzle"] == 215
    assert live["temperatures"]["bed"] == 60

    printer_api.clear_job()
    await driver.refresh_status()
    idle = await driver.get_display_state()
    assert "job" not in idle


# --------------------------------------------------------------- secrets


async def test_secrets_never_leak(printer_api, make_driver, caplog):
    api = FakePrusaLink()
    api.digest = True
    driver, events = make_driver(api)
    driver.enable_debug_log()
    with caplog.at_level(logging.DEBUG):
        await driver.refresh_status()
        api.offline = True
        await driver.refresh_status()
    blob = repr(driver.health()) + repr(driver.get_debug_log()) + repr(events) + caplog.text
    assert PASSWORD not in blob and API_KEY not in blob


def test_client_sanitizes_secrets_in_error_text():
    client = PrusaLinkClient("http://p", password=PASSWORD, api_key=API_KEY)
    text = client.sanitize(f"boom {PASSWORD} and {API_KEY}")
    assert PASSWORD not in text and API_KEY not in text
    error = client._transport_error(httpx.ConnectError(f"cannot reach with {PASSWORD}"))
    assert PASSWORD not in str(error)
    assert isinstance(error, PrusaLinkError)


async def test_debug_log_off_by_default(printer_api, make_driver):
    driver, _events = make_driver()
    await driver.refresh_status()
    assert driver.get_debug_log() == []
