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

# isort: off
# (after the sys.path setup above)
from delonghi_primadonna.const import (  # noqa: E402
    BYTES_LOAD_SWITCHES, BYTES_POWER, BYTES_STATISTICS_COMMAND,
    BYTES_SWITCH_COMMAND, CHECKSUM_CRC16, CHECKSUM_XOR, DEBUG, DEVICE_STATUS,
    MACHINE_STATUS, STATISTIC_COFFEE_WITH_MILK, STATISTIC_MILK_CLEANING,
    XOR_STATUS_PROBE)
from delonghi_primadonna.device import (  # noqa: E402
    DelongiPrimadonna, has_valid_xor_checksum, sign_crc16, to_crc16_frame,
    to_xor_frame, xor_checksum)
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


async def feed(device, chunks):
    for chunk in chunks:
        await device._process_raw_data(None, chunk)


def expect_statistics(device, start, count):
    """The statistics request send_command would be waiting on."""
    device._expected_statistics_start = start
    device._expected_statistics_count = count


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


async def test_status_reply_to_the_probe_sets_the_mode():
    device = probing(make_device())

    await feed(device, [STATUS_READY])

    assert device.checksum_mode == CHECKSUM_XOR
    assert device._checksum_event.is_set()
    assert device.status == MACHINE_STATUS[7]

    # From then on, other one-byte frames are read too
    await feed(device, SWITCHES_REPLY)
    assert device._switches_raw == 0x09
    assert device.switches.cup_light is True


async def test_probe_takes_no_other_one_byte_frame_as_proof():
    # A 0x95 setting reply passes the one-byte check, but it is not what
    # the probe asks for: it could be a CRC-16 frame that passes by chance
    device = probing(make_device())

    await feed(device, SWITCHES_REPLY)

    assert device.checksum_mode is None
    assert not device._checksum_event.is_set()
    assert device._switches_raw is None


async def test_one_byte_frame_without_a_probe_is_not_trusted():
    # Could be a corrupt CRC-16 frame that passes the one-byte check
    device = make_device()

    await feed(device, SWITCHES_REPLY)

    assert device.checksum_mode is None
    assert device._switches_raw is None


async def test_event_carries_the_frame_as_received():
    device = make_device()
    device.checksum_mode = CHECKSUM_XOR
    events = []

    async def record(value):
        events.append(bytes(value))

    device._event_trigger = record
    await feed(device, SWITCHES_REPLY)

    assert events == [b"".join(SWITCHES_REPLY)]


async def test_one_byte_reply_is_reassembled_from_small_notifications():
    device = make_device()
    device.checksum_mode = CHECKSUM_XOR
    expect_statistics(device, 100, 10)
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
                feed(device, [STATUS_READY]))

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


async def test_probe_write_counts_against_the_timeout(monkeypatch):
    monkeypatch.setattr(
        "delonghi_primadonna.device.CHECKSUM_PROBE_TIMEOUT", 0.01)
    device = make_device()

    class StuckClient:
        async def write_gatt_char(self, _characteristic, _message):
            await asyncio.Event().wait()

    # Returns after the probe timeout instead of waiting for the write
    await asyncio.wait_for(device._detect_checksum(StuckClient()), 1)

    assert device.checksum_mode is None
    assert device._checksum_event is None


# The reviewer's synthetic reply for counters 178-181: valid under both
# checksums (read as CRC-16, it ends one counter early)
AMBIGUOUS_STATS_178 = bytes.fromhex(
    "d0 16 a1 0f 00 b2 00 00 00 72 00 00 00 47 00 00 00 00 00 00 00 00 ba")


async def test_frame_valid_under_both_checksums_keeps_the_xor_mode():
    assert has_valid_xor_checksum(AMBIGUOUS_STATS_178)
    assert DelongiPrimadonna._has_valid_crc(AMBIGUOUS_STATS_178)
    device = make_device()
    device.checksum_mode = CHECKSUM_XOR
    expect_statistics(device, 178, 4)

    await feed(device, [AMBIGUOUS_STATS_178])

    assert device.checksum_mode == CHECKSUM_XOR
    assert device.statistics[178] == 0x72
    assert device.statistics[179] == 0x47
    assert device.statistics[181] == 0

    # ... and the next status frame is still read
    await feed(device, [STATUS_STANDBY])
    assert device.machine_state == 0


async def test_frame_valid_under_both_checksums_keeps_the_crc16_mode():
    device = make_device()
    device.checksum_mode = CHECKSUM_CRC16

    await feed(device, [AMBIGUOUS_STATS_178])

    assert device.checksum_mode == CHECKSUM_CRC16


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
# Assistant's log through an ESPHome proxy (slots 3-6 are unused). That
# log showed them converted to the CRC-16 layout; the machine sends them
# with the one-byte checksum.
PROFILES_1_3 = bytes(to_xor_frame(bytes.fromhex(
    "d044a4f0004a0052000000000000000000000000000000"
    "0004004b00520000000000000000000000000000000009"
    "000000000000000000000000000000000000000003e032"
)))
PROFILES_4_6 = bytes(to_xor_frame(bytes.fromhex(
    "d044a4f000000000000000000000000000000000000000"
    "0007000000000000000000000000000000000000000008"
    "00000000000000000000000000000000000000000974a5"
)))


class AnsweringClient(RecordingClient):
    """Answers each write with the next of the given frames."""

    def __init__(self, device, replies):
        super().__init__()
        self.device = device
        self.replies = iter(replies)

    async def write_gatt_char(self, _characteristic, message):
        await super().write_gatt_char(_characteristic, message)
        reply = next(self.replies, None)
        if reply is not None:
            asyncio.get_running_loop().create_task(
                feed(self.device, [reply]))


REAL_WAIT_FOR = asyncio.wait_for


async def quick_wait_for(awaitable, timeout):
    """asyncio.wait_for with the reply timeouts cut short."""
    return await REAL_WAIT_FOR(awaitable, 0.05)


def answering_device(monkeypatch, replies):
    monkeypatch.setattr("asyncio.wait_for", quick_wait_for)
    device = make_device()
    client = AnsweringClient(device, replies)
    device._client = client
    device._connect = fake_connect
    device.checksum_mode = CHECKSUM_XOR
    return device, client


async def test_profile_names_are_requested_three_at_a_time(monkeypatch):
    device, client = answering_device(
        monkeypatch, [PROFILES_1_3, PROFILES_4_6])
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
    assert device._parse_profile_response(
        list(to_crc16_frame(PROFILES_1_3))) == {1: "JR", 2: "KR"}

    named = bytearray(to_crc16_frame(PROFILES_4_6))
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


def cut_short(frame, length):
    """A one-byte checksum frame cut to ``length`` bytes and re-signed."""
    short = bytearray(frame[:length - 1])
    short[1] = length - 1
    return with_xor(bytes(short))


async def test_incomplete_profile_batch_is_asked_again(monkeypatch):
    named = bytearray(PROFILES_1_3)
    named[4 + 2 * 21:4 + 2 * 21 + 4] = "CD".encode("utf-16-be")
    named = with_xor(bytes(named[:-1]))
    # Slots 1 and 2 arrive, slot 3 is cut off
    short = cut_short(named, 50)
    device, client = answering_device(
        monkeypatch, [short, named, PROFILES_4_6])
    device._n_profiles = 6
    before = dict(device._profiles)

    assert await device._load_profile_names() is False
    assert len(client.writes) == 1
    assert device._profiles == before

    assert await device._load_profile_names() is True
    assert len(client.writes) == 3
    assert device._profiles[1] == "JR"
    assert device._profiles[3] == "CD"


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
        expect_statistics(device, (reply[4] << 8) | reply[5], 10)
        await feed(device, [reply])

    assert device.statistics[-3077] == 318
    assert device.statistics[STATISTIC_COFFEE_WITH_MILK] == 4314
    assert device.statistics[STATISTIC_MILK_CLEANING] == 3879
    assert device.statistics[105] == 16
    assert device.statistics[10106] == 1613.0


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
        expect_statistics(device, (reply[4] << 8) | reply[5], 10)
        await feed(device, [reply])

    assert -3077 not in device.statistics
    assert STATISTIC_COFFEE_WITH_MILK not in device.statistics


async def test_unknown_checksum_is_probed_again_on_a_live_connection(
        monkeypatch):
    # The first probe's reply was lost, but the connection stayed up
    monkeypatch.setattr(
        "delonghi_primadonna.device.CHECKSUM_PROBE_TIMEOUT", 0.01)
    client = RecordingClient()
    device = make_device()
    device._client = client

    await device._connect()
    assert client.writes == [bytes(XOR_STATUS_PROBE)]

    # Not again straight away
    await device._connect()
    assert client.writes == [bytes(XOR_STATUS_PROBE)]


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


async def test_statistics_reply_must_start_where_the_request_did(
        monkeypatch):
    # Asked for 10 counters from 100, answered from 180
    device, _client = answering_device(monkeypatch, [STATS_180])

    assert await device.get_statistics(100, 10) is False

    assert 180 not in device.statistics
    assert 100 not in device.statistics


async def test_statistics_reply_must_hold_every_counter_asked_for(
        monkeypatch):
    # Asked for 10 counters from 100, answered with one
    one_value = with_xor(bytes.fromhex("d0 0a a1 0f 00 64 00 00 00 05"))
    device, _client = answering_device(monkeypatch, [one_value])

    assert await device.get_statistics(100, 10) is False

    assert 100 not in device.statistics


async def test_statistics_reply_for_the_request_is_taken(monkeypatch):
    device, _client = answering_device(monkeypatch, [STATISTICS_100_REPLY])

    assert await device.get_statistics(100, 10) is True

    assert device.statistics[100] == 0x0040D65C


async def no_sleep(_seconds):
    return None


class FailingClient(RecordingClient):
    """Every write fails after it began."""

    async def write_gatt_char(self, _characteristic, message):
        await super().write_gatt_char(_characteristic, message)
        raise BleakError("lost")


async def test_power_on_is_not_replayed_after_a_failed_write(monkeypatch):
    # Nothing shows that the machine takes 0x82 twice without harm
    monkeypatch.setattr("asyncio.sleep", no_sleep)
    client = FailingClient()
    device = make_device()
    device.checksum_mode = CHECKSUM_XOR

    async def reconnect():
        device._client = client

    device._connect = reconnect

    assert await device.send_command(BYTES_POWER, retries=3) is False

    assert client.writes == [APP_POWER_ON]


async def test_other_one_byte_commands_are_still_retried(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", no_sleep)
    client = FailingClient()
    device = make_device()
    device.checksum_mode = CHECKSUM_XOR

    async def reconnect():
        device._client = client

    device._connect = reconnect

    await device.send_command(list(BYTES_LOAD_SWITCHES), retries=3)

    assert client.writes == [APP_READ_SWITCHES] * 3


async def test_clock_is_left_alone_on_one_byte_machines(monkeypatch):
    # They ignore the clock command (0xE2); the checksum is found first,
    # so the first sync after start-up does not send it either
    monkeypatch.setattr("asyncio.wait_for", fake_wait_for)
    client = RecordingClient()
    device = make_device()
    device._client = client

    async def connect_and_detect():
        device.checksum_mode = CHECKSUM_XOR

    device._connect = connect_and_detect

    await device.set_time(datetime(2026, 12, 11, 23, 1, 18))

    assert client.writes == []


# The reviewer's synthetic status frame: valid under both checksums
AMBIGUOUS_STATUS = bytes.fromhex(
    "d0 1a 75 0f 00 00 00 00 00 04 00 00 00 00 00 00 00 00 00 07 00 03 c9"
    " 00 00 00 2c")
# An ECAM 650.75.MS answering Coffee Link's status poll (issue #298), in
# the three pieces it arrived in
STATUS_650_75 = [
    bytes.fromhex("d0"),
    bytes.fromhex("1a 75 0f 00 00 00 00 00 05 00 00 00 00 00 00 00 00 98 07"
                  " 00"),
    bytes.fromhex("77 39 00 23 00 12"),
]


async def test_ambiguous_first_reply_leaves_detection_undecided():
    assert has_valid_xor_checksum(AMBIGUOUS_STATUS)
    assert DelongiPrimadonna._has_valid_crc(AMBIGUOUS_STATUS)
    device = probing(make_device())

    await feed(device, [AMBIGUOUS_STATUS])

    assert device.checksum_mode is None
    assert not device._checksum_event.is_set()
    # Its bytes mean the same in both layouts, so it is still read
    assert device.status == MACHINE_STATUS[7]

    # The next one-byte status settles it, and the polls follow
    await feed(device, STATUS_650_75)
    assert device.checksum_mode == CHECKSUM_XOR
    assert device._checksum_event.is_set()
    assert device._to_wire(DEBUG) == APP_STATUS


async def test_ambiguous_first_reply_can_still_turn_out_crc16():
    device = probing(make_device())

    await feed(device, [AMBIGUOUS_STATUS])
    assert device.checksum_mode is None

    crc16_only = to_crc16_frame(b"".join(SWITCHES_REPLY))
    assert not has_valid_xor_checksum(crc16_only)
    await feed(device, [crc16_only])
    assert device.checksum_mode == CHECKSUM_CRC16


class SilentClient(RecordingClient):
    """Takes every write and answers none, like a CRC-16 machine probed."""

    def __init__(self):
        super().__init__()
        self.is_connected = True
        self.disconnect_calls = 0

    async def start_notify(self, _characteristic, _callback):
        pass

    async def disconnect(self):
        self.disconnect_calls += 1
        self.is_connected = False


def connecting_device(monkeypatch):
    """A device whose cold connections get a new SilentClient each."""
    clients = []

    async def establish(*_args, **_kwargs):
        clients.append(SilentClient())
        return clients[-1]

    monkeypatch.setattr(
        "delonghi_primadonna.device.bluetooth.async_ble_device_from_address",
        lambda *_args, **_kwargs: object())
    monkeypatch.setattr(
        "delonghi_primadonna.device.establish_connection", establish)
    return make_device(), clients


async def bounded(coroutine):
    """Run with a deadline shorter than the probe's own timeout."""
    try:
        await asyncio.wait_for(coroutine, 0.05)
    except asyncio.TimeoutError:
        pass


def is_consistent(device):
    """Whether the connection flag says what the client does."""
    return device.connected == (
        device._client is not None and device._client.is_connected)


async def test_command_after_a_cancelled_probe_reaches_its_write(
        monkeypatch):
    device, clients = connecting_device(monkeypatch)

    await bounded(device.send_command(BYTES_LOAD_SWITCHES))

    assert clients[0].writes == [bytes(XOR_STATUS_PROBE)]
    assert is_consistent(device)
    assert device._checksum_event is None
    assert device._connecting is False

    await bounded(device.send_command(BYTES_LOAD_SWITCHES))

    written = [w for client in clients for w in client.writes]
    assert written == [
        bytes(XOR_STATUS_PROBE), bytes(sign_crc16(BYTES_LOAD_SWITCHES))]
    assert is_consistent(device)


async def test_command_reaches_its_write_after_a_reconnect_too(monkeypatch):
    # The link went away between the two commands
    device, clients = connecting_device(monkeypatch)
    await bounded(device.send_command(BYTES_LOAD_SWITCHES))
    clients[0].is_connected = False

    await bounded(device.send_command(BYTES_LOAD_SWITCHES))

    assert len(clients) == 2
    assert clients[1].writes == [bytes(sign_crc16(BYTES_LOAD_SWITCHES))]

    # Skipped once only: the checksum is still unknown, so ask again
    clients[1].is_connected = False
    await bounded(device.send_command(BYTES_LOAD_SWITCHES))
    assert clients[2].writes == [bytes(XOR_STATUS_PROBE)]


async def test_reprobe_cancelled_on_a_live_connection_is_not_repeated(
        monkeypatch):
    # Commands further apart than the reprobe interval, each one bounded
    monkeypatch.setattr(
        "delonghi_primadonna.device.CHECKSUM_REPROBE_INTERVAL", -1)
    device, clients = connecting_device(monkeypatch)
    device._client = SilentClient()
    device.connected = True

    await bounded(device.send_command(BYTES_LOAD_SWITCHES))
    await bounded(device.send_command(BYTES_LOAD_SWITCHES))

    assert not clients
    assert device._client.writes == [
        bytes(XOR_STATUS_PROBE), bytes(sign_crc16(BYTES_LOAD_SWITCHES))]
    assert is_consistent(device)


async def test_probe_cancelled_as_the_link_drops_clears_the_client(
        monkeypatch):
    device, clients = connecting_device(monkeypatch)
    task = asyncio.create_task(device.send_command(BYTES_LOAD_SWITCHES))
    while not (clients and clients[0].writes):
        await asyncio.sleep(0)
    clients[0].is_connected = False
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert device._client is None
    assert device.connected is False


async def test_status_update_cancelled_during_the_probe_is_consistent(
        monkeypatch):
    device, clients = connecting_device(monkeypatch)

    await bounded(device.get_device_name())

    assert clients[0].writes == [bytes(XOR_STATUS_PROBE)]
    assert is_consistent(device)


async def test_three_profiles_wait_for_their_reply_too(monkeypatch):
    # They fit in one batch, which must not make it an unawaited one
    device, client = answering_device(monkeypatch, [PROFILES_1_3])
    device._n_profiles = 3

    assert await device._load_profile_names() is True

    assert client.writes == [unhexlify("0d06a4f0010308")]
    assert device._profiles[1] == "JR"
    assert device._profiles[2] == "KR"


async def test_three_profiles_unanswered_are_asked_again(monkeypatch):
    device, client = answering_device(monkeypatch, [None, PROFILES_1_3])
    device._n_profiles = 3

    assert await device._load_profile_names() is False
    assert await device._load_profile_names() is True

    assert len(client.writes) == 2
    assert device._profiles[1] == "JR"


async def test_profiles_are_asked_again_when_the_mode_shows_up_late(
        monkeypatch):
    # One request for all, during which the machine turns out to use the
    # one-byte checksum: its names were not waited for
    device = make_device()
    device._n_profiles = 6

    async def send_command(_command):
        device.checksum_mode = CHECKSUM_XOR
        return True

    device.send_command = send_command

    assert await device._load_profile_names() is False


async def test_profiles_are_asked_again_once_the_mode_is_found():
    # Asked for as CRC-16 while the checksum was unknown, which a one-byte
    # machine never answers
    device = probing(make_device())
    device._profiles_loaded = True

    await feed(device, STATUS_650_75)

    assert device.checksum_mode == CHECKSUM_XOR
    assert device._profiles_loaded is False
