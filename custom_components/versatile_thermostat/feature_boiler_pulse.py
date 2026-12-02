"""Translate Home Assistant zone state to the shared boiler pulse scheduler."""

import time
from dataclasses import replace
from datetime import datetime

from homeassistant.const import UnitOfTemperature

from .boiler_flow import PULSE_GAS_RATE_UNITS, finite
from .boiler_pulse import PulseScheduler, PulseZone
from .boiler_capacity_settings import HELPER_ENABLED
from .boiler_pump_overrun import PumpOverrun
from .feature_boiler_capacity import (
    BoilerCapacityControl, ROOM_TEMPERATURE_TIMEOUT_SEC, available_room, full_open,
)


class PulseRuntime:
    """Coordinate eligible zones through their ordinary SmartPI valve controls."""

    def __init__(self, flow):
        self.flow = flow
        settings = flow.settings
        self.scheduler = PulseScheduler(
            settings.minimum, settings.maximum, overshoot=settings.pulse_overshoot,
            undershoot=settings.pulse_undershoot, exponent=settings.exponent,
        )
        self.decision = None
        self.capacity = BoilerCapacityControl(settings) if settings.minimum_capacity_w > 0 else None
        self.pump_overrun = PumpOverrun(settings.pump_overrun_sec)
        self._overrun_valve = None
        self._last_open_caller = None
        self._last_water = settings.reference
        self._circulation_only = set()
        self._passive_helper_limits = {}
        self.reason = "starting"
        self.openings = {}
        self.feedback = {}
        self.blocking_zone = None
        self.excluded_zones = {}
        self.native_zones = {}
        self.observed_at = None
        self.water = None
        self.boiler_on = False
        self.save_learning = None
        self._pending = {}
        self._published = {}
        self._stuck = {}
        self._awaiting_handover = False
        self._reconfirm_openings = set()
        self._reconfirmed_at = {}
        self._closing_parked_valve = None

    def _inputs(self, zones, now_wall):
        """Separate rooms under native regulation from healthy binary valve controls."""
        inputs = []
        feedback = {}
        outdoor = None
        self.excluded_zones = {}
        self.native_zones = {}
        self._circulation_only.clear()
        for zone in zones:
            self.blocking_zone = zone.entity_id
            if not getattr(zone, "is_ready", False):
                return [], {}, None, "zone_not_ready"
            if str(zone.hvac_mode) != "heat":
                continue
            if getattr(zone, "temperature_unit", UnitOfTemperature.CELSIUS) != UnitOfTemperature.CELSIUS:
                return [], {}, None, "room_temperature_unit"
            if (getattr(zone, "is_overpowering_detected", False) is True
                    or getattr(zone, "is_inhibited", False) is True
                    or ("on" in (getattr(zone, "window_state", None), getattr(zone, "window_auto_state", None))
                        and not getattr(zone, "is_window_bypass", False))):
                if getattr(zone, "is_device_active", False):
                    return [], {}, None, "zone_guard"
                continue
            algo = getattr(zone, "prop_algorithm", None)
            if getattr(algo, "boiler_pulse_protocol", None) != 1:
                self.native_zones[zone.entity_id] = "incompatible_zone"
                continue
            safety = getattr(zone, "safety_manager", None)
            if getattr(zone, "_safety_state", False) is True or getattr(safety, "is_safety_detected", False) is True:
                return [], {}, None, "zone_safety"
            room, target = finite(zone.current_temperature), finite(zone.target_temperature)
            observed = zone.last_temperature_measure
            if room is None or target is None or not isinstance(observed, datetime):
                return [], {}, None, "room_measurement_unavailable"
            age = now_wall - observed.timestamp()
            if age < 0:
                return [], {}, None, "room_measurement_unavailable"
            request = algo.boiler_heat_request(self.flow.settings.opening)
            demand = finite(request.get("demand"))
            if age > ROOM_TEMPERATURE_TIMEOUT_SEC:
                # Leave a satisfied, closed room under its own thermostat's
                # control. No pulse decision or heat credit uses its old sample.
                if (room >= target and demand == 0
                        and not request.get("reference_required")
                        and zone.valve_open_percent == 0 and zone.is_device_active is False
                        and getattr(zone, "boiler_pulse_valves_report_closed", False) is True):
                    self.excluded_zones[zone.entity_id] = "room_measurement_stale"
                    continue
                return [], {}, None, "room_measurement_stale"
            if demand is None or not 0 <= demand <= 1:
                return [], {}, None, "invalid_demand"
            if request.get("reference_required"):
                self.native_zones[zone.entity_id] = "reference_required"
                continue
            deficit = target - room
            undershoot = self.flow.settings.pulse_undershoot
            recovery = (deficit >= max(0.6, undershoot + 0.4)
                        or (deficit > 0 and request.get("pulse_eligible") is not True
                            and request.get("recovery_eligible") is True))
            passive_only = (request.get("pulse_eligible") is not True
                            and not (recovery and request.get("recovery_eligible") is True))
            if passive_only:
                config = getattr(zone, "entry_infos", None) or {}
                helper = self.capacity and config.get(HELPER_ENABLED) is True
                retained = (zone.entity_id in (self.scheduler.parked_valve, self._closing_parked_valve)
                            or (self.openings.get(zone.entity_id) == 1 and
                                (self.boiler_on or self.pump_overrun.diagnostics(self.observed_at)["active"])))
                if request.get("capacity_helper_eligible") is not True or not (helper or retained):
                    self.native_zones[zone.entity_id] = "normal_control_required"
                    continue
                if not helper:
                    self._circulation_only.add(zone.entity_id)
            key = zone.entity_id
            position = finite(getattr(zone, "boiler_pulse_valve_feedback", None))
            if key in self._stuck:
                if position is None or self._stuck[key] == position:
                    self.native_zones[key] = "valve_opening_timeout"
                    continue
                del self._stuck[key]
            # A held-open valve may go hours without another report. Keep the
            # physical command while the cached endpoints still agree. Fresh
            # evidence is always required before this room can call the boiler.
            retained_open = (position is None and self.openings.get(key) == 1
                             and getattr(zone, "valve_open_percent", None) == 100
                             and getattr(zone, "boiler_pulse_valves_report_full_open", False) is True)
            if position is None and not retained_open and key != self._closing_parked_valve:
                reported_closed = getattr(zone, "boiler_pulse_valves_report_closed", False) is True
                if not reported_closed and room >= target and demand == 0 and not getattr(zone, "is_device_active", False):
                    continue
                # Prepare a confirmed-closed valve even if the idle reports
                # are old. Only fresh full-open reports can authorize heat.
                awaiting_report = self.decision is not None and key in self.decision.valves
                if not reported_closed and (not awaiting_report or getattr(zone, "boiler_pulse_has_reported_load", False) is True):
                    self.native_zones[key] = "valve_feedback_unavailable"
                    continue
            feedback[key] = position
            confirmed = full_open(zone, position)
            window = getattr(zone, "window_manager", None)
            slope = finite(window.slope_for_measurement(observed)) if window is not None and age <= 300 else None
            inputs.append(PulseZone(key=key, current=room, target=target, demand=demand, open_confirmed=confirmed,
                                    recovery=recovery, observed_at=observed.timestamp(), slope_per_hour=slope,
                                    parkable=confirmed or retained_open, passive_only=passive_only))
            if outdoor is None:
                outdoor = finite(getattr(zone, "current_outdoor_temperature", None))
        self.blocking_zone = None
        bypass = None if inputs else ("native_control" if self.native_zones else "no_eligible_rooms")
        return inputs, feedback, outdoor, bypass

    @property
    def burner_sensor(self):
        return self.flow.settings.pulse_flame_sensor or self.flow.settings.pulse_gas_rate_sensor

    def _burner(self):
        sensor = self.burner_sensor
        state = self.flow.hass.states.get(sensor) if sensor else None
        if state is None or state.attributes.get("assumed_state"):
            return None
        if self.flow.settings.pulse_flame_sensor:
            return state.state == "on" if state.state in ("on", "off") else None
        attributes = state.attributes
        reported = getattr(state, "last_reported", state.last_updated)
        if (attributes.get("unit_of_measurement") not in PULSE_GAS_RATE_UNITS
                or attributes.get("state_class") in ("total", "total_increasing")
                or not 0 <= time.time() - reported.timestamp() <= 90):
            return None
        rate = finite(state.state)
        return rate > 0 if rate is not None and rate >= 0 else None

    def stop(self):
        """Release transient requests before replacing the manager or listeners."""
        for task in self._pending.values():
            task.cancel()
        self._pending.clear()
        self._published.clear()
        self._last_open_caller = None
        self._retain_circulation_on_reload(self)
        self.feedback.clear()
        self.blocking_zone = None
        self.excluded_zones.clear()
        self.native_zones.clear()
        self._stuck.clear()
        self.decision = None
        self._awaiting_handover = False
        self._reconfirm_openings.clear()
        self._reconfirmed_at.clear()
        self._closing_parked_valve = None
        if self.capacity:
            self.capacity.reset()

    def restore_circulation(self, previous):
        """Carry the physical pump's remaining time across a coordinator reload."""
        previous.pump_overrun.duration = self.flow.settings.pump_overrun_sec
        self.pump_overrun = previous.pump_overrun
        self._retain_circulation_on_reload(previous)
        if self.openings:
            self.observed_at = previous.observed_at
            self._last_water = previous._last_water

    def _retain_circulation_on_reload(self, previous):
        path = self.pump_overrun.circulation_path(time.monotonic())
        parked = previous.scheduler.parked_valve
        if previous.openings.get(parked) != 1:
            parked = None
        self.scheduler.reset(parked_valve=parked)
        self._overrun_valve = path if path != parked and previous.openings.get(path) == 1 else None
        self.openings = {key: 1.0 for key in (parked, self._overrun_valve) if key is not None}
        self._passive_helper_limits = {
            key: limit for key, limit in previous._passive_helper_limits.items() if key in self.openings
        }

    def _set_openings(self, zones, openings):
        previous = self._published
        self.openings = openings
        # A local room update can see SmartPI's comfort cutoff before the
        # central manager sees it. Designate one proven caller, using the
        # scheduler's parking tie-break if several finish in the same tick.
        self._last_open_caller = None
        if self.boiler_on and self.decision and self.decision.call_for_heat:
            callers = self.decision.valves
            if self.capacity and self.capacity.decision:
                callers = callers & self.capacity.decision.callers
            confirmed = {zone.entity_id for zone in zones if zone.entity_id in callers
                         and full_open(zone, getattr(zone, "boiler_pulse_valve_feedback", None))}
            self._last_open_caller = min(confirmed, default=None)
        # Wake the controller when a delivered-heat input changes. The
        # half-degree step avoids running a room cycle for sensor noise.
        self._published = {
            key: (opening, self._passive(key), key == self._overrun_valve, key == self._last_open_caller,
                  bool(self.decision and key in self.decision.recovery_zones),
                  self.feedback.get(key), self.boiler_on, round(self._last_water * 2), self._helper_limit(key))
            for key, opening in openings.items()
        }
        for zone in zones:
            key = zone.entity_id
            if ((previous.get(key) == self._published.get(key) and key not in self._reconfirm_openings)
                    or (key in self._pending and not self._pending[key].done())):
                continue
            task = self.flow.hass.async_create_task(self._apply_zone(zone, key))
            self._pending[key] = task
            task.add_done_callback(lambda done, key=key: self._zone_applied(key, done))

    def _zone_applied(self, key, task):
        if self._pending.get(key) is task:
            del self._pending[key]

    async def _apply_zone(self, zone, key):
        while zone.is_ready:
            inputs = self._published.get(key)
            await zone.async_control_heating(force=False)
            if key in self._reconfirm_openings:
                self._reconfirm_openings.discard(key)
                reconfirm = getattr(zone, "async_reconfirm_boiler_pulse_opening", None)
                if reconfirm is not None:
                    await reconfirm()
            if inputs == self._published.get(key):
                break

    def set_boiler_on(self, active):
        """Refresh delivery estimates after the central service succeeds."""
        if self.boiler_on != active:
            self.boiler_on = active
            self._set_openings(self.flow._zones(), self.openings)

    def plan(self, raw_demand, boiler_on):
        now = time.monotonic()
        now_wall = time.time()
        self.observed_at = now
        self.boiler_on = boiler_on is True
        self.water = self.flow._measured_flow(now_wall)
        if self.water is not None:
            self._last_water = self.water
        zones = self.flow._zones()
        inputs, self.feedback, outdoor, bypass = self._inputs(zones, now_wall)
        if self.capacity and bypass == "native_control":
            # Native-only full-open calls are subject to the same capacity
            # calculation, including while SmartPI calibrates.
            bypass = None
        if self.capacity and raw_demand is None:
            bypass = "central_demand_unavailable"
        if self.water is None or bypass:
            self._reconfirm_openings.clear()
            self.reason = "water_unavailable" if self.water is None else bypass
            if self.openings:
                self._awaiting_handover = True
            # A quiet, cold boiler can stop reporting water temperature. A
            # known idle valve can remain parked while burner control waits.
            parked = None
            if not bypass:
                parked = next((room.key for room in inputs if room.key == self.scheduler.parked_valve
                               and room.parkable), None)
            if parked and raw_demand and self._native_loads(zones, all_rooms=True):
                self._closing_parked_valve, parked = parked, None
            self._check_parked_closure(zones)
            self.scheduler.reset(parked_valve=parked)
            primary = self.capacity.decision.callers if self.capacity and self.capacity.decision else set()
            if self.capacity:
                self.capacity.invalidate(zones if raw_demand is not None else [], now_wall)
            self.decision = None
            held = self._fallback_overrun(now, now_wall, zones, primary)
            openings = {self._closing_parked_valve: 0.0} if self._closing_parked_valve else {}
            openings.update({key: 1.0 for key in (parked, held) if key is not None})
            self._set_openings(zones, openings)
            if self._awaiting_handover:
                # The raw active-device count can still reflect the last
                # forced-open valve until its ordinary control cycle returns.
                if self._pending:
                    return False
                self._awaiting_handover = False
            return bool(raw_demand and not self.capacity and not (held or parked or self._closing_parked_valve)
                        and self._native_loads(zones, all_rooms=True))

        self._awaiting_handover = False
        native = self._native_loads(zones)
        native_heat_call = raw_demand and bool(native)
        parked_before = self.decision.parked_valve if self.decision else self.scheduler.parked_valve
        previous = self.capacity.decision if self.capacity else None
        deferred = set(previous.callers - previous.valves) if previous else set()
        if previous:
            # Start travel/reconfirmation timing when a known 100% report
            # first expires, even if the previous coordinator tick was late.
            deferred.update(item.key for item in inputs if item.key in previous.valves and item.parkable
                            and not item.open_confirmed and item.key not in self._reconfirmed_at)
        self.decision = self.scheduler.update(
            now=now, zones=inputs,
            water=self.water, burner=self._burner(),
            boiler_on=boiler_on is True, outdoor=outdoor, shared_heat_call=native_heat_call,
            allow_companions=self.capacity is None, deferred_openings=deferred,
            assisting=previous.helpers if previous else (),
        )
        if self.capacity:
            base = self.decision
            cap = self.capacity.plan(now, now_wall, zones,
                                     [item for item in inputs if item.key not in self._circulation_only],
                                     base, native, self.scheduler, self.boiler_on)
            ready = self.capacity.permits(zones)
            for key in cap.callers:
                self._passive_helper_limits.pop(key, None)
            for key in cap.helpers:
                room = self.capacity.rooms[key]
                self._passive_helper_limits[key] = room.helper_ceiling - max(0, room.residual_rise)
            self.decision = replace(
                base, valves=cap.valves, call_for_heat=ready,
                flow_temperature=self.flow.settings.maximum if ready else 0,
                phase=("recovery" if base.recovery_zones & cap.valves else "heating") if ready else
                      ("opening" if cap.valves else base.phase),
                reason=("waiting_for_helper_to_close" if self.capacity.closing_helpers and cap.callers
                        else cap.reason if cap.callers else base.reason),
                recovery_zones=base.recovery_zones & cap.valves,
                parked_valve=None if cap.valves else base.parked_valve,
            )
        self._reconfirm_stale_openings(now, zones, parked_before)
        if parked_before and parked_before != self.decision.parked_valve:
            self._closing_parked_valve = parked_before
        self._check_parked_closure(zones, self.decision.valves)
        if self.scheduler.opening_timeouts:
            for zone in zones:
                key = zone.entity_id
                if key in self.scheduler.opening_timeouts:
                    position = self.feedback.get(key)
                    if position is None and getattr(zone, "boiler_pulse_valves_report_closed", False):
                        position = 0.0
                    self._stuck[key] = position
        if self.save_learning is not None:
            self.save_learning()
        self.reason = self.decision.reason
        if self._closing_parked_valve and (self.decision.valves or native_heat_call):
            self.reason = "waiting_for_parked_valve_to_close"
        openings = {
            zone.key: float(zone.key in self.decision.valves or zone.key == self.decision.parked_valve)
            for zone in inputs
        }
        commanded = {key for key, value in openings.items() if value == 1} | native
        confirmed = {item.key for item in inputs if item.open_confirmed} | native
        eligible = {item.key for item in inputs if self._can_circulate(item.key, item.current)}
        previous_callers = previous.callers if previous else set()
        if preferred := (eligible & confirmed & previous_callers):
            eligible = preferred | (eligible & commanded)
        self._overrun_valve = self.pump_overrun.retain_path(
            now, self.boiler_on, commanded, confirmed, eligible,
            {key for key, value in self.openings.items() if value == 1},
        )
        if self._overrun_valve:
            openings[self._overrun_valve] = 1.0
        self._set_openings(zones, openings)
        return self.demand_permitted(raw_demand)

    def _check_parked_closure(self, zones, requested=()):
        """A transfer waits for closure unless the old room rejoins or leaves control."""
        closing = self._closing_parked_valve
        if closing is not None and (closing not in self.feedback or closing in requested
                or any(zone.entity_id == closing and zone.valve_open_percent == 0
                       and getattr(zone, "boiler_pulse_valves_report_closed", False) is True for zone in zones)):
            self._closing_parked_valve = None

    def demand_permitted(self, raw_demand):
        """Only an isolated single-room rescue can supersede ordinary demand thresholds."""
        decision = self.capacity.decision if self.capacity else None
        rescue = decision is not None and decision.override_room is not None
        return raw_demand is not None and bool(raw_demand or rescue) and self.permits_heat()

    def _can_circulate(self, key, current):
        limit = self._passive_helper_limits.get(key)
        return limit is None or (current is not None and current < limit - 1e-6)

    def _reconfirm_stale_openings(self, now, zones, parked_before):
        """A long capacity wait can outlast the TRV's last 100% report."""
        selected = self.decision.valves
        stale = {zone.entity_id for zone in zones if zone.entity_id in selected and zone.entity_id in self.feedback
                 and self.feedback[zone.entity_id] is None and getattr(zone, "valve_open_percent", None) == 100
                 and getattr(zone, "boiler_pulse_valves_report_full_open", False) is True
                 and (self.capacity or zone.entity_id == parked_before or zone.entity_id in self._reconfirmed_at)}
        self._reconfirmed_at = {key: when for key, when in self._reconfirmed_at.items() if key in stale}
        self._reconfirm_openings.intersection_update(stale)
        for key in stale:
            if key not in self._reconfirmed_at or now - self._reconfirmed_at[key] >= 60:
                self._reconfirmed_at[key] = now
                self._reconfirm_openings.add(key)

    def _fallback_overrun(self, now, now_wall, zones, primary):
        """Retain a safe previously open path while relinquishing ordinary regulation."""
        previous = {key for key, value in self.openings.items() if value == 1}
        eligible, confirmed = set(), set()
        for zone in zones:
            key = zone.entity_id
            if key not in previous or not available_room(zone, now_wall):
                continue
            algo = getattr(zone, "prop_algorithm", None)
            if getattr(algo, "boiler_pulse_protocol", None) != 1:
                continue
            request = algo.boiler_heat_request(self.flow.settings.opening)
            if (request.get("reference_required")
                    or not (request.get("pulse_eligible") or request.get("capacity_helper_eligible"))
                    or not self._can_circulate(key, finite(zone.current_temperature))):
                continue
            eligible.add(key)
            position = finite(getattr(zone, "boiler_pulse_valve_feedback", None))
            self.feedback[key] = position
            if full_open(zone, position):
                confirmed.add(key)
        if preferred := (primary & confirmed & eligible):
            eligible = preferred
        self._overrun_valve = self.pump_overrun.retain_path(now, self.boiler_on, set(), confirmed, eligible, previous)
        return self._overrun_valve

    def _native_loads(self, zones, *, all_rooms=False):
        """Released rooms must also confirm a full opening to call for heat."""
        active = set()
        for zone in zones:
            key = zone.entity_id
            if ((not all_rooms and key not in self.native_zones) or key in self.openings or key in self._pending
                    or not getattr(zone, "is_ready", False) or str(zone.hvac_mode) != "heat"):
                continue
            if getattr(zone, "is_device_active", False) is not True:
                continue
            # A guard may return before the ordinary control cycle has
            # replaced the last coordinated command, including a parked 100%.
            if getattr(zone, "_pulse_command_applied", False) is True:
                continue
            if full_open(zone, getattr(zone, "boiler_pulse_valve_feedback", None)):
                active.add(key)
        return active

    def permits_heat(self):
        if self._closing_parked_valve is not None or self._overrun_valve is not None:
            return False
        zones = self.flow._zones()
        if self.capacity:
            return self.capacity.permits(zones)
        if self.decision is None:
            return (self.scheduler.parked_valve is None and not self._awaiting_handover
                    and bool(self._native_loads(zones, all_rooms=True)))
        if not self.decision.call_for_heat:
            return bool(self._native_loads(zones))
        return any(
            zone.entity_id in self.decision.valves
            and str(zone.hvac_mode) == "heat"
            and full_open(zone, getattr(zone, "boiler_pulse_valve_feedback", None))
            for zone in zones
        )

    def _helper_limit(self, key):
        selected = self.capacity.decision if self.capacity else None
        return self._passive_helper_limits.get(key) if selected and key in selected.helpers else None

    def _passive(self, key):
        parked = self.decision.parked_valve if self.decision else self.scheduler.parked_valve
        return key == self._overrun_valve or key == parked

    def context_for(self, zone, context):
        key = zone.entity_id
        if (key in self.openings and (self._passive(key) or key == self._last_open_caller)
                and not available_room(zone, time.time())):
            # A local update can observe a window, inhibition or mode change
            # before the coordinator has released its previous opening.
            return {**context, "boiler_active": False, "learning_allowed": False} if context else None
        if self.capacity:
            delivered = bool(self.decision and self.decision.call_for_heat and key in self.decision.valves
                             and full_open(zone, getattr(zone, "boiler_pulse_valve_feedback", None)))
            # Native SmartPI may still learn cooling at a settled, idle
            # reference. Suppress heat attribution from another room's run.
            if not delivered and context and (self.boiler_on or context.get("boiler_active")):
                context = {**context, "learning_allowed": False, "boiler_active": False}
        else:
            delivered = True
        if zone.entity_id not in self.openings:
            return context
        return {
            **(context or {}), "version": 1, "observed_at": self.observed_at,
            "pulse_opening": self.openings[zone.entity_id],
            "pulse_parked": self._passive(zone.entity_id),
            "pulse_last_open": key == self._last_open_caller,
            "pulse_overrun": key == self._overrun_valve,
            "pulse_recovery": self.decision is not None and zone.entity_id in self.decision.recovery_zones,
            "pulse_helper_limit": (self._passive_helper_limits.get(key) if key == self._overrun_valve
                                   else self._helper_limit(key)),
            "pulse_valve_feedback": finite(getattr(zone, "boiler_pulse_valve_feedback", None)),
            # Passive pump circulation delivers no burner heat. The last valid
            # water input allows SmartPI to honor it if a measurement disappears.
            "flow_temperature": self._last_water, "learning_allowed": False,
            "boiler_active": self.boiler_on and delivered and not self._passive(zone.entity_id),
            "reference_temperature": self.flow.settings.reference,
            "exponent": self.flow.settings.exponent, "reason": self.reason,
        }

    @property
    def diagnostics(self):
        requested_flow = self.decision.flow_temperature if self.decision else None
        if self._closing_parked_valve or self._overrun_valve:
            requested_flow = 0.0
        return {
            "phase": self.decision.phase if self.decision else "normal",
            "reason": self.reason,
            "blocking_zone": self.blocking_zone,
            "room_temperature_timeout_sec": ROOM_TEMPERATURE_TIMEOUT_SEC,
            "overshoot": self.scheduler.overshoot,
            "undershoot": self.scheduler.undershoot,
            "room_decisions": self.scheduler.room_decisions,
            "excluded_zones": dict(self.excluded_zones),
            "native_zones": dict(self.native_zones),
            "requested_valves": sorted(self.decision.valves) if self.decision else [],
            "parked_valve": self.decision.parked_valve if self.decision else self.scheduler.parked_valve,
            "closing_parked_valve": self._closing_parked_valve,
            "pump_overrun": self.pump_overrun.diagnostics(time.monotonic()),
            **({"capacity": {**self.capacity.decision.diagnostics, "closing_helpers": sorted(self.capacity.closing_helpers)}}
               if self.capacity and self.capacity.decision else {}),
            "recovery_zones": sorted(self.decision.recovery_zones) if self.decision else [],
            "reported_opening": self.feedback,
            "requested_flow": requested_flow,
            "burner": self._burner(), "heat_balance_minutes": self.scheduler.heat_balance_minutes,
        }
