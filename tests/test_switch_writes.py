"""Regressions for settings-backed switch writes and 0x95 correlation."""

import asyncio
import os
import sys
from binascii import crc_hqx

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
from delonghi_primadonna.const import PARAM_SWITCHES  # noqa: E402
from delonghi_primadonna.const import SWITCH_BIT_CUP_LIGHT  # noqa: E402
from delonghi_primadonna.const import SWITCH_BIT_ENERGY_SAVE  # noqa: E402
from delonghi_primadonna.const import SWITCH_BIT_SOUNDS  # noqa: E402
from delonghi_primadonna.device import DelongiPrimadonna  # noqa: E402
from delonghi_primadonna.switch import (  # noqa: E402
    DelongiPrimadonnaCupLightSwitch, DelongiPrimadonnaPowerSaveSwitch,
    DelongiPrimadonnaSoundsSwitch)

CONFIG = {
    "mac": "00:11:22:33:44:55",
    "model": "TEST",
    "name": "TEST",
}


class FakeBus:
    def __init__(self):
        self.events = []

    def async_fire(self, event_type, data=None):
        self.events.append((event_type, data))


class FakeHass:
    def __init__(self):
        self.created_tasks = []
        self.background_tasks = []
        self.bus = FakeBus()

    def async_create_task(self, coro):
        task = asyncio.create_task(coro)
        self.created_tasks.append(task)
        return task

    def async_create_background_task(self, coro, _name):
        task = asyncio.create_task(coro)
        self.background_tasks.append(task)
        return task


def build_frame(payload: list[int]) -> bytes:
    """Append CRC-16/CCITT-FALSE to a response payload without CRC bytes."""
    body = bytearray(payload)
    crc = crc_hqx(body, 0x1D0F).to_bytes(2, byteorder="big")
    return bytes(body + crc)


def make_monitor_v2_frame(status: int = 7) -> bytes:
    """Build a valid 0x75 MonitorDataV2 frame."""
    return build_frame([
        0xD0, 0x11, 0x75, 0x0F,
        0x00, 0x00, 0x00, 0x00, 0x00,
        status, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00,
    ])


def make_parameter_frame(param: int, low_byte: int) -> bytes:
    """Build a valid 0x95 parameter read reply frame."""
    return build_frame([
        0xD0, 0x0B, 0x95, 0x0F,
        (param >> 8) & 0xFF, param & 0xFF,
        0x00, 0x00, 0x00, low_byte,
    ])


def make_write_ack_frame(param: int = PARAM_SWITCHES) -> bytes:
    """Build a valid 0x90 parameter write acknowledgement frame."""
    return build_frame([
        0xD0, 0x07, 0x90, 0x0F,
        (param >> 8) & 0xFF, param & 0xFF,
    ])


class DelayedSettingsClient:
    """Fake BLE client that can hold a 0x95 reply and record 0x90 writes."""

    is_connected = True

    def __init__(self, device: DelongiPrimadonna, initial_byte: int):
        self.device = device
        self.initial_byte = initial_byte
        self.read_started = asyncio.Event()
        self.release_read = asyncio.Event()
        self.sent_frames: list[bytes] = []
        self.written_settings: list[int] = []
        self._reply_tasks: list[asyncio.Task] = []

    async def write_gatt_char(self, _characteristic, data):
        frame = bytes(data)
        self.sent_frames.append(frame)
        cmd_id = frame[2]
        if cmd_id == 0x95:
            self.read_started.set()
            self._reply_tasks.append(
                asyncio.create_task(self._send_delayed_read_reply())
            )
        elif cmd_id == 0x90:
            self.written_settings.append(frame[9])
            self._reply_tasks.append(
                asyncio.create_task(
                    self.device._process_raw_data(None, make_write_ack_frame())
                )
            )

    async def _send_delayed_read_reply(self):
        await self.release_read.wait()
        await self.device._process_raw_data(
            None,
            make_parameter_frame(PARAM_SWITCHES, self.initial_byte),
        )

    async def disconnect(self):
        self.is_connected = False


async def test_delayed_read_preserves_unrelated_bits_for_all_three_switches():
    """Delayed 0x95 reply must complete before 0x90 applies the single bit.

    For initial bytes 0xB5 (cup light off), 0xB9 (sounds off) and 0xAD
    (energy save off), turning on the missing setting while the initial
    background 0x95 read is still pending must send 0xBD and leave all
    other bits intact.
    """
    cases = [
        (0xB5, DelongiPrimadonnaCupLightSwitch),
        (0xB9, DelongiPrimadonnaSoundsSwitch),
        (0xAD, DelongiPrimadonnaPowerSaveSwitch),
    ]

    for initial_byte, switch_cls in cases:
        hass = FakeHass()
        device = DelongiPrimadonna(CONFIG, hass)
        client = DelayedSettingsClient(device, initial_byte)
        device._client = client
        device.connected = True

        # Machine reports status 7 (awake)
        await device._process_raw_data(None, make_monitor_v2_frame(status=7))
        assert device._in_standby is False
        assert device._switches_raw is None

        switch = switch_cls(device, hass)

        # Entity update returns immediately while scheduling background 0x95
        await switch.async_update()
        await asyncio.wait_for(client.read_started.wait(), timeout=1)
        assert device._switches_task is not None
        assert not device._switches_task.done()

        # Turn on the switch while the 0x95 reply is still held
        await switch.async_turn_on()
        await asyncio.sleep(0)
        assert client.written_settings == []

        # Release the 0x95 reply; the queued 0x90 write must build on it
        client.release_read.set()
        await asyncio.gather(
            *hass.background_tasks,
            *hass.created_tasks,
            *client._reply_tasks,
        )

        assert client.written_settings == [0xBD], (
            f"For initial 0x{initial_byte:02x}, expected [0xBD], "
            f"got {[hex(v) for v in client.written_settings]}"
        )
        assert device._switches_raw == 0xBD
        assert switch.is_on is True
        assert device.switches.cup_light is True
        assert device.switches.sounds is True
        assert device.switches.energy_save is True


async def test_fresh_read_matches_0x95_param_0x3f_and_ignores_other_frames():
    """Fresh read before write must wait for 0x95 param 0x3F specifically."""
    hass = FakeHass()
    device = DelongiPrimadonna(CONFIG, hass)

    class FilteringReadClient:
        is_connected = True

        def __init__(self):
            self.sent_cmd_ids: list[int] = []
            self.written_settings: list[int] = []
            self.tasks: list[asyncio.Task] = []

        async def write_gatt_char(self, _characteristic, data):
            frame = bytes(data)
            cmd_id = frame[2]
            self.sent_cmd_ids.append(cmd_id)
            if cmd_id == 0x95:
                self.tasks.append(asyncio.create_task(self._reply_sequence()))
            elif cmd_id == 0x90:
                self.written_settings.append(frame[9])
                self.tasks.append(
                    asyncio.create_task(
                        device._process_raw_data(None, make_write_ack_frame())
                    )
                )

        async def _reply_sequence(self):
            # Unrelated monitor frame must not release the 0x95 waiter
            await device._process_raw_data(
                None, make_monitor_v2_frame(status=7)
            )
            await asyncio.sleep(0)
            assert self.written_settings == []

            # Wrong parameter (0x3E instead of 0x3F) must also be ignored
            await device._process_raw_data(
                None, make_parameter_frame(0x3E, 0x00)
            )
            await asyncio.sleep(0)
            assert self.written_settings == []
            assert device._switches_raw is None

            # Real 0x95 reply for parameter 0x3F arrives
            await device._process_raw_data(
                None, make_parameter_frame(PARAM_SWITCHES, 0xB5)
            )

        async def disconnect(self):
            self.is_connected = False

    client = FilteringReadClient()
    device._client = client
    device.connected = True

    # Fresh start: no monitor frame yet and _switches_raw is None
    assert device._in_standby is None
    assert device._switches_raw is None

    await device.cup_light_on()
    await asyncio.gather(*client.tasks)

    assert client.sent_cmd_ids == [0x95, 0x90]
    assert client.written_settings == [0xBD]
    assert device._switches_raw == 0xBD
    assert device.switches.cup_light is True
    assert device.switches.sounds is True
    assert device.switches.energy_save is True


async def test_skips_write_when_fresh_0x3f_read_times_out():
    """Skip 0x90 if no confirmed 0x3F settings byte can be obtained."""
    hass = FakeHass()
    device = DelongiPrimadonna(CONFIG, hass)

    class UnansweredReadClient:
        is_connected = True

        def __init__(self):
            self.sent_cmd_ids: list[int] = []
            self.tasks: list[asyncio.Task] = []

        async def write_gatt_char(self, _characteristic, data):
            frame = bytes(data)
            self.sent_cmd_ids.append(frame[2])
            if frame[2] == 0x95:
                # Only send an unrelated monitor packet, never 0x95/0x3F
                self.tasks.append(
                    asyncio.create_task(
                        device._process_raw_data(
                            None, make_monitor_v2_frame(status=0)
                        )
                    )
                )

        async def disconnect(self):
            self.is_connected = False

    client = UnansweredReadClient()
    device._client = client
    device.connected = True
    device.switches.cup_light = False

    original_wait_for = device_module.asyncio.wait_for

    async def fast_wait_for(awaitable, timeout):
        return await original_wait_for(awaitable, timeout=0.05)

    device_module.asyncio.wait_for = fast_wait_for
    try:
        switch = DelongiPrimadonnaCupLightSwitch(device, hass)
        await switch.async_turn_on()
        await asyncio.gather(*hass.created_tasks, *client.tasks)
    finally:
        device_module.asyncio.wait_for = original_wait_for

    assert client.sent_cmd_ids == [0x95]
    assert device._switches_raw is None
    assert device.switches.cup_light is False
    assert switch.is_on is False


async def test_back_to_back_writes_preserve_both_bits_and_unmanaged_bits():
    """Two queued writes behind a delayed 0x95 read must compose cleanly."""
    hass = FakeHass()
    device = DelongiPrimadonna(CONFIG, hass)
    # Unmanaged bits 0xA1 set; all three managed bits (0x04, 0x08, 0x10) clear
    client = DelayedSettingsClient(device, initial_byte=0xA1)
    device._client = client
    device.connected = True

    await device._process_raw_data(None, make_monitor_v2_frame(status=7))
    cup_light = DelongiPrimadonnaCupLightSwitch(device, hass)
    sounds = DelongiPrimadonnaSoundsSwitch(device, hass)

    await cup_light.async_update()
    await asyncio.wait_for(client.read_started.wait(), timeout=1)

    await cup_light.async_turn_on()
    await sounds.async_turn_on()
    await asyncio.sleep(0)
    assert client.written_settings == []

    client.release_read.set()
    await asyncio.gather(
        *hass.background_tasks,
        *hass.created_tasks,
        *client._reply_tasks,
    )

    assert client.written_settings == [
        0xA1 | SWITCH_BIT_CUP_LIGHT,
        0xA1 | SWITCH_BIT_CUP_LIGHT | SWITCH_BIT_SOUNDS,
    ]
    assert device._switches_raw == (
        0xA1 | SWITCH_BIT_CUP_LIGHT | SWITCH_BIT_SOUNDS
    )
    assert device.switches.cup_light is True
    assert device.switches.sounds is True
    assert device.switches.energy_save is False


async def test_turn_off_only_clears_requested_bit():
    """Turning off one switch clears only its bit on the confirmed byte."""
    hass = FakeHass()
    device = DelongiPrimadonna(CONFIG, hass)
    client = DelayedSettingsClient(device, initial_byte=0xBD)
    client.release_read.set()
    device._client = client
    device.connected = True

    await device.energy_save_off()
    await asyncio.gather(*client._reply_tasks)

    assert client.written_settings == [0xBD & ~SWITCH_BIT_ENERGY_SAVE]
    assert device._switches_raw == 0xAD
    assert device.switches.energy_save is False
    assert device.switches.cup_light is True
    assert device.switches.sounds is True


async def test_parameter_correlation_matches_only_expected_parameter():
    """0x95 waiter only triggers on a valid 0x95 reply for expected param."""
    device = DelongiPrimadonna(CONFIG, None)

    async def no_event(_value):
        return None

    device._event_trigger = no_event
    device._expected_parameter = PARAM_SWITCHES
    device._response_event = asyncio.Event()

    # Monitor packet does not release 0x95 waiter
    await device._handle_data(None, make_monitor_v2_frame(status=7))
    assert not device._response_event.is_set()

    # Short 0x95 packet does not release waiter
    await device._handle_data(
        None, bytes([0xD0, 0x05, 0x95, 0x0F, 0x00, 0x3F])
    )
    assert not device._response_event.is_set()

    # Wrong parameter 0x3E does not release waiter
    await device._handle_data(None, make_parameter_frame(0x3E, 0xFF))
    assert not device._response_event.is_set()
    assert device._switches_raw is None

    # Exact parameter 0x3F releases waiter and updates _switches_raw
    await device._handle_data(
        None, make_parameter_frame(PARAM_SWITCHES, 0xB5)
    )
    assert device._response_event.is_set()
    assert device._switches_raw == 0xB5


async def test_late_0x95_reply_without_active_waiter_is_ignored():
    """Late 0x95 replies without an active waiter must not clobber state."""
    device = DelongiPrimadonna(CONFIG, None)

    async def no_event(_value):
        return None

    device._event_trigger = no_event
    device._apply_switches_raw(0xBD)
    device._expected_parameter = None

    await device._handle_data(
        None, make_parameter_frame(PARAM_SWITCHES, 0x81)
    )

    assert device._switches_raw == 0xBD
    assert device.switches.cup_light is True
    assert device.switches.sounds is True
    assert device.switches.energy_save is True


async def test_unconfirmed_write_invalidates_cached_settings_byte():
    """Unconfirmed 0x90 clears _switches_raw so the next write reads fresh."""
    hass = FakeHass()
    device = DelongiPrimadonna(CONFIG, hass)

    class UnconfirmedFirstWriteClient:
        is_connected = True

        def __init__(self):
            self.sent_cmd_ids: list[int] = []
            self.written_settings: list[int] = []
            self.read_byte = 0xBD
            self.reply_to_write = False
            self.tasks: list[asyncio.Task] = []

        async def write_gatt_char(self, _characteristic, data):
            frame = bytes(data)
            self.sent_cmd_ids.append(frame[2])
            if frame[2] == 0x95:
                self.tasks.append(
                    asyncio.create_task(
                        device._process_raw_data(
                            None,
                            make_parameter_frame(
                                PARAM_SWITCHES, self.read_byte
                            ),
                        )
                    )
                )
            elif frame[2] == 0x90:
                self.written_settings.append(frame[9])
                if self.reply_to_write:
                    self.tasks.append(
                        asyncio.create_task(
                            device._process_raw_data(
                                None, make_write_ack_frame()
                            )
                        )
                    )

        async def disconnect(self):
            self.is_connected = False

    client = UnconfirmedFirstWriteClient()
    device._client = client
    device.connected = True
    device._apply_switches_raw(0xB5)

    original_wait_for = device_module.asyncio.wait_for

    async def fast_wait_for(awaitable, timeout):
        return await original_wait_for(awaitable, timeout=0.05)

    device_module.asyncio.wait_for = fast_wait_for
    try:
        # First write gets no reply; machine applied 0xBD anyway
        await device.cup_light_on()
        assert device._switches_raw is None
        assert client.written_settings == [0xBD]

        # Next write must issue a fresh 0x95 read (gets 0xBD) before writing
        client.reply_to_write = True
        await device.energy_save_off()
        await asyncio.gather(*client.tasks)
    finally:
        device_module.asyncio.wait_for = original_wait_for

    assert client.sent_cmd_ids == [0x90, 0x95, 0x90]
    assert client.written_settings == [0xBD, 0xAD]
    assert device._switches_raw == 0xAD
    assert device.switches.cup_light is True
    assert device.switches.energy_save is False


async def test_sibling_switches_refresh_when_settings_byte_updates():
    """All registered settings-backed switches refresh when 0x3F updates."""
    hass = FakeHass()
    device = DelongiPrimadonna(CONFIG, hass)
    client = DelayedSettingsClient(device, initial_byte=0xB5)
    client.release_read.set()
    device._client = client
    device.connected = True

    cup_light = DelongiPrimadonnaCupLightSwitch(device, hass)
    sounds = DelongiPrimadonnaSoundsSwitch(device, hass)
    power_save = DelongiPrimadonnaPowerSaveSwitch(device, hass)

    updates: dict[str, list[bool]] = {
        "cup_light": [],
        "sounds": [],
        "power_save": [],
    }
    for key, entity in (
        ("cup_light", cup_light),
        ("sounds", sounds),
        ("power_save", power_save),
    ):
        entity.entity_id = f"switch.test_{key}"

        async def _no_last_state():
            return None

        entity.async_get_last_state = _no_last_state
        entity.async_write_ha_state = (
            lambda k=key, e=entity: updates[k].append(e.is_on)
        )
        await entity.async_added_to_hass()

    # Toggling cup_light triggers a fresh 0x95 read (0xB5) then writes 0xBD;
    # all sibling switches must receive the refreshed state immediately.
    await cup_light.async_turn_on()
    await asyncio.gather(*hass.created_tasks, *client._reply_tasks)

    assert updates["cup_light"][-1] is True
    assert updates["sounds"][-1] is True
    assert updates["power_save"][-1] is True
    assert device._switches_raw == 0xBD

    # Unsubscribing on removal stops further callbacks
    await sounds.async_will_remove_from_hass()
    prev_count = len(updates["sounds"])
    device._apply_switches_raw(0x81)
    assert len(updates["sounds"]) == prev_count


async def main():
    await test_delayed_read_preserves_unrelated_bits_for_all_three_switches()
    await test_fresh_read_matches_0x95_param_0x3f_and_ignores_other_frames()
    await test_skips_write_when_fresh_0x3f_read_times_out()
    await test_back_to_back_writes_preserve_both_bits_and_unmanaged_bits()
    await test_turn_off_only_clears_requested_bit()
    await test_parameter_correlation_matches_only_expected_parameter()
    await test_late_0x95_reply_without_active_waiter_is_ignored()
    await test_unconfirmed_write_invalidates_cached_settings_byte()
    await test_sibling_switches_refresh_when_settings_byte_updates()


if __name__ == "__main__":
    asyncio.run(main())
