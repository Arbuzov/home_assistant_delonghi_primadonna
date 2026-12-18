"""Regressions for DelongiPrimadonnaUtilitySensor restore and rollover."""

import os
import sys
from types import SimpleNamespace

from homeassistant.helpers.restore_state import RestoreEntity

sys.path.append(
    os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "custom_components",
        )
    )
)

from delonghi_primadonna.device import DelongiPrimadonna  # noqa: E402
from delonghi_primadonna.sensor import \
    DelongiPrimadonnaUtilitySensor  # noqa: E402

CONFIG = {
    "mac": "00:11:22:33:44:55",
    "model": "TEST",
    "name": "TEST",
}


def make_utility_sensor(period="daily", last_state=None):
    device = DelongiPrimadonna(CONFIG, None)
    sensor = DelongiPrimadonnaUtilitySensor(
        device,
        None,
        f"{period}_coffee",
        -3077,
        f"{period.title()} Coffee",
        period=period,
    )

    async def fake_get_last_state():
        return last_state

    sensor.async_get_last_state = fake_get_last_state
    return sensor, device


async def restore_sensor(sensor):
    """Run async_added_to_hass without requiring a full HomeAssistant core."""
    original = RestoreEntity.async_added_to_hass

    async def noop_restore(_self):
        return None

    RestoreEntity.async_added_to_hass = noop_restore
    try:
        await sensor.async_added_to_hass()
    finally:
        RestoreEntity.async_added_to_hass = original


async def test_utility_sensor_keeps_restored_value_before_live_stats_arrive():
    """Do not overwrite restored usage with 0 before BLE stats arrive."""
    probe, _ = make_utility_sensor(period="weekly")
    current_period = probe._current_period_id
    last_state = SimpleNamespace(
        state="17",
        attributes={"start_value": 7598, "last_period_id": current_period},
    )
    sensor, device = make_utility_sensor(
        period="weekly", last_state=last_state
    )
    await restore_sensor(sensor)

    # Before BLE delivers statistics, restored delta (17.0) must survive
    assert sensor.native_value == 17.0
    assert sensor._start_value == 7598
    assert sensor._last_period_id == current_period

    # Once live statistics arrive, delta continues smoothly without a 0 drop
    device.statistics[-3077] = 7615
    assert sensor.native_value == 17

    # Subsequent live usage updates are computed from the live lifetime total
    device.statistics[-3077] = 7618
    assert sensor.native_value == 20


async def test_utility_sensor_waits_for_live_stats_after_offline_rollover():
    """If the period changed while HA was down, wait for lifetime stats."""
    last_state = SimpleNamespace(
        state="17",
        attributes={"start_value": 7598, "last_period_id": "1999-01-01"},
    )
    sensor, device = make_utility_sensor(period="daily", last_state=last_state)
    await restore_sensor(sensor)

    # Must not use restored period delta (17.0) as new lifetime start_value
    assert sensor.native_value is None
    assert sensor._start_value == 7598
    assert sensor._last_period_id == "1999-01-01"

    # Once live lifetime total arrives, new period anchors to 7615 cleanly
    device.statistics[-3077] = 7615
    assert sensor.native_value == 0
    assert sensor._start_value == 7615
    assert sensor._last_period_id == sensor._current_period_id


async def test_utility_sensor_does_not_call_write_ha_state_in_native_value():
    """Property native_value must not trigger async_write_ha_state()."""
    sensor, device = make_utility_sensor(period="daily")

    def fail_write():
        raise AssertionError("async_write_ha_state called inside native_value")

    sensor.async_write_ha_state = fail_write
    device.statistics[-3077] = 7615

    assert sensor.native_value == 0
    assert sensor._start_value == 7615
