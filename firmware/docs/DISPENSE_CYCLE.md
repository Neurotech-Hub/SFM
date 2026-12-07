# Dispense cycle

How a SFM node delivers a pellet, how it knows the pellet was taken, and what it reports along the way.
This is the reference for the sensing model and the event vocabulary; tunable timings live in
[HARDCODED_VALUES.md](HARDCODED_VALUES.md). Pin / motor and sensor wiring: [WIRING.md](WIRING.md).

## Sensors

Each node has three optical sensors, named for the job they do. Hardware symbols: **PG1** = pellet
sensor, **PG2** = load-position sensor, **PG3** = dome sensor; **M1** = pellet motor, **M2** =
actuator motor (see [WIRING.md](WIRING.md)).


| Sensor                   | Pin    | Asserted when         | Job                                                                                                                    |
| ------------------------ | ------ | --------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| **Pellet sensor**        | GPIO46 | beam broken (pin LOW) | A pellet is sitting on the plate. Latching: it stays asserted from the moment the pellet lands until the pellet leaves |
| **Load position sensor** | GPIO45 | beam broken (pin LOW) | The actuator is at the load position (fully down)                                                                      |
| **Dome sensor**          | GPIO44 | pin HIGH (idle LOW)   | The dome is lifted. The dome is spring-returned, so every access is a clean lift-and-release bout                      |


All three are debounced in firmware by `kSensorDebounceMs` (100 ms) before any logic or reporting acts on them.

Two of them are mirrored live on the board LEDs so a bench operator can read the sensors without a serial
monitor: **LED 10 = pellet sensor**, **LED 9 = dome sensor**, lit when asserted. Both follow the debounced
state, so what the LED shows is what the firmware is acting on. LED 9 is shared with the boot and discovery
blinks, the button-hold warning, and the presence calibration capture, and only becomes the dome mirror once
the node is enabled and none of those own it.

A fourth input, **mouse presence**, is the capacitive pad read by `PresenceService`. It is independent of the
pellet sensor and the dispense cycle, and is reported for behavioral context only. Raw counts rise when a mouse
is present. The node reports present when the smoothed reading has stayed more than `factor` percent above a
drifting baseline for 100 ms, and clear when it has stayed under half that rise for 100 ms. The factor (NVS
`presPct`, default 1.0) is the only stored setting. The baseline is not stored: it is seeded from the first
second after boot and then tracks drift only while the pad reads clear and the dome has been closed for 2 s.
A short click, serial `cal`, or `CalibratePresence` re-baselines over 20 s without pausing detection. The dome
is not part of the reported presence bit. It only protects the baseline, and each time it closes the node emits
`DomeBoutSummary` so a later analysis can see whether the touch pad rose during that access.

The pellet sensor sits on the plate and reports occupancy in every state. Because it holds its state, the node
always knows whether the plate is occupied — before a dispense, during travel, and after an access.

## The cycle

```
 Dispense
    │
    ▼
 Occupancy check (pellet sensor)
    │
    ├─ plate occupied ─► FeedSkipped ─► Raising ──────────────┐
    │                                                         │
    └─ plate empty ─► Seeking (conditional)                   │
                              │                               │
                              ▼                               │
                          Lowering                            │
                              │                               │
                              ▼                               │
                           Loading                            │
                              │                               │
              pellet sensor confirms                          │
                              │                               │
                              ▼                               │
                           OnPlate                            │
                              │                               │
                              ▼                               │
                         DomeHold?  (dome must be closed)     │
                              │                               │
                              ▼                               │
                           Raising                            │
                              │                               │
        dome opens, or pellet clears, before 80%             │
                              │                               │
                              ▼                               │
                        Retracting ──► DomeHold ──► reload    │
                              │               (PelletReload,  │
                              │                up to 3 times) │
                              ▼                               │
                            Loaded ◄──────────────────────────┘
                              │
        ┌─ dome lifts ────────┤──► DomeOpened
        │                     │
        └─ dome held open ────┤──► DomeOpenWarning
                              │
        pellet sensor clears ─┴──► PelletTaken ─► Idle
```

**Occupancy check.** On `Dispense` the node reads the pellet sensor first. If a pellet is already on the
plate it does not run the feed wheel: it reports `FeedSkipped`. If the plate is already at presentation
height it stays `Loaded` with no motion, and `FeedSkipped` carries `presented = 1` — it is the only event
for that cycle, so it doubles as the completion (no `Loaded` follows). Otherwise `presented = 0`. Anywhere else it homes — the same seek, approach, and grab
descent, with M1 skipped — and then raises `kDefaultRaiseSteps` from the drop position. A node never
stacks a second pellet on an occupied plate, and it never raises from an unmeasured height.

**Seeking.** This phase is conditional. It runs when the load sensor is asserted (plate at the load
position) or when the node already knows the plate is at drop depth (`belowLoad_`). Entering this state
emits the `Seeking` phase event (`0x0D`).

When Seeking starts on an asserted load sensor, M2 raises until the beam clears **or**
`kDefaultSeekAwaySteps` elapse, whichever comes first. When the plate is already known to be below the
sensor (beam clear), M2 raises until the beam **breaks and then clears**, still capped at
`kDefaultSeekAwaySteps`. Hitting that cap without completing the sequence faults `ActuatorTimeout`
rather than driving on. Seeking is never started from an unknown height with a clear sensor — that path
drove the plate into the stop.

**Lowering.** Only when the plate is empty (or an occupied plate is homing with M1 skipped). M2 approaches
until the load position sensor asserts, budgeted by `kDefaultLowerSteps`. Entering this state emits
`Lowering` (`0x07`) independently of `Seeking`; the two phases are not folded together. The drop position
is latched from the **raw** PG2 break — the stepper position at the instant the beam breaks — not from
the debounced reading 100 ms later. A raw reopen before the debounce confirms is discarded. M2 then
keeps going down to `edge − kDefaultGrabSteps`, ignoring the sensor for that stretch. Both parts are
budgeted by `kDefaultLowerTimeoutMs`.

Whether to seek away is decided by the load sensor and the tracked drop-depth flag together. The sensor alone
cannot distinguish drop depth from the elevated position (both read clear). The node marks itself at-or-below
the load position when the grab descent starts, and clears that only when a raise clears the load sensor or
completes. After `recover()`, an asserted sensor re-affirms at-load; a clear sensor leaves the flag unchanged
so a plate left at drop depth is not mistaken for elevated. An approach that spends its whole budget without
seeing the sensor may back off once only when it is safe to raise (sensor asserted, or `belowLoad_` already
true); otherwise it faults with `ActuatorTimeout`.

**Loading.** With the plate at the drop position, M1 turns the pellet wheel at half the commanded speed
(`kDefaultFeedSpeedScale`) in a run-pause pattern: `kDefaultFeedBurstSteps` (500), then coils off for
`kDefaultFeedPauseMs` (1 s), then repeat. The pause lets a dropped pellet settle so a second pellet does not
pile on. The raw pellet beam stops the wheel immediately — before the 100 ms debounce — so the motor does not
keep stepping into a second pellet. Once the debounced pellet sensor asserts, a `kPelletLoadConfirmMs` hold
begins. The pellet must keep the beam broken for that whole window to count: a fragment tumbling past clears
the beam early, and the wheel simply resumes the run-pause pattern within the same budget. Once the window
elapses the node reports `OnPlate` and begins the raise in the same tick. If no pellet is confirmed within
`kDefaultFeedTimeoutMs` (60 s) — an empty hopper or a wheel jam — the node faults with `FeedTimeout` (refill the hopper).

**Raising.** M2 lifts the plate by `kDefaultRaiseSteps` from the latched drop position, and from nowhere
else. If that position is not known the cycle faults `ActuatorTimeout` and the next dispense re-homes.
The raise does not start while the dome is open, or until the dome has stayed closed for
`kDomeCloseSettleMs`. Until then the node sits in `DomeHold` (motors off, no timeout;
`DomeOpenWarning` still fires at 30 s).

Two checks run during travel: the load position sensor must clear within `kLoadClearOnRaiseMs` (otherwise
`Jam`), and — on a fed cycle — the pellet sensor must stay asserted. Progress is
`currentPosition − dropPos`. The commit point is `kRaiseCommitPct` (80%) of `kDefaultRaiseSteps`.

- Dome opens before the commit point (fed or no-feed): `Retracting`. M2 returns to the drop position.
  If the plate had already passed above PG2, the descent re-latches the raw break and recomputes the
  drop position. The pellet sensor and the dome are ignored on the way down. Arrival goes back to
  `DomeHold`.
- Pellet sensor clear for `kPelletLostMs` before the commit point, or at/after it with the dome closed:
  same retract, and the reload is logged as `LostDuringRaise`.
- Pellet sensor clear for `kPelletLostMs` at/after the commit point with the dome open: the mouse took
  it. The plate finishes the raise, then the node emits `Loaded` and `PelletTaken` (dome-open context)
  and returns to `Idle`. It does not emit a second `Loaded`.

Leaving `DomeHold` on a fed cycle: if the pellet sensor is asserted, raise. If it is clear, wait
`kPelletReloadRecheckMs` (1 s) with both motors off before deciding the pellet is gone. The beam blocking
during that second raises the pellet already on the plate; the wheel does not turn. The wait restarts if
the dome opens. When it elapses still clear, and fewer than `kMaxPelletReloads` (3) reloads have been
used, emit `PelletReload` and run `Loading` again. The base station logs that reload as a warning — a
pellet missing after a retract is not a normal delivery. The next confirmed pellet raises. The fourth
miss faults `PelletLost`. A no-feed cycle always raises when the
dome has settled; it does not wait for another peer `Raising`, because that trigger was already latched.
If the raise travel itself exceeds `kDefaultRaiseTimeoutMs`, the fault is `ActuatorTimeout`.

**Loaded.** The plate is at the top and the pellet is ready for the mouse. The node stays here, watching two things:

- Every dome lift reports `DomeOpened`. There is no suppression window — one event per bout, and the
spring return guarantees each bout is a distinct edge.
- A dome left open for `kDomeOpenWarnMs` reports `DomeOpenWarning` once per bout. This is a warning, not a
fault: the node keeps operating.

**Taken.** When the pellet sensor clears for `kPelletTakenConfirmMs`, the pellet is gone. The node reports
`PelletTaken` and returns to `Idle` — the cycle is complete. The confirm window (1 s) rejects momentary
sensor flicker and a mouse nudging the pellet out of the beam.

**Returned.** If, after a take, the pellet sensor is blocked again for `kPelletReturnConfirmMs` while the plate
is still at the top, the mouse put the pellet back (nothing else can feed an `Idle` plate). The node reports
`PelletReturned` and goes back to `Loaded`; the real take later reports `PelletTaken` again without advancing
`takenCount_`. The watch ends on the next `Dispense`/`DispenseNoFeed`, `Recover`, a fault, or the plate
leaving the top.

A node never reloads on its own. Deciding when the next `Dispense` goes out belongs to the base station or the
running experiment.

## No-feed dispense

`DispenseNoFeed` runs the identical motion as `Dispense` — same lowering, same seek-away/approach, same grab
descent to the drop position, same raise — but M1 never turns. The node holds at the drop position and raises to
present an empty plate. This exists so a module can be run through the motions — including the acoustic and
vibration signature — without delivering a pellet, e.g. so a two-armed choice task can activate every arm each
trial and the animal can't use sound alone to find the baited one.

**The raise is triggered by another node, not by a timer.** A node in `Dwelling` watches the bus and raises the
instant it sees a `Raising` event (`0x09`) from any other node. Every node's TWAI filter is
`TWAI_FILTER_CONFIG_ACCEPT_ALL`, so peer event frames already arrive in each node's RX queue; `CanService`
surfaces them via `onPeerEvent`, and `SFM` forwards a peer `Raising` to `DispenserService::notifyPeerRaise()`.
End to end the empty plate starts rising about one CAN frame time (~0.5 ms at 250 kbps) after the fed one.

This replaced a commanded dwell, which could not do the job: a fed cycle's hold lasts however long M1 takes to
drop a pellet plus the 2 s `kPelletLoadConfirmMs` confirm window, and that varies trial to trial. Any fixed dwell
therefore landed the two plates at the top at visibly different moments — precisely the timing cue the no-feed
cycle exists to remove. `DispenseNoFeed` now carries no payload at all; a trailing payload from an older base
station is ignored rather than rejected.

The peer-raise flag is latched whenever a no-feed cycle is active, not only while in `Dwelling` — a fed node whose
plate is already at the top can still raise as soon as it is commanded, before a node commanded at the same
moment has finished lowering, and the flag has to survive that gap. A no-feed plate follows the same dome
rules as a fed one: it will not start up while its own dome is open, and it retracts if the dome opens
before 80% of the raise. After that retract it raises when the dome has settled, without waiting for
another peer `Raising`.

```
 DispenseNoFeed
    │
    ▼
 Occupancy check (pellet sensor)
    │
    ├─ plate occupied ─► FeedSkipped (real pellet — same as Dispense, never silently discarded)
    │
    └─ plate empty ─► Lowering ─► Dwelling ─► Raising ─► NoFeedPresented
                                     │                        │
                     peer Raising ───┘        ┌─ dome lifts ──► DomeOpened (pellet_present=false)
                     (0x09, any node)         │
                                              └─ dome held open ──► DomeOpenWarning

                        No PelletTaken is ever emitted — the cycle stays Loaded until the next
                        Dispense / DispenseNoFeed command, or Recover.
```

**`Dwelling` has no timeout.** If no peer ever raises — hopper empty, jam, or simply no fed node in the trial —
the node holds at the drop position until `Recover`. That is deliberate: presenting an empty plate at an
unrelated moment would leak exactly the cue this cycle removes, and a fed node that never raises means the trial
is already lost. Because firmware accepts a new dispense only from `Idle` or `Loaded`, a node left in `Dwelling`
rejects the next trial's command, so the base station clears it: `kit.synchronized_cycle` sends `Recover` to any
commanded node that has not presented when the sync gate fails. It deliberately skips nodes that are *halted* —
recovering those would clear firmware's sticky `Fault` and silently un-pause a session an operator is meant to
inspect.

An occupied plate is never silently swapped for empty: exactly as with `Dispense`, occupancy is checked first,
and a plate that already holds a pellet is presented honestly (`FeedSkipped`) rather than run through the
no-feed path. The pellet-lost guard that runs during a fed raise is skipped for a no-feed raise (an empty plate
always has the pellet sensor clear, so that guard would otherwise retract every cycle). The dome guard is
not skipped: a no-feed plate holds and retracts on its own dome the same way a fed plate does. The
load-sensor jam guard still applies, since it is about motion, not the pellet.

## Events

A **CAN event** is a message the node posts on the CAN bus (the shared
communication wire every node is connected to). Node → base on CAN ID
`0x300 + nodeId`. Byte 0 is the event code.


| Code   | Event             | Extra payload              | Meaning                                                                 |
| ------ | ----------------- | -------------------------- | ----------------------------------------------------------------------- |
| `0x01` | `OnPlate`         | count LE16                 | The pellet sensor confirmed during `Loading`; the raise is starting     |
| `0x02` | `Loaded`          | count LE16                 | The plate reached the top; the pellet is ready for the mouse            |
| `0x03` | `DomeOpened`      | count LE16, pellet present | The dome was lifted while the dispenser was `Loaded`                    |
| `0x04` | `Fault`           | `ServiceStatus`            | Motion or delivery failure; sticky until `Recover`                      |
| `0x05` | `Pong`            | —                          | Reply to `Ping`                                                         |
| `0x06` | `InputChanged`    | input id, active           | A sensor changed state                                                  |
| `0x07` | `Lowering`        | count LE16                 | Phase entered: approaching the load position                            |
| `0x08` | `Loading`         | count LE16                 | Phase entered: pellet wheel turning                                     |
| `0x09` | `Raising`         | count LE16                 | Phase entered: lifting the plate                                        |
| `0x0A` | `DomeOpenWarning` | count LE16                 | The dome has been open for `kDomeOpenWarnMs`                            |
| `0x0B` | `PelletTaken`     | count LE16, dome open      | The pellet left the plate; retrieval confirmed                          |
| `0x0C` | `FeedSkipped`     | count LE16, presented      | A dispense arrived with the plate occupied; the feed wheel was skipped. The plate still homes unless it is already at the top |
| `0x0D` | `Seeking`         | count LE16                 | Conditional phase: clear load sensor (or step cap) before `Lowering`    |
| `0x0E` | `NoFeedPresented` | count LE16 (unchanged)     | A no-feed raise finished; empty plate at the top. `count` does NOT increment |
| `0x0F` | `Dwelling`        | count LE16                 | Phase entered: holding at the drop position, M1 idle (no-feed cycle)   |
| `0x10` | `PresenceCalResult` | ok(1), threshold LE32, samples LE16 | Response to a `CalibratePresence` command — see below      |
| `0x11` | `ConfigApplied`     | configType(1), ok(1), value LE32    | Ack of a `SetConfig` (heartbeat interval, presence factor) |
| `0x12` | `DomeHold`        | count LE16                 | At the drop position, waiting for the dome to stay closed |
| `0x13` | `Retracting`      | count LE16                 | M2 returning to the drop position |
| `0x14` | `PelletReload`    | count LE16, reason, attempt | Warning: pellet missing; M1 is loading again. Reason 1 = lost during raise, 2 = missing after retract. `attempt` is 1-based and stops at 3 |
| `0x15` | `FirmwareInfo`    | major, minor, patch        | Firmware version. Sent when the node is enabled and after every `Pong` |
| `0x16` | `PelletReturned`  | count LE16                 | The pellet reappeared on the raised plate after `PelletTaken`; that take was false. Node is `Loaded` again |


`count` is the node's running total of `Loaded` milestones — `NoFeedPresented` deliberately does not advance
it, so the base station can tell an unrewarded cycle from a real delivery just by watching the count.
`PelletTaken` is the one exception: it carries `takenCount_` rather than the presented total.

**This is a power-on counter, not a session counter.** Firmware zeroes it in the `DispenserService`
constructor and nowhere else — not on `Recover`, not when a new experiment starts. It is deliberately *not*
the number that appears in logs or reports. The base station keeps its own per-run, per-node count that starts
at zero when a session opens, and folds the node's counter in as a **delta** so a milestone frame lost to the
bus is recovered by the next frame carrying the count (or by the next heartbeat) and reported as a gap rather
than silently dropped. The node counter is the independent witness that makes that detection possible, which
is why the firmware still sends it. See `packages/dev_gui/base_station/pellet_ledger.py`.

**Presence re-baseline.** `CanCmd::CalibratePresence` (`0x09`, no payload, broadcast-friendly) starts a 20 s
capture — the same action as a short `PIN_BTN` click. Detection keeps running. The node replies with
`PresenceCalResult`: `ok` (1 byte), `baseline` (uint32 LE, the lowest 1 s median) and `sigma×10` (uint16 LE,
the spread of that second). `ok=0` means the window never completed a 1 s block; the live baseline is left
as it was. An animal may be in the cage. If it sits on the pad for the whole window the baseline comes out
high and that visit reads clear until the animal steps off. See
[HARDCODED_VALUES.md](HARDCODED_VALUES.md#presence-detection-presenceservice).

**Presence trace and bout summary.** `SetConfig` type `0x03` with a following `1` or `0` turns a 1 Hz trace
on or off for that node (not stored). Frames use id `0x400 + nodeId`. On every dome close the node also emits
`DomeBoutSummary` (`0x18`) and, in shadow mode only, `PresenceStuckCandidate` (`0x17`) after 15 min of flat
presence with the dome closed. Heartbeat byte 3 is still presence 0/1. Byte 4 bit 3 is the sensitivity warning
and bit 4 is "baseline frozen".

The context byte on dome and take events separates intent from accident. `DomeOpened` carries whether a
pellet was on the plate at the moment of the lift, so an opening with an empty plate is recognizable as
exploration rather than retrieval. `PelletTaken` carries whether the dome was open when the plate emptied: open
means a normal retrieval, closed means the pellet left without an access and the mechanism deserves a look.

`InputChanged` payloads are `[0x06, inputId, active]` with input IDs pellet sensor = `1`, load position = `2`,
dome = `3`, mouse presence = `4`. These fire on every debounced edge so the base station sees sensor activity
immediately; heartbeats are the periodic recovery snapshot.

## Faults

A fault halts both motors, latches a status code, lights the status LED solid, and holds the node in `Fault`
until it receives `Recover`.


| Code               | Cause                                                                                                      |
| ------------------ | ---------------------------------------------------------------------------------------------------------- |
| `FeedTimeout`      | M1 never confirmed a pellet on the plate — hopper empty / refill pellets                                   |
| `ActuatorTimeout`  | M2 never reached its target (seek / lower / raise) — load-sensor issue or motor stuck                      |
| `Jam`              | The load position sensor did not clear after the raise started; the plate is obstructed                    |
| `PelletLost`       | The pellet was missing and the node already reloaded `kMaxPelletReloads` (3) times this dispense. The base station reloads this automatically (Recover, then another dispense) and logs a warning; it only pauses the session after three consecutive losses on the same node |




## Heartbeat snapshot

Node → base on CAN ID `0x200 + nodeId`, sent every `kDefaultHeartbeatIntervalMs` (runtime-configurable via
`SetConfig`).


| Byte | Content                                                                       |
| ---- | ----------------------------------------------------------------------------- |
| 0    | Dispense state                                                                |
| 1–2  | Loaded milestone count (LE16)                                                 |
| 3    | Mouse presence, 0 or 1. Flag bits are not packed in this byte                 |
| 4    | Sensor bits: `bit0` pellet, `bit1` load position, `bit2` dome open, `bit3` sensitivity warning, `bit4` baseline frozen |
| 5    | Fault code                                                                    |
| 6–7  | Pellets taken (LE16)                                                          |


Carrying both counts means a node that reconnects mid-session reports delivery and consumption together, with
no need to replay the event log. Both are power-on counters (see above), and the heartbeat is where the base
station's per-run ledger picks up anything the event stream lost: heartbeats increment nothing themselves, so
any advance one reveals is a milestone frame that never arrived.

## What the base station can conclude

The pellet sensor turns several inferences into measurements:

- **Consumption, not delivery.** `Loaded` counts what the hardware offered; `PelletTaken` counts what
the mouse actually took. The gap between the two counts is the untouched pellets.
- **Unrewarded openings.** A dome bout that closes with the pellet sensor still asserted is an access that did
not end in retrieval — a distinct behavioral event from a successful one.
- **Retrieval latency.** The interval from `Loaded` to `PelletTaken` is a per-pellet measure of how
quickly the mouse engaged.
- **Consumption-paced reloading.** An experiment can wait for `PelletTaken` before dispensing again, so the
session follows the mouse rather than a fixed schedule. The built-in free-feeding template works this way.
- **Abandonment.** A pellet that reaches `Loaded` and is never taken is visible directly, which lets a task
stop reloading in front of a disengaged mouse instead of accumulating stale pellets.

