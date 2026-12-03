"""Boiler minimum-output planning, without Home Assistant I/O."""

from dataclasses import replace
from itertools import combinations
from random import Random

import pytest

from custom_components.versatile_thermostat.boiler_capacity import CapacityPlanner, CapacityRoom, _choose_helpers


def room(key, watts, *, current=20, target=20.1, helper=None, rise=0.1):
    return CapacityRoom(key, current, target, watts, helper, rise)


def plan(planner, now, rooms, callers=("office",), confirmed=(), *, on=False, **settings):
    return planner.update(now=now, rooms=rooms, callers=callers, confirmed=confirmed, boiler_on=on,
                          **{"minimum_w": 7000, "supply": 75, "exponent": 1.3,
                             "wait_seconds": 1800, "deficit": 1, **settings})


@pytest.mark.parametrize(("current", "rated", "supply", "exponent", "expected"), [
    (20, 2000, 75, 1.3, 2000), (20, 2000, 55, 1, 1200), (20, 2000, 25, 1.3, 0),
    (17, 2000, 75, 1, 2120), (None, 2000, 75, 1.3, 0), (20, float("nan"), 75, 1.3, 0),
])
def test_output_at_planned_supply_uses_design_temperature_drop(current, rated, supply, exponent, expected):
    assert room("room", rated, current=current).watts(supply, exponent) == expected


def test_only_selected_confirmed_radiators_count_and_principal_must_be_open():
    planner = CapacityPlanner()
    rooms = [room("office", 2100), room("large", 5500, helper=1), room("fit", 4900, helper=1),
             room("closed", 5000)]
    d = plan(planner, 0, rooms, confirmed={"large", "fit", "closed"})
    assert d.helpers == {"fit"} and d.valves == {"office", "fit"}
    assert not d.permits({"large", "fit", "closed"})
    assert not d.permits({"office", "large", "closed"})
    assert d.permits({"office", "fit"})
    assert d.diagnostics["confirmed_w"] == 4900
    assert d.diagnostics["planned_w"] == 7000
    assert not plan(planner, 1, rooms, callers=(), confirmed={r.key for r in rooms}).valves


def test_separate_helper_ceiling_at_17_and_predicted_18_degree_peak():
    planner = CapacityPlanner()
    office = room("office", 2500)
    living = room("living", 5000, target=17, current=17, rise=0.3, helper=1)
    initial = plan(planner, 0, [office, living], confirmed={"office", "living"})
    assert initial.helpers == {"living"} and initial.permits(initial.confirmed)
    assert initial.diagnostics["helper_ceiling_c"] == {"living": 18}
    for temp in (17.7, 18, 18.1):
        reached = plan(planner, 100, [office, replace(living, current=temp)], confirmed=initial.confirmed, on=True)
        assert reached.helpers == set()
        assert not reached.permits(initial.confirmed)


def test_threshold_does_not_count_an_unrated_passive_room():
    d = plan(CapacityPlanner(), 0, [room("office", 1200), room("living", 0, helper=1)], confirmed={"office", "living"})
    assert d.reason == "waiting_for_capacity"
    assert d.diagnostics["confirmed_w"] == 1200
    assert not d.permits(d.confirmed)


def test_only_real_continuous_wait_counts_and_timeout_selects_one():
    planner = CapacityPlanner()
    rooms = [room("office", 1800), room("bedroom", 1800), room("living", 1000, helper=1)]
    all_open = {r.key for r in rooms}
    plan(planner, 0, rooms)
    plan(planner, 100, rooms, callers=())
    plan(planner, 200, rooms, confirmed=all_open)
    both = {"office", "bedroom"}
    assert plan(planner, 1999, rooms, callers=both, confirmed=all_open).reason == "waiting_for_capacity"
    at_limit = plan(planner, 2000, rooms, callers=both, confirmed=all_open)
    assert at_limit.reason == "capacity_wait_override"
    assert at_limit.valves == {"office"} and not at_limit.helpers
    assert not at_limit.permits({"bedroom", "living"}) and at_limit.permits({"office"})
    assert plan(planner, 2001, rooms, callers=both, confirmed={"office"}, on=True).valves == {"office"}
    # When a second true caller provides the required wattage, normal operation resumes.
    rooms[1] = room("bedroom", 5200)
    enough = plan(planner, 2002, rooms, callers=both, confirmed=both, on=True)
    assert enough.override_room is None and enough.permits(both)


def test_deficit_strictly_greater_than_configured_and_reset_on_demand_end():
    planner = CapacityPlanner()
    office = room("office", 2000, current=19.25, target=20)
    at = plan(planner, 0, [office], confirmed={"office"}, deficit=.75)
    assert not at.permits(at.confirmed)
    colder = replace(office, current=19.24)
    d = plan(planner, 1, [colder], confirmed={"office"}, deficit=.75)
    assert d.reason == "capacity_deficit_override" and d.valves == {"office"}
    assert d.permits(d.confirmed)
    assert not plan(planner, 50, [colder], callers=(), confirmed={"office"}).valves
    assert plan(planner, 60, [office], confirmed={"office"}, deficit=.75).override_room is None


def test_sufficient_feasible_load_gets_time_to_open_and_stuck_helper_is_replaced():
    planner = CapacityPlanner()
    rooms = [room("office", 2100), room("fit", 4900, helper=1), room("large", 5100, helper=1)]
    first = plan(planner, 0, rooms, confirmed={"office"})
    assert first.helpers == {"fit"} and not first.permits(first.confirmed)
    assert plan(planner, 179, rooms, confirmed={"office"}).helpers == {"fit"}
    alternative = plan(planner, 180, rooms, confirmed={"office"})
    assert alternative.helpers == {"large"} and not alternative.permits(alternative.confirmed)
    opened = plan(planner, 185, rooms, confirmed={"office", "large"})
    assert opened.reason == "capacity_ready" and opened.permits(opened.confirmed)


def test_cold_room_requests_smallest_viable_group_and_takes_confirmed_alternative():
    planner = CapacityPlanner()
    rooms = [room("office", 2100, target=22), room("small", 4900, helper=1), room("big", 5400, helper=1)]
    scheduled = plan(planner, 0, rooms, confirmed={"office"})
    assert scheduled.reason == "waiting_for_capacity_valves" and scheduled.valves == {"office", "small"}
    assert scheduled.override_room is None and not scheduled.permits({"office"})
    # Even though the lowest-surplus option is closed, the larger eligible
    # helper now has real full-open confirmation. Use that load immediately.
    grouped = plan(planner, 5, rooms, confirmed={"office", "big"})
    assert grouped.reason == "capacity_ready"
    assert grouped.valves == {"office", "big"} and grouped.override_room is None


def test_wait_limit_qualifies_solo_but_does_not_cancel_or_restart_group_travel():
    planner = CapacityPlanner()
    rooms = [room("office", 3500), room("living", 3500, helper=1)]
    plan(planner, 0, rooms, confirmed={"office"}, wait_seconds=60)
    for now in (60, 170, 179):
        trial = plan(planner, now, rooms, confirmed={"office"}, wait_seconds=60)
        assert trial.helpers == {"living"} and not trial.permits({"office"})
    rescue = plan(planner, 180, rooms, confirmed={"office"}, wait_seconds=60)
    assert rescue.override_room == "office" and not rescue.helpers
    assert rescue.permits({"office"}) and not rescue.permits(set())


@pytest.mark.parametrize("stuck", [False, True])
def test_solo_can_transfer_to_a_new_genuine_call_without_confirming_a_closed_valve(stuck):
    p = CapacityPlanner()
    # The living room is at its helper ceiling at first. Its own later call
    # provides a viable group during an already established solo run.
    rooms = [room("office", 3200, target=22), room("living", 3800, target=19, helper=1)]
    office, both = {"office"}, {"office", "living"}
    assert plan(p, 0, rooms, confirmed=office).override_room == "office"
    assert plan(p, 10, rooms, confirmed=office, on=True).permits(office)
    rooms[1] = replace(rooms[1], target=21)
    pause = plan(p, 20, rooms, callers=both, confirmed=office, on=True)
    assert pause.valves == office and not pause.permits(office)
    opening = plan(p, 25, rooms, callers=both, confirmed=office)
    assert opening.valves == both and not opening.permits(office)
    assert plan(p, 26, rooms, callers=both, confirmed=office).override_room is None
    if not stuck:
        ready = plan(p, 40, rooms, callers=both, confirmed=both)
        assert ready.override_room is None and ready.permits(both)
    else:
        restore = plan(p, 205, rooms, callers=both, confirmed=office)
        assert restore.valves == office and restore.override_room == "office"
        # A pending unsatisfied caller still does not justify repeatedly
        # stopping the boiler for a group that already failed to open.
        for now in range(220, 620, 15):
            held = plan(p, now, rooms, callers=both, confirmed=office, on=True)
            assert held.valves == office and held.permits(office)


def test_invalid_input_pause_retains_only_ongoing_caller_wait():
    p = CapacityPlanner()
    rooms = [room("office", 2000), room("bedroom", 2000)]
    both = {"office", "bedroom"}
    plan(p, 0, rooms, callers=both, confirmed=both)
    p.retain_callers({"bedroom"})
    after = plan(p, 1801, rooms, callers=both, confirmed=both)
    assert after.waiting_seconds == {"office": 0, "bedroom": 1801}
    assert after.override_room == "bedroom"


def test_qualified_trial_keeps_one_deadline_across_new_helpers_and_invalid_input():
    planner = CapacityPlanner()
    rooms = [room("office", 2100, target=22), room("fit", 4900, helper=1), room("large", 5500, helper=1)]
    office = {"office"}
    assert plan(planner, 0, rooms, confirmed=office).helpers == {"fit"}
    # A slightly smaller adequate radiator doesn't justify reversing motors.
    rooms[1] = replace(rooms[1], rated_w=5600)
    assert plan(planner, 30, rooms, confirmed=office).helpers == {"fit"}
    # That helper becomes too warm. The replacement only has the time left
    # from the original command, even across a temporary supply sensor fault.
    rooms[1] = replace(rooms[1], current=22)
    assert plan(planner, 160, rooms, confirmed=office).helpers == {"large"}
    planner.retain_callers(office)
    assert plan(planner, 179, rooms, confirmed=office).helpers == {"large"}
    for now in (180, 181, 250, 600):
        rescue = plan(planner, now, rooms, confirmed=office, on=now > 180)
        assert rescue.override_room == "office" and not rescue.helpers
    # The initial helper returning cannot cause another failed attempt either.
    rooms[1] = replace(rooms[1], current=20, rated_w=4900)
    assert plan(planner, 620, rooms, confirmed=office, on=True).override_room == "office"


def test_confirmation_at_deadline_wins_and_flicker_before_ignition_cannot_restart_trial():
    planner = CapacityPlanner()
    rooms = [room("office", 2100, target=22), room("living", 4900, helper=1)]
    office, both = {"office"}, {"office", "living"}
    assert plan(planner, 0, rooms, confirmed=office).helpers == {"living"}
    ready = plan(planner, 180, rooms, confirmed=both)
    assert ready.permits(both) and ready.override_room is None
    # The actuator loses confirmation during the ordinary boiler start delay.
    failed = plan(planner, 181, rooms, confirmed=office)
    assert failed.override_room == "office"


def test_replacement_of_solo_caller_starts_a_fresh_viable_group():
    p = CapacityPlanner()
    rooms = [room("office", 1500, target=22), room("bedroom", 2200, target=22),
             room("kitchen", 4900, helper=1)]
    assert plan(p, 0, rooms, confirmed={"office"}).override_room == "office"
    new_call = plan(p, 600, rooms, callers={"bedroom"}, confirmed={"bedroom"})
    assert new_call.override_room is None and new_call.helpers == {"kitchen"}


def test_group_becoming_viable_during_solo_start_delay_can_prevent_first_ignition():
    p = CapacityPlanner()
    rooms = [room("office", 2100, target=22), room("kitchen", 4900, target=20, current=21, helper=1)]
    assert plan(p, 0, rooms, confirmed={"office"}).override_room == "office"
    rooms[1] = replace(rooms[1], current=20)
    delayed = plan(p, 20, rooms, confirmed={"office"})
    assert delayed.override_room is None and delayed.helpers == {"kitchen"}
    assert not delayed.permits({"office"})
    assert plan(p, 200, rooms, confirmed={"office"}).override_room == "office"
    assert plan(p, 501, rooms, confirmed={"office"}).override_room == "office"


def test_solved_runtime_does_not_earn_a_wait_override():
    p = CapacityPlanner()
    rooms = [room("office", 3500), room("living", 3500, helper=1)]
    both = {"office", "living"}
    for now in range(0, 4000, 20):
        assert plan(p, now, rooms, confirmed=both, on=now > 0).permits(both)
    rooms[1] = replace(rooms[1], current=22)
    lost = plan(p, 4000, rooms, confirmed=both, on=True)
    assert lost.override_room is None and not lost.permits(both)
    assert lost.diagnostics["waiting_seconds"]["office"] < 30


def test_selection_matches_exhaustive_search_for_household_sized_combinations():
    rng = Random(10)
    for _ in range(80):
        candidates = tuple((f"room{i}", rng.randrange(3, 20) * 100) for i in range(8))
        target = rng.randrange(100, 8000)
        adequate = [(size, sum(w for _, w in choice), tuple(key for key, _ in choice))
                    for size in range(1, len(candidates) + 1) for choice in combinations(candidates, size)
                    if sum(w for _, w in choice) >= target]
        assert _choose_helpers(target, candidates) == (frozenset(min(adequate)[2]) if adequate else frozenset())
