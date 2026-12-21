"""Adapt eligible VTherm room observations to the radiator capacity planner."""

from datetime import datetime
import time

from homeassistant.const import UnitOfTemperature

from .boiler_capacity import CapacityPlanner, CapacityRoom
from .boiler_capacity_settings import (
    DEFAULT_HELPER_ALLOWANCE, HELPER_ALLOWANCE, HELPER_ENABLED, HELPER_MAX_TEMP, RADIATOR_RATING,
)
from .boiler_flow import finite
from .boiler_pulse import OPEN_TIMEOUT

ROOM_TEMPERATURE_TIMEOUT_SEC = 24 * 60 * 60


def full_open(zone, position):
    """Require the thermostat command and every confirmed device endpoint to agree."""
    return getattr(zone, "valve_open_percent", None) == 100 and position == 1.0


def guarded(zone):
    """Window, power, inhibition and safety controls take priority over boiler requests."""
    return (getattr(zone, "is_overpowering_detected", False) is True
            or getattr(zone, "is_inhibited", False) is True
            or getattr(zone, "is_temperature_sensor_stale", False) is True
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
        self._partial_closures = {}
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
        self._partial_closures.clear()
        self.rooms.clear()
        if self.decision:
            self.closing_helpers.update(self.decision.helpers)
        self.decision = None

    def plan(self, now, now_wall, zones, inputs, pulse, native, scheduler, boiler_on,
             scheduled_targets=None, handoff_targets=None, preheat_limits=None):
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
            allowance = helper_max_temp = None
            if item and not item.setback and config.get(HELPER_ENABLED) is True:
                allowance = finite(config.get(HELPER_ALLOWANCE, DEFAULT_HELPER_ALLOWANCE))
                helper_max_temp = finite(config.get(HELPER_MAX_TEMP))
            self.rooms[key] = CapacityRoom(
                key=key, current=finite(zone.current_temperature), target=finite(zone.target_temperature),
                rated_w=finite(config.get(RADIATOR_RATING)) or 0, helper_allowance=allowance,
                helper_max_temp=helper_max_temp,
                preheat_limit=(preheat_limits or {}).get(key),
                residual_rise=(scheduler.expected_helper_rise(item)
                               if allowance is not None or upcoming is not None else 0),
                scheduled_target=upcoming,
                handoff_target=(handoff_targets or {}).get(key),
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
        if boiler_on and previous and previous.override_room:
            # The same caller can keep heating as its surplus partial helper
            # closes, even if confirmed group capacity replaces the override.
            for key in previous.helpers - self.decision.valves:
                self._partial_closures[key] = (previous.override_room, now + OPEN_TIMEOUT)
        self.closing_helpers.difference_update(self.decision.valves)
        self.closing_helpers = {zone.entity_id for zone in zones if zone.entity_id in self.closing_helpers
                                and not self._closed_for_override(zone)}
        self._partial_closures = {
            key: (owner, until) for key, (owner, until) in self._partial_closures.items()
            if boiler_on and key in self.closing_helpers and now < until
            and owner in self.decision.callers & self.decision.valves & confirmed
            and self.decision.override_room in (None, owner)
        }
        return self.decision

    def permits(self, zones, schedule_ok=None, *, boiler_on=False):
        decision = self.decision
        if decision is None:
            return False
        now_wall = time.time()
        confirmed = set()
        checked = set()
        required_open = set()
        for zone in zones:
            key = zone.entity_id
            if key not in decision.valves:
                if (decision.override_room or key in self.closing_helpers) and not self._closed_for_override(zone):
                    if not (boiler_on and self._can_finish_closing(zone, now_wall, schedule_ok)):
                        return False
                    required_open.add(self._partial_closures[key][0])
                if key in self.closing_helpers:
                    checked.add(key)
                continue
            optional = decision.override_room is not None and key in decision.helpers
            if optional and self._closed_for_override(zone):
                # This helper adds no heat or capacity yet (including a scheduled Off room waking).
                checked.add(key)
                continue
            if schedule_ok is not None and not schedule_ok(zone):
                return False
            planned = self.rooms[key]
            if planned.handoff_target is not None and (not boiler_on or schedule_ok is None):
                return False
            if not available_room(zone, now_wall) or finite(zone.target_temperature) != planned.target:
                return False
            if optional:
                if not planned.can_assist_at(zone.current_temperature):
                    return False
            elif finite(zone.current_temperature) != planned.current:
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
                        or ((key in decision.helpers or planned.handoff_target is not None)
                            and request.get("capacity_helper_eligible"))
                        or (key in decision.callers and request.get("recovery_eligible")))):
                    return False
            checked.add(key)
            if full_open(zone, getattr(zone, "boiler_pulse_valve_feedback", None)):
                confirmed.add(key)
        return (required_open <= confirmed and (decision.valves | self.closing_helpers) <= checked
                and decision.permits(confirmed))

    def _can_finish_closing(self, zone, now_wall, schedule_ok):
        """Allow bounded valve travel on the same run below the room ceiling."""
        key = zone.entity_id
        room = self.rooms.get(key)
        return (key in self._partial_closures and time.monotonic() < self._partial_closures[key][1]
                and room is not None and room.helper_ceiling is not None
                and available_room(zone, now_wall) and finite(zone.target_temperature) == room.target
                and finite(zone.current_temperature) < room.helper_ceiling - 1e-6
                and (schedule_ok is None or schedule_ok(zone)))

    @staticmethod
    def _closed_for_override(zone):
        # An unrelated valve must confirm closed before an override can start.
        command = getattr(zone, "valve_open_percent", None)
        if command is None:
            position = getattr(zone, "boiler_pulse_valve_feedback", None)
            return position in (None, 0) and getattr(zone, "is_device_active", False) is False
        closed = getattr(zone, "boiler_pulse_valves_report_closed", None)
        if closed is None:
            closed = getattr(zone, "boiler_pulse_valve_feedback", None) == 0
        return command == 0 and closed is True
