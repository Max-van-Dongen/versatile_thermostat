"""Stop a room whose temperature source stops reporting during heating."""

import asyncio
from datetime import datetime, timedelta
import math

from homeassistant.components import persistent_notification
from homeassistant.components.climate import HVACAction
from homeassistant.const import EVENT_STATE_REPORTED
from homeassistant.core import Event, State, callback
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.util import dt as dt_util
from vtherm_api.log_collector import get_vtherm_logger

from .base_manager import BaseFeatureManager
from .const import CONF_TEMP_SENSOR
from .vtherm_hvac_mode import VThermHvacMode_OFF

_LOGGER = get_vtherm_logger(__name__)
TEMPERATURE_WATCHDOG_TIMEOUT_SEC = 35 * 60
_REPORT_TIMEOUT = timedelta(seconds=TEMPERATURE_WATCHDOG_TIMEOUT_SEC)
_SESSION_IDLE_LIMIT = timedelta(minutes=20)
ATTR_TEMPERATURE_WATCHDOG = "temperature_watchdog"


class FeatureTemperatureWatchdog(BaseFeatureManager):
    """Use a separate report clock, independent of thermostat and device activity.

    A heating session gets 35 minutes for its first report. Each valid report
    renews that deadline. Brief idle periods do not start a new grace period,
    but 20 continuous minutes without heating end the old session.
    A timeout disables the room until its sensor reports again, and recovery
    leaves its requested mode OFF so stale demand cannot resume by itself.
    """

    def __init__(self, vtherm, hass):
        super().__init__(vtherm, hass)
        self._sensor_entity_id = None
        self._heating_started_at: datetime | None = None
        self._inactive_since: datetime | None = None
        self._last_valid_report: datetime | None = None
        self._deadline: datetime | None = None
        self._tripped_at: datetime | None = None
        self._detected = False
        self._shutdown_failed = False
        self._running = False
        self._restored = False
        self._cancel_timer = None
        self._timer_generation = 0
        self._transition_lock = asyncio.Lock()

    def post_init(self, entry_infos):
        self._sensor_entity_id = entry_infos.get(CONF_TEMP_SENSOR)

    @property
    def is_configured(self):
        return bool(self._sensor_entity_id)

    @property
    def is_detected(self):
        return self._detected

    async def start_listening(self):
        self.stop_listening()
        if not self.is_configured:
            return
        self._running = True
        self._restore_missed_report()
        self.add_listener(async_track_state_change_event(
            self.hass, [self._sensor_entity_id], self._sensor_reported,
        ))
        self.add_listener(async_track_state_report_event(
            self.hass, [self._sensor_entity_id], self._sensor_reported,
        ))
        self.add_listener(async_track_state_change_event(
            self.hass, [self._vtherm.entity_id], self._room_changed,
        ))
        await self.refresh_state()

    @callback
    def _restore_missed_report(self):
        """Account for a report arriving between unload and subscribing again.

        A saved fault still requires a new callback to recover. For an active
        saved session use the source's actual timestamps, never the setup time.
        Metadata-only updates must not become fresh temperatures on reload.
        """
        if self._detected or self._heating_started_at is None or self._deadline is None:
            return
        state = self.hass.states.get(self._sensor_entity_id)
        if not self._valid_temperature(state):
            return
        reported = state.last_changed
        if state.last_reported > state.last_updated:
            reported = state.last_reported
        if (reported > dt_util.utcnow() or reported < self._heating_started_at
                or (self._last_valid_report and reported <= self._last_valid_report)):
            return
        self._last_valid_report = reported
        self._deadline = reported + _REPORT_TIMEOUT

    def stop_listening(self):
        self._running = False
        self._cancel_deadline()
        super().stop_listening()

    @staticmethod
    def _valid_temperature(state):
        if state is None or state.attributes.get("restored"):
            return False
        try:
            return math.isfinite(float(state.state))
        except (TypeError, ValueError):
            return False

    @callback
    def _sensor_reported(self, event: Event):
        if not self._running:
            return
        state = event.data.get("new_state")
        if not self._valid_temperature(state):
            return
        old_state = event.data.get("old_state")
        if (event.event_type != EVENT_STATE_REPORTED and self._valid_temperature(old_state)
                and old_state.state == state.state and old_state.attributes != state.attributes):
            # Battery, link quality and other metadata can change while the
            # cached temperature stays frozen. This is not measurement evidence.
            return
        # Snapshot the timestamp: HA mutates State.last_reported in place for
        # unchanged reports. Generic last_seen and climate writes never enter here.
        reported = (event.data.get("last_reported")
                    if event.event_type == EVENT_STATE_REPORTED else state.last_updated)
        if not isinstance(reported, datetime) or reported.tzinfo is None:
            return
        now = dt_util.utcnow()
        if reported > now or (self._last_valid_report and reported <= self._last_valid_report):
            return
        self._last_valid_report = reported
        if self._detected:
            self.hass.async_create_task(self._recover())
        elif self._heating_started_at:
            self._deadline = max(reported, self._heating_started_at) + _REPORT_TIMEOUT
            self._arm_deadline()
        self._publish()

    @callback
    def _room_changed(self, _event):
        if self._running:
            self._track_heating()

    def _heating(self):
        return self._vtherm.hvac_action == HVACAction.HEATING

    @callback
    def _track_heating(self):
        if not self._running or not self._vtherm.is_ready or self._detected:
            return
        if str(self._vtherm.vtherm_hvac_mode) in ("off", "sleep", "cool", "fan_only", "dry"):
            if self._heating_started_at is not None:
                self._end_session()
            return
        now = dt_util.utcnow()
        if not self._heating():
            if self._heating_started_at is None:
                self._cancel_deadline()
                return
            if self._inactive_since is None:
                self._inactive_since = now
                self._publish()
            if now >= self._inactive_since + _SESSION_IDLE_LIMIT:
                self._end_session()
                return
            self._arm_deadline()
            return
        changed = self._inactive_since is not None
        if self._inactive_since is not None and now >= self._inactive_since + _SESSION_IDLE_LIMIT:
            # A settled room is starting a new run, even if its HVAC mode stayed
            # Heat overnight. Never reuse that earlier run's expired deadline.
            self._heating_started_at = self._deadline = None
        self._inactive_since = None
        if self._heating_started_at is None:
            self._heating_started_at = now
            self._deadline = self._heating_started_at + _REPORT_TIMEOUT
            changed = True
        if changed:
            self._publish()
        self._arm_deadline()

    @callback
    def _end_session(self):
        self._heating_started_at = self._inactive_since = self._deadline = None
        self._cancel_deadline()
        self._publish()

    @callback
    def _cancel_deadline(self):
        self._timer_generation += 1
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None

    @callback
    def _arm_deadline(self):
        self._cancel_deadline()
        if not self._running or self._detected or self._deadline is None:
            return
        inactive = not self._heating()
        if inactive:
            if self._inactive_since is None:
                return
            deadline = self._inactive_since + _SESSION_IDLE_LIMIT
        else:
            deadline = self._deadline
        generation = self._timer_generation

        async def expired(_now):
            if generation != self._timer_generation:
                return
            self._cancel_timer = None
            if inactive:
                # Check the live action too: a new run and this expiry may be
                # queued together. A long idle must grant the new run its grace.
                self._track_heating()
            else:
                await self._trip(generation)

        self._cancel_timer = async_track_point_in_utc_time(
            self.hass, expired, max(deadline, dt_util.utcnow()),
        )

    async def refresh_state(self):
        if not self._running or not self._vtherm.is_ready:
            return False
        if self._detected:
            # Also overwrite a restored or scheduled request while the fault is
            # latched. StateManager independently prevents helper wake commands.
            self._vtherm.requested_state.set_hvac_mode(VThermHvacMode_OFF)
            self._vtherm.requested_state.force_changed()
            await self._recover()
        else:
            self._track_heating()
        return False

    async def _disable_room(self):
        # Public turn_off/set_hvac_mode can be refused by the user lock. A safety
        # stop must go through state reconciliation without that UI restriction.
        self._vtherm.requested_state.set_hvac_mode(VThermHvacMode_OFF)
        self._vtherm.requested_state.force_changed()
        self._vtherm.stop_recalculate_later()
        scheduler = self._vtherm.cycle_scheduler
        if scheduler:
            try:
                await scheduler.cancel_cycle()
            except Exception:  # A plugin callback must not leave the old cycle running.
                _LOGGER.exception("%s - could not cancel the old heating cycle", self._vtherm)
                scheduler.shutdown()
        try:
            await self._vtherm.update_states(force=True)
        except Exception:
            self._shutdown_failed = True
            _LOGGER.exception("%s - temperature watchdog could not reconcile Off", self._vtherm)
            # One failed actuator must not skip the remaining ones. These
            # existing methods send OFF without trusting the cached device state;
            # they do not acquire or clear a plugin's inhibition ownership.
            await self._stop_underlyings()
        finally:
            try:
                await self._vtherm._refresh_central_boiler_active_devices()
            except Exception:
                self._shutdown_failed = True
                _LOGGER.exception("%s - temperature watchdog could not refresh boiler demand", self._vtherm)

    async def _stop_underlyings(self):
        success = True
        for under in self._vtherm.all_underlying_entities:
            try:
                await under.async_inhibition_stop()
            except Exception:
                success = False
                _LOGGER.exception("%s - temperature watchdog could not send Off", under)
        return success

    async def _trip(self, generation):
        async with self._transition_lock:
            if (not self._running or generation != self._timer_generation
                    or self._detected or not self._heating() or self._deadline is None
                    or dt_util.utcnow() < self._deadline):
                return
            self._detected = True
            self._shutdown_failed = False
            self._tripped_at = dt_util.utcnow()
            self._cancel_deadline()
            timeout_minutes = TEMPERATURE_WATCHDOG_TIMEOUT_SEC // 60
            _LOGGER.warning("%s - disabling heating: %s has not reported a valid temperature for %d minutes",
                            self._vtherm, self._sensor_entity_id, timeout_minutes)
            try:
                await self._disable_room()
            finally:
                # The guard stays latched even if an underlying command fails.
                self._publish()
                persistent_notification.async_create(
                    self.hass,
                    f"Heating for **{self._vtherm.name}** has been disabled because "
                    f"its temperature sensor (`{self._sensor_entity_id}`) has not "
                    f"reported a valid temperature for {timeout_minutes} minutes during heating.\n\n"
                    "Check the sensor and its connection. After a new valid reading "
                    "arrives, the room remains off until you or its schedule turn "
                    "heating on again. Other rooms keep their own heating settings."
                    + ("\n\n**An OFF command or boiler demand refresh failed. "
                       "Check this room's heating device now; physical shutdown "
                       "has not been confirmed.**" if self._shutdown_failed else ""),
                    title=(f"Heating stop needs attention: {self._vtherm.name}"
                           if self._shutdown_failed else f"Heating stopped: {self._vtherm.name}"),
                    notification_id=f"vtherm_temperature_watchdog_{self._vtherm.unique_id}",
                )

    async def _recover(self):
        async with self._transition_lock:
            if (not self._running or not self._vtherm.is_ready
                    or not self._detected or not self._last_valid_report
                    or (self._tripped_at and self._last_valid_report <= self._tripped_at)):
                return
            if self._shutdown_failed:
                if not await self._stop_underlyings():
                    return
                self._shutdown_failed = False
                await self._disable_room()
                if self._shutdown_failed:
                    return
                # The forced stop succeeded. Sensor recovery may now clear the
                # guard, but still must not restart this room's old heat request.
            # Discard any heat request received while the source was stale.
            self._vtherm.requested_state.set_hvac_mode(VThermHvacMode_OFF)
            self._vtherm.requested_state.force_changed()
            self._detected = False
            self._heating_started_at = self._inactive_since = self._deadline = None
            self._cancel_deadline()
            await self._vtherm.update_states(force=True)
            self._publish()

    @callback
    def _publish(self):
        if self._running and self._vtherm.is_ready:
            self._vtherm.update_custom_attributes()
            self._vtherm.async_write_ha_state()

    def restore_state(self, old_state: State | None):
        if self._restored:
            return
        self._restored = True
        saved = old_state.attributes.get(ATTR_TEMPERATURE_WATCHDOG, {}) if old_state else {}
        if not isinstance(saved, dict) or saved.get("sensor_entity_id") != self._sensor_entity_id:
            return
        self._detected = saved.get("tripped") is True
        self._shutdown_failed = saved.get("shutdown_failed") is True
        for field in ("heating_started_at", "inactive_since", "last_valid_report", "deadline", "tripped_at"):
            value = saved.get(field)
            parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
            if parsed and parsed.tzinfo is not None:
                setattr(self, f"_{field}", parsed)
        if (not self._detected and "inactive_since" not in saved
                and old_state.attributes.get("hvac_action") in (HVACAction.OFF, HVACAction.IDLE)):
            # Older versions kept inactive sessions indefinitely and recorded no
            # pause start. Discard only that untripped inactive session on upgrade;
            # active heating deadlines and latched faults must survive a reload.
            self._heating_started_at = self._deadline = None
        if (not self._detected and self._heating_started_at is not None
                and saved.get("timeout_seconds") != TEMPERATURE_WATCHDOG_TIMEOUT_SEC):
            # Apply the new timeout to the original session, counting time
            # already spent waiting for a report before the upgrade.
            anchor = self._heating_started_at
            if self._last_valid_report and self._last_valid_report > anchor:
                anchor = self._last_valid_report
            self._deadline = anchor + _REPORT_TIMEOUT

    def add_custom_attributes(self, extra_state_attributes):
        attributes = {
            "sensor_entity_id": self._sensor_entity_id,
            "timeout_seconds": TEMPERATURE_WATCHDOG_TIMEOUT_SEC,
            "tripped": self._detected,
            "shutdown_failed": self._shutdown_failed,
        }
        for field in ("heating_started_at", "inactive_since", "last_valid_report", "deadline", "tripped_at"):
            value = getattr(self, f"_{field}")
            attributes[field] = value.isoformat() if value else None
        extra_state_attributes[ATTR_TEMPERATURE_WATCHDOG] = attributes
