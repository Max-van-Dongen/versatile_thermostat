"""Keep a circulation path while the boiler is stopping and its pump runs on."""

from math import ceil


class PumpOverrun:
    """Track actual boiler command transitions independently of room heat requests."""

    def __init__(self, duration):
        self.duration = duration
        self._running = False
        self._until = 0.0
        self._path = None

    def started(self):
        """A positive boiler command may have started the pump."""
        self._running = True
        self._until = 0.0

    def stopped(self, now):
        """Start the clock only after OFF succeeds, once per heating run."""
        if self._running:
            self._until = now + self.duration
            self._running = False

    def circulation_path(self, now):
        """Return the known path while the physical pump may be running."""
        return self._path if self.duration and (self._running or now < self._until) else None

    def retain_path(self, now, boiler_on, commanded, confirmed, eligible, previous_open):
        """Return the valve to keep open in addition to the proposed physical commands.

        For a handoff, keep the old path until another intended path is actually
        open. Only use controllable rooms whose own thermostat permits heating.
        No valve is opened merely because an idle boiler has a pump timer.
        """
        if boiler_on is True:
            self.started()
        if not self.duration:
            self._path = None
            return None

        available = confirmed & eligible
        replacements = confirmed & commanded
        if replacements:
            # A native radiator can already provide circulation without a
            # directive. Never try to hold one against its own controller.
            controllable = replacements & eligible
            if self._path not in controllable:
                self._path = min(controllable, default=None)
            return None

        if not self._running and now >= self._until:
            self._path = None
            return None
        if self._path not in available:
            if available:
                # Prefer a verified path, even if the previous path has gone
                # stale or the coordinator was reloaded during the pump run.
                self._path = min(available & previous_open or available)
            elif self._path not in eligible or self._path not in previous_open:
                self._path = None
        if self._path not in commanded:
            return self._path
        return None

    def diagnostics(self, now):
        remaining = max(0, ceil(self._until - now)) if self.duration else 0
        return {
            "configured_sec": self.duration,
            "active": remaining > 0,
            "remaining_sec": remaining,
            "held_valve": self._path if remaining else None,
        }
