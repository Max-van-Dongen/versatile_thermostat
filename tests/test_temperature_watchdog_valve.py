"""Exercise the temperature watchdog through real direct-valve control."""

from datetime import timedelta
from unittest.mock import patch

import pytest

from homeassistant.components.climate import HVACAction, HVACMode
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed_exact

from custom_components.versatile_thermostat.const import (
    CONF_PROP_FUNCTION,
    CONF_SAFETY_DELAY_MIN,
)
from custom_components.versatile_thermostat.thermostat_climate_valve import (
    ThermostatOverClimateValve,
)
from custom_components.versatile_thermostat.vtherm_central_api import VersatileThermostatAPI
from custom_components.versatile_thermostat.vtherm_hvac_mode import (
    VThermHvacMode_HEAT,
    VThermHvacMode_OFF,
)

from .commons import (
    create_and_register_mock_climate,
    create_and_register_mock_number,
    create_thermostat,
)
from .test_inhibition import (
    CLIMATE,
    CLOSING,
    OPENING,
    PRESETS,
    climate_valve_entry,
    spy_services,
)


pytestmark = pytest.mark.freeze_time("2026-03-01 12:00:00+00:00")


async def _advance(hass, freezer, seconds):
    """Run actual HA deadlines while the configured room sensor stays silent."""
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()


@pytest.mark.parametrize("algorithm", ["tpi", "smartpi"])
async def test_temperature_timeout_closes_direct_valve_and_blocks_forced_reopening(
    hass, freezer, fake_temp_sensor, fake_ext_temp_sensor, algorithm,
):
    """Stop the TRV, close both degree controls and reject later calibration heat.

    The optional SmartPI case uses the real adjacent plugin when installed; the
    ordinary TPI case remains available in standalone VTherm test environments.
    """
    if algorithm == "smartpi":
        factory_module = pytest.importorskip("custom_components.vtherm_smartpi.factory")
        VersatileThermostatAPI.get_vtherm_api(hass).register_prop_algorithm(
            factory_module.SmartPIHandlerFactory(),
        )

    # These mock sensors otherwise poll and publish valid unchanged reports.
    # Silence must be real at the configured sensor, not just a stable value.
    fake_temp_sensor._attr_should_poll = False
    fake_ext_temp_sensor._attr_should_poll = False
    fake_temp_sensor.set_native_value(18)
    fake_ext_temp_sensor.set_native_value(10)
    trv = await create_and_register_mock_climate(hass, "mock_climate", "MockClimateName", {})
    trv.set_current_temperature(18)
    await create_and_register_mock_number(
        hass, "mock_opening_degree", "MockOpeningDegree", value=0, min=0, max=100,
    )
    await create_and_register_mock_number(
        hass, "mock_closing_degree", "MockClosingDegree", value=100, min=0, max=100,
    )
    entry = climate_valve_entry(**{
        CONF_PROP_FUNCTION: algorithm,
        # Keep the legacy safety delay longer than the watchdog timeout.
        CONF_SAFETY_DELAY_MIN: 60,
    })
    thermostat = await create_thermostat(
        hass, entry, "climate.theoverclimatevalvemockname", temps=PRESETS,
    )
    try:
        assert isinstance(thermostat, ThermostatOverClimateValve)
        await thermostat.async_set_temperature(temperature=22)
        await thermostat.async_set_hvac_mode(VThermHvacMode_HEAT)
        await hass.async_block_till_done()
        assert thermostat.is_ready
        assert thermostat.hvac_action == HVACAction.HEATING
        assert hass.states.get(CLIMATE).state == HVACMode.HEAT
        assert float(hass.states.get(OPENING).state) > 0
        assert thermostat.device_actives == [OPENING]

        with patch("homeassistant.components.persistent_notification.async_create") as notify:
            await _advance(hass, freezer, 35 * 60 - 1)
            assert not thermostat.is_temperature_sensor_stale
            assert float(hass.states.get(OPENING).state) > 0
            await _advance(hass, freezer, 1)

            assert thermostat.is_temperature_sensor_stale
            assert thermostat.requested_state.hvac_mode == VThermHvacMode_OFF
            assert thermostat.hvac_mode == HVACMode.OFF
            assert hass.states.get(CLIMATE).state == HVACMode.OFF
            assert float(hass.states.get(OPENING).state) == 0
            assert float(hass.states.get(CLOSING).state) == 100
            # This is the real per-room input consumed by central demand counting.
            assert thermostat.device_actives == []
            assert thermostat.nb_device_actives == 0
            notify.assert_called_once()

            with spy_services([CLIMATE, OPENING, CLOSING]) as spy:
                # Exercise a new heat request and a forced control pass while
                # stale, then the real SmartPI calibration service if present.
                await thermostat.async_set_hvac_mode(VThermHvacMode_HEAT)
                await thermostat.async_control_heating(force=True)
                if algorithm == "smartpi":
                    await thermostat._algo_handler.service_force_smartpi_calibration()
                await hass.async_block_till_done()
                await _advance(hass, freezer, 301)

            assert thermostat.is_temperature_sensor_stale
            assert thermostat.hvac_mode == HVACMode.OFF
            assert hass.states.get(CLIMATE).state == HVACMode.OFF
            assert float(hass.states.get(OPENING).state) == 0
            assert float(hass.states.get(CLOSING).state) == 100
            assert thermostat.device_actives == []
            assert not any(
                (entity_id == CLIMATE and service == "set_hvac_mode"
                 and data.get("hvac_mode") == HVACMode.HEAT)
                or (entity_id == OPENING and service == "set_value"
                    and float(data["value"]) > 0)
                for _domain, service, entity_id, data in spy.calls
            )
            notify.assert_called_once()
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
