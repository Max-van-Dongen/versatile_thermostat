"""Verify the paired valve controller's actual number writes across a comfort cut."""

import time
from unittest.mock import PropertyMock, patch

from homeassistant.util import dt as dt_util

from .commons import MockNumber
from .test_boiler_flow_pair import SmartPI
from .test_overclimate_valve import _create_heating_valve_vtherm

from custom_components.vtherm_smartpi.handler import SmartPIHandler
from custom_components.vtherm_smartpi.smartpi.const import AB_MIN_SAMPLES_B


async def test_last_open_valve_does_not_move_at_local_cut_or_overrun_end(
    hass, fake_temp_sensor, fake_ext_temp_sensor
):
    fake_temp_sensor.set_native_value(18)
    fake_ext_temp_sensor.set_native_value(18)
    room, _, _ = await _create_heating_valve_vtherm(hass, 0.5, dt_util.utcnow())
    algo = room.prop_algorithm = SmartPI(hass, 5, 0, 0, "Office")
    algo.est.learn_ok_count_a = 2
    algo.est.b_meas_hist.extend([algo.est.b] * AB_MIN_SAMPLES_B)
    handler = room._algo_handler = SmartPIHandler(room)
    handler.on_scheduler_ready(room.cycle_scheduler)
    opening = "number.mock_opening_degree"
    closing = "number.mock_closing_degree"
    writes = []
    set_value = MockNumber.set_native_value

    def capture(number, value):
        if number.entity_id in (opening, closing):
            writes.append((number.entity_id, value))
        set_value(number, value)

    context = {
        "version": 1, "observed_at": time.monotonic(),
        "flow_temperature": 75, "reference_temperature": 75, "exponent": 1.3,
        "pulse_opening": 1.0, "pulse_valve_feedback": 0.0, "boiler_active": False,
    }

    async def tick():
        await room.async_control_heating()
        await hass.async_block_till_done()
        return hass.states.get(room.entity_id).attributes["hvac_action"]

    with (
        patch.object(MockNumber, "set_native_value", capture),
        patch.object(type(room), "boiler_flow_context", new_callable=PropertyMock, return_value=context),
        patch.object(type(room), "current_temperature", new_callable=PropertyMock, return_value=18) as current,
    ):
        await tick()
        assert writes == [(opening, 100), (closing, 0)]
        context.update(boiler_active=True, pulse_valve_feedback=1.0, pulse_last_open=True)
        assert await tick() == "heating"
        # A local control tick can see the warm sensor before central shutdown.
        current.return_value = room.target_temperature + 1
        await tick()
        assert algo.guards.guard_cut_active
        assert writes == [(opening, 100), (closing, 0)]
        context.update(boiler_active=False, pulse_last_open=False, pulse_parked=True, pulse_overrun=True)
        assert await tick() == "idle"
        context["pulse_overrun"] = False
        assert await tick() == "idle"
        assert writes == [(opening, 100), (closing, 0)]

        # Recall the same open valve and publish heating without moving it.
        current.return_value = 18
        context.update(boiler_active=True, pulse_parked=False, pulse_last_open=True)
        assert await tick() == "heating"
        assert writes == [(opening, 100), (closing, 0)]

        # A different room claims the circuit. The explicit release moves it once.
        context.update(pulse_last_open=False, pulse_opening=0.0)
        await tick()
        await tick()
        assert writes == [(opening, 100), (closing, 0), (opening, 0), (closing, 100)]
