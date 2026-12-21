"""Verify schedule-sourced helper eligibility against real SmartPI valve permissions."""

import time

import pytest

from custom_components.versatile_thermostat.boiler_capacity_settings import (
    HELPER_ALLOWANCE, HELPER_ENABLED, HELPER_MAX_TEMP, RADIATOR_RATING,
)
from custom_components.versatile_thermostat.boiler_flow import FlowSettings
from custom_components.versatile_thermostat.boiler_pulse import PulseScheduler, PulseZone
from custom_components.versatile_thermostat.feature_boiler_capacity import BoilerCapacityControl

from .test_boiler_pulse_pair import ReportedValveRoom


@pytest.fixture
def scheduled_rooms(hass):
    settings = FlowSettings(maximum=75, reference=75, minimum_capacity_w=7000)
    capacity = BoilerCapacityControl(settings)
    scheduler = PulseScheduler(settings.minimum, settings.maximum)
    office = ReportedValveRoom(hass, None, "office", 19.7, 0.1)
    kitchen = ReportedValveRoom(hass, None, "kitchen", 17, 0)
    living = ReportedValveRoom(hass, None, "living", 17.5, 0)
    office.target_temperature = 20
    kitchen.target_temperature = living.target_temperature = 17
    office.entry_infos = {RADIATOR_RATING: 2500}
    kitchen.entry_infos = {RADIATOR_RATING: 5500, HELPER_ENABLED: True, HELPER_ALLOWANCE: 1}
    living.entry_infos = {RADIATOR_RATING: 4800}
    zones = [office, kitchen, living]
    for zone in zones:
        zone.valve_open_percent = 100
        zone.boiler_pulse_valve_feedback = 1.0

    def plan(now, future=None, setback=()):
        inputs = [PulseZone(zone.entity_id, zone.current_temperature,
                            zone.target_temperature if zone.hvac_mode == "heat" else zone.current_temperature,
                            0.1, True, passive_only=zone.hvac_mode == "off", setback=zone.entity_id in setback)
                  for zone in zones]
        decision = scheduler.update(now, inputs)
        return capacity.plan(now, time.time(), zones, inputs, decision, set(),
                             scheduler, True, scheduled_targets=future)

    return capacity, zones, plan


def test_scheduled_room_competes_as_helper_and_is_checked_again_before_ignition(scheduled_rooms):
    capacity, zones, plan = scheduled_rooms
    office, kitchen, living = zones
    future = {living.entity_id: 19}
    active = plan(0, future)
    assert active.callers == {office.entity_id}
    assert active.helpers == {living.entity_id}
    assert active.helper_ceiling_c[living.entity_id] == 19
    assert capacity.rooms[living.entity_id].target == living.target_temperature == 17
    assert capacity.permits(zones, schedule_ok=lambda _: True)
    for blocked in (office, living):
        assert not capacity.permits(zones, schedule_ok=lambda zone: zone is not blocked)

    # Losing the primary caller cannot promote the upcoming step to its own call.
    office.current_temperature = 21
    idle = plan(30, future)
    assert not idle.callers and not idle.helpers and not capacity.permits(zones)


def test_fixed_limit_requires_an_enabled_helper_and_clears_independently(scheduled_rooms):
    _, zones, plan = scheduled_rooms
    _, kitchen, living = zones
    kitchen.current_temperature = living.current_temperature = 19
    living.entry_infos.update({HELPER_ENABLED: False, HELPER_MAX_TEMP: 20})
    assert not plan(0).helpers
    living.entry_infos[HELPER_ENABLED] = True
    assert plan(10).helpers == {living.entity_id}
    del living.entry_infos[HELPER_MAX_TEMP]
    restored = plan(20)
    assert not restored.helpers
    assert restored.helper_ceiling_c[living.entity_id] == 18


def test_setback_excludes_configured_and_scheduled_helpers(scheduled_rooms):
    capacity, zones, plan = scheduled_rooms
    office, kitchen, living = zones
    living.entry_infos.update({HELPER_ENABLED: True, HELPER_ALLOWANCE: 1, HELPER_MAX_TEMP: 20})
    living.current_temperature = 17.95
    assert plan(0, {living.entity_id: 19}).helpers == {living.entity_id}
    blocked = plan(10, {living.entity_id: 19}, setback={living.entity_id, kitchen.entity_id})
    assert blocked.callers == {office.entity_id} and not blocked.helpers
    assert not blocked.helper_ceiling_c and not capacity.permits(zones)


@pytest.mark.parametrize("settings", [{HELPER_ALLOWANCE: 3}, {HELPER_ALLOWANCE: 1, HELPER_MAX_TEMP: 20}])
def test_scheduled_ceiling_accounts_for_residual_heat_before_requesting_a_helper(scheduled_rooms, settings):
    _, zones, plan = scheduled_rooms
    _, kitchen, living = zones
    living.entry_infos.update({HELPER_ENABLED: True, **settings})
    living.current_temperature = 17.95
    limited = plan(0, {living.entity_id: 18})
    assert limited.helper_ceiling_c[living.entity_id] == 18
    assert limited.helpers == {kitchen.entity_id}
    kitchen.current_temperature = 19
    restored = plan(15)
    assert restored.helper_ceiling_c[living.entity_id] == 20
    assert restored.helpers == {living.entity_id}


@pytest.mark.parametrize("retained_target", [None, 21])
def test_off_room_with_schedule_can_be_planned_but_cannot_supply_capacity_before_wake(scheduled_rooms, retained_target):
    capacity, zones, plan = scheduled_rooms
    office, kitchen, living = zones
    kitchen.current_temperature = 18
    living.hvac_mode = "off"
    living.entry_infos.update({HELPER_ENABLED: True, HELPER_MAX_TEMP: 20})
    living.target_temperature = retained_target
    future = {living.entity_id: 19}
    assert not plan(0).helpers
    opening = plan(10, future)
    assert opening.helpers == {living.entity_id} and opening.helper_ceiling_c[living.entity_id] == 19
    assert not opening.permits(opening.confirmed) and not capacity.permits(zones)
    living.hvac_mode = "heat"
    living.target_temperature = 17
    ready = plan(20, future)
    assert ready.permits(ready.confirmed) and capacity.permits(zones)
