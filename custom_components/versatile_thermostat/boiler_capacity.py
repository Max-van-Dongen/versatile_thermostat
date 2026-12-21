"""Plan full-open heating loads using estimated radiator outputs in watts."""

from bisect import bisect_left
from dataclasses import dataclass
from functools import lru_cache
from math import ceil, floor

from .boiler_capacity_settings import HELPER_MAX_TEMP_LIMIT
from .boiler_flow import finite
from .boiler_pulse import OPEN_TIMEOUT, RETRY_DELAY


@dataclass(frozen=True)
class CapacityRoom:
    key: str
    current: float | None
    target: float | None
    rated_w: float = 0
    helper_allowance: float | None = None
    residual_rise: float = 0
    scheduled_target: float | None = None
    handoff_target: float | None = None  # verified upcoming target for a running, fully open preheater
    helper_max_temp: float | None = None
    preheat_limit: float | None = None  # upcoming target, even after its preheat offer ends

    def watts(self, supply, exponent):
        """ΔT50 catalogue rating, assuming the design 10 °C supply/return spread."""
        rated, current = finite(self.rated_w), finite(self.current)
        if rated is None or rated <= 0 or current is None or current < -273.15:
            return 0
        delta = max(0.0, supply - 5.0 - current)
        return floor(finite(rated * (delta / 50.0) ** exponent) or 0)

    @property
    def helper_ceiling(self):
        if (scheduled := finite(self.scheduled_target)) is not None:
            return scheduled
        allowance, target = finite(self.helper_allowance), finite(self.target)
        if allowance is None or allowance < 0 or target is None:
            return None
        # A low setpoint can leave a room above its normal helper band.
        # The fixed limit extends that band without changing the thermostat target.
        relative = target + allowance
        fixed = finite(self.helper_max_temp)
        if fixed is not None and 0 <= fixed <= HELPER_MAX_TEMP_LIMIT:
            if (limit := finite(self.preheat_limit)) is not None:
                fixed = min(fixed, limit)
            return max(relative, fixed)
        return relative

    @property
    def helper_cutoff(self):
        """Stop optional heat early enough to allow for predicted residual warming."""
        ceiling, rise = self.helper_ceiling, finite(self.residual_rise)
        if ceiling is None or rise is None:
            return None
        return ceiling - max(0, rise)

    def can_assist_at(self, current):
        """Check the latest room temperature against this plan's helper cutoff."""
        cutoff, current = self.helper_cutoff, finite(current)
        return cutoff is not None and current is not None and current < cutoff - 1e-6

    def can_assist(self):
        return self.can_assist_at(self.current)


@lru_cache(maxsize=32)
def _choose_helpers(shortfall, candidates):
    """Fewest helpers, then least excess capacity; watt totals are integral."""
    if shortfall <= 0 or sum(w for _, w in candidates) < shortfall:
        return frozenset()
    singles = [(w, key) for key, w in candidates if w >= shortfall]
    if singles:
        return frozenset([min(singles)[1]])

    # The largest radiators establish the least possible number of helpers.
    # Even an exceptionally large installation must not block Home Assistant's
    # event loop searching for a better tie-break among sets of this size.
    largest = sorted(candidates, key=lambda item: (-item[1], item[0]))
    total = 0
    best_keys = []
    for key, watts in largest:
        best_keys.append(key)
        total += watts
        if total >= shortfall:
            break
    count = len(best_keys)
    if count == len(candidates):
        return frozenset(best_keys)
    best = total, tuple(sorted(best_keys))
    if count == 2:
        # With one radiator fixed, the smallest adequate partner is the
        # first one at or above the remaining wattage.
        ordered = sorted((w, key) for key, w in candidates)
        for i, (w, key) in enumerate(ordered):
            j = bisect_left(ordered, (shortfall - w, ""), lo=i + 1)
            if j < len(ordered):
                other_w, other_key = ordered[j]
                best = min(best, (w + other_w, tuple(sorted((key, other_key)))))
        return frozenset(best[1])
    # At any given sum, a shorter prefix always dominates a longer one.
    # Keep one representative per reachable sum, rather than trying 2**N sets.
    prefixes = {0: ()}
    work = 0
    for key, watts in candidates:
        work += len(prefixes)
        for subtotal, prefix in tuple(prefixes.items()):
            combined = subtotal + watts
            keys = (*prefix, key)
            if combined >= shortfall:
                if len(keys) == count:
                    best = min(best, (combined, keys))
            elif len(keys) < count:
                prior = prefixes.get(combined)
                if prior is None or (len(keys), keys) < (len(prior), prior):
                    prefixes[combined] = keys
        # Bound only tie-break work for extreme power inputs; the minimum
        # cardinality and the actual wattage requirement are always exact.
        if work >= 200_000 or len(prefixes) > 32768:
            break
    return frozenset(best[1])


def _fit_below(shortfall, candidates):
    """Choose the greatest wattage strictly below the gap, within a bounded search."""
    fitting = [(key, watts) for key, watts in candidates if watts < shortfall]
    if not fitting or sum(watts for _, watts in fitting) < shortfall:
        return frozenset(key for key, _ in fitting)

    # Keep one predecessor per reachable wattage, preserving input preference
    # between equivalent combinations.
    paths = {0: None}
    work = 0
    for key, watts in fitting:
        work += len(paths)
        if work > 200_000 or len(paths) > 32768:
            break
        for subtotal in tuple(paths):
            total = subtotal + watts
            if total < shortfall and total not in paths:
                paths[total] = (subtotal, key)
        if shortfall - 1 in paths:
            break
    best = max(paths)
    remaining = shortfall - best
    chosen = set()
    while best:
        best, key = paths[best]
        chosen.add(key)
    # If an exceptionally large installation reached the search budget,
    # use any remaining helpers that still fit without reviving the full offer.
    for key, watts in fitting:
        if key not in chosen and watts < remaining:
            chosen.add(key)
            remaining -= watts
    return frozenset(chosen)


@lru_cache(maxsize=32)
def _partial_helpers(shortfall, candidates, confirmed, retained):
    """Keep proven partial capacity first, then add all useful available capacity."""
    if sum(watts for _, watts in candidates) < shortfall:
        return frozenset(key for key, _ in candidates)
    # A full group failed to confirm. Preserve proven flow and avoid issuing
    # that same failed group another command. Prefer a retained valve on ties.
    ordered = sorted(candidates, key=lambda item: (item[0] not in retained, -item[1], item[0]))
    proven = _fit_below(shortfall, ((key, watts) for key, watts in ordered if key in confirmed))
    remaining = shortfall - sum(watts for key, watts in ordered if key in proven)
    additional = _fit_below(remaining, ((key, watts) for key, watts in ordered if key not in confirmed))
    return proven | additional


@dataclass(frozen=True)
class CapacityDecision:
    callers: frozenset[str]
    valves: frozenset[str]
    helpers: frozenset[str]
    override_room: str | None
    reason: str
    minimum_w: int
    estimated_w: dict[str, int]
    confirmed: frozenset[str]
    waiting_seconds: dict[str, int]
    helper_ceiling_c: dict[str, float]
    wait_seconds: float
    deficit_c: float

    def permits(self, confirmed):
        """Recheck actual valve evidence, including immediately before an ON write."""
        selected = self.valves.intersection(confirmed)
        if self.override_room:
            return self.override_room in selected
        return bool(self.callers & selected) and sum(self.estimated_w[k] for k in selected) >= self.minimum_w

    @property
    def diagnostics(self):
        return {
            "reason": self.reason, "minimum_w": self.minimum_w,
            "planned_w": sum(self.estimated_w[k] for k in self.valves),
            "confirmed_w": sum(self.estimated_w[k] for k in self.valves & self.confirmed),
            "estimated_w": self.estimated_w, "callers": sorted(self.callers),
            "helpers": sorted(self.helpers), "override_room": self.override_room,
            "waiting_seconds": self.waiting_seconds, "helper_ceiling_c": self.helper_ceiling_c,
            "wait_seconds": self.wait_seconds, "deficit_c": self.deficit_c,
        }


@dataclass
class _GroupOpening:
    deadline: float
    requested: set[frozenset[str]]


@dataclass
class _SoloOverride:
    room: str
    reason: str
    known_groups: set[frozenset[str]]
    heated: bool = False
    opening_group: frozenset[str] | None = None
    deadline: float = 0
    handoff_target: float | None = None

    def try_new_group(self, now, group):
        """Start the travel window with the first valve request, even while heating."""
        if self.opening_group and now >= self.deadline:
            self.known_groups.add(self.opening_group)
        if not self.heated or not group or group in self.known_groups:
            self.opening_group = None
            self.deadline = 0
        elif group != self.opening_group:
            # A withdrawn request can return. Only a timed-out group failed.
            self.opening_group = group
            self.deadline = now + OPEN_TIMEOUT
        return bool(self.opening_group)


class CapacityPlanner:
    def __init__(self):
        self.reset()

    def reset(self):
        self._waiting_since = {}
        self._opening_since = {}
        self._retry_after = {}
        self._last = None
        self._decision = None
        self._solo = None
        self._group_opening = None

    def retain_callers(self, keys):
        """During an invalid input interval, only preserve continuous genuine waits."""
        self._waiting_since = {key: start for key, start in self._waiting_since.items() if key in keys}
        if not self._waiting_since:
            self._group_opening = None
        self._opening_since.clear()
        self._retry_after.clear()
        self._decision = None
        if self._solo and self._solo.room not in self._waiting_since:
            self._solo = None

    def update(self, *, now, rooms, callers, confirmed, minimum_w, supply, exponent, wait_seconds,
               deficit, boiler_on=False):
        """Select emitters without counting unrelated, closed, or resting valves."""
        if self._last is not None and now < self._last:
            self.reset()
        self._last = now
        rooms = {room.key: room for room in rooms}
        confirmed = frozenset(confirmed).intersection(rooms)
        callers = frozenset(key for key in callers if key in rooms and
                            (rooms[key].handoff_target is None or (boiler_on and key in confirmed)))
        minimum_w = ceil(minimum_w)
        watts = {key: room.watts(supply, exponent) for key, room in rooms.items()}
        ceilings = {key: room.helper_ceiling for key, room in rooms.items() if room.helper_ceiling is not None}
        previous = self._decision
        if callers.isdisjoint(self._waiting_since):
            self._group_opening = None
            self._opening_since.clear()
        new_callers = callers.difference(self._waiting_since)
        self._waiting_since = {key: self._waiting_since.get(key, now) for key in callers}
        if previous and boiler_on and previous.permits(confirmed):
            for key in callers & previous.valves & confirmed:
                self._waiting_since[key] = now
            if self._solo and self._solo.room == previous.override_room:
                self._solo.heated = True
        if self._solo and self._solo.room in callers:
            room = rooms[self._solo.room]
            if self._solo.handoff_target != room.handoff_target:
                if boiler_on and room.handoff_target is None and room.target == self._solo.handoff_target:
                    # The expected slot has taken over the same running call.
                    self._solo.handoff_target = None
                else:
                    # A different target must qualify for its own override.
                    self._solo = None
                    self._waiting_since[room.key] = now
        elapsed = {key: int(now - start) for key, start in self._waiting_since.items()}

        # A failed optional opening does not veto a new thermostat request.
        # Keep the original deadline if the valve is still travelling.
        if self._solo and new_callers:
            self._solo.known_groups = {group for group in self._solo.known_groups
                                       if group.isdisjoint(new_callers)}
        self._retry_after = {key: after for key, after in self._retry_after.items()
                             if key in rooms and now < after and key not in confirmed
                             and key not in new_callers and callers}
        for key, started in self._opening_since.items():
            if key not in confirmed and key not in new_callers and now - started >= OPEN_TIMEOUT:
                self._retry_after[key] = now + RETRY_DELAY
        candidates = tuple(sorted((key, watts[key]) for key, room in rooms.items()
                                  if key not in callers and key not in self._retry_after
                                  and watts[key] and room.can_assist()))
        expected_callers = callers.difference(self._retry_after)
        required = minimum_w - sum(watts[key] for key in expected_callers)
        helpers = _choose_helpers(required, candidates) if callers else frozenset()
        # Keep an adequate, equally small group while its valves move or heat.
        if (previous and len(helpers) == len(previous.helpers) and helpers
                and (self._group_opening or (boiler_on and previous.helpers <= confirmed))
                and previous.helpers <= dict(candidates).keys()
                and sum(watts[key] for key in previous.helpers) >= required):
            helpers = previous.helpers
        selected = callers | helpers
        reason = "no_heat_request"
        override = None
        enough_open = bool(callers & confirmed) and sum(watts[key] for key in selected & confirmed) >= minimum_w
        if not enough_open and callers & confirmed:
            # A different eligible combination may already be open. It can
            # serve the whole load immediately without an undersized rescue.
            open_gap = minimum_w - sum(watts[key] for key in callers & confirmed)
            open_candidates = tuple((key, w) for key, w in candidates if key in confirmed)
            available = _choose_helpers(open_gap, open_candidates)
            if available:
                helpers, selected, enough_open = available, callers | available, True
        enough_planned = bool(expected_callers) and sum(watts[key] for key in expected_callers | helpers) >= minimum_w
        if enough_planned:
            reason = "capacity_ready" if enough_open else "waiting_for_capacity_valves"
        elif callers:
            reason = "waiting_for_capacity"

        # A confirmed group takes over immediately. Planned watts alone do
        # not revoke a running override or authorize an ordinary start.
        # The same valves are still moving when a helper becomes a caller.
        # Switching roles must not reset their travel deadline.
        offer = selected if enough_planned else None
        if enough_open or (self._solo and self._solo.room not in callers):
            self._solo = None
        if (self._solo and offer and (new_callers or not self._solo.known_groups)
                and not (self._solo.heated or boiler_on)):
            # Give a viable group a chance before ignition, including rooms
            # that previously failed to open as optional helpers.
            self._solo = None
        if offer and not enough_open and not self._solo and self._group_opening is None:
            self._group_opening = _GroupOpening(now + OPEN_TIMEOUT, set())
        opening_group = False
        continuing = (self._solo and boiler_on and previous and previous.override_room == self._solo.room
                      and self._solo.room in confirmed)
        if self._solo:
            opening_group = self._solo.try_new_group(now, offer)
            if not opening_group or continuing:
                override, reason = self._solo.room, self._solo.reason
        elif callers and not enough_open:
            def temperature_deficit(key):
                room = rooms[key]
                current = finite(room.current)
                target = finite(room.handoff_target if room.handoff_target is not None else room.target)
                return 0 if current is None or target is None else target - current

            cold = {key for key in callers if temperature_deficit(key) > deficit + 1e-6}
            overdue = {key for key in callers if rooms[key].handoff_target is None
                       and now - self._waiting_since[key] >= wait_seconds}
            eligible = cold | overdue
            # The first viable group gets one valve-travel window. A call
            # becoming urgent partway through that window does not restart it.
            group_can_open = offer and self._group_opening and now < self._group_opening.deadline
            if eligible and not group_can_open:
                # Prefer a room able to accept heat, then the longest waiting.
                override = min(eligible, key=lambda k: (k not in confirmed, self._waiting_since[k], -temperature_deficit(k), k))
                reason = "capacity_deficit_override" if override in cold else "capacity_wait_override"
                known = self._group_opening.requested.copy() if self._group_opening else set()
                if offer:
                    # A different group selected at the deadline is already
                    # known. Its presence alone must not interrupt the rescue.
                    known.add(offer)
                self._solo = _SoloOverride(override, reason, known, handoff_target=rooms[override].handoff_target)
        if override:
            # The override identifies who can authorize undersized heat.
            # Other callers still need their own valves open, even when their
            # combined output cannot yet cover the minimum.
            requested = expected_callers | {override}
            if not opening_group:
                gap = minimum_w - sum(watts[key] for key in requested)
                helpers = _partial_helpers(gap, candidates, confirmed,
                                           previous.helpers if previous else frozenset())
            # Do not shed a proven partial helper to make room for a valve
            # that may never open. Re-select the smallest group on confirmation.
            if continuing:
                helpers |= previous.helpers & confirmed & dict(candidates).keys()
            selected = requested | helpers
        if self._solo or not offer or (enough_open and boiler_on):
            self._group_opening = None
        elif self._group_opening:
            self._group_opening.requested.add(offer)
        self._opening_since = {key: self._opening_since.get(key, now) for key in selected - confirmed}
        self._decision = CapacityDecision(callers, selected, helpers, override, reason, minimum_w, watts,
                                          confirmed, elapsed, ceilings, wait_seconds, deficit)
        return self._decision
