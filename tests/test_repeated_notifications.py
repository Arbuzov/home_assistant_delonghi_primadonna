"""BLE notifications delivered more than once must not break frames.

Background: a PrimaDonna Class (ECAM556.75.MS) answered every statistics
request, but each notification reached the integration twice. The joined
chunks failed the CRC and the reply was discarded, which looked like a
timeout. Frames of up to two chunks survived, four-chunk ones did not.
"""

import asyncio
import os
import sys
from binascii import crc_hqx, unhexlify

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
from delonghi_primadonna.device import DelongiPrimadonna  # noqa: E402

CONFIG = {
    "mac": "00:11:22:33:44:55",
    "model": "TEST",
    "name": "TEST",
}

# Real replies: 66 bytes in four chunks, and 30 bytes in two.
LONG_FRAME = unhexlify(
    "d041a20f00640013a89e00650000000a"
    "00690000000f006a002365e8006c0000"
    "0000006d00000000006f000000120074"
    "000002840284000000000bb80000397e"
    "54d1"
)
TWO_CHUNK_FRAME = unhexlify(
    "d01da20f59d80000000059d9000064f059da000006ba59db0000593e2093"
)
STATUS_FRAME = unhexlify("d012750f01050004000700000000000000" "3054")


def chunks(frame):
    return [frame[i:i + 20] for i in range(0, len(frame), 20)]


def feed(device, parts):
    frames = []
    for part in parts:
        frames.extend(device._assemble_frames(bytearray(part)))
    return frames


@pytest.fixture
def device():
    return DelongiPrimadonna(CONFIG, None)


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(device_module.time, "monotonic", lambda: now[0])
    return now


@pytest.mark.parametrize("copies", [1, 2, 5])
@pytest.mark.parametrize("frame", [LONG_FRAME, TWO_CHUNK_FRAME])
def test_repeated_chunks_give_the_frame_once(device, frame, copies):
    parts = [part for part in chunks(frame) for _ in range(copies)]
    assert feed(device, parts) == [frame]
    assert not device._rx_buffer


def test_several_replies_in_a_row_with_repeats(device):
    frames = [LONG_FRAME, STATUS_FRAME, TWO_CHUNK_FRAME, LONG_FRAME]
    parts = [p for f in frames for c in chunks(f) for p in (c, c)]
    result = feed(device, parts)
    # A repeated one-chunk frame is a complete frame; it stays harmless.
    assert [f for f in result if f != STATUS_FRAME] == [
        LONG_FRAME, TWO_CHUNK_FRAME, LONG_FRAME
    ]
    assert STATUS_FRAME in result


def test_equal_chunks_inside_a_frame_are_kept(device):
    body = bytes([0xD0, 65, 0xA4, 0xF0]) + bytes(60)
    frame = body + crc_hqx(body, 0x1D0F).to_bytes(2, "big")
    assert chunks(frame)[1] == chunks(frame)[2]
    # Without repeats the CRC proves that both chunks belong to it.
    assert feed(device, chunks(frame)) == [frame]
    # The next frame is not affected.
    assert feed(device, chunks(LONG_FRAME)) == [LONG_FRAME]


def test_same_status_is_reported_every_time(device, clock):
    for _ in range(3):
        assert feed(device, [STATUS_FRAME]) == [STATUS_FRAME]
        clock[0] += 25


def test_abandoned_frame_does_not_block_later_ones(device, clock):
    assert feed(device, chunks(LONG_FRAME)[:2]) == []
    clock[0] += 25
    assert feed(device, [STATUS_FRAME]) == [STATUS_FRAME]


def test_statistics_request_is_answered_despite_repeats(device):
    async def run():
        async def no_event(_value):
            return None

        device._event_trigger = no_event
        device._expected_statistics_start = 100
        device._response_event = asyncio.Event()
        for part in chunks(LONG_FRAME):
            await device._process_raw_data(None, bytearray(part))
            await device._process_raw_data(None, bytearray(part))
        return device._response_event.is_set()

    assert asyncio.run(run())
    assert device.statistics[100] == 1288350
    assert device.statistics[3000] == 14718
