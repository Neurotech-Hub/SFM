"""Engine command path: purpose table, default experiment, pellet gate on dispense."""

import argparse

from base_station.engine import COMMAND_PURPOSE, BaseStationEngine
from base_station.log_manager import LogManager
from base_station.node_registry import NodeRegistry
from base_station.protocol import CanCmd


def _args(nodes: int = 3) -> argparse.Namespace:
    return argparse.Namespace(interface="can0", bitrate=250000, nodes=nodes, log_dir="~/sfm_logs")


def test_command_purpose_covers_all_cmds() -> None:
    for cmd in CanCmd:
        assert cmd in COMMAND_PURPOSE, f"missing COMMAND_PURPOSE for {cmd.name}"
        assert isinstance(COMMAND_PURPOSE[cmd], str) and COMMAND_PURPOSE[cmd]


def test_default_experiment_is_free_feeding() -> None:
    engine = BaseStationEngine(_args())
    default_def = engine._default_experiment_def()
    assert default_def is not None
    assert default_def.name == "free_feeding"


class _FakeCan:
    """Minimal CanManager stand-in: records calls, always reports success."""

    def __init__(self) -> None:
        self.commands: list = []
        self.broadcasts: list = []

    def send_command(self, node_id, cmd, payload=b""):
        self.commands.append((node_id, cmd, payload))
        return True

    def send_broadcast(self, cmd, payload=b""):
        self.broadcasts.append((cmd, payload))
        return True


def _make_engine_with_registry(num_nodes: int) -> BaseStationEngine:
    engine = BaseStationEngine(_args(num_nodes))
    engine._can = _FakeCan()
    engine._registry = NodeRegistry(num_nodes)
    engine._log = LogManager(auto_save=False)
    return engine


def test_send_cmd_vetoes_dispense_when_pellet_present() -> None:
    engine = _make_engine_with_registry(2)

    engine._registry.get(1).pellet = True
    engine._send_cmd(1, CanCmd.Dispense)

    assert engine._can.commands == []
    warnings = [e for e in engine._log.all_entries() if e.frame_type == "WARNING"]
    assert len(warnings) == 1
    assert warnings[0].node_id == 1


def test_send_cmd_allows_dispense_when_plate_clear() -> None:
    engine = _make_engine_with_registry(2)

    engine._send_cmd(1, CanCmd.Dispense)
    assert engine._can.commands == [(1, CanCmd.Dispense, b"")]


def test_send_cmd_pellet_gate_does_not_block_other_commands() -> None:
    engine = _make_engine_with_registry(2)

    engine._registry.get(1).pellet = True
    engine._send_cmd(1, CanCmd.Recover)
    assert engine._can.commands == [(1, CanCmd.Recover, b"")]


def test_broadcast_dispense_falls_back_to_unicast_when_one_node_occupied() -> None:
    engine = _make_engine_with_registry(3)

    engine._registry.get(2).pellet = True
    engine._broadcast(CanCmd.Dispense)

    assert engine._can.broadcasts == []  # no true broadcast frame sent
    assert engine._can.commands == [(1, CanCmd.Dispense, b""), (3, CanCmd.Dispense, b"")]
    warnings = [e for e in engine._log.all_entries() if e.frame_type == "WARNING"]
    assert len(warnings) == 1
    assert "[2]" in warnings[0].details


def test_broadcast_dispense_true_broadcast_when_all_clear() -> None:
    engine = _make_engine_with_registry(3)

    engine._broadcast(CanCmd.Dispense)
    assert engine._can.broadcasts == [(CanCmd.Dispense, b"")]
    assert engine._can.commands == []
