"""Regression tests for the statistics back-off and interval option.

Background: a PrimaDonna Class (ECAM556.75.MS) stopped answering the
statistics range that starts at parameter 100. The batch aborted on that
first range every minute, so no counter updated any more, and every attempt
logged a timeout warning.
"""

import asyncio
import os
import sys
import time

import pytest

sys.path.append(
    os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "custom_components",
        )
    )
)

import delonghi_primadonna.device as device_module  # noqa: E402
from delonghi_primadonna.const import CONF_STATISTICS_INTERVAL  # noqa: E402
from delonghi_primadonna.device import (  # noqa: E402
    DEFAULT_STATISTICS_INTERVAL, MAX_STATISTICS_INTERVAL,
    MIN_STATISTICS_INTERVAL, STATISTICS_RANGE_BACKOFF,
    STATISTICS_RANGE_MAX_BACKOFF, DelongiPrimadonna)
from delonghi_primadonna import config_flow  # noqa: E402
from homeassistant import config_entries  # noqa: E402

CONFIG = {
    "mac": "00:11:22:33:44:55",
    "model": "TEST",
    "name": "TEST",
}

# Spelled out rather than derived from STATISTICS_RANGES, so a range
# dropped from the table by mistake fails the tests.
ALL_STARTS = [100, 110, 3000, 3017, 3077]


class FakeHass:
    def __init__(self):
        self.background_tasks = []

    def async_create_background_task(self, coro, _name):
        task = asyncio.create_task(coro)
        self.background_tasks.append(task)
        return task


def make_device(hass=None):
    return DelongiPrimadonna(CONFIG, hass)


async def no_sleep(_delay):
    return None


async def run_batch(device):
    """Run one statistics batch, ignoring the throttle and the 0.3 s gaps."""
    # Relative to now: time.monotonic() may be close to 0 on a fresh host.
    device._last_stats_request = time.monotonic() - 10 ** 6
    original_sleep = device_module.asyncio.sleep
    device_module.asyncio.sleep = no_sleep
    try:
        await device.update_statistics()
    finally:
        device_module.asyncio.sleep = original_sleep


def fake_statistics(device, calls, silent=(), link_down=False):
    """Answer every range except those in ``silent``, which time out."""

    async def get_statistics(start_index, count):
        calls.append(start_index)
        if link_down:
            device._last_send_timed_out = False
            return False
        if start_index in silent:
            device._last_send_timed_out = True
            return False
        device._last_send_timed_out = False
        return True

    device.get_statistics = get_statistics


async def test_silent_range_no_longer_stops_the_batch():
    device = make_device()
    calls = []
    fake_statistics(device, calls, silent={100})

    await run_batch(device)

    assert calls == ALL_STARTS


async def test_link_failure_still_stops_the_batch():
    device = make_device()
    calls = []
    fake_statistics(device, calls, link_down=True)

    await run_batch(device)

    assert calls == [100]


async def test_silent_range_is_paused_after_two_timeouts():
    device = make_device()
    calls = []
    fake_statistics(device, calls, silent={100})

    await run_batch(device)
    await run_batch(device)
    calls.clear()
    await run_batch(device)

    assert 100 not in calls
    assert calls == ALL_STARTS[1:]
    remaining = device._range_paused_until[100] - time.monotonic()
    assert STATISTICS_RANGE_BACKOFF - 5 < remaining <= (
        STATISTICS_RANGE_BACKOFF
    )


async def test_pause_doubles_and_is_capped():
    device = make_device()
    for _ in range(2):
        device._statistics_range_timed_out(100)
    first = device._range_paused_until[100] - time.monotonic()
    device._statistics_range_timed_out(100)
    second = device._range_paused_until[100] - time.monotonic()
    for _ in range(20):
        device._statistics_range_timed_out(100)
    capped = device._range_paused_until[100] - time.monotonic()

    assert abs(second - 2 * first) < 5
    assert STATISTICS_RANGE_MAX_BACKOFF - 5 < capped <= (
        STATISTICS_RANGE_MAX_BACKOFF
    )


async def test_paused_range_is_retried_after_pause_and_reset_on_reply():
    device = make_device()
    calls = []
    fake_statistics(device, calls, silent={100})
    await run_batch(device)
    await run_batch(device)

    # Pause over, and the machine answers again.
    device._range_paused_until[100] = time.monotonic() - 1
    calls.clear()
    fake_statistics(device, calls)
    await run_batch(device)

    assert calls == ALL_STARTS
    assert 100 not in device._range_failures
    assert 100 not in device._range_paused_until


async def test_single_timeout_does_not_pause():
    device = make_device()
    device._statistics_range_timed_out(3000)

    assert device._range_failures[3000] == 1
    assert 3000 not in device._range_paused_until


async def test_statistics_interval_is_used_and_clamped():
    device = make_device()
    assert device.statistics_interval == DEFAULT_STATISTICS_INTERVAL

    device.set_statistics_interval(5)
    assert device.statistics_interval == MIN_STATISTICS_INTERVAL
    device.set_statistics_interval(10 ** 9)
    assert device.statistics_interval == MAX_STATISTICS_INTERVAL
    device.set_statistics_interval(1200.0)
    assert device.statistics_interval == 1200
    device.set_statistics_interval("nonsense")
    assert device.statistics_interval == DEFAULT_STATISTICS_INTERVAL


def stub_statistics_update(device, runs):
    """Replace the batch so scheduling can be tested without BLE."""

    async def update_statistics():
        runs.append(time.monotonic())

    device.update_statistics = update_statistics


async def test_schedule_statistics_respects_configured_interval():
    hass = FakeHass()
    device = make_device(hass)
    runs = []
    stub_statistics_update(device, runs)
    # Not the default, so a hard-coded threshold would be caught.
    device.set_statistics_interval(300)

    device._last_stats_request = time.monotonic() - 240
    device.schedule_statistics_update()
    assert hass.background_tasks == []

    device._last_stats_request = time.monotonic() - 360
    device.schedule_statistics_update()
    await asyncio.gather(*hass.background_tasks)
    assert len(runs) == 1


async def test_first_batch_is_not_throttled_by_host_uptime():
    hass = FakeHass()
    device = make_device(hass)
    runs = []
    stub_statistics_update(device, runs)

    original_monotonic = device_module.time.monotonic
    device_module.time.monotonic = lambda: 5.0  # host booted 5 s ago
    try:
        device.schedule_statistics_update()
    finally:
        device_module.time.monotonic = original_monotonic
    await asyncio.gather(*hass.background_tasks)

    assert len(runs) == 1


async def test_options_flow_is_registered():
    """Home Assistant only offers options if the flow class overrides it."""
    assert (
        config_flow.ConfigFlow.async_get_options_flow
        is not config_entries.ConfigFlow.async_get_options_flow
    )
    handler = config_flow.ConfigFlow.async_get_options_flow(FakeEntry({}))
    assert isinstance(handler, config_flow.OptionsFlowHandler)


class FakeEntry:
    def __init__(self, options):
        self.options = options


@pytest.mark.parametrize(
    "options, shown",
    [
        ({}, DEFAULT_STATISTICS_INTERVAL),
        ({CONF_STATISTICS_INTERVAL: 300}, 300),
    ],
)
async def test_options_form_opens_and_saves(options, shown):
    """The form must open on every supported Home Assistant version.

    The handler is used as created, without ``config_entry``: the options
    flow of Home Assistant 2023.7 does not provide it.
    """
    handler = config_flow.ConfigFlow.async_get_options_flow(
        FakeEntry(options)
    )

    form = await handler.async_step_init()

    assert form["type"] == "form"
    assert form["step_id"] == "init"
    assert form["data_schema"]({}) == {CONF_STATISTICS_INTERVAL: shown}

    result = await handler.async_step_init({CONF_STATISTICS_INTERVAL: 600})

    assert result["type"] == "create_entry"
    assert result["data"] == {CONF_STATISTICS_INTERVAL: 600}


async def test_statistics_timeout_is_logged_at_debug(caplog):
    device = make_device()
    device.connected = True
    device._client = type("C", (), {"is_connected": True})()

    async def fake_write(*_args, **_kwargs):
        return None

    device._client.write_gatt_char = fake_write

    original_wait_for = device_module.asyncio.wait_for

    async def instant_timeout(awaitable, timeout):
        if hasattr(awaitable, "close"):
            awaitable.close()
        raise asyncio.TimeoutError

    device_module.asyncio.wait_for = instant_timeout
    try:
        with caplog.at_level("DEBUG", logger=device_module.__name__):
            result = await device.get_statistics(100, 10)
    finally:
        device_module.asyncio.wait_for = original_wait_for

    assert result is False
    assert device._last_send_timed_out is True
    timeouts = [r for r in caplog.records if "Timeout waiting" in r.message]
    assert timeouts and all(r.levelname == "DEBUG" for r in timeouts)


def monitor_frame(status):
    """Build a 0x75 frame with the given machine status (0 = standby)."""
    frame = bytearray(19)
    frame[0], frame[1], frame[2] = 0xD0, 0x12, 0x75
    frame[9] = status
    return bytes(frame)


def receive_status(device, status):
    """Feed a machine status through the real frame parser."""
    frame = monitor_frame(status)
    device._handle_monitor_data(
        device_module.parse_monitor_data(frame), 0x75, frame
    )


async def test_waking_up_clears_pauses_collected_in_standby():
    hass = FakeHass()
    device = make_device(hass)
    calls = []
    receive_status(device, 0)
    for start in ALL_STARTS:
        for _ in range(2):
            device._statistics_range_timed_out(start)
    assert set(device._range_paused_until) == set(ALL_STARTS)

    calls.clear()
    fake_statistics(device, calls)
    receive_status(device, 7)

    # Due at once, although the last batch has only just run.
    original_sleep = device_module.asyncio.sleep
    device_module.asyncio.sleep = no_sleep
    try:
        device.schedule_statistics_update()
        await asyncio.gather(*hass.background_tasks)
    finally:
        device_module.asyncio.sleep = original_sleep
    assert calls == ALL_STARTS


async def test_status_frames_without_wake_up_keep_the_pause():
    device = make_device()
    receive_status(device, 7)
    for _ in range(2):
        device._statistics_range_timed_out(100)
    last_request = device._last_stats_request = time.monotonic()

    receive_status(device, 7)  # still on
    receive_status(device, 0)  # going to standby
    receive_status(device, 0)  # still in standby

    assert 100 in device._range_paused_until
    assert device._last_stats_request == last_request


async def test_pause_warns_only_while_the_machine_is_on(caplog):
    for status, level in ((0, "DEBUG"), (7, "WARNING")):
        device = make_device()
        receive_status(device, status)
        caplog.clear()
        with caplog.at_level("DEBUG", logger=device_module.__name__):
            for _ in range(2):
                device._statistics_range_timed_out(100)
        paused = [r for r in caplog.records if "not asking" in r.message]
        assert [r.levelname for r in paused] == [level]
