# SFM Developer GUI

Web interface (the *Rig Map*) and engine for the **Spatial Foraging Module (SFM)** —
a base station plus multiple **SFM** nodes on a Raspberry Pi 5. They share one
**CAN** bus (Controller Area Network): the communication wire all nodes are
connected to. A **CAN event** is a frame a node posted on that bus (Loaded,
Pellet Taken, Fault, sensor edge, …), as opposed to an experiment-engine
(`EXP`) row the GUI invented.

## Requirements

- Raspberry Pi 5 with the station HAT (`can0`)
- Python 3.9+
- Monitor attached (or Raspberry Pi Remote for headless access)

## First-time hardware bring-up

Before running the base station against real hardware, configure the CAN
controller device tree overlay and bring up `can0`. This only needs to be
done once per Pi:

```bash
cd packages/dev_gui/deploy
sudo ./setup-can.sh            # reboots automatically if needed
sudo ./setup-can.sh --verify   # confirm can0 is healthy after reboot
```

See [deploy/README.md](deploy/README.md) for the manual steps and
troubleshooting if `--verify` reports a failure.

## Install

```bash
cd packages/dev_gui
pip install -r requirements.txt --break-system-packages
```

## Run

The base station is two processes: the **engine** (owns the CAN bus and the BNC
lines) and the **gateway** (serves the web page). Install them as user services,
then open the page:

```bash
cd packages/dev_gui/deploy
./install-gui.sh                 # writes the two units for your user (no sudo)
systemctl --user start sfm-engine sfm-gateway
# open http://127.0.0.1:8080/
```

See [deploy/README.md](deploy/README.md) for start-at-boot, kiosk mode, real-time
priority and what happens when something stops. To run them by hand instead:

```bash
cd packages/dev_gui
python -m base_station.service       # the engine
python -m base_station.gateway       # the page, on 127.0.0.1:8080
```

```bash
# Behavior report from session CSVs (interactive session picker):
python run_report.py

# Virtual CAN for testing (no hardware needed):
sudo modprobe vcan
sudo ip link add dev vcan0 type vcan
sudo ip link set up vcan0

# Terminal 1 — simulate 3 nodes:
python node_simulator.py --interface vcan0 --nodes 3

# Terminal 2 — the engine on the same bus:
python -m base_station.service --interface vcan0 --nodes 3

# Terminal 3 — the page:
python -m base_station.gateway
```

For `run_report.py` options (list sessions, combine cohorts, date filters, designs,
and more), see [Behavior reports](#behavior-reports-session-csv--printable-html).

Timings and parameter defaults used by the GUI, experiments, and reports:
[docs/BASE_STATION_HARDCODED_VALUES.md](docs/BASE_STATION_HARDCODED_VALUES.md).

## Engine options

```
python -m base_station.service --help

  --interface, -i  SocketCAN interface name  (default: can0)
  --bitrate,   -b  CAN bitrate in bps        (default: 250000)
  --nodes,     -n  Number of expected nodes  (default: 2)
  --log-dir        Directory for CSV logs    (default: external drive if mounted, else ~/sfm_logs)
```

These pre-fill the Connect step; you can still change them there before connecting.
The gateway takes `--port` (default 8080). Run either with `--help` for the rest.

## Node simulator options

Bring up `vcan0` first (required once per boot; does not persist across reboots):

```bash
sudo modprobe vcan
sudo ip link add dev vcan0 type vcan
sudo ip link set up vcan0
```

```
python node_simulator.py --help

  --interface, -i  SocketCAN interface       (default: vcan0)
  --nodes,     -n  Number of nodes           (default: 3)
  --fault-rate     Fault probability 0.0–1.0 (default: 0.0)
  --skip-discovery Use REJOIN instead of ANNOUNCE
```

## Tests

Base-station tests (GUI, CAN, experiments, discovery, node registry) and
report/analysis tests are two separate suites now that reporting lives in
its own package (see [Behavior reports](#behavior-reports-session-csv--printable-html)):

```bash
# Base station
cd packages/dev_gui
pip install -r requirements.txt   # includes -e ../sfm-analysis
python -m pytest tests/ -v

# Report / analysis SDK
cd packages/sfm-analysis   # from the repo root
pip install -e ".[dev]"
pytest
```

## Experiment engine

Behavioral tasks live under
[`base_station/experiment/`](base_station/experiment/). Nodes stay dumb
(commands in, events out); the template decides what to do next. **You
always start a session from the GUI** — pick a template, fill the form,
enter a session name, click Start. The node tiles and event log stay live
while it runs.

### Quick start — free feeding against the simulator

```bash
# Terminal 1 — fake nodes (Linux / Pi; needs vcan0 — see above)
python node_simulator.py --interface vcan0 --nodes 3 --skip-discovery

# Terminal 2 — the engine on the same bus, then the page (Terminal 3)
python -m base_station.service --interface vcan0 --nodes 3
python -m base_station.gateway
```

On the Experiment panel: choose **Free Feeding**, set Advance / duration
if you want, enter a session name, Start.

### Write your own experiment

A GUI-hosted template is two files with the same name: a `build()` factory
and a JSON parameter schema. File layout and two copy-from starters
(event-based round-robin, and an `@exp.script` BNC-paced FR1):
[examples/templates/](examples/templates/). Authoring guide:
[`base_station/experiment/README.md`](base_station/experiment/README.md).

```python
from ..runner import Experiment

def build(nodes=None, *, name="my_task", delay_s=2.0, **_):
    exp = Experiment(nodes=list(nodes or [1, 2, 3]), name=name)

    @exp.on_start
    def start(control):
        for n in control.nodes:
            control.dispense(n)

    @exp.on_pellet_taken
    def reload(control, event):
        control.after(delay_s, lambda: control.dispense(event.node_id),
                      node=event.node_id)

    return exp
```

Copy that to `base_station/experiment/templates/my_task.py` and add
`experiments/my_task.json`; it appears in the GUI on the next launch.

### Built-in templates

| Name | Module | Behavior |
|------|--------|----------|
| `free_feeding` | `base_station.experiment.templates.free_feeding` | Dispense on all nodes at start; after each pellet taken, wait (`fixed_delay` or `presence_clear`) and re-dispense; end on duration and/or pellet cap |
| `fixed_and_random` | `base_station.experiment.templates.fixed_and_random` | Per-node role (off/fixed/random); advance by fixed delay, presence-clear, or BNC |
| `probability_delivery` | `base_station.experiment.templates.probability_delivery` | Each cycle delivers on one node, chosen by weighted random draw; same shared advance |
| `two_armed_bandit` | `base_station.experiment.templates.two_armed_bandit` | Two-armed bandit: both arms move each trial, only one delivers, reward probability flips every `block_size` trials |

### API surface

- **Events** (`EventKind`): `ON_PLATE`, `LOADED`, `PELLET_TAKEN`,
  `NO_FEED_PRESENTED`, `FEED_SKIPPED`, `FAULT`, phase events,
  `PRESENCE_CHANGED`, `PG_CHANGED`, plus derived `DOME_OPENED` /
  `DOME_CLOSED`, `NODE_ONLINE` / `NODE_OFFLINE`, and base-station
  `BNC_IN`, `SESSION_START`, `SESSION_END`.
- **Control actions**: `dispense` (pass `feed=False` for a no-pellet motion-only
  cycle), `recover`, `broadcast_dispense`, `broadcast_recover`, `bnc_pulse`,
  `set_heartbeat_interval`, `after` / `every` timers, named `counter` / `incr`, `log`.
- **Sequential tasks**: `@exp.script` — see `base_station/experiment/README.md` §5.
- **Lifecycle**: `start_when(condition)`, `end_after(hours=…, pellets=…)`,
  `end_when(condition)`.
- **Hosting**: the GUI drives `ExperimentController` →
  `runner.step(now)` (`gui_controller.py`). Tests use
  `exp.make_runner(); runner.inject(...); runner.step(now)` with no CAN.

Every CAN frame, BNC edge, and `control.log(...)` row lands in the unified
session CSV (`<log_dir>/<session>.csv`).

## Behavior reports (session CSV → printable HTML)

`run_report.py` turns one or more session CSVs into a self-contained,
printable HTML behavior report — no server, no external dependencies
beyond the standard library. Charts are inline SVG; print with Ctrl+P /
Cmd+P. An interactive pan/zoom timeline is embedded by default (one
inline `<script>`); pass `--no-explorer` for a guaranteed script-free
document.

The report generator itself lives in a separate, cross-platform package —
[`packages/sfm-analysis`](../sfm-analysis/README.md), installable
on its own with `pip install sfm-analysis` on any OS. `run_report.py`
below is a thin wrapper around its `sfm-report` CLI that additionally
plugs in this base station's own log-directory auto-detection (external
drive, else `~/sfm_logs`); see `packages/sfm-analysis/README.md` for the
Python API, the report design/section architecture in full, and the five
things to know before trusting a number computed from a session log.

```bash
# List sessions found on the storage drive (or ~/sfm_logs as a fallback):
python run_report.py --list

# One session, opened in the default browser when done:
python run_report.py EXP-Test-02 --open

# Every session for a cohort, combined into one comparative report:
python run_report.py "cohortA_*" --combine -o /tmp/cohortA.html
python run_report.py --all --since 2026-08-01 --combine

# Check how session names parse into subject/cohort/day (see naming.py):
python run_report.py --check-names
```

```
python run_report.py --help

  target...        Session name, shell glob, or path to a .csv (repeatable)
  --log-dir         Default: auto-detected external drive / ~/sfm_logs
  --list            List discovered sessions and exit
  --list-designs    List report designs and exit
  --check-names     Show how each session name parses and exit
  --combine         One comparative report over all targets
  --all             Every session in --log-dir
  --demo            Render the bundled demo session (no rig or log dir needed)
  --since, --until  Filter by date (YYYY-MM-DD)
  --run             Only this run_id (a file can hold several)
  --design          Force a report design instead of resolving by experiment
  --align           Combined-report time alignment: relative | wall | trial | event:<name>
  --out, -o         Output file (single report) or directory (multiple)
  --no-explorer     Skip the embedded interactive timeline (guaranteed script-free, leaner output)
  --open            Open the result in your default browser when done
```

See [packages/sfm-analysis/README.md](../sfm-analysis/README.md#the-interactive-timeline)
for the interactive timeline every report embeds by default: real
pan/zoom/brush-to-zoom over the same timeline data the static raster
panels show, right in the one self-contained report file — `--no-explorer`
is the escape hatch back to a guaranteed script-free document.

**How it's structured** (mirrors the experiment engine's own
JSON-schema/Python split): a report **design** —
[`report/designs/<name>.json`](../sfm-analysis/src/sfm_analysis/report/designs/)
— declares which **sections** to render and in what order; sections are
plain Python functions registered under
[`report/sections/`](../sfm-analysis/src/sfm_analysis/report/sections/).
The design is picked automatically from the session's `experiment` field
(`session_start`'s `fields_json`), falling back to `default.json` for
anything without a matching design or with no `session_start` at all.
Metrics (retrieval latency, presence bouts, dispense cycles, bandit
choice/WSLS/reversal, …) live in
[`report/analyses/`](../sfm-analysis/src/sfm_analysis/report/analyses/)
and
[`report/metrics.py`](../sfm-analysis/src/sfm_analysis/report/metrics.py),
separately from the HTML that renders them, so the numbers themselves are
testable without parsing HTML.

Add a new comparative view or per-experiment section by writing a
function returning a `SectionResult` and adding its `module.function` ref
to the relevant `report/designs/*.json` — no changes to `run_report.py`
or the render pipeline needed. Copy-from starter:
[`packages/sfm-analysis/examples/report_design/`](../sfm-analysis/examples/report_design/).
See [packages/sfm-analysis/README.md](../sfm-analysis/README.md)
for the full picture, including the Python API for custom analysis.

## Base station I/O (BNC, AEO, button)

The main screen includes a **BNC / Sync I/O** panel between the node grid and
the event log:

- **BNC IN 1 / BNC IN 2** — a label, an enable, and one action per edge
  (`dispense_all`, `recover_all`, `ping_all`, `reqstatus_all`,
  `start_experiment`, `stop_experiment`).
- **BNC OUT** — a label, a pulse width, and a trigger matched against incoming
  CAN event names (or `any_event` to match all events). A "Manual Pulse"
  button fires a one-shot pulse for bench testing regardless of the enable
  state.

All GPIO for BNC I/O, the user button, and AEO (daisy-chain discovery enable)
is centralized in [base_station/io_manager.py](base_station/io_manager.py). It degrades
to a harmless simulation mode automatically when no GPIO backend
(`gpiod`/`RPi.GPIO`) or hardware is available — e.g. when developing against
`vcan0` on a non-Pi machine.

### Timing and sync with other equipment

The engine ([base_station/engine.py](base_station/engine.py)) timestamps things
when they happen, not when it gets round to them:

- **BNC IN** edges carry their direction and the kernel's capture time
  (libgpiod). A 10 ms pulse is measured as 10 ms even if two edges are read
  together, and a gap in the kernel's sequence numbers is logged as
  `missed_edges`. With the `RPi.GPIO` fallback there is no edge timestamp;
  rows say `capture: software`.
- **CAN** rows carry the kernel's arrival time of the frame.
- **BNC OUT** has one thread that owns the line. A pulse asked for while
  another is running is refused and logged (`BNC OUT pulse refused`), never
  allowed to cut the first short. Each pulse is logged once, when it ends, with
  the measured width and the delay from the request.
- BNC rows have `source="BNC"`. Each session's `session_start` row records
  `timebase` (`capture-v1`), `bnc_backend`, `bnc_edge_capture` and
  `clock_offset_s`; a log without `timebase` was written before this and its
  rows carry the time each frame was processed. A `ClockStep` row marks any
  jump of the wall clock.

BNC inputs have a `mode` (the default, `edge`, is the behaviour above):

| mode | meaning |
|---|---|
| `pulse` | a signal active for at least `min_width_ms` is one pulse and runs `action`; a shorter one is logged as `IN1 pulse rejected` |
| `level` | going active runs `action`, going inactive runs `release_action` |
| `log_only` | edges are logged and given to a running experiment; nothing else happens |

`active_high` says which BNC level counts as active.

**An input can only start a session that was armed by hand** (`arm_start`).
Arming checks the setup first (session name, nodes, that the experiment builds
with them, that an enabled input is set to start one, and that a `level`
input is not already active). It is used up by the start, and never carries
over a run or a restart. A start is refused, logged (`BNC Start Rejected`) and
shown to the operator when it is not armed, a session is already running, a
node in the task is offline or in fault, or Re-discover is changing IDs.
Pulse starts that were refused for a node problem stay armed.

BNC OUT signals **one** thing at a time (`mapping`): `off`, `session_start_sync`,
`session_start_stop` (the end pulse is twice as wide), `trial` (a pulse per
trial, and a double-width one at the end), `node_event` (a named event from any
node, pulsed straight from the CAN receive thread), or `periodic`. The default,
`legacy`, is the original behaviour: a 500 ms pulse at session start, plus
the `trigger` pulses above. Settings are saved in `~/.sfm/bnc_settings.json`
once a front-end calls `engine.enable_bnc_persistence()`.

#### Timing accuracy: 1 ms

**The time written in the CSV for a BNC edge or BNC OUT pulse is within 1 ms of when it happened.**
That is the accuracy of the log, and it holds however busy the base station is: the time comes from
the moment of the edge, not from when the engine or the CSV writer got to the row.

| What | Where the time comes from | Measured error (Pi 5, 1000 pulses, written CSV against the kernel's stamp of the same edge) |
|---|---|---|
| BNC IN edge and pulse width | libgpiod kernel stamp of the edge | this stamp is the reference; it is taken a few µs after the electrical edge (interrupt latency: 8 µs median, 24 µs worst against the pin write) |
| BNC OUT pulse row | middle of the pin write (nothing stamps an output edge); `rise_uncertainty_us` in `fields_json` says how wide that window was, normally a few µs | idle: p99 0.10 ms, worst 0.24 ms. Four busy programs: p99 0.08 ms, worst 0.30 ms |
| CAN rows | kernel arrival stamp of the frame at the base station | by design, same clock; not separately measured |
| `timestamp_ms` / `timestamp_iso` columns | one rounded millisecond; the two always agree | within 0.5 ms of the time above |

What 1 ms does and does not cover:

- **Covered:** every row is on one clock, so BNC, CAN and experiment rows line up with each other to
  1 ms. Your other equipment lines up through the shared BNC edge: the pulse on the wire and the row
  in the CSV are the same instant. `fields_json` on BNC rows carries the exact `t_mono` (µs) when you
  need finer than the millisecond columns.
- **Not the same thing, and not guaranteed:** the delay between a node event and the BNC OUT pulse
  it triggers. The log records when the pulse really went out, so a late pulse is logged late, not
  hidden. Measured p99: about 0.4–0.5 ms with GC freeze (the service default) and real-time priority,
  1.2 ms (worst 4.8 ms) with four busy programs, no real-time priority and a normal-priority test sender. Real-time priority is
  opt-in (see [deploy/README.md](deploy/README.md)).
- **Not included:** the node's own delay from sensor to CAN frame, and CAN bus time (about 0.5 ms a
  frame at 250 kbit/s). Both are on the node side of the kernel stamp.
- **Needs:** the libgpiod backend (rows say `capture: kernel`; the `RPi.GPIO` fallback has no edge
  stamp, so the 1 ms is not claimed there), and a wall clock that is not stepped (a `ClockStep` row
  marks any jump). Absolute time of day depends on NTP; the Pi has no battery clock.
- **Not yet done:** a cross-check against an external DAQ or oscilloscope recording the same BNC OUT.
  The figures above are the Pi measuring itself over a BNC OUT to BNC IN 0 cable.

The measurements, the conditions and how to repeat them are in [bench/README.md](bench/README.md);
raw results are in `bench/results/`. To repeat: `systemctl --user stop sfm-engine`, cable BNC OUT to
BNC IN 0, then `python -m bench.engine_loopback --count 1000 --can vcan0` (it reads the written CSV
and prints `logged_minus_edge_us` and `csv_ms_diff_us`, each checked against 1 ms).

## Phone notifications (ntfy)

The **Notifications** button on the main screen sends a phone alert when a node
faults with `PelletLost`, `FeedTimeout`, or `ActuatorTimeout`. Each base
station has its own settings in `~/.sfm/notify.json`, so each lab picks its own
topic and which of those three faults to send. Nothing is sent until a topic is
set.

1. Install the ntfy app (free on iOS and Android) or open [ntfy.sh](https://ntfy.sh).
2. In the GUI, type a topic (letters, digits, `-` and `_`), enter your name in
   **User name**, then click **Save**. The topic is the password on the free
   server — make it long and random, and don't reuse another lab's topic.
3. Subscribe to that topic in the app.
4. Click **Send test**. The phone should show the test within a few seconds.

In the Rig Map web page the same settings are in the **Phone notifications** card on the
Connect step. It works before you connect to the bus, and **Make a random topic** fills in a long
random one. Saving keeps anything else already in `notify.json` (an access token, other fault
types) exactly as it is, and the card says so when there is something it doesn't show.

The server field stays `https://ntfy.sh` unless the lab runs its own ntfy server.
A repeat of the same fault on the same node inside 60 seconds is not sent again.

## File structure

```
packages/dev_gui/
├── requirements.txt           # python-can, RPi.GPIO, gpiod, aiohttp,
│                               # and -e ../sfm-analysis
├── run_report.py             # Thin wrapper around sfm_analysis.cli.report
│                              # (see packages/sfm-analysis/ below)
├── node_simulator.py         # Fake SFM nodes for vcan0 testing
├── experiments/              # JSON parameter schemas (drives the GUI form)
│   ├── free_feeding.json
│   ├── fixed_and_random.json
│   ├── probability_delivery.json
│   └── two_armed_bandit.json
├── examples/templates/       # Copy-from custom templates (not auto-loaded)
├── docs/                     # Base-station tunables
├── deploy/                   # One-time Pi setup: MCP2515 device tree overlay,
│                              # systemd-networkd unit — see deploy/README.md
├── tests/
│   ├── test_hat.py           # Interactive hardware validation (not pytest)
│   ├── test_run_report_shim.py  # Covers only the run_report.py wrapper itself
│   └── test_*.py             # Automated unit tests (pytest)
├── base_station/
    ├── protocol.py           # Re-export shim -> sfm_analysis.protocol
    ├── can_manager.py        # SocketCAN wrapper (threaded RX)
    ├── io_manager.py         # BNC I/O, button, AEO GPIO (non-CAN)
    ├── discovery_manager.py  # ANNOUNCE/ASSIGN/REJOIN via IOManager.drive_aeo()
    ├── mac_id_registry.py    # Persistent MAC ↔ Node ID dictionary (~/.sfm/…)
    ├── node_registry.py      # Per-node live state (session)
    ├── notifier.py           # ntfy phone alerts for node faults (~/.sfm/notify.json)
    ├── log_manager.py        # Ring buffer + CSV auto-save (schema from sfm_analysis.logs)
    ├── storage.py            # Writer-side log-dir resolution (no engine import)
    ├── engine.py             # Everything that must keep running: CAN, logging, discovery,
    │                         #   BNC, pellets, experiment host (tick()-driven)
    ├── host.py               # Runs the engine's tick loop on its own thread
    ├── service.py            # Engine process: NDJSON over a Unix socket
    ├── gateway.py            # aiohttp: serves the page, WebSocket state, POST commands
    ├── commands.py           # The commands the page can send
    ├── web/                  # The Rig Map page (plain ES modules + SVG + CSS)
    └── experiment/           # Event-driven task engine (hosted by the engine)
        ├── README.md         # How to author a custom template
        ├── events.py         # EventKind + CAN → NodeEvent normalizer
        ├── context.py        # ExperimentControl: actions, timers, counters
        ├── script.py         # @exp.script sequential-generator scheduler
        ├── runner.py         # Experiment API + tick loop
        ├── schema.py         # JSON → build() (resolve_builder, no registry)
        ├── kit.py            # Shared template boilerplate
        ├── gui_controller.py # Engine-side host for the runner
        └── templates/        # Built-in build() factories (one module per JSON)
            ├── free_feeding.py
            ├── fixed_and_random.py
            ├── probability_delivery.py
            └── two_armed_bandit.py
```

The behavior-report generator itself — `report/`, its `designs/*.json`,
`protocol.py`, and `logs.py` — moved to
[`packages/sfm-analysis/`](../sfm-analysis/README.md), a
separate, cross-platform, independently pip-installable package; see its
README for that tree and the Python API.

## Persistent MAC ↔ Node ID map

The base station keeps a dictionary of discovered modules in
`~/.sfm/mac_id_registry.json` (created automatically):

```json
{
  "version": 1,
  "mappings": {
    "AA:BB:CC:DD:EE:01": 1,
    "AA:BB:CC:DD:EE:02": 2
  }
}
```

- On **ANNOUNCE**, if the MAC is already in the file the same ID is re-assigned;
  otherwise the next free ID is used and written to the file after **ACK**.
- On **REJOIN**, if the node's NVS ID disagrees with the file, the base station
  sends **ASSIGN** with the historical ID so the mapping stays stable.
- **Re-discover** wipes this file (and broadcasts `ClearId` to node NVS), then
  rediscovers and rebuilds the dictionary from scratch.

## CAN frame reference

**CAN** is the shared communication bus every feeder node is connected to.
Commands go base → node; a **CAN event** is the opposite direction — a node
telling the bus (and therefore the base station) that something just happened
on that module.

| Direction      | CAN ID           | Content                        |
|---------------|------------------|-------------------------------|
| base → node   | `0x100 + nodeId` | Command (Dispense, Recover, …)  |
| base → all    | `0x100`          | Broadcast command             |
| node → base   | `0x200 + nodeId` | Periodic heartbeat/status snapshot |
| node → base   | `0x300 + nodeId` | Immediate event (dispense, fault, Pong, input change) |
| node → base   | `0x080`          | ANNOUNCE (first boot)         |
| base → node   | `0x081`          | ASSIGN (node ID assignment)   |
| node → base   | `0x082`          | ACK                           |
| node → base   | `0x083`          | REJOIN (returning node)       |

Broadcast command opcodes include `ClearId` (`0x07`) — the GUI **Re-discover**
button clears `~/.sfm/mac_id_registry.json`, broadcasts ClearId so every node
wipes its NVS ID, then rediscovers and rebuilds the MAC↔ID dictionary.

`InputChanged` event payloads are `[0x06, inputId, active]`, where input IDs
are pellet=`1`, load position=`2`, dome=`3`, and presence=`4`. These events update the GUI
indicators and log immediately; heartbeats remain the periodic recovery
snapshot.

BNC IN/OUT activity is not a CAN frame — it is logged in the event log with
`frame_type="BNC"` for a unified timeline alongside CAN traffic.
