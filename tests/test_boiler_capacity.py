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


def test_fixed_helper_limit_extends_low_targets_and_preserves_the_relative_allowance():
    living = room("living", 5000, target=17, current=19, helper=1, rise=0.3)
    assert living.helper_ceiling == 18 and not living.can_assist()
    extended = replace(living, helper_max_temp=20)
    assert extended.helper_ceiling == 20 and extended.can_assist()
    assert extended.helper_cutoff == pytest.approx(19.7)
    assert not extended.can_assist_at(19.7)
    assert not extended.can_assist_at(20)
    assert replace(extended, target=20.5).helper_ceiling == 21.5
    assert replace(extended, preheat_limit=19).helper_ceiling == 19
    assert replace(extended, preheat_limit=21).helper_ceiling == 20
    assert replace(extended, helper_allowance=0).helper_ceiling == 20
    assert replace(extended, helper_allowance=None).helper_ceiling is None
    assert replace(extended, target=None).helper_ceiling is None
    for invalid in (float("nan"), float("inf"), -1, 200):
        assert replace(extended, helper_max_temp=invalid).helper_ceiling == 18
        assert replace(extended, helper_max_temp=invalid, preheat_limit=19).helper_ceiling == 18


def test_helper_cutoff_rechecks_latest_temperature_and_requires_a_valid_forecast():
    kitchen = room("kitchen", 3740, current=17.5, target=17, helper=1, rise=.3)
    assert kitchen.helper_cutoff == pytest.approx(17.7)
    for latest, eligible in [(17.69, True), (17.7, False), (17.8, False), (None, False), (float("nan"), False)]:
        assert kitchen.can_assist_at(latest) is eligible
        assert replace(kitchen, current=latest).can_assist() is eligible
    for invalid in [replace(kitchen, residual_rise=float("nan")), replace(kitchen, helper_allowance=None)]:
        assert invalid.helper_cutoff is None
        assert not invalid.can_assist() and not invalid.can_assist_at(16)


def test_threshold_does_not_count_an_unrated_passive_room():
    d = plan(CapacityPlanner(), 0, [room("office", 1200), room("living", 0, helper=1)], confirmed={"office", "living"})
    assert d.reason == "waiting_for_capacity"
    assert d.diagnostics["confirmed_w"] == 1200
    assert not d.permits(d.confirmed)


def test_only_continuous_wait_authorizes_override_and_other_callers_still_join():
    planner = CapacityPlanner()
    rooms = [room("office", 1800), room("bedroom", 1800), room("living", 1000, helper=1)]
    all_open = {r.key for r in rooms}
    plan(planner, 0, rooms)
    plan(planner, 100, rooms, callers=())
    plan(planner, 200, rooms, confirmed=all_open)
    both = {"office", "bedroom"}
    waiting = plan(planner, 1999, rooms, callers=both, confirmed=all_open)
    assert waiting.reason == "waiting_for_capacity" and not waiting.helpers
    assert not waiting.permits(all_open)
    at_limit = plan(planner, 2000, rooms, callers=both, confirmed=all_open)
    assert at_limit.reason == "capacity_wait_override"
    assert at_limit.override_room == "office"
    assert at_limit.valves == all_open and at_limit.helpers == {"living"}
    assert not at_limit.permits({"bedroom", "living"}) and at_limit.permits({"office"})
    running = plan(planner, 2001, rooms, callers=both, confirmed=both, on=True)
    assert running.valves == all_open and running.waiting_seconds == {"office": 0, "bedroom": 0}
    # When a second true caller provides the required wattage, normal operation resumes.
    rooms[1] = room("bedroom", 5200)
    enough = plan(planner, 2002, rooms, callers=both, confirmed=both, on=True)
    assert enough.override_room is None and enough.permits(both)


def test_office_and_kitchen_can_heat_at_5754_w_while_living_room_coasts():
    planner = CapacityPlanner()
    office = room("office", 1739, current=19.3, target=20.5)
    kitchen = room("kitchen", 3740, current=17.5, target=17, helper=1, rise=.112)
    living = room("living", 3740, current=17.7, target=17, helper=1, rise=.564)
    rooms = [office, kitchen, living]
    waiting = plan(planner, 0, [replace(office, target=20.3), kitchen, living],
                   confirmed={"office"}, minimum_w=6500)
    assert not waiting.helpers and not waiting.permits({"office"})
    opening = plan(planner, 10, rooms, confirmed={"office"}, minimum_w=6500)
    assert opening.override_room == "office" and opening.helpers == {"kitchen"}
    assert opening.valves == {"office", "kitchen"}
    assert opening.estimated_w == {"office": 1770, "kitchen": 3984, "living": 3965}
    assert opening.diagnostics["planned_w"] == 5754 and opening.diagnostics["confirmed_w"] == 1770
    assert opening.permits({"office"}) and not opening.permits({"kitchen", "living"})
    heating = plan(planner, 20, rooms, confirmed={"office", "kitchen"}, minimum_w=6500, on=True)
    assert heating.diagnostics["confirmed_w"] == 5754 and heating.permits(heating.confirmed)
    assert heating.override_room == "office"

    # Forecast residual heat brings the kitchen to 18 even though its sensor still reads below 18.
    rooms[1] = replace(kitchen, current=17.89)
    released = plan(planner, 40, rooms, confirmed=heating.confirmed, minimum_w=6500, on=True)
    assert released.valves == {"office"} and not released.helpers
    assert released.diagnostics["confirmed_w"] == 1770 and released.permits({"office"})
    idle = plan(planner, 50, [office, kitchen, living], callers=(), confirmed=heating.confirmed, minimum_w=6500)
    assert not idle.valves and not idle.permits(heating.confirmed)


def test_partial_run_recruits_every_eligible_positive_helper_when_minimum_is_unreachable():
    planner = CapacityPlanner()
    rooms = [room("office", 1500, target=22), room("large", 2200, helper=1),
             room("small", 900, helper=.5), room("unrated", 0, helper=1),
             room("ordinary", 5000), room("at_limit", 3100, helper=.1, target=20, rise=.1)]
    both_helpers = {"large", "small"}
    partial = plan(planner, 0, rooms, confirmed={"large", "small", "ordinary"})
    assert partial.helpers == both_helpers and partial.valves == {"office"} | both_helpers
    assert partial.diagnostics["planned_w"] == 4600
    assert not partial.permits(partial.confirmed) and partial.permits({"office"})
    # Losing a helper's travel confirmation withdraws only that helper's watts.
    stalled = plan(planner, 1, rooms, confirmed={"office", "small"})
    assert stalled.permits(stalled.confirmed) and stalled.diagnostics["confirmed_w"] == 2400
    after_timeout = plan(planner, 181, rooms, confirmed={"office", "small"}, on=True)
    assert after_timeout.valves == {"office", "small"} and after_timeout.override_room == "office"
    assert after_timeout.permits(after_timeout.confirmed)
    assert plan(planner, 480, rooms, confirmed={"office", "small"}, on=True).helpers == {"small"}
    retry = plan(planner, 481, rooms, confirmed={"office", "small"}, on=True)
    assert retry.helpers == both_helpers and retry.permits({"office"})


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


def test_full_group_travel_timeout_keeps_a_working_helper_and_accepts_recovered_capacity():
    planner = CapacityPlanner()
    rooms = [room("office", 2000, target=22), room("kitchen", 2800, helper=1), room("living", 2300, helper=1)]
    open_pair = {"office", "kitchen"}
    ready = plan(planner, 0, rooms, confirmed=open_pair)
    assert ready.helpers == {"kitchen", "living"} and not ready.permits(open_pair)
    assert not plan(planner, 179, rooms, confirmed=open_pair).permits(open_pair)
    partial = plan(planner, 180, rooms, confirmed=open_pair)
    assert partial.override_room == "office" and partial.helpers == {"kitchen"}
    assert partial.permits(open_pair) and partial.diagnostics["confirmed_w"] == 4800
    still_partial = plan(planner, 190, rooms, confirmed=open_pair, on=True)
    assert still_partial.valves == open_pair and still_partial.permits(open_pair)
    # A new genuine call with full opening can restore sufficient normal capacity.
    rooms.append(room("bedroom", 4300, target=22))
    confirmed = open_pair | {"bedroom"}
    normal = plan(planner, 240, rooms, callers={"office", "bedroom"}, confirmed=confirmed, on=True)
    assert normal.override_room is None and normal.permits(confirmed)


@pytest.mark.parametrize(("b_watts", "already_open", "best", "planned_w"), [
    (2500, {"office"}, {"a", "c"}, 6700),
    (2600, {"office", "b", "c"}, {"b", "c"}, 6700),
    (2500, {"office", "b"}, {"b", "c"}, 6600),
])
def test_failed_full_group_prioritizes_confirmed_then_planned_partial_watts(b_watts, already_open, best, planned_w):
    planner = CapacityPlanner()
    rooms = [room("office", 2000, target=22), room("fit", 5000, helper=1), room("a", 2600, helper=1),
             room("b", b_watts, helper=1), room("c", 2100, helper=1)]
    assert plan(planner, 0, rooms, confirmed=already_open).helpers == {"fit"}
    rescue = plan(planner, 180, rooms, confirmed=already_open)
    assert rescue.override_room == "office" and rescue.helpers == best
    assert rescue.diagnostics["planned_w"] == planned_w and rescue.permits(already_open)


def test_partial_run_keeps_its_kitchen_open_during_handoff_to_a_new_adequate_group():
    planner = CapacityPlanner()
    rooms = [room("office", 1770, target=22), room("kitchen", 3984, helper=1),
             room("living", 1700, target=19, helper=1)]
    pair = {"office", "kitchen"}
    full_group = pair | {"living"}
    initial = plan(planner, 0, rooms, confirmed=pair, minimum_w=6500)
    assert initial.override_room == "office" and initial.valves == pair and initial.permits(pair)
    assert plan(planner, 10, rooms, confirmed=pair, minimum_w=6500, on=True).permits(pair)

    rooms[2] = replace(rooms[2], current=19.5)
    handoff = plan(planner, 20, rooms, confirmed=pair, minimum_w=6500, on=True)
    assert handoff.reason == initial.reason and handoff.override_room == "office"
    assert handoff.valves == full_group and handoff.helpers == {"kitchen", "living"}
    assert handoff.permits(pair) and not handoff.permits({"kitchen", "living"})
    assert handoff.diagnostics["confirmed_w"] == 5754
    ready = plan(planner, 50, rooms, confirmed=full_group, minimum_w=6500, on=True)
    assert ready.reason == "capacity_ready" and ready.override_room is None and ready.permits(full_group)


@pytest.mark.parametrize("stuck", [False, True])
@pytest.mark.parametrize("first_as_helper", [False, True])
def test_solo_can_transfer_to_a_new_genuine_call_without_restarting(stuck, first_as_helper):
    p = CapacityPlanner()
    # The living room is at its helper ceiling at first. Its own later call
    # provides a viable group during an already established solo run.
    rooms = [room("office", 3200, target=22), room("living", 3800, target=19, helper=1)]
    office, both = {"office"}, {"office", "living"}
    assert plan(p, 0, rooms, confirmed=office).override_room == "office"
    assert plan(p, 10, rooms, confirmed=office, on=True).permits(office)
    rooms[1] = replace(rooms[1], target=21)
    for now in (20, 25, 199):
        # SmartPI can release its comfort cut after the target change.
        callers = office if first_as_helper and now == 20 else both
        opening = plan(p, now, rooms, callers=callers, confirmed=office, on=True)
        assert opening.valves == both and opening.permits(office)
        assert opening.override_room == "office" and not opening.permits({"living"})
    if not stuck:
        ready = plan(p, 200, rooms, callers=both, confirmed=both, on=True)
        assert ready.override_room is None and ready.permits(both)
    else:
        restore = plan(p, 200, rooms, callers=both, confirmed=office, on=True)
        assert restore.valves == office and restore.override_room == "office"
        assert restore.permits(office)
        # A failed caller backs off for five minutes. Its next opening
        # attempt must leave the running office's permission intact.
        for now in (220, 499):
            held = plan(p, now, rooms, callers=both, confirmed=office, on=True)
            assert held.valves == office and held.permits(office)
        retry = plan(p, 500, rooms, callers=both, confirmed=office, on=True)
        assert retry.valves == both and retry.permits(office)
        assert not retry.permits({"living"})
        assert plan(p, 510, rooms, callers=both, confirmed=both, on=True).reason == "capacity_ready"


@pytest.mark.parametrize("original", ["office", "kitchen"])
def test_wait_override_survives_partial_helper_becoming_a_caller_first(original):
    p = CapacityPlanner()
    rooms = [room("office", 1720, target=20.5, helper=1), room("kitchen", 3866, target=20.5, helper=1),
             room("living", 3808, target=17, helper=1)]
    pair = {"office", "kitchen"}
    group = pair | {"living"}
    plan(p, 0, rooms, callers={original}, confirmed=pair, minimum_w=6500)
    initial = plan(p, 1800, rooms, callers={original}, confirmed=pair, minimum_w=6500)
    assert initial.reason == "capacity_wait_override" and initial.valves == pair
    promoted = plan(p, 1801, rooms, callers=pair, confirmed=pair, on=True, minimum_w=6500)
    assert promoted.valves == pair and not promoted.helpers and promoted.permits(pair)
    rooms[2] = replace(rooms[2], target=20.5)
    opening = plan(p, 1802, rooms, callers=group, confirmed=pair, on=True, minimum_w=6500)
    assert opening.override_room == original and opening.valves == group and opening.permits(pair)
    assert opening.diagnostics["confirmed_w"] == 5586
    normal = plan(p, 1810, rooms, callers=group, confirmed=group, on=True, minimum_w=6500)
    assert normal.reason == "capacity_ready" and normal.diagnostics["confirmed_w"] == 9394
    assert normal.override_room is None and not normal.permits(pair)


@pytest.mark.parametrize("running", [False, True])
def test_failed_helpers_can_request_heat_independently_on_successive_updates(running):
    p = CapacityPlanner()
    rooms = [room("office", 1800, target=22), room("kitchen", 3900, helper=1),
             room("living", 3900, helper=1)]
    office = {"office"}
    pair = office | {"kitchen"}
    group = pair | {"living"}
    assert plan(p, 0, rooms, confirmed=office).valves == group
    assert plan(p, 180, rooms, confirmed=office).valves == office
    # One new caller joins even before the full group is available.
    first = plan(p, 181, rooms, callers=pair, confirmed=office, on=running)
    assert first.valves == pair and first.override_room == "office"
    assert not first.helpers and first.permits(office) and not first.permits({"kitchen"})
    second = plan(p, 182, rooms, callers=group, confirmed=pair, on=running)
    assert second.valves == group and not second.helpers
    assert second.permits(pair) is running
    assert second.diagnostics["confirmed_w"] == 5700
    # Only the two remaining calls count after switching off the office.
    remaining = {"kitchen", "living"}
    ready = plan(p, 185, rooms, callers=remaining, confirmed=group, on=running)
    assert ready.valves == remaining and ready.reason == "capacity_ready"
    assert ready.diagnostics["confirmed_w"] == 7800 and ready.permits(remaining)


def test_cancelled_group_can_return_but_cannot_bypass_a_real_shutdown():
    p = CapacityPlanner()
    rooms = [room("office", 3200, target=22), room("living", 3800, target=21)]
    office, both = {"office"}, {"office", "living"}
    assert plan(p, 0, rooms, confirmed=office).override_room == "office"
    for now, callers in ((10, both), (15, office), (30, both)):
        d = plan(p, now, rooms, callers=callers, confirmed=office, on=True)
        assert d.valves == callers and d.permits(office)
    stopped = plan(p, 31, rooms, callers=both, confirmed=office)
    assert stopped.reason == "waiting_for_capacity_valves" and not stopped.permits(office)
    assert plan(p, 60, rooms, callers=both, confirmed=both).reason == "capacity_ready"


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
