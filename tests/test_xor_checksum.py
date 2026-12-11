"""Machines that end frames with a one-byte checksum (issue #189).

Every frame here was captured from a PrimaDonna ELITE 650.55.MS
(product code 0132217028), either from Coffee Link in an Android HCI log
or sent from a PC and answered by the machine.
"""

import asyncio
import os
import sys
from binascii import unhexlify
from datetime import datetime

sys.path.append(
    os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "custom_components",
        )
    )
)

# isort: off
# (after the sys.path setup above)
from delonghi_primadonna.const import (  # noqa: E402
    BYTES_LOAD_SWITCHES, BYTES_POWER, BYTES_STATISTICS_COMMAND,
    BYTES_SWITCH_COMMAND, CHECKSUM_CRC16, CHECKSUM_XOR, DEBUG, DEVICE_STATUS,
    MACHINE_STATUS, STATISTIC_COFFEE_WITH_MILK, STATISTIC_MILK_CLEANING,
    XOR_STATUS_PROBE)
from delonghi_primadonna.device import (  # noqa: E402
    DelongiPrimadonna, has_valid_xor_checksum, to_crc16_frame, to_xor_frame,
    xor_checksum)
from delonghi_primadonna.machine_switch import MachineSwitch  # noqa: E402
# isort: on

CONFIG = {
    "mac": "00:11:22:33:44:55",
    "model": "TEST",
    "name": "TEST",
}

# Coffee Link's frames, as captured
APP_READ_SWITCHES = unhexlify("0d07950f003f01fb")
APP_CUP_LIGHT_ON = unhexlify("0d0a900f003f00000009fb")
APP_STATUS = unhexlify("0d04750f26")

# The machine's reply to APP_READ_SWITCHES, as it arrives with indications
SWITCHES_REPLY = [unhexlify("d0"), unhexlify("0a950f003f0000000923")]

# The machine's reply to a 0xA1 statistics request from parameter 100, as
# it arrives with notifications (ESPHome's default): smaller pieces
STATISTICS_100_REPLY = unhexlify(
    "d0"
    "2ea10f0064"
    "0040d65c" "00000000" "00000000" "00000000" "00000000"
    "00000010" "0031398f" "00000000" "00000000" "00000000"
    "3c"
)


async def no_event(_value):
    return None


def make_device():
    device = DelongiPrimadonna(CONFIG, None)
    device._event_trigger = no_event
    return device


def probing(device):
    """A device waiting for the reply to its checksum probe."""
    device._checksum_event = asyncio.Event()
    return device


async def answered_wait_for(awaitable, timeout):
    """asyncio.wait_for, as if the machine had answered."""
    awaitable.close()
    return True


async def feed(device, chunks):
    for chunk in chunks:
        await device._process_raw_data(None, chunk)


async def test_commands_convert_to_the_apps_frames():
    assert to_xor_frame(BYTES_LOAD_SWITCHES) == APP_READ_SWITCHES
    assert to_xor_frame(DEBUG) == APP_STATUS
    assert bytes(XOR_STATUS_PROBE) == APP_STATUS

    cup_light_on = list(BYTES_SWITCH_COMMAND)
    cup_light_on[9] = 0x09
    assert to_xor_frame(cup_light_on) == APP_CUP_LIGHT_ON


async def test_captured_frames_have_valid_checksums():
    for frame in (APP_READ_SWITCHES, APP_CUP_LIGHT_ON, APP_STATUS,
                  b"".join(SWITCHES_REPLY), STATISTICS_100_REPLY):
        assert has_valid_xor_checksum(frame)


async def test_reply_converts_to_the_crc16_layout():
    reply = b"".join(SWITCHES_REPLY)
    converted = to_crc16_frame(reply)

    assert len(converted) == len(reply) + 1
    assert converted[1] == reply[1] + 1
    assert converted[:-2] == bytes([reply[0], reply[1] + 1]) + reply[2:-1]
    assert DelongiPrimadonna._has_valid_crc(converted)


async def test_one_byte_reply_sets_the_mode_and_is_handled():
    device = probing(make_device())

    await feed(device, SWITCHES_REPLY)

    assert device.checksum_mode == CHECKSUM_XOR
    assert device._switches_raw == 0x09
    assert device.switches.cup_light is True


async def test_one_byte_frame_without_a_probe_is_not_trusted():
    # Could be a corrupt CRC-16 frame that passes the one-byte check
    device = make_device()

    await feed(device, SWITCHES_REPLY)

    assert device.checksum_mode is None
    assert device._switches_raw is None


async def test_event_carries_the_frame_as_received():
    device = probing(make_device())
    events = []

    async def record(value):
        events.append(bytes(value))

    device._event_trigger = record
    await feed(device, SWITCHES_REPLY)

    assert events == [b"".join(SWITCHES_REPLY)]


async def test_one_byte_reply_is_reassembled_from_small_notifications():
    device = probing(make_device())
    device._expected_statistics_start = 100
    device._response_event = asyncio.Event()
    chunks = [STATISTICS_100_REPLY[i:i + 6]
              for i in range(0, len(STATISTICS_100_REPLY), 6)]

    await feed(device, chunks)

    assert device._response_event.is_set()
    assert device.statistics[100] == 0x0040D65C
    assert device.statistics[105] == 0x10
    assert device.statistics[106] == 0x0031398F
    assert device.statistics[109] == 0
    assert 110 not in device.statistics
    assert device.statistics[10106] == round(0x0031398F / 2000.0, 2)


async def test_one_byte_frame_is_ignored_once_crc16_is_confirmed():
    device = make_device()
    device.checksum_mode = CHECKSUM_CRC16

    await feed(device, SWITCHES_REPLY)

    assert device.checksum_mode == CHECKSUM_CRC16
    assert device._switches_raw is None


async def test_detect_checksum_sends_the_probe_and_sees_the_reply():
    device = make_device()

    class AnsweringClient:
        def __init__(self):
            self.writes = []

        async def write_gatt_char(self, _characteristic, message):
            self.writes.append(bytes(message))
            asyncio.get_running_loop().create_task(
                feed(device, SWITCHES_REPLY))

    client = AnsweringClient()
    await device._detect_checksum(client)

    assert client.writes == [APP_STATUS]
    assert device.checksum_mode == CHECKSUM_XOR
    assert device._checksum_event is None


async def test_detect_checksum_without_reply_leaves_mode_unknown(
    monkeypatch,
):
    monkeypatch.setattr(
        "delonghi_primadonna.device.CHECKSUM_PROBE_TIMEOUT", 0.01)
    device = make_device()

    class SilentClient:
        async def write_gatt_char(self, _characteristic, _message):
            return None

    await device._detect_checksum(SilentClient())

    assert device.checksum_mode is None


class RecordingClient:
    is_connected = True

    def __init__(self):
        self.writes = []

    async def write_gatt_char(self, _characteristic, message):
        self.writes.append(bytes(message))

    async def read_gatt_char(self, _characteristic):
        return b"D1234567"


async def fake_connect():
    return None


async def fake_wait_for(awaitable, timeout):
    awaitable.close()
    raise TimeoutError


async def test_send_command_uses_the_one_byte_checksum(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", fake_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect
    device.checksum_mode = CHECKSUM_XOR

    await device.send_command(list(BYTES_LOAD_SWITCHES), retries=1)

    assert client.writes == [APP_READ_SWITCHES]


async def test_statistics_use_0xa1_with_the_one_byte_checksum(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", fake_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect
    device.checksum_mode = CHECKSUM_XOR

    await device.send_command(list(BYTES_STATISTICS_COMMAND), retries=1)

    # Answered by the machine when sent from a PC
    assert client.writes == [unhexlify("0d07a10f00640a9f")]


async def test_crc16_machines_are_unchanged(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", fake_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect

    await device.send_command(list(BYTES_STATISTICS_COMMAND), retries=1)

    # The frame the integration has always sent (issue #189 log)
    assert client.writes == [unhexlify("0d08a20f00640a2397")]


# Replies to the two halves of the profile names request, from Home
# Assistant's log through an ESPHome proxy (slots 3-6 are unused)
PROFILES_1_3 = bytes.fromhex(
    "d044a4f0004a0052000000000000000000000000000000"
    "0004004b00520000000000000000000000000000000009"
    "000000000000000000000000000000000000000003e032"
)
PROFILES_4_6 = bytes.fromhex(
    "d044a4f000000000000000000000000000000000000000"
    "0007000000000000000000000000000000000000000008"
    "00000000000000000000000000000000000000000974a5"
)


async def test_profile_names_are_requested_three_at_a_time(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", answered_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect
    device.checksum_mode = CHECKSUM_XOR
    device._n_profiles = 6

    assert await device._load_profile_names() is True

    assert client.writes == [
        unhexlify("0d06a4f0010308"),
        unhexlify("0d06a4f0040608"),
    ]


async def test_profile_loading_stops_at_an_unanswered_batch(monkeypatch):
    # Otherwise a late reply to it would be taken for the next batch's
    monkeypatch.setattr("asyncio.wait_for", fake_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect
    device.checksum_mode = CHECKSUM_XOR
    device._n_profiles = 6

    assert await device._load_profile_names() is False

    assert client.writes == [unhexlify("0d06a4f0010308")]

    # ... and a reply arriving after that is not placed anywhere
    named = bytearray(PROFILES_4_6)
    named[4:8] = "AB".encode("utf-16-be")
    await feed(device, [bytes(named[:-1]) + bytes([xor_checksum(
        named[:-1])])])
    assert "AB" not in device._profiles.values()


async def test_crc16_machines_ask_for_all_profiles_at_once(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", fake_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect
    device._n_profiles = 6

    await device._load_profile_names()

    assert len(client.writes) == 1
    assert client.writes[0][:6] == unhexlify("0d07a4f00106")


async def test_second_half_of_profile_names_lands_in_slots_4_to_6():
    device = make_device()
    device._n_profiles = 6

    device._profile_request_start = 1
    assert device._parse_profile_response(list(PROFILES_1_3)) == {
        1: "JR", 2: "KR"}

    named = bytearray(PROFILES_4_6)
    named[4:8] = "AB".encode("utf-16-be")
    device._profile_request_start = 4
    assert device._parse_profile_response(list(named)) == {4: "AB"}


# Coffee Link turning the machine on (one-byte checksum), and the status
# frames the machine sent: standby, turning on and ready
APP_POWER_ON = bytes.fromhex("0d0b820f28010000000000f7")
STATUS_STANDBY = bytes.fromhex(
    "d0 1a 75 0f 00 00 00 00 00 00 00 00 00 00 00 00 45 00 00 00 02 7d 5e"
    " 00 00 00 81")
STATUS_TURNING_ON = bytes.fromhex(
    "d0 1a 75 0f 00 00 00 00 00 04 00 00 00 24 00 00 00 00 00 01 02 7e 61"
    " 00 00 00 d9")
STATUS_READY = bytes.fromhex(
    "d0 1a 75 0f 00 00 00 00 00 04 00 00 00 00 00 00 00 00 00 07 00 78 35"
    " 00 00 00 ab")


async def test_power_on_uses_the_apps_command(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", fake_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect
    device.checksum_mode = CHECKSUM_XOR

    await device.power_on()

    assert client.writes == [APP_POWER_ON]


async def test_crc16_machines_keep_appcontrol_power_on(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", fake_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect

    await device.power_on()

    assert client.writes[0][:6] == bytes(BYTES_POWER[:6])


async def test_long_status_frame_reads_the_state_from_byte_19():
    for frame, status, is_on in (
        (STATUS_STANDBY, 0, False),
        (STATUS_TURNING_ON, 1, True),
        (STATUS_READY, 7, True),
    ):
        assert has_valid_xor_checksum(frame), frame.hex()
        device = make_device()
        device.checksum_mode = CHECKSUM_XOR
        await feed(device, [frame])
        assert device.switches.is_on is is_on
        assert device.service == 0
        assert device.is_dispensing is False
        assert device.status != "descaling"
        if status == 7:
            assert device.status == MACHINE_STATUS[7]


async def test_next_profile_request_waits_for_the_reply(monkeypatch):
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect
    device.checksum_mode = CHECKSUM_XOR
    device._n_profiles = 6
    replies = iter([PROFILES_1_3, PROFILES_4_6])

    async def send(command, retries=3):
        # The machine answers a moment later, after a status frame
        client.writes.append(bytes(command))
        asyncio.get_running_loop().call_later(
            0.01, lambda frame=next(replies): asyncio.ensure_future(
                feed(device, [frame])))
        return True

    device.send_command = send
    await device._load_profile_names()

    assert len(client.writes) == 2
    assert device._profiles[1] == "JR"
    assert device._profiles[2] == "KR"
    assert "JR" not in (device._profiles.get(4), device._profiles.get(5))


# Statistics replies Coffee Link read, and the totals the machine's own
# statistics screen showed: coffee only 318, with milk 4314, milk cleans
# 3879, descales 16, water 1613 L
STATS_110 = bytes.fromhex(
    "d0 2e a1 0f 00 6e 00 00 00 19 00 00 00 10 00 00 00 04 00 00 00 00 00 "
    "00 00 0d 00 00 0f 27 00 00 01 1c 00 00 00 c0 00 00 0e 47 00 00 00 5f "
    "88")
STATS_180 = bytes.fromhex(
    "d0 2e a1 0f 00 b4 00 00 00 00 00 00 00 00 00 00 25 dc 00 00 b9 c6 00 "
    "00 10 3e 00 00 44 c0 00 00 1d f8 00 00 1f ef 00 05 05 fb 00 04 5b fa "
    "d6")
STATS_150 = bytes.fromhex(
    "d0 2e a1 0f 00 96 00 0a ed 78 00 00 00 08 00 00 00 04 00 00 08 cf 00 "
    "00 00 00 00 00 00 00 00 00 00 00 00 00 02 7a 00 00 00 00 00 00 00 00 "
    "bf")
STATS_160 = bytes.fromhex(
    "d0 2e a1 0f 00 a0 00 00 00 00 00 00 00 00 00 00 00 87 00 00 00 7a 00 "
    "00 00 13 00 00 00 2a 00 00 00 00 00 00 00 3e 00 00 04 04 00 00 00 00 "
    "5f")
STATS_170 = bytes.fromhex(
    "d0 2e a1 0f 00 aa 00 00 03 0c 00 00 01 6a 00 00 00 09 00 00 08 19 00 "
    "00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 "
    "d3")


async def test_statistics_match_the_machines_screen():
    device = make_device()
    device.checksum_mode = CHECKSUM_XOR
    for reply in (STATISTICS_100_REPLY, STATS_110, STATS_150, STATS_160,
                  STATS_170, STATS_180):
        # As set by send_command for the matching request
        device._expected_statistics_start = (reply[4] << 8) | reply[5]
        await feed(device, [reply])

    assert device.statistics[-3077] == 318
    assert device.statistics[STATISTIC_COFFEE_WITH_MILK] == 4314
    assert device.statistics[STATISTIC_MILK_CLEANING] == 3879
    assert device.statistics[105] == 16
    assert device.statistics[10106] == 1613.0


async def test_clock_is_set_through_its_two_settings(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", answered_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect
    device.checksum_mode = CHECKSUM_XOR
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    await device.set_time(datetime(2026, 12, 11, 23, 1, 18))

    # No seconds to set: wait for 23:02 to start, then write it. Hour 0x17
    # to setting 0x5f, minute 0x02 to 0x60, in the frame layout Coffee Link
    # writes settings with (0d 0a 90 0f 00 3f 00 00 00 29 db)
    assert slept == [42]
    assert client.writes == [
        bytes.fromhex("0d0a900f005f00000017") + bytes([0x85]),
        bytes.fromhex("0d0a900f006000000002") + bytes([0xAF]),
    ]
    assert all(has_valid_xor_checksum(w) for w in client.writes)


async def test_clock_written_at_midnight_rolls_over(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", answered_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect
    device.checksum_mode = CHECKSUM_XOR

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    await device.set_time(datetime(2026, 12, 11, 23, 59, 30))

    assert [w[5:10] for w in client.writes] == [
        bytes.fromhex("5f00000000"), bytes.fromhex("6000000000")]


# Status while the water tank was emptied, then refilled: removed, put back
# empty (alarm), removed to fill, put back
TANK_ABSENT = bytes.fromhex(
    "d0 1a 75 0f 00 00 00 00 00 14 00 00 00 00 00 00 00 00 01 07 00 77 35"
    " 00 00 00")
TANK_EMPTY = bytes.fromhex(
    "d0 1a 75 0f 00 00 00 00 00 44 00 01 00 00 00 00 00 00 01 07 00 75 35"
    " 00 00 00")


def with_xor(frame):
    return frame + bytes([xor_checksum(frame)])


async def test_long_frame_reports_the_water_tank():
    device = make_device()
    device.checksum_mode = CHECKSUM_XOR
    await feed(device, [with_xor(TANK_ABSENT)])
    assert MachineSwitch.WATER_TANK_ABSENT in device.active_switches
    assert MachineSwitch.MOTOR_DOWN not in device.active_switches
    assert device.status == MACHINE_STATUS[7]

    await feed(device, [with_xor(TANK_EMPTY)])
    assert device.status == DEVICE_STATUS[0]
    assert MachineSwitch.WATER_LEVEL_LOW in device.active_switches
    assert MachineSwitch.WATER_TANK_ABSENT not in device.active_switches

    await feed(device, [STATUS_READY])
    assert device.active_switches == []
    assert device.status == MACHINE_STATUS[7]


async def test_totals_wait_for_every_counter():
    device = make_device()
    device.checksum_mode = CHECKSUM_XOR
    # 160-169 and 170-179 only: 158-159 and 180-181 are missing
    for reply in (STATS_160, STATS_170):
        device._expected_statistics_start = (reply[4] << 8) | reply[5]
        await feed(device, [reply])

    assert -3077 not in device.statistics
    assert STATISTIC_COFFEE_WITH_MILK not in device.statistics


async def test_unanswered_hour_leaves_the_minute_alone(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", fake_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect
    device.checksum_mode = CHECKSUM_XOR

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    await device.set_time(datetime(2026, 12, 11, 23, 1, 18))

    assert [w[5] for w in client.writes] == [0x5F]


async def test_unknown_checksum_is_probed_again_on_a_live_connection(
        monkeypatch):
    # The first probe's reply was lost, but the connection stayed up
    monkeypatch.setattr("asyncio.wait_for", fake_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client

    await device._connect()
    assert client.writes == [bytes(XOR_STATUS_PROBE)]

    # Not again straight away
    await device._connect()
    assert client.writes == [bytes(XOR_STATUS_PROBE)]


async def test_clock_waits_for_the_checksum_before_choosing(monkeypatch):
    monkeypatch.setattr("asyncio.wait_for", answered_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client

    async def connect_and_detect():
        device.checksum_mode = CHECKSUM_XOR

    device._connect = connect_and_detect

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    await device.set_time(datetime(2026, 12, 11, 23, 1, 18))

    # The settings, not the clock command (0xE2) this machine ignores
    assert [w[2] for w in client.writes] == [0x90, 0x90]


async def test_no_profile_names_asked_while_the_machine_is_off(monkeypatch):
    # The machine ignores 0xA4 when off; each poll used to time out
    monkeypatch.setattr("asyncio.wait_for", fake_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client
    device._connect = fake_connect
    device.checksum_mode = CHECKSUM_XOR
    await feed(device, [STATUS_STANDBY])
    assert device.machine_state == 0
    client.writes.clear()

    await device.get_device_name()

    assert not any(w[2] == 0xA4 for w in client.writes)
    assert device._profiles_loaded is False


# A flat white on a 650.55 (2026-12-12): caddy on and cleaning, milk
# being poured, caddy off
CADDY_CLEANING = bytes.fromhex(
    "d0 1a 75 0f 00 00 00 00 00 05 01 00 00 cc 01 00 00 00 73 0c 03 73 4b"
    " 00 0a 44")
FLAT_WHITE_MILK = bytes.fromhex(
    "d0 1a 75 0f 00 00 00 00 00 02 05 00 00 44 01 00 d8 00 12 07 07 6f 34"
    " 0a 0a 23")
CADDY_REMOVED = bytes.fromhex(
    "d0 1a 75 0f 00 00 00 00 00 04 00 00 00 20 01 00 00 00 a6 07 00 71 63"
    " 00 14 00")


async def test_long_frame_reports_the_milk_caddy_and_progress():
    device = make_device()
    device.checksum_mode = CHECKSUM_XOR

    await feed(device, [with_xor(CADDY_CLEANING)])
    assert device.status == "cleaning_milk_spout"
    assert device.steam_nozzle == "milk_frother_cleaning"

    await feed(device, [with_xor(FLAT_WHITE_MILK)])
    assert device.steam_nozzle == "milk_frother"
    assert device.is_dispensing is True
    assert device.dispensing_percentage == 0x23

    await feed(device, [with_xor(CADDY_REMOVED)])
    assert device.steam_nozzle == "detached"
    assert device.is_dispensing is False
