"""Exercise a real 30-minute capacity wait across telemetry interruptions."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import UnitOfTemperature

from custom_components.versatile_thermostat.boiler_capacity_settings import (
    HELPER_ALLOWANCE, HELPER_ENABLED, MINIMUM_CAPACITY, OVERRIDE_DEFICIT, OVERRIDE_WAIT, RADIATOR_RATING,
)

from .test_boiler_pulse_pair import commands, pulse_system
from .test_central_boiler_startup import MANAGER_MODULE


pytestmark = [
    pytest.mark.freeze_time("2026-12-01 09:00:00"),
    pytest.mark.parametrize("pulse_system", [{
        MINIMUM_CAPACITY: 7000, OVERRIDE_WAIT: 30, OVERRIDE_DEFICIT: 1.0,
    }], indirect=True),
]


async def evaluate(hass, manager):
    await manager.calculate_central_boiler_state(None)
    await hass.async_block_till_done()


def report_water(hass, value):
    hass.states.async_set("sensor.water", value, {"unit_of_measurement": UnitOfTemperature.CELSIUS})


async def wait_29_minutes(hass, freezer, system):
    manager, bedroom, kitchen, calls = system
    bedroom.entry_infos = {RADIATOR_RATING: 2200}
    kitchen.prop_algorithm._set_linear_output(0.0)
    await evaluate(hass, manager)
    assert bedroom.valve_open_percent == 100
    bedroom.boiler_pulse_valve_feedback = 1.0
    manager._nb_active_device_number_entity.native_value = 1
    for minutes in (5, 5, 5, 5, 5, 4):
        freezer.tick(timedelta(minutes=minutes))
        report_water(hass, 31)
        await evaluate(hass, manager)
    assert manager.boiler_flow.pulse.diagnostics["capacity"]["waiting_seconds"][bedroom.entity_id] == 29 * 60
    assert set(commands(calls)) <= {0}


@pytest.mark.parametrize("cancel_during_outage", [False, True])
async def test_supply_failure_only_preserves_the_wait_for_a_continuous_call(hass, pulse_system, freezer, cancel_during_outage):
    manager, bedroom, _, calls = pulse_system
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await wait_29_minutes(hass, freezer, pulse_system)
        report_water(hass, "unavailable")
        await evaluate(hass, manager)
        if cancel_during_outage:
            bedroom.hvac_mode = "off"
            await evaluate(hass, manager)
        freezer.tick(timedelta(seconds=61))
        await manager._keep_alive_boiler(None)
        assert not manager.is_on and set(commands(calls)) <= {0}
        timer.assert_not_called()

        bedroom.hvac_mode = "heat"
        report_water(hass, 31)
        await evaluate(hass, manager)
        assert bedroom.valve_open_percent == 100
        # A fresh physical confirmation may arrive after ordinary regulation
        # has given the coordinator ownership back.
        bedroom.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        if cancel_during_outage:
            assert manager.boiler_flow.pulse.diagnostics["capacity"]["waiting_seconds"][bedroom.entity_id] == 0
            assert set(commands(calls)) <= {0}
            timer.assert_not_called()
            return
        timer.assert_called_once()
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75


async def test_waiting_room_reconfirms_once_if_its_full_open_report_expires(hass, pulse_system, freezer):
    manager, bedroom, _, calls = pulse_system
    bedroom.async_reconfirm_boiler_pulse_opening = AsyncMock()
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await wait_29_minutes(hass, freezer, pulse_system)
        freezer.tick(timedelta(seconds=61))
        # The real valve readback stops authorizing heat after 1800 seconds
        # even though its endpoint still shows an unchanged open position.
        bedroom.boiler_pulse_valve_feedback = None
        bedroom.reported_positions = (1.0, 1.0)
        await evaluate(hass, manager)
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        bedroom.async_reconfirm_boiler_pulse_opening.assert_awaited_once()
        assert bedroom.valve_open_percent == 100
        assert not manager.is_on and set(commands(calls)) <= {0}
        timer.assert_not_called()

        bedroom.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        timer.assert_called_once()
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75


async def test_remaining_helper_circulates_after_caller_switches_off_without_restarting_heat(hass, pulse_system, freezer):
    manager, bedroom, kitchen, calls = pulse_system
    bedroom.entry_infos = {RADIATOR_RATING: 3200}
    kitchen.target_temperature = 17
    kitchen.current_temperature = 17.3
    kitchen.entry_infos = {RADIATOR_RATING: 4500, HELPER_ENABLED: True, HELPER_ALLOWANCE: 1.0}
    kitchen.prop_algorithm._set_linear_output(0.0)
    kitchen.prop_algorithm.guards._guard_cut_active = True
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert bedroom.valve_open_percent == kitchen.valve_open_percent == 100
        bedroom.boiler_pulse_valve_feedback = kitchen.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 2
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75

        # A local shutdown removes the caller physically, leaving the helper as
        # the only open radiator. It still has headroom up to its own limit.
        bedroom.hvac_mode = "off"
        bedroom.valve_open_percent = bedroom.boiler_pulse_valve_feedback = 0
        manager._nb_active_device_number_entity.native_value = 1
        await evaluate(hass, manager)
        assert not manager.is_on and commands(calls)[-1] == 0
        calls.clear()
        freezer.tick(timedelta(seconds=59))
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        assert kitchen.valve_open_percent == 100
        assert manager.boiler_flow.context_for(kitchen)["boiler_active"] is False
        assert not manager.is_on and set(commands(calls)) <= {0}
        freezer.tick(timedelta(seconds=1))
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == 0
        assert not manager.is_on and set(commands(calls)) <= {0}
