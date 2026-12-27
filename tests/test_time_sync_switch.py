"""Regressions for the time sync switch."""

import asyncio
import datetime
import os
import sys
import time
from binascii import crc_hqx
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
import delonghi_primadonna.switch as switch_module  # noqa: E402
from delonghi_primadonna.device import DelongiPrimadonna  # noqa: E402
from delonghi_primadonna.switch import \
    DelongiPrimadonnaTimeSyncSwitch  # noqa: E402

CONFIG = {
    "mac": "00:11:22:33:44:55",
    "model": "TEST",
    "name": "TEST",
}


class FakeHass:
    """Runs scheduled tasks on the loop and keeps them for inspection."""

    def __init__(self):
        self.tasks = []

    def async_create_task(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


def make_switch(awake=True):
    device = DelongiPrimadonna(CONFIG, None)
    device.is_awake = awake
    # Spy on the clock command instead of sending it. clock_answers is
    # what set_time reports: False when the clock reply did not come.
    device.clock_sets = []
    device.clock_answers = True

    async def fake_set_time(dt):
        device.clock_sets.append(dt)
        return device.clock_answers

    device.set_time = fake_set_time
    hass = FakeHass()
    switch = DelongiPrimadonnaTimeSyncSwitch(device, hass)
    switch.hass = hass
    return switch, device, hass


async def test_turn_on_enables_synchronisation():
    """Turning the switch on must actually enable syncing.

    It only ever set the clock once and left sync_time False, so the
    switch could turn synchronisation off but never on.
    """
    switch, device, _ = make_switch()

    assert device.sync_time is False
    await switch.async_turn_on()

    assert device.sync_time is True
    assert switch.is_on is True


async def test_turn_off_disables_synchronisation():
    switch, device, _ = make_switch()
    await switch.async_turn_on()

    await switch.async_turn_off()

    assert device.sync_time is False
    assert switch.is_on is False


async def test_state_follows_the_device():
    """is_on reads the device rather than a private copy."""
    switch, device, _ = make_switch()

    device.sync_time = True
    assert switch.is_on is True
    device.sync_time = False
    assert switch.is_on is False


async def test_turn_on_sets_the_clock_once():
    switch, _, hass = make_switch()

    await switch.async_turn_on()

    assert len(hass.tasks) == 1


async def test_daily_resync_waits_a_day():
    switch, device, hass = make_switch()
    await switch.async_turn_on()
    await asyncio.gather(*hass.tasks)
    hass.tasks.clear()

    await switch.async_update()
    assert hass.tasks == [], "re-synced again immediately after turning on"

    device.next_time_sync -= 25 * 3600
    await switch.async_update()
    assert len(hass.tasks) == 1, "did not re-sync after a day"


async def test_no_resync_while_disabled():
    switch, device, hass = make_switch()
    device.sync_time = False
    device.next_time_sync -= 25 * 3600

    await switch.async_update()

    assert hass.tasks == []


async def test_switch_methods_are_coroutines():
    """HA runs sync turn_on in an executor thread, where calling
    hass.async_create_task is not thread safe."""
    switch, _, _ = make_switch()

    assert asyncio.iscoroutinefunction(switch.async_turn_on)
    assert asyncio.iscoroutinefunction(switch.async_turn_off)
    own = type(switch).__dict__
    assert "turn_on" not in own, "still defines a synchronous turn_on"
    assert "turn_off" not in own, "still defines a synchronous turn_off"


async def test_no_clock_command_while_in_standby():
    """A machine in standby does not answer the clock command.

    Measured 2026-10-17: right after a Home Assistant restart, with the
    machine in standby, the daily sync went out and drew no reply for the
    full 10 s timeout and a WARNING. Awake, the same command is answered
    in 267 ms. So the sync waits for the machine to wake up.
    """
    switch, device, hass = make_switch(awake=False)
    device.sync_time = True
    device.next_time_sync -= 25 * 3600

    await switch.async_update()
    await asyncio.gather(*hass.tasks)
    assert device.clock_sets == [], "sent the clock to a machine in standby"

    device.is_awake = True
    await switch.async_update()
    await asyncio.gather(*hass.tasks)
    assert len(device.clock_sets) == 1, "did not sync once the machine woke up"


async def test_turn_on_in_standby_syncs_on_wake_up():
    switch, device, hass = make_switch(awake=False)
    # Not due by the daily rule, so only the pending request can send it.
    device.next_time_sync = time.monotonic() + 24 * 3600

    await switch.async_turn_on()
    await asyncio.gather(*hass.tasks)
    assert device.sync_time is True
    assert device.clock_sets == [], "sent the clock to a machine in standby"

    device.is_awake = True
    await switch.async_update()
    await asyncio.gather(*hass.tasks)
    assert len(device.clock_sets) == 1, "the deferred sync was lost"


async def test_unanswered_sync_is_retried_after_an_hour():
    """A clock command that drew no reply is retried an hour later.

    Not on the next poll: a machine that never answers would otherwise
    hold the device lock for the full timeout every poll. And not a day
    later either, which is what a timeout right after wake-up cost.
    """
    switch, device, hass = make_switch()
    device.next_time_sync = time.monotonic() + 24 * 3600
    device.clock_answers = False

    await switch.async_turn_on()
    await asyncio.gather(*hass.tasks)
    assert len(device.clock_sets) == 1

    device.clock_answers = True
    await switch.async_update()
    await asyncio.gather(*hass.tasks)
    assert len(device.clock_sets) == 1, "retried on the very next poll"

    device.next_time_sync -= 3600
    await switch.async_update()
    await asyncio.gather(*hass.tasks)
    assert len(device.clock_sets) == 2, "unanswered sync was not retried"

    await switch.async_update()
    await asyncio.gather(*hass.tasks)
    assert len(device.clock_sets) == 2, "answered sync was repeated"


def make_frame(*payload):
    """Build a CRC-valid frame: header, length, payload, checksum."""
    frame = bytes([0xD0, len(payload) + 3, *payload])
    return frame + crc_hqx(frame, 0x1D0F).to_bytes(2, "big")


def status_frame(state):
    return make_frame(
        0x75, 0x0F, 0x01, 0x05, 0x00, 0x00, 0x00, state, *[0x00] * 7
    )


CLOCK_REPLY = bytes.fromhex("d0 06 e2 f0 00 3c 25")


class FakeClient:
    """Answers each clock command with the given frames."""

    is_connected = True

    def __init__(self, device):
        self.device = device
        self.replies = []
        self.clock_commands = 0

    async def write_gatt_char(self, _characteristic, message):
        assert message[2] == 0xE2
        self.clock_commands += 1
        self.clock_set_to = tuple(message[4:6])
        for frame in self.replies:
            asyncio.get_running_loop().call_soon(
                asyncio.ensure_future,
                self.device._process_raw_data(None, frame),
            )


def make_connected_switch():
    """Like make_switch, but with the real set_time over a fake client."""
    switch, device, hass = make_switch(awake=False)
    del device.set_time
    device._client = FakeClient(device)

    async def fake_connect():
        pass

    async def no_event(_value):
        pass

    device._connect = fake_connect
    device._event_trigger = no_event
    device.sync_time = True
    return switch, device, hass


async def test_sync_stays_pending_through_shutdown():
    """State 2 (shutting down) is not awake, although is_on is True."""
    switch, device, hass = make_connected_switch()
    client = device._client
    client.replies = [CLOCK_REPLY]

    for state in (0, 2):
        await device._process_raw_data(None, status_frame(state))
        await switch.async_update()
        await asyncio.gather(*hass.tasks)
        assert client.clock_commands == 0, f"sent the clock in state {state}"

    await device._process_raw_data(None, status_frame(7))
    await switch.async_update()
    await asyncio.gather(*hass.tasks)
    assert client.clock_commands == 1, "the pending sync was lost"
    assert device.next_time_sync > time.monotonic() + 23 * 3600


async def test_only_the_clock_reply_confirms_the_sync():
    """A status notification ends the command wait but proves nothing."""
    original = device_module.CLOCK_REPLY_TIMEOUT
    device_module.CLOCK_REPLY_TIMEOUT = 0.05
    try:
        for replies, confirmed in (
            ([status_frame(7)], False),
            ([status_frame(7), CLOCK_REPLY], True),
            ([CLOCK_REPLY], True),
        ):
            switch, device, hass = make_connected_switch()
            device.is_awake = True
            device._client.replies = replies

            await switch.async_update()
            await asyncio.gather(*hass.tasks)

            assert device._client.clock_commands == 1
            waits = device.next_time_sync - time.monotonic()
            assert (waits > 23 * 3600) is confirmed, (replies, waits)
            assert waits > 3500, "due again right away"
    finally:
        device_module.CLOCK_REPLY_TIMEOUT = original


async def test_overlapping_syncs_share_one_attempt_and_one_deadline():
    """Two syncs that both failed used to bring the retry forward twice,
    so the next poll started a third attempt immediately."""
    switch, device, hass = make_switch()
    release = asyncio.Event()

    async def slow_failure(dt):
        device.clock_sets.append(dt)
        await release.wait()
        return False

    device.set_time = slow_failure

    await switch.async_turn_on()
    await asyncio.sleep(0)
    await switch.async_turn_on()
    await switch.async_update()
    await asyncio.sleep(0)
    assert len(device.clock_sets) == 1, "a second sync started in parallel"

    release.set()
    await asyncio.gather(*hass.tasks)
    await switch.async_update()
    await asyncio.sleep(0)
    assert len(device.clock_sets) == 1, "retried on the very next poll"


async def test_disabled_or_removed_sync_is_not_written():
    """A sync waiting for the BLE lock must not outlive its switch.

    It used to write the clock once the lock was free, although the user
    had turned the sync off or the config entry was unloaded.
    """
    for started in (True, False):
        for method in ("async_turn_off", "async_will_remove_from_hass"):
            switch, device, hass = make_connected_switch()
            device.is_awake = True
            device._client.replies = [CLOCK_REPLY]

            async with device._lock:
                await switch.async_turn_on()
                if started:
                    await asyncio.sleep(0)
                await asyncio.wait_for(getattr(switch, method)(), timeout=1)

            await asyncio.gather(*hass.tasks, return_exceptions=True)
            case = f"{method}, task started: {started}"
            assert device._client.clock_commands == 0, case
            assert not device._lock.locked(), case


async def test_reply_from_before_the_write_does_not_confirm():
    """Only a reply to this write proves that the clock was set.

    A clock reply that came in while the sync waited for the BLE lock
    counted, and the next sync was a day away.
    """
    original = device_module.CLOCK_REPLY_TIMEOUT
    device_module.CLOCK_REPLY_TIMEOUT = 0.05
    try:
        switch, device, hass = make_connected_switch()
        device.is_awake = True
        device._client.replies = [status_frame(7)]

        async with device._lock:
            await switch.async_update()
            await asyncio.sleep(0)
            await device._process_raw_data(None, CLOCK_REPLY)

        await asyncio.gather(*hass.tasks)
        assert device._client.clock_commands == 1
        waits = device.next_time_sync - time.monotonic()
        assert 3500 < waits < 3700, waits
    finally:
        device_module.CLOCK_REPLY_TIMEOUT = original


async def test_queued_sync_is_checked_again_at_the_write():
    """What held when the sync was queued can be over at the write.

    The machine may have gone to standby, where it does not answer; the
    sync then stays due for the next wake-up. And the time taken when it
    was queued would set the clock late by the wait.
    """
    now = datetime.datetime(2026, 1, 1, 6, 58)
    switch_module.datetime = SimpleNamespace(
        datetime=SimpleNamespace(now=lambda: now)
    )
    try:
        switch, device, hass = make_connected_switch()
        client = device._client
        client.replies = [CLOCK_REPLY]

        for flag in ("is_awake", "sync_time"):
            device.is_awake = device.sync_time = True
            async with device._lock:
                await switch.async_update()
                await asyncio.sleep(0)
                setattr(device, flag, False)
            await asyncio.gather(*hass.tasks)
            assert client.clock_commands == 0, f"written without {flag}"

        device.is_awake = device.sync_time = True
        async with device._lock:
            await switch.async_update()
            await asyncio.sleep(0)
            now = datetime.datetime(2026, 1, 1, 7, 1)
        await asyncio.gather(*hass.tasks)
        assert client.clock_commands == 1, "the withdrawn sync was lost"
        assert client.clock_set_to == (7, 1), "set to the time of queueing"
    finally:
        switch_module.datetime = datetime


async def run_tests():
    await test_turn_on_enables_synchronisation()
    await test_turn_off_disables_synchronisation()
    await test_state_follows_the_device()
    await test_turn_on_sets_the_clock_once()
    await test_daily_resync_waits_a_day()
    await test_no_resync_while_disabled()
    await test_switch_methods_are_coroutines()
    await test_no_clock_command_while_in_standby()
    await test_turn_on_in_standby_syncs_on_wake_up()
    await test_unanswered_sync_is_retried_after_an_hour()
    await test_sync_stays_pending_through_shutdown()
    await test_only_the_clock_reply_confirms_the_sync()
    await test_overlapping_syncs_share_one_attempt_and_one_deadline()
    await test_disabled_or_removed_sync_is_not_written()
    await test_reply_from_before_the_write_does_not_confirm()
    await test_queued_sync_is_checked_again_at_the_write()
    print("[SUCCESS] Time sync switch verified.")


if __name__ == "__main__":
    asyncio.run(run_tests())
