"""Verify the pump has a circulation path without creating a heating request."""

import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.versatile_thermostat.boiler_pump_overrun import PumpOverrun
from custom_components.versatile_thermostat.boiler_capacity_settings import MINIMUM_CAPACITY, RADIATOR_RATING
from custom_components.versatile_thermostat.boiler_flow import (
    FLOW_ENABLED, FLOW_ENTITY, FLOW_MAX, FLOW_MIN, FLOW_REFERENCE, FLOW_SENSOR, PULSE_ENABLED,
)
from custom_components.versatile_thermostat.const import (
    CONF_CENTRAL_BOILER_ACTIVATION_DELAY_SEC, CONF_CENTRAL_BOILER_ACTIVATION_SRV,
    CONF_CENTRAL_BOILER_DEACTIVATION_SRV, CONF_KEEP_ALIVE_BOILER_DELAY_SEC,
)
from .test_boiler_pulse_pair import commands, pulse_system  # noqa: F401
from .test_central_boiler_startup import MANAGER_MODULE


def test_off_acknowledgement_starts_one_overrun_per_heating_run():
    pump = PumpOverrun(60)
    rooms = {"bedroom", "office"}
    pump.retain_path(0, False, {"bedroom"}, {"bedroom"}, rooms, set())
    pump.stopped(2)  # Initial OFF or keep-alive before any ignition.
    assert not pump.diagnostics(3)["active"]
    assert pump.retain_path(10, True, set(), {"bedroom"}, rooms, {"bedroom"}) == "bedroom"
    assert pump.retain_path(100, True, {"office"}, {"bedroom"}, rooms, {"bedroom"}) == "bedroom"
    pump.stopped(110)
    pump.stopped(150)  # Repeated OFF cannot restart the timer.
    assert pump.diagnostics(169)["remaining_sec"] == 1
    assert pump.retain_path(169.5, False, {"office"}, {"bedroom"}, rooms, {"bedroom"}) == "bedroom"
    assert pump.retain_path(170, False, {"office"}, {"bedroom"}, rooms, {"bedroom"}) is None
    assert not pump.diagnostics(170)["active"]


def test_handoff_requires_an_open_replacement_and_respects_zone_guards():
    pump = PumpOverrun(60)
    rooms = {"bedroom", "office"}
    pump.retain_path(0, True, {"bedroom"}, {"bedroom"}, rooms, set())
    pump.stopped(10)
    assert pump.retain_path(11, False, {"office"}, {"bedroom"}, rooms, {"bedroom"}) == "bedroom"
    assert pump.retain_path(12, False, {"office"}, rooms, rooms, {"bedroom"}) is None
    assert pump.diagnostics(12)["held_valve"] == "office"
    assert pump.retain_path(13, False, set(), {"office"}, rooms, {"office"}) == "office"
    assert pump.retain_path(14, False, set(), {"office"}, {"bedroom"}, {"office"}) is None
    assert pump.diagnostics(14)["held_valve"] is None
    pump.started()
    assert not pump.diagnostics(15)["active"]


def test_native_room_can_take_over_without_being_forced_open():
    pump = PumpOverrun(60)
    eligible = {"bedroom"}
    pump.retain_path(0, True, eligible, eligible, eligible, set())
    pump.stopped(10)
    assert pump.retain_path(11, False, {"native"}, eligible, eligible, eligible) == "bedroom"
    assert pump.retain_path(12, False, {"native"}, {"native", "bedroom"}, eligible, eligible) is None
    assert pump.diagnostics(12)["held_valve"] is None


@pytest.mark.freeze_time("2026-12-01 09:00:00")
@pytest.mark.parametrize("pulse_system", [{MINIMUM_CAPACITY: 7000}], indirect=True)
async def test_unknown_demand_stops_a_running_solo_rescue_and_keeps_circulation(hass, pulse_system, freezer):
    manager, bedroom, kitchen, calls = pulse_system
    bedroom.entry_infos = {RADIATOR_RATING: 1800}
    bedroom.current_temperature = bedroom.target_temperature - 1.1
    kitchen.current_temperature = kitchen.target_temperature + 1
    manager._nb_active_device_threshold_number_entity.native_value = 2
    manager._nb_active_device_number_entity.native_value = 1
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await manager.calculate_central_boiler_state(None)
        await hass.async_block_till_done()
        bedroom.boiler_pulse_valve_feedback = 1.0
        await manager.calculate_central_boiler_state(None)
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75
        manager._nb_active_device_number_entity.native_value = None
        calls.clear()
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        assert not manager.is_on and set(commands(calls)) == {0}
        assert manager.boiler_flow.pulse.diagnostics["pump_overrun"]["active"]
        assert bedroom.valve_open_percent == 100
        freezer.tick(timedelta(seconds=59))
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        assert bedroom.valve_open_percent == 100 and not manager.is_on
        assert set(commands(calls)) == {0}


@pytest.mark.freeze_time("2026-12-01 09:00:00")
async def test_failed_activation_and_rollback_retry_off_before_any_new_call(hass, pulse_system, freezer):
    manager, bedroom, _, calls = pulse_system
    pump = manager.boiler_flow.pulse.pump_overrun
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await manager.calculate_central_boiler_state(None)
        await hass.async_block_till_done()
        bedroom.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 1
        await manager.calculate_central_boiler_state(None)
        with patch.object(manager, "call_service", side_effect=HomeAssistantError("offline")) as service:
            await timer.call_args.args[2](None)
            assert [call.args[0] for call in service.await_args_list] == [
                manager._service_activate, manager._service_deactivate
            ]
        assert commands(calls)[-1] == 75
        assert not pump.diagnostics(time.monotonic())["active"]
        freezer.tick(timedelta(seconds=70))
        manager._nb_active_device_number_entity.native_value = None
        calls.clear()
        await manager._keep_alive_boiler(None)
        assert not manager.is_on
        assert commands(calls) and set(commands(calls)) == {0}
        assert pump.diagnostics(time.monotonic())["remaining_sec"] == 60
        assert bedroom.valve_open_percent == 100


@pytest.mark.freeze_time("2026-12-01 09:00:00")
@pytest.mark.parametrize("reload_coordinator", [False, True])
async def test_last_radiator_pump_path_survives_smartpi_thermal_cutoff(hass, pulse_system, freezer, reload_coordinator):
    manager, bedroom, _, calls = pulse_system
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await manager.calculate_central_boiler_state(None)
        await hass.async_block_till_done()
        bedroom.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 1
        await manager.calculate_central_boiler_state(None)
        await timer.call_args.args[2](None)
        assert manager.is_on and bedroom.valve_open_percent == 100

        bedroom.current_temperature = bedroom.target_temperature + 0.5
        bedroom.prop_algorithm.guards._guard_cut_active = True
        await manager.calculate_central_boiler_state(None)
        await hass.async_block_till_done()
        assert not manager.is_on and commands(calls)[-1] == 0
        assert bedroom.valve_open_percent == 100
        calls.clear()
        if reload_coordinator:
            manager.stop_listening()
            manager.post_init({
                CONF_CENTRAL_BOILER_ACTIVATION_SRV: "number.flow/number.set_value/value:75",
                CONF_CENTRAL_BOILER_DEACTIVATION_SRV: "number.flow/number.set_value/value:0",
                CONF_CENTRAL_BOILER_ACTIVATION_DELAY_SEC: 30, CONF_KEEP_ALIVE_BOILER_DELAY_SEC: 60,
                FLOW_ENABLED: True, FLOW_ENTITY: "number.flow", FLOW_SENSOR: "sensor.water",
                FLOW_MIN: 50, FLOW_MAX: 75, FLOW_REFERENCE: 75, PULSE_ENABLED: True,
            })
            assert manager.boiler_flow.pulse.diagnostics["pump_overrun"]["active"]
            await bedroom.async_control_heating()
            assert bedroom.valve_open_percent == 100
        freezer.tick(timedelta(seconds=59))
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        assert bedroom.valve_open_percent == 100
        assert not manager.is_on and set(commands(calls)) <= {0}
        freezer.tick(timedelta(seconds=1))
        await manager.calculate_central_boiler_state(None)
        await hass.async_block_till_done()
        assert bedroom.valve_open_percent == 100
        assert not manager.boiler_flow.pulse.diagnostics["pump_overrun"]["active"]
        assert not manager.is_on and set(commands(calls)) <= {0}


@pytest.mark.freeze_time("2026-12-01 09:00:00")
@pytest.mark.parametrize("confirm_replacement", [False, True])
async def test_last_path_waits_for_real_boiler_off_then_timer_or_replacement(
    hass, pulse_system, freezer, confirm_replacement
):
    manager, bedroom, kitchen, calls = pulse_system
    pulse = manager.boiler_flow.pulse
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await manager.calculate_central_boiler_state(None)
        await hass.async_block_till_done()
        bedroom.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 1
        await manager.calculate_central_boiler_state(None)
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75

        # Bedroom finishes in the same pass that another room requests heat.
        # Kitchen's valve is travelling, so the old path must remain open.
        bedroom.current_temperature = 21.3
        kitchen.current_temperature = 19.0
        with patch.object(manager, "call_service", side_effect=HomeAssistantError("offline")):
            await manager.calculate_central_boiler_state(None)
        await hass.async_block_till_done()
        assert manager.is_on and bedroom.valve_open_percent == 100
        assert kitchen.valve_open_percent == 100 and kitchen.boiler_pulse_valve_feedback == 0
        assert not pulse.pump_overrun.diagnostics(time.monotonic())["active"]

        freezer.tick(timedelta(seconds=70))
        bedroom.last_temperature_measure = kitchen.last_temperature_measure = dt_util.utcnow()
        await manager.calculate_central_boiler_state(None)
        await hass.async_block_till_done()
        assert not manager.is_on and commands(calls)[-1] == 0
        assert pulse.pump_overrun.diagnostics(time.monotonic())["remaining_sec"] == 60
        assert bedroom.valve_open_percent == 100

        freezer.tick(timedelta(seconds=59))
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        assert bedroom.valve_open_percent == 100 and not manager.is_on
        assert commands(calls)[-1] == 0
        assert pulse.pump_overrun.diagnostics(time.monotonic())["remaining_sec"] == 1
        if confirm_replacement:
            kitchen.boiler_pulse_valve_feedback = 1.0
        else:
            freezer.tick(timedelta(seconds=1))
        await manager.calculate_central_boiler_state(None)
        await hass.async_block_till_done()
        assert bedroom.valve_open_percent == 0 and kitchen.valve_open_percent == 100
        assert not manager.is_on
        assert commands(calls)[-1] == 0
