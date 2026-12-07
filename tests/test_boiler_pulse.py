"""Behavioral tests for binary coordinated heating without Home Assistant I/O."""

import json

import pytest

from custom_components.versatile_thermostat.boiler_pulse import PulseScheduler, PulseZone


def zone(current, key="bed", *, target=20, demand=0.1, opened=False, recovery=False,
         stamp=None, slope=None):
    return PulseZone(key, current, target, demand, opened, recovery, stamp, slope)


def tick(scheduler, now, *zones, water=50, burner=None, on=False):
    return scheduler.update(now, zones, water=water, burner=burner, boiler_on=on)


@pytest.mark.parametrize("demand", [0, 0.01, 0.5, 1])
@pytest.mark.parametrize("target,current", [(20, 19.8), (30, 18.1)])
def test_maximum_for_every_confirmed_call_and_zero_while_closed(target, current, demand):
    s = PulseScheduler(50, 75, overshoot=0.7, undershoot=0.2)
    closed = zone(current, target=target, demand=demand)
    first = tick(s, 0, closed, zone(20.1, "warm", demand=1, opened=True))
    assert first.phase == "opening" and first.valves == {"bed"}
    assert not first.call_for_heat and first.flow_temperature == 0
    opened = zone(current, target=target, demand=demand, opened=True)
    heat = tick(s, 15, opened)
    assert heat.call_for_heat and heat.flow_temperature == 75
    assert tick(s, 30, opened, on=True).flow_temperature == 75
    stop = tick(s, 40, closed, on=True)
    assert not stop.call_for_heat and stop.flow_temperature == 0


def test_no_call_in_band_from_pi_demand_or_recovery_hint_alone():
    s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    for t in range(0, 1500, 60):
        decision = tick(s, t, zone(19.7, demand=1, opened=True, recovery=True))
        assert not decision.valves and decision.flow_temperature == 0


def test_forecast_at_zero_pi_admits_a_solo_room_before_the_lower_edge():
    s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    assert tick(s, 0, zone(19.8, demand=0)).phase == "coast"
    assert tick(s, 120, zone(19.63, demand=0)).phase == "opening"
    assert s.room_decisions["bed"]["reason"] == "lower_limit_forecast"


def test_room_diagnostics_follow_the_actual_shared_call_and_independent_cutoff():
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    living = zone(18, key="living", opened=True)
    kitchen = zone(19.7, key="kitchen", demand=0)
    plan = tick(scheduler, 0, living, kitchen)
    original = scheduler.room_decisions
    assert plan.valves == {"living"}
    assert original["living"]["reason"] == "lower_limit"
    assert original["kitchen"] == {
        "reason": "trend_unavailable", "slope_per_hour": None,
        "lower_temperature": 19.5, "upper_temperature": 20.5, "cutoff_temperature": 20.4,
    }
    tick(scheduler, 60, living, kitchen)
    assert scheduler.room_decisions["kitchen"]["slope_per_hour"] == 0
    assert scheduler.room_decisions["kitchen"]["reason"] == "not_cooling"
    assert original["kitchen"]["slope_per_hour"] is None
    # A genuine cooling sample permits an early start; the reason stays latched as the room warms.
    joining = tick(scheduler, 360, living, zone(19.65, key="kitchen", demand=0))
    assert joining.valves == {"living", "kitchen"}
    assert scheduler.room_decisions["kitchen"]["reason"] == "joined_cooling"
    assert scheduler.room_decisions["kitchen"]["slope_per_hour"] == -0.6
    tick(scheduler, 450, living, zone(19.75, key="kitchen", demand=0, opened=True), on=True)
    assert scheduler.room_decisions["kitchen"]["reason"] == "joined_cooling"
    assert scheduler.room_decisions["kitchen"]["slope_per_hour"] > 0
    cutting = tick(scheduler, 470, living, zone(20.45, key="kitchen", opened=True), on=True)
    assert cutting.valves == {"living"}
    assert scheduler.room_decisions["kitchen"]["reason"] == "cutoff_reached"
    assert scheduler.room_decisions["living"]["reason"] == "lower_limit"
    scheduler.reset()
    assert scheduler.room_decisions == {}


@pytest.mark.parametrize("last,current,joins", [
    (19.8, 19.7, True), (20.2, 20.1, True), (19.7, 19.7, False),
    (19.6, 19.7, False), (20.48, 20.41, False),
])
def test_cooling_companion_can_share_a_new_run_anywhere_inside_band(last, current, joins):
    s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    assert not tick(s, 0, zone(20), zone(last, "other", demand=0)).valves
    plan = tick(s, 300, zone(18, opened=True, recovery=True),
                zone(current, "other", demand=0))
    assert plan.valves == ({"bed", "other"} if joins else {"bed"})
    assert plan.flow_temperature == 75 and plan.recovery_zones == {"bed"}


def test_cooling_companion_waits_for_a_legitimate_primary_call():
    s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    tick(s, 0, zone(19.8, "kitchen", demand=0))
    assert not tick(s, 300, zone(19.7, "kitchen", demand=0)).valves


@pytest.mark.parametrize("shared,last,joins", [(True, 19.8, True), (True, 19.7, False), (False, 19.8, False)])
def test_native_call_can_admit_a_cooling_companion(shared, last, joins):
    s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    tick(s, 0, zone(last, demand=0))
    plan = s.update(300, [zone(19.7, demand=0)], shared_heat_call=shared)
    assert plan.valves == ({"bed"} if joins else set())
    assert not plan.call_for_heat and plan.flow_temperature == 0
    confirmed = s.update(315, [zone(19.7, demand=0, opened=True)], shared_heat_call=shared)
    assert confirmed.call_for_heat is joins
    assert confirmed.flow_temperature == (75 if joins else 0)


def test_finished_companion_keeps_its_cutoff_for_the_same_native_call():
    s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)

    def plan(t, temperature, opened=False, shared=True):
        return s.update(t, [zone(temperature, demand=0, opened=opened)], shared_heat_call=shared)

    plan(0, 19.8)
    assert plan(300, 19.7, opened=True).call_for_heat
    assert not plan(320, 20.45, opened=True).valves
    plan(400, 20.32)
    assert not plan(600, 20.2).valves
    assert not plan(620, 20.2, shared=False).valves
    assert plan(640, 20.19).valves == {"bed"}


def test_midrun_cooling_join_independent_cut_and_suppressed_opportunistic_rejoin():
    s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    primary = zone(18, opened=True, recovery=True)
    assert tick(s, 0, primary, zone(19.8, "kitchen", demand=0)).valves == {"bed"}
    assert tick(s, 300, primary, zone(19.7, "kitchen", demand=0)).valves == {"bed", "kitchen"}
    assert tick(s, 320, primary, zone(19.72, "kitchen", opened=True), on=True).valves == {"bed", "kitchen"}
    cut = tick(s, 350, primary, zone(20.41, "kitchen", opened=True), on=True)
    assert cut.valves == {"bed"} and cut.flow_temperature == 75
    # Same run, well above the floor and now cooling: do not repeatedly reopen.
    tick(s, 420, primary, zone(20.3, "kitchen"))
    assert tick(s, 620, primary, zone(20.15, "kitchen")).valves == {"bed"}
    # A subsequent true comfort floor still takes precedence in a long primary run.
    assert tick(s, 650, primary, zone(19.5, "kitchen")).valves == {"bed", "kitchen"}


def test_startup_uses_fresh_external_slope_until_local_measurements_take_over():
    s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    primary = zone(18, opened=True)
    assert tick(s, 0, primary, zone(19.7, "other", slope=-0.4)).valves == {"bed", "other"}
    s.reset()
    room = zone(19.7, "other", stamp=1000)
    tick(s, 0, primary, room)
    # A fresh flat local pair supersedes a contradictory external estimate.
    assert tick(s, 90, primary, zone(19.7, "other", stamp=1090, slope=-0.4)).valves == {"bed"}


def test_repeated_sensor_stamp_does_not_keep_cooling_trend_alive():
    s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    tick(s, 0, zone(20), zone(19.8, "other", stamp=1000))
    tick(s, 200, zone(20), zone(19.7, "other", stamp=1200))
    tick(s, 480, zone(20), zone(19.7, "other", stamp=1200))
    assert tick(s, 550, zone(18, opened=True), zone(19.7, "other", stamp=1200)).valves == {"bed"}


def test_target_changes_and_valve_feedback_are_reconciled_in_same_decision():
    s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    primary = zone(18, opened=True, recovery=True)
    tick(s, 0, primary, zone(20.1, "other"))
    updated = tick(s, 15, primary, zone(20.1, "other", target=30, recovery=True))
    assert updated.valves == {"bed", "other"} and updated.flow_temperature == 75
    swapped = tick(s, 30, zone(18, target=16, opened=True),
                   zone(20.1, "other", target=30, recovery=True))
    assert swapped.valves == {"other"} and swapped.flow_temperature == 0
    restored = tick(s, 60, zone(18, target=16, opened=True),
                    zone(20.1, "other", target=30, opened=True))
    assert restored.phase == "recovery" and restored.recovery_zones == {"other"}
    assert restored.flow_temperature == 75


def test_slow_response_does_not_throttle_long_confirmed_run_or_change_native_demand():
    s = PulseScheduler(50, 75, overshoot=0.7, undershoot=0.2)
    cold = zone(20, target=30, demand=0, opened=True, recovery=True)
    for now in range(0, 7200, 60):
        plan = tick(s, now, cold, on=now > 0)
        assert plan.valves == {"bed"} and plan.phase == "recovery" and plan.flow_temperature == 75
        assert cold.demand == 0


def test_pi_can_anticipate_peak_with_room_warming_but_never_defeat_lower_edge():
    def run(demand):
        s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
        tick(s, 0, zone(19.4, demand=demand, opened=True))
        return tick(s, 300, zone(20.27, demand=demand, opened=True), on=True)
    assert not run(0).call_for_heat
    assert run(1).call_for_heat


def test_actuator_timeout_and_unavailable_room_cannot_authorize_heat():
    s = PulseScheduler(50, 75)
    assert tick(s, 0, zone(19)).phase == "opening"
    assert not tick(s, 181, zone(19)).call_for_heat and s.opening_timeouts == {"bed"}
    assert not tick(s, 240, zone(19, opened=True)).valves and not s.opening_timeouts
    assert tick(s, 482, zone(19)).phase == "opening"
    assert tick(s, 500, zone(19, opened=True)).call_for_heat
    assert tick(s, 510, zone(float("nan"), opened=True)).flow_temperature == 0
    assert not tick(s, 520).call_for_heat


@pytest.mark.parametrize("restart,reason", [(False, "burner_reached_flow"), (True, "burner_restarted")])
def test_confirmed_ch_cycle_at_maximum_requests_five_minute_rest(restart, reason):
    s = PulseScheduler(50, 75)
    cold = zone(18, target=30, opened=True, recovery=True)
    tick(s, 0, cold)
    tick(s, 10, cold, on=True, burner=True)
    tick(s, 60, cold, on=True, burner=False, water=74)
    stop = tick(s, 70, cold, on=True, burner=restart, water=74)
    assert stop.reason == reason and stop.flow_temperature == 0
    assert stop.parked_valve == "bed" and not stop.valves
    resting = tick(s, 300, cold)
    assert resting.reason == "burner_rest" and resting.parked_valve == "bed"
    assert not resting.call_for_heat
    assert tick(s, 370, cold).flow_temperature == 75


@pytest.mark.parametrize("burner,on", [(None, True), (False, True), (True, False)])
def test_supply_temperature_alone_cannot_infer_internal_burner_stop(burner, on):
    s = PulseScheduler(50, 75)
    cold = zone(18, opened=True)
    for t, water in [(0, 50), (20, 76), (70, 74), (120, 55)]:
        assert tick(s, t, cold, on=on, burner=burner, water=water).flow_temperature == 75


def test_measured_heat_balance_is_for_the_preceding_interval_only():
    s = PulseScheduler(35, 55)
    tick(s, 0, zone(20, target=20.5))
    opened = zone(20, target=20.5, opened=True)
    tick(s, 60, opened, water=35, on=True)
    assert s.heat_balance_minutes["bed"] == -0.1
    tick(s, 120, opened, water=35, on=True)
    assert s.heat_balance_minutes["bed"] == round((15 / 35)**1.3 - 0.2, 2)


def test_post_cut_rise_persists_and_legacy_flow_trials_are_ignored():
    s = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    tick(s, 0, zone(19.4, opened=True))
    tick(s, 30, zone(19.6, opened=True), on=True)
    assert not tick(s, 60, zone(20.4, opened=True), on=True).call_for_heat
    tick(s, 240, zone(20.65))
    tick(s, 260, zone(20.55))
    saved = json.loads(json.dumps(s.dump_learning()))
    assert 0.1 < saved["residual"]["bed"] < 0.25
    assert "profiles" not in saved
    saved.update(version=1, profiles=[[[["bed", 20]], 7, 1, [[50, 4000, True]]]])
    restored = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    restored.restore_learning(saved)
    assert restored.dump_learning()["residual"] == s.dump_learning()["residual"]
    assert tick(restored, 0, zone(19.4, opened=True)).flow_temperature == 75
    assert not tick(restored, 30, zone(20.36, opened=True), on=True).call_for_heat


@pytest.mark.parametrize("damaged", [None, [], {"version": 3}, {"version": 1, "residual": []}])
def test_loading_damaged_history_cannot_lower_requested_temperature(damaged):
    s = PulseScheduler(50, 75)
    s.restore_learning(damaged)
    assert tick(s, 0, zone(19.5, opened=True)).flow_temperature == 75


def start_measured_coast():
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.3)
    scheduler.restore_learning({**scheduler.dump_learning(), "residual": {"bed": 0.8}})
    assert tick(scheduler, 0, zone(19, target=20.5, opened=True, stamp=1000)).call_for_heat
    tick(scheduler, 30, zone(19.2, target=20.5, opened=True, stamp=1030), on=True)
    closed = tick(scheduler, 60, zone(20.8, target=20.5, opened=True, stamp=1060), on=True)
    assert not closed.valves
    return scheduler


def test_delayed_fresh_peak_teaches_rise_above_one_degree_and_survives_restart():
    scheduler = start_measured_coast()
    # An unchanged sensor report is returned at every scheduler tick.
    for now in range(120, 1260, 60):
        tick(scheduler, now, zone(20.8, target=20.5, stamp=1060))
    assert scheduler.dump_learning()["residual"]["bed"] == 0.8

    # Like the kitchen, the actual peak arrives over 20 minutes after closure.
    for now, temp in [(1260, 22.8), (1440, 23.2), (1560, 23.0), (1680, 22.8)]:
        tick(scheduler, now, zone(temp, target=20.5, stamp=1000 + now))
    learned = scheduler.dump_learning()
    assert learned["residual"]["bed"] > 1

    restored = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.3)
    restored.restore_learning(json.loads(json.dumps(learned)))
    assert restored.dump_learning()["residual"] == learned["residual"]


def test_no_fresh_reading_keeps_estimate_and_later_unrelated_warming_is_ignored():
    scheduler = start_measured_coast()
    for now in range(120, 10860, 60):
        tick(scheduler, now, zone(20.8, target=20.5, stamp=1060))
    for now, temp in [(10860, 23.5), (10980, 23.2), (11100, 23.0)]:
        tick(scheduler, now, zone(temp, target=20.5, stamp=1000 + now))
    assert scheduler.dump_learning()["residual"]["bed"] == 0.8


def test_uninterrupted_rise_without_a_peak_is_not_a_measured_coast():
    scheduler = start_measured_coast()
    for now in range(120, 4260, 60):
        temperature = 20.8 + (now - 60) / 3600
        tick(scheduler, now, zone(temperature, target=20.5, stamp=1000 + now))
    assert scheduler.dump_learning()["residual"]["bed"] == 0.8


def test_target_change_ends_attribution_to_the_previous_pulse():
    scheduler = start_measured_coast()
    for now, temp, target in [(120, 21.1, 20.5), (180, 22.0, 17),
                              (300, 22.7, 17), (420, 22.4, 17), (540, 22.2, 17)]:
        tick(scheduler, now, zone(temp, target=target, stamp=1000 + now))
    assert scheduler.dump_learning()["residual"]["bed"] == 0.8


def test_learned_rise_can_stop_one_room_below_the_floor_during_shared_recovery():
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.3)
    scheduler.restore_learning({**scheduler.dump_learning(), "residual": {"bed": 2.0}})
    kitchen = zone(18, key="kitchen", target=22, demand=1, opened=True, recovery=True)

    def step(now, current):
        bed = zone(current, target=20.5, demand=1, opened=True, stamp=1000 + now)
        return tick(scheduler, now, bed, kitchen, on=now > 0)

    assert step(0, 18.2).valves == {"bed", "kitchen"}
    assert step(120, 18.4).valves == {"bed", "kitchen"}
    released = step(300, 19.9)
    assert released.valves == {"kitchen"} and released.flow_temperature == 75
    # Still below the 20.2 floor. It should continue coasting while heating up.
    assert step(315, 19.9).valves == {"kitchen"}
    assert step(420, 20.1).valves == {"kitchen"}


def test_cold_room_above_learned_cutoff_can_start_then_coast_without_reignition():
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.3)
    scheduler.restore_learning({**scheduler.dump_learning(), "residual": {"bed": 2.0}})
    # 19.7 is below the 20.2 floor but above the learned 19.0 cutoff.
    def step(now, current, *, opened, on):
        return tick(scheduler, now, zone(current, target=20.5, demand=1,
                                        opened=opened, stamp=1000 + now), on=on)

    assert step(0, 19.7, opened=False, on=False).phase == "opening"
    assert step(15, 19.7, opened=True, on=False).call_for_heat
    assert step(30, 19.7, opened=True, on=True).call_for_heat
    assert not step(120, 19.9, opened=True, on=True).valves
    assert not step(135, 19.9, opened=False, on=False).valves
    assert not step(240, 20.1, opened=False, on=False).valves


def test_forecast_does_not_open_a_room_already_at_its_in_band_cutoff():
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.3)
    scheduler.restore_learning({**scheduler.dump_learning(), "residual": {"bed": 0.65}})
    # The floor is 20.2 and the cutoff 20.35. The forecast crosses the floor.
    above = zone(20.37, target=20.5, demand=1, stamp=1000, slope=-3.6)
    assert not tick(scheduler, 0, above).valves
    assert not tick(scheduler, 15, above).valves
    below = zone(20.25, target=20.5, demand=1, stamp=1060, slope=-3.6)
    assert tick(scheduler, 60, below).valves == {"bed"}


def test_sub_band_release_requires_a_new_room_report_to_reignite_after_timeout():
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.3)
    scheduler.restore_learning({**scheduler.dump_learning(), "residual": {"bed": 2.0}})
    assert tick(scheduler, 0, zone(18.2, target=20.5, opened=True, stamp=1000)).call_for_heat
    tick(scheduler, 120, zone(18.4, target=20.5, opened=True, stamp=1120), on=True)
    cut = zone(19.9, target=20.5, opened=True, stamp=1300)
    assert not tick(scheduler, 300, cut, on=True).valves

    old_report = zone(19.9, target=20.5, stamp=1300)
    for now in range(360, 4260, 60):
        assert not tick(scheduler, now, old_report).valves
    assert scheduler.dump_learning()["residual"]["bed"] == 2.0
    assert tick(scheduler, 4260, zone(19.8, target=20.5, stamp=5260)).valves == {"bed"}


def test_first_late_sensor_report_already_cooling_does_not_teach_a_zero_rise():
    scheduler = start_measured_coast()
    for now in range(120, 1260, 60):
        tick(scheduler, now, zone(20.8, target=20.5, stamp=1060))
    # The peak between closure and this first fresh reading is unknown.
    tick(scheduler, 1260, zone(20.3, target=20.5, stamp=2260))
    assert scheduler.dump_learning()["residual"]["bed"] == 0.8


@pytest.mark.parametrize("needs_heat", [False, True])
def test_burner_rest_observes_coast_until_room_needs_heat_again(needs_heat):
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.3)

    def step(now, current, opened=False, on=False, burner=None):
        room = zone(current, target=20.5, demand=1, opened=opened, stamp=1000 + now)
        return tick(scheduler, now, room, on=on, burner=burner, water=74)

    assert step(0, 19.4, opened=True).call_for_heat
    step(10, 19.4, opened=True, on=True, burner=True)
    step(60, 19.6, opened=True, on=True, burner=False)
    assert step(70, 19.6, opened=True, on=True, burner=False).reason == "burner_reached_flow"
    assert not step(190, 19.8).valves
    if needs_heat:
        assert step(370, 19.9, opened=True).call_for_heat
        step(430, 19.8, opened=True, on=True)
        assert scheduler.dump_learning()["residual"] == {}
    else:
        assert not step(370, 20.9).valves
        step(430, 21.2)
        step(500, 21.0)
        assert scheduler.dump_learning()["residual"]["bed"] == pytest.approx(0.65 * 0.1 + 0.35 * 1.6)


def bedroom_scheduler(residual):
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.3)
    scheduler.restore_learning({**scheduler.dump_learning(), "residual": {"bed": residual}})
    return scheduler


def test_active_bedroom_pulse_ignores_sensor_flicker_after_capacity_wait():
    scheduler = bedroom_scheduler(0.95)  # Cutoff 18.55, floor 18.7.
    for now in range(0, 2100, 10):
        temperature = 18.5 if now % 20 == 0 else 18.6
        bed = zone(temperature, target=19, opened=True, stamp=1000 + now)
        plan = tick(scheduler, now, bed, on=now >= 1800)
        assert plan.valves == {"bed"} and plan.call_for_heat and plan.parked_valve is None

    # A two-step rise during delivery can cut the pulse on its first report.
    cut = tick(scheduler, 2100, zone(18.7, target=19, opened=True, stamp=3100), on=True)
    assert not cut.call_for_heat and cut.parked_valve == "bed"


def test_capacity_wait_low_cannot_establish_warming_after_ignition():
    scheduler = bedroom_scheduler(0.95)
    for now in range(0, 1800, 60):
        bed = zone(18.2 if now == 0 else 18.5, target=19, opened=True, stamp=1000 + now)
        assert tick(scheduler, now, bed).call_for_heat

    for now in (1800, 1810, 1880):
        bed = zone(18.6, target=19, opened=True, stamp=1000 + now)
        assert tick(scheduler, now, bed, on=True).call_for_heat


def test_revised_trend_cannot_cut_a_falling_room_just_after_ignition():
    scheduler = PulseScheduler(50, 75)
    for now, temperature in [(0, 19.80), (58, 19.98), (60, 19.97)]:
        bed = zone(temperature, target=20, demand=0, opened=True, stamp=1000 + now)
        assert tick(scheduler, now, bed, on=now >= 58).call_for_heat
    assert scheduler.room_decisions["bed"]["cutoff_temperature"] == 19.92


def test_active_in_band_cutoff_waits_for_warming_below_target():
    scheduler = bedroom_scheduler(0.75)  # Cutoff 18.75, floor 18.7.
    for now, temperature in [(0, 18.6), (10, 18.7), (20, 18.8), (30, 18.7), (40, 18.8)]:
        bed = zone(temperature, target=19, opened=True, stamp=1000 + now)
        assert tick(scheduler, now, bed, on=now > 0).call_for_heat
    bed = zone(18.9, target=19, opened=True, stamp=1041)
    assert not tick(scheduler, 41, bed, on=True).call_for_heat


def test_sub_band_cutoff_accepts_sustained_one_step_warming_on_fresh_reports():
    scheduler = bedroom_scheduler(0.95)

    def step(now, temperature, stamp):
        bed = zone(temperature, target=19, opened=True, stamp=stamp)
        return tick(scheduler, now, bed, on=now > 0)

    assert step(0, 18.5, 1000).call_for_heat
    assert step(10, 18.5, 1010).call_for_heat
    assert step(20, 18.6, 1020).call_for_heat
    assert step(30, 18.5, 1030).call_for_heat  # Break the first warm stretch.
    assert step(40, 18.6, 1040).call_for_heat
    assert step(80, 18.7, 1035).call_for_heat  # Older than the latest warm sample.
    assert step(90, 18.2, 1035).call_for_heat  # Cannot introduce an earlier low.
    assert step(100, 18.6, 1040).call_for_heat  # Timer tick with a cached reading.
    assert not step(110, 18.6, 1110).call_for_heat


@pytest.mark.parametrize("temperature", [18.7, 19.5], ids=["learned-cutoff", "upper-limit"])
def test_decisive_bedroom_warming_stops_without_a_minimum_runtime(temperature):
    scheduler = bedroom_scheduler(0.95)
    for now in (0, 10):
        # Ignition can reuse the current room report. Its temperature is the
        # starting point even when the sensor first reports again after warming.
        bed = zone(18.5, target=19, opened=True, stamp=1000)
        assert tick(scheduler, now, bed, on=now > 0).call_for_heat
    bed = zone(temperature, target=19, opened=True, stamp=1011)
    assert not tick(scheduler, 11, bed, on=True).call_for_heat


def test_older_report_at_ignition_cannot_seed_a_cold_baseline():
    scheduler = bedroom_scheduler(0.95)
    for now, temperature, stamp in [(0, 18.5, 1000), (10, 18.2, 990), (20, 18.6, 1020)]:
        bed = zone(temperature, target=19, opened=True, stamp=stamp)
        assert tick(scheduler, now, bed, on=now > 0).call_for_heat


@pytest.mark.parametrize("residual", [0.7, 0.78, 0.8, 0.9])
def test_no_valve_motion_for_bedroom_sensor_flicker_at_narrow_cutoff(residual):
    scheduler = bedroom_scheduler(residual)
    # The living room is already heating, so a cooling companion could also join.
    living = zone(18, key="living", opened=True)
    for t in range(0, 600, 15):
        temperature = 18.8 if t % 30 == 0 else 18.7
        bed = zone(temperature, target=19, stamp=1000 + t, slope=-2)
        plan = tick(scheduler, t, living, bed, on=True)
        assert plan.valves == {"living"}
        assert plan.flow_temperature == 75


def test_sustained_bedroom_demand_opens_once_and_uses_normal_feedback():
    scheduler = bedroom_scheduler(0.78)
    room = zone(18.7, target=19, stamp=4000)
    for t in range(0, 120, 15):
        assert not tick(scheduler, t, room).valves
        assert scheduler.room_decisions["bed"]["reason"] == "waiting_for_stable_demand"
    # Periodic ticks can qualify sustained demand even for a quiet sensor.
    plan = tick(scheduler, 120, room)
    assert plan.valves == {"bed"} and not plan.call_for_heat
    confirmed = zone(18.7, target=19, opened=True, stamp=4000)
    assert tick(scheduler, 135, confirmed).flow_temperature == 75
    assert tick(scheduler, 150, confirmed, on=True).flow_temperature == 75
    assert not tick(scheduler, 165, zone(19.5, target=19, opened=True, stamp=4165), on=True).valves


def test_unheated_cutoff_blocks_reopening_for_three_minutes_including_shared_calls():
    scheduler = bedroom_scheduler(0.78)
    cold = zone(18.6, target=19, stamp=1000, slope=-1)
    assert tick(scheduler, 0, cold).valves == {"bed"}
    # The thermostat crosses its cutoff before opening/heat was confirmed.
    assert not tick(scheduler, 15, zone(18.8, target=19, stamp=1015)).valves
    cold = zone(18.6, target=19, stamp=1030, slope=-1)
    for t in [30, 120, 194]:
        assert not scheduler.update(t, [cold], shared_heat_call=True).valves
        assert scheduler.room_decisions["bed"]["reason"] == "valve_reopen_delay"
    assert scheduler.update(195, [cold], shared_heat_call=True).valves == {"bed"}
    assert scheduler.dump_learning()["residual"]["bed"] == 0.78


def test_target_increase_can_heat_immediately_during_bedroom_valve_rest():
    scheduler = bedroom_scheduler(0.78)
    assert tick(scheduler, 0, zone(18.6, target=19)).valves
    assert not tick(scheduler, 15, zone(18.8, target=19)).valves
    boosted = zone(18.8, target=22, recovery=True)
    assert tick(scheduler, 20, boosted).valves == {"bed"}
    assert not tick(scheduler, 25, zone(float("nan"), target=22)).valves


def test_bedroom_demand_must_remain_cold_through_another_rooms_burner_rest():
    scheduler = bedroom_scheduler(0.78)
    living = zone(18, key="living", opened=True)

    def plan(t, temperature, burner=None, on=False):
        bedroom = zone(temperature, target=19, stamp=1000 + t)
        return tick(scheduler, t, living, bedroom, water=74, burner=burner, on=on)

    assert plan(0, 18.7).valves == {"living"}
    plan(10, 18.7, burner=True, on=True)
    plan(60, 18.7, burner=False, on=True)
    assert plan(70, 18.7, burner=False, on=True).reason == "burner_reached_flow"
    assert not plan(100, 18.8).valves
    assert not plan(360, 18.7).valves
    assert plan(370, 18.7).valves == {"living"}
    assert plan(480, 18.7).valves == {"living", "bed"}


def test_last_heated_valve_can_stay_open_overnight_and_resume_its_own_heat_call():
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    bedroom = zone(19.2, demand=0, opened=True)
    assert tick(scheduler, 0, bedroom).call_for_heat
    assert tick(scheduler, 30, bedroom, water=75, on=True).call_for_heat

    satisfied = zone(20.6, demand=0, opened=True)
    cutoff = tick(scheduler, 60, satisfied, water=75, on=True)
    assert cutoff.parked_valve == "bed"
    assert not cutoff.valves and not cutoff.call_for_heat and cutoff.flow_temperature == 0
    heat_at_cutoff = scheduler.heat_balance_minutes["bed"]

    # Even a hot supply reading and hours of fully open feedback cannot
    # turn the parked bedroom into demand or credit it with delivered heat.
    for now in range(300, 8 * 3600 + 1, 240):
        idle = tick(scheduler, now, satisfied, water=75)
        assert idle.parked_valve == "bed"
        assert not idle.valves and not idle.call_for_heat and idle.flow_temperature == 0
        assert scheduler.heat_balance_minutes["bed"] == heat_at_cutoff

    recalled = tick(scheduler, 8 * 3600 + 60, bedroom)
    assert recalled.parked_valve is None
    assert recalled.valves == {"bed"} and recalled.call_for_heat and recalled.flow_temperature == 75


def test_two_heating_rooms_close_the_first_to_finish_and_park_the_last():
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    bedroom = zone(19.1, opened=True)
    kitchen = zone(19.2, "kitchen", opened=True)
    assert tick(scheduler, 0, bedroom, kitchen).valves == {"bed", "kitchen"}
    tick(scheduler, 30, bedroom, kitchen, on=True)

    finished_bedroom = zone(20.6, opened=True)
    continuing = tick(scheduler, 60, finished_bedroom, kitchen, on=True)
    assert continuing.valves == {"kitchen"} and continuing.call_for_heat
    assert continuing.parked_valve is None

    last = tick(scheduler, 90, zone(20.6), zone(20.6, "kitchen", opened=True), on=True)
    assert not last.valves and not last.call_for_heat
    assert last.parked_valve == "kitchen"


@pytest.mark.parametrize("shared", [False, True], ids=["pulse-room", "native-room"])
def test_another_heat_call_releases_idle_valve_even_while_it_reports_fully_open(shared):
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    cold = zone(19.2, opened=True)
    warm = zone(20.6, opened=True)
    tick(scheduler, 0, cold)
    tick(scheduler, 30, cold, on=True)
    assert tick(scheduler, 60, warm, on=True).parked_valve == "bed"

    rooms = [warm] if shared else [warm, zone(18, "kitchen")]
    transfer = scheduler.update(90, rooms, shared_heat_call=shared)
    assert transfer.parked_valve is None
    assert transfer.valves == (set() if shared else {"kitchen"})
    assert not transfer.call_for_heat and transfer.flow_temperature == 0
    if not shared:
        confirmed = tick(scheduler, 120, zone(20.6), zone(18, "kitchen", opened=True))
        assert confirmed.valves == {"kitchen"} and confirmed.flow_temperature == 75


def test_a_satisfied_room_at_startup_or_after_removal_is_never_parked_from_feedback_alone():
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    warm = zone(20.6, opened=True)
    assert tick(scheduler, 0, warm).parked_valve is None
    cold = zone(19.2, opened=True)
    tick(scheduler, 60, cold)
    tick(scheduler, 90, cold, on=True)
    assert tick(scheduler, 120, warm, on=True).parked_valve == "bed"
    assert tick(scheduler, 150).parked_valve is None
    assert tick(scheduler, 180, warm).parked_valve is None


def test_idle_valve_that_reports_closed_is_not_reopened_to_keep_it_parked():
    scheduler = PulseScheduler(50, 75)
    cold = zone(18, opened=True)
    tick(scheduler, 0, cold)
    tick(scheduler, 30, cold, on=True)
    assert tick(scheduler, 60, zone(21, opened=True), on=True).parked_valve == "bed"
    closed = tick(scheduler, 90, zone(21))
    assert closed.parked_valve is None and not closed.valves and not closed.call_for_heat


def test_simultaneous_cutoffs_leave_only_one_previously_heated_radiator_open():
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    cold = [zone(19.2, key, opened=True) for key in ("bed", "kitchen")]
    tick(scheduler, 0, *cold)
    tick(scheduler, 30, *cold, on=True)
    warm = [zone(20.6, key, opened=True) for key in ("bed", "kitchen")]
    together = tick(scheduler, 60, *warm, on=True)
    assert together.parked_valve in {"bed", "kitchen"}
    assert not together.valves and not together.call_for_heat and together.flow_temperature == 0
    assert tick(scheduler, 90, *warm).parked_valve == together.parked_valve
    assert tick(scheduler, 400, *warm).parked_valve == together.parked_valve


@pytest.mark.parametrize(("opened", "on"), [(True, False), (False, True)])
def test_cutoff_cannot_park_an_unheated_or_unconfirmed_room(opened, on):
    scheduler = PulseScheduler(50, 75, overshoot=0.5, undershoot=0.5)
    cold = zone(19.2, opened=True)
    tick(scheduler, 0, cold)
    tick(scheduler, 30, cold, on=on)
    cutoff = tick(scheduler, 60, zone(20.6, opened=opened), on=on)
    assert cutoff.parked_valve is None
    assert not cutoff.valves and not cutoff.call_for_heat
