"""Chauffage schedule decisions through the central boiler, SmartPI, and TRV numbers."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers.entity import Entity
from homeassistant.util import dt as dt_util

from custom_components.versatile_thermostat.base_thermostat import BaseThermostat
from custom_components.versatile_thermostat.boiler_capacity_settings import (
    HELPER_ALLOWANCE, HELPER_ENABLED, HELPER_MAX_TEMP, MINIMUM_CAPACITY, RADIATOR_RATING,
)

from .test_boiler_capacity_pair import evaluate
from .test_boiler_last_valve import track_degree_commands, values
from .test_boiler_pulse_pair import pulse_system  # noqa: F401
from .test_central_boiler_startup import MANAGER_MODULE
from .test_chauffage_schedule import entry, project, register

pytestmark = pytest.mark.freeze_time("2026-12-03 09:00:00")


@pytest.fixture
def scheduled_rooms(hass, pulse_system, monkeypatch):
    manager, office, kitchen, calls = pulse_system
    office.entity_id = "climate.office"
    office.target_temperature = 20
    office.current_temperature = 18.5
    office.entry_infos = {RADIATOR_RATING: 7000}
    kitchen.target_temperature = 17
    kitchen.current_temperature = 17.4
    kitchen.entry_infos = {RADIATOR_RATING: 1200}
    kitchen.prop_algorithm.guards._guard_cut_active = True
    kitchen.prop_algorithm._set_linear_output(0.0)
    for room in (office, kitchen):
        room.temperature_unit = UnitOfTemperature.CELSIUS
        track_degree_commands(hass, room, monkeypatch)
    return manager, office, kitchen, calls


@pytest.fixture
def publish(hass):
    """Expose the Chauffage entities using their actual registry identities."""
    provider = entry(hass)

    def publish_change(room, minutes, target=None, mode="heat", *, current_slot_off=False):
        change = register(hass, provider, room, "next_change")
        override = register(hass, provider, room, "override")
        if hass.states.get(override) is None:
            hass.states.async_set(override, "off")
        if current_slot_off:
            hass.states.async_set(
                register(hass, provider, room, "schedule"), "unknown", {"hvac_mode": "off", "preset_name": None},
            )
        when = dt_util.utcnow() + timedelta(minutes=minutes)
        project(hass, change, when=when.isoformat(), hvac_mode=mode, temperature=target)
        return change, override

    return publish_change


async def start_office(hass, manager, office, timer):
    """The TRV must travel fully open before the delayed positive service write."""
    await evaluate(hass, manager)
    assert office.valve_open_percent == 100
    office.boiler_pulse_valve_feedback = 1.0
    manager._nb_active_device_number_entity.native_value = 1
    await evaluate(hass, manager)
    assert timer.called and not manager.is_on
    await timer.call_args.args[2](None)
    await hass.async_block_till_done()
    assert manager.is_on


@pytest.mark.parametrize("pulse_system", [
    {MINIMUM_CAPACITY: 0}, {MINIMUM_CAPACITY: 6500},
], indirect=True, ids=["pulse", "capacity"])
async def test_scheduled_rise_joins_only_a_running_call_and_cannot_extend_it(
    hass, scheduled_rooms, publish,
):
    manager, office, kitchen, calls = scheduled_rooms
    publish(kitchen, 45, 20.5)
    office.current_temperature = 21
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert not timer.called and kitchen.valve_open_percent == 0
        office.current_temperature = 18.5
        await evaluate(hass, manager)
        assert office.valve_open_percent == 100 and kitchen.valve_open_percent == 0
        office.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 1
        await evaluate(hass, manager)
        assert timer.called and not manager.is_on and kitchen.valve_open_percent == 0
        await timer.call_args.args[2](None)
        await evaluate(hass, manager)
        assert manager.is_on and values(calls, "number.flow")[-1] == 75
        assert values(calls, "number.kitchen_opening")[-1] == 100
        assert values(calls, "number.kitchen_closing")[-1] == 0
        assert kitchen.prop_algorithm.boiler_heat_request(1)["demand"] == 0
        assert kitchen.target_temperature == 17

        # The auxiliary valve still reports physically open when the office finishes.
        kitchen.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 2
        office.current_temperature = 21
        office.prop_algorithm._set_linear_output(0)
        office.prop_algorithm.guards._guard_cut_active = True
        calls.clear()
        await evaluate(hass, manager)
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        assert not manager.is_on and set(values(calls, "number.flow")) == {0}
        assert not manager.boiler_flow.pulse.diagnostics["requested_valves"]


@pytest.mark.parametrize("withdrawal", ["moved", "removed", "override", "reached"])
async def test_schedule_edit_or_future_target_releases_only_the_guest(
    hass, scheduled_rooms, publish, withdrawal,
):
    manager, office, kitchen, calls = scheduled_rooms
    change, override = publish(kitchen, 40, 20)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await start_office(hass, manager, office, timer)
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == 100
        kitchen.boiler_pulse_valve_feedback = 1.0
        if withdrawal == "moved":
            publish(kitchen, 46, 20)
        elif withdrawal == "removed":
            hass.states.async_remove(change)
        elif withdrawal == "override":
            hass.states.async_set(override, "on")
        else:
            kitchen.current_temperature = 20
        calls.clear()
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == 0
        assert values(calls, "number.kitchen_opening") == [0]
        assert office.valve_open_percent == 100 and manager.is_on
        assert 0 not in values(calls, "number.flow")


@pytest.mark.parametrize("mode, target", [("heat", 17), ("off", None)])
async def test_setback_window_cancels_pending_boiler_start(hass, scheduled_rooms, publish, freezer, mode, target):
    manager, office, _, calls = scheduled_rooms
    publish(office, 30.5, target, mode)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert office.valve_open_percent == 100
        office.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 1
        await evaluate(hass, manager)
        assert timer.called and not manager.is_on
        freezer.tick(timedelta(seconds=30))
        await timer.call_args.args[2](None)
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        assert not manager.is_on
        assert set(values(calls, "number.flow")) <= {0}
        assert not manager.boiler_flow.pulse.diagnostics["requested_valves"]
        publish(office, 40, target, mode)
        await evaluate(hass, manager)
        assert office.valve_open_percent == 100
        await evaluate(hass, manager)
        assert timer.call_count == 2


async def test_setback_window_preserves_an_already_heating_office(hass, scheduled_rooms, publish, freezer):
    manager, office, _, calls = scheduled_rooms
    publish(office, 31, 16)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await start_office(hass, manager, office, timer)
        freezer.tick(timedelta(minutes=1))
        await evaluate(hass, manager)
        assert manager.is_on and office.valve_open_percent == 100
        office.current_temperature = 21
        office.prop_algorithm._set_linear_output(0)
        await evaluate(hass, manager)
        assert not manager.is_on and values(calls, "number.flow")[-1] == 0
        office.current_temperature = 18.5
        await evaluate(hass, manager)
        assert not manager.is_on and timer.call_count == 1


@pytest.mark.parametrize("pulse_system", [{MINIMUM_CAPACITY: 6500}], indirect=True)
@pytest.mark.parametrize("guest", ["undersized_guest", "setback_helper"])
async def test_running_override_accepts_undersized_preheat_and_respects_setback(
    hass, scheduled_rooms, publish, guest,
):
    manager, office, kitchen, calls = scheduled_rooms
    office.entry_infos = {RADIATOR_RATING: 2200}
    if guest == "undersized_guest":
        publish(kitchen, 45, 20)
    else:
        kitchen.entry_infos = {RADIATOR_RATING: 5500, HELPER_ENABLED: True, HELPER_ALLOWANCE: 1.0}
        publish(kitchen, 30, 16)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await start_office(hass, manager, office, timer)
        await evaluate(hass, manager)
        assert manager.is_on and values(calls, "number.flow")[-1] == 75
        helping = guest == "undersized_guest"
        assert kitchen.valve_open_percent == (100 if helping else 0)
        assert (100 in values(calls, "number.kitchen_opening")) == helping
        capacity = manager.boiler_flow.pulse.diagnostics["capacity"]
        assert capacity["override_room"] == office.entity_id
        assert capacity["helpers"] == ([kitchen.entity_id] if helping else [])
        assert capacity["planned_w"] < capacity["minimum_w"]


@pytest.mark.parametrize("pulse_system", [{MINIMUM_CAPACITY: 6500}], indirect=True)
async def test_low_setpoint_helper_cannot_extend_a_finished_scheduled_preheat(hass, scheduled_rooms, publish):
    manager, office, kitchen, calls = scheduled_rooms
    office.entry_infos[RADIATOR_RATING] = 2200
    kitchen.entry_infos.update({HELPER_ENABLED: True, HELPER_ALLOWANCE: 1, HELPER_MAX_TEMP: 20})
    kitchen.current_temperature = 18.5
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await start_office(hass, manager, office, timer)
        assert kitchen.valve_open_percent == 100
        assert manager.boiler_flow.context_for(kitchen)["pulse_helper_limit"] == pytest.approx(19.9)
        kitchen.boiler_pulse_valve_feedback = 1.0
        publish(kitchen, 30, 19)
        await evaluate(hass, manager)
        assert manager.boiler_flow.context_for(kitchen)["pulse_helper_limit"] == pytest.approx(18.9)
        calls.clear()
        kitchen.current_temperature = 18.9
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == 0
        assert values(calls, "number.kitchen_opening") == [0]
        assert manager.is_on and 0 not in values(calls, "number.flow")
        kitchen.boiler_pulse_valve_feedback = 0.0
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == 0
        assert kitchen.target_temperature == 17


@pytest.mark.parametrize("pulse_system", [
    {MINIMUM_CAPACITY: 0}, {MINIMUM_CAPACITY: 6500},
], indirect=True, ids=["pulse", "capacity"])
async def test_guest_full_open_feedback_alone_does_not_authorize_boiler_service(hass, scheduled_rooms, publish):
    manager, office, kitchen, calls = scheduled_rooms
    kitchen.entry_infos = {RADIATOR_RATING: 8000}
    publish(kitchen, 25, 20)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await start_office(hass, manager, office, timer)
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == 100
        kitchen.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        assert manager.is_on and values(calls, "number.flow")[-1] == 75
        # A TRV report can race the next pulse planning tick. This kitchen
        # has enough output on its own, but cannot take ownership of the call.
        office.boiler_pulse_valve_feedback = 0.03
        assert not manager.boiler_flow.pulse.permits_heat()
        calls.clear()
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        assert 75 not in values(calls, "number.flow")


@pytest.mark.parametrize("pulse_system", [{MINIMUM_CAPACITY: 6500}], indirect=True)
@pytest.mark.parametrize("withdraw_during_travel", [False, True])
async def test_schedule_can_expand_a_running_override_without_reignition(
    hass, scheduled_rooms, publish, withdraw_during_travel,
):
    manager, office, kitchen, calls = scheduled_rooms
    office.entry_infos = {RADIATOR_RATING: 2200}
    kitchen.entry_infos = {RADIATOR_RATING: 5500}
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await start_office(hass, manager, office, timer)
        assert manager.boiler_flow.pulse.diagnostics["capacity"]["override_room"] == office.entity_id
        calls.clear()
        _, override = publish(kitchen, 45, 20)
        await evaluate(hass, manager)
        assert manager.is_on and 0 not in values(calls, "number.flow")
        assert kitchen.valve_open_percent == 100
        manager._nb_active_device_number_entity.native_value = 2
        kitchen.boiler_pulse_valve_feedback = 0.99
        await evaluate(hass, manager)
        assert manager.is_on and timer.call_count == 1
        assert manager.boiler_flow.pulse.diagnostics["capacity"]["override_room"] == office.entity_id
        if withdraw_during_travel:
            hass.states.async_set(override, "on")
            assert not manager.boiler_flow.pulse.permits_heat()
            await evaluate(hass, manager)
            assert not manager.is_on and values(calls, "number.flow")[-1] == 0
            return
        kitchen.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        timer.assert_called_once()
        assert manager.is_on and 0 not in values(calls, "number.flow")
        capacity = manager.boiler_flow.pulse.diagnostics["capacity"]
        assert not capacity["override_room"]
        assert capacity["callers"] == [office.entity_id] and capacity["helpers"] == [kitchen.entity_id]


async def test_guest_temperature_ceiling_expires_before_its_own_run_and_pump_overrun(
    hass, scheduled_rooms, publish, freezer,
):
    manager, office, kitchen, calls = scheduled_rooms
    change, _ = publish(kitchen, 5, 19)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await start_office(hass, manager, office, timer)
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == 100
        kitchen.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 2
        await evaluate(hass, manager)
        # A later thermostat target can be warmer than its last borrowed run.
        freezer.tick(timedelta(minutes=6))
        hass.states.async_remove(change)
        kitchen.current_temperature = 20
        kitchen.target_temperature = 21
        kitchen.prop_algorithm.guards._guard_cut_active = False
        kitchen.prop_algorithm._set_linear_output(0.65)
        kitchen.last_temperature_measure = office.last_temperature_measure = dt_util.utcnow()
        hass.states.async_set("sensor.water", 55, {"unit_of_measurement": UnitOfTemperature.CELSIUS})
        office.current_temperature = 21
        await evaluate(hass, manager)
        office.boiler_pulse_valve_feedback = 0.0
        manager._nb_active_device_number_entity.native_value = 1
        await evaluate(hass, manager)
        assert manager.is_on and kitchen.valve_open_percent == 100
        kitchen.current_temperature = 21.6
        kitchen.prop_algorithm._set_linear_output(0)
        await evaluate(hass, manager)
        assert not manager.is_on and values(calls, "number.flow")[-1] == 0
        assert manager.boiler_flow.pulse.diagnostics["pump_overrun"]["held_valve"] == kitchen.entity_id
        assert kitchen.valve_open_percent == 100


async def test_only_shared_heat_wakes_chauffage_off_room_and_then_restores_it(hass, scheduled_rooms, publish):
    manager, office, kitchen, _ = scheduled_rooms
    kitchen.hvac_mode = "off"
    kitchen.hvac_modes = ["off", "heat"]
    climate_state = {"hvac_modes": kitchen.hvac_modes, "temperature": kitchen.target_temperature}
    hass.states.async_set(kitchen.entity_id, "off", climate_state)
    _, override = publish(kitchen, 25, 20, current_slot_off=True)
    mode_commands = []

    async def set_hvac_mode(mode, *, _external_command=True):
        assert not _external_command
        kitchen.hvac_mode = str(mode)
        mode_commands.append(kitchen.hvac_mode)
        hass.states.async_set(kitchen.entity_id, kitchen.hvac_mode, climate_state, context=kitchen._context)

    kitchen.async_set_hvac_mode = set_hvac_mode
    kitchen.async_set_context = lambda context: Entity.async_set_context(kitchen, context)
    kitchen.platform = None
    kitchen.clear_chauffage_wake = lambda: BaseThermostat.clear_chauffage_wake(kitchen)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert mode_commands == []
        hass.states.async_set(override, "on")
        await start_office(hass, manager, office, timer)
        await evaluate(hass, manager)
        assert mode_commands == []
        hass.states.async_set(override, "off")
        await evaluate(hass, manager)
        await evaluate(hass, manager)
        assert mode_commands == ["heat"] and kitchen.valve_open_percent == 100
        office.current_temperature = 21
        office.prop_algorithm._set_linear_output(0)
        await evaluate(hass, manager)
        await evaluate(hass, manager)
        assert mode_commands == ["heat", "off"]
        assert kitchen.chauffage_wake_until is None
        assert not manager.is_on


@pytest.mark.parametrize("condition", ["no_heat_mode", "calibration", "partial_open", "safety"])
async def test_off_slot_requires_compatible_control_before_waking(hass, scheduled_rooms, publish, condition):
    manager, office, kitchen, calls = scheduled_rooms
    kitchen.hvac_mode = "off"
    kitchen.hvac_modes = ["off", "cool"] if condition == "no_heat_mode" else ["off", "heat"]
    kitchen.async_set_hvac_mode = AsyncMock()
    kitchen.async_set_context = lambda context: Entity.async_set_context(kitchen, context)
    if condition == "calibration":
        kitchen.prop_algorithm.calibration_mgr.calibration_requested = True
        assert kitchen.prop_algorithm.boiler_heat_request(1)["reference_required"]
    elif condition == "partial_open":
        kitchen.boiler_pulse_valve_feedback = 0.03
    elif condition == "safety":
        kitchen._safety_state = True
    publish(kitchen, 25, 20, current_slot_off=True)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await start_office(hass, manager, office, timer)
        await evaluate(hass, manager)
        kitchen.async_set_hvac_mode.assert_not_awaited()
        assert kitchen.valve_open_percent == 0 and 100 not in values(calls, "number.kitchen_opening")
        assert not manager.boiler_flow.pulse.wake.owns(kitchen.entity_id)
        assert manager.is_on and values(calls, "number.flow")[-1] == 75


@pytest.mark.parametrize("pulse_system", [
    {MINIMUM_CAPACITY: 0}, {MINIMUM_CAPACITY: 6500},
], indirect=True, ids=["pulse", "capacity"])
async def test_already_heating_native_room_cannot_restart_during_setback(hass, scheduled_rooms, publish, freezer):
    manager, office, _, calls = scheduled_rooms
    office.prop_algorithm.calibration_mgr.calibration_requested = True
    office.prop_algorithm._set_linear_output(1)
    assert office.prop_algorithm.boiler_heat_request(1)["reference_required"]
    office.valve_open_percent = 100
    office.boiler_pulse_valve_feedback = 1.0
    manager._nb_active_device_number_entity.native_value = 1
    publish(office, 31, 16)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on
        freezer.tick(timedelta(minutes=1))
        for _ in range(2):
            await evaluate(hass, manager)
            assert manager.is_on and values(calls, "number.flow")[-1] == 75
        office.boiler_pulse_valve_feedback = 0
        await evaluate(hass, manager)
        assert not manager.is_on and values(calls, "number.flow")[-1] == 0
        office.boiler_pulse_valve_feedback = 1.0
        await evaluate(hass, manager)
        assert timer.call_count == 1 and not manager.is_on


@pytest.mark.parametrize("pulse_system", [{MINIMUM_CAPACITY: 6500}], indirect=True)
@pytest.mark.parametrize("initially_helper", [False, True], ids=["finishing-caller", "continuing-helper"])
async def test_setback_only_continues_an_existing_capacity_helper_role(
    hass, scheduled_rooms, publish, freezer, initially_helper,
):
    manager, office, kitchen, calls = scheduled_rooms
    office.entry_infos = {RADIATOR_RATING: 2200}
    kitchen.entry_infos = {RADIATOR_RATING: 5500, HELPER_ENABLED: True, HELPER_ALLOWANCE: 1.0}
    kitchen.target_temperature = 18
    kitchen.current_temperature = 18.4 if initially_helper else 17
    kitchen.prop_algorithm.guards._guard_cut_active = initially_helper
    kitchen.prop_algorithm._set_linear_output(0 if initially_helper else 0.6)
    publish(kitchen, 31, 16)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert office.valve_open_percent == kitchen.valve_open_percent == 100
        office.boiler_pulse_valve_feedback = kitchen.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 2
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        assert manager.is_on
        assert (kitchen.entity_id in manager.boiler_flow.pulse.diagnostics["capacity"]["helpers"]) == initially_helper
        freezer.tick(timedelta(minutes=1))
        kitchen.current_temperature = 18.6
        kitchen.prop_algorithm.guards._guard_cut_active = True
        kitchen.prop_algorithm._set_linear_output(0)
        await evaluate(hass, manager)
        if initially_helper:
            assert manager.is_on and kitchen.valve_open_percent == 100
            assert manager.boiler_flow.pulse.diagnostics["capacity"]["helpers"] == [kitchen.entity_id]
        else:
            assert not manager.is_on and values(calls, "number.flow")[-1] == 0
            assert kitchen.valve_open_percent == 0
            assert kitchen.entity_id not in manager.boiler_flow.pulse.diagnostics["capacity"]["helpers"]


async def confirm_shared_preheat(hass, manager, caller, guest, timer):
    """Run the caller and confirm that the scheduled guest is already receiving heat."""
    await start_office(hass, manager, caller, timer)
    await evaluate(hass, manager)
    assert guest.valve_open_percent == 100
    guest.boiler_pulse_valve_feedback = 1.0
    manager._nb_active_device_number_entity.native_value = 2
    await evaluate(hass, manager)
    assert manager.is_on and guest.prop_algorithm.boiler_heat_request(1)["demand"] == 0


def finish_caller(caller):
    caller.current_temperature = caller.target_temperature + 0.3
    caller.last_temperature_measure = dt_util.utcnow()
    caller.prop_algorithm._set_linear_output(0)
    caller.prop_algorithm.guards._guard_cut_active = True


@pytest.mark.parametrize(("pulse_system", "guest_rating"), [
    ({MINIMUM_CAPACITY: 0}, 8000),
    ({MINIMUM_CAPACITY: 7000}, 8000),
    ({MINIMUM_CAPACITY: 7000}, 1200),
], indirect=["pulse_system"], ids=["pulse", "sufficient-capacity", "deficit-override"])
async def test_confirmed_preheat_continues_through_last_caller_cutoff_and_new_target(
    hass, scheduled_rooms, publish, freezer, guest_rating,
):
    manager, caller, guest, calls = scheduled_rooms
    guest.current_temperature = 18.7
    guest.entry_infos = {RADIATOR_RATING: guest_rating}
    change, _ = publish(guest, 5, 20.5)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await confirm_shared_preheat(hass, manager, caller, guest, timer)
        freezer.tick(timedelta(minutes=2, seconds=54))
        await evaluate(hass, manager)
        finish_caller(caller)
        caller.valve_open_percent = 0
        caller.boiler_pulse_valve_feedback = 0.0
        # The old caller drops out with 2m06s until the new target.
        manager._nb_active_device_number_entity.native_value = 0
        calls.clear()
        await evaluate(hass, manager)
        assert manager.is_on and guest.valve_open_percent == 100
        if guest_rating == 1200:
            capacity = manager.boiler_flow.pulse.diagnostics["capacity"]
            assert capacity["confirmed_w"] < capacity["minimum_w"]
            assert capacity["override_room"] == guest.entity_id

        freezer.tick(timedelta(minutes=2))
        guest.current_temperature = 18.8
        guest.last_temperature_measure = dt_util.utcnow()
        await evaluate(hass, manager)
        await manager._keep_alive_boiler(None)
        await hass.async_block_till_done()
        assert manager.is_on and guest.valve_open_percent == 100
        assert guest.target_temperature == 17

        freezer.tick(timedelta(seconds=6))
        guest.target_temperature = 20.5
        guest.prop_algorithm.guards._guard_cut_active = False
        guest.prop_algorithm._set_linear_output(0.65)
        hass.states.async_remove(change)
        manager._nb_active_device_number_entity.native_value = 1
        await evaluate(hass, manager)
        assert manager.is_on and guest.valve_open_percent == 100
        assert 0 not in values(calls, "number.flow")
        assert 0 not in values(calls, "number.kitchen_opening")
        timer.assert_called_once()

        finish_caller(guest)
        await evaluate(hass, manager)
        assert not manager.is_on and values(calls, "number.flow")[-1] == 0


@pytest.mark.parametrize("pulse_system", [
    {MINIMUM_CAPACITY: 0}, {MINIMUM_CAPACITY: 7000},
], indirect=True, ids=["pulse", "capacity"])
@pytest.mark.parametrize("withdrawal", ["removed", "rescheduled", "override", "reached", "expired", "lost_feedback"])
async def test_standalone_preheat_stops_when_its_authorization_ends(
    hass, scheduled_rooms, publish, freezer, withdrawal,
):
    manager, caller, guest, calls = scheduled_rooms
    guest.entry_infos = {RADIATOR_RATING: 8000}
    change, override = publish(guest, 2, 20.5)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await confirm_shared_preheat(hass, manager, caller, guest, timer)
        finish_caller(caller)
        await evaluate(hass, manager)
        assert manager.is_on and guest.valve_open_percent == 100

        if withdrawal == "removed":
            hass.states.async_remove(change)
        elif withdrawal == "rescheduled":
            publish(guest, 15, 20.5)
        elif withdrawal == "override":
            hass.states.async_set(override, "on")
        elif withdrawal == "reached":
            guest.current_temperature = 20.5
        elif withdrawal == "expired":
            freezer.tick(timedelta(minutes=2, seconds=1))
        else:
            guest.boiler_pulse_valve_feedback = 0.5
        assert not manager.boiler_flow.pulse.permits_heat()
        calls.clear()
        await evaluate(hass, manager)
        assert not manager.is_on and values(calls, "number.flow")[-1] == 0

        # Even if the same assignment returns and the valve is still open, it
        # can only borrow heat again once a real caller starts another run.
        guest.current_temperature = 18.7
        guest.boiler_pulse_valve_feedback = 1.0
        hass.states.async_set(override, "off")
        publish(guest, 2, 20.5)
        await evaluate(hass, manager)
        assert not manager.is_on and 75 not in values(calls, "number.flow")
        timer.assert_called_once()


@pytest.mark.parametrize("pulse_system", [{MINIMUM_CAPACITY: 7000}], indirect=True)
async def test_small_preheat_deficit_requires_enough_confirmed_capacity(hass, scheduled_rooms, publish):
    manager, caller, guest, calls = scheduled_rooms
    # A 0.5 C deficit to the upcoming slot falls within the 1 C override threshold.
    guest.current_temperature = 20.0
    publish(guest, 2, 20.5)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await confirm_shared_preheat(hass, manager, caller, guest, timer)
        finish_caller(caller)
        caller.valve_open_percent = 0
        caller.boiler_pulse_valve_feedback = 0.0
        await evaluate(hass, manager)
        assert not manager.is_on and values(calls, "number.flow")[-1] == 0
        timer.assert_called_once()


@pytest.mark.parametrize("pulse_system", [{MINIMUM_CAPACITY: 7000}], indirect=True)
@pytest.mark.parametrize(("guest_rating", "caller_can_help", "seconds_to_slot", "continues"), [
    (1200, True, 300, True),
    (1200, True, 301, False),
    (1200, False, 120, False),
    (8000, False, 120, True),
], ids=["qualified-group-at-five-minutes", "outside-five-minutes",
        "unrelated-open-valve-blocks-solo", "guest-alone-meets-minimum"])
async def test_preheat_handoff_when_finished_callers_valve_is_still_open(
    hass, scheduled_rooms, publish, guest_rating, caller_can_help, seconds_to_slot, continues,
):
    manager, caller, guest, calls = scheduled_rooms
    guest.entry_infos = {RADIATOR_RATING: guest_rating}
    guest.current_temperature = 18.7
    if caller_can_help:
        caller.entry_infos.update({HELPER_ENABLED: True, HELPER_ALLOWANCE: 1.0})
    publish(guest, seconds_to_slot / 60, 20.5)

    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await confirm_shared_preheat(hass, manager, caller, guest, timer)
        finish_caller(caller)
        assert caller.boiler_pulse_valve_feedback == 1.0
        calls.clear()
        await evaluate(hass, manager)
        assert manager.is_on is continues
        if continues:
            assert guest.valve_open_percent == 100
            assert 0 not in values(calls, "number.flow")
            capacity = manager.boiler_flow.pulse.diagnostics["capacity"]
            assert capacity["confirmed_w"] >= 7000
            assert capacity["helpers"] == ([caller.entity_id] if caller_can_help else [])
        else:
            assert values(calls, "number.flow")[-1] == 0
        timer.assert_called_once()


@pytest.mark.parametrize("pulse_system", [{MINIMUM_CAPACITY: 7000}], indirect=True)
async def test_replacement_target_must_requalify_for_a_solo_preheat_override(
    hass, scheduled_rooms, publish,
):
    manager, caller, guest, calls = scheduled_rooms
    guest.current_temperature = 18.7
    change, _ = publish(guest, 2, 20.5)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await confirm_shared_preheat(hass, manager, caller, guest, timer)
        finish_caller(caller)
        caller.valve_open_percent = 0
        caller.boiler_pulse_valve_feedback = 0.0
        manager._nb_active_device_number_entity.native_value = 1
        await evaluate(hass, manager)
        assert manager.is_on
        assert manager.boiler_flow.pulse.diagnostics["capacity"]["override_room"] == guest.entity_id

        # A replacement slot requests ordinary heat, with only 0.7 C left to gain.
        hass.states.async_remove(change)
        guest.target_temperature = 19.4
        guest.prop_algorithm.guards._guard_cut_active = False
        guest.prop_algorithm._set_linear_output(0.65)
        assert not manager.boiler_flow.pulse.permits_heat()
        calls.clear()
        await evaluate(hass, manager)
        capacity = manager.boiler_flow.pulse.diagnostics["capacity"]
        assert capacity["callers"] == [guest.entity_id]
        assert capacity["override_room"] is None
        assert not manager.is_on and values(calls, "number.flow")[-1] == 0
        timer.assert_called_once()
