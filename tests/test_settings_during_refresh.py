"""A settings change must preserve the other bits of parameter 0x3f."""

import asyncio
import sys
from binascii import crc_hqx
from pathlib import Path

import pytest
from homeassistant.exceptions import HomeAssistantError

sys.path.append(str(Path(__file__).resolve().parents[1] / "custom_components"))

from delonghi_primadonna import device as device_module  # noqa: E402
from delonghi_primadonna.device import DelongiPrimadonna  # noqa: E402
from delonghi_primadonna.switch import (  # noqa: E402
    DelongiPrimadonnaCupLightSwitch, DelongiPrimadonnaPowerSaveSwitch,
    DelongiPrimadonnaSoundsSwitch)


def frame(body):
    assert len(body) + 1 == body[1]
    return body + crc_hqx(body, 0x1D0F).to_bytes(2, "big")


READY = frame(bytes.fromhex("d0 12 75 0f 01 05 00 00 00 07") + bytes(7))


def settings(value, parameter=0x3F):
    return frame(bytes([0xD0, 11, 0x95, 15, 0, parameter, 0, 0, 0, value]))


class FakeHass:
    def __init__(self):
        self.tasks = []

    def async_create_task(self, coro, *args, **kwargs):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    async_create_background_task = async_create_task


class ObservedLock(asyncio.Lock):
    """Signal when a command queues behind the pending settings read."""

    def __init__(self):
        super().__init__()
        self.waiting = asyncio.Event()

    async def acquire(self):
        if self.locked():
            self.waiting.set()
        return await super().acquire()


class SettingsClient:
    """Fake machine with a controllable delay before its settings reply."""

    is_connected = True

    def __init__(self, initial, auto_reply=True):
        self.value = initial
        self.auto_reply = auto_reply
        self.read_started = asyncio.Event()
        self.commands = []
        self.writes = []
        self.hass = FakeHass()
        self.device = DelongiPrimadonna(
            {"mac": "00:11:22:33:44:55", "model": "0132217038",
             "name": "test"},
            self.hass,
        )
        self.device._client = self
        self.device.connected = True
        self.device._event_trigger = self.ignore_event

    async def ignore_event(self, value):
        pass

    async def receive(self, data):
        await self.device._process_raw_data(None, data)

    async def write_gatt_char(self, characteristic, data):
        assert frame(data[:-2]) == data
        assert data[4:6] == bytes.fromhex("00 3f")
        self.commands.append(data[2])
        if data[2] == 0x95:
            self.read_started.set()
            if self.auto_reply:
                await self.receive(settings(self.value))
        else:
            assert data[2] == 0x90
            self.value = data[9]
            self.writes.append(self.value)
            await self.receive(READY)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False], ids=["on", "off"])
@pytest.mark.parametrize(
    "switch_type,bit",
    [
        (DelongiPrimadonnaCupLightSwitch, 0x08),
        (DelongiPrimadonnaSoundsSwitch, 0x04),
        (DelongiPrimadonnaPowerSaveSwitch, 0x10),
    ],
    ids=["cup-light", "sounds", "energy-saving"],
)
async def test_preserve_other_settings_during_refresh(
    switch_type, bit, enabled
):
    initial = 0xBD & ~bit if enabled else 0xBD
    client = SettingsClient(initial, auto_reply=False)
    lock = client.device._lock = ObservedLock()
    switch = switch_type(client.device, client.hass)
    await client.receive(READY)

    # The entity update must return while the background read is pending.
    await asyncio.wait_for(switch.async_update(), timeout=1)
    await asyncio.wait_for(client.read_started.wait(), timeout=1)
    toggle = switch.async_turn_on if enabled else switch.async_turn_off
    action = asyncio.create_task(toggle())
    try:
        await asyncio.wait_for(lock.waiting.wait(), timeout=1)
        await client.receive(settings(initial))
        await asyncio.wait_for(action, timeout=1)
        await asyncio.wait_for(asyncio.gather(*client.hass.tasks), timeout=1)
    finally:
        action.cancel()
        await asyncio.gather(action, return_exceptions=True)
        await client.device.cancel_switches_update()

    assert client.commands == [0x95, 0x90]
    assert client.writes == [initial ^ bit]
    assert client.device._switches_raw == initial ^ bit
    assert switch.is_on is enabled


@pytest.mark.asyncio
async def test_explicit_change_needs_matching_read_even_before_first_status():
    client = SettingsClient(0xB5, auto_reply=False)
    action = asyncio.create_task(client.device.cup_light_on())
    try:
        await asyncio.wait_for(client.read_started.wait(), timeout=1)
        for other in (
            READY,
            settings(0, parameter=0x3E),
            frame(bytes.fromhex("d0 07 95 0f 00 3f")),
        ):
            await client.receive(other)
            assert not client.device._response_event.is_set()
        assert not client.writes
        await client.receive(settings(0xB5))
        await asyncio.wait_for(action, timeout=1)
    finally:
        action.cancel()
        await asyncio.gather(action, return_exceptions=True)
    assert client.writes == [0xBD]


@pytest.mark.asyncio
async def test_read_timeout_skips_write_and_allows_retry(monkeypatch):
    client = SettingsClient(0xB5, auto_reply=False)
    switch = DelongiPrimadonnaCupLightSwitch(client.device, client.hass)

    async def timeout(waiter, timeout):
        waiter.close()
        raise asyncio.TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "wait_for", timeout)
        with pytest.raises(HomeAssistantError):
            await switch.async_turn_on()
    assert client.commands == [0x95]
    assert not switch.is_on
    assert client.device._response_event is None
    client.auto_reply = True
    await switch.async_turn_on()
    assert client.commands == [0x95, 0x95, 0x90]
    assert client.writes == [0xBD]


@pytest.mark.asyncio
async def test_cancelled_refresh_cannot_authorize_a_later_write():
    client = SettingsClient(0xB5, auto_reply=False)
    await client.receive(READY)
    client.device.schedule_switches_update()
    await asyncio.wait_for(client.read_started.wait(), timeout=1)
    await client.device.cancel_switches_update()
    await client.receive(settings(0x81))  # late reply to the cancelled read
    client.auto_reply = True
    await client.device.cup_light_on()
    assert client.commands == [0x95, 0x95, 0x90]
    assert client.writes == [0xBD]


@pytest.mark.asyncio
async def test_two_changes_serialize_and_preserve_the_first_setting():
    client = SettingsClient(0xA1)
    await asyncio.wait_for(
        asyncio.gather(
            client.device.cup_light_on(),
            client.device.sound_alarm_on(),
        ),
        timeout=1,
    )
    assert client.commands == [0x95, 0x90, 0x95, 0x90]
    assert client.writes == [0xA9, 0xAD]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "current,writes", [(0xB5, [0xBD]), (0xBD, [])],
    ids=["other-bits-changed", "already-enabled"],
)
async def test_change_checks_settings_again_after_a_completed_poll(
    current, writes
):
    client = SettingsClient(0x81)
    await client.receive(READY)
    await client.device.update_switches()

    # A change at the machine need not wait for the next scheduled poll.
    client.value = current
    await client.device.cup_light_on()
    assert client.commands.count(0x95) == 2
    assert client.writes == writes
    assert client.device._switches_raw == 0xBD


@pytest.mark.asyncio
async def test_reconnect_requires_a_read_on_the_new_link(monkeypatch):
    client = SettingsClient(0x81)
    device = client.device
    await client.receive(READY)
    await device.update_switches()

    # A different setting changed while disconnected. Reconnect before
    # the next switch poll is due, as a status update would.
    device._client = None
    client.value = 0xB5

    async def connect(*args, **kwargs):
        return client

    async def subscribe(*args):
        pass

    monkeypatch.setattr(
        device_module.bluetooth, "async_ble_device_from_address",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(device_module, "establish_connection", connect)
    client.start_notify = subscribe
    await device._connect()
    await device.cup_light_on()
    assert client.commands == [0x95, 0x95, 0x90]
    assert client.writes == [0xBD]


@pytest.mark.asyncio
async def test_no_replay_after_ambiguous_write(monkeypatch):
    client = SettingsClient(0xB5)
    send = client.write_gatt_char

    async def fail_write(characteristic, data):
        if data[2] == 0x90:
            client.writes.append(data[9])
            raise TimeoutError
        await send(characteristic, data)

    async def disconnect():
        client.is_connected = False

    async def no_sleep(delay):
        pass

    client.write_gatt_char = fail_write
    client.disconnect = disconnect
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    with pytest.raises(HomeAssistantError):
        await client.device.cup_light_on()
    assert client.writes == [0xBD]
    assert not client.device.switches.cup_light
    assert client.device._client is None
