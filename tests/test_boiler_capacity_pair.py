"""Exercise radiator capacity with the actual SmartPI and central boiler write paths."""

from datetime import timedelta
from unittest.mock import patch

import pytest

from homeassistant.const import UnitOfTemperature
from homeassistant.util import dt as dt_util

from custom_components.versatile_thermostat.boiler_capacity_settings import (
    HELPER_ALLOWANCE, HELPER_ENABLED, HELPER_MAX_TEMP, MINIMUM_CAPACITY, OVERRIDE_DEFICIT,
    OVERRIDE_WAIT, PUMP_OVERRUN, RADIATOR_RATING,
)

from .test_boiler_pulse_pair import ReportedValveRoom, commands, pulse_system
from .test_central_boiler_startup import MANAGER_MODULE


pytestmark = [
    pytest.mark.freeze_time("2026-12-01 09:00:00"),
    pytest.mark.parametrize("pulse_system", [{
        MINIMUM_CAPACITY: 7000, OVERRIDE_WAIT: 30, OVERRIDE_DEFICIT: 1.0, PUMP_OVERRUN: 0,
    }], indirect=True),
]


@pytest.fixture
def rooms(hass, pulse_system):
    manager, office, kitchen, calls = pulse_system
    office.entity_id = "climate.office"
    office.target_temperature = 20
    office.current_temperature = 19.7
    office.entry_infos = {RADIATOR_RATING: 2500}
    kitchen.target_temperature = kitchen.current_temperature = 17
    kitchen.entry_infos = {RADIATOR_RATING: 1800, HELPER_ENABLED: True, HELPER_ALLOWANCE: 1.0}
    kitchen.prop_algorithm._set_linear_output(0.0)
    living = ReportedValveRoom(hass, manager, "living", 17, 0)
    living.target_temperature = 17
    living.entry_infos = {RADIATOR_RATING: 4800, HELPER_ENABLED: True, HELPER_ALLOWANCE: 1.0}
    hass.data["climate"].entities.append(living)
    return manager, office, kitchen, living, calls


async def evaluate(hass, manager):
    await manager.calculate_central_boiler_state(None)
    await hass.async_block_till_done()


async def test_office_and_smallest_sufficient_helper_must_confirm_capacity(hass, rooms):
    manager, office, kitchen, living, calls = rooms
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        # All devices initially report closed. A real request still prepares
        # the caller and helper before the active device count increases.
        await evaluate(hass, manager)
        assert office.valve_open_percent == living.valve_open_percent == 100
        assert kitchen.valve_open_percent == 0
        assert living.prop_algorithm.boiler_heat_request(1)["demand"] == 0
        manager._nb_active_device_number_entity.native_value = 2
        office.boiler_pulse_valve_feedback = 1.0
        living.boiler_pulse_valve_feedback = 0.99
        await manager._keep_alive_boiler(None)
        timer.assert_not_called()
        assert set(commands(calls)) <= {0}

        living.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        timer.assert_called_once()
        # Losing even one percent during the delayed start must cancel the write.
        living.boiler_pulse_valve_feedback = 0.99
        await timer.call_args.args[2](None)
        assert not manager.is_on
        assert set(commands(calls)) <= {0}
        living.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75

        # Its normal pulse band ends at 17.2 C. The independent helper
        # allowance lets it continue past that, then withdraws it by 18 C.
        living.current_temperature = 17.3
        await evaluate(hass, manager)
        assert manager.is_on and living.valve_open_percent == 100
        living.current_temperature = 18
        await evaluate(hass, manager)
        assert not manager.is_on and commands(calls)[-1] == 0
        assert living.valve_open_percent == 0
        assert office.current_temperature < office.target_temperature


@pytest.mark.parametrize(("start", "maximum", "ceiling"), [(17.4, None, 18), (19, 20, 20)])
async def test_selected_helper_can_heat_past_normal_smartpi_cut_then_coast_to_its_own_ceiling(
    hass, rooms, start, maximum, ceiling,
):
    manager, bedroom, kitchen, living, calls = rooms
    bedroom.entity_id = "climate.bedroom"
    bedroom.current_temperature = bedroom.target_temperature
    living.current_temperature = start
    if maximum is not None:
        living.entry_infos[HELPER_MAX_TEMP] = maximum
    living.prop_algorithm.guards._guard_cut_active = True
    scheduler = manager.boiler_flow.pulse.scheduler
    learned = scheduler.dump_learning()
    learned["residual"][living.entity_id] = 0.3
    scheduler.restore_learning(learned)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert living.valve_open_percent == 0
        assert not manager.is_on
        bedroom.current_temperature = 19.7
        await evaluate(hass, manager)
        assert living.valve_open_percent == 100
        assert kitchen.valve_open_percent == 0
        status = manager.boiler_flow.pulse.diagnostics["capacity"]
        assert status["callers"] == [bedroom.entity_id] and status["helpers"] == [living.entity_id]
        assert status["helper_ceiling_c"][living.entity_id] == ceiling
        assert status["helper_ceiling_c"][kitchen.entity_id] == 18
        assert living.target_temperature == 17
        assert manager.boiler_flow.context_for(living)["pulse_helper_limit"] == pytest.approx(ceiling - 0.3)
        assert living.prop_algorithm.boiler_heat_request(1)["demand"] == 0
        assert not timer.called and set(commands(calls)) <= {0}
        bedroom.boiler_pulse_valve_feedback = living.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 2
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75
        # SmartPI must honor the learned cutoff even before the next central update.
        living.current_temperature = ceiling - 0.3
        await living.async_control_heating()
        assert living.valve_open_percent == 0
        await evaluate(hass, manager)
        assert living.valve_open_percent == 0
        assert not manager.is_on and commands(calls)[-1] == 0


@pytest.mark.parametrize("override", ["time", "temperature"])
async def test_unsatisfied_capacity_can_heat_one_room_after_override(hass, rooms, freezer, override):
    manager, office, kitchen, living, calls = rooms
    kitchen.current_temperature = living.current_temperature = 18
    manager._nb_active_device_number_entity.native_value = 1
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert office.valve_open_percent == 100
        office.boiler_pulse_valve_feedback = 1.0
        if override == "time":
            # Keep the actual supply sensor and coordinator observations live.
            for minute in [4, 4, 4, 4, 4, 4, 4, 1]:
                freezer.tick(timedelta(minutes=minute))
                hass.states.async_set("sensor.water", 35, {"unit_of_measurement": UnitOfTemperature.CELSIUS})
                office.last_temperature_measure = dt_util.utcnow()
                await evaluate(hass, manager)
            timer.assert_not_called()
            freezer.tick(timedelta(minutes=1))
        else:
            office.current_temperature = 19.0
            await evaluate(hass, manager)
            timer.assert_not_called()
            office.current_temperature = 18.9
        assert set(commands(calls)) <= {0}
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == living.valve_open_percent == 0
        timer.assert_called_once()
        await timer.call_args.args[2](None)
        assert commands(calls)[-1] == 75 and manager.is_on


async def test_override_shares_with_callers_but_requires_unrelated_closure_and_full_owner_readback(hass, rooms):
    manager, office, kitchen, living, calls = rooms
    living.current_temperature = 18
    kitchen.current_temperature = 16.7
    manager._nb_active_device_number_entity.native_value = 2
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert office.valve_open_percent == kitchen.valve_open_percent == 100
        office.boiler_pulse_valve_feedback = kitchen.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        timer.assert_not_called()
        office.current_temperature = 18.9
        living.boiler_pulse_valve_feedback = 0.2
        await evaluate(hass, manager)
        assert office.valve_open_percent == kitchen.valve_open_percent == 100
        assert living.valve_open_percent == 0
        await manager._keep_alive_boiler(None)
        timer.assert_not_called()
        living.boiler_pulse_valve_feedback = 0.0
        office.boiler_pulse_valve_feedback = 0.03
        await evaluate(hass, manager)
        timer.assert_not_called()
        assert set(commands(calls)) <= {0}
        office.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        timer.assert_called_once()
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75


async def test_deepening_deficit_keeps_the_existing_helper_opening_deadline(hass, rooms, freezer):
    manager, office, kitchen, living, calls = rooms
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert living.valve_open_percent == 100
        manager._nb_active_device_number_entity.native_value = 2
        office.boiler_pulse_valve_feedback = 1.0
        living.boiler_pulse_valve_feedback = 0.3
        freezer.tick(timedelta(seconds=90))
        office.current_temperature = 18.9
        await evaluate(hass, manager)
        assert living.valve_open_percent == 100
        freezer.tick(timedelta(seconds=89))
        await evaluate(hass, manager)
        assert living.valve_open_percent == 100
        assert not timer.called and set(commands(calls)) <= {0}
        freezer.tick(timedelta(seconds=1))
        await evaluate(hass, manager)
        assert office.valve_open_percent == 100
        # The timed-out living room closes. The undersized rescue can use
        # the remaining kitchen radiator without counting its unconfirmed watts.
        assert living.valve_open_percent == 0 and kitchen.valve_open_percent == 100
        timer.assert_not_called()
        living.boiler_pulse_valve_feedback = 0.0
        await evaluate(hass, manager)
        timer.assert_called_once()
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75


async def test_new_genuine_call_joins_running_override_without_restarting_heat(hass, rooms):
    manager, office, kitchen, living, calls = rooms
    office.current_temperature = 18.9
    kitchen.current_temperature = living.current_temperature = 18
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        office.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 1
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75
        calls.clear()

        # A scheduled setpoint increase makes the living room a genuine caller.
        living.target_temperature = 19
        await evaluate(hass, manager)
        assert manager.is_on and 0 not in commands(calls)
        assert office.valve_open_percent == living.valve_open_percent == 100
        assert kitchen.valve_open_percent == 0
        living.boiler_pulse_valve_feedback = 0.6
        manager._nb_active_device_number_entity.native_value = 2
        await manager._keep_alive_boiler(None)
        assert manager.is_on and commands(calls)[-1] == 75
        assert manager.boiler_flow.pulse.diagnostics["capacity"]["override_room"] == office.entity_id
        assert manager.boiler_flow.context_for(living)["boiler_active"] is False
        living.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        timer.assert_called_once()
        assert manager.is_on and 0 not in commands(calls)
        assert manager.boiler_flow.pulse.diagnostics["capacity"]["reason"] == "capacity_ready"
        assert not manager.boiler_flow.pulse.diagnostics["capacity"]["override_room"]


@pytest.mark.parametrize("change", ["window", "ceiling", "reference"])
async def test_selected_helper_revalidated_immediately_before_boiler_write(hass, rooms, monkeypatch, change):
    manager, office, _, living, calls = rooms
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        manager._nb_active_device_number_entity.native_value = 2
        office.boiler_pulse_valve_feedback = living.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        timer.assert_called_once()
        if change == "window":
            living.window_state = "on"
        elif change == "ceiling":
            living.current_temperature = 18.0
        else:
            monkeypatch.setattr(living.prop_algorithm, "boiler_heat_request",
                                lambda _: {"demand": 0.0, "reference_required": True})
        # The controller can see a new room state before its normal update
        # has replanned the remaining radiator capacity.
        assert not manager.boiler_flow.pulse_permits_heat()
        await timer.call_args.args[2](None)
        assert not manager.is_on and set(commands(calls)) <= {0}


@pytest.mark.parametrize(("water", "watts", "can_heat"), [
    ("35", 2500, False),
    ("unavailable", 2500, False),
    ("unavailable", 8000, False),
    ("35", 8000, True),
])
async def test_native_reference_call_requires_rated_load_and_valid_water(hass, rooms, monkeypatch, water, watts, can_heat):
    manager, office, kitchen, living, calls = rooms
    kitchen.current_temperature = living.current_temperature = 18
    office.valve_open_percent = 100
    office.boiler_pulse_valve_feedback = 1.0
    office.entry_infos[RADIATOR_RATING] = watts
    monkeypatch.setattr(office.prop_algorithm, "boiler_heat_request",
                        lambda _: {"demand": 1.0, "reference_required": True})
    hass.states.async_set("sensor.water", water, {"unit_of_measurement": UnitOfTemperature.CELSIUS})
    manager._nb_active_device_number_entity.native_value = 1
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        await manager._keep_alive_boiler(None)
        if can_heat:
            timer.assert_called_once()
            await timer.call_args.args[2](None)
            assert manager.is_on and commands(calls)[-1] == 75
        else:
            timer.assert_not_called()
            assert set(commands(calls)) <= {0}


async def test_helpers_with_capacity_but_no_room_call_cannot_start_boiler(hass, rooms):
    manager, office, kitchen, living, calls = rooms
    office.current_temperature = office.target_temperature
    office.prop_algorithm._set_linear_output(0.0)
    kitchen.entry_infos[RADIATOR_RATING] = 8000
    kitchen.boiler_pulse_valve_feedback = living.boiler_pulse_valve_feedback = 1.0
    manager._nb_active_device_number_entity.native_value = 2
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        await manager._keep_alive_boiler(None)
        timer.assert_not_called()
        assert not manager.is_on
        assert set(commands(calls)) <= {0}
