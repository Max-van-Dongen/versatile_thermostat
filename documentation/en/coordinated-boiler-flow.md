# Coordinated boiler flow and SmartPI valves

This custom fork adds **opt-in heating-water temperature control**. Install the
matching [SmartPI fork](https://github.com/Max-van-Dongen/vtherm_smartpi) as well.
The integration domains, existing entities and saved SmartPI models are retained.
This is a custom implementation, not an upstream VTherm release.

## What it does

With full-open pulses enabled, eligible rooms call for heat at the lower edge of
their temperature bands. Each calling valve opens fully and VTherm requests the
configured maximum flow temperature once a valve confirms it is open. As rooms
approach their upper limits they stop calling independently and coast on radiator heat.
The last room can leave its valve open between calls.

With pulses disabled, SmartPI calculates each room's heat demand and VTherm
chooses a shared water temperature for proportional valve control.

- Lower demand lowers flow temperature, down to the configured minimum.
- Higher demand raises it, up to the calibration reference.
- The most demanding room wins; demands are not averaged across rooms.
- Room-temperature deficits do not independently force reference temperature:
  SmartPI already includes them in its calculated heat demand. A stable room
  controller can therefore request cooler water while recovering toward target.
- Active bootstrap/calibration and incompatible active controllers also request
  the reference temperature.
- The controller sends the calculated setpoint directly in either direction
  within the number entity's allowed range and step size.
- Each new heating cycle starts directly at its current calculated temperature.
  A low-demand restart after an overshoot does not first heat the water to the
  reference. The same applies to the first activation with an already learned
  SmartPI model. Calibration, high demand and other reference overrides still win.
- The setpoint is reasserted every 60 seconds while heating. Zero-demand OFF
  commands and the existing activation delay remain effective. There is no new
  minimum-on time keeping the boiler running after the valves close.

The feature controls **central-heating water**, not domestic hot water or room
temperature. It requires a writable Celsius `number` entity for the boiler flow
setpoint. Existing activation/deactivation services still enable/disable heating.

## Install the two forks

1. Back up Home Assistant, including configuration and `.storage`, to preserve
   the existing integration settings and SmartPI calibration.
2. Download the default branches:
   [VTherm ZIP](https://github.com/Max-van-Dongen/versatile_thermostat/archive/refs/heads/main.zip)
   and [SmartPI ZIP](https://github.com/Max-van-Dongen/vtherm_smartpi/archive/refs/heads/master.zip).
3. From each ZIP, copy its corresponding `custom_components/versatile_thermostat`
   or `custom_components/vtherm_smartpi` directory over that directory under your
   Home Assistant configuration. Keep the directory names unchanged. Do not
   create a second copy of either integration under another name.
4. Restart Home Assistant. Keep the existing integrations and thermostat entries;
   do not delete/recreate them.
5. Prevent HACS from replacing these directories with upstream updates while
   using the forks. These source ZIPs are sufficient for manual installation;
   a GitHub release asset is not required.

The paired implementation is tested with Home Assistant 2026.11.0. The SmartPI
upstream regression suite is additionally run against its pinned 2026.8.2 test
environment. This fork is based on VTherm 10.6.6 and SmartPI 0.6.6.

## Startup and temperature updates

VTherm counts active devices when it starts or reloads. If heat demand ends
during the boiler activation delay, the next request waits the full delay again.
When device temperature synchronization is enabled, VTherm refreshes a stable
room reading on the first control cycle after 30 minutes. An offline number
entity can catch up on a later cycle without blocking the other devices.

### Room temperature report watchdog

Every room with a configured temperature sensor has its own watchdog, even when
coordinated boiler flow is disabled. VTherm **10.6.6.post30** increases the
sensor report timeout from 20 to **35 minutes**.

- The first `heating` action starts a 35-minute deadline. An old cached sample
  does not take away this first grace period.
- Each valid report from the configured room sensor restarts the 35-minute
  timer, even if the temperature is unchanged. Thermostat publications, target
  or preset changes, outdoor readings and a separate device `last_seen` do not count.
- A same-value sensor update that only changes metadata does not count. Neither
  do missing, `unknown`, `unavailable`, nonfinite or explicitly restored readings.
- If the deadline expires while heating, VTherm sets that room's requested mode
  to **Off** and applies the ordinary underlying shutdown commands, including when
  the room's user controls are locked. The room is also excluded from capacity
  helpers, scheduled preheating and old pulse openings while the fault is active.
- Home Assistant receives a persistent notification naming the room and sensor.
  A stable notification ID avoids repeated warnings for the same fault. This is
  in-app notification. It does not configure a mobile push service.
- If a shutdown command fails, VTherm still cancels the old heating cycle and
  attempts to stop the other actuators. The warning explicitly says that physical
  shutdown has not been confirmed. The fault stays active until a fresh report
  arrives and the failed shutdown can be retried successfully.
- A fresh valid report clears the fault but leaves the requested mode Off. A
  subsequent user or schedule command can resume heating. A heat request made
  while the fault was active is not replayed automatically on recovery.

Brief idle intervals preserve the report deadline. If the deadline passes while
the room is idle, the watchdog stops heating when the same session resumes.
**20 continuous minutes without heating** end that session, even if the thermostat
stays in Heat mode. The next heating action gets a full 35 minutes for its first
report. Repeated thermostat writes, sensor reports and changes between `idle`
and `off` actions do not restart the inactivity clock. A morning start therefore
gets a fresh deadline, while short pauses cannot reset the watchdog.

Switching the room's mode Off also ends its heating session immediately. The
deadline, inactivity start and fault are restored across a reload or restart.
Unloading cancels the listeners and timer. When upgrading an active session,
VTherm counts the 35 minutes from the heating start or the last valid report,
whichever came later. Existing faults stay active until a valid report arrives.
On upgrade from post28, VTherm discards an untripped inactive session without an
inactivity timestamp. Other rooms keep their own requests and ordinary boiler
coordination.

The thermostat's `temperature_watchdog` attributes expose the source sensor,
timeout, heating start, inactivity start, last valid report, deadline, fault
time and any shutdown failure. Its off reason is
`hvac_off_temperature_sensor_timeout` while the fault is active.

The watchdog observes reports reaching Home Assistant's state machine. An MQTT
integration can suppress identical payloads before writing a state. If stable
values need to count as live reports, the source MQTT sensor must publish those
updates, for example with `force_update` enabled. VTherm does not change that
sensor configuration. A template periodically republishing a cached temperature
is also not proof of a new physical measurement.

## Configure

In **VTherm's central configuration > Central boiler**, enable coordinated boiler
flow. The feature is disabled by default.

| Setting | Meaning |
| --- | --- |
| Boiler water flow setpoint | The boiler's Celsius `number` entity, not a TRV opening or room-temperature helper. |
| Actual boiler flow sensor | Optional Celsius supply-water sensor. Sensors without a temperature device class are also selectable. A configured sensor must report within 10 minutes. |
| Minimum flow | Software lower bound, default 35 C. Use a value appropriate for your boiler and emitters. |
| Maximum and reference | Set **both to the fixed flow temperature at which your present SmartPI model learned**, e.g. both 65 C or both 50 C. They must match in this implementation. |
| Target valve opening | Default 70%. The most demanding room aims for this; quieter rooms can stay below it. Must be above the useful minimum of the valve curve. |
| Radiator exponent | Default 1.3. This is an approximate emission curve parameter. |
| Settling time | Default 300 seconds. Delays model learning at reference temperature; it does not force a reference-temperature startup hold. |

Each participating room must use SmartPI and have **Used by central boiler**
enabled. Direct valves and climates with direct valve regulation are supported.
SmartPI over switches cannot perform this compensation and requests reference
flow when active. A thermostat without the matching SmartPI fork also keeps
reference flow when active.

Keep the existing boiler ON/OFF services and a suitable boiler activation
threshold. A direct activation such as `number.boiler_flow/number.set_value/value:65`
is overridden with the current coordinated value; its OFF service is left intact.
If using scripts for ON/OFF, remove any fixed flow-temperature writes from those
scripts. There must be one controller of the water-temperature setpoint.

With SmartPI valve linearization, follow its existing valve configuration guidance:
avoid additional VTherm opening remapping, opening thresholds or filters that
prevent the commanded opening from reaching the valve. Flow compensation composes
with the existing SmartPI curve; it does not correct arbitrary hydraulic or valve
calibration errors.

## Full-open heating pulses

Install VTherm 10.6.6.post9 and SmartPI 0.6.6.post3, then restart Home Assistant.
In **VTherm central configuration > Central boiler**, enable coordinated flow, select a
Celsius **Actual boiler flow temperature sensor**, and enable **Heat rooms with
full-open radiator pulses at maximum flow**. An existing enabled pulse setting
automatically uses this behavior after the update.

| Setting | Effect |
| --- | --- |
| Allowed rise above the room target | Default 0.2 C. The controller ends heating in time for residual radiator heat to bring the room towards this upper limit. |
| Allowed drop below the room target | Default 0.1 C. The controller uses this lower limit to decide when a room will need heat again. |
| Space-heating burner flame | Optional binary sensor that reports burner activity during space heating. A boiler-demand switch, supply temperature sensor or a flame signal shared with hot-water production cannot distinguish the burner events this feature uses. Leave the field empty if your boiler has no suitable feedback. |
| Space-heating gas flow rate | Alternative to the flame sensor. Use a near-real-time space-heating gas rate in m³/h or L/min that promptly returns to zero when the burner stops. A cumulative m³ meter, five-minute averages or a whole-house gas rate that includes cooking or hot-water draws cannot identify heating starts. |

For a 20.5 C setpoint the default comfort band is 20.4 to 20.7 C. Room sensors report
in steps and radiators continue to release heat after shutdown, so individual readings
may cross the band. Each participating valve opens fully for its pulse. The central
controller checks the reported opening before starting the boiler. A device that echoes
a requested position immediately provides weaker evidence of mechanical travel than
a device reporting actual valve position. Verify this timing on your TRVs when commissioning.

Full-open pulse mode requires at least one calling room with a 100% valve
command and device reports confirming full opening. This
also applies during SmartPI calibration and when rooms return to ordinary control.
A partially open room can receive heat alongside a qualifying radiator. When the
last qualifying radiator loses confirmation, VTherm cancels a pending start or
requests OFF on reevaluation. A switch or thermostat without valve feedback cannot
authorize heat on its own in this mode.

On a TRV with paired opening and closing limits, **100% opening and 0% closing**
sets both the heating and idle positions to fully open. VTherm accepts those
reported limits while they remain available and valid. Their age alone cannot
interrupt a heat call or delay the next call from a room parked fully open.
If VTherm changes either limit away from full open, it needs a new report for
that limit after commanding it back. A partial, unavailable, assumed or restored
reading cannot confirm the pair. For a valve with a single position entity,
the full-open report must be at most 30 minutes old.

These settings describe the commanded endpoints. On SONOFF TRVZB, leave
the valve's own **Smart Temperature Control** off when using VTherm to set
the opening. That device mode overrides manual opening control. The valve
can also move during its automatic maintenance cycle.
[SONOFF Smart Temperature Control](https://sonoff.tech/en-nl/blogs/news/trvzb-upgrade-smart-temperature-control-for-more-stable-room-temperature) · [TRVZB manual](https://support.sonoff.tech/trvzb-usermanual/)

### Minimum radiator capacity and helper rooms

To run a 7 kW minimum-output boiler with full-open pulses:

1. Install **VTherm 10.6.6.post19** and **SmartPI 0.6.6.post5**, or later
   compatible versions of both forks, and restart Home Assistant. The
   paired SmartPI controller understands the separate helper limit above a
   room's usual control band.
2. In **Central configuration > Central boiler**, set **Minimum boiler output** to
   **7000 W**. A value of 0 disables the capacity check. Normal heating runs
   still use the existing active-device and power thresholds.
3. In each direct-valve thermostat's **Underlyings**, or **Valve regulation
   configuration** for a climate thermostat with a valve, enter **Radiator output
   at 75/65/20°C** in watts. Enter the manufacturer's rating for each room. For a
   system with one radiator in the kitchen and one in the living room, each room
   gets its own rating. An unrated radiator contributes zero estimated watts.
4. Switch on **Allow this room to help another room heat** only in the rooms you
   want to recruit, such as the kitchen and living room. Give each its own
   **Maximum helper temperature above target**. Starting with 10.6.6.post32,
   you can also set **Helper maximum for low setpoints**. VTherm uses the higher of this
   temperature and the room target plus the allowance. Leave the new field
   blank to keep using only the target plus allowance. These settings are
   independent of the normal pulse comfort band.
5. Set the **Maximum wait for radiator capacity**, **Room temperature deficit
   for a capacity override**, and **Pump overrun after boiler shutdown**. Defaults are
   30 minutes, 1°C and 60 seconds respectively.

For example, the living room is at 19°C with a target of 17°C and an allowance
of 1°C. Its usual helper limit is 18°C, so it cannot help the bedroom. Set
**Helper maximum for low setpoints** to 20°C to let it help. The living room
keeps its 17°C target and cannot start the boiler on its own just to reach
20°C. If SmartPI predicts another 0.3°C of warming after the valve closes,
VTherm stops assistance at 19.7°C. An upcoming Chauffage preheat to 19°C
limits this extra assistance to 19°C.

If you later raise the target to 20.5°C, the 1°C allowance gives a helper
limit of 21.5°C. You can check the effective **Helper temperature limit**
by expanding the room in the boiler pulse diagnostics card.

When the office calls, VTherm first counts the estimated output of the calling
rooms. If more capacity is needed, it selects the fewest eligible helper rooms
that reach the minimum, then the combination with the least excess capacity.
Only selected radiators with both a full-open command and confirmed full opening
count toward a normal start. Helpers need a calling room. A helper can
stop early to allow for the temperature rise the room previously showed after
the heat call ended. Measured room temperature can coast past its ceiling.

The 75/65/20°C rating describes output at 75°C supply, 65°C return and 20°C
room temperature. For planning, VTherm estimates full-open output using the
requested supply temperature, a 10°C supply-to-return drop, the current room
temperature and the configured radiator exponent. The card displays this
estimate. Actual output depends on the water temperatures and flow through
each radiator.

If confirmed capacity falls short, the boiler waits. With the default settings,
a calling room qualifies for an override when it has waited 30 minutes or falls
more than 1°C below target. If eligible radiators together can meet the minimum,
VTherm requests the smallest suitable group and allows up to three minutes for
its valves to open. Heating can start as soon as enough full-open capacity is
confirmed. If the attempt falls short or no eligible group can reach the
minimum, VTherm can start the override once the qualifying caller confirms
fully open and unrelated rooms confirm closed. Starting with **10.6.6.post23**,
eligible helpers can add partial capacity to this run. For example, a 1,770 W
office and a 3,984 W kitchen can run together at 5,754 W against a 6,500 W
minimum. The kitchen opens fully and contributes to the confirmed watts once
it reports fully open. The office can run alone if no helper qualifies.
The central demand sensors must still be available. An override can proceed
below the usual active-device or power thresholds. A helper cannot start or
extend a run after the qualifying caller finishes.

From **10.6.6.post26**, raising another room's target during an override
can expand the running group without cycling the boiler. VTherm keeps the
original caller heating while the extra valves open, provided the caller
still needs heat and remains confirmed fully open. Only confirmed radiators
count toward the minimum. Once they provide enough capacity, normal control
takes over without a new start delay. If an extra valve fails to open within
three minutes, the existing override can continue while it remains valid.
If the boiler is already off, the usual startup checks still apply.

From **10.6.6.post31**, a room that calls for heat can join an override
even if its valve previously failed to open as a helper. Each calling room
gets a full-open request as it becomes eligible. The card shows **Shared
override** when multiple callers share a run without optional helpers.
Only the room that qualified for the override can authorize heating below
the minimum. If a full group becomes available before ignition, VTherm
waits for its valves to open within the usual travel window.
If another caller's valve times out during the override, VTherm requests
closure and waits five minutes before retrying the same call. The original
room can keep heating if the failed valve confirms closed.

For example, the kitchen and living room can open while the office heats.
With a 6,500 W minimum, the boiler can keep running when you switch the
office off if both remaining rooms still call for heat and their fully open
radiators provide at least 6,500 W together. If the remaining rooms fall
short and none qualifies for its own override, heating stops until a valid
run is possible.

Each helper closes at its predicted cutoff or when the confirmed group no
longer needs it. The original caller can continue heating while its partial
helper closes, including during the switch to normal control. If the helper
reaches its configured ceiling, loses eligibility for safe circulation, or
fails to confirm closure within three minutes, heating waits for closure.

When VTherm sends OFF successfully, pump overrun keeps a radiator available
for circulation for the configured interval. This also applies to full-open
pulses with the capacity check disabled. The held valve provides a flow path
while the boiler's own pump runs. If the office was the last calling room,
its already-open valve stays at 100% as the boiler turns off, throughout
overrun and afterward while the system is idle. Expiry of the pump timer
alone does not move the valve. The parked office requests zero boiler heat.

In the diagnostics card, **Estimated open radiator capacity** compares the
selected, confirmed-open watts with the boiler minimum. **Planned radiator
capacity** includes selected valves still travelling. Expand a room to see its
full-open estimate, helper ceiling and waiting time when available. A partial
capacity override identifies the caller and selected helpers. **Pump flow
path** identifies the radiator held for circulation after shutdown.

### Sharing a run with a Chauffage schedule

Starting with VTherm 10.6.6.post20, full-open pulse control reads the
**Next change** sensor that Chauffage 0.10.0 or later exposes for each scheduled
thermostat. VTherm finds the sensor through the Home Assistant entity registry,
so you can rename it. Enable **Next change** and **Override** for each room
you want to participate.
[Chauffage schedule entities](https://github.com/armellarcier/ha-chauffage/blob/3d62dd188ac3221917a07cddcafd1815c39e2b92/docs/preheating.md)

- **Within 45 minutes of a higher target**, a room can open its valve during
  another room's active heat call. For example, an office scheduled to switch
  to 20.5 °C at 09:00 can join a bedroom heat call from 08:15. The
  upcoming target bounds preheating. Another room must start the boiler first.
- **In the final five minutes before a higher target**, a room already receiving
  heat with its valve confirmed fully open can take over when the original caller
  finishes. Its temperature must still be below the cutoff for the upcoming target.
  The confirmed radiators must cover the boiler minimum unless the room qualifies
  for the configured temperature-deficit override against the upcoming target.
  The room's schedule decision then reads `scheduled_preheat_handoff`. When the
  scheduled target takes effect, ordinary room control takes over.
- **A room scheduled Off** can wake early for the same shared run. This needs
  its Chauffage **Planned preset** and **Override** entities to confirm the
  current Off slot and the absence of an override. Use Chauffage 0.11.2 or
  later for the current-slot HVAC mode attribute. If the run ends early,
  VTherm returns the room to Off while it still owns the change. At the slot
  boundary Chauffage takes over.
- **Within 30 minutes of a lower target or Off**, a room skips new heat calls,
  including requests to help another radiator meet the minimum output. For a
  22:00 setback, this applies from 21:30. A room already receiving heat can
  finish its current call.

During an active override, an upcoming room can contribute partial capacity
within its scheduled target. The coordinator checks full-open capacity
before handing the running call over to normal group control.
Pump overrun still applies.

The boiler pulse diagnostics card shows the upcoming change and the scheduled
target. Pausing Chauffage or activating a manual override returns that room to
its ordinary control.

### Full-open pulse behavior

Every coordinated pulse uses **Maximum flow**, including a pulse for a single
room just below its lower limit. A cooling room still within its band can join
another room's run early if it has room to absorb heat below its upper limit.
Each room decides when to end its heat call using the temperature
trend, the rise observed after previous shutoffs and the SmartPI demand at cutoff.
After the final heat call ends the coordinator sends the configured OFF command.

If the bedroom is the only room heating overnight, reaching its cutoff ends the
boiler call and leaves the bedroom radiator open. The next bedroom call can use the
same opening. A valid 100% opening and 0% closing pair can qualify immediately.
For a valve with only one position entity whose last report is more than
30 minutes old, VTherm reissues the 100% command and waits for confirmation.
If the kitchen calls while the bedroom is satisfied, VTherm commands the bedroom
valve closed and the kitchen valve open. It waits for the bedroom to report closed
and the kitchen to report fully open before starting the boiler. When two rooms are
already heating together, the first room to finish closes while the other continues.

For example, with a 75 C maximum and a kitchen measuring 20 C, a new effective
30 C room target calls for a fully open valve and 75 C water. During an active
run, lowering the kitchen target so that its upper limit is below the measured
temperature releases that valve. Another room still needing heat can finish the
same run. Check the kitchen's effective target and active preset when diagnosing
a manual change. A schedule or preset change can replace the manual target.

With both rooms targeting 20 C and a band of 19.5 to 20.5 C, a room at 18 C
starts the run. A second room cooling through 19.7 C joins at 100% even while
its ordinary heat demand is zero. Its cutoff accounts for the heat the radiator
will still release as the room approaches 20.5 C.

Burner feedback is optional. Select at most one space-heating flame or
instantaneous gas-rate sensor. If a template supplies the signal, make it
unavailable during domestic hot-water draws. A valid burner stop near the water
target lets the coordinator rest the boiler while the radiators release heat.

SmartPI continues to calculate demand at its calibration reference. Its ordinary
learning pauses while pulse control owns the valves. Disable the pulse checkbox to
return to ordinary coordinated flow.

On the central boiler binary sensor, inspect `central_boiler_manager.dynamic_flow.pulse`.
`phase` changes from `coast` to `opening` when a room joins. Compare
`requested_valves` (rooms selected for pulse heat, including capacity helpers) with `reported_opening` (0 to 1)
to see which requested rooms have confirmed full opening. `parked_valve` identifies the room held open between heat
calls. In that room the card shows **Holding open** and a 0% pulse request while
the thermostat valve command can remain at 100%. The room stays in Heat mode and
reports an Idle HVAC action while its valve is held open between calls or for pump
overrun. When the room resumes heating, its action returns to Heating even if
the valve stays at 100%. On a handoff, `closing_parked_valve`
identifies the row marked **Closing**. The pulse water request stays at zero while
the card shows **Waiting for valve closure**. Once the run is authorized,
`requested_flow` is the configured maximum.
`burner` reports the separate flame observation when available. The entries in
`native_zones` explain why individual rooms are using their ordinary controller,
for example during calibration or when a valve has an opening limit.
After a heating pulse, the scheduler watches fresh room temperatures for up to
one hour. A fall of at least 0.05 C from the peak, at least three minutes after
the end of the room's pulse, completes the observation. If the sensor stops
reporting, the target changes, or the hour ends without a measured downturn,
the room keeps its previous estimate. Completed estimates survive a Home Assistant
restart.

The pulse cutoff is the upper comfort limit minus the expected temperature
rise after the heat call ends. For example, a room with a 21 C upper limit and a
learned 2 C rise can end its call at 19 C. During an active boiler call, a
below-target cutoff requires warming measured since the boiler came on with
the room's valve confirmed open. A 0.1 C rise from the lowest reading must hold
at or above the predicted cutoff across fresh reports for at least 60 seconds.
A rise of 0.2 C can qualify immediately at that cutoff. Reaching the upper
comfort limit always ends the room's call immediately.

When a room's predicted cutoff is within 0.1 C of its lower comfort limit or
below it, a single sensor step can cross both the opening and closing thresholds.
In this case the room must stay at or below its lower limit for two minutes to
open, including when joining another room's run. A reading at least 0.1 C below
the lower limit qualifies immediately. After a temperature cutoff, that room
waits at least three minutes before requesting a new pulse at the same target,
even if the boiler had not yet activated.

The independent 35-minute heating watchdog above takes priority over pulse
eligibility. For idle-room planning, pulse control accepts the thermostat's last
room temperature report for 24 hours,
including a report exactly 24 hours old. After that, the card marks the report
as stale until the thermostat receives a fresh one. A room already in
thermostat safety mode follows its safety settings. A room with an expired
temperature reading can sit out while other rooms pulse.
`excluded_zones` identifies rooms last measured at or above target with zero
heat demand, an inactive thermostat and closed valves. If a stale room could
still need heat or its valve position conflicts with its command,
`blocking_zone` identifies the room that returned the system to ordinary control.

For a kitchen target of 17.0 C with the default comfort band, a stable 17.2 C
kitchen should request 0% pulse heat even if SmartPI still calculates a small heat
demand. As it cools towards 16.9 C, the coordinator can request a new pulse. A
closed valve whose last position report is old may be asked to open. A calling
room must confirm full opening before the pulse can start the boiler.

## Heat units and learning

For proportional control with full-open pulses disabled, let `q` be each room's heat demand at the reference flow temperature,
`C(v)` the existing valve curve's inverse (valve position to heat fraction),
`Tr` room temperature, `Tref` reference flow and `n` the radiator exponent:

```text
capacity(T) = ((T - Tr) / (Tref - Tr)) ** n
required_flow = Tr + (Tref - Tr) * (q / C(target_opening)) ** (1/n)
valve_command = C_inverse(q / capacity(actual_or_estimated_flow))
realized_heat = C(applied_valve_position) * capacity(actual_or_estimated_flow)
```

VTherm takes the maximum required flow across rooms and applies the device
step and configured bounds. A 100% reference-temperature demand
requests the maximum/reference immediately. A valve at 100% because the water
is cooler instead requests the temperature calculated from its reference heat
demand and preferred valve opening. If that temperature is 48 C, the setpoint
goes directly to 48 C rather than ramping up or automatically selecting maximum.
Calibration and other reference-required conditions still take priority.
Room target, mode and valve changes trigger new decisions. The controller also
checks periodically. The physical water temperature follows the new setpoint
as the boiler and radiators respond. Compensation continues to follow the
measured or estimated water temperature as the circuit warms.

SmartPI saturates the valve at its allowed
opening and accounts for the reduced available heat in its anti-windup limit.
Feedback uses the same conversion as commands, so a larger valve opening at a
lower flow is not mistaken for more reference-temperature heat.

For an identity valve curve and a room at 20 C, 10% at 50 C becomes approximately
24.6% at 35 C. With SmartPI's default nonlinear curve, a 10% physical valve opening
corresponds to 30% linear heat demand, so the resulting opening is different.
Reaching the minimum flow can prevent reaching the preferred valve opening.

The power law uses supply-to-room temperature as a proxy for radiator temperature.
It does not measure water flow, return temperature or radiator watts. The existing
PI feedback corrects residual room-temperature error.

To protect calibration, **A/B learning, dead-time identification, feed-forward
trim updates and stagnation-triggered recalibration pause during modulation or
unreliable flow context**. Existing learned values and the user's learning-enabled
setting are preserved. Fixed-reference learning resumes after settling; passive
cooling measurements can still be learned at the reference setting. Manual
calibration requests bring the shared circuit back to reference first.

With an actual flow sensor, compensation follows the measured temperature.
Without one, a 180-second first-order estimate follows commanded temperature so
valves do not jump open immediately after a reduction. This estimate cannot prove
the boiler reached its requested temperature. A sensor is preferable.

On a restart, the new setpoint is chosen from current heat demand, while valve
compensation still follows the actual water temperature. Without a sensor, the
last estimate is retained conservatively across the OFF interval instead of
assuming the water instantly reached the new setpoint. Learning remains paused
at reduced flow. A reference-temperature restart must establish a fresh settling
period once the measured or estimated water is near reference; idle time does not
count toward heating-model settling.

## Room calibration

Use VTherm 10.6.6.post33 with SmartPI 0.6.6.post8 or later. No new settings
are required. SmartPI checks for stalled learning as before. When a room is due
for automatic calibration, it checks the following conditions as it starts.

- Another SmartPI room in the same Home Assistant instance is calibrating or
  has a pending manual request. The new automatic run waits its turn.
- Chauffage reports a lower target or the end of heating within 30 minutes.
  The room waits for the schedule change. With no reliable schedule or with a
  manual override, SmartPI skips this check.
- The room is already at least 0.5°C above its heating target. It waits until
  it cools closer to the target, so a nighttime setback cannot tie up the
  controller for hours of initial cooldown.

Waiting rooms remain eligible for ordinary heating and helper duty under the
existing rules. Waiting consumes no retry. SmartPI rechecks a deferred run on
eligible control passes at least 60 seconds apart. The usual flow, learning and
safety restrictions still apply. A manual calibration bypasses these new
automatic start checks.

Each calibration remembers the room's setpoint when it starts. During final
cooldown, heating stays at zero. If the schedule drops from 20.5°C to 17°C
while the room is at 22°C, calibration finishes at 20.5°C after a 1.5°C drop.
The thermostat keeps the 17°C setting. A change during warmup or initial
cooldown cancels the run and releases control. Switching the room off cancels
the run too. An older saved run with no recorded starting target is cancelled
on upgrade. Learned model data is retained.

The boiler pulse card shows the phase, threshold, remaining rise or drop and
elapsed time. Expand the room to see what triggered calibration or why its last
automatic start was deferred. During calibration the room uses native control.
The reference water temperature applies when it calls for heat. A room cooling
with zero demand does not by itself request a boiler start.

## Boiler pulse diagnostics card

VTherm 10.6.6.post10 includes a read-only dashboard card. After updating the
integration, restart Home Assistant and refresh the dashboard in your browser.
Choose **Edit dashboard > Add card > Boiler pulse diagnostics**. The card finds
the central boiler automatically when there is one.

![Example using simulated entities, with the living room heating and the kitchen coasting](images/boiler-pulse-card.png)

For a manual card, use the central boiler entity in your dashboard YAML.

```yaml
type: custom:vtherm-boiler-pulse-card
entity: binary_sensor.central_configuration_central_boiler
```

Rooms are discovered automatically. To select rooms and set their display
order, add a `rooms` list. A room can use its climate entity alone or specify
a display name and a SmartPI diagnostics sensor.

```yaml
type: custom:vtherm-boiler-pulse-card
entity: binary_sensor.central_configuration_central_boiler
title: Heating diagnostics
rooms:
  - climate.living_room_thermostat
  - entity: climate.kitchen_thermostat
    name: Kitchen
    diagnostics: sensor.kitchen_thermostat_smartpi_diagnostics
```

The boiler overview and room details show each step of a heat call.

| Reading | How to interpret it |
| --- | --- |
| Boiler call and burner | The call is VTherm's request for heating. The burner reading comes from the optional space-heating flame or gas-rate sensor. Without it, actual firing is unknown. |
| Water setpoint and supply | The setpoint is the commanded water temperature. The supply reading shows how hot the water is at the configured sensor. |
| Room demand, command and feedback | SmartPI can calculate positive demand while the coordinator commands 0% and lets the room coast. The reported position shows the feedback available from the valve. Missing feedback leaves the position unknown. |
| Decision and cutoff | Expand a room to see its decision and temperature limits. A cutoff below the upper limit allows for the temperature rise after the heat call ends. |
| SmartPI ETA | A best-case estimate of time to reach the current target under full heating. Check model reliability before using it. The coordinator does not currently schedule a next boiler start from this ETA. |

To use the card with VTherm 10.6.6.post9, download the card file to
`/config/www/boiler-pulse-card.js`. If you create the `www` directory for the
first time, restart Home Assistant. In **Settings > Dashboards**, open
**Resources** from the top-right menu. Add `/local/boiler-pulse-card.js` as a
**JavaScript module**, then refresh the dashboard. Per-room decision reasons,
comfort bands and cutoff temperatures first appear in post10. Remove the manual
resource when upgrading to the bundled card.
[Card file](../../custom_components/versatile_thermostat/www/boiler-pulse-card.js) · [Home Assistant dashboard resources](https://contributors.home-assistant.io/frontend/custom-ui/resources/)

## Diagnostics and failure behavior

The central boiler binary sensor exposes `central_boiler_manager.dynamic_flow`:
current target, reason, entity IDs and the context shared with SmartPI. SmartPI's
diagnostic sensor adds `power.boiler_flow`: capacity ratio, reference demand,
learning pause and reason. Existing valve diagnostics keep their meaning.

- Missing/invalid flow actuator or a failed service write prevents a new heating
  activation. A running boiler is deactivated by its existing OFF service.
- A missing/stale configured water sensor requests a direct return to reference
  and blocks learning. It does not assume the last sensor reading is current.
- An expired coordinator context holds the last compensation and blocks learning.
- An incompatible active room controller requests reference flow.
- Invalid room/target temperatures and a room's active safety state also request
  reference flow. SmartPI's own bootstrap/calibration overrides are retained.
- OFF, sleeping and cooling rooms do not raise the heating flow request.

The 60-second watchdog depends on Home Assistant running. It cannot provide
protection during a Home Assistant outage, nor can it make another controller stop
issuing competing commands.

## Commissioning and rollback

Initially observe one room and the diagnostics: target flow, measured flow if
available, physical valve opening, room temperature and boiler cycling. Then add
the other rooms and test simultaneous demand. This software has automated tests;
it has not been commissioned on your boiler or valves.

Lower flow and wider valves do not remove the boiler's minimum burner output. If
one room absorbs less heat than the boiler can produce at minimum modulation, the
burner can still cycle. This feature does not replace hydraulic balancing or the
boiler's minimum-flow provision.

To stop using the feature, disable it and restore the old fixed flow setpoint and
ON/OFF configuration. To roll back completely, restore the two previous integration
directories and restart Home Assistant. Retain `.storage`; restore its backup only
if you also want to undo later thermostat/model changes. Changing the reference or
valve curve after calibration requires recalibration at the new fixed reference.

## Development checks

The flow math and coordinator tests are in `tests/test_boiler_flow.py`. Paired
tests in `tests/test_boiler_flow_pair.py` run when the SmartPI checkout is alongside
this checkout, named `vtherm_smartpi`. They exercise two rooms with identity and
nonlinear valves, preserving heat demand as flow falls and raising flow when a
second room needs heat. Existing central-boiler, config-flow and valve suites
cover the disabled/default behavior.
