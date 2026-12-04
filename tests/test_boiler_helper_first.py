"""Verify an urgent office request against the two physical helper valve commands."""

from datetime import timedelta
from unittest.mock import patch

import pytest

from custom_components.versatile_thermostat.boiler_capacity_settings import MINIMUM_CAPACITY, RADIATOR_RATING

from .test_boiler_capacity_pair import evaluate, rooms  # noqa: F401
from .test_boiler_last_valve import track_degree_commands, values
from .test_boiler_pulse_pair import pulse_system  # noqa: F401
from .test_central_boiler_startup import MANAGER_MODULE


pytestmark = [
    pytest.mark.freeze_time("2026-12-03 09:00:00"),
    pytest.mark.parametrize("pulse_system", [{MINIMUM_CAPACITY: 6500}], indirect=True),
]


@pytest.fixture
def cold_office(hass, rooms, monkeypatch):
    manager, office, kitchen, living, calls = rooms
    office.target_temperature = 20.5
    office.current_temperature = 18.8
    office.prop_algorithm._set_linear_output(1.0)
    office.entry_infos[RADIATOR_RATING] = 1739
    kitchen.current_temperature = 17.2
    living.current_temperature = 17.3
    # Neither helper alone covers the shortfall. Both have a separate 18 C ceiling.
    kitchen.entry_infos[RADIATOR_RATING] = 2200
    living.entry_infos[RADIATOR_RATING] = 3200
    for room in (kitchen, living):
        room.prop_algorithm.guards._guard_cut_active = True
        track_degree_commands(hass, room, monkeypatch)
    return manager, office, kitchen, living, calls


@pytest.mark.parametrize("stuck", [False, True], ids=["group-confirmed", "group-times-out"])
async def test_cold_office_opens_eligible_helpers_before_first_ignition(hass, cold_office, freezer, stuck):
    manager, office, kitchen, living, calls = cold_office
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        for name in ("kitchen", "living"):
            assert values(calls, f"number.{name}_opening") == [100]
            assert values(calls, f"number.{name}_closing") == [0]
        decision = manager.boiler_flow.pulse.diagnostics["capacity"]
        assert decision["estimated_w"][office.entity_id] == 1793
        assert decision["planned_w"] >= 6500 and decision["confirmed_w"] == 0
        assert kitchen.prop_algorithm.boiler_heat_request(1)["demand"] == 0
        assert living.prop_algorithm.boiler_heat_request(1)["demand"] == 0
        manager._nb_active_device_number_entity.native_value = 3
        office.boiler_pulse_valve_feedback = kitchen.boiler_pulse_valve_feedback = 1.0
        living.boiler_pulse_valve_feedback = 0.99
        freezer.tick(timedelta(seconds=179))
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        assert set(values(calls, "number.flow")) <= {0}
        timer.assert_not_called()
        if stuck:
            freezer.tick(timedelta(seconds=1))
            await evaluate(hass, manager)
            assert values(calls, "number.kitchen_opening") == [100]
            assert values(calls, "number.living_opening") == [100, 0]
            assert office.valve_open_percent == 100
            # A late full-open report from the cancelled living room cannot authorize heat.
            living.boiler_pulse_valve_feedback = 1.0
            await evaluate(hass, manager)
            living.boiler_pulse_valve_feedback = 0.03
            await manager._keep_alive_boiler(None)
            assert set(values(calls, "number.flow")) <= {0}
            timer.assert_not_called()
            living.boiler_pulse_valve_feedback = 0.0
            office.boiler_pulse_valve_feedback = 0.99
            await evaluate(hass, manager)
            timer.assert_not_called()
            office.boiler_pulse_valve_feedback = 1.0
        else:
            living.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        timer.assert_called_once()
        await timer.call_args.args[2](None)
        assert manager.is_on and values(calls, "number.flow")[-1] == 75
        decision = manager.boiler_flow.pulse.diagnostics["capacity"]
        if stuck:
            assert decision["helpers"] == [kitchen.entity_id] and decision["override_room"] == office.entity_id
            assert 1793 < decision["confirmed_w"] < 6500
        else:
            assert set(decision["helpers"]) == {kitchen.entity_id, living.entity_id}
            assert decision["override_room"] is None and decision["confirmed_w"] >= 6500


async def test_confirmation_lost_during_ignition_delay_does_not_extend_helper_trial(hass, cold_office, freezer):
    manager, office, kitchen, living, calls = cold_office
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        freezer.tick(timedelta(seconds=160))
        manager._nb_active_device_number_entity.native_value = 3
        for room in (office, kitchen, living):
            room.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        timer.assert_called_once()
        freezer.tick(timedelta(seconds=10))
        living.boiler_pulse_valve_feedback = 0.8
        await evaluate(hass, manager)
        freezer.tick(timedelta(seconds=10))
        await evaluate(hass, manager)
        assert not manager.is_on and set(values(calls, "number.flow")) <= {0}
        assert office.valve_open_percent == 100
        # A failed group retains the confirmed kitchen load. A late echo
        # from the withdrawn living room cannot complete the original trial.
        assert kitchen.valve_open_percent == 100 and living.valve_open_percent == 0
        assert manager.boiler_flow.pulse.diagnostics["capacity"]["helpers"] == [kitchen.entity_id]
        living.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        assert timer.call_count == 1
        living.boiler_pulse_valve_feedback = 0.0
        await evaluate(hass, manager)
        assert timer.call_count == 2
        await timer.call_args.args[2](None)
        assert manager.is_on and values(calls, "number.flow")[-1] == 75


async def test_insufficient_helper_capacity_assists_cold_office_without_delaying_ignition(hass, cold_office):
    manager, office, kitchen, living, calls = cold_office
    living.current_temperature = 18
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert office.valve_open_percent == 100
        assert kitchen.valve_open_percent == 100 and living.valve_open_percent == 0
        office.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 1
        await evaluate(hass, manager)
        timer.assert_called_once()
        await timer.call_args.args[2](None)
        assert manager.is_on and values(calls, "number.flow")[-1] == 75
