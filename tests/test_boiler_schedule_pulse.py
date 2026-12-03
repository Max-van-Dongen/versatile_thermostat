"""Scheduled setbacks inhibit new pulses while preserving ordinary valve parking."""

from dataclasses import replace

import pytest

from custom_components.versatile_thermostat.boiler_pulse import PulseScheduler, PulseZone


@pytest.mark.parametrize("temperature,slope", [(17, 0), (19.8, -8), (20.1, -1)])
def test_setback_blocks_cold_forecast_and_companion_admissions(temperature, slope):
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    bed = PulseZone("bed", temperature, 20, 1, True, recovery=True, slope_per_hour=slope, setback=True)
    office = PulseZone("office", 17, 20, 1, True)
    shared = scheduler.update(0, [bed, office], boiler_on=True)
    assert shared.valves == {"office"}
    assert shared.recovery_zones == set()
    assert scheduler.room_decisions["bed"]["reason"] == "scheduled_setback"

    # Cancelling the step lets the same reading qualify normally on the very next tick.
    resumed = scheduler.update(15, [replace(bed, setback=False), office], boiler_on=True)
    assert resumed.valves == {"office", "bed"}
    assert resumed.recovery_zones == {"bed"}


@pytest.mark.parametrize("opened,deferred", [(False, ()), (False, ("bed",)), (True, ())])
def test_setback_cancels_pending_request_without_starting_or_timing_out(opened, deferred):
    scheduler = PulseScheduler(50, 75)
    bed = PulseZone("bed", 17, 20, 1, opened, recovery=True)
    assert scheduler.update(0, [bed]).valves == {"bed"}
    cancelled = scheduler.update(180, [replace(bed, setback=True)], deferred_openings=deferred)
    assert not cancelled.valves and not cancelled.recovery_zones
    assert cancelled.parked_valve is None
    assert not cancelled.call_for_heat and cancelled.flow_temperature == 0
    assert not scheduler.opening_timeouts
    assert scheduler.room_decisions["bed"]["reason"] == "scheduled_setback"
    assert scheduler.update(195, [bed]).valves == {"bed"}


def test_setback_keeps_idle_pump_path_open_without_requesting_heat():
    scheduler = PulseScheduler(50, 75)
    bed = PulseZone("bed", 17, 20, 1, True)
    assert scheduler.update(0, [bed]).call_for_heat
    assert scheduler.update(15, [bed], boiler_on=True).call_for_heat
    finished = scheduler.update(30, [replace(bed, current=21)], boiler_on=True)
    assert finished.parked_valve == "bed" and not finished.call_for_heat
    bed = replace(bed, setback=True)
    parked = scheduler.update(45, [bed])
    assert parked.parked_valve == "bed" and not parked.valves
    assert not parked.call_for_heat and parked.flow_temperature == 0
    assert scheduler.room_decisions["bed"]["reason"] == "scheduled_setback"
    handed_over = scheduler.update(60, [bed, PulseZone("office", 17, 20, 1, True)])
    assert handed_over.valves == {"office"} and handed_over.parked_valve is None


def test_setback_keeps_stable_demand_timer_responsive_to_temperature_changes():
    scheduler = PulseScheduler(50, 75, overshoot=0.1, undershoot=0)
    bed = PulseZone("bed", 20, 20, 1, False)
    assert not scheduler.update(0, [bed]).valves
    assert not scheduler.update(110, [replace(bed, current=20.1, setback=True)]).valves
    assert not scheduler.update(130, [bed]).valves
    assert scheduler.room_decisions["bed"]["reason"] == "waiting_for_stable_demand"
