import asyncio
import logging
import os
import sys
import time
from binascii import crc_hqx

from bleak.exc import BleakError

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
from delonghi_primadonna.const import (AVAILABLE_PROFILES,  # noqa: E402
                                       BYTES_POWER,
                                       BYTES_STATISTICS_COMMAND, COFFE_ON)
from delonghi_primadonna.device import (STATUS_UPDATE_INTERVAL,  # noqa: E402
                                        SWITCHES_UPDATE_INTERVAL,
                                        DelongiPrimadonna, DeviceNotVisible)
from delonghi_primadonna.device_tracker import \
    DelongiPrimadonnaDeviceTracker  # noqa: E402
from delonghi_primadonna.sensor import \
    DelongiPrimadonnaStatusSensor  # noqa: E402
from delonghi_primadonna.switch import (  # noqa: E402
    DelongiPrimadonnaPowerSaveSwitch, DelongiPrimadonnaSoundsSwitch)

CONFIG = {
    "mac": "00:11:22:33:44:55",
    "model": "TEST",
    "name": "TEST",
}


class _CollectingHandler(logging.Handler):
    def __init__(self, sink):
        super().__init__(level=logging.DEBUG)
        self._sink = sink

    def emit(self, record):
        self._sink.append(record)


def make_device(hass=None):
    return DelongiPrimadonna(CONFIG, hass)


class FakeBus:
    def __init__(self):
        self.events = []
        self.background_events = []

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


class FakeConnectClient:
    def __init__(
        self,
        *,
        notify_error=None,
        block_notify=False,
    ):
        self.is_connected = True
        self.notify_error = notify_error
        self.block_notify = block_notify
        self.notify_started = asyncio.Event()
        self.notify_release = asyncio.Event()
        self.start_notify_calls = 0
        self.disconnect_calls = 0

    async def start_notify(self, _characteristic, _callback):
        self.start_notify_calls += 1
        self.notify_started.set()

        if self.notify_error is not None:
            raise self.notify_error

        if self.block_notify:
            await self.notify_release.wait()

    async def disconnect(self):
        self.disconnect_calls += 1
        self.is_connected = False


class FailingWriteClient:
    is_connected = True

    def __init__(self):
        self.disconnect_calls = 0

    async def write_gatt_char(
        self,
        _characteristic,
        _message,
    ):
        raise BleakError("write failed")

    async def disconnect(self):
        self.disconnect_calls += 1
        self.is_connected = False


async def run_with_fake_connection(device, client):
    original_lookup = (
        device_module.bluetooth.async_ble_device_from_address
    )
    original_establish = device_module.establish_connection

    fake_ble_device = object()

    def fake_lookup(_hass, _mac, connectable):
        assert connectable is True
        return fake_ble_device

    async def fake_establish(
        _client_class,
        ble_device,
        _name,
        max_attempts,
    ):
        assert ble_device is fake_ble_device
        assert max_attempts == 3
        return client

    device_module.bluetooth.async_ble_device_from_address = (
        fake_lookup
    )
    device_module.establish_connection = fake_establish

    try:
        await device._connect()
    finally:
        device_module.bluetooth.async_ble_device_from_address = (
            original_lookup
        )
        device_module.establish_connection = original_establish


async def test_connect_success():
    device = make_device()
    client = FakeConnectClient()

    await run_with_fake_connection(device, client)

    assert device._client is client
    assert device.connected is True
    assert client.start_notify_calls == 1
    assert client.disconnect_calls == 0
    assert device._connecting is False


async def test_connect_clears_receive_buffer_before_notifications():
    device = make_device()
    device._rx_buffer.extend(
        b"\\xd0\\x41\\xa2\\x0f\\x00"
    )
    client = FakeConnectClient()

    observed_buffer = None
    original_start_notify = client.start_notify

    async def inspecting_start_notify(
        characteristic,
        callback,
    ):
        nonlocal observed_buffer
        observed_buffer = bytes(device._rx_buffer)
        await original_start_notify(
            characteristic,
            callback,
        )

    client.start_notify = inspecting_start_notify

    await run_with_fake_connection(device, client)

    assert observed_buffer == b""
    assert device._rx_buffer == bytearray()


RX_TEST_PACKET = bytes.fromhex(
    "d0 41 a2 0f 00 64 2d 34 3b 42 49 50 57 5e 65 6c "
    "73 7a 81 88 8f 96 9d a4 ab b2 b9 c0 c7 ce d5 dc "
    "e3 ea f1 f8 ff 06 0d 14 1b 22 29 30 37 3e 45 4c "
    "53 5a 61 68 6f 76 7d 84 8b 92 99 a0 a7 ae b5 bc "
    "05 97"
)


async def test_receive_buffer_reassembles_fragmented_packet():
    device = make_device()
    handled_packets = []

    async def capture_packet(_sender, packet):
        handled_packets.append(bytes(packet))

    device._handle_data = capture_packet

    await device._process_raw_data(None, RX_TEST_PACKET[:20])

    assert handled_packets == []
    assert device._rx_buffer == bytearray(RX_TEST_PACKET[:20])

    await device._process_raw_data(None, RX_TEST_PACKET[20:])

    assert handled_packets == [RX_TEST_PACKET]
    assert device._rx_buffer == bytearray()


async def test_receive_buffer_discards_invalid_crc_packet():
    device = make_device()
    handled_packets = []

    assert device._has_valid_crc(RX_TEST_PACKET)

    corrupted_packet = bytearray(RX_TEST_PACKET)
    corrupted_packet[-1] ^= 0x01
    corrupted_packet = bytes(corrupted_packet)

    assert not device._has_valid_crc(corrupted_packet)

    device._expected_statistics_start = 100
    device._response_event = asyncio.Event()

    async def no_event(_value):
        return None

    device._event_trigger = no_event

    original_handle_data = device._handle_data

    async def capture_and_handle(sender, packet):
        handled_packets.append(bytes(packet))
        await original_handle_data(sender, packet)

    device._handle_data = capture_and_handle

    await device._process_raw_data(None, corrupted_packet)

    assert handled_packets == []
    assert not device._response_event.is_set()
    assert not device.statistics
    assert device._rx_buffer == bytearray()


async def test_receive_buffer_recovers_from_restarted_frame():
    device = make_device()
    handled_packets = []

    async def capture_packet(_sender, packet):
        handled_packets.append(bytes(packet))

    device._handle_data = capture_packet

    await device._process_raw_data(None, RX_TEST_PACKET[:20])

    assert handled_packets == []

    # Reproduce the live failure: after a 20-byte partial packet, the
    # device restarts transmission from the beginning of the same frame.
    await device._process_raw_data(None, RX_TEST_PACKET)

    assert handled_packets == [RX_TEST_PACKET]
    assert device._rx_buffer == bytearray()


async def test_notify_failure_disconnects_client():
    device = make_device()
    client = FakeConnectClient(
        notify_error=BleakError("notify failed")
    )

    try:
        await run_with_fake_connection(device, client)
    except BleakError:
        pass
    else:
        raise AssertionError(
            "_connect did not propagate start_notify failure"
        )

    assert client.disconnect_calls == 1
    assert device._client is None
    assert device.connected is False
    assert device._connecting is False


async def test_connect_cancellation_disconnects_client():
    device = make_device()
    client = FakeConnectClient(block_notify=True)

    original_lookup = (
        device_module.bluetooth.async_ble_device_from_address
    )
    original_establish = device_module.establish_connection

    fake_ble_device = object()

    def fake_lookup(_hass, _mac, connectable):
        assert connectable is True
        return fake_ble_device

    async def fake_establish(
        _client_class,
        ble_device,
        _name,
        max_attempts,
    ):
        assert ble_device is fake_ble_device
        assert max_attempts == 3
        return client

    device_module.bluetooth.async_ble_device_from_address = (
        fake_lookup
    )
    device_module.establish_connection = fake_establish

    task = asyncio.create_task(device._connect())

    try:
        await client.notify_started.wait()

        task.cancel()

        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError(
                "_connect did not propagate cancellation"
            )
    finally:
        device_module.bluetooth.async_ble_device_from_address = (
            original_lookup
        )
        device_module.establish_connection = original_establish

    assert client.disconnect_calls == 1
    assert device._client is None
    assert device._connecting is False


async def test_write_bleak_error_disconnects_client():
    device = make_device()
    client = FailingWriteClient()
    device._client = client

    async def fake_connect():
        return None

    device._connect = fake_connect

    original_sleep = device_module.asyncio.sleep

    async def no_sleep(_delay):
        return None

    device_module.asyncio.sleep = no_sleep

    try:
        result = await device.send_command(
            list(BYTES_STATISTICS_COMMAND),
            retries=1,
        )
    finally:
        device_module.asyncio.sleep = original_sleep

    assert result is False
    assert client.disconnect_calls == 1
    assert device._client is None
    assert device.connected is False


async def test_initialization_task_is_cancelled_and_awaited():
    device = make_device()

    started = asyncio.Event()
    cleaned_up = asyncio.Event()

    async def initialization():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned_up.set()

    task = asyncio.create_task(initialization())
    device.set_initialization_task(task)

    await started.wait()
    await device.cancel_initialization()

    assert device._initialization_task is None
    assert task.cancelled()
    assert cleaned_up.is_set()


async def test_get_device_name_propagates_cancellation():
    device = make_device()

    async def cancelled_connect():
        raise asyncio.CancelledError

    device._connect = cancelled_connect

    try:
        await device.get_device_name()
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError(
            "get_device_name swallowed cancellation"
        )

    assert device.connected is False


async def test_status_task_deduplicates_and_cancels():
    """Tracker and status sensor share one status request (#287)."""
    hass = FakeHass()
    device = make_device(hass)

    calls = 0
    started = asyncio.Event()

    async def get_device_name():
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.Event().wait()

    device.get_device_name = get_device_name

    tracker = DelongiPrimadonnaDeviceTracker.__new__(
        DelongiPrimadonnaDeviceTracker
    )
    tracker.hass = hass
    tracker.device = device
    status_sensor = DelongiPrimadonnaStatusSensor(device, hass)

    await tracker.async_update()
    first_task = device._status_task

    await status_sensor.async_update()
    second_task = device._status_task

    await started.wait()

    assert first_task is second_task
    assert calls == 1
    assert hass.created_tasks == []
    assert len(hass.background_tasks) == 1

    await device.cancel_status_update()

    assert device._status_task is None
    assert first_task.cancelled()


async def test_status_sensor_polls_without_tracker():
    """The status sensor alone (tracker disabled) asks for the status."""
    hass = FakeHass()
    device = make_device(hass)
    calls = 0

    async def get_device_name():
        nonlocal calls
        calls += 1

    device.get_device_name = get_device_name

    await DelongiPrimadonnaStatusSensor(device, hass).async_update()
    await device._status_task

    assert calls == 1


async def test_status_update_is_throttled_and_contained():
    hass = FakeHass()
    device = make_device(hass)
    calls = 0

    async def failing_get_device_name():
        nonlocal calls
        calls += 1
        raise RuntimeError("status failed")

    device.get_device_name = failing_get_device_name

    device.schedule_status_update()
    first_task = device._status_task
    await first_task

    assert calls == 1
    assert not first_task.cancelled()

    # A finished (even failed) attempt is not retried before the interval.
    device.schedule_status_update()
    assert device._status_task is first_task
    assert len(hass.background_tasks) == 1

    device._last_status_request -= STATUS_UPDATE_INTERVAL
    device.schedule_status_update()
    second_task = device._status_task

    assert second_task is not first_task
    await second_task
    assert calls == 2


async def test_first_status_request_is_not_throttled(monkeypatch):
    """The first poll goes out even right after the host booted."""
    hass = FakeHass()
    device = make_device(hass)
    calls = 0

    async def get_device_name():
        nonlocal calls
        calls += 1

    device.get_device_name = get_device_name
    # time.monotonic() can be below the interval just after boot.
    monkeypatch.setattr(device_module.time, "monotonic", lambda: 5.0)

    device.schedule_status_update()
    await device._status_task

    assert calls == 1


async def test_stalled_status_request_is_abandoned(monkeypatch):
    """A BLE call that never returns does not block later polls."""
    hass = FakeHass()
    device = make_device(hass)
    monkeypatch.setattr(device_module, "STATUS_UPDATE_TIMEOUT", 0.01)

    async def stalled_get_device_name():
        await asyncio.Event().wait()

    device.get_device_name = stalled_get_device_name

    device.schedule_status_update()
    first_task = device._status_task
    await first_task

    assert first_task.done()
    assert not first_task.cancelled()

    device._last_status_request -= STATUS_UPDATE_INTERVAL
    device.schedule_status_update()
    assert device._status_task is not first_task
    await device.cancel_status_update()


async def test_statistics_task_deduplicates_and_cancels():
    hass = FakeHass()
    device = make_device(hass)

    calls = 0
    started = asyncio.Event()

    async def statistics_update():
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.Event().wait()

    device.update_statistics = statistics_update
    device._last_stats_request = float('-inf')

    device.schedule_statistics_update()
    first_task = device._statistics_task

    device.schedule_statistics_update()
    second_task = device._statistics_task

    await started.wait()

    assert first_task is second_task
    assert calls == 1
    assert hass.created_tasks == []
    assert len(hass.background_tasks) == 1

    await device.cancel_statistics_update()

    assert device._statistics_task is None
    assert first_task.cancelled()


async def test_failed_statistics_attempt_is_throttled():
    hass = FakeHass()
    device = make_device(hass)
    calls = []

    async def failed_statistics(start_index, count):
        calls.append((start_index, count))
        return False

    device.get_statistics = failed_statistics
    device._last_stats_request = float('-inf')

    before = time.monotonic()
    await device.update_statistics()
    after = time.monotonic()

    assert calls == [(100, 10)]
    assert before <= device._last_stats_request <= after

    device.schedule_statistics_update()

    assert device._statistics_task is None
    assert hass.background_tasks == []


async def test_statistics_update_exception_is_contained_and_reschedulable():
    hass = FakeHass()
    device = make_device(hass)
    calls = 0

    async def failing_statistics_update():
        nonlocal calls
        calls += 1
        raise RuntimeError("statistics failed")

    device.update_statistics = failing_statistics_update
    device._last_stats_request = float('-inf')

    device.schedule_statistics_update()
    first_task = device._statistics_task

    assert first_task is not None

    await first_task

    assert first_task.done()
    assert not first_task.cancelled()
    assert device._statistics_task is first_task
    assert calls == 1

    device.schedule_statistics_update()
    second_task = device._statistics_task

    assert second_task is not None
    assert second_task is not first_task

    await second_task

    assert second_task.done()
    assert not second_task.cancelled()
    assert device._statistics_task is second_task
    assert calls == 2
    assert len(hass.background_tasks) == 2


async def test_statistics_schedule_respects_throttle():
    hass = FakeHass()
    device = make_device(hass)

    device._last_stats_request = time.monotonic()

    device.schedule_statistics_update()

    assert device._statistics_task is None
    assert hass.created_tasks == []


async def test_missing_device_raises_device_not_visible():
    """A machine no adapter can see is an expected state, not a fault."""
    device = make_device()
    original_lookup = device_module.bluetooth.async_ble_device_from_address
    device_module.bluetooth.async_ble_device_from_address = (
        lambda hass, mac, connectable: None
    )
    try:
        raised = None
        try:
            await device._connect()
        except BleakError as error:
            raised = error
    finally:
        device_module.bluetooth.async_ble_device_from_address = (
            original_lookup
        )

    assert isinstance(raised, DeviceNotVisible), (
        "a machine that is switched off must be distinguishable from a "
        "machine that refuses to connect"
    )
    assert isinstance(raised, BleakError), (
        "DeviceNotVisible must stay a BleakError so existing handlers "
        "keep working"
    )


async def test_switched_off_machine_logs_no_warning():
    """The common case - appliance off - must not spam WARNING."""
    device = make_device()
    original_lookup = device_module.bluetooth.async_ble_device_from_address
    device_module.bluetooth.async_ble_device_from_address = (
        lambda hass, mac, connectable: None
    )
    records = []
    handler = _CollectingHandler(records)
    previous_level = device_module._LOGGER.level
    device_module._LOGGER.addHandler(handler)
    device_module._LOGGER.setLevel(logging.DEBUG)
    try:
        try:
            await device._connect()
        except BleakError:
            pass
    finally:
        device_module._LOGGER.removeHandler(handler)
        device_module._LOGGER.setLevel(previous_level)
        device_module.bluetooth.async_ble_device_from_address = (
            original_lookup
        )

    warnings = [r for r in records if r.levelno >= logging.WARNING]
    assert not warnings, (
        "an unreachable machine produced WARNING lines: "
        f"{[r.getMessage() for r in warnings]}"
    )
    assert records, "the event should still be visible at DEBUG"


async def test_refusing_machine_still_warns():
    """A machine in range that will not connect is still a real fault."""
    device = make_device()
    original_lookup = device_module.bluetooth.async_ble_device_from_address
    original_establish = device_module.establish_connection
    device_module.bluetooth.async_ble_device_from_address = (
        lambda hass, mac, connectable: object()
    )

    async def refuse(*args, **kwargs):
        raise BleakError("device refused the connection")

    device_module.establish_connection = refuse
    records = []
    handler = _CollectingHandler(records)
    previous_level = device_module._LOGGER.level
    device_module._LOGGER.addHandler(handler)
    device_module._LOGGER.setLevel(logging.DEBUG)
    try:
        try:
            await device._connect()
        except BleakError:
            pass
    finally:
        device_module._LOGGER.removeHandler(handler)
        device_module._LOGGER.setLevel(previous_level)
        device_module.bluetooth.async_ble_device_from_address = (
            original_lookup
        )
        device_module.establish_connection = original_establish

    warnings = [r for r in records if r.levelno >= logging.WARNING]
    assert warnings, "a machine that refuses to connect must still warn"


async def _send_power_and_collect_logs(lookup, establish=None):
    """Press "power on" against a machine that cannot be reached."""
    device = make_device()
    original_lookup = device_module.bluetooth.async_ble_device_from_address
    original_establish = device_module.establish_connection
    original_sleep = device_module.asyncio.sleep

    async def no_sleep(_delay):
        return None

    device_module.bluetooth.async_ble_device_from_address = lookup
    if establish is not None:
        device_module.establish_connection = establish
    device_module.asyncio.sleep = no_sleep
    records = []
    handler = _CollectingHandler(records)
    previous_level = device_module._LOGGER.level
    device_module._LOGGER.addHandler(handler)
    device_module._LOGGER.setLevel(logging.DEBUG)
    try:
        result = await device.send_command(list(BYTES_POWER))
    finally:
        device_module._LOGGER.removeHandler(handler)
        device_module._LOGGER.setLevel(previous_level)
        device_module.asyncio.sleep = original_sleep
        device_module.establish_connection = original_establish
        device_module.bluetooth.async_ble_device_from_address = (
            original_lookup
        )
    return result, records


async def test_failed_user_command_explains_itself_when_not_visible():
    """The per-attempt lines are quiet, so the final one must stand alone.

    A user pressing "power on" against a machine Home Assistant cannot see
    gets exactly one line above DEBUG. It has to say which command failed,
    for which machine and address, and why - that address is the user's one
    chance to notice a mistyped MAC.
    """
    result, records = await _send_power_and_collect_logs(
        lambda hass, mac, connectable: None
    )

    assert result is False
    loud = [r for r in records if r.levelno >= logging.WARNING]
    assert len(loud) == 1 and loud[0].levelno == logging.ERROR, (
        "expected exactly one ERROR and no WARNING, got: "
        f"{[(r.levelname, r.getMessage()) for r in loud]}"
    )
    message = loud[0].getMessage()
    for expected in (
        "power",
        CONFIG["name"],
        CONFIG["mac"],
        "3 attempts",
        "not currently visible",
    ):
        assert expected in message, (
            f"the final error lacks {expected!r}: {message}"
        )


async def test_failed_user_command_reports_the_refusal():
    """A real fault keeps its per-attempt warnings and names the cause."""

    async def refuse(*args, **kwargs):
        raise BleakError("device refused the connection")

    result, records = await _send_power_and_collect_logs(
        lambda hass, mac, connectable: object(), refuse
    )

    assert result is False
    errors = [r for r in records if r.levelno == logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in errors]
    assert "device refused the connection" in errors[0].getMessage()
    assert "power" in errors[0].getMessage()
    warnings = [r for r in records if r.levelno == logging.WARNING]
    assert warnings, "a refusing machine must still warn on each attempt"


def make_profile_response(names):
    """Build a 0xA4 profile-response frame for the parser.

    Test helper, not wire format: [0xD0, len, 0xA4, 0xF0] header, then
    one slot per profile of 20 name bytes (UTF-16-BE, NUL-terminated)
    followed by a 1-byte icon. The frame carries no per-slot index -
    the parser maps slots positionally - and it has no CRC, so it can
    never pass the ingest CRC gate; tests deliver it straight to
    _handle_data.
    """
    body = bytearray([0xD0, 0x00, 0xA4, 0xF0])
    for pid in sorted(names):
        name = names[pid].encode("utf-16-be")[:20]
        body += name.ljust(20, b"\x00")
        body += bytes([pid])
    body[1] = len(body) - 1
    return bytes(body)


async def test_profiles_isolated_between_devices():
    defaults = dict(AVAILABLE_PROFILES)
    dev_a = make_device(FakeHass())
    dev_b = make_device(FakeHass())

    await dev_a._handle_data(None, make_profile_response({
        1: "Anna",
        2: "Bob",
    }))
    await asyncio.sleep(0)

    await dev_b._handle_data(None, make_profile_response({
        1: "Cathy",
        2: "Dan",
    }))
    await asyncio.sleep(0)

    # Each device must reflect only the names it received, and the
    # module-level AVAILABLE_PROFILES must never leak across instances.
    assert dev_a.profiles[0] == "Anna"
    assert dev_a.profiles[1] == "Bob"
    assert dev_b.profiles[0] == "Cathy"
    assert dev_b.profiles[1] == "Dan"
    assert dev_a.profiles != dev_b.profiles

    # Defaults for slots that were not present in the frame survive.
    assert dev_a.profiles[2] == "Profile 3"
    assert dev_a.profiles[3] == "Profile 4"

    # The per-device lists above were snapshots even when the names lived
    # in the shared dict, so they cannot catch the leak. These can: the
    # dict stays untouched, lookups are per device, and a machine set up
    # later starts from the defaults rather than another machine's names.
    assert AVAILABLE_PROFILES == defaults
    assert dev_a.profile_name(1) == "Anna"
    assert dev_b.profile_name(1) == "Cathy"
    assert make_device(FakeHass()).profiles == list(defaults.values())


def make_monitor_frame(status):
    """Build a CRC-valid 0x75 status frame with the given machine state."""
    frame = bytearray(
        [0xD0, 0x12, 0x75, 0x0F, 0x01, 0x05, 0x00, 0x00, 0x00, status]
        + [0x00] * 9
    )
    crc = crc_hqx(bytes(frame[:-2]), 0x1D0F)
    frame[-2] = crc >> 8
    frame[-1] = crc & 0xFF
    return bytes(frame)


def make_profile_frame(*names):
    """Build a CRC-valid 0xA4 reply: 20-byte names, one byte between."""
    body = b"".join(
        name.encode("utf-16-be").ljust(20, b"\x00") + b"\x00"
        for name in names
    )
    frame = bytes([0xD0, len(body) + 5, 0xA4, 0xF0]) + body
    return frame + crc_hqx(frame, 0x1D0F).to_bytes(2, "big")


class FakeNameClient:
    is_connected = True

    async def read_gatt_char(self, _characteristic):
        return b"TEST"

    async def write_gatt_char(self, _characteristic, _message):
        pass


async def test_profile_names_asked_again_after_wake_up():
    """Names asked for in standby are asked for again on wake-up.

    The machine answers 0xA4 only while awake (DEBUG_NOTES, "Profile
    list"). The request went out once per connection, so after a start
    in standby the select kept the placeholder names until a reload.
    """
    device = make_device(FakeHass())
    device._client = FakeNameClient()
    sent = []

    async def fake_connect():
        pass

    async def fake_send_command(message, retries=3):
        sent.append(message)
        return True

    device._connect = fake_connect
    device.send_command = fake_send_command

    def profile_requests():
        return sum(1 for message in sent if message[2] == 0xA4)

    await device._handle_data(None, make_monitor_frame(0x00))
    await device.get_device_name()
    assert profile_requests() == 1

    # Still in standby: no point asking again on every poll.
    await device.get_device_name()
    assert profile_requests() == 1

    await device._handle_data(None, make_monitor_frame(0x07))
    await device.get_device_name()
    assert profile_requests() == 2, "names not asked again after wake-up"

    # Names received: the next poll does not repeat it.
    await device._handle_data(None, make_profile_frame("ANNA", "BEN"))
    assert device.profiles[:2] == ["ANNA", "BEN"]
    await device.get_device_name()
    assert profile_requests() == 2


class FakeProfileClient(FakeNameClient):
    """Counts 0xA4 requests and plays back frames for each of them."""

    def __init__(self, device, *replies):
        self.device = device
        self.replies = list(replies)
        self.profile_requests = 0

    async def write_gatt_char(self, _characteristic, message):
        if message[2] != 0xA4:
            return
        self.profile_requests += 1
        for frame in self.replies.pop(0) if self.replies else ():
            await self.device._process_raw_data(None, frame)


def make_profile_device(*replies):
    """Device whose n-th 0xA4 request is answered with replies[n]."""
    device = make_device(FakeHass())
    device._client = FakeProfileClient(device, *replies)

    async def fake_connect():
        pass

    async def no_event(_value):
        pass

    device._connect = fake_connect
    device._event_trigger = no_event
    return device


async def test_wake_up_during_profile_request_is_kept():
    """A wake-up 0x75 can arrive while the standby request is waiting.

    It ends the command wait without any names. That used to be recorded
    as loaded, so the default names stayed and 0xA4 was never sent again.
    """
    device = make_profile_device(
        [make_monitor_frame(0x07)],
        [make_profile_frame("ANNA", "BEN")],
    )
    await device._process_raw_data(None, make_monitor_frame(0x00))

    await device.get_device_name()
    assert device._client.profile_requests == 1
    assert device.profiles[0] != "ANNA"

    for _ in range(3):
        await device.get_device_name()
    assert device._client.profile_requests == 2
    assert device.profiles[:2] == ["ANNA", "BEN"]


async def test_timed_out_profile_request_is_retried_a_few_times():
    """Awake, a lost reply is retried, but not on every poll forever."""
    original_wait_for = asyncio.wait_for

    async def instant_timeout(awaitable, timeout):
        return await original_wait_for(awaitable, timeout=0.01)

    device_module.asyncio.wait_for = instant_timeout
    try:
        device = make_profile_device([], [make_profile_frame("ANNA", "BEN")])
        await device._process_raw_data(None, make_monitor_frame(0x07))
        for _ in range(5):
            await device.get_device_name()
        assert device._client.profile_requests == 2
        assert device.profiles[:2] == ["ANNA", "BEN"]

        device = make_profile_device()
        await device._process_raw_data(None, make_monitor_frame(0x07))
        for _ in range(10):
            await device.get_device_name()
        assert (
            device._client.profile_requests
            == device_module.MAX_PROFILE_REQUESTS
        )

        # The next wake-up is a fresh chance.
        await device._process_raw_data(None, make_monitor_frame(0x00))
        await device._process_raw_data(None, make_monitor_frame(0x07))
        await device.get_device_name()
        assert (
            device._client.profile_requests
            == device_module.MAX_PROFILE_REQUESTS + 1
        )
    finally:
        device_module.asyncio.wait_for = original_wait_for


def make_monitor_packet(status: int) -> bytes:
    """Build a CRC-valid 0x75 monitor frame with the given machine status."""
    body = bytearray(17)
    body[0] = 0xD0
    body[1] = 18
    body[2] = 0x75
    body[3] = 0x0F
    body[9] = status
    crc = crc_hqx(bytes(body), 0x1D0F).to_bytes(2, "big")
    return bytes(body) + crc


async def test_switches_task_deduplicates_and_cancels():
    """Settings switches must schedule in the background, never block."""
    hass = FakeHass()
    device = make_device(hass)
    device.connected = True

    calls = 0
    started = asyncio.Event()

    async def switches_update():
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.Event().wait()

    device.update_switches = switches_update
    device._last_switches_request = (
        time.monotonic() - SWITCHES_UPDATE_INTERVAL - 1
    )
    # A monitor frame has confirmed the machine is awake
    await device._process_raw_data(None, make_monitor_packet(7))

    power_save = DelongiPrimadonnaPowerSaveSwitch(device, hass)
    sounds = DelongiPrimadonnaSoundsSwitch(device, hass)

    await power_save.async_update()
    first_task = device._switches_task
    await sounds.async_update()
    second_task = device._switches_task

    await started.wait()

    assert first_task is not None
    assert first_task is second_task
    assert calls == 1
    assert hass.created_tasks == []
    assert len(hass.background_tasks) == 1

    await device.cancel_switches_update()

    assert device._switches_task is None
    assert first_task.cancelled()


async def test_switches_update_exception_is_contained_and_reschedulable():
    hass = FakeHass()
    device = make_device(hass)
    calls = 0

    async def failing_switches_update():
        nonlocal calls
        calls += 1
        raise RuntimeError("switches failed")

    device.update_switches = failing_switches_update
    device._last_switches_request = (
        time.monotonic() - SWITCHES_UPDATE_INTERVAL - 1
    )
    # A monitor frame has confirmed the machine is awake
    await device._process_raw_data(None, make_monitor_packet(7))

    device.schedule_switches_update()
    first_task = device._switches_task
    assert first_task is not None
    await first_task

    assert first_task.done()
    assert not first_task.cancelled()
    assert calls == 1

    device.schedule_switches_update()
    second_task = device._switches_task
    assert second_task is not None and second_task is not first_task
    await second_task

    assert calls == 2
    assert len(hass.background_tasks) == 2


async def test_standby_pauses_repeated_statistics_and_switches_polls():
    """Standby skips 0x95 switches and limits 0xA2 to one catch-up poll."""
    hass = FakeHass()
    device = make_device(hass)
    device.connected = True

    sent = []

    async def fake_send(message, retries=3, quiet_timeout=False):
        sent.append(message[2])
        # Return False on 0xA2 so update_statistics stops after one range
        return message[2] != 0xA2

    device.send_command = fake_send

    # Enter standby via a CRC-valid 0x75 frame (status=0)
    await device._process_raw_data(None, make_monitor_packet(0))
    assert device.switches.is_on is False
    assert device._in_standby is True

    # In standby, statistics gets one catch-up poll; switches are skipped
    device._last_stats_request = time.monotonic() - 61
    device._last_switches_request = (
        time.monotonic() - SWITCHES_UPDATE_INTERVAL - 1
    )
    device.schedule_switches_update()
    await device.update_switches()
    await device.update_statistics()
    assert device._switches_task is None
    assert sent == [0xA2]

    # Subsequent standby polls must be skipped (both scheduled and direct)
    device._last_stats_request = time.monotonic() - 61
    device._last_switches_request = (
        time.monotonic() - SWITCHES_UPDATE_INTERVAL - 1
    )
    device.schedule_statistics_update()
    device.schedule_switches_update()
    await device.update_statistics()
    await device.update_switches()
    assert device._statistics_task is None
    assert device._switches_task is None
    assert sent == [0xA2]

    # Machine wakes up via CRC-valid 0x75 frame (status=7)
    await device._process_raw_data(None, make_monitor_packet(7))
    assert device.switches.is_on is True
    assert device._in_standby is False

    device._last_stats_request = time.monotonic() - 61
    device._last_switches_request = (
        time.monotonic() - SWITCHES_UPDATE_INTERVAL - 1
    )
    await device.update_statistics()
    await device.update_switches()
    assert sent == [0xA2, 0xA2, 0x95]


async def test_switches_wait_for_first_monitor_frame():
    """No 0x95 read before a monitor frame says the machine is awake.

    Right after start-up the state is unknown: the machine may already be
    in standby, so the settings read waits for the first 0x75 frame.
    Statistics keep their previous behaviour.
    """
    hass = FakeHass()
    device = make_device(hass)
    device.connected = True
    assert device._in_standby is None

    sent = []

    async def fake_send(message, retries=3, quiet_timeout=False):
        sent.append(message[2])
        return message[2] != 0xA2

    device.send_command = fake_send

    device.schedule_switches_update()
    await device.update_switches()
    assert device._switches_task is None
    assert sent == []

    await device.update_statistics()
    assert sent == [0xA2]

    await device._process_raw_data(None, make_monitor_packet(7))
    assert device._in_standby is False

    await device.update_switches()
    assert sent == [0xA2, 0x95]


async def test_get_device_name_drops_client_on_bleak_error_and_timeout():
    """get_device_name must drop the stale BLE client on connection errors."""

    class ErrorNameClient:
        def __init__(self, write_error):
            self.is_connected = True
            self.write_error = write_error
            self.disconnect_calls = 0

        async def read_gatt_char(self, _characteristic):
            return b"TEST"

        async def write_gatt_char(self, _characteristic, _message):
            raise self.write_error

        async def disconnect(self):
            self.disconnect_calls += 1
            self.is_connected = False

    for err in (
        BleakError("Characteristic 00035b03-58e6-07dd-021a was not found!"),
        TimeoutError("gatt write timed out"),
    ):
        device = make_device()
        device.connected = True
        client = ErrorNameClient(err)

        async def fake_connect(c=client):
            device._client = c

        device._connect = fake_connect
        await device.get_device_name()

        assert device.connected is False
        assert device._client is None
        assert client.disconnect_calls == 1


async def test_get_device_name_drops_client_on_cancellation():
    """get_device_name must drop the BLE client when cancelled mid-I/O."""

    class CancelledWriteClient:
        is_connected = True

        def __init__(self):
            self.disconnect_calls = 0

        async def read_gatt_char(self, _characteristic):
            return b"TEST"

        async def write_gatt_char(self, _characteristic, _message):
            raise asyncio.CancelledError

        async def disconnect(self):
            self.disconnect_calls += 1
            self.is_connected = False

    device = make_device()
    device.connected = True
    client = CancelledWriteClient()

    async def fake_connect():
        device._client = client

    device._connect = fake_connect

    cancelled = False
    try:
        await device.get_device_name()
    except asyncio.CancelledError:
        cancelled = True

    assert cancelled is True
    assert device.connected is False
    assert device._client is None
    assert client.disconnect_calls == 1


async def test_send_command_handles_write_timeout_and_drops_client():
    """TimeoutError on write_gatt_char drops client cleanly like BleakError."""

    class TimeoutWriteClient:
        is_connected = True

        def __init__(self):
            self.writes = []
            self.disconnect_calls = 0

        async def write_gatt_char(self, _characteristic, message):
            self.writes.append(bytes(message))
            raise TimeoutError("write timed out")

        async def disconnect(self):
            self.disconnect_calls += 1

    original_sleep = device_module.asyncio.sleep

    async def no_sleep(_delay):
        return None

    device_module.asyncio.sleep = no_sleep
    try:
        # Read command retries and drops the client on each TimeoutError
        device = make_device()
        client = TimeoutWriteClient()

        async def reconnect():
            device._client = client

        device._connect = reconnect
        result = await device.send_command(
            list(BYTES_STATISTICS_COMMAND), retries=2
        )
        assert result is False
        assert len(client.writes) == 2
        assert client.disconnect_calls == 2
        assert device._client is None

        # Beverage start must not be replayed after a write TimeoutError
        device2 = make_device()
        client2 = TimeoutWriteClient()

        async def reconnect2():
            device2._client = client2

        device2._connect = reconnect2
        result2 = await device2.send_command(list(COFFE_ON), retries=3)
        assert result2 is False
        assert len(client2.writes) == 1
        assert client2.disconnect_calls == 1
        assert device2._client is None
    finally:
        device_module.asyncio.sleep = original_sleep


async def run_tests():
    await test_missing_device_raises_device_not_visible()
    await test_switched_off_machine_logs_no_warning()
    await test_refusing_machine_still_warns()
    await test_failed_user_command_explains_itself_when_not_visible()
    await test_failed_user_command_reports_the_refusal()
    await test_profiles_isolated_between_devices()
    await test_profile_names_asked_again_after_wake_up()
    await test_wake_up_during_profile_request_is_kept()
    await test_timed_out_profile_request_is_retried_a_few_times()

    await test_connect_success()
    await test_connect_clears_receive_buffer_before_notifications()
    await test_receive_buffer_reassembles_fragmented_packet()
    await test_receive_buffer_discards_invalid_crc_packet()
    await test_receive_buffer_recovers_from_restarted_frame()
    await test_notify_failure_disconnects_client()
    await test_connect_cancellation_disconnects_client()
    await test_write_bleak_error_disconnects_client()

    await test_initialization_task_is_cancelled_and_awaited()
    await test_get_device_name_propagates_cancellation()
    await test_status_task_deduplicates_and_cancels()
    await test_status_sensor_polls_without_tracker()
    await test_status_update_is_throttled_and_contained()

    await test_statistics_task_deduplicates_and_cancels()
    await test_failed_statistics_attempt_is_throttled()
    await test_statistics_update_exception_is_contained_and_reschedulable()
    await test_statistics_schedule_respects_throttle()

    await test_switches_task_deduplicates_and_cancels()
    await test_switches_update_exception_is_contained_and_reschedulable()
    await test_standby_pauses_repeated_statistics_and_switches_polls()
    await test_switches_wait_for_first_monitor_frame()
    await test_get_device_name_drops_client_on_bleak_error_and_timeout()
    await test_get_device_name_drops_client_on_cancellation()
    await test_send_command_handles_write_timeout_and_drops_client()

    print(
        "[SUCCESS] BLE lifecycle regressions "
        "for commits 1-3 verified."
    )


if __name__ == "__main__":
    asyncio.run(run_tests())
