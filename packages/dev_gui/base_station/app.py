"""
app.py — SFM Developer GUI main application.

Two screens:
  1. Setup  — configure CAN interface, node count, mode, logging.
  2. Main   — node grid + broadcast bar + event log panel.

The DearPyGui render callback fires every frame (~60 fps).  Each frame:
  1. Drain the CanManager RX queue.
  2. Classify and dispatch each received frame.
  3. Tick the DiscoveryManager for timeout detection.
  4. Run staleness checks every second.
  5. Repaint status text a few times a second, and the event strip only
     when a non-heartbeat row arrives.
"""

from __future__ import annotations

import argparse
import queue
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import dearpygui.dearpygui as dpg

from .can_manager import CanManager
from .discovery_manager import DiscoveryManager, DiscoveryPhase
from .io_manager import BNCInputConfig, BNCOutputConfig, IOManager
from .log_manager import LogEntry, LogManager, sanitize_session_name
from .mac_id_registry import DEFAULT_REGISTRY_PATH, MacIdRegistry
from .dev_settings import DEFAULT_PRESENCE_FACTOR, DevSettings
from .notifier import KNOWN_FAULTS, Notifier, NotifySettings
from . import storage
from .node_registry import (
    NodeRegistry,
    offline_timeout_for_heartbeat,
)
from .experiment import ExperimentController, load_experiment_defs
from .experiment.schema import (
    DEFAULT_EXPERIMENTS_DIR,
    ExperimentDef,
    ExperimentParam,
    param_visible,
)
from .pellet_ledger import NodeTally, PelletLedger
from .protocol import (
    CanCmd,
    CanEvent,
    DispenseState,
    InputId,
    classify_frame,
    format_mac,
    fault_user_message,
    node_id_from_event_id,
    node_id_from_hb_id,
    node_id_from_trace_id,
    parse_event,
    parse_event_context,
    parse_fault_code,
    parse_input_changed,
    parse_heartbeat,
    parse_discovery,
    parse_presence_cal,
    parse_presence_stuck,
    parse_dome_bout,
    parse_presence_trace,
    parse_config_applied,
    parse_pellet_reload,
    parse_firmware_info,
    PELLET_RELOAD_MAX,
    config_applied_factor,
    build_setconfig_heartbeat,
    build_setconfig_presence_factor,
    build_setconfig_presence_trace,
    build_sync_flash,
    DEFAULT_SYNC_FLASH_MS,
    CAN_EVENT_DISPLAY_NAME,
    CAN_CMD_PURPOSE,
    behavioral_input_log_name,
    normalize_event_match_key,
    CONFIG_HEARTBEAT_INTERVAL,
    CONFIG_PRESENCE_FACTOR,
    CONFIG_PRESENCE_TRACE,
    CONFIG_TYPE_NAME,
    PRESENCE_FACTOR_MIN,
    PRESENCE_FACTOR_MAX,
    CAN_ID_ANNOUNCE,
    CAN_ID_ASSIGN,
    CAN_ID_ACK,
    CAN_ID_REJOIN,
    DISCOVERY_IDS,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

WINDOW_W = 1500
WINDOW_H = 1200        
TILE_W   = 320
TILE_H   = 370  # room for fault text, pellet counts, and the presence baseline line
FAULT_TEXT_WRAP = TILE_W - 24  # stay inside child_window padding/border
LOG_VISIBLE_ROWS = 30  # fixed event-strip rows; created once, updated in place
LOG_TABLE_HEIGHT = 220
STALE_CHECK_INTERVAL = 1.0  # seconds between staleness sweeps
UI_PAINT_INTERVAL = 0.5     # status line and pellet counters, not every frame
DEFAULT_HEARTBEAT_INTERVAL_S = 60  # default node heartbeat interval (seconds)
MAC_PING_RETRY_S = 3.0  # min seconds between MAC-resolution Pings to the same node
DEFAULT_EXPERIMENT_NAME = "free_feeding"  # matches experiments/free_feeding.json "name"
SYNC_FLASH_MS = DEFAULT_SYNC_FLASH_MS  # camera-sync status LED hold + BNC OUT pulse duration

# Commands that must never be sent to a node whose plate is already occupied
# — a real pellet is never delivered twice, system-wide, whether the command
# comes from a running experiment (see ExperimentControl.dispense()) or a
# manually-clicked GUI button.
_PELLET_GATED_CMDS = {CanCmd.Dispense, CanCmd.DispenseNoFeed}

# Short purpose strings for COMMAND rows in the event log.
COMMAND_PURPOSE = CAN_CMD_PURPOSE

BNC_IN_ACTIONS = [
    "(none)",
    "dispense_all",
    "recover_all",
    "ping_all",
    "reqstatus_all",
    "start_experiment",
    "stop_experiment",
]


# _get_default_log_dir / _validate_log_dir moved to storage.py so headless
# tools (e.g. run_report.py) can resolve the log directory without importing
# dearpygui. Re-exported here under their historical names — no behavior change.
_get_default_log_dir = storage.default_log_dir
_validate_log_dir = storage.validate_log_dir


def _bnc_out_trigger_items() -> list:
    display_names_set = set(CAN_EVENT_DISPLAY_NAME.values())
    # Behavioral InputChanged names that appear in the log (pellet/load
    # edges are suppressed; dome close has no CanEvent milestone).
    display_names_set.update({
        "Dome closed",
        "MousePresence Detected",
        "MousePresence Cleared",
    })
    # Start with display names
    names = sorted(display_names_set)
    # Add raw event names not already in display map (exclude Pong, InputChanged)
    for ev in CanEvent:
        if ev.name not in ("Pong", "InputChanged") and ev.name.lower() not in {n.lower() for n in names}:
            names.append(ev.name)
    names = sorted(set(names))
    return ["any_event"] + names

# Status dot color tags (registered once at startup)
_COLOR_GREEN  = (60,  200, 80,  255)
_COLOR_BLUE   = (60,  130, 220, 255)
_COLOR_CYAN   = (50,  200, 220, 255)
_COLOR_YELLOW = (220, 200, 50,  255)
_COLOR_RED    = (220, 50,  50,  255)
_COLOR_GREY   = (120, 120, 120, 255)
_COLOR_AMBER  = (230, 140, 30,  255)


# ---------------------------------------------------------------------------
# Base-station-side dispense scheduler
# ---------------------------------------------------------------------------
# "SetConfig" on a node tile configures a base-station-driven dispense
# schedule for that node — either a fixed interval, or "chained" to fire a
# set delay after another node dispenses. This does NOT touch the node's
# NVS/firmware config; it purely drives CanCmd.Dispense from the GUI.

@dataclass
class ScheduleConfig:
    mode: str = "off"                  # "off", "interval", "chained"
    interval_minutes: float = 10.0
    chained_node_id: int = 1
    chained_delay_minutes: float = 5.0
    next_fire_time: Optional[float] = None   # absolute time.time(), "interval" mode
    armed_fire_time: Optional[float] = None  # absolute time.time(), "chained" mode

    @property
    def summary(self) -> str:
        if self.mode == "interval":
            return f"Every {self.interval_minutes:g} min"
        if self.mode == "chained":
            return f"{self.chained_delay_minutes:g} min after Node {self.chained_node_id}"
        return "Off"

    @property
    def due_time(self) -> Optional[float]:
        """Absolute deadline for the next dispense, if one is pending."""
        if self.mode == "interval":
            return self.next_fire_time
        if self.mode == "chained":
            return self.armed_fire_time
        return None

    def countdown_str(self, now: Optional[float] = None) -> str:
        """
        Human-readable remaining time until the next dispense.

        Returns "" when Off, "waiting" when chained but not yet armed,
        otherwise "Xm YYs" (or "Xh Xm YYs" for longer intervals).
        """
        if self.mode == "off":
            return ""
        due = self.due_time
        if due is None:
            return "waiting" if self.mode == "chained" else ""
        remaining = max(0.0, due - (now if now is not None else time.time()))
        # Ceil so the display only hits 0m 00s when the schedule is truly due.
        total_s = int(remaining + 0.999) if remaining > 0 else 0
        hours, rem = divmod(total_s, 3600)
        minutes, seconds = divmod(rem, 60)
        if hours:
            return f"{hours}h {minutes}m {seconds:02d}s"
        return f"{minutes}m {seconds:02d}s"

    def display_line(self, now: Optional[float] = None) -> str:
        """Full schedule label for the node tile, including live countdown."""
        if self.mode == "off":
            return "Schedule: Off"
        countdown = self.countdown_str(now)
        if not countdown:
            return f"Schedule: {self.summary}"
        return f"Schedule: {self.summary} · {countdown}"


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------

class SFMApp:
    """Top-level application controller."""

    def __init__(self, args: argparse.Namespace) -> None:
        self._args = args
        self._can: Optional[CanManager] = None
        self._registry: Optional[NodeRegistry] = None
        self._discovery: Optional[DiscoveryManager] = None
        self._log: Optional[LogManager] = None
        self._mac_registry = MacIdRegistry(DEFAULT_REGISTRY_PATH)
        self._last_stale_check = 0.0

        # Base station owns the pellet numbers that reach the log and the
        # report; node counters run from power-on and are read only as a
        # dropped-frame witness. Reset on every open_session().
        self._pellets = PelletLedger()
        # What the Experiment panel and node tiles show: the ledger read live
        # for the run's nodes while it runs, then frozen when it ends (the
        # ledger keeps counting manual dispenses between runs).
        self._pellet_run_nodes: List[int] = []
        self._pellet_snapshot: Optional[Dict[int, NodeTally]] = None

        # Developer Menu values (presence factor) persisted across restarts —
        # see dev_settings.py.
        self._dev_settings = DevSettings()
        # Phone alerts for node faults. Each Pi has its own ~/.sfm/notify.json.
        self._notifier = Notifier(NotifySettings())
        # Save/test notes for the Notifications window, shown until a send result is newer.
        self._notify_note = ""
        self._notify_note_at = 0.0
        self._notify_note_ok: Optional[bool] = None

        # IOManager owns all base-station GPIO except CAN (BNC I/O).
        # Created up front (not tied to CAN session) since it degrades to a
        # harmless no-op when no GPIO hardware is present.
        self._io = IOManager()

        # BNC configuration — deliberately free-form placeholders; see
        # io_manager.BNCInputConfig / BNCOutputConfig docstrings.
        self._bnc_in1_cfg = BNCInputConfig(label="BNC IN 0")
        self._bnc_in2_cfg = BNCInputConfig(label="BNC IN 1")
        self._bnc_out_cfg = BNCOutputConfig(label="BNC OUT")
        self._bnc_tiles: Dict[str, dict] = {}
        self._bnc_edge_queue: "queue.Queue[tuple[str, float]]" = queue.Queue(maxsize=256)

        # GUI state
        self._screen = "setup"
        self._node_tiles: Dict[int, dict] = {}   # node_id → {tag dict}
        self._log_filter_node = 0                # 0 = all
        self._log_filter_type = "All"
        self._last_panel_paint = 0.0
        self._last_display_generation = -1
        self._hb_interval_s = float(DEFAULT_HEARTBEAT_INTERVAL_S)
        # Nodes that have already received (or been covered by) a SetConfig
        # HeartbeatInterval push this session. Cleared on Re-discover so a
        # rebooted node at firmware's 5s default gets reconfigured.
        self._hb_configured_nodes: set = set()
        self._hb_last_push_ts: float = 0.0
        # True after SetConfig was pushed because every expected node slot
        # has been recognized (discovery MAC present). Cleared on Re-discover.
        self._hb_roster_configured: bool = False

        # Throttle for MAC-resolution Pings (node_id -> last-sent time.time()).
        self._mac_ping_sent: Dict[int, float] = {}

        # Base-station-side dispense scheduler (per node_id)
        self._schedules: Dict[int, ScheduleConfig] = {}

        # Experiment panel (JSON schema → Python templates)
        self._exp_defs = load_experiment_defs(DEFAULT_EXPERIMENTS_DIR)
        self._exp = ExperimentController()
        # Schema-driven experiment param widgets. Rebuilt on template change.
        self._exp_param_tags: Dict[str, int] = {}          # scalar param.key → widget tag
        self._exp_node_param_tags: Dict[str, Dict[int, int]] = {}  # node param.key → {node_id: tag}
        self._exp_param_groups: List[tuple] = []           # [(ExperimentParam, group_tag)]
        self._exp_input_tags: List[Any] = []               # every input widget (for run-lock)
        self._exp_inputs_locked: bool = False
        self._exp_log_dir = str(Path("~/sfm_logs").expanduser())

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    def run(self) -> None:
        dpg.create_context()
        self._setup_theme()
        self._setup_fonts()
        self._build_setup_screen()
        dpg.create_viewport(
            title="SFM Developer GUI",
            width=WINDOW_W,
            height=WINDOW_H,
            resizable=True,
        )
        dpg.setup_dearpygui()
        dpg.show_viewport()
        if hasattr(dpg, "set_render_callback"):
            dpg.set_render_callback(self._on_render)
        else:
            dpg.set_frame_callback(1, self._make_render_callback())
        dpg.start_dearpygui()
        self._shutdown()
        dpg.destroy_context()

    def _make_render_callback(self):
        """Return a frame callback that reschedules itself for the next frame."""
        def _frame_callback() -> None:
            self._on_render()
            if hasattr(dpg, "get_frame_count"):
                dpg.set_frame_callback(dpg.get_frame_count() + 1, _frame_callback)

        return _frame_callback

    # ------------------------------------------------------------------
    # Theme + Fonts
    # ------------------------------------------------------------------

    def _setup_theme(self) -> None:
        with dpg.theme() as global_theme:
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_color(dpg.mvThemeCol_WindowBg,       (18,  20,  24,  255))
                dpg.add_theme_color(dpg.mvThemeCol_ChildBg,        (26,  28,  35,  255))
                dpg.add_theme_color(dpg.mvThemeCol_FrameBg,        (38,  42,  52,  255))
                dpg.add_theme_color(dpg.mvThemeCol_FrameBgHovered, (50,  56,  70,  255))
                dpg.add_theme_color(dpg.mvThemeCol_Button,         (45,  105, 195, 255))
                dpg.add_theme_color(dpg.mvThemeCol_ButtonHovered,  (60,  130, 220, 255))
                dpg.add_theme_color(dpg.mvThemeCol_ButtonActive,   (30,  80,  170, 255))
                dpg.add_theme_color(dpg.mvThemeCol_Header,         (45,  105, 195, 100))
                dpg.add_theme_color(dpg.mvThemeCol_HeaderHovered,  (60,  130, 220, 150))
                dpg.add_theme_color(dpg.mvThemeCol_TitleBgActive,  (30,  60,  120, 255))
                dpg.add_theme_color(dpg.mvThemeCol_Text,           (220, 225, 235, 255))
                dpg.add_theme_color(dpg.mvThemeCol_Border,         (60,  65,  80,  255))
                dpg.add_theme_style(dpg.mvStyleVar_WindowRounding,  6)
                dpg.add_theme_style(dpg.mvStyleVar_ChildRounding,   6)
                dpg.add_theme_style(dpg.mvStyleVar_FrameRounding,   4)
                dpg.add_theme_style(dpg.mvStyleVar_GrabRounding,    4)
                dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing,     8, 6)
                dpg.add_theme_style(dpg.mvStyleVar_WindowPadding,   12, 12)
        dpg.bind_theme(global_theme)

    def _setup_fonts(self) -> None:
        """Register a Unicode-capable font for the GUI.

        The default DearPyGui font can fall back to replacement glyphs for
        symbols like ●, ○, and other punctuation, which shows up as '?' in the
        UI. Loading a system font with broader Unicode coverage fixes that.
        """
        candidates = [
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            Path("/usr/share/fonts/truetype/freefont/FreeSans.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
        ]
        self._font = None
        self._mono_font = None

        for font_path in candidates:
            if not font_path.exists():
                continue
            with dpg.font_registry():
                self._font = dpg.add_font(str(font_path), 16)
            dpg.bind_font(self._font)
            break

        if self._font is None:
            self._mono_font = None

    # ------------------------------------------------------------------
    # Setup Screen
    # ------------------------------------------------------------------

    def _build_setup_screen(self) -> None:
        vp_w, vp_h = WINDOW_W, WINDOW_H
        win_w, win_h = 480, 540

        with dpg.window(
            tag="setup_window",
            label="SFM Developer GUI",
            width=win_w,
            height=win_h,
            pos=((vp_w - win_w) // 2, (vp_h - win_h) // 2),
            no_close=True,
            no_collapse=True,
            no_move=True,
            no_resize=True,
        ):
            dpg.add_spacer(height=8)
            dpg.add_text("SFM Developer GUI", color=(100, 180, 255, 255))
            dpg.add_text(
                "Spatial Foraging Module — Base Station Control & Monitoring",
                color=(160, 165, 175, 255),
            )
            dpg.add_separator()
            dpg.add_spacer(height=6)

            # -- CAN Interface --
            with dpg.collapsing_header(label="CAN Interface", default_open=True):
                dpg.add_input_text(
                    tag="setup_interface",
                    label="Interface",
                    default_value=self._args.interface,
                    width=160,
                    callback=self._on_check_can_status,
                    on_enter=True,
                )
                dpg.add_input_int(
                    tag="setup_bitrate",
                    label="Bitrate (bps)",
                    default_value=self._args.bitrate,
                    width=160,
                    readonly=True,
                    step=0,
                )
                with dpg.group(horizontal=True):
                    dpg.add_text("Driver status:", color=(160, 165, 175, 255))
                    dpg.add_text("", tag="setup_can_status", color=_COLOR_GREY)
                    dpg.add_button(label="Check", width=60, callback=self._on_check_can_status)

            dpg.add_spacer(height=6)

            # -- Node Configuration --
            with dpg.collapsing_header(label="Node Configuration", default_open=True):
                dpg.add_input_int(
                    tag="setup_num_nodes",
                    label="Number of nodes",
                    default_value=self._args.nodes,
                    width=120,
                    min_value=1,
                    max_value=254,
                    min_clamped=True,
                    max_clamped=True,
                )

            dpg.add_spacer(height=6)

            # -- Logging --
            with dpg.collapsing_header(label="Logging", default_open=True):
                dpg.add_input_text(
                    tag="setup_log_dir",
                    label="Log directory",
                    default_value=_get_default_log_dir(),
                    width=260,
                )
                dpg.add_checkbox(tag="setup_auto_save", label="Auto-save to CSV", default_value=True)

            dpg.add_spacer(height=12)
            dpg.add_separator()
            dpg.add_spacer(height=8)

            # Error text (hidden until needed)
            dpg.add_text("", tag="setup_error", color=(220, 80, 80, 255))

            dpg.add_button(
                tag="setup_start_btn",
                label="   Start Session   ",
                width=200,
                callback=self._on_start_session,
            )

        self._on_check_can_status()

    def _on_check_can_status(self, *_args) -> None:
        """Check whether the configured SocketCAN interface exists and is UP."""
        interface = dpg.get_value("setup_interface").strip() if dpg.does_item_exist("setup_interface") else self._args.interface
        up = self._is_can_interface_up(interface)
        if up:
            dpg.configure_item("setup_can_status", default_value=f"● {interface} online", color=_COLOR_GREEN)
        else:
            dpg.configure_item("setup_can_status", default_value=f"● {interface} not found", color=_COLOR_RED)

    @staticmethod
    def _is_can_interface_up(interface: str) -> bool:
        """Best-effort check via `ip link show <interface>` — never raises."""
        if not interface:
            return False
        try:
            result = subprocess.run(
                ["ip", "link", "show", interface],
                capture_output=True, text=True, timeout=1.0,
            )
            return result.returncode == 0 and "UP" in result.stdout
        except Exception:
            return False

    def _on_start_session(self) -> None:
        interface  = dpg.get_value("setup_interface").strip()
        bitrate    = dpg.get_value("setup_bitrate")
        num_nodes  = dpg.get_value("setup_num_nodes")
        log_dir    = dpg.get_value("setup_log_dir").strip()
        auto_save  = dpg.get_value("setup_auto_save")

        if not interface:
            dpg.set_value("setup_error", "Interface name cannot be empty.")
            return

        # Validate log directory
        if not log_dir:
            log_dir = _get_default_log_dir()
        is_valid, error_msg = _validate_log_dir(log_dir)
        if not is_valid:
            dpg.set_value("setup_error", f"Log directory issue: {error_msg}")
            return

        self._exp_log_dir = log_dir

        # Open CAN
        try:
            self._can = CanManager(interface=interface, bitrate=bitrate)
            self._can.start()
        except Exception as exc:
            dpg.set_value("setup_error", f"CAN error: {exc}")
            return

        # Bring up base-station GPIO (BNC I/O, button, AEO). Degrades to a
        # no-op automatically when no GPIO hardware is present.
        self._io.begin()
        self._io.on_bnc_in1_edge(lambda: self._bnc_edge_queue.put(("IN1", time.time())))
        self._io.on_bnc_in2_edge(lambda: self._bnc_edge_queue.put(("IN2", time.time())))

        # Create subsystems
        self._registry = NodeRegistry(num_nodes)
        self._registry.set_offline_timeout(
            offline_timeout_for_heartbeat(self._hb_interval_s)
        )
        self._hb_configured_nodes.clear()
        self._hb_roster_configured = False
        self._log = LogManager(log_dir=log_dir, auto_save=auto_save)
        # Reload persistent MAC↔ID map in case it was edited on disk
        self._mac_registry.load()
        self._discovery = DiscoveryManager(self._can, self._io, self._mac_registry)
        self._discovery.on_node_discovered(self._on_node_discovered)
        self._discovery.on_complete(self._on_discovery_complete)

        self._discovery.start(start_id=1)
        if self._log and len(self._mac_registry) > 0:
            self._log.add(LogEntry(
                timestamp=time.time(),
                direction="SYS",
                node_id=0,
                frame_type="REGISTRY",
                event_name="Loaded",
                raw_id=0,
                raw_data=b"",
                details=(
                    f"{len(self._mac_registry)} MAC↔ID mapping(s) from "
                    f"{self._mac_registry.path}"
                ),
            ))

        # Transition to main screen
        dpg.delete_item("setup_window")
        self._build_main_screen(num_nodes)
        self._screen = "main"

        # Probe the bus immediately: every already-running node answers with a
        # Pong carrying its live MAC (_handle_pong_mac), so tiles show MAC and
        # online status now instead of waiting for heartbeats / the per-node
        # MAC-resolution retry timer.
        self._broadcast(CanCmd.Ping)

    # ------------------------------------------------------------------
    # Main Screen
    # ------------------------------------------------------------------

    def _build_main_screen(self, num_nodes: int) -> None:
        with dpg.window(
            tag="main_window",
            label="SFM Developer GUI — Main",
            width=WINDOW_W,
            height=WINDOW_H,
            pos=(0, 0),
            no_close=True,
            no_collapse=True,
            no_move=True,
            no_resize=True,
            no_title_bar=True,
        ):
            # -- Broadcast bar --
            self._build_broadcast_bar()
            dpg.add_separator()
            dpg.add_spacer(height=4)

            # -- Node grid --
            self._build_node_grid(num_nodes)
            dpg.add_spacer(height=6)
            dpg.add_separator()

            # -- Experiment panel --
            self._build_experiment_panel()
            dpg.add_spacer(height=6)
            dpg.add_separator()

            # -- BNC / Sync I/O --
            self._build_bnc_panel()
            dpg.add_spacer(height=6)
            dpg.add_separator()

            # -- Event log --
            self._build_log_panel()

    def _build_broadcast_bar(self) -> None:
        with dpg.group(horizontal=True):
            dpg.add_button(
                tag="discovery_btn",
                label="Re-discover",
                width=110,
                callback=self._on_rediscover,
            )
            dpg.add_spacer(width=12)
            dpg.add_text("Broadcast:", color=(160, 165, 175, 255))
            dpg.add_button(label="Dispense All",  width=110,
                           callback=lambda: self._broadcast(CanCmd.Dispense))
            dpg.add_button(label="Recover All",   width=90,
                           callback=lambda: self._broadcast(CanCmd.Recover))
            dpg.add_button(label="Ping All",      width=80,
                           callback=lambda: self._broadcast(CanCmd.Ping))
            dpg.add_spacer(width=12)
            dpg.add_button(
                tag="presence_cal_btn",
                label="Calibrate Presence",
                width=150,
                callback=self._on_open_presence_cal_dialog,
            )
            dpg.add_spacer(width=12)
            dpg.add_button(
                tag="dev_menu_btn",
                label="Developer Menu",
                width=140,
                callback=self._on_open_dev_menu,
            )
            dpg.add_spacer(width=12)
            dpg.add_button(
                tag="notify_btn",
                label="Notifications",
                width=130,
                callback=self._on_open_notify,
            )
            dpg.add_spacer(width=12)
            dpg.add_text("Heartbeat (s):", color=(160, 165, 175, 255))
            dpg.add_input_int(
                tag="hb_interval_input",
                default_value=DEFAULT_HEARTBEAT_INTERVAL_S,
                width=100,
                step=1,
            )
            dpg.add_button(
                label="Apply HB",
                width=80,
                callback=self._on_apply_heartbeat_interval,
            )

    def _build_node_grid(self, num_nodes: int) -> None:
        cols = min(num_nodes, 3)
        with dpg.collapsing_header(label="Nodes", default_open=True):
            with dpg.table(
                tag="node_grid_table",
                header_row=False,
                borders_innerH=False,
                borders_innerV=False,
                borders_outerH=False,
                borders_outerV=False,
            ):
                for _ in range(cols):
                    dpg.add_table_column(width_fixed=True, init_width_or_weight=TILE_W + 12)

                row_tag = None
                for i, node_id in enumerate(range(1, num_nodes + 1)):
                    if i % cols == 0:
                        row_tag = dpg.add_table_row(parent="node_grid_table")
                    with dpg.table_cell(parent=row_tag):
                        self._build_node_tile(node_id)

    def _build_node_tile(self, node_id: int) -> None:
        tags: dict = {}
        with dpg.child_window(width=TILE_W, height=TILE_H, border=True):

            # -- Header row: label + status dot --
            # DearPyGui always passes (sender, app_data, user_data); defaults on
            # lambda params are overridden by None unless user_data= is set.
            with dpg.group(horizontal=True):
                tags["label_input"] = dpg.add_input_text(
                    default_value=f"Node {node_id}",
                    width=120,
                    on_enter=True,
                    user_data=node_id,
                    callback=lambda s, a, u: self._on_label_change(u, a),
                )
                tags["status_dot"] = dpg.add_text("●", color=_COLOR_GREY)
                tags["status_text"] = dpg.add_text("OFFLINE", color=_COLOR_GREY)
                with dpg.tooltip(tags["status_text"]):
                    dpg.add_text(
                        "EMPTY = plate raised with NO pellet (a no-feed / mimic\n"
                        "dispense). Not a fault — see Status below for hopper\n"
                        "or actuator problems.",
                    )

            # -- Identity --
            dpg.add_separator()
            with dpg.group(horizontal=True):
                tags["can_id_text"]  = dpg.add_text(f"ID: {node_id}")
                dpg.add_spacer(width=10)
                tags["mac_text"]     = dpg.add_text("MAC: —")

            dpg.add_separator()

            # -- Sensor state --
            with dpg.group(horizontal=True):
                dpg.add_text("HB:", color=(160,165,175,255))
                tags["hb_text"] = dpg.add_text("—")
                dpg.add_spacer(width=12)
                dpg.add_text("Presence:", color=(160,165,175,255))
                tags["presence_text"] = dpg.add_text("○", color=_COLOR_GREY)
                dpg.add_spacer(width=8)
                tags["base_text"] = dpg.add_text("Base: —", color=(160, 165, 175, 255))

            with dpg.group(horizontal=True):
                dpg.add_text("Sensors:", color=(160,165,175,255))
                tags["pellet_text"] = dpg.add_text("Pellet: ○")
                dpg.add_spacer(width=6)
                tags["load_position_text"] = dpg.add_text("Load: ○")
                dpg.add_spacer(width=6)
                tags["dome_text"] = dpg.add_text("Dome: ○")

            with dpg.group(horizontal=True):
                dpg.add_text("Pellets:", color=(160,165,175,255))
                tags["pellet_count_text"] = dpg.add_text("—", color=_COLOR_GREY)

            # Single wrapped line: "Status: Offline" until online, then
            # "Status: Healthy" or "Status: <fault instruction>" (wrapped)
            tags["fault_text"] = dpg.add_text(
                "Status: Offline", wrap=FAULT_TEXT_WRAP, color=_COLOR_GREY,
            )
            tags["warn_text"] = dpg.add_text("", color=_COLOR_AMBER, wrap=FAULT_TEXT_WRAP)

            dpg.add_separator()

            # -- Command buttons --
            with dpg.group(horizontal=True):
                dpg.add_button(
                    label="Dispense", width=85, user_data=node_id,
                    callback=lambda s, a, u: self._send_cmd(u, CanCmd.Dispense),
                )
                tags["recover_btn"] = dpg.add_button(
                    label="Recover", width=70, user_data=node_id,
                    callback=lambda s, a, u: self._on_recover_node(u),
                )
                dpg.add_button(
                    label="Ping", width=55, user_data=node_id,
                    callback=lambda s, a, u: self._send_cmd(u, CanCmd.Ping),
                )
                tags["trace_btn"] = dpg.add_button(
                    label="Trace", width=55, user_data=node_id,
                    callback=lambda s, a, u: self._on_toggle_presence_trace(u),
                )

            # -- AssignId override --
            with dpg.group(horizontal=True):
                tags["assign_input"] = dpg.add_input_int(
                    default_value=node_id, width=80,
                    min_value=1, max_value=254,
                    min_clamped=True, max_clamped=True,
                )
                dpg.add_button(
                    label="AssignId",
                    user_data=node_id,
                    callback=lambda s, a, u: self._on_assign_id(u),
                )

        self._node_tiles[node_id] = tags

    # ------------------------------------------------------------------
    # BNC / Sync I/O panel
    # ------------------------------------------------------------------

    def _build_bnc_panel(self) -> None:
        with dpg.collapsing_header(label="BNC / Sync I/O", default_open=False):
            dpg.add_text(
                "BNC IN: pick an action per edge (rising / falling) — broadcast command "
                "or start/stop the experiment; leave an edge as (none) to ignore it. "
                "BNC OUT Trigger: pulse on matching CAN event name (or any_event).",
                color=(140, 145, 155, 255), wrap=WINDOW_W - 40,
            )
            with dpg.group(horizontal=True):
                self._build_bnc_input_box(0, self._bnc_in1_cfg)
                dpg.add_spacer(width=16)
                self._build_bnc_input_box(1, self._bnc_in2_cfg)
                dpg.add_spacer(width=16)
                self._build_bnc_output_box()

    def _build_bnc_input_box(self, idx: int, cfg: BNCInputConfig) -> None:
        key = f"bnc_in{idx}"
        tags: dict = {"last_edge_ts": 0.0}
        with dpg.child_window(width=335, height=195, border=True):
            with dpg.group(horizontal=True):
                tags["dot"] = dpg.add_text("●", color=_COLOR_GREY)
                dpg.add_text(f"BNC IN {idx}")
            dpg.add_separator()
            dpg.add_input_text(
                label="Label", default_value=cfg.label, width=150,
                user_data=cfg,
                callback=lambda s, a, u: setattr(u, "label", a),
            )
            rising_default = cfg.rising_action if cfg.rising_action in BNC_IN_ACTIONS else "(none)"
            dpg.add_combo(
                label="Rising action", items=BNC_IN_ACTIONS,
                default_value=rising_default, width=180,
                user_data=cfg,
                callback=lambda s, a, u: setattr(
                    u, "rising_action", "" if a == "(none)" else a
                ),
            )
            falling_default = cfg.falling_action if cfg.falling_action in BNC_IN_ACTIONS else "(none)"
            dpg.add_combo(
                label="Falling action", items=BNC_IN_ACTIONS,
                default_value=falling_default, width=180,
                user_data=cfg,
                callback=lambda s, a, u: setattr(
                    u, "falling_action", "" if a == "(none)" else a
                ),
            )
            dpg.add_checkbox(
                label="Enabled", default_value=cfg.enabled,
                user_data=cfg,
                callback=lambda s, a, u: setattr(u, "enabled", a),
            )
            tags["last_text"] = dpg.add_text("Last: —", color=(160, 165, 175, 255))
        self._bnc_tiles[key] = tags

    def _build_bnc_output_box(self) -> None:
        cfg = self._bnc_out_cfg
        tags: dict = {"last_pulse_ts": 0.0}
        triggers = _bnc_out_trigger_items()
        default_trigger = cfg.trigger if cfg.trigger in triggers else "Loaded"
        with dpg.child_window(width=300, height=195, border=True):
            with dpg.group(horizontal=True):
                tags["dot"] = dpg.add_text("●", color=_COLOR_GREY)
                dpg.add_text("BNC OUT")
            dpg.add_separator()
            dpg.add_input_text(
                label="Label", default_value=cfg.label, width=150,
                user_data=cfg,
                callback=lambda s, a, u: setattr(u, "label", a),
            )
            dpg.add_input_int(
                label="Pulse (ms)", default_value=max(1, cfg.pulse_width_us // 1000), width=100,
                min_value=1, max_value=10000, min_clamped=True, max_clamped=True,
                user_data=cfg,
                callback=lambda s, a, u: setattr(u, "pulse_width_us", a * 1000),
            )
            dpg.add_combo(
                label="Trigger", items=triggers,
                default_value=default_trigger, width=180,
                user_data=cfg,
                callback=lambda s, a, u: setattr(u, "trigger", a),
            )
            if not cfg.trigger:
                cfg.trigger = default_trigger
            dpg.add_checkbox(
                label="Enabled", default_value=cfg.enabled,
                user_data=cfg,
                callback=lambda s, a, u: setattr(u, "enabled", a),
            )
            dpg.add_button(label="Manual Pulse", callback=lambda s, a, u: self._on_bnc_manual_pulse())
        self._bnc_tiles["bnc_out"] = tags

    def _build_experiment_panel(self) -> None:
        labels = [d.label for d in self._exp_defs] or ["(no experiments)"]
        default_def = self._default_experiment_def()
        with dpg.collapsing_header(label="Experiment", default_open=True):
            if self._exp_defs:
                dpg.add_text(
                    default_def.description if default_def else self._exp_defs[0].description,
                    tag="exp_description",
                    color=(140, 145, 155, 255),
                    wrap=WINDOW_W - 40,
                )
            with dpg.group(horizontal=True):
                dpg.add_text("Session name:", color=(160, 165, 175, 255))
                dpg.add_input_text(
                    tag="exp_session_name",
                    width=260,
                    callback=self._on_session_name_changed,
                )
            dpg.add_text(
                "Enter a session name to begin.",
                tag="exp_session_hint",
                color=(140, 145, 155, 255),
                wrap=WINDOW_W - 40,
            )
            with dpg.group(horizontal=True):
                dpg.add_text("Template:", color=(160, 165, 175, 255))
                dpg.add_combo(
                    tag="exp_template_combo",
                    items=labels,
                    default_value=default_def.label if default_def else labels[0],
                    width=220,
                    callback=self._on_experiment_template_changed,
                )
                dpg.add_button(
                    tag="exp_start_btn",
                    label="Start",
                    width=80,
                    callback=self._on_experiment_start,
                )
                dpg.add_button(
                    tag="exp_stop_btn",
                    label="Stop",
                    width=80,
                    callback=self._on_experiment_stop,
                )
            dpg.add_text("Idle", tag="exp_status_text", color=(160, 165, 175, 255))
            with dpg.group(horizontal=True):
                dpg.add_text("Pellets:", color=(160, 165, 175, 255))
                dpg.add_text("—", tag="exp_pellet_text", color=_COLOR_GREY)
            dpg.add_group(tag="exp_params_group")
            if self._exp_defs:
                self._rebuild_experiment_params(default_def or self._exp_defs[0])

    def _registry_node_ids(self) -> List[int]:
        num_nodes = self._registry.num_nodes() if self._registry else 0
        return list(range(1, num_nodes + 1))

    def _default_experiment_def(self) -> Optional[ExperimentDef]:
        """
        The template the GUI opens on. Looked up explicitly by name —
        load_experiment_defs() sorts by filename, so index 0 is whatever
        sorts first alphabetically, not necessarily the intended default.
        """
        if not self._exp_defs:
            return None
        for d in self._exp_defs:
            if d.name == DEFAULT_EXPERIMENT_NAME:
                return d
        return self._exp_defs[0]

    def _selected_experiment_def(self) -> Optional[ExperimentDef]:
        if not self._exp_defs:
            return None
        label = dpg.get_value("exp_template_combo") if dpg.does_item_exist("exp_template_combo") else None
        for d in self._exp_defs:
            if d.label == label:
                return d
        return self._default_experiment_def()

    def _on_experiment_template_changed(self, sender=None, app_data=None, user_data=None) -> None:
        exp_def = self._selected_experiment_def()
        if exp_def is None:
            return
        if dpg.does_item_exist("exp_description"):
            dpg.set_value("exp_description", exp_def.description)
        self._rebuild_experiment_params(exp_def)

    def _on_session_name_changed(self, sender=None, app_data=None, user_data=None) -> None:
        self._refresh_session_hint()
        self._refresh_experiment_status()

    def _refresh_session_hint(self) -> None:
        """Preview what Start will do with the current session-name text."""
        if not dpg.does_item_exist("exp_session_hint"):
            return
        raw = dpg.get_value("exp_session_name") if dpg.does_item_exist("exp_session_name") else ""
        raw = (raw or "").strip()
        if not sanitize_session_name(raw):
            dpg.set_value("exp_session_hint", "Enter a session name to begin.")
            return
        info = self._log.preview_session_path(raw, self._exp_log_dir) if self._log else None
        if info is None or info["path"] is None:
            dpg.set_value("exp_session_hint", "Enter a session name to begin.")
            return
        if info["will_create"]:
            dpg.set_value("exp_session_hint", f"→ will create {info['path']}")
        else:
            resume = info.get("resume") or {}
            extra = ""
            if resume.get("from_run"):
                nxt = int(resume.get("trials") or 0) + 1
                loaded = int(resume.get("pellets") or 0)
                taken = sum(int(v) for v in (resume.get("node_taken") or {}).values())
                extra = f", resuming at trial {nxt}, pellets {loaded} → {taken}"
            dpg.set_value(
                "exp_session_hint",
                f"→ appending to {info['path']} (run {info['next_run_id']}, "
                f"{info['row_count']:,} existing row(s){extra})",
            )

    # ------------------------------------------------------------------
    # Schema-driven parameter form
    # ------------------------------------------------------------------

    def _rebuild_experiment_params(self, exp_def: ExperimentDef) -> None:
        """Render every param from the JSON schema — no per-template code."""
        if not dpg.does_item_exist("exp_params_group"):
            return
        for child in dpg.get_item_children("exp_params_group", slot=1) or []:
            dpg.delete_item(child)
        self._exp_param_tags = {}
        self._exp_node_param_tags = {}
        self._exp_param_groups = []
        self._exp_input_tags = []
        if dpg.does_item_exist("exp_session_name"):
            self._exp_input_tags.append("exp_session_name")
        if dpg.does_item_exist("exp_template_combo"):
            self._exp_input_tags.append("exp_template_combo")
        self._refresh_session_hint()

        # Keys that gate another param's visibility need a change callback.
        controllers = set()
        for p in exp_def.parameters:
            if p.visible_when:
                controllers.update(p.visible_when.keys())

        for param in exp_def.parameters:
            group_tag = dpg.add_group(parent="exp_params_group")
            self._exp_param_groups.append((param, group_tag))
            if param.is_node_param:
                self._render_node_param(param, group_tag)
            else:
                self._render_scalar_param(param, group_tag, notify=param.key in controllers)

        self._apply_param_visibility(exp_def)

    def _render_scalar_param(self, param: ExperimentParam, parent, notify: bool) -> None:
        tag = f"exp_param_{param.key}"
        cb = self._on_param_controller_changed if notify else None
        with dpg.group(horizontal=True, parent=parent):
            dpg.add_text(f"{param.label}:", color=(160, 165, 175, 255))
            if param.type == "bool":
                widget = dpg.add_checkbox(
                    tag=tag, default_value=bool(param.default), callback=cb,
                )
            elif param.type == "int":
                kwargs = {"tag": tag, "default_value": int(param.default or 0), "width": 120}
                if param.min is not None:
                    kwargs["min_value"] = int(param.min); kwargs["min_clamped"] = True
                if param.max is not None:
                    kwargs["max_value"] = int(param.max); kwargs["max_clamped"] = True
                widget = dpg.add_input_int(callback=cb, **kwargs)
            elif param.type == "float":
                kwargs = {"tag": tag, "default_value": float(param.default or 0.0),
                          "width": 120, "format": "%.2f"}
                if param.min is not None:
                    kwargs["min_value"] = float(param.min); kwargs["min_clamped"] = True
                if param.max is not None:
                    kwargs["max_value"] = float(param.max); kwargs["max_clamped"] = True
                widget = dpg.add_input_float(callback=cb, **kwargs)
            elif param.type == "choice":
                opts = param.options or [str(param.default)]
                widget = dpg.add_combo(
                    tag=tag, items=opts, width=160, callback=cb,
                    default_value=str(param.default if param.default in opts else opts[0]),
                )
            else:  # str
                widget = dpg.add_input_text(
                    tag=tag, width=160, callback=cb,
                    default_value="" if param.default is None else str(param.default),
                )
            self._exp_param_tags[param.key] = widget
            self._exp_input_tags.append(widget)
            if param.help:
                dpg.add_text(param.help, color=(120, 125, 135, 255))

    def _render_node_param(self, param: ExperimentParam, parent) -> None:
        """Render one widget per registry node (checkbox / number / dropdown)."""
        node_ids = self._registry_node_ids()
        self._exp_node_param_tags[param.key] = {}
        default_pct = max(0, round(100 / len(node_ids))) if node_ids else 0
        with dpg.group(parent=parent):
            with dpg.group(horizontal=True):
                dpg.add_text(f"{param.label}:", color=(160, 165, 175, 255))
                for node_id in node_ids:
                    if param.type == "nodes":
                        w = dpg.add_checkbox(label=str(node_id), default_value=True)
                    elif param.type == "node_number":
                        lo = int(param.min) if param.min is not None else 0
                        hi = int(param.max) if param.max is not None else 100
                        w = dpg.add_input_int(
                            label=str(node_id), width=55, step=0,
                            default_value=min(max(default_pct, lo), hi),
                            min_value=lo, max_value=hi,
                            min_clamped=True, max_clamped=True,
                        )
                    else:  # node_choice
                        opts = param.options or [str(param.default)]
                        default = str(param.default if param.default in opts else opts[0])
                        w = dpg.add_combo(
                            label=str(node_id), items=opts, default_value=default, width=90,
                        )
                    self._exp_node_param_tags[param.key][node_id] = w
                    self._exp_input_tags.append(w)
                if param.type == "nodes":
                    b_all = dpg.add_button(
                        label="All", width=45,
                        callback=lambda s, a, u, k=param.key: self._set_all_nodes(k, True),
                    )
                    b_none = dpg.add_button(
                        label="None", width=50,
                        callback=lambda s, a, u, k=param.key: self._set_all_nodes(k, False),
                    )
                    self._exp_input_tags += [b_all, b_none]
            if param.help:
                dpg.add_text(param.help, color=(120, 125, 135, 255), wrap=WINDOW_W - 60)

    def _set_all_nodes(self, key: str, value: bool) -> None:
        for tag in self._exp_node_param_tags.get(key, {}).values():
            if dpg.does_item_exist(tag):
                dpg.set_value(tag, value)

    def _on_param_controller_changed(self, sender=None, app_data=None, user_data=None) -> None:
        exp_def = self._selected_experiment_def()
        if exp_def is not None:
            self._apply_param_visibility(exp_def)

    def _controller_values(self, exp_def: ExperimentDef) -> dict:
        """Current values of scalar params, for evaluating visible_when."""
        vals = {}
        for param in exp_def.parameters:
            if param.is_node_param:
                continue
            tag = self._exp_param_tags.get(param.key)
            vals[param.key] = (
                dpg.get_value(tag) if tag is not None and dpg.does_item_exist(tag)
                else param.default
            )
        return vals

    def _apply_param_visibility(self, exp_def: ExperimentDef) -> None:
        vals = self._controller_values(exp_def)
        for param, group_tag in self._exp_param_groups:
            if dpg.does_item_exist(group_tag):
                dpg.configure_item(group_tag, show=param_visible(param, vals))

    def _collect_experiment_params(self, exp_def: ExperimentDef) -> dict:
        """Read every param back. node_number/node_choice → {node_id: value};
        the 'nodes' param is skipped (it supplies the nodes= argument)."""
        vals = self._controller_values(exp_def)
        values: dict = {}
        for param in exp_def.parameters:
            if param.type == "nodes":
                continue
            if not param_visible(param, vals):
                values[param.key] = param.default
                continue
            if param.is_node_param:
                values[param.key] = self._collect_node_param(param)
            else:
                tag = self._exp_param_tags.get(param.key)
                values[param.key] = (
                    dpg.get_value(tag) if tag is not None and dpg.does_item_exist(tag)
                    else param.default
                )
        return values

    def _collect_node_param(self, param: ExperimentParam) -> dict:
        result = {}
        for node_id, tag in self._exp_node_param_tags.get(param.key, {}).items():
            if dpg.does_item_exist(tag):
                result[node_id] = dpg.get_value(tag)
        return result

    def _effective_nodes(self, exp_def: ExperimentDef) -> List[int]:
        """The active node set (also the nodes= argument to build_experiment)."""
        for param in exp_def.parameters:
            if param.type == "nodes":
                tags = self._exp_node_param_tags.get(param.key, {})
                return [n for n, t in tags.items() if dpg.does_item_exist(t) and dpg.get_value(t)]
        for param in exp_def.parameters:
            if param.type == "node_number":
                tags = self._exp_node_param_tags.get(param.key, {})
                return [n for n, t in tags.items()
                        if dpg.does_item_exist(t) and (dpg.get_value(t) or 0) > 0]
        for param in exp_def.parameters:
            if param.type == "node_choice":
                inactive = param.options[0] if param.options else "off"
                tags = self._exp_node_param_tags.get(param.key, {})
                return [n for n, t in tags.items()
                        if dpg.does_item_exist(t) and dpg.get_value(t) != inactive]
        return self._registry_node_ids()

    # ------------------------------------------------------------------
    # Start / stop (locks the whole config while running)
    # ------------------------------------------------------------------

    def _set_experiment_inputs_enabled(self, enabled: bool) -> None:
        self._exp_inputs_locked = not enabled
        for tag in self._exp_input_tags:
            if dpg.does_item_exist(tag):
                dpg.configure_item(tag, enabled=enabled)

    def _on_experiment_start(self, sender=None, app_data=None, user_data=None) -> None:
        exp_def = self._selected_experiment_def()
        if exp_def is None or self._can is None or self._registry is None:
            return
        if self._exp.is_running:
            return

        session_name = dpg.get_value("exp_session_name").strip() if dpg.does_item_exist("exp_session_name") else ""
        sanitized = sanitize_session_name(session_name)
        if not sanitized:
            dpg.set_value("exp_status_text", "Enter a session name before starting.")
            if self._log:
                self._log.add(LogEntry(
                    timestamp=time.time(), direction="LOCAL", node_id=0, frame_type="ERROR",
                    event_name="ExperimentStartRejected", raw_id=0, raw_data=b"",
                    details="Session name is required to start an experiment.",
                ))
            return

        params = self._collect_experiment_params(exp_def)
        nodes = self._effective_nodes(exp_def)
        if not nodes:
            dpg.set_value("exp_status_text", "Enable at least one node to run.")
            return

        run_id = 0
        if self._log:
            run_id = self._log.open_session(sanitized, self._exp_log_dir)
            self._log.set_context(session=sanitized, run_id=run_id, trial=0, session_start_ts=time.time())

        # Continue the pellet numbers when this session name already has a
        # log. Nodes keep counting from power-on; the baseline is what makes
        # the next pellet one past the last run instead of pellet 1 again.
        resume = self._log.resume_state if self._log is not None else None
        baseline = None
        if resume is not None and resume.from_run:
            nodes_seen = set(resume.node_pellets) | set(resume.node_taken)
            baseline = {
                n: (resume.node_pellets.get(n, 0), resume.node_taken.get(n, 0))
                for n in nodes_seen
            }
        self._pellets.reset(baseline)

        # Re-push GUI heartbeat interval so experiment runs never inherit the
        # firmware 5s default, and align experiment offline detection to 3× HB.
        self._sync_heartbeat_policy(broadcast=True)
        def _firmware_for(node_id: int) -> Optional[str]:
            node = self._registry.get(node_id) if self._registry is not None else None
            if node is None:
                return None
            return node.firmware_version

        def _mac_for(node_id: int) -> Optional[str]:
            node = self._registry.get(node_id) if self._registry is not None else None
            if node is None or not node.mac:
                return None
            return format_mac(node.mac)

        ok = self._exp.start(
            exp_def,
            params=params,
            nodes=nodes,
            can=self._can,
            io=self._io,
            log=self._log,
            on_session_start=self._fire_sync_marker,
            online_timeout_s=offline_timeout_for_heartbeat(self._hb_interval_s),
            resume=resume if resume is not None and resume.from_run else None,
            firmware_for=_firmware_for,
            mac_for=_mac_for,
        )
        if ok:
            # One ledger for the run: the experiment callbacks see the same
            # session numbers the log rows carry, not a second tally that could
            # drift from it.
            runner = self._exp.runner if self._exp is not None else None
            if runner is not None:
                runner.normalizer.set_pellet_ledger(self._pellets)
            self._pellet_run_nodes = list(nodes)
            self._set_experiment_inputs_enabled(False)  # lock config while running
            dpg.configure_item("exp_start_btn", enabled=False)
            self._refresh_experiment_status()
            self._refresh_session_hint()
        else:
            # Named CSV was opened above; without a running experiment, send
            # further traffic back to the daily activity log.
            self._resume_daily_log()

    def _on_experiment_stop(self, sender=None, app_data=None, user_data=None) -> None:
        # Last live read before the runner goes away; frozen from here on.
        self._refresh_pellet_counters()
        self._pellet_run_nodes = []
        if self._exp.is_running:
            self._exp.stop()
        self._resume_daily_log()
        self._set_experiment_inputs_enabled(True)
        if dpg.does_item_exist("exp_start_btn"):
            dpg.configure_item("exp_start_btn", enabled=True)
        self._refresh_experiment_status()

    def _resume_daily_log(self) -> None:
        """Close the experiment CSV (if open) and append to today's daily file."""
        if self._log is None or not self._log.is_named_session:
            return
        self._log.resume_daily(self._exp_log_dir)

    def _fire_sync_marker(self) -> None:
        """
        Called once at true experiment-session activation (ExperimentControl
        .on_session_start): hold every node's status LED solid for
        SYNC_FLASH_MS and fire a coincident BNC OUT pulse, so field-camera
        footage can be aligned to session start. Nodes latched in Fault
        silently ignore the CAN command (firmware guard) and are called out
        by id in the log row.
        """
        ts = time.time()
        if self._can is not None:
            self._can.send_broadcast(CanCmd.SyncFlash, build_sync_flash(SYNC_FLASH_MS))
        if self._io is not None:
            self._io.pulse_bnc_out(SYNC_FLASH_MS * 1000)

        faulted = []
        if self._registry is not None:
            faulted = [
                n.node_id for n in self._registry.all_nodes()
                if n.dispense_state == DispenseState.Fault
            ]
        details = f"{SYNC_FLASH_MS}ms LED + BNC OUT"
        if self._log:
            details += f" · run {self._log.run_id}"
        if faulted:
            details += f" · skipped (fault): {faulted}"

        if self._log:
            self._log.add(LogEntry(
                timestamp=ts, direction="TX", node_id=0, frame_type="SYNC",
                event_name="SyncFlash (broadcast)", raw_id=0x100, raw_data=b"",
                details=details,
            ))

    def _refresh_experiment_status(self) -> None:
        if not dpg.does_item_exist("exp_status_text"):
            return
        dpg.set_value("exp_status_text", self._exp.status_line())
        running = self._exp.is_running
        session_name = dpg.get_value("exp_session_name").strip() if dpg.does_item_exist("exp_session_name") else ""
        has_session_name = bool(sanitize_session_name(session_name))
        if dpg.does_item_exist("exp_start_btn"):
            dpg.configure_item("exp_start_btn", enabled=not running and has_session_name)
        # Calibrating pauses presence sampling on every node for ~5s and
        # rewrites NVS thresholds — never allow it mid-run, since a running
        # experiment may depend on live presence readings.
        if dpg.does_item_exist("presence_cal_btn"):
            dpg.configure_item("presence_cal_btn", enabled=not running)
        # Re-enable the form when a run ends on its own (pellet cap / duration)
        # and send further traffic to the daily activity log.
        if not running:
            self._resume_daily_log()
            if self._exp_inputs_locked:
                self._set_experiment_inputs_enabled(True)

    def _experiment_pellet_tallies(self) -> Optional[Dict[int, NodeTally]]:
        """
        Per-node pellet totals for the current (or last) experiment run.

        Read live from the ledger while the run is going, and once more on
        the frame it ends so the final pellet is counted; frozen after that.
        A session resumed under the same name starts from the ledger's
        baseline, so the numbers carry on from the previous run. None
        before the first run.
        """
        if self._pellet_run_nodes:
            self._pellet_snapshot = {
                n: self._pellets.tally(n) for n in self._pellet_run_nodes
            }
            if not self._exp.is_running:
                self._pellet_run_nodes = []
        return self._pellet_snapshot

    def _refresh_pellet_counters(self) -> None:
        """Experiment-panel total and per-node tile counts."""
        tallies = self._experiment_pellet_tallies()
        if dpg.does_item_exist("exp_pellet_text"):
            if tallies is None:
                dpg.configure_item("exp_pellet_text", default_value="—", color=_COLOR_GREY)
            else:
                presented = sum(t.presented for t in tallies.values())
                taken = sum(t.taken for t in tallies.values())
                dpg.configure_item(
                    "exp_pellet_text",
                    default_value=f"{presented} presented · {taken} taken",
                    color=(200, 210, 220, 255),
                )
        for node_id, tags in self._node_tiles.items():
            tally = tallies.get(node_id) if tallies is not None else None
            if tally is None:
                dpg.configure_item(tags["pellet_count_text"], default_value="—", color=_COLOR_GREY)
            else:
                dpg.configure_item(
                    tags["pellet_count_text"],
                    default_value=f"{tally.presented} presented / {tally.taken} taken",
                    color=(200, 210, 220, 255),
                )

    def _build_log_panel(self) -> None:
        dpg.add_text("Event Log", color=(100, 180, 255, 255))
        with dpg.group(horizontal=True):
            dpg.add_text("Node:", color=(160,165,175,255))
            dpg.add_combo(
                tag="log_filter_node",
                items=["All"] + [str(i) for i in range(1, (self._registry.num_nodes() if self._registry else 10) + 1)],
                default_value="All",
                width=80,
                callback=self._refresh_log_table,
            )
            dpg.add_text("Type:", color=(160,165,175,255))
            dpg.add_combo(
                tag="log_filter_type",
                items=["All", "EVENT", "COMMAND", "DISCOVERY", "BNC", "SYNC", "WARNING", "EXPERIMENT"],
                default_value="All",
                width=120,
                callback=self._refresh_log_table,
            )
            dpg.add_button(label="Clear", callback=self._on_log_clear)
            # TODO(report-gui-hook): a "Report" button belongs here, calling
            # base_station.report.build_session_report(self._log.csv_path, ...)
            # on a background threading.Thread (this render loop is single-
            # threaded — see _make_render_callback/_on_render — so report
            # generation on a multi-hour session must not run inline).
            dpg.add_text("", tag="log_count_text", color=(160,165,175,255))

        with dpg.table(
            tag="log_table",
            header_row=True,
            borders_innerH=True,
            borders_innerV=True,
            borders_outerH=True,
            borders_outerV=True,
            scrollY=True,
            freeze_rows=1,
            height=LOG_TABLE_HEIGHT,
            policy=dpg.mvTable_SizingFixedFit,
        ):
            dpg.add_table_column(label="Time",      width_fixed=True, init_width_or_weight=95)
            dpg.add_table_column(label="Node",      width_fixed=True, init_width_or_weight=60)
            dpg.add_table_column(label="Dir",       width_fixed=True, init_width_or_weight=35)
            dpg.add_table_column(label="Type",      width_fixed=True, init_width_or_weight=90)
            dpg.add_table_column(label="Event",     width_fixed=True, init_width_or_weight=150)
            dpg.add_table_column(label="ID",        width_fixed=True, init_width_or_weight=55)
            dpg.add_table_column(label="Data",      width_stretch=True, init_width_or_weight=0.4)
            dpg.add_table_column(label="Details",   width_stretch=True, init_width_or_weight=1.6)
            for i in range(LOG_VISIBLE_ROWS):
                with dpg.table_row(tag=f"log_row_{i}", show=False):
                    dpg.add_text("", tag=f"log_time_{i}")
                    dpg.add_text("", tag=f"log_node_{i}")
                    dpg.add_text("", tag=f"log_dir_{i}")
                    dpg.add_text("", tag=f"log_type_{i}")
                    dpg.add_text("", tag=f"log_event_{i}")
                    dpg.add_text("", tag=f"log_id_{i}")
                    dpg.add_text("", tag=f"log_data_{i}")
                    dpg.add_text("", tag=f"log_details_{i}")

    # ------------------------------------------------------------------
    # Render callback (called every frame)
    # ------------------------------------------------------------------

    def _on_render(self) -> None:
        if self._screen != "main" or self._can is None:
            return

        # 1. Drain RX queue
        messages = self._can.poll_rx()
        for msg in messages:
            self._dispatch_rx(msg)

        # 1b. Drain BNC edge queue (populated by IOManager's GPIO callback threads)
        bnc_events = []
        while True:
            try:
                bnc_events.append(self._bnc_edge_queue.get_nowait())
            except queue.Empty:
                break
        for which, ts in bnc_events:
            self._handle_bnc_edge(which, ts)
        self._refresh_bnc_dots()

        # 1c. Host experiment runner with the same drained CAN frames
        now = time.time()
        if self._exp.is_running:
            self._exp.step(messages, now=now)
            if self._log and self._exp.runner is not None:
                self._log.set_context(trial=self._exp.runner.ctx.trial)
        # Switch back to the daily CSV on the same frame a run ends.
        # Widget repaints stay on UI_PAINT_INTERVAL.
        if not self._exp.is_running:
            self._resume_daily_log()
        if now - self._last_panel_paint >= UI_PAINT_INTERVAL:
            self._last_panel_paint = now
            self._refresh_experiment_status()
            self._refresh_pellet_counters()

        # 2. Tick discovery timeout
        if self._discovery:
            self._discovery.tick()

        # 3. Staleness check (once per second)
        if now - self._last_stale_check >= STALE_CHECK_INTERVAL:
            self._last_stale_check = now
            if self._registry:
                self._registry.check_staleness()
            self._refresh_all_tiles()

        # 3b. Base-station dispense scheduler (interval + chained modes)
        self._tick_schedulers(now)

        # 4. Repaint the event strip only when a non-heartbeat row arrived
        #    or the operator changed a filter (that path calls refresh directly).
        if self._log is not None and self._log.display_generation != self._last_display_generation:
            self._last_display_generation = self._log.display_generation
            self._refresh_log_table()

        if dpg.does_item_exist("notify_status"):
            self._refresh_notify_status()

    # ------------------------------------------------------------------
    # Frame dispatch
    # ------------------------------------------------------------------

    def _dispatch_rx(self, msg) -> None:
        arb_id = msg.arbitration_id
        data   = bytes(msg.data)
        ftype  = classify_frame(arb_id)

        entry_name = ""
        details    = ""
        skip_log   = False
        log_fields: Dict[str, Any] = {}

        if ftype == "HEARTBEAT":
            node_id = node_id_from_hb_id(arb_id)
            if node_id and self._registry:
                hb = parse_heartbeat(data)
                if hb:
                    self._maybe_request_mac_via_ping(node_id)
                    self._registry.update_from_heartbeat(node_id, hb)
                    self._ensure_node_heartbeat_config(node_id)
                    self._refresh_tile(node_id)
                    details = (
                        f"state={hb.dispense_state.name} "
                        f"mouse_presence={int(hb.mouse_presence)} "
                        f"sensors=pellet:{int(hb.pellet)},"
                        f"load_position:{int(hb.load_position)},"
                        f"dome_open:{int(hb.dome_open)} "
                        f"sens_warn:{int(hb.sensitivity_warning)} "
                        f"base_frozen:{int(hb.baseline_frozen)} "
                        f"fault={hb.fault_code.name}"
                    )
                    if hb.fault_code.value != 0:
                        details += f" ({fault_user_message(hb.fault_code)})"

                    # Heartbeats increment nothing, so any advance they reveal
                    # is a frame that never arrived. This is the recovery path
                    # for a node that was offline or on a noisy bus.
                    recs = self._pellets.witness_heartbeat(
                        node_id, hb.pellets_presented, hb.pellets_taken
                    )
                    tally = self._pellets.tally(node_id)
                    details += (
                        f" session_pellets={tally.presented}"
                        f" session_taken={tally.taken}"
                    )
                    log_fields.update({
                        "session_pellets": tally.presented,
                        "session_taken": tally.taken,
                        "node_pellets": hb.pellets_presented,
                        "node_taken": hb.pellets_taken,
                    })
                    for name, rec in recs.items():
                        if rec.had_gap or rec.restarted:
                            self._log_pellet_gap(node_id, f"Heartbeat/{name}", rec)

        elif ftype == "EVENT":
            node_id = node_id_from_event_id(arb_id)
            if node_id and self._registry:
                ev = parse_event(data)
                if ev:
                    if ev.event == CanEvent.Pong and len(ev.raw_extra) >= 6:
                        mac = bytes(ev.raw_extra[:6])
                        details = f"MAC={format_mac(mac)}"
                        self._handle_pong_mac(node_id, mac)
                    else:
                        self._maybe_request_mac_via_ping(node_id)
                    if ev.event == CanEvent.InputChanged:
                        changed = parse_input_changed(ev)
                        if changed:
                            # Read dispense state BEFORE applying the input so a
                            # dome rising edge while Loaded can defer to DomeOpened.
                            node = self._registry.get(node_id)
                            prior_state = node.dispense_state if node is not None else None
                            self._registry.update_from_input(
                                node_id, changed.input_id, changed.active
                            )
                            entry_name = behavioral_input_log_name(
                                changed.input_id, changed.active, prior_state
                            )
                            if entry_name is None:
                                skip_log = True
                                entry_name = ""
                            else:
                                details = (
                                    f"input={changed.input_id.name} "
                                    f"active={int(changed.active)}"
                                )
                        else:
                            entry_name = "Invalid Input Event"
                            details = "InputChanged payload must contain input ID and state"
                    else:
                        fault_code = parse_fault_code(ev) if ev.event == CanEvent.Fault else None
                        skip_ctx = (
                            parse_event_context(ev)
                            if ev.event == CanEvent.FeedSkipped else None
                        )
                        self._registry.update_from_event(
                            node_id, ev.event, fault_code=fault_code,
                            presented=(skip_ctx or {}).get("presented"),
                        )
                        entry_name = CAN_EVENT_DISPLAY_NAME.get(ev.event, ev.event.name)
                        if ev.event == CanEvent.Fault:
                            code = fault_code.name if fault_code is not None else "unknown"
                            details = f"fault={code} — {fault_user_message(fault_code)}"
                            entry_name = f"Fault: {code}"
                            self._notify_fault(node_id, fault_code)
                        elif ev.event == CanEvent.DomeOpenWarning:
                            details = "dome sensor open >30s"
                        elif ev.event == CanEvent.PelletReload:
                            info = parse_pellet_reload(ev)
                            if info is None:
                                details = "malformed PelletReload payload"
                            else:
                                details = (
                                    f"warning reason={info.reason_name} "
                                    f"attempt {info.attempt}/{PELLET_RELOAD_MAX}"
                                )
                                ctx = {"pellet_count": info.pellet_count}
                                rec = self._pellets.witness_event(
                                    node_id, ev.event, info.pellet_count
                                )
                                details += " " + self._pellet_details(
                                    node_id, ev.event, ctx, rec
                                )
                                log_fields.update(
                                    self._pellet_fields(node_id, ev.event, ctx, rec)
                                )
                        elif ev.event == CanEvent.FirmwareInfo:
                            version = parse_firmware_info(ev)
                            if version is None:
                                details = "malformed FirmwareInfo payload"
                            else:
                                details = f"version={version}"
                                node = self._registry.get(node_id)
                                if node is not None:
                                    node.firmware_version = version
                        elif ev.event == CanEvent.PresenceCalResult:
                            cal = parse_presence_cal(ev)
                            if cal is None:
                                details = "malformed PresenceCalResult payload"
                            else:
                                details = (
                                    f"ok={int(cal.ok)} baseline={cal.baseline} "
                                    f"sigma={cal.sigma:.1f}"
                                )
                                node = self._registry.get(node_id)
                                if not cal.ok:
                                    details += " — FAILED (no quiet second; baseline unchanged)"
                                if node is not None:
                                    node.presence_baseline = cal.baseline
                                    node.presence_sigma = cal.sigma
                                    node.presence_cal_ok = cal.ok
                        elif ev.event == CanEvent.PresenceStuckCandidate:
                            stuck = parse_presence_stuck(ev)
                            if stuck is None:
                                details = "malformed PresenceStuckCandidate payload"
                            else:
                                details = (
                                    f"shadow delta={stuck.delta_pct_x100 / 100:.2f}% "
                                    f"range={stuck.range_counts} counts"
                                )
                                log_fields.update({
                                    "delta_pct_x100": stuck.delta_pct_x100,
                                    "range_counts": stuck.range_counts,
                                })
                        elif ev.event == CanEvent.DomeBoutSummary:
                            bout = parse_dome_bout(ev)
                            if bout is None:
                                details = "malformed DomeBoutSummary payload"
                            else:
                                details = (
                                    f"touch_seen={int(bout.touch_seen)} "
                                    f"peak={bout.peak_pct_x100 / 100:.2f}% "
                                    f"prelift={bout.prelift_pct_x100 / 100:.2f}% "
                                    f"duration_s={bout.duration_100ms / 10:.1f}"
                                )
                                log_fields.update({
                                    "touch_seen": bout.touch_seen,
                                    "peak_pct_x100": bout.peak_pct_x100,
                                    "prelift_pct_x100": bout.prelift_pct_x100,
                                    "duration_100ms": bout.duration_100ms,
                                })
                        elif ev.event == CanEvent.ConfigApplied:
                            applied = parse_config_applied(ev)
                            if applied is None:
                                details = "malformed ConfigApplied payload"
                            else:
                                config_name = CONFIG_TYPE_NAME.get(
                                    applied.config_type, f"0x{applied.config_type:02X}"
                                )
                                if applied.config_type == CONFIG_PRESENCE_FACTOR:
                                    value_str = f"{config_applied_factor(applied):g}"
                                    node = self._registry.get(node_id)
                                    if node is not None and applied.ok:
                                        node.presence_factor = config_applied_factor(applied)
                                elif applied.config_type == CONFIG_PRESENCE_TRACE:
                                    value_str = "on" if applied.raw_value else "off"
                                    node = self._registry.get(node_id)
                                    if node is not None and applied.ok:
                                        node.trace_enabled = bool(applied.raw_value)
                                else:
                                    value_str = str(applied.raw_value)
                                details = f"config={config_name} ok={int(applied.ok)} value={value_str}"
                                if not applied.ok:
                                    details += " — REJECTED"
                        else:
                            ctx = parse_event_context(ev)
                            if ctx is not None:
                                # The node's number is folded into the session
                                # ledger and never shown as "the" pellet count —
                                # it runs from node power-on, which is what made
                                # the old logs unreadable mid-session.
                                rec = self._pellets.witness_event(
                                    node_id, ev.event, ctx["pellet_count"]
                                )
                                details = self._pellet_details(node_id, ev.event, ctx, rec)
                                log_fields.update(
                                    self._pellet_fields(node_id, ev.event, ctx, rec)
                                )
                                if "pellet_present" in ctx:
                                    details += f" pellet_present={int(ctx['pellet_present'])}"
                                    log_fields["pellet_present"] = bool(ctx["pellet_present"])
                                if "dome_open" in ctx:
                                    details += f" dome_open={int(ctx['dome_open'])}"
                                    log_fields["dome_open"] = bool(ctx["dome_open"])
                                if "presented" in ctx:
                                    details += f" presented={int(ctx['presented'])}"
                                    log_fields["presented"] = bool(ctx["presented"])
                                if rec is not None and (rec.had_gap or rec.restarted):
                                    self._log_pellet_gap(node_id, entry_name, rec)
                        # Distinguish a real delivery from a no-feed (mimic)
                        # cycle for later analysis. Keep entry_name from
                        # CAN_EVENT_DISPLAY_NAME — BNC OUT matching normalizes
                        # spaces/underscores so "Dome Opened" and legacy
                        # "DomeOpened" both match.
                        if ev.event == CanEvent.NoFeedPresented:
                            details += " delivery=EMPTY — empty plate raised, no pellet delivered"
                        elif ev.event == CanEvent.Dwelling:
                            details += " delivery=EMPTY — holding at drop position, M1 idle"
                        elif ev.event == CanEvent.Loaded:
                            details += " delivery=PELLET"
                        elif ev.event == CanEvent.PelletReturned:
                            details += (
                                " warning — pellet back on the plate after Pellet Taken;"
                                " that take was false, node is Loaded again"
                            )
                    self._refresh_tile(node_id)
                    if not skip_log:
                        self._maybe_fire_bnc_out(entry_name)
                    if ev.event in (CanEvent.Loaded, CanEvent.NoFeedPresented):
                        self._arm_chained_schedules(node_id)

        elif ftype == "PRESENCE_TRACE":
            node_id = node_id_from_trace_id(arb_id)
            trace = parse_presence_trace(data)
            if node_id and trace is not None:
                entry_name = "PresenceTrace"
                details = (
                    f"baseline={trace.baseline} max_delta={trace.max_delta} "
                    f"min_delta={trace.min_delta} present={int(trace.present)} "
                    f"dome={int(trace.dome_open)} tracking={int(trace.tracking)}"
                )
                log_fields.update({
                    "baseline": trace.baseline,
                    "max_delta": trace.max_delta,
                    "min_delta": trace.min_delta,
                    "present": trace.present,
                    "dome_open": trace.dome_open,
                    "tracking": trace.tracking,
                    "calibrating": trace.calibrating,
                    "stuck_candidate": trace.stuck_candidate,
                })
                node = self._registry.get(node_id) if self._registry else None
                if node is not None:
                    node.trace_baseline = trace.baseline
                    node.trace_max_delta = trace.max_delta
                    node.trace_enabled = True
            elif node_id is None:
                node_id = 0

        elif ftype == "DISCOVERY":
            node_id = 0
            info = parse_discovery(arb_id, data)
            if info:
                entry_name = {
                    0x080: "ANNOUNCE",
                    0x081: "ASSIGN",
                    0x082: "ACK",
                    0x083: "REJOIN",
                }.get(arb_id, "Unknown Discovery")
                if info["mac"]:
                    details = f"MAC={format_mac(info['mac'])}"
                if info["node_id"] is not None:
                    details += f" id={info['node_id']}"
                # Route to discovery manager
                if self._discovery:
                    handled = self._discovery.handle_frame(arb_id, data)
                    # Log the ASSIGN we just sent in response to ANNOUNCE
                    if handled and arb_id == CAN_ID_ANNOUNCE and self._log:
                        pending_mac = self._discovery.pending_mac
                        pending_id = self._discovery.pending_id
                        if pending_mac is not None and pending_id is not None:
                            self._log.add(LogEntry(
                                timestamp=time.time(),
                                direction="TX",
                                node_id=pending_id,
                                frame_type="DISCOVERY",
                                event_name="ASSIGN",
                                raw_id=CAN_ID_ASSIGN,
                                raw_data=pending_mac + bytes([pending_id]),
                                details=f"MAC={format_mac(pending_mac)} id={pending_id}",
                            ))
            node_id = 0

        else:
            node_id = 0

        if self._log and not skip_log:
            self._log.add(LogEntry(
                timestamp=time.time(),
                direction="RX",
                node_id=node_id or 0,
                frame_type=ftype,
                event_name=entry_name,
                raw_id=arb_id,
                raw_data=data,
                details=details,
                fields=log_fields,
            ))

    # ------------------------------------------------------------------
    # Pellet accounting (base-station owned; see pellet_ledger.py)
    # ------------------------------------------------------------------

    def _pellet_details(self, node_id: int, event, ctx: dict, rec) -> str:
        """
        Human-readable pellet context for an event row.

        The leading number is always the base station's session count. The
        node's own counter is written to fields_json for diagnostics but kept
        out of the details string — reading it as the pellet number is exactly
        the confusion this replaced.
        """
        tally = self._pellets.tally(node_id)
        if event == CanEvent.PelletTaken:
            return f"session_taken={tally.taken}"
        if rec is None:
            return f"node_count={ctx['pellet_count']}"
        return f"session_pellets={tally.presented}"

    def _pellet_fields(self, node_id: int, event, ctx: dict, rec) -> Dict[str, Any]:
        """Structured pellet accounting for the row's fields_json."""
        tally = self._pellets.tally(node_id)
        fields: Dict[str, Any] = {
            "session_pellets": tally.presented,
            "session_taken": tally.taken,
        }
        # Node counter, labelled for what it is: a power-on lifetime count kept
        # only so a dropped frame can be detected later.
        if event == CanEvent.PelletTaken:
            fields["node_taken"] = ctx["pellet_count"]
        else:
            fields["node_pellets"] = ctx["pellet_count"]
        if rec is not None and rec.missed:
            fields["missed_frames"] = rec.missed
        if rec is not None and rec.restarted:
            fields["node_counter_restarted"] = True
        return fields

    def _log_pellet_gap(self, node_id: int, context: str, rec) -> None:
        """
        Record a dropped-frame gap or a node counter restart as its own row.

        A gap has already been corrected in the session total by the time this
        runs — the point of the row is that the correction is visible during
        analysis instead of silently smoothing over lost data.
        """
        if not self._log:
            return
        if rec.restarted:
            name = "Pellet Counter Restart"
            details = (
                f"node counter went backwards during {context} — node rebooted; "
                f"re-baselined, session total unchanged at {rec.total}"
            )
        else:
            name = "Pellet Count Gap"
            details = (
                f"node counter jumped by {rec.delta} across {context} — "
                f"{rec.missed} event frame(s) never arrived; session total "
                f"corrected to {rec.total}"
            )
        self._log.add(LogEntry(
            timestamp=time.time(),
            direction="SYS",
            node_id=node_id,
            frame_type="PELLET_AUDIT",
            event_name=name,
            raw_id=0,
            raw_data=b"",
            details=details,
            source="SYS",
            fields={
                "node": node_id,
                "missed_frames": rec.missed,
                "delta": rec.delta,
                "session_total": rec.total,
                "node_counter_restarted": rec.restarted,
            },
        ))

    # ------------------------------------------------------------------
    # MAC resolution (Ping / Pong round-trip)
    # ------------------------------------------------------------------

    def _maybe_request_mac_via_ping(self, node_id: int) -> None:
        """
        If a node's MAC is still unknown in this session, send it a Ping.

        A node only sends ANNOUNCE/REJOIN (which carry its MAC) once at
        boot. If the base-station GUI is restarted while nodes are already
        running, those discovery frames are never seen again — only
        heartbeats/events arrive, which carry no MAC on their own. Rather
        than trusting stale data from the persistent MAC↔ID registry file,
        the firmware echoes the node's live MAC in its Pong reply to Ping
        (see _handle_pong_mac), so the tile only ever shows a MAC that was
        just confirmed by the actual node. Retries are throttled so this
        doesn't flood the bus while waiting for a reply.

        Suppressed only while a Re-discover pass is actively reassigning IDs:
        Re-discover clears identities and Ping/Pong must not rewrite the
        MAC↔ID map mid-handshake. Ordinary startup discovery (no Re-discover)
        must NOT block this — its Running phase can persist up to
        DISCOVERY_IDLE_TIMEOUT_S after the last frame, which would otherwise
        delay MAC resolution for every already-running node on every launch.
        """
        if not self._registry or not self._can:
            return
        if self._discovery and self._discovery.is_reassigning:
            return
        node = self._registry.get(node_id)
        if node is None or node.mac is not None:
            return
        now = time.time()
        if now - self._mac_ping_sent.get(node_id, 0.0) < MAC_PING_RETRY_S:
            return
        self._mac_ping_sent[node_id] = now
        self._send_cmd(node_id, CanCmd.Ping)

    def _handle_pong_mac(self, node_id: int, mac: bytes) -> None:
        """
        A Pong arrived carrying the node's live MAC (in reply to any Ping,
        not just a MAC-resolution one). Register it if new/changed, and
        refresh the persistent MAC↔ID registry so future discovery/REJOIN
        alignment stays accurate too. The RX log entry for this frame
        (added by the caller) already records the confirmed MAC.
        Mark node as online (primary indicator of connectivity).
        """
        if not self._registry:
            return
        # During an active Re-discover reassignment, ANNOUNCE/ACK/REJOIN own
        # identity — ignore in-flight Pongs that would restore wiped IDs.
        # (is_reassigning, not is_running — see _maybe_request_mac_via_ping.)
        if self._discovery and self._discovery.is_reassigning:
            return
        node = self._registry.get(node_id)
        if node is None:
            return
        self._mac_ping_sent.pop(node_id, None)
        node.online = True
        if node.mac == mac:
            return
        self._registry.register_node(node_id, mac, source="PING")
        if self._mac_registry is not None:
            self._mac_registry.set(mac, node_id)
        self._refresh_tile(node_id)
        self._maybe_apply_heartbeat_when_roster_complete()

    # ------------------------------------------------------------------
    # Tile refresh
    # ------------------------------------------------------------------

    def _refresh_tile(self, node_id: int) -> None:
        if not self._registry:
            return
        node = self._registry.get(node_id)
        if node is None:
            return
        tags = self._node_tiles.get(node_id)
        if tags is None:
            return

        color = node.status_color

        dpg.configure_item(tags["status_dot"],  color=color)
        dpg.configure_item(tags["status_text"], default_value=node.status_label, color=color)
        dpg.set_value(tags["label_input"],      node.label)
        dpg.configure_item(tags["mac_text"],    default_value=f"MAC : {node.mac_str}")

        # Heartbeat age — thresholds scale with the configured heartbeat
        # interval so a healthy beat at any interval reads as normal.
        age = node.heartbeat_age_s
        expected = max(self._hb_interval_s, 0.1)
        if age is None:
            hb_str = "—"
            hb_color = _COLOR_GREY
        elif age > expected * 3:
            hb_str = f"{age:.1f}s ago"
            hb_color = _COLOR_RED
        elif age > expected * 1.5:
            hb_str = f"{age:.1f}s ago"
            hb_color = _COLOR_AMBER
        else:
            hb_str = f"{age:.1f}s ago"
            hb_color = (200, 210, 220, 255)
        dpg.configure_item(tags["hb_text"], default_value=hb_str, color=hb_color)

        # Presence
        dpg.configure_item(
            tags["presence_text"],
            default_value="●" if node.presence else "○",
            color=(100, 220, 120, 255) if node.presence else (160, 165, 175, 255),
        )
        base = node.trace_baseline if node.trace_baseline is not None else node.presence_baseline
        if base is None:
            base_str = "Base: —"
        elif node.presence_sigma is not None and node.trace_baseline is None:
            base_str = f"Base {base} σ{node.presence_sigma:.0f}"
        else:
            base_str = f"Base {base}"
        if "base_text" in tags:
            dpg.configure_item(tags["base_text"], default_value=base_str)
        if "trace_btn" in tags:
            dpg.configure_item(
                tags["trace_btn"],
                label="Trace*" if node.trace_enabled else "Trace",
            )

        # Sensors
        for sensor_tag, val, label in [
            (tags["pellet_text"], node.pellet, "Pellet"),
            (tags["load_position_text"], node.load_position, "Load"),
            (tags["dome_text"], node.dome_open, "Dome"),
        ]:
            sym = "●" if val else "○"
            col = (100, 220, 120, 255) if val else (160, 165, 175, 255)
            dpg.configure_item(sensor_tag, default_value=f"{label}: {sym}", color=col)

        # Status: Offline (grey) takes priority, then fault (red), then
        # Healthy (green) — "Healthy" must never imply a node we have no
        # live connection to.
        if not node.online:
            status_str = "Status: Offline"
            status_col = _COLOR_GREY
        elif node.fault_code.value != 0:
            status_str = f"Status: {node.fault_code.name} — {fault_user_message(node.fault_code)}"
            status_col = _COLOR_RED
        else:
            status_str = "Status: Healthy"
            status_col = (100, 220, 120, 255)
        dpg.configure_item(tags["fault_text"], default_value=status_str, color=status_col)

        # Dome open warning (amber, non-sticky)
        warn_parts = []
        if node.dome_open_warning:
            warn_parts.append("Dome open >30s")
        if node.sensitivity_warning:
            warn_parts.append("Presence factor may be high")
        dpg.configure_item(
            tags["warn_text"], default_value=" · ".join(warn_parts), color=_COLOR_AMBER,
        )

    def _refresh_all_tiles(self) -> None:
        if not self._registry:
            return
        for node in self._registry.all_nodes():
            self._refresh_tile(node.node_id)

    # ------------------------------------------------------------------
    # Log table refresh
    # ------------------------------------------------------------------

    def _refresh_log_table(self, *_) -> None:
        if not self._log or not dpg.does_item_exist("log_row_0"):
            return

        node_filter = dpg.get_value("log_filter_node")
        type_filter = dpg.get_value("log_filter_type")

        node_id = None if node_filter == "All" else int(node_filter)
        ftype   = None if type_filter == "All" else type_filter

        matched = self._log.get_filtered(node_id=node_id, frame_type=ftype)
        shown = matched[:LOG_VISIBLE_ROWS]

        for i in range(LOG_VISIBLE_ROWS):
            if i >= len(shown):
                dpg.configure_item(f"log_row_{i}", show=False)
                continue
            entry = shown[i]
            dir_color = (100, 220, 120, 255) if entry.direction == "RX" else (120, 160, 255, 255)
            dpg.configure_item(f"log_row_{i}", show=True)
            dpg.configure_item(f"log_time_{i}", default_value=entry.timestamp_str)
            dpg.configure_item(
                f"log_node_{i}",
                default_value=str(entry.node_id) if entry.node_id else "—",
            )
            dpg.configure_item(f"log_dir_{i}", default_value=entry.direction, color=dir_color)
            dpg.configure_item(f"log_type_{i}", default_value=entry.frame_type)
            dpg.configure_item(f"log_event_{i}", default_value=entry.event_name)
            dpg.configure_item(f"log_id_{i}", default_value=entry.raw_id_hex)
            dpg.configure_item(f"log_data_{i}", default_value=entry.raw_data_hex)
            dpg.configure_item(f"log_details_{i}", default_value=entry.details)

        path = self._log.csv_path
        where = f" · {path.name}" if path is not None else ""
        dpg.set_value(
            "log_count_text",
            f"  {len(shown)}/{len(matched)} recent · {self._log.rows_written} on disk{where}",
        )

    # ------------------------------------------------------------------
    # Discovery UI
    # ------------------------------------------------------------------

    def _on_rediscover(self, sender=None, app_data=None, user_data=None) -> None:
        """
        Re-discover: wipe the persistent MAC↔ID dictionary, clear live node
        identity state, broadcast ClearId so all nodes wipe their saved NVS
        ID and re-enter WaitAEI, then pulse AEO to trigger fresh ANNOUNCE
        from every node (IDs reassigned from 1).
        """
        self._mac_ping_sent.clear()
        self._hb_configured_nodes.clear()
        self._hb_roster_configured = False
        if self._registry:
            self._registry.clear_identities()
            self._refresh_all_tiles()
        if self._discovery:
            self._discovery.reset()
            time.sleep(0.25)
        elif self._mac_registry:
            # No discovery manager (should not happen on main screen) —
            # still wipe the persistent map.
            self._mac_registry.clear()
        if self._log:
            path = self._mac_registry.path if self._mac_registry else "?"
            self._log.add(LogEntry(
                timestamp=time.time(),
                direction="SYS",
                node_id=0,
                frame_type="REGISTRY",
                event_name="Cleared",
                raw_id=0,
                raw_data=b"",
                details=f"MAC↔ID registry cleared + ClearId broadcast ({path})",
            ))

    def _on_node_discovered(self, node) -> None:
        if self._registry:
            self._registry.register_node(node.node_id, node.mac, source=node.source)
            if self._mac_registry:
                saved_label = self._mac_registry.get_label(node.mac)
                if saved_label:
                    self._registry.set_label(node.node_id, saved_label)
        self._refresh_tile(node.node_id)
        if self._log:
            self._log.add(LogEntry(
                timestamp=time.time(),
                direction="RX",
                node_id=node.node_id,
                frame_type="DISCOVERY",
                event_name=node.source,
                raw_id=0,
                raw_data=node.mac,
                details=f"MAC={format_mac(node.mac)} id={node.node_id}",
            ))
        # As soon as every expected slot has a MAC, push the GUI heartbeat
        # interval — do not wait for the 30s discovery idle timeout.
        self._maybe_apply_heartbeat_when_roster_complete()

    def _on_discovery_complete(self) -> None:
        """Idle-timeout fallback: push interval even if roster stayed incomplete."""
        self._sync_heartbeat_policy(broadcast=True)

    # ------------------------------------------------------------------
    # Heartbeat interval policy
    # ------------------------------------------------------------------

    def _expected_nodes_recognized(self) -> bool:
        """True when every setup slot (1..N) has a MAC from discovery/Ping."""
        if self._registry is None:
            return False
        expected = self._registry.num_nodes()
        if expected <= 0:
            return False
        for node_id in range(1, expected + 1):
            node = self._registry.get(node_id)
            if node is None or node.mac is None:
                return False
        return True

    def _maybe_apply_heartbeat_when_roster_complete(self) -> None:
        """Push SetConfig once when the full expected node roster is recognized."""
        if self._hb_roster_configured:
            return
        if not self._expected_nodes_recognized():
            return
        self._hb_roster_configured = True
        self._sync_heartbeat_policy(broadcast=True)

    def _read_hb_interval_input_s(self) -> int:
        if dpg.does_item_exist("hb_interval_input"):
            seconds = int(dpg.get_value("hb_interval_input"))
        else:
            seconds = int(self._hb_interval_s)
        return max(1, seconds)

    def _sync_heartbeat_policy(
        self,
        seconds: Optional[int] = None,
        *,
        broadcast: bool = True,
    ) -> None:
        """
        Adopt ``seconds`` (or the GUI spinbox) as the live heartbeat interval,
        scale registry / experiment offline timeouts to 3× that value, and
        optionally broadcast SetConfig so every node matches.
        """
        if seconds is None:
            seconds = self._read_hb_interval_input_s()
        else:
            seconds = max(1, int(seconds))
        self._hb_interval_s = float(seconds)
        timeout_s = offline_timeout_for_heartbeat(self._hb_interval_s)
        if self._registry is not None:
            self._registry.set_offline_timeout(timeout_s)
        runner = self._exp.runner if self._exp is not None else None
        if runner is not None:
            runner.normalizer.set_online_timeout(timeout_s)
        if broadcast and self._can is not None:
            payload = build_setconfig_heartbeat(seconds * 1000)
            self._broadcast(CanCmd.SetConfig, payload)
            self._hb_last_push_ts = time.time()

    def _ensure_node_heartbeat_config(self, node_id: int) -> None:
        """
        Late-join / post-reboot nodes boot at the firmware 5s default.
        First heartbeat from an unconfigured node triggers a SetConfig push.
        Debounced so a burst of first-seen nodes shares one broadcast.
        """
        if node_id in self._hb_configured_nodes:
            return
        self._hb_configured_nodes.add(node_id)
        last = getattr(self, "_hb_last_push_ts", 0.0)
        if time.time() - last < 1.0:
            return
        self._sync_heartbeat_policy(broadcast=True)

    # ------------------------------------------------------------------
    # Command helpers
    # ------------------------------------------------------------------

    def _command_details(self, cmd: CanCmd, payload: bytes = b"", ok: bool = True) -> str:
        """Short human-readable purpose for COMMAND log rows."""
        purpose = COMMAND_PURPOSE.get(cmd, cmd.name)
        if cmd == CanCmd.SetConfig and len(payload) >= 3 and payload[0] == CONFIG_HEARTBEAT_INTERVAL:
            ms = payload[1] | (payload[2] << 8)
            purpose = f"heartbeat={ms / 1000:g}s"
        elif cmd == CanCmd.SetConfig and len(payload) >= 5 and payload[0] == CONFIG_PRESENCE_FACTOR:
            factor = struct.unpack("<f", payload[1:5])[0]
            purpose = f"presence_factor={factor:g}%"
        elif cmd == CanCmd.SetConfig and len(payload) >= 2 and payload[0] == CONFIG_PRESENCE_TRACE:
            purpose = f"presence_trace={'on' if payload[1] else 'off'}"
        if not ok:
            return f"{purpose} — send failed"
        return purpose

    def _on_recover_node(self, node_id: int) -> None:
        """
        Recover a faulted node: clears the fault and readies it for the next
        action. During an experiment this also re-arms the node's program
        (via the template's on_recover); otherwise it sends a plain Recover.
        """
        if self._exp.is_running and self._exp.recover_node(node_id):
            if self._registry:
                self._registry.clear_fault(node_id)
                self._refresh_tile(node_id)
            return
        self._send_cmd(node_id, CanCmd.Recover)

    def _send_cmd(self, node_id: int, cmd: CanCmd, payload: bytes = b"") -> None:
        if not self._can:
            return
        if cmd in _PELLET_GATED_CMDS and self._pellet_gate_blocks(node_id, cmd):
            return
        ok = self._can.send_command(node_id, cmd, payload)
        if cmd == CanCmd.Recover and self._registry:
            self._registry.clear_fault(node_id)
            self._refresh_tile(node_id)
        if self._log:
            self._log.add(LogEntry(
                timestamp=time.time(),
                direction="TX",
                node_id=node_id,
                frame_type="COMMAND",
                event_name=cmd.name,
                raw_id=0x100 + node_id,
                raw_data=bytes([cmd.value]) + payload,
                details=self._command_details(cmd, payload, ok),
            ))

    def _pellet_gate_blocks(self, node_id: int, cmd: CanCmd) -> bool:
        """
        True (and logs a WARNING row) if ``cmd`` must be withheld from
        ``node_id`` because its plate already has a pellet on it — the
        manual-GUI counterpart to ExperimentControl.dispense()'s veto.
        Silently allows the command through when node/registry state isn't
        known (e.g. no session started) rather than blocking on missing data.
        """
        node = self._registry.get(node_id) if self._registry else None
        if node is None or not node.pellet:
            return False
        if self._log:
            self._log.add(LogEntry(
                timestamp=time.time(), direction="LOCAL", node_id=node_id, frame_type="WARNING",
                event_name=f"{cmd.name} skipped (pellet present)", raw_id=0, raw_data=b"",
                details="Command withheld — pellet already on plate.",
            ))
        return True

    def _broadcast(self, cmd: CanCmd, payload: bytes = b"") -> None:
        if not self._can:
            return
        if cmd in _PELLET_GATED_CMDS and self._registry:
            occupied = [n.node_id for n in self._registry.all_nodes() if n.pellet]
            if occupied:
                clear_nodes = [n.node_id for n in self._registry.all_nodes() if not n.pellet]
                if self._log:
                    self._log.add(LogEntry(
                        timestamp=time.time(), direction="TX", node_id=0, frame_type="WARNING",
                        event_name=f"{cmd.name} (broadcast) partially skipped", raw_id=0, raw_data=b"",
                        details=(
                            f"pellet already on plate — withheld for {occupied}; "
                            f"sent individually to {clear_nodes}"
                        ),
                    ))
                for node_id in clear_nodes:
                    self._send_cmd(node_id, cmd, payload)
                return
        ok = self._can.send_broadcast(cmd, payload)
        if cmd == CanCmd.Recover and self._exp is not None and self._exp.is_running:
            # The running experiment must hear about it too — otherwise a
            # fault-paused session stays paused and a script waiting on a
            # recovered node's cycle waits forever.
            self._exp.recover_nodes_after_broadcast()
        if cmd == CanCmd.Recover and self._registry:
            for node in self._registry.all_nodes():
                self._registry.clear_fault(node.node_id)
            self._refresh_all_tiles()
        if self._log:
            self._log.add(LogEntry(
                timestamp=time.time(),
                direction="TX",
                node_id=0,
                frame_type="COMMAND",
                event_name=f"{cmd.name} (broadcast)",
                raw_id=0x100,
                raw_data=bytes([cmd.value]) + payload,
                details=self._command_details(cmd, payload, ok),
            ))

    def _on_apply_heartbeat_interval(self, sender=None, app_data=None, user_data=None) -> None:
        """Broadcast a SetConfig frame so every node adopts the new heartbeat interval."""
        self._sync_heartbeat_policy(broadcast=True)

    def _on_open_presence_cal_dialog(self, sender=None, app_data=None, user_data=None) -> None:
        """
        Confirm before broadcasting a presence recalibration — required,
        because a mis-click writes a new threshold into NVS on every node,
        and calibrating with an animal present sets a threshold ABOVE real
        presence readings (that node then stops detecting the animal until
        recalibrated). The button is also disabled while an experiment runs.
        """
        if self._exp.is_running:
            return
        if dpg.does_item_exist("presence_cal_modal"):
            dpg.delete_item("presence_cal_modal")
        with dpg.window(
            tag="presence_cal_modal",
            label="Recalibrate Presence Pads",
            modal=True,
            no_resize=True,
            width=420,
            height=250,
            pos=((WINDOW_W - 420) // 2, (WINDOW_H - 250) // 2),
        ):
            dpg.add_text("Broadcast presence recalibration to ALL nodes.",
                         color=(100, 180, 255, 255))
            dpg.add_separator()
            dpg.add_text(
                "Each node spends 20 seconds finding the quietest 1 second\n"
                "and uses that as the new baseline. Detection keeps running.\n"
                "An animal may stay in the cage. If it sits on the pad the\n"
                "whole time, that visit reads clear until it steps off and\n"
                "the baseline tracks back down.",
                color=(230, 140, 30, 255), wrap=390,
            )
            dpg.add_separator()
            with dpg.group(horizontal=True):
                dpg.add_button(label="Cage is empty — Calibrate", width=230,
                               callback=self._on_confirm_presence_cal)
                dpg.add_button(label="Cancel", width=90,
                               callback=lambda: dpg.delete_item("presence_cal_modal"))

    def _on_confirm_presence_cal(self, sender=None, app_data=None, user_data=None) -> None:
        if dpg.does_item_exist("presence_cal_modal"):
            dpg.delete_item("presence_cal_modal")
        self._broadcast(CanCmd.CalibratePresence)

    def _on_open_dev_menu(self, sender=None, app_data=None, user_data=None) -> None:
        """
        Runtime tuning for values that otherwise require a reflash or hand-
        editing an experiment's JSON. Built to make adding more rows later
        (tuning motion/timing constants) a copy of this pattern, not a
        redesign — see the plan for the tiering rationale.
        """
        if dpg.does_item_exist("dev_menu_modal"):
            dpg.delete_item("dev_menu_modal")
        with dpg.window(
            tag="dev_menu_modal",
            label="Developer Menu",
            modal=True,
            no_resize=True,
            width=420,
            height=320,
            pos=((WINDOW_W - 420) // 2, (WINDOW_H - 320) // 2),
        ):
            dpg.add_text("Presence Detection", color=(100, 180, 255, 255))
            dpg.add_text(
                f"percent above the live baseline  (range {PRESENCE_FACTOR_MIN:g}–{PRESENCE_FACTOR_MAX:g}; default {DEFAULT_PRESENCE_FACTOR:g})",
                color=(160, 165, 175, 255), wrap=390,
            )
            with dpg.group(horizontal=True):
                dpg.add_input_float(
                    tag="dev_presence_factor_input",
                    default_value=self._dev_settings.presence_factor,
                    width=120,
                    step=0.1,
                    min_value=PRESENCE_FACTOR_MIN,
                    max_value=PRESENCE_FACTOR_MAX,
                    min_clamped=True,
                    max_clamped=True,
                )
                dpg.add_button(
                    label="Apply to All Nodes", width=180,
                    callback=self._on_apply_presence_factor,
                )
            dpg.add_text(
                "A lower percent is more sensitive. A saved value outside this range (the old default was 60) resets to 1.",
                color=(160, 165, 175, 255), wrap=390,
            )

    def _on_apply_presence_factor(self, sender=None, app_data=None, user_data=None) -> None:
        factor = dpg.get_value("dev_presence_factor_input") if dpg.does_item_exist("dev_presence_factor_input") else self._dev_settings.presence_factor
        factor = float(factor)
        if factor < PRESENCE_FACTOR_MIN or factor > PRESENCE_FACTOR_MAX:
            factor = DEFAULT_PRESENCE_FACTOR
        payload = build_setconfig_presence_factor(factor)
        self._broadcast(CanCmd.SetConfig, payload)
        self._dev_settings.set_presence_factor(factor)
        if dpg.does_item_exist("dev_presence_factor_input"):
            dpg.set_value("dev_presence_factor_input", factor)

    def _on_toggle_presence_trace(self, node_id: int) -> None:
        """Opt one node in or out of the 1 Hz presence trace. Not stored on the node."""
        node = self._registry.get(node_id) if self._registry else None
        enabled = not (node.trace_enabled if node is not None else False)
        self._send_cmd(node_id, CanCmd.SetConfig, build_setconfig_presence_trace(enabled))
        if node is not None:
            node.trace_enabled = enabled
            self._refresh_tile(node_id)

    def _notify_fault(self, node_id: int, fault_code) -> None:
        """Hand a Fault event to the notifier. A notifier bug must not drop the frame."""
        try:
            node = self._registry.get(node_id) if self._registry is not None else None
            label = node.label if node is not None else ""
            session = self._log.session_name if self._log is not None else ""
            self._notifier.on_fault(node_id, fault_code, label, session)
        except Exception:  # noqa: BLE001 — frame handling continues either way
            pass

    def _on_open_notify(self, sender=None, app_data=None, user_data=None) -> None:
        """Per-lab ntfy settings. Saved to ~/.sfm/notify.json on this Pi."""
        if dpg.does_item_exist("notify_modal"):
            dpg.delete_item("notify_modal")
        settings = self._notifier.settings
        width, height = 500, 560
        with dpg.window(
            tag="notify_modal",
            label="Notifications",
            modal=True,
            no_resize=True,
            width=width,
            height=height,
            pos=((WINDOW_W - width) // 2, (WINDOW_H - height) // 2),
        ):
            dpg.add_text(
                "Install the free ntfy app (iOS or Android) and subscribe to the topic below. "
                "The topic is the password: pick a long, random one and give each lab its own.",
                color=(160, 165, 175, 255), wrap=width - 30,
            )
            dpg.add_checkbox(
                tag="notify_enabled",
                label="Enabled",
                default_value=settings.enabled,
            )
            dpg.add_input_text(
                tag="notify_server",
                label="Server",
                default_value=settings.server,
                width=280,
            )
            dpg.add_input_text(
                tag="notify_topic",
                label="Topic",
                default_value=settings.topic,
                width=280,
            )
            dpg.add_input_text(
                tag="notify_station",
                label="User name",
                default_value=settings.station_name,
                width=280,
            )
            dpg.add_text("Alert on", color=(100, 180, 255, 255))
            for name in KNOWN_FAULTS:
                dpg.add_checkbox(
                    tag=f"notify_fault_{name}",
                    label=name,
                    default_value=name in settings.faults,
                )
            with dpg.group(horizontal=True):
                dpg.add_button(label="Save", width=100, callback=self._on_save_notify)
                dpg.add_button(label="Send test", width=110, callback=self._on_test_notify)
            dpg.add_text(tag="notify_status", default_value=self._notify_status_line(), wrap=width - 30)
            self._refresh_notify_status()

    def _on_save_notify(self, sender=None, app_data=None, user_data=None) -> None:
        error = self._apply_notify_form()
        if error:
            self._set_notify_note(error, ok=False)
            return
        try:
            self._notifier.settings.save()
            self._notifier.reload()
        except OSError as exc:
            self._set_notify_note(f"Could not save: {exc}", ok=False)
            return
        if not self._notifier.settings.topic.strip():
            self._set_notify_note("Saved. Add a topic to send alerts.")
        else:
            self._set_notify_note("Saved.")

    def _on_test_notify(self, sender=None, app_data=None, user_data=None) -> None:
        error = self._apply_notify_form()
        if error:
            self._set_notify_note(error, ok=False)
            return
        try:
            self._notifier.settings.save()
            self._notifier.reload()
        except OSError as exc:
            self._set_notify_note(f"Could not save: {exc}", ok=False)
            return
        self._set_notify_note("Sending test…")
        self._notifier.send_test()

    def _apply_notify_form(self) -> str:
        """Copy the Notifications form onto the settings object. Returns an error, or ""."""
        settings = self._notifier.settings
        settings.enabled = bool(dpg.get_value("notify_enabled"))
        server = str(dpg.get_value("notify_server") or "").strip()
        if server and not server.startswith(("http://", "https://")):
            server = "https://" + server
        if server and not server.startswith(("http://", "https://")):
            return "Server must be an http(s) URL."
        topic = str(dpg.get_value("notify_topic") or "").strip()
        if topic and not all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in topic):
            return "Topic may only use letters, digits, - and _."
        settings.server = server or "https://ntfy.sh"
        settings.topic = topic
        settings.station_name = str(dpg.get_value("notify_station") or "").strip()
        settings.faults = [
            name for name in KNOWN_FAULTS
            if dpg.get_value(f"notify_fault_{name}")
        ]
        return ""

    def _set_notify_note(self, text: str, ok: Optional[bool] = True) -> None:
        self._notify_note = text
        self._notify_note_at = time.time()
        self._notify_note_ok = ok
        self._refresh_notify_status()

    def _notify_status_line(self) -> str:
        result = self._notifier.last_result
        if result is not None and result.when >= self._notify_note_at:
            return self._notifier.status_text()
        return self._notify_note

    def _refresh_notify_status(self) -> None:
        if not dpg.does_item_exist("notify_status"):
            return
        result = self._notifier.last_result
        showing_send = result is not None and result.when >= self._notify_note_at
        if showing_send:
            color = _COLOR_GREEN if result.ok else _COLOR_RED
        elif self._notify_note_ok is False:
            color = _COLOR_RED
        else:
            color = _COLOR_GREY
        dpg.configure_item("notify_status", default_value=self._notify_status_line(), color=color)

    def _on_assign_id(self, node_id: int) -> None:
        """
        Assign / reassign a node ID via discovery ASSIGN (0x081).

        Only works when the node's MAC is known from a previous ANNOUNCE or
        REJOIN — that MAC-addressed frame ensures only the targeted node
        accepts the assignment. Does NOT broadcast.
        """
        tags = self._node_tiles.get(node_id)
        if tags is None:
            return
        new_id = int(dpg.get_value(tags["assign_input"]))
        if not (1 <= new_id <= 254):
            return

        node = self._registry.get(node_id) if self._registry else None
        mac = node.mac if node else None

        if not mac or mac == bytes(6):
            if self._log:
                self._log.add(LogEntry(
                    timestamp=time.time(),
                    direction="TX",
                    node_id=node_id,
                    frame_type="ERROR",
                    event_name="AssignId",
                    raw_id=0,
                    raw_data=b"",
                    details="MAC unknown — run discovery first",
                ))
            return

        ok = self._can.send_assign(mac, new_id)
        # Persist the intentional remapping on the base station immediately
        self._mac_registry.set(mac, new_id)
        if self._registry and node is not None:
            # If the MAC is moving between tile slots, keep UI MAC consistent
            if new_id != node_id:
                node.mac = None
                node.discovery_state = "Pending"
                dest = self._registry.get(new_id)
                if dest is not None:
                    dest.mac = mac
                    dest.discovery_state = "Enabled"
                self._refresh_tile(node_id)
                self._refresh_tile(new_id)
            else:
                node.mac = mac
                node.discovery_state = "Enabled"
                self._refresh_tile(node_id)

        if self._log:
            self._log.add(LogEntry(
                timestamp=time.time(),
                direction="TX",
                node_id=new_id,
                frame_type="DISCOVERY",
                event_name="ASSIGN",
                raw_id=CAN_ID_ASSIGN,
                raw_data=mac + bytes([new_id]),
                details=f"MAC={format_mac(mac)} → id={new_id}"
                        + ("" if ok else " (send failed)"),
            ))

    # ------------------------------------------------------------------
    # Dispense scheduler (SetConfig button)
    # ------------------------------------------------------------------

    def _on_open_schedule_dialog(self, node_id: int) -> None:
        """Open a modal letting the user set a flexible dispense schedule for one node."""
        if dpg.does_item_exist("schedule_modal"):
            dpg.delete_item("schedule_modal")

        cfg = self._schedules.get(node_id, ScheduleConfig())
        mode_labels = {
            "off": "Off",
            "interval": "Every X minutes",
            "chained": "X minutes after node Y dispenses",
        }
        num_nodes = self._registry.num_nodes() if self._registry else 9
        other_nodes = [str(i) for i in range(1, num_nodes + 1) if i != node_id]
        default_y = str(cfg.chained_node_id) if str(cfg.chained_node_id) in other_nodes else (other_nodes[0] if other_nodes else "")

        with dpg.window(
            tag="schedule_modal",
            label=f"SetConfig — Node {node_id} Dispense Schedule",
            modal=True,
            no_resize=True,
            width=360,
            height=260,
            pos=((WINDOW_W - 360) // 2, (WINDOW_H - 260) // 2),
        ):
            dpg.add_text(f"Dispense schedule for Node {node_id}", color=(100, 180, 255, 255))
            dpg.add_separator()
            dpg.add_radio_button(
                tag="schedule_mode_radio",
                items=list(mode_labels.values()),
                default_value=mode_labels[cfg.mode],
            )
            dpg.add_spacer(height=6)
            dpg.add_input_float(
                tag="schedule_minutes_input",
                label="Minutes",
                default_value=(cfg.interval_minutes if cfg.mode == "interval" else cfg.chained_delay_minutes),
                width=120,
                min_value=0.1,
                max_value=1440.0,
                min_clamped=True,
                max_clamped=True,
            )
            dpg.add_combo(
                tag="schedule_nodeY_combo",
                label="After node",
                items=other_nodes,
                default_value=default_y,
                width=120,
            )
            dpg.add_spacer(height=10)
            dpg.add_separator()
            with dpg.group(horizontal=True):
                dpg.add_button(
                    label="Apply", width=90, user_data=node_id,
                    callback=lambda s, a, u: self._on_apply_schedule(u),
                )
                dpg.add_button(
                    label="Cancel", width=90,
                    callback=lambda: dpg.delete_item("schedule_modal"),
                )

    def _on_apply_schedule(self, node_id: int) -> None:
        if not dpg.does_item_exist("schedule_mode_radio"):
            return
        mode_label = dpg.get_value("schedule_mode_radio")
        minutes = float(dpg.get_value("schedule_minutes_input"))
        node_y_str = dpg.get_value("schedule_nodeY_combo")

        cfg = self._schedules.get(node_id, ScheduleConfig())
        if mode_label == "Every X minutes":
            cfg.mode = "interval"
            cfg.interval_minutes = max(0.1, minutes)
            cfg.next_fire_time = time.time() + cfg.interval_minutes * 60.0
            cfg.armed_fire_time = None
        elif mode_label == "X minutes after node Y dispenses":
            cfg.mode = "chained"
            cfg.chained_delay_minutes = max(0.1, minutes)
            cfg.chained_node_id = int(node_y_str) if node_y_str else cfg.chained_node_id
            cfg.next_fire_time = None
            cfg.armed_fire_time = None
        else:
            cfg.mode = "off"
            cfg.next_fire_time = None
            cfg.armed_fire_time = None

        self._schedules[node_id] = cfg
        self._refresh_schedule_text(node_id)

        if self._log:
            self._log.add(LogEntry(
                timestamp=time.time(),
                direction="TX",
                node_id=node_id,
                frame_type="COMMAND",
                event_name="SetConfig (schedule)",
                raw_id=0,
                raw_data=b"",
                details=cfg.summary,
            ))

        dpg.delete_item("schedule_modal")

    def _refresh_schedule_text(self, node_id: int, now: Optional[float] = None) -> None:
        tags = self._node_tiles.get(node_id)
        cfg = self._schedules.get(node_id)
        if tags is None or "schedule_text" not in tags:
            return
        if cfg is None or cfg.mode == "off":
            dpg.configure_item(
                tags["schedule_text"],
                default_value="Schedule: Off",
                color=(160, 165, 175, 255),
            )
            return

        due = cfg.due_time
        remaining = (due - (now if now is not None else time.time())) if due is not None else None
        # Amber in the final half-minute so the ticking clock is hard to miss.
        if remaining is not None and 0 <= remaining <= 30.0:
            color = _COLOR_AMBER
        else:
            color = (100, 200, 100, 255)

        dpg.configure_item(
            tags["schedule_text"],
            default_value=cfg.display_line(now),
            color=color,
        )

    def _arm_chained_schedules(self, source_node_id: int) -> None:
        """
        Called when `source_node_id` fires a Loaded event. Any node
        whose schedule is chained to this node gets its one-shot dispense
        timer (re-)armed for `chained_delay_minutes` from now.
        """
        now = time.time()
        for node_id, cfg in self._schedules.items():
            if cfg.mode == "chained" and cfg.chained_node_id == source_node_id:
                cfg.armed_fire_time = now + cfg.chained_delay_minutes * 60.0
                self._refresh_schedule_text(node_id, now)

    def _tick_schedulers(self, now: float) -> None:
        """
        Fire Dispense commands for nodes whose schedule is due, and refresh
        the live countdown label on every frame so the tile shows a ticking
        "Xm YYs" clock until the next dispense.
        """
        for node_id, cfg in self._schedules.items():
            if cfg.mode == "interval" and cfg.next_fire_time is not None:
                if now >= cfg.next_fire_time:
                    self._send_cmd(node_id, CanCmd.Dispense)
                    cfg.next_fire_time = now + cfg.interval_minutes * 60.0
            elif cfg.mode == "chained" and cfg.armed_fire_time is not None:
                if now >= cfg.armed_fire_time:
                    self._send_cmd(node_id, CanCmd.Dispense)
                    cfg.armed_fire_time = None
            if cfg.mode != "off":
                self._refresh_schedule_text(node_id, now)

    # ------------------------------------------------------------------
    # BNC / Sync I/O
    # ------------------------------------------------------------------

    def _handle_bnc_edge(self, which: str, ts: float) -> None:
        """Handle a BNC IN1/IN2 edge event drained from the IOManager callback queue."""
        cfg = self._bnc_in1_cfg if which == "IN1" else self._bnc_in2_cfg

        # Classify the edge by reading the current (de-inverted) input level.
        high = True
        try:
            high = self._io.read_bnc_in1() if which == "IN1" else self._io.read_bnc_in2()
        except Exception:  # noqa: BLE001 — no GPIO hardware / read error
            pass
        edge = "rising" if high else "falling"
        action = cfg.rising_action if high else cfg.falling_action

        tile = self._bnc_tiles.get(f"bnc_{which.lower()}")
        if tile is not None:
            tile["last_edge_ts"] = ts
            dpg.configure_item(tile["dot"], color=_COLOR_GREEN)
            dpg.set_value(
                tile["last_text"],
                f"Last: {edge} @ {time.strftime('%H:%M:%S', time.localtime(ts))}",
            )

        if self._log:
            self._log.add(LogEntry(
                timestamp=ts, direction="RX", node_id=0, frame_type="BNC",
                event_name=f"{which} {edge}", raw_id=0, raw_data=b"",
                details=f"label={cfg.label or '—'} action={action or '(none)'}",
            ))

        # Always forward to a running experiment so @exp.on_bnc_in works.
        if self._exp.is_running:
            self._exp.forward_bnc(which, ts=ts, high=high)

        if cfg.enabled and action:
            self._dispatch_bnc_action(action)

    def _dispatch_bnc_action(self, action: str) -> None:
        """Dispatch curated BNC IN actions (commands + experiment control)."""
        keyword = action.strip().lower().replace("-", "_")
        if keyword in ("", "(none)"):
            return
        if keyword == "dispense_all":
            self._broadcast(CanCmd.Dispense)
        elif keyword == "recover_all":
            self._broadcast(CanCmd.Recover)
        elif keyword == "ping_all":
            self._broadcast(CanCmd.Ping)
        elif keyword == "reqstatus_all":
            self._broadcast(CanCmd.ReqStatus)
        elif keyword == "start_experiment":
            self._on_experiment_start()
        elif keyword == "stop_experiment":
            self._on_experiment_stop()

    def _maybe_fire_bnc_out(self, event_name: str) -> None:
        """
        Called for every incoming CAN EVENT frame. If BNC OUT is enabled and
        its (free-form) trigger matches this event, fire a pulse.
        """
        cfg = self._bnc_out_cfg
        if not cfg.enabled or not cfg.trigger:
            return
        trigger = normalize_event_match_key(cfg.trigger)
        event_key = normalize_event_match_key(event_name)
        matched = trigger in ("any", "anyevent", "all") or trigger == event_key
        if not matched:
            return

        self._io.pulse_bnc_out(cfg.pulse_width_us)
        tile = self._bnc_tiles.get("bnc_out")
        if tile is not None:
            tile["last_pulse_ts"] = time.time()
            dpg.configure_item(tile["dot"], color=_COLOR_GREEN)

        if self._log:
            self._log.add(LogEntry(
                timestamp=time.time(), direction="TX", node_id=0, frame_type="BNC",
                event_name="BNC OUT pulse", raw_id=0, raw_data=b"",
                details=f"trigger={cfg.trigger} width={cfg.pulse_width_us // 1000}ms matched={event_name}",
            ))

    def _on_bnc_manual_pulse(self) -> None:
        """'Manual Pulse' button — fires BNC OUT once for bench testing, regardless of Enabled."""
        width = self._bnc_out_cfg.pulse_width_us
        self._io.pulse_bnc_out(width)
        tile = self._bnc_tiles.get("bnc_out")
        if tile is not None:
            tile["last_pulse_ts"] = time.time()
            dpg.configure_item(tile["dot"], color=_COLOR_GREEN)
        if self._log:
            self._log.add(LogEntry(
                timestamp=time.time(), direction="TX", node_id=0, frame_type="BNC",
                event_name="BNC OUT manual pulse", raw_id=0, raw_data=b"",
                details=f"width={width // 1000}ms",
            ))

    def _refresh_bnc_dots(self) -> None:
        """Update BNC IN/OUT indicator dots to reflect actual signal state (green=HIGH, grey=LOW)."""
        if not self._io:
            return
        # BNC IN 0
        tile = self._bnc_tiles.get("bnc_in0")
        if tile is not None:
            color = _COLOR_GREEN if self._io.read_bnc_in1() else _COLOR_GREY
            dpg.configure_item(tile["dot"], color=color)
        # BNC IN 1
        tile = self._bnc_tiles.get("bnc_in1")
        if tile is not None:
            color = _COLOR_GREEN if self._io.read_bnc_in2() else _COLOR_GREY
            dpg.configure_item(tile["dot"], color=color)
        # BNC OUT
        tile = self._bnc_tiles.get("bnc_out")
        if tile is not None:
            color = _COLOR_GREEN if self._io.read_bnc_out() else _COLOR_GREY
            dpg.configure_item(tile["dot"], color=color)

    # ------------------------------------------------------------------
    # Label change
    # ------------------------------------------------------------------

    def _on_label_change(self, node_id: int, new_label: str) -> None:
        if self._registry:
            self._registry.set_label(node_id, new_label)
            node = self._registry.get(node_id)
            if node and node.mac and self._mac_registry:
                self._mac_registry.set_label(node.mac, new_label)

    # ------------------------------------------------------------------
    # Log actions
    # ------------------------------------------------------------------

    def _on_log_clear(self) -> None:
        if self._log:
            self._log.clear()
        self._last_display_generation = self._log.display_generation if self._log else -1
        self._refresh_log_table()

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def _shutdown(self) -> None:
        if self._exp.is_running:
            self._exp.stop()
        if self._can:
            self._can.stop()
        if self._log:
            self._log.close()
        if self._discovery:
            self._discovery.stop()
        self._io.shutdown()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(args: argparse.Namespace) -> None:
    app = SFMApp(args)
    app.run()
