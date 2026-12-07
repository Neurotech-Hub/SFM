# Base station hardcoded / tunable values

Living note of Python timings and parameter defaults used by the GUI, experiment
templates, and behavior reports under `packages/dev_gui/`.
**Update this file when you change a default.** Source of truth remains the code;
this is the checklist.

Node firmware constants (dispense motion, sensor confirm windows, CAN opcodes)
live in [HARDCODED_VALUES.md](../../../firmware/docs/HARDCODED_VALUES.md). GUI-exposed experiment
parameters can be overridden at Start without editing code; values here are the
defaults those forms ship with, plus the ones that are *not* on a form.

---

## High-priority (likely to change)


| Value      | Constant / key              | Location | Notes |
| ---------- | --------------------------- | -------- | ----- |
| **150 s**  | `PRESENTATION_TIMEOUT_S`    | `experiment/kit.py` | Mechanical safeguard on the feed/mimic raise-sync gate. Covers one 60 s feed plus one 60 s reload plus travel. Not a behavioral ITI |
| **60 s**   | `DEFAULT_HEARTBEAT_INTERVAL_S` | `app.py` / `node_registry.py` | Interval the GUI pushes to nodes via `SetConfig`. Firmware boot default is 5 s until this lands |
| **3×**     | `HEARTBEAT_OFFLINE_MULTIPLIER` | `node_registry.py` | Seconds without a heartbeat before OFFLINE = interval × 3 (180 s at the 60 s default) |
| **30 s**   | `DISCOVERY_IDLE_TIMEOUT_S`  | `discovery_manager.py` | No new ANNOUNCE/REJOIN for this long → discovery complete |
| **1 s**    | `iti_quiet_s` (all templates) | `experiments/*.json` | Presence must stay clear this long before the next trial when Advance = `presence_clear` |


---

## CAN, discovery, heartbeat


| Value | Constant | Location | Notes |
| ----- | -------- | -------- | ----- |
| 250 kbps | `bitrate` default | `run.py`, `can_manager.py`, `deploy/80-can.network` | Must match firmware TWAI and the HAT overlay |
| 2 | `--nodes` default | `run.py` | Expected node count on the setup screen |
| `can0` | `--interface` default | `run.py` | SocketCAN device; use `vcan0` for the simulator |
| 30 s | `DISCOVERY_IDLE_TIMEOUT_S` | `discovery_manager.py` | Idle window after the last ANNOUNCE/REJOIN |
| 3 s | `MAC_PING_RETRY_S` | `app.py` | Minimum gap between MAC-resolution Pings to the same node |
| 60 s | `DEFAULT_HEARTBEAT_INTERVAL_S` | `app.py` | Pushed to every node after discovery |
| 3× interval | `HEARTBEAT_OFFLINE_MULTIPLIER` | `node_registry.py` | GUI tile + experiment `is_online` share this |
| 1 s | `STALE_CHECK_INTERVAL` | `app.py` | How often the GUI sweeps nodes for missed heartbeats |
| 100 ms | `can.Bus.recv` poll | `can_manager.py` | RX thread poll; not a protocol timeout |
| 20 ms | `can.Bus.send` timeout | `can_manager.py` | Per-frame TX wait |


---

## HAT I/O and camera sync

Pins are BCM numbering, fixed by the custom CAN HAT. See
[deploy/README.md](../deploy/README.md).


| Value | Constant | Location | Notes |
| ----- | -------- | -------- | ----- |
| GPIO 12 / 13 / 6 | `PIN_BNC_IN1` / `IN2` / `OUT` | `io_manager.py` | BNC IN inverted Schmitt; BNC OUT non-inverting + LED |
| GPIO 3 | `PIN_BTN` | `io_manager.py` | Front-panel button |
| GPIO 27 | `PIN_AEO` | `io_manager.py` | Address Enable Out to the first node in the daisy chain |
| 50 ms | `BUTTON_DEBOUNCE_S` | `io_manager.py` | Base-station button debounce |
| 500 ms | `DEFAULT_SYNC_FLASH_MS` | `protocol.py` | Status-LED hold + BNC OUT pulse at session start (`CanCmd.SyncFlash`). Clamped 50–5000 ms |
| 200 µs | `_PULSE_SPIN_MARGIN_S` | `io_manager.py` | Busy-spin tail of a BNC OUT pulse for edge timing |


---

## Presence (base-station side)

The node tracks its own baseline. The GUI only ships the factor, which is the
percent rise above that baseline that counts as presence. A value stored in
`~/.sfm/dev_settings.json` outside 0.2–10 (the old default of 60 was a sigma
multiple) is reset to 1.0 on load.


| Value | Constant | Location | Notes |
| ----- | -------- | -------- | ----- |
| 1.0 | `DEFAULT_PRESENCE_FACTOR` | `dev_settings.py` | Dev-settings default. Percent above baseline |
| 0.2–10 | `PRESENCE_FACTOR_MIN` / `MAX` | `protocol.py` | Clamp on `SetConfig` payload; mirrors firmware |

The opt-in 1 Hz trace is logged to `{session}_presence_trace.csv`, next to the
heartbeat sibling, and is not shown in the event strip. Summarize a run with
`python -m sfm_analysis.analysis.presence_drift SESSION.csv`.


---

## Experiment engine

Shared by every `@exp.script` template (`kit.synchronized_cycle`,
`kit.next_trial_wait`, `kit.after_advance`).


| Value | Constant | Location | Notes |
| ----- | -------- | -------- | ----- |
| 150 s | `PRESENTATION_TIMEOUT_S` | `kit.py` | Raise-sync gate; on timeout the unpresented arm is Recover'd |
| 64 | `MAX_ADVANCES_PER_TICK` | `script.py` | Cap on consecutive yield-resolves in one `step()` so a tight loop cannot spin the GUI |
| 100 ms | `_poll` / `_run` reschedule | `kit.after_advance` | Presence-clear / session-pause poll interval (free-feeding reloads) |
| 5 s | `resolve_advance` `default_delay_s` | `kit.py` | Fallback ITI if a template does not pass its own default |
| [1, 2, 3] | `kit.session` default nodes | `kit.py` | Used when `build()` is called with `nodes=None`. GUI always passes the live roster |


Pellet-taken and presence-clear waits have **no timeout by design**. An animal
that parks on the pad holds the next trial until `end_after` (duration / pellet
cap) or Stop. The wait itself is not written to the log.

---

## Experiment parameter defaults

These are the JSON form defaults (`packages/dev_gui/experiments/*.json`). Changing
the JSON changes what the GUI Start form shows; Python `build()` kwargs are the
fallbacks (kept in sync).


### Shared across templates

| Parameter | Default | Notes |
| --------- | ------- | ----- |
| `next_trial_wait` | `presence_clear` | `fixed_delay` / `presence_clear`; Fixed+Random and Probability also offer `bnc` |
| `iti_quiet_s` | 1.0 | Settle time once presence is clear |
| `minutes` | 0 | 0 = no duration limit |
| `max_pellets` | 0 | 0 = no cap |


### Free feeding (`experiments/free_feeding.json`)

| Parameter | Default | Notes |
| --------- | ------- | ----- |
| `fixed_delay_s` | **30 s** | Reload wait after PelletTaken when Advance = `fixed_delay`. Python fallback `default_delay_s=30.0` |
| `mimic` | n/a | Every node reloads independently; no mimic arm |


### Two-armed bandit (`experiments/two_armed_bandit.json`)

| Parameter | Default | Notes |
| --------- | ------- | ----- |
| `block_size` | 50 | Trials per rich/lean block before the arms flip |
| `p_high` | 0.9 | Rich-arm delivery probability (lean = `1 − p_high`) |
| `mimic` | true | Empty arm runs `DispenseNoFeed` so both plates move |
| `fixed_delay_s` | **5 s** | Python fallback `default_delay_s=5.0` |


### Probability delivery (`experiments/probability_delivery.json`)

| Parameter | Default | Notes |
| --------- | ------- | ----- |
| `fixed_delay_s` | **10 s** | Python fallback `default_delay_s=10.0` |
| `mimic` | true | Non-winning weight > 0 nodes run `DispenseNoFeed` |
| `bnc_channel` | 0 | Used when Advance = `bnc` (0 = BNC IN 1) |
| `probabilities` | empty | Empty → uniform over session nodes |


### Fixed + random (`experiments/fixed_and_random.json`)

| Parameter | Default | Notes |
| --------- | ------- | ----- |
| `fixed_delay_s` | **10 s** | Python fallback `default_delay_s=10.0` |
| `random_prob` | 0.5 | Chance that one Random node feeds this cycle |
| `node_roles` default | `random` | Per-node dropdown; Off / Fixed / Random |
| `mimic` | true | Non-feeding Random nodes run `DispenseNoFeed` |
| `bnc_channel` | 0 | Used when Advance = `bnc` |


---

## Phone notifications (ntfy)


| Value | Constant | Location | Notes |
| ----- | -------- | -------- | ----- |
| 60 s | `DEDUPE_WINDOW_S` | `notifier.py` | Same node + fault code is not sent again inside this window |
| 10 s | `SEND_TIMEOUT_S` | `notifier.py` | Per POST. One retry after a failure, then the error is shown in the Notifications window |
| `https://ntfy.sh` | `DEFAULT_SERVER` | `notifier.py` | Free public server. Override per Pi in the Notifications window |
| `~/.sfm/notify.json` | `DEFAULT_NOTIFY_PATH` | `notifier.py` | Per-lab topic, user name, and which faults to send. Not in git |


---

## Logging and storage


| Value | Where | Notes |
| ----- | ----- | ----- |
| `~/sfm_logs` | `storage.py` | Fallback when no writable external drive is mounted under `/media/<user>/*` |
| 1000 | `LogManager(max_entries=…)` | Display ring only. Heartbeats are excluded. CSV is unbounded and written off the GUI thread |
| 30 | `LOG_VISIBLE_ROWS` | Fixed event-strip widgets in `app.py`. Filters rewrite these in place |
| 0.5 s | `UI_PAINT_INTERVAL` | Status line and pellet counters |
| 1 s | `_FLUSH_INTERVAL_S` | `log_manager.py` background CSV flush |
| 50000 | `_RETAINED_HISTORY` | `experiment/context.py` in-memory command and experiment-log lists |
| 64 chars | `sanitize_session_name` | Session-name filesystem cap |
| `~/.sfm/mac_id_registry.json` | `mac_id_registry.py` | Persistent MAC ↔ Node ID map |
| `~/.sfm/dev_settings.json` | `dev_settings.py` | Presence factor, etc. |
| `~/.sfm/notify.json` | `notifier.py` | ntfy topic and which faults alert the phone |
| `~/.sfm/report_settings.json` | `sfm_analysis.report.naming` (packages/sfm-analysis) | Session-name parse patterns |


---

## Behavior reports

Defaults used when a report design does not override them in
`report/designs/*.json`. These shape analysis, not the live session.
The report generator lives in a separate package,
[`packages/sfm-analysis`](../../sfm-analysis/README.md) — every
`report/...` path below is relative to
`packages/sfm-analysis/src/sfm_analysis/`.


| Value | Constant / option | Location | Notes |
| ----- | ----------------- | -------- | ----- |
| 2 s | `visit_grace_s` | `report/analyses/bandit.py` | Extra window after trial end when attributing first visit / first dome |
| 60 s | `default_trial_window_s` | `report/analyses/bandit.py` | If `bandit_trial_end` is missing, look this far past `arm_presented` |
| 5 min | `meal_gap_s` = 300 | `report/analyses/free_feeding.py`, `report/designs/free_feeding.json` | Split free-feeding takes into meals when the inter-take gap exceeds this. Modeling choice, not a measured constant |
| 0.25 s | `dedup_window_s` | `report/metrics.py` `dome_bouts` | Collapse `DomeOpened` milestone + InputChanged edge for the same physical open |
| 600 s floor, adaptive above | `window_s` / `min_window_s` | `report/sections/timeline.py` `session_raster_section` | Raster detail-panel width. Adaptive by default: `max(min_window_s, duration/12)`, so a run caps at ~12 panels instead of growing without bound; `min_window_s` raises the short-run floor (free_feeding: 900 s), `window_s` pins a fixed width regardless of duration |
| 2 (days) | (threshold, not a named constant) | `report/sections/timeline.py` `actogram_section` | Minimum distinct calendar days of activity before the actogram renders at all |
| 5 / 15 | `pre` / `post` | `report/designs/two_armed_bandit.json` | Reversal-curve trials before/after a block flip |
| 5 | `rolling_window` | `report/designs/two_armed_bandit.json` | Block-curve smoothing window (trials) |
| 8 | `_MIN_TRIALS_FOR_CURVE` | `report/sections/bandit.py` | Skip choice/reversal charts below this many analyzed trials |
| 3 / 15 | `streak` / `max_post` | `report/analyses/bandit.py` `trials_to_criterion` | Criterion = 3 consecutive new-rich choices, searched within 15 post-flip trials |
| `first_visit` | `choice_source` | `report/designs/two_armed_bandit.json` | Choice = first MousePresence after both arms presented (not the take) |


---

## How to change

1. Edit the named constant, JSON `"default"`, or function kwarg listed above.
2. If the value is a GUI form default, keep `experiments/<name>.json` and the
   Python `build()` / `default_delay_s` fallback in agreement.
3. Update the corresponding row in this document.
4. Prefer a JSON / GUI parameter over a new magic number whenever the value is
   session- or site-specific.
