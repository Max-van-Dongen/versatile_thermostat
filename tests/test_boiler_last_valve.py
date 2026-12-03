"""Verify physical degree commands during the last radiator's shutdown and handoff."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.const import UnitOfTemperature
from homeassistant.util import dt as dt_util

from custom_components.versatile_thermostat.boiler_capacity_settings import (
    HELPER_ALLOWANCE, HELPER_ENABLED, MINIMUM_CAPACITY, RADIATOR_RATING,
)
from custom_components.versatile_thermostat.underlyings import UnderlyingValveRegulation

from .test_boiler_capacity_pair import evaluate
from .test_boiler_pulse_pair import ReportedValveRoom, pulse_system  # noqa: F401
from .test_central_boiler_startup import MANAGER_MODULE


def track_degree_commands(hass, room, monkeypatch):
    """Run each SmartPI valve decision through VTherm's real two-number TRV adapter."""
    room.now = dt_util.utcnow()
    name = room.entity_id.split(".", 1)[1]
    valve = UnderlyingValveRegulation(
        hass, room, f"number.{name}_opening", f"number.{name}_closing", SimpleNamespace(entity_id=f"climate.{name}_trv")
    )
    control = room.async_control_heating

    async def control_and_send(force=False):
        await control(force=force)
        await valve.set_valve_open_percent()

    monkeypatch.setattr(room, "async_control_heating", control_and_send)


def values(calls, entity):
    return [float(call.data["value"]) for call in calls if entity in call.data["entity_id"]]


@pytest.mark.freeze_time("2026-12-02 09:00:00")
@pytest.mark.parametrize(("pulse_system", "use_helper"), [
    ({MINIMUM_CAPACITY: 0}, False),
    ({MINIMUM_CAPACITY: 7000}, False),
    ({MINIMUM_CAPACITY: 7000}, True),
], indirect=["pulse_system"], ids=["pulse", "solo-rescue", "with-helper"])
@pytest.mark.parametrize("guard_cut", [False, True])
async def test_office_sends_no_close_or_reopen_until_kitchen_requests_heat(
    hass, pulse_system, freezer, monkeypatch, guard_cut, use_helper
):
    manager, office, kitchen, calls = pulse_system
    office.entity_id = "climate.office"
    office.entry_infos = {RADIATOR_RATING: 2200}
    kitchen.entry_infos = {RADIATOR_RATING: 1800}
    office.current_temperature = office.target_temperature - (0.3 if use_helper else 1.2)
    if use_helper:
        living = ReportedValveRoom(hass, manager, "living", 17.3, 0)
        living.target_temperature = 17
        living.entry_infos = {RADIATOR_RATING: 5100, HELPER_ENABLED: True, HELPER_ALLOWANCE: 1.0}
        living.prop_algorithm.guards._guard_cut_active = True
        hass.data["climate"].entities.append(living)
    track_degree_commands(hass, office, monkeypatch)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        assert values(calls, "number.office_opening") == [100]
        assert values(calls, "number.office_closing") == [0]
        office.boiler_pulse_valve_feedback = 1.0
        if use_helper:
            assert living.valve_open_percent == 100
            assert manager.boiler_flow.pulse.diagnostics["capacity"]["helpers"] == [living.entity_id]
            living.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 2 if use_helper else 1
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        await hass.async_block_till_done()
        assert manager.is_on and values(calls, "number.flow")[-1] == 75
        calls.clear()

        # A temperature event can run the local thermostat before central
        # arbitration sees it. A momentary close across these tasks is audible.
        office.current_temperature = office.target_temperature + 0.6
        office.prop_algorithm.guards._guard_cut_active = guard_cut
        office.prop_algorithm._set_linear_output(0.0)
        await office.async_control_heating()
        await evaluate(hass, manager)
        assert not manager.is_on and values(calls, "number.flow")[-1] == 0
        assert manager.boiler_flow.pulse.diagnostics["pump_overrun"]["active"]
        if use_helper:
            assert living.valve_open_percent == 0
            living.boiler_pulse_valve_feedback = 0.0
            manager._nb_active_device_number_entity.native_value = 1
        assert values(calls, "number.office_opening") == []
        assert values(calls, "number.office_closing") == []

        for seconds in (59, 1, 120, 4 * 3600):
            freezer.tick(timedelta(seconds=seconds))
            office.last_temperature_measure = kitchen.last_temperature_measure = dt_util.utcnow()
            if seconds == 4 * 3600:
                # Sleeping TRVs can keep their last full-open endpoints for
                # hours. The idle boiler may also stop reporting water.
                office.boiler_pulse_valve_feedback = None
                office.reported_positions = (1.0, 1.0)
            await manager._keep_alive_boiler(None)
            await hass.async_block_till_done()
            await office.async_control_heating()
            await hass.async_block_till_done()
            assert office.valve_open_percent == 100
            assert values(calls, "number.office_opening") == []
            assert values(calls, "number.office_closing") == []
            assert set(values(calls, "number.flow")) == {0}
            assert manager.boiler_flow.pulse.diagnostics["requested_valves"] == []
            assert office.prop_algorithm.pulse_estimated_delivery == 0
        assert not manager.boiler_flow.pulse.diagnostics["pump_overrun"]["active"]

        hass.states.async_set("sensor.water", 32, {"unit_of_measurement": UnitOfTemperature.CELSIUS})
        kitchen.current_temperature = kitchen.target_temperature - 1.5
        await evaluate(hass, manager)
        assert kitchen.valve_open_percent == 100
        assert values(calls, "number.office_opening") == [0]
        assert values(calls, "number.office_closing") == [100]
        kitchen.boiler_pulse_valve_feedback = 1.0
        office.reported_positions = (0, 0.03)
        office.boiler_pulse_valve_feedback = 0.0
        await evaluate(hass, manager)
        assert not manager.is_on and timer.call_count == 1
        office.reported_positions = (0, 0)
        await evaluate(hass, manager)
        if use_helper:
            # The kitchen also qualifies for the living room's capacity.
            # Releasing the office cannot start heat before this helper opens.
            assert living.valve_open_percent == 100
            assert timer.call_count == 1
            living.boiler_pulse_valve_feedback = 1.0
            await evaluate(hass, manager)
        assert timer.call_count == 2
        await timer.call_args.args[2](None)
        assert manager.is_on and values(calls, "number.flow")[-1] == 75


@pytest.mark.freeze_time("2026-12-02 09:00:00")
@pytest.mark.parametrize("finished", [{"office"}, {"kitchen"}, {"office", "kitchen"}], ids=["office", "kitchen", "both"])
async def test_two_callers_close_only_the_valve_that_will_stay_closed(hass, pulse_system, monkeypatch, finished):
    manager, office, kitchen, calls = pulse_system
    office.entity_id = "climate.office"
    rooms = {"office": office, "kitchen": kitchen}
    for room in rooms.values():
        room.current_temperature = room.target_temperature - 1
        track_degree_commands(hass, room, monkeypatch)
    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        await evaluate(hass, manager)
        for name, room in rooms.items():
            assert values(calls, f"number.{name}_opening") == [100]
            room.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 2
        await evaluate(hass, manager)
        await timer.call_args.args[2](None)
        await hass.async_block_till_done()
        assert manager.is_on
        calls.clear()

        # Both local thermostats can run before the central manager sees
        # either cutoff. A fully closed circuit here would need a noisy reopen.
        for name, room in rooms.items():
            if name in finished:
                room.current_temperature = room.target_temperature + 0.6
                room.prop_algorithm.guards._guard_cut_active = True
                room.prop_algorithm._set_linear_output(0.0)
                await room.async_control_heating()
        await evaluate(hass, manager)
        remaining = {name for name, room in rooms.items() if room.valve_open_percent == 100}
        assert len(remaining) == 1
        if len(finished) == 1:
            assert remaining == rooms.keys() - finished
            assert manager.is_on
        else:
            assert not manager.is_on
            assert manager.boiler_flow.pulse.diagnostics["parked_valve"] == rooms[next(iter(remaining))].entity_id
        for name in rooms:
            assert values(calls, f"number.{name}_opening") == ([] if name in remaining else [0])
            assert values(calls, f"number.{name}_closing") == ([] if name in remaining else [100])
