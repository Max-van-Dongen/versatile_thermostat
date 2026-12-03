"""Verify the climate action published when an open valve provides passive circulation."""

import pytest
from homeassistant.components.climate import HVACAction
from pytest_homeassistant.common import MockConfigEntry

from custom_components.versatile_thermostat.boiler_flow import FLOW_ENABLED, PULSE_ENABLED
from custom_components.versatile_thermostat.boiler_pulse import PulseDecision
from custom_components.versatile_thermostat.const import (
    CONF_AC_MODE, CONF_AUTO_REGULATION_DTEMP, CONF_AUTO_REGULATION_MODE,
    CONF_AUTO_REGULATION_PERIOD_MIN, CONF_AUTO_REGULATION_VALVE, CONF_NAME,
    CONF_OPENING_DEGREE_LIST, CONF_PROP_FUNCTION, CONF_THERMOSTAT_CLIMATE,
    CONF_THERMOSTAT_TYPE, CONF_THERMOSTAT_VALVE, CONF_UNDERLYING_LIST,
    CONF_USED_BY_CENTRAL_BOILER, DOMAIN, PROPORTIONAL_FUNCTION_TPI,
    VThermHvacMode_COOL, VThermHvacMode_HEAT, VThermHvacMode_OFF,
)
from custom_components.versatile_thermostat.feature_boiler_flow import BoilerFlowManager
from custom_components.versatile_thermostat.vtherm_central_api import VersatileThermostatAPI

from .commons import create_thermostat, wait_for_local_condition
from .const import (
    MOCK_DEFAULT_CENTRAL_CONFIG, MOCK_DEFAULT_FEATURE_CONFIG, MOCK_TH_OVER_CLIMATE_MAIN_CONFIG,
    MOCK_TH_OVER_CLIMATE_CENTRAL_MAIN_CONFIG, MOCK_TH_OVER_SWITCH_TPI_CONFIG,
)


@pytest.mark.parametrize("thermostat_type", [CONF_THERMOSTAT_VALVE, CONF_THERMOSTAT_CLIMATE])
async def test_open_radiator_publishes_changes_between_heating_and_circulation(
    hass, thermostat_type, fake_temp_sensor, fake_ext_temp_sensor, fake_underlying_valve,
    fake_opening_degree, fake_underlying_climate, monkeypatch,
):
    direct = thermostat_type == CONF_THERMOSTAT_VALVE
    degree = fake_underlying_valve if direct else fake_opening_degree
    entry = MockConfigEntry(
        domain=DOMAIN, title="Radiator", unique_id="radiator", version=2, minor_version=2,
        data={
            **MOCK_DEFAULT_CENTRAL_CONFIG, **MOCK_DEFAULT_FEATURE_CONFIG,
            **MOCK_TH_OVER_CLIMATE_MAIN_CONFIG, **MOCK_TH_OVER_CLIMATE_CENTRAL_MAIN_CONFIG,
            **MOCK_TH_OVER_SWITCH_TPI_CONFIG,
            CONF_NAME: "Radiator", CONF_THERMOSTAT_TYPE: thermostat_type,
            CONF_UNDERLYING_LIST: [degree.entity_id if direct else fake_underlying_climate.entity_id],
            CONF_PROP_FUNCTION: PROPORTIONAL_FUNCTION_TPI, CONF_USED_BY_CENTRAL_BOILER: True,
            CONF_AUTO_REGULATION_DTEMP: 0, CONF_AUTO_REGULATION_PERIOD_MIN: 0, CONF_AC_MODE: direct,
            **({} if direct else {
                CONF_AUTO_REGULATION_MODE: CONF_AUTO_REGULATION_VALVE, CONF_OPENING_DEGREE_LIST: [degree.entity_id],
            }),
        },
    )
    fake_underlying_climate.set_current_temperature(15)
    room = await create_thermostat(hass, entry, "climate.radiator")
    key = room.entity_id
    await room.async_set_hvac_mode(VThermHvacMode_HEAT)
    await room.async_set_temperature(temperature=26)
    await hass.async_block_till_done()
    await wait_for_local_condition(lambda: degree.native_value == 100)
    # A change in the radiator's role must reach History even between normal publications.
    monkeypatch.setattr(room._algo_handler, "should_publish_intermediate", lambda: False)

    flow = BoilerFlowManager(hass, {FLOW_ENABLED: True, PULSE_ENABLED: True})
    manager = VersatileThermostatAPI.get_vtherm_api(hass).central_boiler_manager
    monkeypatch.setattr(manager, "_boiler_flow", flow)
    pulse = flow.pulse
    active = PulseDecision("heating", frozenset({key}), True, 75, "valve_open")
    parked = PulseDecision("coast", frozenset(), False, 0, "room_comfort", parked_valve=key)
    overrun = PulseDecision("coast", frozenset(), False, 0, "room_comfort")

    for decision, overrun_room, expected in (
        (active, None, HVACAction.HEATING), (overrun, key, HVACAction.IDLE),
        (parked, None, HVACAction.IDLE), (active, None, HVACAction.HEATING),
        (parked, None, HVACAction.IDLE),
    ):
        pulse.decision = decision
        pulse._overrun_valve = overrun_room
        pulse._set_openings([room], {key: 1.0})
        await hass.async_block_till_done()
        state = hass.states.get(key)
        assert state.state == "heat"
        assert state.attributes["hvac_action"] == expected
        assert state.attributes["valve_open_percent"] == 100
        assert state.attributes["specific_states"]["is_device_active"] is True
        assert degree.native_value == 100

    await room.service_set_hvac_mode_sleep()
    await hass.async_block_till_done()
    assert room.is_sleeping
    assert hass.states.get(key).attributes["hvac_action"] == HVACAction.OFF
    assert degree.native_value == 100
    await room.async_set_hvac_mode(VThermHvacMode_OFF)
    await hass.async_block_till_done()
    assert hass.states.get(key).attributes["hvac_action"] == HVACAction.OFF

    if direct:
        await room.async_set_hvac_mode(VThermHvacMode_COOL)
        await room.async_set_temperature(temperature=15)
        await hass.async_block_till_done()
        assert hass.states.get(key).attributes["hvac_action"] == HVACAction.COOLING
        await room.async_set_temperature(temperature=28)
        await hass.async_block_till_done()
        assert hass.states.get(key).attributes["hvac_action"] == HVACAction.IDLE
    room.remove_thermostat()
