"""Verify helper retirement while heating and pump circulation share valve commands."""

from datetime import timedelta
from unittest.mock import patch

import pytest

from .test_boiler_capacity_pair import evaluate, pytestmark, rooms
from .test_boiler_pulse_pair import commands, pulse_system
from .test_central_boiler_startup import MANAGER_MODULE
from custom_components.versatile_thermostat.boiler_capacity_settings import RADIATOR_RATING


async def test_verified_solo_rescue_can_satisfy_heat_request_below_device_count_threshold(hass, rooms):
    manager, office, kitchen, living, calls = rooms
    kitchen.current_temperature = living.current_temperature = 18
    office.current_temperature = 18.9
    manager._nb_active_device_threshold_number_entity.native_value = 2
    manager._nb_active_device_number_entity.native_value = 1
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        office.boiler_pulse_valve_feedback = 0.03
        await evaluate(hass, manager)
        assert not timer.called and set(commands(calls)) <= {0}
        office.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        timer.assert_called_once()
        manager._nb_active_device_number_entity.native_value = None
        await timer.call_args.args[2](None)
        assert set(commands(calls)) <= {0}
        manager._nb_active_device_number_entity.native_value = 1
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on
        calls.clear()
        await manager._keep_alive_boiler(None)
        assert commands(calls)[-1] == 75


@pytest.mark.parametrize("outcome", ["closed", "expired", "too_warm", "lost_owner"])
async def test_surplus_partial_helper_can_finish_closing_on_the_same_run(hass, rooms, freezer, outcome):
    manager, office, kitchen, living, calls = rooms
    office.current_temperature = 18.9
    living.current_temperature = 18
    pulse = manager.boiler_flow.pulse
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        office.boiler_pulse_valve_feedback = kitchen.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 2
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on and pulse.diagnostics["capacity"]["helpers"] == [kitchen.entity_id]
        calls.clear()

        # The living room and office alone are sufficient once both are open.
        living.target_temperature = 20.5
        await evaluate(hass, manager)
        assert manager.is_on and living.valve_open_percent == kitchen.valve_open_percent == 100
        living.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == 0
        assert manager.is_on and 0 not in commands(calls)
        assert pulse.diagnostics["capacity"]["reason"] == "capacity_ready"
        kitchen.boiler_pulse_valve_feedback = 0.4
        await manager._keep_alive_boiler(None)
        assert manager.is_on and 0 not in commands(calls)
        if outcome == "closed":
            kitchen.boiler_pulse_valve_feedback = 0.0
            freezer.tick(timedelta(seconds=181))
        elif outcome == "expired":
            freezer.tick(timedelta(seconds=181))
        elif outcome == "too_warm":
            kitchen.current_temperature = 18
        else:
            office.hvac_mode = "off"
        await evaluate(hass, manager)
        timer.assert_called_once()
        if outcome == "closed":
            assert manager.is_on and 0 not in commands(calls)
        else:
            assert not manager.is_on and commands(calls)[-1] == 0


async def test_retiring_hot_helper_must_confirm_closed_before_other_rooms_can_fire(hass, rooms):
    manager, office, kitchen, living, calls = rooms
    kitchen.entry_infos[RADIATOR_RATING] = 5500
    pulse = manager.boiler_flow.pulse
    pulse.pump_overrun.duration = 60
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert office.valve_open_percent == living.valve_open_percent == 100
        assert kitchen.valve_open_percent == 0
        office.boiler_pulse_valve_feedback = living.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 2
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on

        living.current_temperature = 17.95
        kitchen.current_temperature = 16.65
        await evaluate(hass, manager)
        assert not manager.is_on and commands(calls)[-1] == 0
        assert living.valve_open_percent == 0
        assert kitchen.valve_open_percent == office.valve_open_percent == 100
        assert pulse.diagnostics["pump_overrun"]["active"]
        kitchen.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        assert pulse.reason == "waiting_for_helper_to_close"
        assert not pulse.permits_heat()
        assert manager.boiler_flow.context_for(living)["boiler_active"] is False
        await manager._keep_alive_boiler(None)
        assert commands(calls)[-1] == 0
        living.boiler_pulse_valve_feedback = 0.0
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75
