"""Read the documented Chauffage entities as a consumer, without importing Chauffage."""

from datetime import datetime
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry

from custom_components.versatile_thermostat.base_thermostat import BaseThermostat
from custom_components.versatile_thermostat.chauffage_schedule import (
    schedule_entity_ids, schedule_hint, scheduled_off,
)

# The repeated clock hour when the Amsterdam clocks go back.
SLOT = "2026-10-25T02:10:00+01:00"
START = datetime.fromisoformat(SLOT).timestamp()


def entry(hass, state=ConfigEntryState.LOADED):
    provider = MockConfigEntry(domain="chauffage", state=state)
    provider.add_to_hass(hass)
    return provider


@pytest.fixture
def zone():
    return SimpleNamespace(entity_id="climate.bedroom", hvac_mode="heat",
                           target_temperature=17, min_temp=7, max_temp=30, temperature_unit="°C")


def register(hass, provider, zone, key):
    domain = "binary_sensor" if key == "override" else "sensor"
    return er.async_get(hass).async_get_or_create(
        domain, "chauffage", f"{provider.entry_id}_{zone.entity_id}_{key}",
        suggested_object_id=f"my_{key}", config_entry=provider,
    ).entity_id


def project(hass, upcoming, *, when=SLOT, **values):
    hass.states.async_set(upcoming, when, {"device_class": "timestamp", **values})


def live_schedule(hass, provider, zone):
    upcoming = register(hass, provider, zone, "next_change")
    override = register(hass, provider, zone, "override")
    hass.states.async_set(override, "off")
    return upcoming


async def test_lookup_and_live_registry_rename(hass, zone):
    assert schedule_hint(hass, zone, START - 5) is None
    provider = entry(hass)
    old = register(hass, provider, zone, "next_change")
    er.async_get(hass).async_update_entity(old, new_entity_id="sensor.mon_programme")
    other = register(hass, provider, SimpleNamespace(entity_id="climate.other"), "next_change")
    project(hass, other, hvac_mode="heat", temperature=12)
    project(hass, "sensor.mon_programme", hvac_mode="heat", preset_mode="comfort", temperature=20.5)
    assert schedule_hint(hass, zone, START - 2700) is None
    override = register(hass, provider, zone, "override")
    hass.states.async_set(override, "off")
    assert schedule_entity_ids(hass, zone.entity_id) == ("sensor.mon_programme", override)
    hint = schedule_hint(hass, zone, START - 2700)
    assert (hint.action, hint.target, hint.mode) == ("preheat", 20.5, "heat")
    assert (hint.starts_at, hint.sensor) == (START, "sensor.mon_programme")
    assert schedule_hint(hass, zone, START - 2700.1) is None
    assert schedule_hint(hass, zone, START) is None
    assert schedule_hint(hass, zone, START + 1) is None
    # Compare UTC instants across the backward DST transition.
    earlier = datetime.fromisoformat("2026-10-25T02:40:00+02:00").timestamp()
    assert schedule_hint(hass, zone, earlier) == hint


async def test_temperature_and_mode_setbacks(hass, zone):
    upcoming = live_schedule(hass, entry(hass), zone)
    for mode in ("heat", "off", "cool", "dry", "fan_only"):
        project(hass, upcoming, hvac_mode=mode, temperature=15 if mode == "heat" else None)
        assert schedule_hint(hass, zone, START - 1800.01) is None
        hint = schedule_hint(hass, zone, START - 1800)
        assert hint.action == "setback"
        assert hint.target == (15 if mode == "heat" else None)
    project(hass, upcoming, hvac_mode="heat_cool", target_temp_low=20, target_temp_high=25)
    assert schedule_hint(hass, zone, START - 5).target == 20
    project(hass, upcoming, hvac_mode="heat_cool", target_temp_low=24, target_temp_high=20)
    assert schedule_hint(hass, zone, START - 5) is None


@pytest.mark.parametrize("mode, target", [("heat", 15), ("off", None)])
async def test_calibration_setback_uses_live_heating_schedule(hass, zone, mode, target):
    """The algorithm hook sees the same setback as the planner, without a boiler tick."""
    zone.hass = hass
    check = BaseThermostat.has_scheduled_setback
    assert not check(zone, START - 10)
    provider = entry(hass)
    upcoming = live_schedule(hass, provider, zone)
    project(hass, upcoming, hvac_mode=mode, temperature=target)
    assert not check(zone, START - 1801)
    assert check(zone, START - 1800)
    assert check(zone, START - 1)
    assert not check(zone, START)

    zone.hvac_mode = "cool"
    assert not check(zone, START - 1)
    zone.hvac_mode = "heat"
    override = register(hass, provider, zone, "override")
    hass.states.async_set(override, "on")
    assert not check(zone, START - 1)
    hass.states.async_set(override, "off")
    assert check(zone, START - 1)
    project(hass, upcoming, hvac_mode="heat", temperature=20)
    assert not check(zone, START - 1)


async def test_invalid_or_unusable_targets(hass, zone):
    upcoming = live_schedule(hass, entry(hass), zone)
    for value in (True, "nan", float("inf"), "not a temperature", None, 17, 100):
        project(hass, upcoming, hvac_mode="heat", preset_mode="comfort", temperature=value)
        assert schedule_hint(hass, zone, START - 600) is None
    for mode in ("auto", None, "unknown"):
        project(hass, upcoming, hvac_mode=mode, temperature=20)
        assert schedule_hint(hass, zone, START - 600) is None
    for when in ("2026-10-25T02:10:00", "unknown", "unavailable"):
        project(hass, upcoming, when=when, hvac_mode="heat", temperature=20)
        assert schedule_hint(hass, zone, START - 600) is None
    project(hass, upcoming, hvac_mode="heat", temperature=20, restored=True)
    assert schedule_hint(hass, zone, START - 600) is None
    project(hass, upcoming, hvac_mode="heat", temperature=20)
    hass.config.units = US_CUSTOMARY_SYSTEM
    assert schedule_hint(hass, zone, START - 600) is None


async def test_manual_override_and_disabled_entities(hass, zone):
    provider = entry(hass)
    upcoming = register(hass, provider, zone, "next_change")
    override = register(hass, provider, zone, "override")
    project(hass, upcoming, hvac_mode="heat", temperature=20)
    for state in (None, "on", "unknown", "unavailable"):
        if state is not None:
            hass.states.async_set(override, state)
        assert schedule_hint(hass, zone, START - 600) is None
    hass.states.async_set(override, "off", {"restored": True})
    assert schedule_hint(hass, zone, START - 600) is None
    hass.states.async_set(override, "off")
    assert schedule_hint(hass, zone, START - 600).action == "preheat"
    for entity in (upcoming, override):
        er.async_get(hass).async_update_entity(entity, disabled_by=er.RegistryEntryDisabler.USER)
        assert schedule_hint(hass, zone, START - 600) is None
        er.async_get(hass).async_update_entity(entity, disabled_by=None)


async def test_unloaded_and_ambiguous_providers(hass, zone):
    first = entry(hass, ConfigEntryState.NOT_LOADED)
    sensor = register(hass, first, zone, "next_change")
    project(hass, sensor, hvac_mode="heat", temperature=20)
    assert not schedule_entity_ids(hass, zone.entity_id)
    second = live_schedule(hass, entry(hass), zone)
    project(hass, second, hvac_mode="heat", temperature=16)
    assert schedule_hint(hass, zone, START - 60).action == "setback"
    first.mock_state(hass, ConfigEntryState.LOADED)
    assert not schedule_entity_ids(hass, zone.entity_id)
    assert schedule_hint(hass, zone, START - 60) is None


async def test_off_slot_requires_its_own_planned_and_override_evidence(hass, zone):
    provider = entry(hass)
    upcoming = register(hass, provider, zone, "next_change")
    planned = register(hass, provider, zone, "schedule")
    project(hass, upcoming, hvac_mode="heat", temperature=19)
    zone.hvac_mode = "off"
    zone.target_temperature = 24  # The temperature remembered before switching off.
    hass.states.async_set(planned, "unknown", {"hvac_mode": "off", "preset_name": None})
    assert not scheduled_off(hass, zone)
    assert schedule_hint(hass, zone, START - 60) is None
    override = register(hass, provider, zone, "override")
    hass.states.async_set(override, "off")
    assert scheduled_off(hass, zone)
    assert schedule_hint(hass, zone, START - 60).action == "preheat"
    zone.hvac_mode = "heat"  # The early wake keeps its hint until the slot boundary.
    assert schedule_hint(hass, zone, START - 60).target == 19
    zone.hvac_mode = "off"
    for state, attrs in (
        ("comfort", {"hvac_mode": "off"}),
        ("unknown", {"hvac_mode": "off", "preset_name": "Comfort"}),
        ("unknown", {"hvac_mode": "off", "restored": True}),
        ("unknown", {"hvac_mode": "heat"}), ("unavailable", {"hvac_mode": "off"}),
    ):
        hass.states.async_set(planned, state, attrs)
        assert not scheduled_off(hass, zone)
        assert schedule_hint(hass, zone, START - 60) is None
    hass.states.async_set(planned, "unknown", {"hvac_mode": "off"})
    hass.states.async_set(override, "on")
    assert not scheduled_off(hass, zone)
    assert schedule_hint(hass, zone, START - 60) is None
