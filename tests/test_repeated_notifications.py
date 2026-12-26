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
    assert result == [
        LONG_FRAME, STATUS_FRAME, STATUS_FRAME, TWO_CHUNK_FRAME, LONG_FRAME
    ]


def make_frame(content):
    """Build a 0xA4 frame around the content."""
    body = bytes([0xD0, len(content) + 5, 0xA4, 0xF0]) + content
    return body + crc_hqx(body, 0x1D0F).to_bytes(2, "big")


# 66 bytes in four chunks; the second and the third are equal.
EQUAL_CHUNKS_FRAME = make_frame(bytes(60))


def test_equal_chunks_inside_a_frame_are_kept(device):
    frame = EQUAL_CHUNKS_FRAME
    assert chunks(frame)[1] == chunks(frame)[2]
    # Without repeats the CRC proves that both chunks belong to it.
    assert feed(device, chunks(frame)) == [frame]
    # The next frame is not affected.
    assert feed(device, chunks(LONG_FRAME)) == [LONG_FRAME]


@pytest.mark.parametrize("copies", [2, 3, 5])
@pytest.mark.parametrize(
    "next_frame",
    [STATUS_FRAME, TWO_CHUNK_FRAME, LONG_FRAME],
    ids=["status", "two_chunks", "four_chunks"],
)
def test_equal_chunks_and_repeats_together(device, copies, next_frame):
    parts = [c for c in chunks(EQUAL_CHUNKS_FRAME) for _ in range(copies)]
    assert feed(device, parts) == [EQUAL_CHUNKS_FRAME]
    # A single, unrepeated frame right after it gets through.
    assert feed(device, chunks(next_frame)) == [next_frame]
    assert not device._rx_buffer


@pytest.mark.parametrize("counts", [(1, 3, 1), (2, 2, 1), (1, 4, 2)])
def test_equal_chunks_with_only_some_repeated(device, counts):
    head, equal, _, tail = chunks(EQUAL_CHUNKS_FRAME)
    parts = [
        part
        for part, count in zip((head, equal, tail), counts)
        for _ in range(count)
    ]
    assert feed(device, parts) == [EQUAL_CHUNKS_FRAME]
    assert feed(device, [STATUS_FRAME]) == [STATUS_FRAME]


def test_repeats_do_not_bypass_the_crc(device):
    frame = bytearray(EQUAL_CHUNKS_FRAME)
    frame[-1] ^= 0x01
    parts = [c for c in chunks(frame) for _ in range(2)]
    assert feed(device, parts) == []
    assert feed(device, [STATUS_FRAME]) == [STATUS_FRAME]


def test_status_gets_through_after_a_lost_chunk(device):
    assert feed(device, chunks(EQUAL_CHUNKS_FRAME)[:3]) == []
    # No pause in between, so the time limit does not help here.
    assert feed(device, [STATUS_FRAME]) == [STATUS_FRAME]
    assert feed(device, chunks(LONG_FRAME)) == [LONG_FRAME]


@pytest.mark.parametrize("copies", [1, 2])
@pytest.mark.parametrize(
    "lost, next_frame",
    [(LONG_FRAME, TWO_CHUNK_FRAME), (make_frame(bytes(200)), LONG_FRAME),
     (make_frame(bytes(200)), EQUAL_CHUNKS_FRAME)],
    ids=["two_chunks", "four_chunks", "equal_chunks"],
)
def test_shorter_reply_gets_through_after_a_lost_chunk(
    device, lost, next_frame, copies
):
    # The new reply is too short to fill up the length of the old one.
    assert feed(device, chunks(lost)[:1]) == []
    parts = [c for c in chunks(next_frame) for _ in range(copies)]
    assert feed(device, parts) == [next_frame]


def test_many_repeated_short_chunks_stay_cheap(device, monkeypatch):
    checks = []
    has_valid_crc = device._has_valid_crc
    monkeypatch.setattr(
        device,
        "_has_valid_crc",
        lambda packet: checks.append(1) or has_valid_crc(packet),
    )
    # Each size fits the header, so every placement would be a candidate.
    feed(device, [bytes([0xD0, 119])])
    for value in range(1, 31):
        checks.clear()
        feed(device, [bytes([value, value])] * 3)
        assert len(checks) <= 3 * device_module.MAX_CHUNK_PLACEMENTS


def test_same_status_is_reported_every_time(device, clock):
    for _ in range(3):
        assert feed(device, [STATUS_FRAME]) == [STATUS_FRAME]
        clock[0] += 25


def test_abandoned_frame_does_not_block_later_ones(device, clock):
    assert feed(device, chunks(LONG_FRAME)[:2]) == []
    clock[0] += 25
    # The rest comes far too late and must not complete the old frame.
    assert feed(device, chunks(LONG_FRAME)[2:]) == []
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
