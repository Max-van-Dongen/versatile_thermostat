"""Borrow a scheduled-Off thermostat for one admitted shared boiler run."""

from __future__ import annotations

from asyncio import TimerHandle
from dataclasses import dataclass
import logging
import time
from typing import TYPE_CHECKING

from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError

from .chauffage_schedule import PREHEAT_SECONDS, ScheduleHint, has_external_owner, schedule_hint, scheduled_off
from .const import CENTRAL_MODE_AUTO, CENTRAL_MODE_HEAT_ONLY, HVAC_OFF_REASON_MANUAL
from .feature_boiler_capacity import guarded
from .vtherm_hvac_mode import VThermHvacMode_HEAT, VThermHvacMode_OFF

if TYPE_CHECKING:
    from .base_thermostat import BaseThermostat

_LOGGER = logging.getLogger(__name__)
_ACTIVE = "versatile_thermostat.chauffage_borrowed_zones"
_RECHECK_SECONDS = 15


@dataclass
class _Wake:
    key: str
    zone: BaseThermostat
    hint: ScheduleHint
    wanted: bool = True
    pending: bool = False
    retry: TimerHandle | None = None
    pump_path: bool = False
    pump_until: float | None = None


class ScheduledWake:
    """Apply temporary mode changes only to admitted, scheduler-owned Off slots."""

    def __init__(self, hass):
        self.hass = hass
        self._leases = {}
        self._blocked = {}

    def owns(self, key):
        """Keep a pending or closing wake passive, including during coordinator reload."""
        return key in self.hass.data.get(_ACTIVE, {})

    def block_slot(self, key):
        """Stop trying a wake whose real controller or valve rejected this slot."""
        if lease := self._leases.get(key):
            self._blocked[key] = lease.hint.starts_at

    def _may_borrow(self, zone):
        return (zone.is_ready and not guarded(zone)
                and getattr(zone, "is_sleeping", False) is not True
                and getattr(getattr(zone, "lock_manager", None), "is_locked", False) is not True
                and getattr(zone, "last_central_mode", None) in (None, CENTRAL_MODE_AUTO, CENTRAL_MODE_HEAT_ONLY)
                and scheduled_off(self.hass, zone))

    def eligible(self, zone, hint):
        """Only the live scheduler-owned Off room or its own borrowed Heat may join."""
        if (hint is None or hint.action != "preheat" or hint.mode != "heat"
                or self._blocked.get(zone.entity_id) == hint.starts_at or not self._may_borrow(zone)):
            return False
        lease = self._leases.get(zone.entity_id)
        if lease:
            return lease.zone is zone and zone.chauffage_wake_until == lease.hint.starts_at
        return (not self.owns(zone.entity_id) and str(zone.hvac_mode) == "off"
                and getattr(zone, "hvac_off_reason", None) in (None, HVAC_OFF_REASON_MANUAL)
                and str(getattr(getattr(zone, "requested_state", None), "hvac_mode", "off")) == "off")

    def sync(self, zones, requests, now_wall, *, pump_path=None):
        """Reconcile the final admitted preheaters after anchor and capacity checks."""
        self._blocked = {key: end for key, end in self._blocked.items() if end > now_wall}
        for key, lease in list(self._leases.items()):
            hint = requests.get(key)
            lease.pump_until = None
            lease.pump_path = (key == pump_path and zones.get(key) is lease.zone and str(lease.zone.hvac_mode) == "heat"
                               and lease.zone.chauffage_wake_until == lease.hint.starts_at and self._may_borrow(lease.zone))
            selected = (zones.get(key) is lease.zone and hint == lease.hint and now_wall < lease.hint.starts_at
                        and self.eligible(lease.zone, hint))
            lease.wanted = lease.pump_path or selected
            if not lease.wanted:
                self._queue(lease)
        for key, hint in requests.items():
            zone = zones.get(key)
            if (zone is None or key in self._leases or not 0 < hint.starts_at - now_wall <= PREHEAT_SECONDS
                    or not self.eligible(zone, hint)):
                continue
            lease = _Wake(key, zone, hint)
            zone.chauffage_wake_until = hint.starts_at
            self._leases[key] = lease
            self.hass.data.setdefault(_ACTIVE, {})[key] = lease
            self._queue(lease)

    def stop(self, *, pump_path=None, pump_seconds=0):
        """Release borrowed thermostats on unload after any proven pump overrun."""
        for lease in self._leases.values():
            lease.wanted = False
            lease.pump_path = (lease.key == pump_path and pump_seconds > 0
                               and str(lease.zone.hvac_mode) == "heat")
            lease.pump_until = time.monotonic() + pump_seconds if lease.pump_path else None
            self._queue(lease)

    def _queue(self, lease):
        if lease.retry is not None:
            lease.retry.cancel()
            lease.retry = None
        if not lease.pending:
            lease.pending = True
            # Publish the passive valve limit in the caller's current plan
            # before changing HVAC mode (HA otherwise starts tasks eagerly).
            self.hass.async_create_task(self._apply(lease), eager_start=False)

    def _forget(self, lease):
        zone = lease.zone
        key = lease.key
        self._leases.pop(key, None)
        if self.hass.data[_ACTIVE].get(key) is lease:
            self.hass.data[_ACTIVE].pop(key)
        if zone.chauffage_wake_until == lease.hint.starts_at:
            zone.clear_chauffage_wake()
        else:
            # A public climate command took ownership. Do not wake this slot
            # again if its override sensor has not caught up with the command.
            self._blocked[key] = lease.hint.starts_at

    async def _set_mode(self, lease, mode):
        source = self.hass.states.get(lease.hint.sensor)
        parent = source.context if source is not None else Context()
        zone = lease.zone
        zone.async_set_context(Context(parent_id=parent.id))
        # Use the same guarded VTherm entry point as climate.set_hvac_mode.
        # Only external commands clear the marker, including same-value writes.
        await zone.async_set_hvac_mode(mode, _external_command=False)

    async def _apply(self, lease):
        zone, hint = lease.zone, lease.hint
        try:
            platform = getattr(zone, "platform", None)
            if (getattr(zone, "hass", self.hass) is not self.hass
                    or (platform is not None and platform.entities.get(zone.entity_id) is not zone)):
                self._forget(lease)
                return
            now = time.time()
            if (lease.wanted and zone.chauffage_wake_until == hint.starts_at and self.eligible(zone, hint)
                    and schedule_hint(self.hass, zone, now) == hint and str(zone.hvac_mode) == "off"):
                await self._set_mode(lease, VThermHvacMode_HEAT)
                if str(zone.hvac_mode) == "off":
                    self.block_slot(lease.key)
            now = time.time()
            requested = str(getattr(getattr(zone, "requested_state", None), "hvac_mode", zone.hvac_mode))
            if (zone.chauffage_wake_until != hint.starts_at or has_external_owner(self.hass, zone)
                    or requested != "heat"):
                self._forget(lease)
            elif (lease.pump_path and (lease.pump_until is None or time.monotonic() < lease.pump_until)
                  and self._may_borrow(zone)):
                return
            elif (0 <= now - hint.starts_at < _RECHECK_SECONDS and scheduled_off(self.hass, zone)
                    and schedule_hint(self.hass, zone, hint.starts_at - 0.001) == hint):
                # The next-slot timer and the current-slot publication can run
                # in either order. Stay passive for one tick awaiting handoff.
                lease.wanted = False
            elif (not lease.wanted or not self.eligible(zone, hint)
                    or schedule_hint(self.hass, zone, now) != hint):
                # If a window/safety guard forced the effective mode Off, also
                # return the *requested* mode to Off before that guard clears.
                await self._set_mode(lease, VThermHvacMode_OFF)
                if str(getattr(getattr(zone, "requested_state", None), "hvac_mode", zone.hvac_mode)) != "heat":
                    self._forget(lease)
        except HomeAssistantError as exc:
            _LOGGER.warning("Unable to apply Chauffage preheat mode to %s: %s", zone.entity_id, exc)
            self.block_slot(lease.key)
            lease.wanted = False
            if str(getattr(getattr(zone, "requested_state", None), "hvac_mode", zone.hvac_mode)) != "heat":
                self._forget(lease)
        finally:
            lease.pending = False
            if not lease.wanted and self._leases.get(lease.key) is lease and not self.hass.is_stopping:
                # A valve calibration or thermostat lock may temporarily refuse
                # Off, even after the old coordinator has stopped listening.
                delay = _RECHECK_SECONDS
                if lease.pump_until is not None and (remaining := lease.pump_until - time.monotonic()) > 0:
                    delay = min(delay, remaining)
                lease.retry = self.hass.loop.call_later(delay, self._queue, lease)
