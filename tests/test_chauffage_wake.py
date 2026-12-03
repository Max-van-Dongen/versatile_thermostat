"""Exercise scheduler-owned early HVAC wakes through an actual HA climate entity."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from homeassistant.components.climate import HVACMode
from pytest_homeassistant.common import MockConfigEntry

from custom_components.versatile_thermostat.chauffage_schedule import schedule_hint
from custom_components.versatile_thermostat.feature_chauffage_wake import ScheduledWake
from .commons import create_thermostat
from .const import (
    DOMAIN, MOCK_ADVANCED_CONFIG, MOCK_DEFAULT_CENTRAL_CONFIG, MOCK_DEFAULT_FEATURE_CONFIG,
    MOCK_TH_OVER_CLIMATE_CENTRAL_MAIN_CONFIG, MOCK_TH_OVER_CLIMATE_MAIN_CONFIG,
    MOCK_TH_OVER_CLIMATE_TYPE_CONFIG, MOCK_TH_OVER_CLIMATE_USER_CONFIG,
)
from .test_chauffage_schedule import entry, project, register


@pytest.fixture
async def borrowed_room(hass, fake_temp_sensor, fake_ext_temp_sensor, fake_underlying_climate):
    fake_temp_sensor.set_native_value(17)
    fake_ext_temp_sensor.set_native_value(8)
    config = MockConfigEntry(
        domain=DOMAIN, title="TheOverClimateMockName", unique_id="early-wake-room",
        version=2, minor_version=2,
        data=(MOCK_TH_OVER_CLIMATE_USER_CONFIG | MOCK_TH_OVER_CLIMATE_MAIN_CONFIG
              | MOCK_TH_OVER_CLIMATE_CENTRAL_MAIN_CONFIG | MOCK_TH_OVER_CLIMATE_TYPE_CONFIG
              | MOCK_ADVANCED_CONFIG | MOCK_DEFAULT_FEATURE_CONFIG | MOCK_DEFAULT_CENTRAL_CONFIG),
    )
    zone = await create_thermostat(hass, config, "climate.theoverclimatemockname")
    await zone.async_set_hvac_mode(HVACMode.OFF)
    await zone.async_set_temperature(temperature=22)
    source = entry(hass)
    upcoming = register(hass, source, zone, "next_change")
    planned = register(hass, source, zone, "schedule")
    override = register(hass, source, zone, "override")
    hass.states.async_set(planned, "unknown", {"hvac_mode": "off", "preset_name": None})
    hass.states.async_set(override, "off")
    now = datetime.now(timezone.utc)
    project(hass, upcoming, when=(now + timedelta(minutes=40)).isoformat(), hvac_mode="heat", temperature=20)
    hint = schedule_hint(hass, zone, now.timestamp())
    assert hint is not None
    return zone, hint, planned, override, now.timestamp()


@pytest.mark.parametrize("release", ["call_ends", "next_change_removed", "unload", "new_slot", "override",
                                      "manual_same_mode", "manual_off", "actual_start", "physical_target",
                                      "canceled_at_deadline"])
async def test_shared_wake_handoff(hass, borrowed_room, release):
    zone, hint, planned, override, now = borrowed_room
    key = zone.entity_id
    wake = ScheduledWake(hass)
    assert wake.eligible(zone, hint)
    with patch.object(zone, "async_set_hvac_mode", wraps=zone.async_set_hvac_mode) as mode:
        wake.sync({key: zone}, {}, now)
        await hass.async_block_till_done()
        assert mode.call_count == 0
        wake.sync({key: zone}, {key: hint}, now)
        assert wake.owns(key)
        await hass.async_block_till_done()
        assert str(zone.hvac_mode) == "heat"
        assert zone.target_temperature == 22
        state = hass.states.get(key)
        assert state.context.parent_id == hass.states.get(hint.sensor).context.id
        assert state.attributes["specific_states"]["chauffage_wake_until"] == hint.starts_at
        assert mode.call_count == 1
        wake.sync({key: zone}, {key: hint}, now + 5)
        await hass.async_block_till_done()
        assert mode.call_count == 1

        if release in ("next_change_removed", "canceled_at_deadline"):
            hass.states.async_remove(hint.sensor)
        if release == "override":
            hass.states.async_set(override, "on")
        if release in ("new_slot", "actual_start"):
            hass.states.async_set(planned, "comfort", {"hvac_mode": "heat", "preset_name": "comfort"})
        if release in ("manual_same_mode", "manual_off"):
            external_mode = "heat" if release == "manual_same_mode" else "off"
            await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": key, "hvac_mode": external_mode},
                                           blocking=True)
            assert zone.chauffage_wake_until is None
        if release == "physical_target":
            zone._adopt_underlying_value("climate.mock_climate", "temperature", 23)
            assert zone.requested_state.target_temperature == 23
        before = mode.call_count
        if release == "unload":
            wake.stop()
        else:
            wake.sync({key: zone}, {}, hint.starts_at if release in ("actual_start", "canceled_at_deadline") else now + 15)
        if release in ("actual_start", "canceled_at_deadline"):
            with patch("custom_components.versatile_thermostat.feature_chauffage_wake.time.time",
                       return_value=hint.starts_at):
                await hass.async_block_till_done()
        else:
            await hass.async_block_till_done()
        assert not wake.owns(key)
        assert zone.chauffage_wake_until is None
        assert "chauffage_wake_until" not in hass.states.get(key).attributes["specific_states"]
        expect_restore = release in ("call_ends", "next_change_removed", "unload", "canceled_at_deadline")
        assert mode.call_count == before + expect_restore
        assert str(zone.hvac_mode) == ("off" if expect_restore or release == "manual_off" else "heat")
        if release == "manual_off":
            wake.sync({key: zone}, {key: hint}, now + 20)
            await hass.async_block_till_done()
            assert mode.call_count == before


async def test_cancel_before_scheduled_wake_runs(hass, borrowed_room):
    zone, hint, _, _, now = borrowed_room
    wake = ScheduledWake(hass)
    with patch.object(zone, "async_set_hvac_mode", wraps=zone.async_set_hvac_mode) as mode:
        wake.sync({zone.entity_id: zone}, {zone.entity_id: hint}, now)
        wake.sync({zone.entity_id: zone}, {}, now)
        await hass.async_block_till_done()
        assert not wake.owns(zone.entity_id)
        mode.assert_not_awaited()


@pytest.mark.parametrize("after_deadline", [False, True])
async def test_restart_discards_unhanded_borrowed_heat(hass, borrowed_room, after_deadline):
    zone, hint, _, _, now = borrowed_room
    wake = ScheduledWake(hass)
    wake.sync({zone.entity_id: zone}, {zone.entity_id: hint}, now)
    await hass.async_block_till_done()
    saved = hass.states.get(zone.entity_id)
    assert saved.state == "heat"
    wake.stop()
    await hass.async_block_till_done()
    if after_deadline:
        zone._set_now(datetime.fromtimestamp(hint.starts_at + 60, timezone.utc))
    with patch.object(zone, "async_get_last_state", return_value=saved):
        await zone.get_my_previous_state()
    assert str(zone.requested_state.hvac_mode) == "off"
    assert str(zone.current_state.hvac_mode) == "off"


async def test_denied_rollback_retries_after_coordinator_unload(hass, borrowed_room):
    zone, hint, _, _, now = borrowed_room
    wake = ScheduledWake(hass)
    wake.sync({zone.entity_id: zone}, {zone.entity_id: hint}, now)
    await hass.async_block_till_done()
    with patch.object(zone, "async_set_hvac_mode") as refused, patch.object(hass.loop, "call_later") as later:
        wake.stop()
        await hass.async_block_till_done()
        refused.assert_awaited_once()
    assert wake.owns(zone.entity_id)
    assert ScheduledWake(hass).owns(zone.entity_id)
    delay, callback, lease = next(call.args for call in later.call_args_list if call.args[1] == wake._queue)
    assert delay == 15
    callback(lease)
    await hass.async_block_till_done()
    assert not wake.owns(zone.entity_id)
    assert str(zone.hvac_mode) == "off"


async def test_overrun_keeps_only_an_existing_wake_until_pump_finishes(hass, borrowed_room):
    zone, hint, _, _, now = borrowed_room
    key = zone.entity_id
    wake = ScheduledWake(hass)
    wake.sync({key: zone}, {}, now, pump_path=key)
    await hass.async_block_till_done()
    assert str(zone.hvac_mode) == "off"
    wake.sync({key: zone}, {key: hint}, now)
    await hass.async_block_till_done()
    hass.states.async_set(hint.sensor, "unknown")
    wake.sync({key: zone}, {}, now + 5, pump_path=key)
    await hass.async_block_till_done()
    assert wake.owns(key)
    assert str(zone.hvac_mode) == "heat"
    with patch.object(hass.loop, "call_later") as later:
        wake.stop(pump_path=key, pump_seconds=5)
        await hass.async_block_till_done()
    assert wake.owns(key)
    assert str(zone.hvac_mode) == "heat"
    delay, callback, lease = next(call.args for call in later.call_args_list if call.args[1] == wake._queue)
    assert 0 < delay <= 5
    with patch("custom_components.versatile_thermostat.feature_chauffage_wake.time.monotonic",
               return_value=lease.pump_until + 1):
        callback(lease)
        await hass.async_block_till_done()
    assert not wake.owns(key)
    assert str(zone.hvac_mode) == "off"
