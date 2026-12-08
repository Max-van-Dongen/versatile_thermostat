"""Coordinate full-open radiator pulses using room comfort bands. Times are seconds."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

OPEN_TIMEOUT = 180
RETRY_DELAY = 300
MAX_SAMPLE_GAP = 300
MAX_TREND_INTERVAL = 1200
MAX_COAST_TIME = 3600    # discard an unresolved peak before unrelated heat can be attributed
MIN_COAST_TIME = 180
PEAK_DROP = 0.05        # degrees below the highest post-close measurement
MIN_PULSE_RISE = 0.1    # one room-sensor step
PULSE_RISE_SETTLE_TIME = 60  # seconds of reported warming to confirm a single step
START_MARGIN = 0.1      # one room-sensor step around the lower comfort limit
START_SETTLE_TIME = 120
VALVE_REOPEN_DELAY = 180
COOLING_RATE = -0.05 / 3600  # degrees per second
COMPANION_MARGIN = 0.05  # extra degrees of headroom to join an existing run
MAX_ROOMS = 256


@dataclass(frozen=True)
class PulseZone:
    key: str
    current: float
    target: float
    demand: float
    open_confirmed: bool
    recovery: bool = False
    observed_at: float | None = None
    slope_per_hour: float | None = None
    parkable: bool = False  # the retained command and last known endpoints still agree
    passive_only: bool = False  # SmartPI has ended local heating, but still permits circulation
    setback: bool = False  # block new heating before the next scheduled temperature decrease


@dataclass(frozen=True)
class PulseDecision:
    phase: str
    valves: frozenset[str]
    call_for_heat: bool
    flow_temperature: float
    reason: str
    recovery_zones: frozenset[str] = frozenset()
    parked_valve: str | None = None  # held open with no heat request
    handoff_zones: frozenset[str] = frozenset()  # confirmed scheduled preheaters carrying an existing call


@dataclass
class CoastObservation:
    started: float
    cut_temperature: float
    peak: float
    last_temperature: float
    last_stamp: float | None
    from_cutoff: bool
    sampled_early: bool = False


@dataclass
class PulseWarming:
    low: float | None = None
    stamp: float | None = None
    rise_since: float | None = None


@dataclass
class RoomHistory:
    target: float
    stamp: float
    temperature: float
    sampled_at: float
    slope: float = 0.0       # degrees per second
    has_trend: bool = False
    balance: float = 0.0     # seconds at full reference output
    retry_after: float = 0.0
    below_limit_since: float | None = None
    reopen_after: float = 0.0
    coast: CoastObservation | None = None
    warming: PulseWarming | None = None

    @property
    def waiting_for_peak(self):
        return self.coast is not None and self.coast.from_cutoff


def _bounded(value, low, high):
    return min(high, max(low, value))


def _number(value):
    return type(value) in (float, int) and isfinite(value)


class PulseScheduler:
    """Latch individual rooms between their lower bound and predicted upper peak."""

    def __init__(self, minimum, maximum, overshoot=0.2, undershoot=0.1, exponent=1.3):
        self.minimum = float(minimum)
        self.maximum = float(maximum)
        self.overshoot = float(overshoot)
        self.undershoot = float(undershoot)
        self.exponent = float(exponent)
        self._residual = {}
        self.reset()

    def reset(self, *, parked_valve=None):
        """Discard heat history and requests, optionally retaining a known idle valve."""
        self._rooms = {}
        self._members = set()
        self._admission_reasons = {}
        self.room_decisions = {}
        self._recovery = set()
        self._heated = set()
        self._finished = set()
        self._opening_since = {}
        self.opening_timeouts = set()
        self._previous = {}
        self._last = None
        self._confirmed = set()
        self.parked_valve = parked_valve
        self._shared_heat_call = False
        self._saw_flame = False
        self._flame_off_at = None
        self._rest_until = 0.0

    @property
    def heat_balance_minutes(self):
        return {key: round(room.balance / 60, 2) for key, room in self._rooms.items()}

    def _observe(self, now, zones):
        elapsed = 0 if self._last is None else now - self._last
        if elapsed < 0 or elapsed > MAX_SAMPLE_GAP:
            # A late control tick invalidates heat history. The physical park
            # is separately checked against this tick's room and valve inputs.
            self.reset(parked_valve=self.parked_valve if elapsed > 0 else None)
            elapsed = 0
        for key in self._rooms.keys() - zones.keys():
            del self._rooms[key]
        for key, zone in zones.items():
            stamp = zone.observed_at if _number(zone.observed_at) else now
            room = self._rooms.get(key)
            if room is None or room.target != zone.target:
                self._rooms[key] = RoomHistory(zone.target, stamp, zone.current, now)
                self._heated.discard(key)
                continue
            demand, emitted = self._previous[key]
            room.balance = _bounded(room.balance + (emitted - demand) * elapsed, -3600, 3600)
            interval = stamp - room.stamp
            if interval < 0 or interval > MAX_TREND_INTERVAL:
                room.slope = 0.0
                room.has_trend = False
                room.stamp, room.temperature, room.sampled_at = stamp, zone.current, now
            elif interval >= 60:
                rate = _bounded((zone.current - room.temperature) / interval, -0.003, 0.003)
                # An earlier cooling observation must not label a room which is
                # now flat or warming as an opportunistic participant.
                if room.has_trend and room.slope * rate > 0:
                    rate = 0.5 * (room.slope + rate)
                room.slope, room.has_trend = rate, True
                room.stamp, room.temperature, room.sampled_at = stamp, zone.current, now
            elif now - room.sampled_at > MAX_SAMPLE_GAP:
                room.slope, room.has_trend = 0.0, False

            if room.coast is not None:
                self._observe_coast(now, zone, room)
        self._last = now

    def _observe_coast(self, now, zone, room):
        coast = room.coast
        age = now - coast.started
        stamp = zone.observed_at
        if _number(stamp) and coast.last_stamp is not None and stamp < coast.last_stamp:
            room.coast = None
            return
        if _number(stamp):
            if stamp == coast.last_stamp:
                return
            coast.last_stamp = stamp
        elif coast.last_stamp is not None or zone.current == coast.last_temperature:
            return

        # An expired observation cannot teach a peak. Wait for this first new
        # report before allowing a cold room to start again on the same reading.
        if age >= MAX_COAST_TIME:
            room.coast = None
            return
        coast.last_temperature = zone.current
        coast.peak = max(coast.peak, zone.current)
        if age <= MIN_COAST_TIME:
            coast.sampled_early = True
        if age < MIN_COAST_TIME or coast.peak - zone.current < PEAK_DROP - 1e-6:
            return
        room.coast = None
        rise = coast.peak - coast.cut_temperature
        # A sensor that first reports cold well after closure may have missed
        # the whole peak. It can request heat again without teaching a zero rise.
        if rise == 0 and not coast.sampled_early:
            return
        key = zone.key
        if key not in self._residual and len(self._residual) >= MAX_ROOMS:
            del self._residual[next(iter(self._residual))]
        self._residual[key] = 0.65 * self._residual.get(key, 0.1) + 0.35 * rise

    def _slope(self, zone):
        room = self._rooms[zone.key]
        if room.has_trend:
            return room.slope
        if _number(zone.slope_per_hour):
            return _bounded(zone.slope_per_hour / 3600, -0.003, 0.003)
        return 0.0

    def _cutoff_temperature(self, zone):
        # Only measured post-close warmth can justify a cutoff below the comfort band.
        band_reserve = max(0.0, self.overshoot + self.undershoot - 0.02)
        trend = max(0.0, self._slope(zone)) * 120 * (1 - zone.demand)
        reserve = max(self._residual.get(zone.key, min(0.1, band_reserve)), min(trend, band_reserve))
        return zone.target + self.overshoot - reserve

    def expected_helper_rise(self, zone):
        """Predict residual rise independently of the ordinary pulse comfort band."""
        slope = self._slope(zone) if zone.key in self._rooms else (zone.slope_per_hour or 0) / 3600
        return max(self._residual.get(zone.key, 0.1), max(0, slope) * 120 * (1 - zone.demand))

    def _at_peak(self, zone, margin=0.0):
        return zone.current + margin >= self._cutoff_temperature(zone) - 1e-6

    def _due(self, now, zone):
        room = self._rooms[zone.key]
        if now < room.retry_after or room.waiting_for_peak or zone.current >= zone.target + self.overshoot:
            return False
        lower = zone.target - self.undershoot
        cutoff = self._cutoff_temperature(zone)
        if cutoff > lower and zone.current >= cutoff - 1e-6:
            return False
        # Forecast three minutes for valve travel, boiler ignition and transit.
        forecast = zone.current + min(0.0, self._slope(zone)) * 180
        return zone.current <= zone.target and forecast <= lower + 1e-6

    def _should_close(self, zone, receiving_heat):
        if zone.current >= zone.target + self.overshoot:
            return True
        cutoff = self._cutoff_temperature(zone)
        at_cutoff = zone.current >= cutoff - 1e-6
        room = self._rooms[zone.key]
        if room.warming is None:  # The target changed during this pulse.
            room.warming = PulseWarming()
        warming = room.warming
        stamp = zone.observed_at
        fresh = warming.stamp is None or (_number(stamp) and stamp > warming.stamp)
        if fresh and _number(stamp):
            warming.stamp = stamp
        if not receiving_heat:
            # A room may spend half an hour waiting for boiler capacity.
            # Temperatures during that wait cannot establish delivered warmth.
            warming.low = warming.rise_since = None
            return at_cutoff and cutoff > zone.target - self.undershoot
        if at_cutoff and zone.current >= zone.target:
            return True
        if warming.low is None:
            # A cached reading at ignition is a baseline. Only a newer report
            # can show a rise; an out-of-order reading cannot establish either.
            if fresh or stamp == warming.stamp:
                warming.low = zone.current
            return False
        if not fresh:
            return False
        warming.low = min(warming.low, zone.current)
        rise = zone.current - warming.low
        if not at_cutoff or rise < MIN_PULSE_RISE - 1e-6:
            warming.rise_since = None
            return False
        # Two steps show warming immediately. A single step below target must
        # persist across fresh sensor reports, even if a new slope moved the cutoff.
        if rise >= 2 * MIN_PULSE_RISE - 1e-6:
            return True
        if not _number(stamp):
            return False
        if warming.rise_since is None:
            warming.rise_since = stamp
        return stamp - warming.rise_since >= PULSE_RISE_SETTLE_TIME

    def _start_delay(self, now, zone):
        """Qualify a marginal opening without ever delaying a closing command."""
        room = self._rooms[zone.key]
        lower = zone.target - self.undershoot
        if zone.current > lower + 1e-6:
            room.below_limit_since = None
        elif room.below_limit_since is None:
            room.below_limit_since = now

        if now < room.reopen_after:
            return "valve_reopen_delay"
        # A learned cutoff can be just one sensor step away from the opening
        # threshold. Repeated crossings must not keep reversing the motor.
        if (self._cutoff_temperature(zone) <= lower + START_MARGIN + 1e-6
                and zone.current > lower - START_MARGIN + 1e-6
                and (room.below_limit_since is None or now - room.below_limit_since < START_SETTLE_TIME)):
            return "waiting_for_stable_demand"
        return None

    def _release(self, key, now, zone=None, *, at_cutoff=False):
        if at_cutoff:
            room = self._rooms[key]
            room.reopen_after = now + VALVE_REOPEN_DELAY
            room.below_limit_since = None
        if zone is not None and key in self._heated:
            self._rooms[key].coast = CoastObservation(
                now, zone.current, zone.current, zone.current, zone.observed_at, from_cutoff=at_cutoff
            )
        self._members.remove(key)
        self._admission_reasons.pop(key, None)
        self._recovery.discard(key)
        self._heated.discard(key)
        self._opening_since.pop(key, None)

    def _burner_stop(self, now, water, burner):
        """Require CH-specific flame evidence and supply reaching the requested maximum."""
        if burner is True:
            if self._flame_off_at is not None:
                return "burner_restarted"
            self._saw_flame = True
        elif burner is False and self._saw_flame:
            if self._flame_off_at is None and _number(water) and water >= self.maximum - 2:
                self._flame_off_at = now
            if self._flame_off_at is not None and now - self._flame_off_at >= 5:
                return "burner_reached_flow"
        else:
            # An unavailable reading breaks the chain of evidence.
            self._saw_flame = False
            self._flame_off_at = None
        return None

    def _room_reason(self, now, zone):
        """Explain the most recent admission or the current constraint on admission."""
        key = zone.key
        if key in self._members:
            return self._admission_reasons[key]
        if zone.setback:
            return "scheduled_setback"
        if now < self._rest_until:
            return "burner_rest"
        if now < self._rooms[key].retry_after:
            return "valve_opening_timeout"
        if self._rooms[key].waiting_for_peak or self._at_peak(zone):
            return "cutoff_reached"
        if key in self._finished:
            return "finished_this_run"
        if not self._members and not self._shared_heat_call:
            return "waiting_for_shared_call"
        if self._at_peak(zone, margin=COMPANION_MARGIN):
            return "insufficient_headroom"
        if not self._rooms[key].has_trend and not _number(zone.slope_per_hour):
            return "trend_unavailable"
        return "not_cooling"

    def update(self, now, zones, water=None, burner=None, boiler_on=False, outdoor=None, *,
               shared_heat_call=False, allow_companions=True, deferred_openings=(), assisting=(), handoff_zones=()):
        """A confirmed independent heat call can also admit eligible cooling companions."""
        self.opening_timeouts.clear()
        zones = {z.key: z for z in zones if _number(z.current) and _number(z.target)
                 and _number(z.demand) and 0 <= z.demand <= 1}
        # A helper receiving burner heat cannot teach a passive coast peak.
        if boiler_on:
            for key in set(assisting) & self._rooms.keys() & zones.keys():
                if zones[key].open_confirmed:
                    self._rooms[key].coast = None
        self._observe(now, zones)
        if not self._members and not (self._shared_heat_call and shared_heat_call):
            self._finished.clear()
        self._shared_heat_call = shared_heat_call
        # Only retain a valve already confirmed open on a heating run. If
        # several rooms finish together, keep one and close the others.
        finished_open = set()
        for key in self._members.copy():
            if key not in zones:
                self._finished.add(key)
                self._release(key, now)
                continue
            zone = zones[key]
            if zone.setback:
                # The runtime exempts rooms already receiving heat. Cancel an
                # unserved request without treating it as a thermal cutoff.
                self._release(key, now)
                continue
            if key in deferred_openings:
                # Another radiator owns a single-room override. No opening
                # command was issued here, so its travel timer cannot expire.
                self._opening_since[key] = now
            if zone.open_confirmed:
                self._opening_since[key] = now
                if key in self._confirmed and boiler_on and self._rooms[key].warming is not None:
                    self._heated.add(key)
            if zone.passive_only or self._should_close(zone, zone.open_confirmed and boiler_on):
                if (zone.open_confirmed or zone.parkable) and (key in self._heated or (boiler_on and key in self._confirmed)):
                    finished_open.add(key)
                self._finished.add(key)
                self._release(key, now, zone, at_cutoff=True)
            elif now - self._opening_since[key] >= OPEN_TIMEOUT:
                self.opening_timeouts.add(key)
                self._rooms[key].retry_after = now + RETRY_DELAY
                self._release(key, now)

        confirmed = {key for key in self._members if zones[key].open_confirmed}
        stop = None
        handoff = frozenset(key for key in handoff_zones if key in zones and zones[key].open_confirmed and boiler_on)
        if (confirmed or handoff) and self._confirmed and boiler_on:
            stop = self._burner_stop(now, water, burner)
        else:
            self._saw_flame = False
            self._flame_off_at = None
        if stop:
            self._rest_until = now + RETRY_DELAY
            finished_open.update(confirmed & self._heated)
            for key in self._members.copy():
                self._release(key, now, zones[key])

        # Keep observing closed rooms even during burner rest. Any warmer
        # reading breaks a pending two-minute run at the lower limit.
        candidates = {key for key, zone in zones.items() if not zone.passive_only} - self._members
        delays = {key: reason for key in candidates if (reason := self._start_delay(now, zones[key]))}
        candidates = {key for key in candidates if not zones[key].setback}
        held = {}
        if now >= self._rest_until:
            due = {key for key in candidates if self._due(now, zones[key])
                   and (key not in self._finished
                        or zones[key].current <= zones[key].target - self.undershoot + 1e-6)}
            held = {key: delays[key] for key in due & delays.keys()}
            due -= delays.keys()
            if due or self._members or shared_heat_call:
                # One ignition can also serve cooling rooms anywhere inside
                # their band if there is room for a useful burst plus residual rise.
                companions = {key for key in candidates - self._finished - due if allow_companions
                              if now >= self._rooms[key].retry_after and not self._rooms[key].waiting_for_peak
                              and self._slope(zones[key]) <= COOLING_RATE
                              and not self._at_peak(zones[key], margin=COMPANION_MARGIN)}
                for key in due | companions:
                    if key in delays:
                        held[key] = delays[key]
                        continue
                    self._members.add(key)
                    if key in companions:
                        self._admission_reasons[key] = "joined_cooling"
                    elif zones[key].current <= zones[key].target - self.undershoot + 1e-6:
                        self._admission_reasons[key] = "lower_limit"
                    else:
                        self._admission_reasons[key] = "lower_limit_forecast"
                    self._opening_since[key] = now
                    room = self._rooms[key]
                    zone = zones[key]
                    room.coast = None
                    room.warming = PulseWarming(
                        low=zone.current if zone.open_confirmed and boiler_on else None,
                        stamp=zone.observed_at if _number(zone.observed_at) else None,
                    )
        self._recovery.update(key for key in self._members if zones[key].recovery)
        # An already heated preheater near its next slot can carry the last call.
        # Ordinary callers take priority and a burner rest always ends the handoff.
        if shared_heat_call or any(zones[key].open_confirmed for key in self._members) or now < self._rest_until:
            handoff = frozenset()
        parked = zones.get(self.parked_valve)
        if self._members or shared_heat_call or handoff:
            self.parked_valve = None
        elif finished_open:
            self.parked_valve = min(finished_open)
        elif parked is None or not (parked.open_confirmed or parked.parkable):
            self.parked_valve = None
        confirmed = {key for key in self._members if zones[key].open_confirmed}
        confirmed.update(handoff)
        self._confirmed = confirmed
        if confirmed:
            phase = "recovery" if self._recovery & confirmed else "heating"
            reason = "scheduled_preheat_handoff" if handoff else "confirmed_open"
        elif self._members:
            phase, reason = "opening", "waiting_for_valve"
        else:
            phase, reason = "coast", stop or ("burner_rest" if now < self._rest_until else "room_comfort")

        # Heat credit is diagnostic only. Integrate this command over the next
        # interval with actual measured supply and acknowledged delivery.
        self._previous = {}
        self.room_decisions = {}
        for key, zone in zones.items():
            has_slope = self._rooms[key].has_trend or _number(zone.slope_per_hour)
            self.room_decisions[key] = {
                "reason": "scheduled_preheat_handoff" if key in handoff else held.get(key) or self._room_reason(now, zone),
                "slope_per_hour": round(self._slope(zone) * 3600, 4) if has_slope else None,
                "lower_temperature": round(zone.target - self.undershoot, 3),
                "upper_temperature": round(zone.target + self.overshoot, 3),
                "cutoff_temperature": round(self._cutoff_temperature(zone), 3),
            }
            emitted = 0.0
            if (key in confirmed or (key in assisting and zone.open_confirmed)) and boiler_on and _number(water):
                headroom = max(1, self.maximum - zone.current)
                emitted = min(1.0, (max(0, water - zone.current) / headroom) ** self.exponent)
            self._previous[key] = (zone.demand, emitted)
        return PulseDecision(phase, frozenset(self._members) | handoff, bool(confirmed),
                             self.maximum if confirmed else 0.0, reason, frozenset(self._recovery),
                             self.parked_valve, handoff)

    def _settings(self):
        return [self.minimum, self.maximum, self.overshoot, self.undershoot, self.exponent]

    def dump_learning(self):
        """Only measured room residual rises survive a restart."""
        return {"version": 2, "settings": self._settings(), "residual": dict(self._residual)}

    def restore_learning(self, data):
        if not isinstance(data, dict) or data.get("version") not in (1, 2):
            return
        if data.get("settings") != self._settings():
            return
        residual = data.get("residual")
        if isinstance(residual, dict):
            # Version one also included water-temperature trials. They have no
            # meaning for binary calls and are deliberately ignored.
            self._residual = {key: value for key, value in list(residual.items())[-MAX_ROOMS:]
                              if isinstance(key, str) and _number(value) and value >= 0}
