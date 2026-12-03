"""Adapt eligible VTherm room observations to the radiator capacity planner."""

from datetime import datetime
import time

from homeassistant.const import UnitOfTemperature

from .boiler_capacity import CapacityPlanner, CapacityRoom
from .boiler_capacity_settings import (
    DEFAULT_HELPER_ALLOWANCE, HELPER_ALLOWANCE, HELPER_ENABLED, RADIATOR_RATING,
)
from .boiler_flow import finite

ROOM_TEMPERATURE_TIMEOUT_SEC = 24 * 60 * 60


def full_open(zone, position):
    """Require the thermostat command and every confirmed device endpoint to agree."""
    return getattr(zone, "valve_open_percent", None) == 100 and position == 1.0


def guarded(zone):
    """Window, power, inhibition and safety controls take priority over boiler requests."""
    return (getattr(zone, "is_overpowering_detected", False) is True
            or getattr(zone, "is_inhibited", False) is True
            or ("on" in (getattr(zone, "window_state", None), getattr(zone, "window_auto_state", None))
                and not getattr(zone, "is_window_bypass", False))
            or getattr(zone, "_safety_state", False) is True
            or getattr(getattr(zone, "safety_manager", None), "is_safety_detected", False) is True)


def available_room(zone, now_wall, *, allow_scheduled_off=False):
    observed = getattr(zone, "last_temperature_measure", None)
    mode = str(getattr(zone, "hvac_mode", None))
    return (getattr(zone, "is_ready", False)
            and ((mode == "heat" and finite(zone.target_temperature) is not None)
                 or (mode == "off" and allow_scheduled_off))
            and not guarded(zone)
            and getattr(zone, "temperature_unit", UnitOfTemperature.CELSIUS) == UnitOfTemperature.CELSIUS
            and isinstance(observed, datetime)
            and 0 <= now_wall - observed.timestamp() <= ROOM_TEMPERATURE_TIMEOUT_SEC
            and finite(zone.current_temperature) is not None)


class BoilerCapacityControl:
    """Keep waiting time by heat caller and gate service writes on live valve evidence."""

    def __init__(self, settings):
        self.settings = settings
        self.planner = CapacityPlanner()
        self.rooms = {}
        self.decision = None
        self.native = set()
        self.closing_helpers = set()
        self.waiting_targets = {}

    def reset(self):
        self.planner.reset()
        self.invalidate()
        self.closing_helpers.clear()
        self.waiting_targets.clear()

    def invalidate(self, zones=None, now_wall=None):
        """Withdraw live authorization while retaining unresolved wait clocks."""
        if zones is not None:
            self.waiting_targets = {
                zone.entity_id: self.waiting_targets[zone.entity_id] for zone in zones
                if zone.entity_id in self.waiting_targets and available_room(zone, now_wall)
                and finite(zone.target_temperature) == self.waiting_targets[zone.entity_id]
                and finite(zone.current_temperature) < self.waiting_targets[zone.entity_id]
            }
            self.planner.retain_callers(self.waiting_targets)
        self.native.clear()
        self.rooms.clear()
        if self.decision:
            self.closing_helpers.update(self.decision.helpers)
        self.decision = None

    def plan(self, now, now_wall, zones, inputs, pulse, native, scheduler, boiler_on, scheduled_targets=None):
        controlled = {item.key: item for item in inputs}
        self.rooms = {}
        self.native = set(native)
        confirmed = set()
        for zone in zones:
            key = zone.entity_id
            item = controlled.get(key)
            upcoming = (finite(scheduled_targets.get(key))
                        if item and not item.setback and scheduled_targets else None)
            if (item is None and key not in native) or not available_room(
                    zone, now_wall, allow_scheduled_off=upcoming is not None):
                continue
            config = getattr(zone, "entry_infos", None) or {}
            allowance = None
            if item and not item.setback and config.get(HELPER_ENABLED) is True:
                allowance = finite(config.get(HELPER_ALLOWANCE, DEFAULT_HELPER_ALLOWANCE))
            self.rooms[key] = CapacityRoom(
                key=key, current=finite(zone.current_temperature), target=finite(zone.target_temperature),
                rated_w=finite(config.get(RADIATOR_RATING)) or 0, helper_allowance=allowance,
                residual_rise=(scheduler.expected_helper_rise(item)
                               if allowance is not None or upcoming is not None else 0),
                scheduled_target=upcoming,
            )
            position = getattr(zone, "boiler_pulse_valve_feedback", None)
            if str(zone.hvac_mode) == "heat" and full_open(zone, position):
                confirmed.add(key)
        settings = self.settings
        previous = self.decision
        self.decision = self.planner.update(
            now=now, rooms=self.rooms.values(), callers=(pulse.valves | native) & self.rooms.keys(),
            confirmed=confirmed, minimum_w=settings.minimum_capacity_w, supply=settings.maximum,
            exponent=settings.exponent, wait_seconds=settings.override_wait_min * 60,
            deficit=settings.override_deficit_c, boiler_on=boiler_on,
        )
        self.waiting_targets = {key: self.rooms[key].target for key in self.decision.callers}
        if previous:
            self.closing_helpers.update(previous.helpers - self.decision.valves)
        self.closing_helpers.difference_update(self.decision.valves)
        self.closing_helpers = {zone.entity_id for zone in zones if zone.entity_id in self.closing_helpers
                                and not self._closed_for_override(zone)}
        return self.decision

    def permits(self, zones, schedule_ok=None):
        decision = self.decision
        if decision is None or self.closing_helpers:
            return False
        now_wall = time.time()
        confirmed = set()
        checked = set()
        for zone in zones:
            key = zone.entity_id
            if key not in decision.valves:
                if decision.override_room is not None and not self._closed_for_override(zone):
                    return False
                continue
            if schedule_ok is not None and not schedule_ok(zone):
                return False
            planned = self.rooms[key]
            if (not available_room(zone, now_wall) or finite(zone.current_temperature) != planned.current
                    or finite(zone.target_temperature) != planned.target):
                return False
            if key in self.native and (getattr(zone, "is_device_active", False) is not True
                                       or getattr(zone, "_pulse_command_applied", False) is True):
                return False
            if key not in self.native:
                # Revalidate SmartPI ownership if calibration/guard state
                # changed after planning, before a delayed or keepalive write.
                algo = getattr(zone, "prop_algorithm", None)
                if getattr(algo, "boiler_pulse_protocol", None) != 1:
                    return False
                request = algo.boiler_heat_request(self.settings.opening)
                if (request.get("reference_required") or not (request.get("pulse_eligible")
                        or (key in decision.helpers and request.get("capacity_helper_eligible"))
                        or (key in decision.callers and request.get("recovery_eligible")))):
                    return False
            checked.add(key)
            if full_open(zone, getattr(zone, "boiler_pulse_valve_feedback", None)):
                confirmed.add(key)
        return decision.valves <= checked and decision.permits(confirmed)

    @staticmethod
    def _closed_for_override(zone):
        # A stale full-open helper, a partially open native room and a newly
        # commanded opening must not turn a single-radiator rescue into a group run.
        command = getattr(zone, "valve_open_percent", None)
        if command is None:
            position = getattr(zone, "boiler_pulse_valve_feedback", None)
            return position in (None, 0) and getattr(zone, "is_device_active", False) is False
        closed = getattr(zone, "boiler_pulse_valves_report_closed", None)
        if closed is None:
            closed = getattr(zone, "boiler_pulse_valve_feedback", None) == 0
        return command == 0 and closed is True
