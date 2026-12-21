"""Verify boiler writes during an undersized office call with bounded kitchen assistance."""

from datetime import timedelta
import time
from unittest.mock import patch

import pytest

from custom_components.versatile_thermostat.boiler_capacity_settings import (
    MINIMUM_CAPACITY, OVERRIDE_DEFICIT, OVERRIDE_WAIT, PUMP_OVERRUN, RADIATOR_RATING,
)
from custom_components.versatile_thermostat.chauffage_schedule import ScheduleHint

from .test_boiler_capacity_pair import evaluate, rooms
from .test_boiler_pulse_pair import ReportedValveRoom, commands, pulse_system
from .test_central_boiler_startup import MANAGER_MODULE


pytestmark = [
    pytest.mark.freeze_time("2026-12-04 09:00:00"),
    pytest.mark.parametrize("pulse_system", [{
        MINIMUM_CAPACITY: 6500, OVERRIDE_WAIT: 30, OVERRIDE_DEFICIT: 1.0, PUMP_OVERRUN: 60,
    }], indirect=True),
]


@pytest.fixture
def office_call(rooms):
    manager, office, kitchen, living, _ = rooms
    office.target_temperature = 20.5
    office.current_temperature = 19.3
    office.entry_infos[RADIATOR_RATING] = 1739
    kitchen.current_temperature = 17.5
    living.current_temperature = 17.7
    kitchen.entry_infos[RADIATOR_RATING] = living.entry_infos[RADIATOR_RATING] = 3740
    kitchen.prop_algorithm.guards._guard_cut_active = True
    living.prop_algorithm.guards._guard_cut_active = True
    scheduler = manager.boiler_flow.pulse.scheduler
    learned = scheduler.dump_learning()
    learned["residual"].update({kitchen.entity_id: 0.112, living.entity_id: 0.564})
    scheduler.restore_learning(learned)
    return rooms


async def test_office_override_admits_only_kitchen_and_needs_the_office_open(hass, office_call):
    manager, office, kitchen, living, calls = office_call
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert office.valve_open_percent == kitchen.valve_open_percent == 100
        assert living.valve_open_percent == 0
        status = manager.boiler_flow.pulse.diagnostics["capacity"]
        assert status["reason"] == "capacity_deficit_override"
        assert status["override_room"] == office.entity_id
        assert status["helpers"] == [kitchen.entity_id]
        assert status["planned_w"] == 5754
        manager._nb_active_device_number_entity.native_value = 2
        kitchen.boiler_pulse_valve_feedback = 1.0
        office.boiler_pulse_valve_feedback = 0.03
        await manager._keep_alive_boiler(None)
        assert not timer.called and set(commands(calls)) <= {0}

        office.boiler_pulse_valve_feedback = 1.0
        kitchen.boiler_pulse_valve_feedback = 0.3
        # A third, excluded radiator still reporting open prevents ignition.
        living.boiler_pulse_valve_feedback = 0.2
        await evaluate(hass, manager)
        timer.assert_not_called()
        living.boiler_pulse_valve_feedback = 0.0
        await evaluate(hass, manager)
        timer.assert_called_once()
        # Recheck at the service write even if the helper has since opened.
        office.boiler_pulse_valve_feedback = 0.99
        kitchen.boiler_pulse_valve_feedback = 1.0
        await timer.call_args.args[2](None)
        assert not manager.is_on and set(commands(calls)) <= {0}
        office.boiler_pulse_valve_feedback = 1.0
        kitchen.boiler_pulse_valve_feedback = 0.3
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75
        assert manager.boiler_flow.pulse.diagnostics["capacity"]["confirmed_w"] == 1770
        assert manager.boiler_flow.context_for(kitchen)["boiler_active"] is False
        # Losing the genuine call ends the burner run even with a fully open kitchen.
        kitchen.boiler_pulse_valve_feedback = 1.0
        office.hvac_mode = "off"
        await evaluate(hass, manager)
        assert not manager.is_on and commands(calls)[-1] == 0


@pytest.mark.parametrize("outcome", ["confirmed", "cancelled", "stuck", "lost_flow", "lost_call"])
async def test_living_room_joins_office_with_kitchen_assistance(hass, office_call, freezer, outcome):
    manager, office, kitchen, living, calls = office_call
    pulse = manager.boiler_flow.pulse
    kitchen.target_temperature = 18
    kitchen.current_temperature = 18.7
    living.current_temperature = 19.3
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        office.boiler_pulse_valve_feedback = kitchen.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 2
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75
        calls.clear()

        # A running override can outlast the deficit that originally started it.
        office.current_temperature = 20.4
        await evaluate(hass, manager)
        prior = pulse.diagnostics["capacity"]
        assert prior["override_room"] == office.entity_id
        assert prior["helpers"] == [kitchen.entity_id]
        assert prior["confirmed_w"] == 5586

        # The target update can precede SmartPI releasing its comfort cut.
        living.target_temperature = 20.5
        await evaluate(hass, manager)
        assert office.valve_open_percent == kitchen.valve_open_percent == living.valve_open_percent == 100
        assert manager.is_on and 0 not in commands(calls)
        living.prop_algorithm.guards._guard_cut_active = False
        living.boiler_pulse_valve_feedback = 0.6
        await manager._keep_alive_boiler(None)
        moving = pulse.diagnostics["capacity"]
        assert moving["reason"] == prior["reason"]
        assert moving["override_room"] == office.entity_id
        assert living.entity_id in moving["callers"]
        assert moving["confirmed_w"] == 5586 and moving["planned_w"] == 9394
        assert manager.is_on and 0 not in commands(calls)
        assert not pulse.diagnostics["pump_overrun"]["active"]

        if outcome == "lost_flow":
            office.boiler_pulse_valve_feedback = 0.99
        elif outcome == "lost_call":
            office.hvac_mode = "off"
        elif outcome == "cancelled":
            living.target_temperature = 17
            living.valve_open_percent = 0
            living.boiler_pulse_valve_feedback = 0.0
        elif outcome == "stuck":
            living.boiler_pulse_valve_feedback = 0.0
            freezer.tick(timedelta(seconds=181))
        else:
            kitchen.target_temperature = 20.5
            kitchen.prop_algorithm.guards._guard_cut_active = False
            living.boiler_pulse_valve_feedback = 1.0
            manager._nb_active_device_number_entity.native_value = 3
        await evaluate(hass, manager)
        timer.assert_called_once()
        if outcome in ("lost_flow", "lost_call"):
            assert not manager.is_on and commands(calls)[-1] == 0
            return
        assert manager.is_on and 0 not in commands(calls)
        assert not pulse.diagnostics["pump_overrun"]["active"]
        final = pulse.diagnostics["capacity"]
        if outcome in ("cancelled", "stuck"):
            assert living.valve_open_percent == 0
            assert final["override_room"] == office.entity_id
            assert final["helpers"] == [kitchen.entity_id]
        else:
            assert final["reason"] == "capacity_ready" and final["confirmed_w"] == 9394
            assert final["override_room"] is None and not final["helpers"]


@pytest.mark.parametrize("stage", ["pending", "running", "simultaneous", "unconfirmed"])
async def test_new_room_calls_after_failed_helper_trial_take_over_from_office(hass, rooms, freezer, stage):
    manager, office, kitchen, living, calls = rooms
    pulse = manager.boiler_flow.pulse
    bedroom = ReportedValveRoom(hass, manager, "bedroom", 18.5, 0)
    bedroom.target_temperature = 17
    hass.data["climate"].entities.append(bedroom)
    office.target_temperature = 20.5
    office.current_temperature = 18.6
    office.prop_algorithm._set_linear_output(1)
    office.entry_infos[RADIATOR_RATING] = 1739
    kitchen.current_temperature, living.current_temperature = 17.4, 17.5
    for zone in (kitchen, living):
        zone.entry_infos[RADIATOR_RATING] = 3740
        zone.prop_algorithm.guards._guard_cut_active = True

    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        # Neither optional radiator confirms during the first opening attempt.
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == living.valve_open_percent == 100
        office.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 1
        freezer.tick(timedelta(seconds=180))
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == living.valve_open_percent == 0
        assert pulse.diagnostics["capacity"]["confirmed_w"] == 1802
        timer.assert_called_once()
        if stage != "pending":
            await timer.call_args.args[2](None)
            assert manager.is_on
        calls.clear()

        # The same two valves now have independent calls at their new setpoints.
        for zone, demand in ((kitchen, 0.257), (living, 0.28)):
            zone.target_temperature = 18
            zone.prop_algorithm.guards._guard_cut_active = False
            zone.prop_algorithm._set_linear_output(demand)
        await evaluate(hass, manager)
        assert office.valve_open_percent == kitchen.valve_open_percent == living.valve_open_percent == 100
        assert bedroom.valve_open_percent == 0
        capacity = pulse.diagnostics["capacity"]
        assert set(capacity["callers"]) == {office.entity_id, kitchen.entity_id, living.entity_id}
        assert not capacity["helpers"] and capacity["confirmed_w"] == 1802
        assert capacity["planned_w"] == 9780
        assert manager.is_on == (stage != "pending")
        if stage == "pending":
            assert manager._call_later_handle is None
            assert capacity["reason"] == "waiting_for_capacity_valves"
        else:
            assert capacity["override_room"] == office.entity_id
        kitchen.boiler_pulse_valve_feedback = 1.0
        living.boiler_pulse_valve_feedback = 0.99
        manager._nb_active_device_number_entity.native_value = 2
        await manager._keep_alive_boiler(None)
        assert pulse.diagnostics["capacity"]["confirmed_w"] == 5796
        if stage == "unconfirmed":
            office.hvac_mode = "off"
            await evaluate(hass, manager)
            assert not manager.is_on and commands(calls)[-1] == 0
            timer.assert_called_once()
            return

        living.boiler_pulse_valve_feedback = 1.0
        if stage != "simultaneous":
            manager._nb_active_device_number_entity.native_value = 3
            await evaluate(hass, manager)
            assert pulse.diagnostics["capacity"]["reason"] == "capacity_ready"
            if stage == "pending":
                assert set(commands(calls)) <= {0}
                await timer.call_args.args[2](None)
                calls.clear()
        # The office may still report open when the user turns it off.
        office.hvac_mode = "off"
        manager._nb_active_device_number_entity.native_value = 2
        await evaluate(hass, manager)
        office.valve_open_percent = 0
        office.boiler_pulse_valve_feedback = 0.0
        await manager._keep_alive_boiler(None)
        assert manager.is_on and set(commands(calls)) == {75}
        assert timer.call_count == (2 if stage == "pending" else 1)
        assert not pulse.diagnostics["pump_overrun"]["active"]
        assert pulse.diagnostics["capacity"]["confirmed_w"] == 7978
        assert pulse.diagnostics["capacity"]["override_room"] is None
        assert set(pulse.diagnostics["requested_valves"]) == {kitchen.entity_id, living.entity_id}


@pytest.mark.parametrize("position", [0.0, 0.1])
async def test_shared_caller_timeout_retains_control_and_requires_closed_feedback(hass, rooms, freezer, position):
    manager, office, kitchen, living, calls = rooms
    pulse = manager.boiler_flow.pulse
    office.current_temperature = 18.6
    kitchen.current_temperature, kitchen.target_temperature = 17.4, 18
    kitchen.entry_infos = {RADIATOR_RATING: 1800}
    kitchen.prop_algorithm._set_linear_output(0.257)
    living.current_temperature = 19
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert office.valve_open_percent == kitchen.valve_open_percent == 100
        office.boiler_pulse_valve_feedback = 1.0
        kitchen.boiler_pulse_valve_feedback = position
        manager._nb_active_device_number_entity.native_value = 1
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on
        assert kitchen.valve_open_percent == 100
        calls.clear()
        freezer.tick(timedelta(seconds=180))
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == 0
        assert manager.is_on == (position == 0)
        if position:
            assert commands(calls)[-1] == 0
            return
        freezer.tick(timedelta(seconds=299))
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        assert kitchen.entity_id not in pulse.native_zones
        assert kitchen.valve_open_percent == 0 and manager.is_on
        freezer.tick(timedelta(seconds=1))
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == 100 and manager.is_on
        assert set(commands(calls)) == {75}
        timer.assert_called_once()


@pytest.mark.parametrize("outcome", ["closed", "stuck", "ceiling", "guard", "restart"])
async def test_kitchen_cutoff_keeps_the_office_running_only_during_safe_valve_travel(
    hass, office_call, freezer, outcome,
):
    manager, office, kitchen, living, calls = office_call
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        office.boiler_pulse_valve_feedback = kitchen.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 2
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on and commands(calls)[-1] == 75
        calls.clear()
        kitchen.current_temperature = 17.8
        assert manager.boiler_flow.pulse_permits_heat()
        assert manager.boiler_flow.context_for(kitchen)["pulse_opening"] == 1.0
        kitchen.current_temperature = 17.9  # A further 0.112 C would cross its 18 C limit.
        context = manager.boiler_flow.context_for(kitchen)
        assert context["pulse_opening"] == 0.0 and context["boiler_active"] is False
        await evaluate(hass, manager)
        assert office.valve_open_percent == 100 and kitchen.valve_open_percent == 0
        assert living.valve_open_percent == 0
        assert manager.is_on and 0 not in commands(calls)
        assert timer.call_count == 1
        if outcome == "closed":
            kitchen.boiler_pulse_valve_feedback = 0.0
        elif outcome == "stuck":
            freezer.tick(timedelta(seconds=181))
        elif outcome == "guard":
            kitchen.is_inhibited = True
        elif outcome == "restart":
            office.boiler_pulse_valve_feedback = 0.03
        else:
            kitchen.current_temperature = 18.0
        await manager._keep_alive_boiler(None)
        if outcome == "closed":
            assert manager.is_on and 0 not in commands(calls)
        else:
            assert not manager.is_on and commands(calls)[-1] == 0
        assert timer.call_count == 1
        if outcome == "restart":
            office.boiler_pulse_valve_feedback = 1.0
            await evaluate(hass, manager)
            assert timer.call_count == 1
            kitchen.boiler_pulse_valve_feedback = 0.0
            await evaluate(hass, manager)
            assert timer.call_count == 2
            await timer.call_args.args[2](None)
            assert manager.is_on and commands(calls)[-1] == 75


async def test_scheduled_off_helper_can_wake_without_interrupting_a_running_rescue(hass, office_call):
    manager, office, kitchen, _, calls = office_call
    pulse = manager.boiler_flow.pulse
    kitchen.hvac_mode = "off"
    kitchen.hvac_modes = ["heat", "off"]
    hint = ScheduleHint("preheat", 18.0, time.time() + 1800, "sensor.kitchen_next", "heat")
    hint_module = "custom_components.versatile_thermostat.feature_boiler_pulse.schedule_hint"
    with (
        patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer,
        patch(hint_module, side_effect=lambda _, zone, now: hint if zone is kitchen else None),
        patch.object(pulse.wake, "eligible", side_effect=lambda zone, offer: zone is kitchen and offer == hint),
        patch.object(pulse.wake, "sync") as wake,
        patch.object(kitchen, "async_control_heating"),  # The device stays Off until its wake is acknowledged.
    ):
        await evaluate(hass, manager)
        assert not pulse.diagnostics["capacity"]["helpers"]
        office.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 1
        await evaluate(hass, manager)
        timer.assert_called_once()
        await timer.call_args.args[2](None)
        calls.clear()
        # Mode change is still pending. Its fully closed radiator adds zero watts.
        await evaluate(hass, manager)
        status = pulse.diagnostics["capacity"]
        assert status["helpers"] == [kitchen.entity_id]
        assert status["confirmed_w"] == 1770
        assert wake.call_args.args[1] == {kitchen.entity_id: hint}
        await manager._keep_alive_boiler(None)
        assert manager.is_on and 0 not in commands(calls)
        assert kitchen.valve_open_percent == 0
        assert timer.call_count == 1
