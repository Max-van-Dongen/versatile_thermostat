"""Verify when paired valve settings can be overridden by native TRV control."""

from types import SimpleNamespace

import pytest
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.versatile_thermostat.valve_limit_status import paired_limits_overridden


@pytest.mark.parametrize("mode,overridden", [
    ("heat", False), ("auto", False), ("off", True), ("unknown", True), ("unavailable", True),
])
async def test_linked_hardware_climate(hass, mode, overridden):
    under = SimpleNamespace(entity_id="number.opening", climate_entity_id="climate.trv")
    hass.states.async_set(under.climate_entity_id, mode)
    assert paired_limits_overridden(hass, under) is overridden


async def test_native_smart_control_follows_renamed_device_entities(hass):
    entry = MockConfigEntry(domain="mqtt")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    own = devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers={("mqtt", "trv")})
    other = devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers={("mqtt", "other")})
    opening = registry.async_get_or_create(
        "number", "mqtt", "0x123_valve_opening_degree_z2m/base_topic", config_entry=entry, device_id=own.id,
    )
    opening = registry.async_update_entity(opening.entity_id, new_entity_id="number.my_opening")
    under = SimpleNamespace(entity_id=opening.entity_id)
    assert not paired_limits_overridden(hass, under)

    switch = registry.async_get_or_create(
        "switch", "mqtt", "0x123_switch_smart_temperature_control_z2m/base_topic",
        config_entry=entry, device_id=other.id,
    )
    switch = registry.async_update_entity(switch.entity_id, new_entity_id="switch.my_pid")
    hass.states.async_set(switch.entity_id, "on")
    assert not paired_limits_overridden(hass, under)
    registry.async_update_entity(switch.entity_id, device_id=own.id)
    assert paired_limits_overridden(hass, under)
    for mode in ("unknown", "unavailable", "off"):
        hass.states.async_set(switch.entity_id, mode)
        assert not paired_limits_overridden(hass, under)
