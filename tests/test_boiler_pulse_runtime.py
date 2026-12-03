"""Check the sensor and valve reports used by central pulse control."""

from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.versatile_thermostat.boiler_flow import (
    FLOW_ENABLED, FLOW_ENTITY, FLOW_SENSOR, PULSE_ENABLED, PULSE_GAS_RATE,
)
from custom_components.versatile_thermostat.feature_boiler_flow import BoilerFlowManager
from custom_components.versatile_thermostat.open_window_algorithm import WindowOpenDetectionAlgorithm
from custom_components.versatile_thermostat.valve_command import ValveCommandMixin

PULSE_MODULE = "custom_components.versatile_thermostat.feature_boiler_pulse"
VALVE_MODULE = "custom_components.versatile_thermostat.valve_command"


@pytest.mark.parametrize(("rate", "unit", "state_class", "age", "assumed", "expected"), [
    ("0", "m³/h", "measurement", 3, False, False),
    ("0.005", "m³/h", "measurement", 89, False, True),
    ("1", "L/min", None, 0, False, True),
    ("1", "L/min", None, 91, False, None),
    ("1", "m³", "total_increasing", 0, False, None),
    ("1", "m³/h", "total", 0, False, None),
    ("1", "m³/h", "measurement", 0, True, None),
    ("unavailable", "L/min", None, 0, False, None),
    ("nan", "L/min", None, 0, False, None),
    ("-1", "L/min", None, 0, False, None),
])
async def test_burner_accepts_only_recent_ch_gas_rate(hass, rate, unit, state_class, age, assumed, expected):
    flow = BoilerFlowManager(hass, {FLOW_ENABLED: True, PULSE_ENABLED: True, PULSE_GAS_RATE: "sensor.ch_rate"})
    hass.states.async_set("sensor.ch_rate", rate, {
        "unit_of_measurement": unit, "state_class": state_class, "assumed_state": assumed,
    })
    reported = hass.states.get("sensor.ch_rate").last_reported.timestamp()
    with patch(PULSE_MODULE + ".time.time", return_value=reported + age):
        assert flow.pulse._burner() is expected


async def test_full_open_credit_uses_all_reported_degrees_and_caps(hass):
    class Zone(ValveCommandMixin):
        pass

    first = SimpleNamespace(entity_id="number.radiator", closing_degree_entity_id="number.closing",
                            is_initialized=True, max_opening_degree=100)
    second = SimpleNamespace(entity_id="number.radiator2", is_initialized=True, max_opening_degree=None)
    zone = Zone()
    zone.hass = hass
    zone.activable_underlying_entities = [first, second]
    attrs = {"min": 0, "max": 100}
    hass.states.async_set(first.entity_id, 100, attrs)
    hass.states.async_set(first.closing_degree_entity_id, 0, attrs)
    hass.states.async_set(second.entity_id, 64, {**attrs, "max": 128})
    assert zone.boiler_pulse_valve_feedback == 0.5
    hass.states.async_set(second.entity_id, 128, {**attrs, "max": 128})
    assert zone.boiler_pulse_valve_feedback == 1.0
    hass.states.async_set(first.closing_degree_entity_id, 15, attrs)
    assert zone.boiler_pulse_valve_feedback == 0.85
    first.max_opening_degree = 90
    assert zone.boiler_pulse_valve_feedback is None
    assert zone.boiler_pulse_has_reported_load is True
    first.max_opening_degree = 100
    hass.states.async_set(first.entity_id, 100, {**attrs, "assumed_state": True})
    assert zone.boiler_pulse_valve_feedback is None
    hass.states.async_set(second.entity_id, 0, {**attrs, "max": 128})
    assert zone.boiler_pulse_has_reported_load is False


@pytest.mark.freeze_time("2026-11-29 23:00:00")
async def test_parked_recall_reasserts_only_stale_unpaired_position(hass, freezer):
    class Zone(ValveCommandMixin):
        is_ready = True
        hvac_mode = "heat"
        valve_open_percent = 100
        prop_algorithm = SimpleNamespace(pulse_opening=1.0)
        boiler_flow_context = {"pulse_opening": 1.0, "pulse_parked": True}

    room = Zone()
    room.hass = hass
    paired, single = room.activable_underlying_entities = [
        SimpleNamespace(entity_id=f"number.{name}", max_opening_degree=100,
                        is_initialized=True, send_percent_open=AsyncMock()) for name in ("paired", "single")
    ]
    paired.closing_degree_entity_id = "number.paired_closing"
    attributes = {"min": 0, "max": 100}
    hass.states.async_set(paired.entity_id, 100, attributes)
    hass.states.async_set(paired.closing_degree_entity_id, 0, attributes)
    hass.states.async_set(single.entity_id, 100, attributes)
    freezer.tick(timedelta(hours=1))
    # A quiet unpaired radiator still needs its own fresh confirmation.
    assert room.boiler_pulse_valve_feedback is None
    assert room.boiler_pulse_valves_report_full_open
    await room.async_reconfirm_boiler_pulse_opening()
    single.send_percent_open.assert_not_awaited()

    room.boiler_flow_context["pulse_parked"] = False
    await room.async_reconfirm_boiler_pulse_opening()
    single.send_percent_open.assert_awaited_once_with()
    paired.send_percent_open.assert_not_awaited()
    assert room.boiler_pulse_valve_feedback is None
    hass.states.async_set(single.entity_id, 100, attributes)
    assert room.boiler_pulse_valve_feedback == 1.0


@pytest.mark.freeze_time("2026-12-03 20:36:14")
@pytest.mark.parametrize(("side", "value", "extra"), [
    ("opening", 1, {}), ("opening", 3, {}), ("closing", 99, {}), ("closing", 100, {}),
    ("opening", 101, {}), ("opening", 3, {"max": 3}), ("closing", 0, {"max": 0}),
    ("opening", "unavailable", {}), ("closing", "unknown", {}),
    ("closing", 0, {"assumed_state": True}), ("opening", 100, {"restored": True}),
    ("closing", None, {}), ("opening", "future report", {}),
])
async def test_changed_or_missing_endpoint_revokes_full_open(hass, freezer, side, value, extra):
    room = ValveCommandMixin()
    room.hass = hass
    room.activable_underlying_entities = [
        SimpleNamespace(entity_id="number.opening", closing_degree_entity_id="number.closing",
                        is_initialized=True, max_opening_degree=100),
    ]
    attrs = {"min": 0, "max": 100}
    hass.states.async_set("number.opening", 100, attrs)
    hass.states.async_set("number.closing", 0, attrs)
    freezer.tick(timedelta(hours=1))
    assert room.boiler_pulse_valve_feedback == 1.0
    if value == "future report":
        hass.states.async_set("number." + side, 100, attrs)
        freezer.tick(timedelta(seconds=-10))
    elif value is None:
        hass.states.async_remove("number." + side)
    else:
        hass.states.async_set("number." + side, value, {**attrs, **extra})
    assert room.boiler_pulse_valve_feedback != 1.0


@pytest.mark.parametrize(("other_opening", "closing", "cap", "extra", "closed"), [
    (0, 100, 100, {}, True),
    (10, 100, 100, {}, False),
    (0, 99, 100, {}, False),
    (0, 0, 100, {}, False),
    (0, 100, 90, {}, False),
    ("unavailable", 100, 100, {}, False),
    (0, 100, 100, {"assumed_state": True}, False),
    (0, 100, 100, {"restored": True}, False),
])
async def test_idle_evidence_requires_every_reported_endpoint(hass, other_opening, closing, cap, extra, closed):
    class Zone(ValveCommandMixin):
        pass

    zone = Zone()
    zone.hass = hass
    zone.activable_underlying_entities = [
        SimpleNamespace(entity_id="number.first", closing_degree_entity_id="number.first_close",
                        is_initialized=True, max_opening_degree=cap),
        SimpleNamespace(entity_id="number.second", is_initialized=True, max_opening_degree=None),
    ]
    for name, value in [("number.first", 0), ("number.first_close", closing), ("number.second", other_opening)]:
        hass.states.async_set(name, value, {"min": 0, "max": 100, **extra})
    with patch(VALVE_MODULE + ".time", wraps=time) as clock:
        clock.time.return_value = time.time() + 3600
        assert zone.boiler_pulse_valve_feedback is None
        assert zone.boiler_pulse_valves_report_closed is closed


async def test_paired_full_open_limits_permit_start_and_continuous_heat_across_expiry(hass):
    flow = BoilerFlowManager(hass, {FLOW_ENABLED: True, PULSE_ENABLED: True, FLOW_SENSOR: "sensor.supply"})
    hass.states.async_set("sensor.supply", 34, {"unit_of_measurement": "°C"})

    class Zone(ValveCommandMixin):
        is_ready = True
        is_used_by_central_boiler = True
        is_device_active = False
        hvac_mode = "heat"
        entity_id = "climate.test"
        current_temperature = 19.8
        target_temperature = 20
        valve_open_percent = 0

        async def async_control_heating(self, force=False):
            self.valve_open_percent = round(100 * flow.context_for(self)["pulse_opening"])

    room = Zone()
    room.hass = hass
    room.prop_algorithm = SimpleNamespace(boiler_pulse_protocol=1, boiler_heat_request=lambda _: {"demand": 0.05, "pulse_eligible": True})
    room.last_temperature_measure = datetime.now(timezone.utc)
    room.activable_underlying_entities = [
        SimpleNamespace(entity_id="number.trv_open", closing_degree_entity_id="number.trv_close",
                        is_initialized=True, max_opening_degree=100),
    ]
    hass.data["climate"] = SimpleNamespace(entities=[room])
    degree_range = {"min": 0, "max": 100}
    hass.states.async_set("number.trv_open", 0, degree_range)
    hass.states.async_set("number.trv_close", 100, degree_range)
    with patch(VALVE_MODULE + ".time", wraps=time) as clock:
        clock.time.return_value = time.time() + 3600
        assert not flow.plan_pulse(True, False)
        assert flow.pulse.decision.phase == "opening"
        public = flow.diagnostics["pulse"]
        assert public["overshoot"] == flow.settings.pulse_overshoot
        assert public["undershoot"] == flow.settings.pulse_undershoot
        assert public["room_decisions"][room.entity_id]["reason"] == "lower_limit"
        assert public["requested_valves"] == [room.entity_id]
        await hass.async_block_till_done()
        assert room.valve_open_percent == 100
        assert not flow.pulse_permits_heat()
    hass.states.async_set("number.trv_open", 100, degree_range)
    hass.states.async_set("number.trv_close", 0, degree_range)
    reported = hass.states.get("number.trv_close").last_reported.timestamp()
    with patch(VALVE_MODULE + ".time", wraps=time) as clock:
        clock.time.return_value = reported + 1799
        assert flow.plan_pulse(True, False)
        assert flow.pulse_permits_heat()
        clock.time.return_value = reported + 1801
        assert flow.plan_pulse(True, True)
        assert flow.pulse_permits_heat()
        clock.time.return_value = reported + 7200
        assert flow.plan_pulse(True, False)
        hass.states.async_set("number.trv_close", 97, degree_range)
        assert not flow.pulse_permits_heat()
        assert not flow.plan_pulse(True, True)
    await hass.async_block_till_done()


def test_pulse_and_handover_bypass_period_and_change_threshold():
    class Zone(ValveCommandMixin):
        is_sleeping = False
        _auto_regulation_period_min = 30
        _auto_regulation_dpercent = 10
        _valve_open_percent = 95
        now = _last_calculation_timestamp = datetime.now(timezone.utc)
        update_custom_attributes = Mock()
        async_write_ha_state = Mock()

        @property
        def valve_open_percent(self):
            return self._valve_open_percent

    zone = Zone()
    zone.prop_algorithm = SimpleNamespace(boiler_pulse_protocol=1, pulse_opening=1.0)
    zone.boiler_flow_context = {"pulse_opening": 1.0}
    assert zone.apply_valve_command_percent(1.0) == 1.0
    zone.prop_algorithm.pulse_opening = None
    zone.boiler_flow_context = {}
    assert zone.apply_valve_command_percent(0.95) == 0.95


async def test_stuck_valve_hands_back_to_normal_until_readback_moves(hass):
    flow = BoilerFlowManager(hass, {FLOW_ENABLED: True, PULSE_ENABLED: True, FLOW_SENSOR: "sensor.supply"})
    hass.states.async_set("sensor.supply", 34, {"unit_of_measurement": "°C"})
    algo = SimpleNamespace(boiler_pulse_protocol=1, boiler_heat_request=lambda _: {"demand": 0.15, "pulse_eligible": True})
    room = SimpleNamespace(
        entity_id="climate.test", is_ready=True, is_used_by_central_boiler=True, is_device_active=False,
        hvac_mode="heat", prop_algorithm=algo, target_temperature=20, current_temperature=19.8,
        last_temperature_measure=datetime.now(timezone.utc), valve_open_percent=100,
        boiler_pulse_valve_feedback=0.0, async_control_heating=AsyncMock(),
    )
    hass.data["climate"] = SimpleNamespace(entities=[room])
    with patch(PULSE_MODULE + ".time", wraps=time) as clock:
        clock.monotonic.return_value = 10
        assert not flow.plan_pulse(True, False)
        assert flow.pulse.decision.phase == "opening"
        await hass.async_block_till_done()
        clock.monotonic.return_value = 210
        assert not flow.plan_pulse(True, False)
        assert flow.pulse.decision.phase == "coast"
        await hass.async_block_till_done()
        assert not flow.plan_pulse(True, False)
        await hass.async_block_till_done()
        assert flow.pulse.decision is None
        assert not flow.plan_pulse(True, False)
        assert not flow.pulse_permits_heat()
        room.boiler_pulse_valve_feedback = 0.25
        assert not flow.plan_pulse(True, False)
        assert flow.pulse.decision.phase == "opening"
        await hass.async_block_till_done()


def test_initial_slope_must_match_real_room_measurement():
    estimator = WindowOpenDetectionAlgorithm(None, None)
    observed = datetime.now(timezone.utc)
    estimator.add_temp_measurement(20.0, observed - timedelta(minutes=5))
    estimator.add_temp_measurement(19.9, observed)
    assert estimator.slope_for_measurement(observed) == pytest.approx(-1.2)
    assert estimator.slope_for_measurement(observed + timedelta(seconds=15)) is None


@pytest.mark.parametrize("reference", [False, True])
async def test_native_demand_coexists_with_confirmed_binary_radiator(hass, reference):
    flow = BoilerFlowManager(hass, {
        FLOW_ENABLED: True, FLOW_ENTITY: "number.setpoint", PULSE_ENABLED: True, FLOW_SENSOR: "sensor.supply",
    })
    hass.states.async_set("number.setpoint", 0, {"unit_of_measurement": "°C", "min": 0, "max": 85, "step": 1})
    hass.states.async_set("sensor.supply", 65, {"unit_of_measurement": "°C"})
    binary_request = {"demand": 0, "target_capacity": 1, "pulse_eligible": True}
    native_request = {"demand": 0.1, "target_capacity": 1, "pulse_eligible": False, "reference_required": reference}

    def room(key, request, current, valve):
        return SimpleNamespace(
            entity_id=key, is_ready=True, is_used_by_central_boiler=True, is_device_active=valve > 0,
            hvac_mode="heat", target_temperature=20, current_temperature=current,
            prop_algorithm=SimpleNamespace(boiler_flow_protocol=1, boiler_pulse_protocol=1,
                                           boiler_heat_request=lambda _: request),
            last_temperature_measure=datetime.now(timezone.utc), valve_open_percent=valve,
            boiler_pulse_valve_feedback=valve / 100, async_control_heating=AsyncMock(),
        )

    binary = room("climate.binary", binary_request, 19.8, 0)
    native = room("climate.native", native_request, 19.9, 100)
    hass.data["climate"] = SimpleNamespace(entities=[binary, native])
    native_target = 65 if reference else 35
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock):
        assert flow.plan_pulse(True, True) and flow.pulse_permits_heat()
        assert flow.pulse.decision.phase == "opening"
        await flow.refresh(True)
        assert flow.target == native_target
        assert "pulse_opening" not in flow.context_for(native)
        binary.valve_open_percent, binary.boiler_pulse_valve_feedback = 100, 1.0
        assert flow.plan_pulse(True, True) and flow.pulse_permits_heat()
        await flow.refresh(True)
        assert flow.target == 65
        binary.current_temperature = 20.5
        assert flow.plan_pulse(True, True) and flow.pulse_permits_heat()
        await flow.refresh(True)
        assert flow.target == native_target
        assert flow.context_for(binary)["pulse_opening"] == 0
        assert flow.context_for(binary)["learning_allowed"] is False
        native.is_device_active = False
        assert not flow.plan_pulse(True, True)
        assert not flow.pulse_permits_heat()
        await hass.async_block_till_done()


@pytest.mark.parametrize("supply", ["65", "unavailable"])
@pytest.mark.parametrize(("command", "feedback"), [
    (1, 0.01), (3, 0.03), (100, 0.99), (3, 1.0), (100, None), (None, None),
])
async def test_native_valve_requires_full_command_and_readback(hass, supply, command, feedback):
    flow = BoilerFlowManager(hass, {
        FLOW_ENABLED: True, FLOW_ENTITY: "number.setpoint", PULSE_ENABLED: True, FLOW_SENSOR: "sensor.supply",
    })
    hass.states.async_set("number.setpoint", 0, {"unit_of_measurement": "°C", "min": 0, "max": 85, "step": 1})
    hass.states.async_set("sensor.supply", supply, {"unit_of_measurement": "°C"})
    native = SimpleNamespace(
        entity_id="climate.living_room", is_ready=True, is_used_by_central_boiler=True, is_device_active=True,
        hvac_mode="heat", target_temperature=17, current_temperature=17.5,
        prop_algorithm=SimpleNamespace(boiler_flow_protocol=1, boiler_pulse_protocol=1,
                                       boiler_heat_request=lambda _: {"demand": 0, "reference_required": True}),
        last_temperature_measure=datetime.now(timezone.utc), valve_open_percent=100,
        boiler_pulse_valve_feedback=1.0, boiler_pulse_has_reported_load=True,
    )
    hass.data["climate"] = SimpleNamespace(entities=[native])
    if command is None:
        closed = SimpleNamespace(
            entity_id="climate.bedroom", is_ready=True, is_used_by_central_boiler=True, is_device_active=False,
            hvac_mode="heat", target_temperature=19, current_temperature=19.5,
            prop_algorithm=SimpleNamespace(boiler_pulse_protocol=1,
                                           boiler_heat_request=lambda _: {"demand": 0, "pulse_eligible": True}),
            last_temperature_measure=datetime.now(timezone.utc), valve_open_percent=0,
            boiler_pulse_valve_feedback=0, async_control_heating=AsyncMock(),
        )
        hass.data["climate"].entities.append(closed)
    assert not flow.plan_pulse(False, False)
    assert flow.plan_pulse(True, False)
    assert flow.pulse_permits_heat()

    # A queued activation must recheck both values before writing the boiler number.
    if command is None:
        del native.valve_open_percent
    else:
        native.valve_open_percent = command
    native.boiler_pulse_valve_feedback = feedback
    assert not flow.pulse_permits_heat()
    with patch("homeassistant.core.ServiceRegistry.async_call", new_callable=AsyncMock) as write:
        await flow.refresh(True, force=True)
        write.assert_not_awaited()
        assert not flow.can_heat
    assert not flow.plan_pulse(True, True)
    await hass.async_block_till_done()
