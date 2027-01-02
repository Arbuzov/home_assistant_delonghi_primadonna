"""Custom recipes start with the quantities stored on the machine (#286)."""

import asyncio
import os
import sys
from binascii import crc_hqx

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

from delonghi_primadonna.const import BEVERAGE_NONE  # noqa: E402
from delonghi_primadonna.device import (  # noqa: E402
    DelongiPrimadonna, _build_recipe_read_command,
    _build_recipe_start_command, _parse_recipe_quantity)

# PrimaDonna S Evo: Custom 1 is recipe 230 and has no quantities in
# MachinesModels.json.
CONFIG = {
    "mac": "00:11:22:33:44:55",
    "model": "0132215355",
    "name": "TEST",
}
# Maestosa: Custom 1 is recipe 230 without quantities too, but the model is
# not in RECIPE_READ_VERIFIED_PRODUCT_CODES, so it keeps the old fallback.
LEGACY_CONFIG = {**CONFIG, "model": "0132268000"}


def with_crc(frame):
    crc = crc_hqx(bytes(frame[:-2]), 0x1D0F)
    return bytes(frame[:-2]) + crc.to_bytes(2, "big")


def recipe_answer(profile, recipe_id, body):
    frame = [0xD0, 0x00, 0xA6, 0xF0, profile, recipe_id, *body, 0, 0]
    frame[1] = len(frame) - 1
    return with_crc(frame)


# temp 2, coffee 40 ml, taste 4, inversion 0, visible 1, accessory 0
EXTRAPRESSO = [0x00, 0x02, 0x01, 0x00, 0x28, 0x02, 0x04,
               0x0C, 0x00, 0x19, 0x01, 0x1C, 0x00]


def test_read_command():
    assert _build_recipe_read_command(1, 230)[:6] == [
        0x0D, 0x07, 0xA6, 0xF0, 0x01, 0xE6
    ]


def test_parse_recipe_answer():
    profile, recipe_id, ingredients = _parse_recipe_quantity(
        recipe_answer(1, 230, EXTRAPRESSO)
    )
    assert (profile, recipe_id) == (1, 230)
    assert ingredients == [
        (0x00, 2), (0x01, 40), (0x02, 4), (0x0C, 0), (0x19, 1), (0x1C, 0),
    ]


def test_parse_rejects_unknown_tag_and_truncated_value():
    assert _parse_recipe_quantity(recipe_answer(1, 230, [0x30, 0x01])) is None
    assert _parse_recipe_quantity(recipe_answer(1, 230, [0x01, 0x00])) is None


def test_start_frame_matches_coffee_link_layout():
    """Same layout as the app's Espresso Macchiato in DEBUG_NOTES."""
    ingredients = [
        (0x1C, 2), (0x00, 2), (0x01, 79), (0x02, 3), (0x04, 0),
        (0x09, 82), (0x0B, 1), (0x19, 1),
    ]
    frame = _build_recipe_start_command(0x0B, ingredients, profile=1)
    assert frame[:-2] == [
        0x0D, 0x18, 0x83, 0xF0, 0x0B, 0x01,
        0x00, 0x02, 0x01, 0x00, 0x4F, 0x02, 0x03, 0x04, 0x00,
        0x09, 0x00, 0x52, 0x0B, 0x01, 0x1C, 0x02, 0x06,
    ]
    assert frame[1] == len(frame) - 1


def test_profile_goes_into_last_byte():
    frame = _build_recipe_start_command(230, [(0x01, 40)], profile=2)
    assert frame[-3] == (2 << 2) | 2


class FakeHass:
    def async_create_background_task(self, coro, name):
        return asyncio.get_running_loop().create_task(coro)


class FakeClient:
    """A machine that answers the frames it is sent, through real writes.

    ``answers`` maps a command id to the frame sent back, or to a function
    of the request. Every command without one gets a status frame.
    """

    is_connected = True

    def __init__(self, device, answers=None):
        self.device = device
        self.answers = answers or {}
        self.writes = []
        self.pending = bytearray()

    async def write_gatt_char(self, _characteristic, message):
        self.writes.append(bytes(message))
        self.pending += message
        if len(self.pending) < self.pending[1] + 1:
            return
        frame = bytes(self.pending)
        self.pending.clear()
        answer = self.answers.get(frame[2], STATUS)
        if callable(answer):
            answer = answer(frame)
        if answer is not None:
            await self.device._handle_data(None, answer)

    async def disconnect(self):
        self.is_connected = False


# Machine ready, nothing being prepared.
STATUS = with_crc([0xD0, 0x12, 0x75, 0x0F, 0x01, 0x01, 0x00, 0x00, 0x00,
                   0x07, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0, 0])


def make_connected(config, answers=None):
    device = DelongiPrimadonna(config, FakeHass())
    device._event_trigger = no_event
    device.recipe_read_timeout = 0.05
    client = FakeClient(device, answers)
    device._client = client
    return device, client


async def test_custom_start_uses_stored_quantities():
    device = DelongiPrimadonna(CONFIG, FakeHass())
    sent = []

    async def send_command(message, retries=3):
        sent.append(list(message))
        if message[2] == 0xA6:
            device._armed_recipe_reads.add((message[4], message[5]))
            await device._handle_data(
                None, recipe_answer(message[4], message[5], EXTRAPRESSO)
            )
        return True

    device.send_command = send_command
    device._event_trigger = no_event

    await device.beverage_start("Custom 1")

    assert sent[0][:6] == [0x0D, 0x07, 0xA6, 0xF0, 0x01, 0xE6]
    start = sent[1]
    assert start[2:6] == [0x83, 0xF0, 0xE6, 0x01]
    # coffee 40 ml, not 0
    assert start[8:11] == [0x01, 0x00, 0x28]
    # metadata (visible) is not sent, accessory is last
    assert 0x19 not in start[6:-3:2]
    assert start[-5:-3] == [0x1C, 0x00]
    assert len(start) <= 20
    assert device.cooking == "Custom 1"


async def no_event(value):
    return None


async def test_legacy_custom_start_falls_back_without_answer():
    """A model not known to answer recipe reads keeps the old start."""
    device = DelongiPrimadonna(LEGACY_CONFIG, FakeHass())
    device.recipe_read_timeout = 0.05
    sent = []

    async def send_command(message, retries=3):
        sent.append(list(message))
        return True

    device.send_command = send_command

    await asyncio.wait_for(device.beverage_start("Custom 1"), 5)

    assert not device.recipe_reads_supported
    assert sent[0][2] == 0xA6
    assert sent[1][:6] == [0x0D, 0x0D, 0x83, 0xF0, 0xE6, 0x01]
    assert device.cooking == "Custom 1"


async def test_supported_read_timeout_sends_no_start():
    """No answer to the read: no zero-quantity START, cooking unchanged."""
    device = DelongiPrimadonna(CONFIG, FakeHass())
    device.recipe_read_timeout = 0.05
    sent = []

    async def send_command(message, retries=3):
        sent.append(list(message))
        return True

    device.send_command = send_command

    await asyncio.wait_for(device.beverage_start("Custom 1"), 5)

    assert device.recipe_reads_supported
    assert [m[2] for m in sent] == [0xA6]
    assert device.cooking == BEVERAGE_NONE


async def test_supported_unknown_ingredient_sends_no_start():
    """An answer with an unknown tag (30 01) is a failed read too."""
    device = DelongiPrimadonna(CONFIG, FakeHass())
    device.recipe_read_timeout = 0.05
    device._event_trigger = no_event
    sent = []

    async def send_command(message, retries=3):
        sent.append(list(message))
        if message[2] == 0xA6:
            device._armed_recipe_reads.add((message[4], message[5]))
            await device._handle_data(
                None, recipe_answer(message[4], message[5], [0x30, 0x01])
            )
        return True

    device.send_command = send_command

    await asyncio.wait_for(device.beverage_start("Custom 1"), 5)

    assert [m[2] for m in sent] == [0xA6]
    assert device.cooking == BEVERAGE_NONE
    assert device._recipe_waiters == {}


async def test_supported_deadline_before_read_is_sent_sends_no_start():
    """The deadline runs out while the read waits to be sent.

    As with #300's checksum probe on a cold connection: the link is busy
    for the whole deadline, so the read never goes out. The start must take
    the same safe path, not follow with a START (``75, 75, 83``).
    """
    device = DelongiPrimadonna(CONFIG, FakeHass())
    device.recipe_read_timeout = 0.05
    busy = asyncio.Lock()
    await busy.acquire()
    sent = []

    async def send_command(message, retries=3):
        async with busy:
            sent.append(list(message))
        return True

    device.send_command = send_command

    await asyncio.wait_for(device.beverage_start("Custom 1"), 5)
    busy.release()
    await asyncio.sleep(0)

    assert sent == []
    assert device.cooking == BEVERAGE_NONE
    assert device._recipe_waiters == {}


async def test_overlapping_reads_share_one_request():
    device = DelongiPrimadonna(CONFIG, FakeHass())
    sent = []
    release = asyncio.Event()

    async def send_command(message, retries=3):
        sent.append(list(message))
        await release.wait()
        device._armed_recipe_reads.add((message[4], message[5]))
        await device._handle_data(
            None, recipe_answer(message[4], message[5], EXTRAPRESSO)
        )
        return True

    async def no_event(value):
        return None

    device.send_command = send_command
    device._event_trigger = no_event

    first = asyncio.ensure_future(device.read_recipe_quantities(230))
    second = asyncio.ensure_future(device.read_recipe_quantities(230))
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(first, second)

    assert len(sent) == 1
    assert results[0] == results[1]
    assert (0x01, 40) in results[0]
    assert device._recipe_waiters == {}


async def test_read_deadline_includes_the_request():
    """A request that hangs does not delay the fallback past the timeout."""
    device = DelongiPrimadonna(CONFIG, FakeHass())

    async def send_command(message, retries=3):
        await asyncio.sleep(10)
        return True

    device.send_command = send_command

    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await device.read_recipe_quantities(230, timeout=0.05)

    assert result is None
    assert loop.time() - start < 1
    assert device._recipe_waiters == {}


async def test_reply_without_pending_read_is_not_reused():
    """A late reply to an abandoned read does not feed the next read."""
    device = DelongiPrimadonna(CONFIG, FakeHass())
    sent = []

    async def no_event(value):
        return None

    device._event_trigger = no_event

    async def silent(message, retries=3):
        sent.append(list(message))
        return True

    device.send_command = silent
    assert await device.read_recipe_quantities(230, timeout=0.01) is None

    # The late reply arrives while nothing waits for it...
    await device._handle_data(None, recipe_answer(1, 230, EXTRAPRESSO))

    # ...and the next read asks the machine again instead of using it.
    assert await device.read_recipe_quantities(230, timeout=0.01) is None
    assert len(sent) == 2


async def test_standard_recipe_does_not_read_the_machine():
    device = DelongiPrimadonna(CONFIG, FakeHass())
    sent = []

    async def send_command(message, retries=3):
        sent.append(list(message))
        return True

    device.send_command = send_command
    await device.beverage_start("Espresso Coffee")

    assert len(sent) == 1
    assert sent[0][2] == 0x83


async def test_stale_reply_before_the_request_is_written_is_rejected():
    """A late answer to a first read must not feed a second, queued read.

    The first read times out. The second one waits for the BLE lock when
    the old answer arrives, so nothing it asked for can have been answered.
    """
    device, client = make_connected(CONFIG)
    await device.beverage_start("Custom 1")
    assert [w[2] for w in client.writes] == [0xA6]

    device.recipe_read_timeout = 0.2
    await device._lock.acquire()
    start = asyncio.ensure_future(device.beverage_start("Custom 1"))
    await asyncio.sleep(0.01)
    assert device._recipe_waiters
    await device._handle_data(
        None, recipe_answer(1, 230, [0x01, 0x00, 0x4F])
    )
    device._lock.release()
    await asyncio.wait_for(start, 5)

    # The second read went out, got only a status, and no START followed.
    assert [w[2] for w in client.writes] == [0xA6, 0xA6]
    assert device.cooking == BEVERAGE_NONE
    assert device._recipe_waiters == {}
    assert device._armed_recipe_reads == set()


async def test_fresh_reply_wins_over_a_stale_one():
    """The queued read still uses the answer to its own request."""
    device, client = make_connected(
        CONFIG, {0xA6: recipe_answer(1, 230, EXTRAPRESSO)}
    )
    device.recipe_read_timeout = 1
    await device._lock.acquire()
    start = asyncio.ensure_future(device.beverage_start("Custom 1"))
    await asyncio.sleep(0.01)
    await device._handle_data(
        None, recipe_answer(1, 230, [0x01, 0x00, 0x4F])
    )
    device._lock.release()
    await asyncio.wait_for(start, 5)

    sent = b"".join(client.writes[1:])
    assert sent[2] == 0x83
    # 40 ml from the new answer, not 79 ml from the old one
    assert sent[8:11] == bytes([0x01, 0x00, 0x28])
    assert device.cooking == "Custom 1"


# Metadata only, then coffee and milk both at zero.
UNUSABLE = [[0x19, 0x01], [0x01, 0x00, 0x00, 0x09, 0x00, 0x00]]


@pytest.mark.parametrize("body", UNUSABLE)
async def test_supported_unusable_quantities_send_no_start(body):
    device, client = make_connected(
        CONFIG, {0xA6: recipe_answer(1, 230, body)}
    )
    await device.beverage_start("Custom 1")

    assert [w[2] for w in client.writes] == [0xA6]
    assert device.cooking == BEVERAGE_NONE


@pytest.mark.parametrize("body", UNUSABLE)
async def test_legacy_unusable_quantities_keep_the_fallback(body):
    device, client = make_connected(
        LEGACY_CONFIG, {0xA6: recipe_answer(1, 230, body)}
    )
    await device.beverage_start("Custom 1")

    assert [w[2] for w in client.writes] == [0xA6, 0x83]
    assert client.writes[1][:6] == bytes([0x0D, 0x0D, 0x83, 0xF0, 0xE6, 0x01])
    assert device.cooking == "Custom 1"


async def test_long_recipe_start_is_split_without_a_warning(caplog):
    """25 bytes go out as 20 + 5 since #280: nothing to warn about."""
    body = [0x00, 0x02, 0x01, 0x00, 0x4F, 0x02, 0x03, 0x04, 0x00,
            0x09, 0x00, 0x52, 0x0B, 0x01, 0x1C, 0x02]
    device, client = make_connected(
        CONFIG, {0xA6: recipe_answer(1, 230, body)}
    )
    await device.beverage_start("Custom 1")

    assert [len(w) for w in client.writes[1:]] == [20, 5]
    assert device.cooking == "Custom 1"
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


async def test_cold_connection_is_bounded_by_the_read_deadline():
    """Connecting counts in the deadline and ends in a skipped start."""
    device, client = make_connected(CONFIG)

    async def slow_connect():
        await asyncio.sleep(10)

    device._connect = slow_connect
    await asyncio.wait_for(device.beverage_start("Custom 1"), 1)

    assert client.writes == []
    assert device.cooking == BEVERAGE_NONE
    assert not device._lock.locked()


async def test_manual_recipe_read_does_not_arm_a_later_one():
    """A read sent by hand (Debug Input) leaves nothing armed behind."""
    device, client = make_connected(CONFIG)
    await device.common_command("0d 07 a6 f0 01 e6 00 00")

    assert [w[2] for w in client.writes] == [0xA6]
    assert device._armed_recipe_reads == set()
