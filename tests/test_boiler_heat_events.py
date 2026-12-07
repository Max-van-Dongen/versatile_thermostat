"""Verify room reports arriving while an active boiler flow command is in flight."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.const import UnitOfTemperature
from homeassistant.util import dt as dt_util

from custom_components.versatile_thermostat.boiler_capacity_settings import (
    MINIMUM_CAPACITY, OVERRIDE_WAIT, RADIATOR_RATING,
)

from .test_boiler_capacity_pair import evaluate
from .test_boiler_pulse_pair import commands, pulse_system
from .test_central_boiler_startup import MANAGER_MODULE


@pytest.mark.freeze_time("2026-12-07 02:00:00")
@pytest.mark.parametrize("pulse_system", [{MINIMUM_CAPACITY: 6500, OVERRIDE_WAIT: 30}], indirect=True)
async def test_running_bedroom_heat_survives_room_reports_until_cutoff(hass, pulse_system, freezer):
    manager, bedroom, kitchen, calls = pulse_system
    bedroom.target_temperature = 19.0
    bedroom.current_temperature = 18.6
    bedroom.entry_infos = {RADIATOR_RATING: 1800}
    kitchen.hvac_mode = "off"
    unit = {"unit_of_measurement": UnitOfTemperature.CELSIUS}

    def report_room(current):
        bedroom.current_temperature = current
        bedroom.last_temperature_measure = dt_util.utcnow()
        hass.states.async_set(bedroom.entity_id, bedroom.hvac_mode, {
            "temperature": bedroom.target_temperature,
            "current_temperature": current,
        })

    with patch(MANAGER_MODULE + ".async_call_later", return_value=lambda: None) as timer:
        report_room(18.6)
        await evaluate(hass, manager)
        assert bedroom.valve_open_percent == 100
        bedroom.boiler_pulse_valve_feedback = 1.0
        manager._nb_active_device_number_entity.native_value = 1
        freezer.tick(timedelta(minutes=29))
        hass.states.async_set("sensor.water", 32, unit)
        await evaluate(hass, manager)
        timer.assert_not_called()
        freezer.tick(timedelta(minutes=1))
        await evaluate(hass, manager)
        timer.assert_called_once()
        await timer.call_args.args[2](None)
        await hass.async_block_till_done()
        assert manager.is_on and commands(calls)[-1] == 75

        # A local control pass publishes a climate report before the in-flight
        # flow service returns. Its central listener queues behind the write.
        pending_report = None

        async def write_flow(call):
            nonlocal pending_report
            calls.append(call)
            if pending_report is not None and float(call.data["value"]) > 0:
                temperature, pending_report = pending_report, None
                report_room(temperature)

        hass.services.async_register("number", "set_value", write_flow)
        manager._listen_flow_inputs()
        try:
            for water, current in ((33, 18.5), (34, 18.6), (35, 18.8), (36, 19.6)):
                if current == 18.8:
                    bedroom.target_temperature = 19.3
                    report_room(bedroom.current_temperature)
                    await hass.async_block_till_done()
                calls.clear()
                pending_report = current
                freezer.tick(timedelta(seconds=61))
                hass.states.async_set("sensor.water", water, unit)
                await hass.async_block_till_done()
                assert pending_report is None
                if current < bedroom.target_temperature:
                    assert manager.is_on
                    assert set(commands(calls)) == {75}
                else:
                    assert not manager.is_on
                    assert commands(calls)[-1] == 0
                timer.assert_called_once()

            calls.clear()
            report_room(19.5)
            await hass.async_block_till_done()
            await manager._keep_alive_boiler(None)
            assert not manager.is_on and set(commands(calls)) == {0}
            timer.assert_called_once()
        finally:
            manager.stop_listening()
