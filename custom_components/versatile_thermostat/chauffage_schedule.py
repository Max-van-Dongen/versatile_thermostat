"""Read the effective next slot published by Chauffage for a pulse-controlled room."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature
from homeassistant.helpers import entity_registry as er

from .boiler_flow import finite

PREHEAT_SECONDS = 45 * 60
SETBACK_SECONDS = 30 * 60
_DOMAIN = "chauffage"


@dataclass(frozen=True)
class ScheduleHint:
    """A future transition relevant to the pulse planner. Times are Unix seconds."""

    action: Literal["preheat", "setback"]
    target: float | None
    starts_at: float
    sensor: str
    mode: str


@dataclass(frozen=True)
class _Binding:
    upcoming: str
    override: str | None
    planned: str | None


def _binding(hass, climate_entity_id: str) -> _Binding | None:
    """Use Chauffage's registry keys, which survive renaming its sensor entities."""
    entries = hass.config_entries.async_entries(_DOMAIN, include_ignore=False, include_disabled=False)
    if not entries:
        return None
    registry = er.async_get(hass)
    binding = None
    for entry in entries:
        if entry.state != ConfigEntryState.LOADED:
            continue
        prefix = f"{entry.entry_id}_{climate_entity_id}_"
        upcoming = registry.async_get_entity_id("sensor", _DOMAIN, prefix + "next_change")
        if not upcoming:
            continue
        if binding:
            return None  # Two loaded schedules for the same climate would be ambiguous.
        binding = _Binding(
            upcoming,
            registry.async_get_entity_id("binary_sensor", _DOMAIN, prefix + "override"),
            registry.async_get_entity_id("sensor", _DOMAIN, prefix + "schedule"),
        )
    return binding


def schedule_entity_ids(hass, climate_entity_id: str) -> tuple[str, ...]:
    """Entities whose changes may alter this room's eligibility."""
    binding = _binding(hass, climate_entity_id)
    if binding is None:
        return ()
    return tuple(entity for entity in (binding.upcoming, binding.override, binding.planned) if entity)


def _live(hass, entity_id: str):
    entry = er.async_get(hass).async_get(entity_id)
    state = hass.states.get(entity_id)
    if (entry is None or entry.disabled_by is not None or state is None
            or state.state == STATE_UNAVAILABLE
            or state.attributes.get("restored") or state.attributes.get("assumed_state")):
        return None
    return state


def _override_inactive(hass, binding: _Binding) -> bool:
    # During a manual override Next change announces its end. Both entities
    # are published by Chauffage, but may come online at different times.
    override = _live(hass, binding.override) if binding.override else None
    return override is not None and override.state == STATE_OFF


def _planned_off(hass, binding: _Binding) -> bool:
    if not binding.planned:
        return False
    planned = _live(hass, binding.planned)
    # An Off slot has no preset, so its enum state is unknown. A named preset
    # can also report hvac_mode=off when it merely inherits a manual mode.
    return (
        planned is not None
        and planned.state == STATE_UNKNOWN
        and planned.attributes.get("hvac_mode") == STATE_OFF
        and planned.attributes.get("preset_name") is None
    )


def scheduled_off(hass, zone) -> bool:
    """Whether an unoverridden Chauffage Off slot owns the room's current mode."""
    binding = _binding(hass, zone.entity_id)
    return binding is not None and _override_inactive(hass, binding) and _planned_off(hass, binding)


def has_external_owner(hass, zone) -> bool:
    """A manual override or an applied replacement slot owns the climate mode."""
    binding = _binding(hass, zone.entity_id)
    if binding is None:
        return False
    override = _live(hass, binding.override) if binding.override else None
    if override is not None and override.state == "on":
        return True
    planned = _live(hass, binding.planned) if binding.planned else None
    return bool(planned and (planned.attributes.get("preset_name") or planned.attributes.get("hvac_mode")
                             in ("heat", "heat_cool", "cool", "dry", "fan_only", "auto")))


def _temperature(value):
    """JSON booleans are not temperatures."""
    return None if isinstance(value, bool) else finite(value)


def schedule_hint(hass, zone, now_wall: float) -> ScheduleHint | None:
    """Read an imminent, unambiguous change in heating target, in degrees Celsius."""
    binding = _binding(hass, zone.entity_id)
    if binding is None or not _override_inactive(hass, binding):
        return None
    state = _live(hass, binding.upcoming)
    if state is None:
        return None
    try:
        when = datetime.fromisoformat(state.state)
        if when.tzinfo is None:
            return None
        starts_at = when.timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    remaining = starts_at - now_wall
    if not 0 < remaining <= PREHEAT_SECONDS:
        return None

    mode = state.attributes.get("hvac_mode")
    if mode in ("off", "cool", "fan_only", "dry"):
        if remaining <= SETBACK_SECONDS:
            return ScheduleHint("setback", None, starts_at, binding.upcoming, mode)
        return None
    if mode not in ("heat", "heat_cool"):
        return None

    # These are climate service targets in HA's configured temperature unit.
    # The dynamic boiler pulse controller currently supports Celsius rooms.
    if (hass.config.units.temperature_unit != UnitOfTemperature.CELSIUS
            or getattr(zone, "temperature_unit", UnitOfTemperature.CELSIUS) != UnitOfTemperature.CELSIUS):
        return None
    target = _temperature(state.attributes.get("temperature"))
    if mode == "heat_cool":
        target = _temperature(state.attributes.get("target_temp_low"))
        high = _temperature(state.attributes.get("target_temp_high"))
        if target is None or high is None or high < target:
            return None
    if target is None:
        return None
    minimum = _temperature(getattr(zone, "min_temp", None))
    maximum = _temperature(getattr(zone, "max_temp", None))
    if (minimum is not None and target < minimum) or (maximum is not None and target > maximum):
        return None

    if mode == "heat" and _planned_off(hass, binding):
        # A climate can remember a target while off, including the upcoming
        # target itself. This is still a rise until the actual slot changes.
        return ScheduleHint("preheat", target, starts_at, binding.upcoming, mode)
    if getattr(zone, "hvac_mode", None) == STATE_OFF:
        return None
    current = _temperature(zone.target_temperature)
    if current is None:
        return None
    if target > current:
        return ScheduleHint("preheat", target, starts_at, binding.upcoming, mode)
    if target < current and remaining <= SETBACK_SECONDS:
        return ScheduleHint("setback", target, starts_at, binding.upcoming, mode)
    return None
