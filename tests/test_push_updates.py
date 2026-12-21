"""Entities update as soon as the machine replies, and the status is
requested every few seconds while a beverage is being made."""

import asyncio
import os
import sys
from types import SimpleNamespace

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
from delonghi_primadonna.binary_sensor import \
    DelongiPrimadonnaDispensingSensor  # noqa: E402
from delonghi_primadonna.const import DEBUG  # noqa: E402
from delonghi_primadonna.device import (  # noqa: E402
    FAST_STATUS_AFTER_DISPENSING, FAST_STATUS_AFTER_START, DelongiPrimadonna,
    _build_stop_command)

CONFIG = {
    "mac": "00:11:22:33:44:55",
    "model": "TEST",
    "name": "TEST",
}

RISTRETTO_START = [0x0D, 0x13, 0x83, 0xF0, 0x01, 0x01, 0x00, 0x00,
                   0x01, 0x00, 0x32, 0x02, 0x05, 0x04, 0x01, 0x08,
                   0x00, 0x06, 0x00, 0x00]


class FakeHass:
    def __init__(self):
        self.background_tasks = []

    def async_create_background_task(self, coro, _name):
        task = asyncio.create_task(coro)
        self.background_tasks.append(task)
        return task


class RecordingClient:
    is_connected = True

    def __init__(self):
        self.writes = []

    async def write_gatt_char(self, _characteristic, message):
        self.writes.append(bytes(message))


class Clock:
    """Stands in for time.monotonic() in the device module only.

    Patching time.monotonic itself would also move the event loop's clock.
    """

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def monitor_v2(status: int, sub_status: int = 0,
               percentage: int = 0) -> bytes:
    """Build a 0x75 monitor frame with the fields under test."""
    data = bytearray(16)
    data[0] = 0xD0
    data[1] = 0x12
    data[2] = 0x75
    data[9] = status
    data[10] = sub_status
    data[11] = percentage
    return bytes(data)


def make_device(hass=None, client=None):
    device = DelongiPrimadonna(CONFIG, hass)
    # The event bus is not what these tests are about.

    async def no_event(_value):
        return None

    device._event_trigger = no_event
    if client is not None:
        device._client = client

        async def fake_connect():
            return None

        device._connect = fake_connect
    return device


async def no_reply(awaitable, timeout):
    """No machine to answer, so skip the 10 s reply wait."""
    awaitable.close()
    raise TimeoutError


async def test_monitor_frame_notifies_listeners():
    device = make_device()
    calls = []
    remove = device.add_listener(lambda: calls.append(device.is_dispensing))

    await device._handle_data(None, monitor_v2(7, 4, 30))
    assert calls == [True]

    remove()
    await device._handle_data(None, monitor_v2(7, 0, 0))
    assert calls == [True]


async def test_unrelated_frame_does_not_notify():
    device = make_device()
    calls = []
    device.add_listener(lambda: calls.append(1))

    # A profile change reply carries no entity state of its own.
    await device._handle_data(None, bytes([0xD0, 0x07, 0xA9, 0xF0, 1, 0,
                                           0, 0]))
    assert calls == []


async def test_failing_listener_does_not_stop_the_others():
    device = make_device()
    calls = []

    def broken():
        raise RuntimeError("boom")

    device.add_listener(broken)
    device.add_listener(lambda: calls.append(1))

    await device._handle_data(None, monitor_v2(7))
    assert calls == [1]
    assert device.status is not None


async def test_entity_writes_its_state_on_device_update():
    device = make_device()
    sensor = DelongiPrimadonnaDispensingSensor(device, None)
    written = []
    sensor.async_write_ha_state = lambda: written.append(sensor.is_on)

    await sensor.async_added_to_hass()
    await device._handle_data(None, monitor_v2(10, 0, 20))
    assert written == [True]

    # Removing the entity removes the listener.
    for remove in sensor._on_remove or []:
        remove()
    await device._handle_data(None, monitor_v2(7))
    assert written == [True]


async def test_beverage_start_requests_fast_status(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", no_reply)
    clock = Clock()
    monkeypatch.setattr(device_module, "time",
                        SimpleNamespace(monotonic=clock))
    device = make_device(client=RecordingClient())

    await device.send_command(RISTRETTO_START, retries=1)

    assert device._fast_status_until == clock.now + FAST_STATUS_AFTER_START


async def test_other_commands_do_not_request_fast_status(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", no_reply)
    device = make_device(client=RecordingClient())

    await device.send_command(list(DEBUG), retries=1)
    await device.send_command(_build_stop_command(0x01), retries=1)

    assert device._fast_status_until == 0.0


async def test_dispensing_frame_requests_fast_status(monkeypatch):
    """Beverages started at the machine or in the app are covered too."""
    clock = Clock()
    monkeypatch.setattr(device_module, "time",
                        SimpleNamespace(monotonic=clock))
    device = make_device()

    await device._handle_data(None, monitor_v2(7))
    assert device._fast_status_until == 0.0

    await device._handle_data(None, monitor_v2(7, 4, 50))
    assert (device._fast_status_until
            == clock.now + FAST_STATUS_AFTER_DISPENSING)


async def test_dispensing_does_not_shorten_the_start_window(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(device_module, "time",
                        SimpleNamespace(monotonic=clock))
    device = make_device()

    device._request_fast_status(FAST_STATUS_AFTER_START)
    await device._handle_data(None, monitor_v2(7, 4, 50))

    assert device._fast_status_until == clock.now + FAST_STATUS_AFTER_START


async def test_fast_status_polls_until_the_window_ends(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(device_module, "time",
                        SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(device_module, "FAST_STATUS_INTERVAL", 0)
    hass = FakeHass()
    device = make_device(hass)
    polls = []

    async def get_device_name():
        polls.append(clock.now)
        # Each status request takes the clock 4 s further.
        clock.now += 4

    device.get_device_name = get_device_name
    device._request_fast_status(10)
    task = device._fast_status_task
    # A second request while it runs does not start another task.
    device._request_fast_status(10)
    assert device._fast_status_task is task

    await asyncio.wait_for(task, 1)

    # Requests at +0, +4 and +8 s; at +12 s the 10 s window is over.
    assert polls == [1000.0, 1004.0, 1008.0]
    assert len(hass.background_tasks) == 1
    # The slow poll counts the fast ones and does not add one right after.
    assert device._last_status_request == 1008.0


async def test_fast_status_is_cancelled_on_unload(monkeypatch):
    monkeypatch.setattr(device_module, "FAST_STATUS_INTERVAL", 3600)
    hass = FakeHass()
    device = make_device(hass)

    device._request_fast_status(FAST_STATUS_AFTER_START)
    task = device._fast_status_task
    await asyncio.sleep(0)

    await device.cancel_status_update()

    assert task.cancelled()
    assert device._fast_status_task is None
    assert device._fast_status_until == 0.0
