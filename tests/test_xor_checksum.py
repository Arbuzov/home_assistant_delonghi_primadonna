"""Machines that end frames with a one-byte checksum (issue #189).

Every frame here was captured from a PrimaDonna ELITE 650.55.MS
(product code 0132217028), either from Coffee Link in an Android HCI log
or sent from a PC and answered by the machine.
"""

import asyncio
import os
import sys
from binascii import unhexlify

sys.path.append(
    os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "custom_components",
        )
    )
)

from delonghi_primadonna.const import (  # noqa: E402
    BYTES_LOAD_SWITCHES, BYTES_STATISTICS_COMMAND, BYTES_SWITCH_COMMAND,
    CHECKSUM_CRC16, CHECKSUM_XOR, DEBUG, XOR_STATUS_PROBE)
from delonghi_primadonna.device import (  # noqa: E402
    DelongiPrimadonna, has_valid_xor_checksum, to_crc16_frame, to_xor_frame)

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
    device = make_device()

    await feed(device, SWITCHES_REPLY)

    assert device.checksum_mode == CHECKSUM_XOR
    assert device._switches_raw == 0x09
    assert device.switches.cup_light is True


async def test_one_byte_reply_is_reassembled_from_small_notifications():
    device = make_device()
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
