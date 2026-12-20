"""Room temperature silence must stop heating without depending on control ticks."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from homeassistant.components.climate import HVACAction
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed_exact

from custom_components.versatile_thermostat.base_thermostat import BaseThermostat
from custom_components.versatile_thermostat.const import (
    CONF_AUTO_RELOCK_SEC,
    CONF_LOCK_AUTOMATIONS,
    CONF_LOCK_USERS,
    CONF_SAFETY_DELAY_MIN,
    CONF_TEMP_SENSOR,
    CONF_UNDERLYING_LIST,
    DOMAIN,
)
from custom_components.versatile_thermostat.feature_boiler_capacity import available_room
from custom_components.versatile_thermostat.feature_temperature_watchdog import (
    ATTR_TEMPERATURE_WATCHDOG,
    TEMPERATURE_WATCHDOG_TIMEOUT_SEC,
    FeatureTemperatureWatchdog,
)
from custom_components.versatile_thermostat.vtherm_hvac_mode import (
    VThermHvacMode_COOL,
    VThermHvacMode_HEAT,
    VThermHvacMode_OFF,
)
from custom_components.versatile_thermostat.vtherm_state import VThermState

from .commons import MockSwitch, create_thermostat, register_mock_entity


pytestmark = pytest.mark.freeze_time("2026-03-01 12:00:00+00:00")

WATCHDOG_TIMEOUT_SEC = 35 * 60
NOTIFICATIONS = "homeassistant.components.persistent_notification.async_create"
TEMPERATURE_ATTRIBUTES = {"unit_of_measurement": UnitOfTemperature.CELSIUS}


async def advance(hass, freezer, seconds):
    """Run actual HA timers without the usual helper's half-second rounding."""
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()


class WatchdogRoom:
    """Keep observable room state and its real HA events consistent in manager tests."""

    def __init__(self, hass, name, mode, action):
        self.hass = hass
        self.sensor_id = f"sensor.{name}_temperature"
        self.thermostat = MagicMock(spec=BaseThermostat)
        self.thermostat.name = name
        self.thermostat.entity_id = f"climate.{name}"
        self.thermostat.unique_id = f"{name}_unique_id"
        self.thermostat.hass = hass
        self.thermostat.is_ready = True
        self.thermostat.is_inhibited = False
        self.thermostat.cycle_scheduler = None
        self.thermostat.all_underlying_entities = []
        self.thermostat.requested_state = VThermState(mode, 22)
        self.thermostat.current_state = VThermState(mode, 22)
        self.thermostat.vtherm_hvac_mode = mode
        self.thermostat.hvac_mode = str(mode)
        self.thermostat.hvac_action = action
        self.thermostat.current_temperature = 17.0
        self.thermostat.target_temperature = 22.0
        self.thermostat.async_write_ha_state.side_effect = self.write_state
        self.thermostat.update_states = AsyncMock(side_effect=self.apply_requested_state)
        type(self.thermostat).now = PropertyMock(side_effect=dt_util.utcnow)
        self.manager = FeatureTemperatureWatchdog(self.thermostat, hass)
        self.thermostat.temperature_watchdog_manager = self.manager
        type(self.thermostat).is_temperature_sensor_stale = PropertyMock(
            side_effect=lambda: self.manager.is_detected
        )

    def write_state(self, **attributes):
        """Publish the same climate fields a real thermostat exposes."""
        custom = {
            "hvac_action": self.thermostat.hvac_action,
            "current_temperature": self.thermostat.current_temperature,
            "temperature": self.thermostat.target_temperature,
        }
        self.manager.add_custom_attributes(custom)
        self.hass.states.async_set(
            self.thermostat.entity_id,
            str(self.thermostat.vtherm_hvac_mode),
            {**custom, **attributes},
        )

    async def apply_requested_state(self, **_kwargs):
        """Model the normal mode reconciliation without a public service call."""
        mode = self.thermostat.requested_state.hvac_mode
        self.thermostat.current_state.set_hvac_mode(mode)
        self.thermostat.vtherm_hvac_mode = mode
        self.thermostat.hvac_mode = str(mode)
        if mode == VThermHvacMode_OFF:
            self.thermostat.hvac_action = HVACAction.OFF
        self.write_state()
        return True

    async def publish(self, action, mode=None, **attributes):
        """Publish a real action transition, including mode intent when requested."""
        self.thermostat.hvac_action = action
        if mode is not None:
            self.thermostat.requested_state.set_hvac_mode(mode)
            self.thermostat.current_state.set_hvac_mode(mode)
            self.thermostat.vtherm_hvac_mode = mode
            self.thermostat.hvac_mode = str(mode)
        self.write_state(**attributes)
        await self.hass.async_block_till_done()

    async def report(self, value="17.0", *, force_update=False, **attributes):
        """Use StateMachine so unchanged values generate state_reported naturally."""
        self.hass.states.async_set(
            self.sensor_id, value, {**TEMPERATURE_ATTRIBUTES, **attributes},
            force_update=force_update,
        )
        await self.hass.async_block_till_done()

    def saved_state(self):
        attributes = {"hvac_action": self.thermostat.hvac_action}
        self.manager.add_custom_attributes(attributes)
        return State(self.thermostat.entity_id, str(self.thermostat.hvac_mode), attributes)


@pytest.fixture
async def room_factory(hass: HomeAssistant):
    """Always clean up the real timers and all event subscriptions."""
    rooms = []

    async def create(
        name="office", mode=VThermHvacMode_HEAT, action=HVACAction.HEATING,
        restore=None, configured=True, ready=True,
    ):
        room = WatchdogRoom(hass, name, mode, action)
        room.thermostat.is_ready = ready
        rooms.append(room)
        # A cached value is deliberately present before the manager subscribes.
        if hass.states.get(room.sensor_id) is None:
            hass.states.async_set(room.sensor_id, "17.0", TEMPERATURE_ATTRIBUTES)
        room.manager.post_init({CONF_TEMP_SENSOR: room.sensor_id} if configured else {})
        if restore is not None:
            room.manager.restore_state(restore)
        room.write_state()
        await hass.async_block_till_done()
        await room.manager.start_listening()
        await room.manager.refresh_state()
        await hass.async_block_till_done()
        return room

    yield create

    for room in rooms:
        room.manager.stop_listening()
    await hass.async_block_till_done()


async def test_silence_stops_at_exactly_35_minutes_without_a_control_tick(
    hass, freezer, room_factory,
):
    """The independent deadline must fire even if the whole room stops updating."""
    assert TEMPERATURE_WATCHDOG_TIMEOUT_SEC == WATCHDOG_TIMEOUT_SEC
    room = await room_factory()
    state = hass.states.get(room.thermostat.entity_id)
    assert state.attributes[ATTR_TEMPERATURE_WATCHDOG]["timeout_seconds"] == WATCHDOG_TIMEOUT_SEC
    with patch(NOTIFICATIONS, return_value=None) as notify:
        await advance(hass, freezer, 20 * 60)
        assert not room.manager.is_detected
        assert room.thermostat.hvac_action == HVACAction.HEATING
        notify.assert_not_called()

        await advance(hass, freezer, 15 * 60 - 1)
        assert not room.manager.is_detected
        assert room.thermostat.hvac_action == HVACAction.HEATING
        room.thermostat.update_states.assert_not_awaited()
        notify.assert_not_called()

        await advance(hass, freezer, 1)
        assert room.manager.is_detected
        assert room.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF
        room.thermostat.update_states.assert_awaited_once_with(force=True)
        room.thermostat.async_set_hvac_mode.assert_not_called()
        room.thermostat._refresh_central_boiler_active_devices.assert_awaited_once()
        notify.assert_called_once()
        assert room.sensor_id in notify.call_args.args[1]
        assert room.thermostat.name in notify.call_args.args[1]
        assert "35 minutes" in notify.call_args.args[1]
        assert notify.call_args.kwargs["notification_id"]

        # Repeated refreshes and climate publications cannot duplicate the warning.
        await room.manager.refresh_state()
        room.write_state(temperature=23)
        await advance(hass, freezer, 2 * WATCHDOG_TIMEOUT_SEC)
        assert room.manager.is_detected
        notify.assert_called_once()


@pytest.mark.parametrize(("value", "force_update"), [
    ("17.0", False), ("17.1", False), ("17.0", True),
])
async def test_valid_sensor_report_renews_deadline_including_unchanged_values(
    hass, freezer, room_factory, value, force_update,
):
    room = await room_factory()
    original_changed = hass.states.get(room.sensor_id).last_changed
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
    await room.report(value, force_update=force_update)
    reported = hass.states.get(room.sensor_id)
    assert reported.last_reported == dt_util.utcnow()
    if value == "17.0" and not force_update:
        assert reported.last_changed == original_changed
        assert reported.last_updated == original_changed

    await advance(hass, freezer, 1)
    assert not room.manager.is_detected
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 2)
    assert not room.manager.is_detected
    await advance(hass, freezer, 1)
    assert room.manager.is_detected


@pytest.mark.parametrize("event_kind", [
    STATE_UNAVAILABLE, STATE_UNKNOWN, "nan", "inf", "-inf", "not-a-temperature",
    "restored", "removed", "metadata", "climate", "outdoor", "last_seen",
])
async def test_non_measurement_updates_do_not_postpone_timeout(
    hass, freezer, room_factory, event_kind,
):
    room = await room_factory()
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
    if event_kind == "restored":
        await room.report("17.2", restored=True)
    elif event_kind == "removed":
        hass.states.async_remove(room.sensor_id)
    elif event_kind == "metadata":
        await room.report("17.0", battery=99, linkquality=200)
    elif event_kind == "climate":
        await room.publish(HVACAction.HEATING, temperature=23, last_seen=dt_util.utcnow().isoformat())
    elif event_kind == "outdoor":
        hass.states.async_set("sensor.outdoor_temperature", "18", TEMPERATURE_ATTRIBUTES)
    elif event_kind == "last_seen":
        hass.states.async_set("sensor.office_last_seen", dt_util.utcnow().isoformat())
        # Legacy freshness bookkeeping must not substitute for a sensor report.
        room.thermostat.last_temperature_measure = dt_util.utcnow()
    else:
        await room.report(event_kind)
    await hass.async_block_till_done()
    assert not room.manager.is_detected

    await advance(hass, freezer, 1)
    assert room.manager.is_detected
    assert room.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF


@pytest.mark.parametrize(("mode", "action"), [
    (VThermHvacMode_OFF, HVACAction.OFF),
    (VThermHvacMode_HEAT, HVACAction.IDLE),
    (VThermHvacMode_COOL, HVACAction.COOLING),
])
async def test_first_heating_action_starts_a_full_grace_period(
    hass, freezer, room_factory, mode, action,
):
    """An old cached measurement or inactive heat setting is not the start clock."""
    room = await room_factory(mode=mode, action=action)
    await advance(hass, freezer, 7200)
    assert not room.manager.is_detected
    await room.publish(HVACAction.HEATING, mode=VThermHvacMode_HEAT)
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
    assert not room.manager.is_detected
    await advance(hass, freezer, 1)
    assert room.manager.is_detected


async def test_short_idle_does_not_reset_an_expired_heating_deadline(
    hass, freezer, room_factory,
):
    room = await room_factory()
    await advance(hass, freezer, 25 * 60)
    await room.publish(HVACAction.IDLE)
    # Pass the report deadline while staying below the 20-minute idle limit.
    await advance(hass, freezer, 15 * 60)
    assert not room.manager.is_detected
    room.thermostat.update_states.assert_not_awaited()

    await room.publish(HVACAction.HEATING)
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert room.manager.is_detected
    assert room.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF


async def test_a_valid_report_while_idle_protects_the_next_heating_period(
    hass, freezer, room_factory,
):
    room = await room_factory()
    await advance(hass, freezer, 600)
    await room.publish(HVACAction.IDLE)
    await advance(hass, freezer, 600)
    await room.report()
    await advance(hass, freezer, 10 * 60 - 1)
    await room.publish(HVACAction.HEATING)
    assert not room.manager.is_detected
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 10 * 60)
    assert not room.manager.is_detected
    await advance(hass, freezer, 1)
    assert room.manager.is_detected


async def test_actual_off_cancels_the_session_and_a_later_heat_has_a_new_deadline(
    hass, freezer, room_factory,
):
    room = await room_factory()
    with patch(NOTIFICATIONS, return_value=None) as notify:
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
        await room.publish(HVACAction.OFF, mode=VThermHvacMode_OFF)
        await advance(hass, freezer, 7200)
        assert not room.manager.is_detected
        notify.assert_not_called()

        await room.publish(HVACAction.HEATING, mode=VThermHvacMode_HEAT)
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
        assert not room.manager.is_detected
        await advance(hass, freezer, 1)
        assert room.manager.is_detected
        notify.assert_called_once()


async def test_recovery_requires_a_new_valid_report_and_never_resumes_stale_demand(
    hass, freezer, room_factory,
):
    room = await room_factory()
    with patch(NOTIFICATIONS, return_value=None) as notify:
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC)
        first_id = notify.call_args.kwargs["notification_id"]
        assert room.manager.is_detected

        # A schedule or manual command cannot leave a latent heat request behind.
        room.thermostat.requested_state.set_hvac_mode(VThermHvacMode_HEAT)
        await advance(hass, freezer, 1)
        await room.report("17.0", battery=99)
        assert room.manager.is_detected
        await room.report(STATE_UNAVAILABLE)
        assert room.manager.is_detected
        await room.report("17.0", restored=True)
        assert room.manager.is_detected
        await room.report("17.0")
        assert not room.manager.is_detected
        assert room.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF
        assert room.thermostat.hvac_action == HVACAction.OFF
        notify.assert_called_once()
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC)
        assert not room.manager.is_detected

        # A later independent fault reuses the room's notification instead of
        # creating a new permanent notification for every incident.
        await room.publish(HVACAction.HEATING, mode=VThermHvacMode_HEAT)
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC)
        assert room.manager.is_detected
        assert notify.call_count == 2
        assert notify.call_args.kwargs["notification_id"] == first_id


async def test_rooms_keep_independent_deadlines_and_notification_ids(
    hass, freezer, room_factory,
):
    office = await room_factory(name="office")
    bedroom = await room_factory(name="bedroom")
    with patch(NOTIFICATIONS, return_value=None) as notify:
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
        await bedroom.report()
        await advance(hass, freezer, 1)
        assert office.manager.is_detected
        assert not bedroom.manager.is_detected
        assert bedroom.thermostat.requested_state.hvac_mode == VThermHvacMode_HEAT
        bedroom.thermostat.update_states.assert_not_awaited()
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
        assert bedroom.manager.is_detected
        assert notify.call_count == 2
        assert len({call.kwargs["notification_id"] for call in notify.call_args_list}) == 2


async def test_reload_preserves_the_original_silence_deadline(
    hass, freezer, room_factory,
):
    room = await room_factory()
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 10)
    saved = room.saved_state()
    room.manager.stop_listening()
    replacement = await room_factory(restore=saved)
    await advance(hass, freezer, 9)
    assert not replacement.manager.is_detected
    await advance(hass, freezer, 1)
    assert replacement.manager.is_detected
    room.thermostat.update_states.assert_not_awaited()


@pytest.mark.parametrize("gap_update", ["changed_value", "same_value", "metadata_only"])
async def test_reload_accounts_for_real_reports_during_the_subscription_gap(
    hass, freezer, room_factory, gap_update,
):
    """Use the sensor's measurement evidence, not setup or metadata timestamps."""
    room = await room_factory()
    await advance(hass, freezer, 600)
    await room.report()
    await advance(hass, freezer, 10 * 60 - 10)
    saved = room.saved_state()
    room.manager.stop_listening()

    await advance(hass, freezer, 5)
    if gap_update == "changed_value":
        await room.report("17.5")
    elif gap_update == "same_value":
        await room.report()
    else:
        await room.report(battery=99)
    await advance(hass, freezer, 5)
    replacement = await room_factory(restore=saved)

    # The pre-unload report is now 10 minutes old.
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 10 * 60 - 1)
    assert not replacement.manager.is_detected
    await advance(hass, freezer, 1)
    if gap_update == "metadata_only":
        assert replacement.manager.is_detected
    else:
        assert not replacement.manager.is_detected
        # A real report arrived 5 seconds before reload, 595 seconds later
        # than the pre-unload report. Its own deadline moves by that interval.
        await advance(hass, freezer, 595 - 1)
        assert not replacement.manager.is_detected
        await advance(hass, freezer, 1)
        assert replacement.manager.is_detected


async def test_reload_preserves_latched_fault_until_a_fresh_report(
    hass, freezer, room_factory,
):
    room = await room_factory()
    with patch(NOTIFICATIONS, return_value=None) as notify:
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC)
        saved = room.saved_state()
        room.manager.stop_listening()
        replacement = await room_factory(
            mode=VThermHvacMode_OFF, action=HVACAction.OFF, restore=saved,
        )
        assert replacement.manager.is_detected
        assert replacement.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF
        await advance(hass, freezer, 3600)
        assert replacement.manager.is_detected
        notify.assert_called_once()
        await replacement.report()
        assert not replacement.manager.is_detected
        assert replacement.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF
        assert replacement.thermostat.hvac_action == HVACAction.OFF


async def test_report_during_not_ready_restore_defers_recovery_and_discards_saved_heat(
    hass, freezer, room_factory,
):
    """Recovery must wait until restoring the old requested mode has finished."""
    room = await room_factory()
    await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC)
    assert room.manager.is_detected
    saved = room.saved_state()
    room.manager.stop_listening()
    replacement = await room_factory(
        mode=VThermHvacMode_OFF, action=HVACAction.OFF, restore=saved, ready=False,
    )

    await advance(hass, freezer, 1)
    await replacement.report("17.1")
    assert replacement.manager.is_detected
    replacement.thermostat.update_states.assert_not_awaited()

    # Startup restores requested state after managers have subscribed. A heat
    # request restored here must not survive the pending fresh-report recovery.
    replacement.thermostat.requested_state.set_hvac_mode(VThermHvacMode_HEAT)
    replacement.thermostat.is_ready = True
    await replacement.manager.refresh_state()
    await hass.async_block_till_done()
    assert not replacement.manager.is_detected
    assert replacement.thermostat.requested_state.hvac_mode == VThermHvacMode_OFF
    assert replacement.thermostat.vtherm_hvac_mode == VThermHvacMode_OFF
    assert replacement.thermostat.hvac_action == HVACAction.OFF


@pytest.mark.parametrize("already_tripped", [False, True])
async def test_unload_removes_timer_and_sensor_and_climate_listeners(
    hass, freezer, room_factory, already_tripped,
):
    room = await room_factory()
    if already_tripped:
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC)
    room.manager.stop_listening()
    assert not room.manager._active_listener
    room.thermostat.update_states.reset_mock()
    with patch(NOTIFICATIONS, return_value=None) as notify:
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC + 1)
        await room.report("17.1")
        await room.publish(HVACAction.HEATING, mode=VThermHvacMode_HEAT)
        await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC + 1)
        assert room.manager.is_detected is already_tripped
        room.thermostat.update_states.assert_not_awaited()
        notify.assert_not_called()


async def test_no_sensor_configuration_creates_no_watchdog(
    hass, freezer, room_factory,
):
    room = await room_factory(configured=False)
    assert not room.manager.is_configured
    assert not room.manager._active_listener
    await advance(hass, freezer, 3600)
    assert not room.manager.is_detected
    room.thermostat.update_states.assert_not_awaited()


@pytest.mark.parametrize("mode", ["heat", "off"])
def test_stale_room_is_not_a_boiler_capacity_helper_even_with_recent_legacy_freshness(mode):
    """A last_seen update cannot restore eligibility while the fault is latched."""
    now = dt_util.utcnow()
    room = SimpleNamespace(
        is_ready=True, hvac_mode=mode, target_temperature=22,
        current_temperature=17, last_temperature_measure=now,
        temperature_unit=UnitOfTemperature.CELSIUS, is_temperature_sensor_stale=False,
    )
    assert available_room(room, now.timestamp(), allow_scheduled_off=True)
    room.is_temperature_sensor_stale = True
    assert not available_room(room, now.timestamp(), allow_scheduled_off=True)


async def create_heating_switch_room(hass, switches):
    """Start a real thermostat with full demand and the supplied real HA switches."""
    hass.states.async_set("sensor.watchdog_room_temperature", "15", TEMPERATURE_ATTRIBUTES)
    hass.states.async_set("sensor.watchdog_outdoor_temperature", "10", TEMPERATURE_ATTRIBUTES)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Watchdog room",
        unique_id="watchdog_real_room",
        data={
            "name": "Watchdog room",
            "thermostat_type": "thermostat_over_switch",
            CONF_TEMP_SENSOR: "sensor.watchdog_room_temperature",
            "external_temperature_sensor_entity_id": "sensor.watchdog_outdoor_temperature",
            "cycle_min": 5,
            "temp_min": 7,
            "temp_max": 30,
            "use_window_feature": False,
            "use_motion_feature": False,
            "use_power_feature": False,
            "use_presence_feature": False,
            CONF_UNDERLYING_LIST: [switch.entity_id for switch in switches],
            "proportional_function": "tpi",
            "tpi_coef_int": 0.3,
            "tpi_coef_ext": 0.01,
            "minimal_activation_delay": 0,
            "minimal_deactivation_delay": 0,
            CONF_SAFETY_DELAY_MIN: 60,
            CONF_LOCK_USERS: True,
            CONF_LOCK_AUTOMATIONS: True,
            CONF_AUTO_RELOCK_SEC: 0,
        },
    )
    entity = await create_thermostat(hass, entry, "climate.watchdog_room")
    await entity.async_set_temperature(temperature=22)
    await entity.async_set_hvac_mode(VThermHvacMode_HEAT)
    await hass.async_block_till_done()
    assert entity.is_ready
    assert all(switch.is_on for switch in switches)
    assert entity.hvac_action == HVACAction.HEATING
    return entry, entity


@pytest.mark.parametrize("locked", [False, True])
async def test_timeout_turns_off_real_switch_and_recovery_keeps_requested_off(
    hass, freezer, fake_underlying_switch, locked,
):
    """Exercise the normal thermostat, actuator, state guard and user lock together."""
    entry, entity = await create_heating_switch_room(hass, [fake_underlying_switch])
    try:
        assert entity.temperature_watchdog_manager.is_configured
        entity.lock_manager.change_lock_state(locked)

        with patch(NOTIFICATIONS, return_value=None) as notify:
            await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
            assert fake_underlying_switch.is_on
            assert not entity.is_temperature_sensor_stale
            await advance(hass, freezer, 1)
            assert entity.is_temperature_sensor_stale
            assert entity.hvac_mode == "off"
            assert entity.requested_state.hvac_mode == VThermHvacMode_OFF
            assert not fake_underlying_switch.is_on
            assert hass.states.get(fake_underlying_switch.entity_id).state == "off"
            assert hass.states.get(entity.entity_id).attributes[ATTR_TEMPERATURE_WATCHDOG]["tripped"]
            assert entity.lock_manager.is_locked is locked
            notify.assert_called_once()

            # A turn_on already queued by an old cycle or keepalive must also
            # obey the fault, independently of thermostat state reconciliation.
            underlying = entity.all_underlying_entities[0]
            assert await underlying.turn_on() is False
            await hass.async_block_till_done()
            assert not fake_underlying_switch.is_on

            # A queued internal heat request is denied by the actual StateManager,
            # even if a schedule bypasses the public user command lock.
            entity.requested_state.set_hvac_mode(VThermHvacMode_HEAT)
            await entity.update_states(force=True)
            assert entity.hvac_mode == "off"
            assert not fake_underlying_switch.is_on

            await advance(hass, freezer, 1)
            hass.states.async_set("sensor.watchdog_room_temperature", "15", TEMPERATURE_ATTRIBUTES)
            await hass.async_block_till_done()
            assert not entity.is_temperature_sensor_stale
            assert entity.requested_state.hvac_mode == VThermHvacMode_OFF
            assert entity.hvac_mode == "off"
            assert not fake_underlying_switch.is_on
            notify.assert_called_once()
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    assert not entity.temperature_watchdog_manager._active_listener


@pytest.mark.parametrize("cancel_raises", [False, True])
async def test_failed_off_still_stops_other_actuators_and_cancels_the_old_cycle(
    hass, freezer, fake_underlying_switch, cancel_raises,
):
    """One unreachable heater cannot prevent the remaining safety stop attempts."""
    healthy_switches = [
        MockSwitch(hass, "watchdog_second", "Watchdog second heater"),
        MockSwitch(hass, "watchdog_third", "Watchdog third heater"),
    ]
    for switch in healthy_switches:
        await register_mock_entity(hass, switch, SWITCH_DOMAIN)
    switches = [fake_underlying_switch, *healthy_switches]
    entry, entity = await create_heating_switch_room(hass, switches)
    scheduler = entity.cycle_scheduler
    original_service_call = hass.services.async_call
    off_attempts = []
    off_fails = True

    async def service_with_failed_heater(_registry, domain, service, service_data=None, *args, **kwargs):
        if domain == SWITCH_DOMAIN and service == "turn_off":
            heater_id = service_data["entity_id"]
            off_attempts.append(heater_id)
            if off_fails and heater_id == fake_underlying_switch.entity_id:
                raise HomeAssistantError("Heater relay OFF delivery failed")
        return await original_service_call(domain, service, service_data, *args, **kwargs)

    cancel_cycle = AsyncMock(
        wraps=scheduler.cancel_cycle,
        side_effect=RuntimeError("Cycle-end callback failed") if cancel_raises else None,
    )
    try:
        assert scheduler.is_cycle_running
        assert not entity.is_inhibited
        with (
            patch("homeassistant.core.ServiceRegistry.async_call", new=service_with_failed_heater),
            patch.object(scheduler, "cancel_cycle", new=cancel_cycle),
            patch.object(entity, "_refresh_central_boiler_active_devices", new_callable=AsyncMock) as refresh_central,
            patch(NOTIFICATIONS, return_value=None) as notify,
        ):
            await advance(hass, freezer, WATCHDOG_TIMEOUT_SEC - 1)
            assert not entity.is_temperature_sensor_stale
            assert all(switch.is_on for switch in switches)
            await advance(hass, freezer, 1)
            assert entity.is_temperature_sensor_stale
            assert entity.requested_state.hvac_mode == VThermHvacMode_OFF
            assert fake_underlying_switch.is_on
            assert all(not switch.is_on for switch in healthy_switches)
            assert set(off_attempts) == {switch.entity_id for switch in switches}
            assert not scheduler.is_cycle_running
            assert scheduler._tick_unsub is None
            assert scheduler._cycle_end_unsub is None
            refresh_central.assert_awaited()
            assert not entity.is_inhibited
            assert hass.states.get(entity.entity_id).attributes[ATTR_TEMPERATURE_WATCHDOG]["shutdown_failed"] is True
            notify.assert_called_once()
            warning = notify.call_args.args[1].lower()
            assert "35 minutes" in warning
            assert "fail" in warning or "could not" in warning
            assert "off" in warning or "stop" in warning

            # Fresh temperature alone does not clear an unconfirmed actuator stop.
            await advance(hass, freezer, 1)
            hass.states.async_set("sensor.watchdog_room_temperature", "15", TEMPERATURE_ATTRIBUTES)
            await hass.async_block_till_done()
            assert entity.is_temperature_sensor_stale
            assert fake_underlying_switch.is_on
            assert all(not switch.is_on for switch in healthy_switches)
            assert entity.requested_state.hvac_mode == VThermHvacMode_OFF

            # A later report can clear the latch after OFF delivery succeeds.
            off_fails = False
            cancel_cycle.side_effect = None
            await advance(hass, freezer, 1)
            hass.states.async_set("sensor.watchdog_room_temperature", "15", TEMPERATURE_ATTRIBUTES)
            await hass.async_block_till_done()
            assert not entity.is_temperature_sensor_stale
            assert entity.requested_state.hvac_mode == VThermHvacMode_OFF
            assert all(not switch.is_on for switch in switches)
            assert not scheduler.is_cycle_running
            assert not entity.is_inhibited
            assert hass.states.get(entity.entity_id).attributes[ATTR_TEMPERATURE_WATCHDOG]["shutdown_failed"] is False
            notify.assert_called_once()
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
