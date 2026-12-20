"""A new heating run must not inherit an expired clock from a long idle period."""

from datetime import timedelta
from unittest.mock import patch

import pytest

from homeassistant.components.climate import HVACAction
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed_exact

from custom_components.versatile_thermostat.feature_temperature_watchdog import (
    ATTR_TEMPERATURE_WATCHDOG,
)
from custom_components.versatile_thermostat.vtherm_hvac_mode import (
    VThermHvacMode_HEAT,
    VThermHvacMode_OFF,
)

from .test_temperature_watchdog import NOTIFICATIONS, WATCHDOG_TIMEOUT_SEC, advance, room_factory


pytestmark = pytest.mark.freeze_time("2026-12-20 06:49:32+00:00")


@pytest.mark.parametrize("inactive_action", [HVACAction.OFF, HVACAction.IDLE])
async def test_scheduled_start_after_long_inactivity_gets_full_thirty_five_minutes(
    hass, freezer, room_factory, inactive_action,
):
    """Reproduce the short morning pulse followed by the 09:45 scheduled start.

    The climate stays in heat mode throughout. Its source last changed a little
    more than 35 minutes before the schedule, which is valid while inactive.
    """
    room = await room_factory(name="living_room")
    with patch(NOTIFICATIONS, return_value=None) as notify:
        await advance(hass, freezer, 8)
        await room.publish(inactive_action)
        await advance(hass, freezer, 4744)
        await room.report("17.6")
        await advance(hass, freezer, 2177)
        assert not room.manager.is_detected

        heating_started = dt_util.utcnow()
        await room.publish(HVACAction.HEATING, temperature=20.5)
        # An inherited deadline is already in the past and fires immediately.
        async_fire_time_changed_exact(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert not room.manager.is_detected
        assert room.thermostat.requested_state.hvac_mode == VThermHvacMode_HEAT
        state = hass.states.get(room.thermostat.entity_id)
        assert state.attributes[ATTR_TEMPERATURE_WATCHDOG]["heating_started_at"] == (
            heating_started.isoformat()
        )
        notify.assert_not_called()

        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
        assert not room.manager.is_detected
        await advance(hass, freezer, 1)
        assert room.manager.is_detected
        assert room.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF
        notify.assert_called_once()


@pytest.mark.parametrize("inactive_seconds", [1199, 1200])
async def test_new_run_boundary_counts_continuous_inactivity_across_climate_updates(
    hass, freezer, room_factory, inactive_seconds,
):
    """Only a full twenty minutes inactive ends the previous heating session."""
    room = await room_factory()
    # The original report deadline will have passed in both boundary cases.
    await advance(hass, freezer, 16 * 60)
    await room.publish(HVACAction.OFF)
    await advance(hass, freezer, 600)
    await room.publish(HVACAction.IDLE, temperature=17)
    await advance(hass, freezer, 300)
    await room.publish(HVACAction.OFF, unrelated_attribute="updated")
    await advance(hass, freezer, inactive_seconds - 900)
    assert not room.manager.is_detected

    with patch(NOTIFICATIONS, return_value=None) as notify:
        await room.publish(HVACAction.HEATING, temperature=20.5)
        async_fire_time_changed_exact(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        if inactive_seconds < 1200:
            assert room.manager.is_detected
            notify.assert_called_once()
        else:
            assert not room.manager.is_detected
            notify.assert_not_called()
            await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
            assert not room.manager.is_detected
            await advance(hass, freezer, 1)
            assert room.manager.is_detected
            notify.assert_called_once()


async def test_repeated_short_heating_cycles_do_not_keep_silent_sensor_alive(
    hass, freezer, room_factory,
):
    """Ordinary duty cycling must not repeatedly restart the safety grace period."""
    room = await room_factory()
    with patch(NOTIFICATIONS, return_value=None) as notify:
        for inactive_action in (HVACAction.OFF, HVACAction.IDLE, HVACAction.OFF):
            await advance(hass, freezer, 500)
            await room.publish(inactive_action)
            await advance(hass, freezer, 100)
            await room.publish(HVACAction.HEATING)
            assert not room.manager.is_detected
        await advance(hass, freezer, 299)
        assert not room.manager.is_detected
        notify.assert_not_called()
        await advance(hass, freezer, 1)
        assert room.manager.is_detected
        assert room.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF
        notify.assert_called_once()


async def test_idle_sensor_report_keeps_original_inactive_expiry_without_control_tick(
    hass, freezer, room_factory,
):
    """Fresh sensor data renews report safety without prolonging an inactive run."""
    room = await room_factory()
    await advance(hass, freezer, 8)
    await room.publish(HVACAction.OFF)
    inactive_since = dt_util.utcnow().isoformat()
    await advance(hass, freezer, 1199)
    await room.report("17.6")
    state = hass.states.get(room.thermostat.entity_id)
    assert state.attributes[ATTR_TEMPERATURE_WATCHDOG]["inactive_since"] == inactive_since
    assert state.attributes[ATTR_TEMPERATURE_WATCHDOG]["heating_started_at"] is not None

    with patch(NOTIFICATIONS, return_value=None) as notify:
        # No room publication or control refresh occurs at the expiry boundary.
        await advance(hass, freezer, 1)
        state = hass.states.get(room.thermostat.entity_id)
        diagnostics = state.attributes[ATTR_TEMPERATURE_WATCHDOG]
        assert diagnostics["inactive_since"] is None
        assert diagnostics["heating_started_at"] is None
        assert diagnostics["deadline"] is None
        assert not room.manager.is_detected
        assert room.thermostat.requested_state.hvac_mode == VThermHvacMode_HEAT
        room.thermostat.update_states.assert_not_awaited()
        notify.assert_not_called()


async def test_inactive_expiry_observes_new_heating_before_room_callback(
    hass, freezer, room_factory,
):
    """A simultaneous new heating action must not inherit the expired run clock."""
    room = await room_factory()
    await advance(hass, freezer, 16 * 60)
    await room.publish(HVACAction.OFF)
    freezer.tick(timedelta(seconds=1200))
    heating_started = dt_util.utcnow()

    # The device's live action has changed, but its climate event has not run.
    # Unlike publish(), this deliberately does not flush the HA callback queue.
    room.thermostat.hvac_action = HVACAction.HEATING
    state = hass.states.get(room.thermostat.entity_id)
    assert state.attributes["hvac_action"] == HVACAction.OFF
    with patch(NOTIFICATIONS, return_value=None) as notify:
        async_fire_time_changed_exact(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert not room.manager.is_detected
        assert room.thermostat.requested_state.hvac_mode == VThermHvacMode_HEAT
        state = hass.states.get(room.thermostat.entity_id)
        assert state.attributes[ATTR_TEMPERATURE_WATCHDOG]["heating_started_at"] == (
            heating_started.isoformat()
        )
        assert state.attributes[ATTR_TEMPERATURE_WATCHDOG]["inactive_since"] is None
        notify.assert_not_called()
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
        assert not room.manager.is_detected
        await advance(hass, freezer, 1)
        assert room.manager.is_detected
        notify.assert_called_once()


async def test_reload_preserves_inactive_time_when_starting_a_new_heating_run(
    hass, freezer, room_factory,
):
    """Reloading halfway through a long idle period must not revive its old clock."""
    room = await room_factory()
    await advance(hass, freezer, 16 * 60)
    await room.publish(HVACAction.OFF)
    await advance(hass, freezer, 600)
    saved = room.saved_state()
    room.manager.stop_listening()
    await advance(hass, freezer, 600)

    replacement = await room_factory(action=HVACAction.OFF, restore=saved)
    assert not replacement.manager.is_detected
    await replacement.publish(HVACAction.HEATING)
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not replacement.manager.is_detected
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
    assert not replacement.manager.is_detected
    await advance(hass, freezer, 1)
    assert replacement.manager.is_detected
    assert replacement.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF


@pytest.mark.parametrize("inactive_action", [HVACAction.OFF, HVACAction.IDLE])
async def test_upgrade_discards_legacy_inactive_session_with_no_stop_timestamp(
    hass, freezer, room_factory, inactive_action,
):
    """The previous version saved inactive sessions indefinitely without an end."""
    room = await room_factory()
    await advance(hass, freezer, 8)
    await room.publish(inactive_action)
    saved = room.saved_state()
    saved.attributes[ATTR_TEMPERATURE_WATCHDOG].pop("inactive_since", None)
    room.manager.stop_listening()
    await advance(hass, freezer, 7200)

    replacement = await room_factory(action=inactive_action, restore=saved)
    await replacement.publish(HVACAction.HEATING)
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not replacement.manager.is_detected
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
    assert not replacement.manager.is_detected
    await advance(hass, freezer, 1)
    assert replacement.manager.is_detected


async def test_upgrade_keeps_legacy_active_heating_deadline(
    hass, freezer, room_factory,
):
    """Migrating an actually heating room must not grant repeated new grace."""
    room = await room_factory()
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 10)
    saved = room.saved_state()
    saved.attributes[ATTR_TEMPERATURE_WATCHDOG].pop("inactive_since", None)
    room.manager.stop_listening()

    replacement = await room_factory(restore=saved)
    await advance(hass, freezer, 9)
    assert not replacement.manager.is_detected
    await advance(hass, freezer, 1)
    assert replacement.manager.is_detected
    assert replacement.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF


@pytest.mark.parametrize("report", ["none", "before_heating", "during_heating"])
@pytest.mark.parametrize("downtime_minutes", [2, 17])
async def test_upgrade_recalculates_active_twenty_minute_deadline(
    hass, freezer, room_factory, report, downtime_minutes,
):
    """Unloaded time counts toward the new timeout even across the old deadline."""
    room = await room_factory(action=HVACAction.IDLE)
    if report == "before_heating":
        await room.report("17.2")
    # Keep the cached reading older than the run so it cannot renew on restore.
    await advance(hass, freezer, 60)
    await room.publish(HVACAction.HEATING)
    if report == "during_heating":
        await advance(hass, freezer, 300)
        await room.report("17.4")
    anchor = dt_util.utcnow()

    await advance(hass, freezer, 19 * 60)
    saved = room.saved_state()
    saved.attributes[ATTR_TEMPERATURE_WATCHDOG].update(
        timeout_seconds=1200,
        deadline=(anchor + timedelta(minutes=20)).isoformat(),
    )
    room.manager.stop_listening()
    await advance(hass, freezer, downtime_minutes * 60)

    replacement = await room_factory(restore=saved)
    diagnostics = replacement.saved_state().attributes[ATTR_TEMPERATURE_WATCHDOG]
    deadline = anchor + timedelta(seconds=WATCHDOG_TIMEOUT_SEC)
    assert diagnostics["timeout_seconds"] == WATCHDOG_TIMEOUT_SEC
    assert diagnostics["deadline"] == deadline.isoformat()
    remaining = (deadline - dt_util.utcnow()).total_seconds()
    if remaining > 0:
        await advance(hass, freezer, remaining - 1)
        assert not replacement.manager.is_detected
        await advance(hass, freezer, 1)
    else:
        await advance(hass, freezer, 0)
    assert replacement.manager.is_detected
    assert replacement.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF


@pytest.mark.parametrize("legacy", [False, True])
async def test_upgrade_keeps_a_latched_fault_until_valid_report(
    hass, freezer, room_factory, legacy,
):
    """A fault that already fired at 20 minutes must survive the longer timeout."""
    room = await room_factory()
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC)
    assert room.manager.is_detected
    saved = room.saved_state()
    diagnostics = saved.attributes[ATTR_TEMPERATURE_WATCHDOG]
    diagnostics.update(
        timeout_seconds=1200,
        heating_started_at=(dt_util.utcnow() - timedelta(minutes=20)).isoformat(),
    )
    if legacy:
        diagnostics.pop("inactive_since")
    room.manager.stop_listening()

    replacement = await room_factory(
        mode=VThermHvacMode_OFF, action=HVACAction.OFF, restore=saved,
    )
    assert replacement.manager.is_detected
    assert replacement.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF
    await advance(hass, freezer, 1)
    await replacement.report("17.1")
    assert not replacement.manager.is_detected
    assert replacement.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF
