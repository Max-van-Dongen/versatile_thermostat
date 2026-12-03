"""Hardware modes that override paired valve degree settings."""

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er


def paired_limits_overridden(hass, under) -> bool:
    """Check the linked TRV mode and Zigbee2MQTT native temperature controller."""
    climate_id = getattr(under, "climate_entity_id", None)
    if isinstance(climate_id, str):
        climate = hass.states.get(climate_id)
        if climate is None or climate.state in (STATE_OFF, STATE_UNKNOWN, STATE_UNAVAILABLE):
            return True

    registry = er.async_get(hass)
    opening = registry.async_get(under.entity_id)
    if opening is None or opening.platform != "mqtt" or not opening.device_id:
        return False
    # Z2M uses <device>_<object_id>_<base_topic> even after HA entity renames.
    device, marker, topic = opening.unique_id.partition("_valve_opening_degree_")
    if not (device and marker and topic):
        return False
    switch_id = registry.async_get_entity_id("switch", "mqtt", f"{device}_switch_smart_temperature_control_{topic}")
    switch = registry.async_get(switch_id) if switch_id else None
    return bool(switch and switch.device_id == opening.device_id and not switch.disabled_by
                and hass.states.is_state(switch_id, STATE_ON))
