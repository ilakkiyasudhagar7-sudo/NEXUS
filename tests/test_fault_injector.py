"""Non-privileged unit & safety tests for fault injector and isolation guarantees."""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from pathlib import Path

import pytest

from fault_injector.commands import CommandResult
from fault_injector.injector import FaultInjector, run_fault_schedule
from schemas.ledger import GroundTruthLedger
from schemas.models import FaultClass, FaultSpec, TargetType


class FakeRunner:
    """In-memory mock CommandRunner simulating Docker, nsenter, tc, and iptables."""

    def __init__(
        self,
        fail_on_substring: str | None = None,
        tc_qdisc_stdout: str = "qdisc noqueue 0: root refcnt 2\n",
    ) -> None:
        self.calls: list[list[str]] = []
        self.fail_on_substring = fail_on_substring
        self.tc_qdisc_stdout = tc_qdisc_stdout
        self.iptables_rules: list[str] = []

    def run(self, argv: list[str], check: bool = True) -> CommandResult:
        self.calls.append(argv)
        cmd_str = " ".join(argv)
        if self.fail_on_substring and self.fail_on_substring in cmd_str:
            if check:
                raise RuntimeError(f"Simulated failure on {cmd_str}")
            return CommandResult(1, "", f"Simulated error on {cmd_str}")

        if argv[:3] == ["docker", "inspect", "-f"] and "State.Pid" in argv[3]:
            return CommandResult(0, "4242\n", "")
        if argv[:3] == ["docker", "inspect", "-f"] and "NetworkSettings.Networks" in argv[3]:
            payload = {
                "nexus_nexus_edge": {"IPAddress": "172.28.1.99"},
                "nexus_nexus_core": {"IPAddress": "172.28.2.14"},
            }
            return CommandResult(0, json.dumps(payload), "")
        if "ip" in argv and "route" in argv and "get" in argv:
            return CommandResult(0, "172.28.2.14 dev eth1 src 172.28.2.10 uid 0\n", "")
        if "tc" in argv and "qdisc" in argv and "show" in argv:
            return CommandResult(0, self.tc_qdisc_stdout, "")
        if "iptables" in argv:
            if "-C" in argv:
                return CommandResult(0 if "JUMP" in self.iptables_rules else 1, "", "")
            if "-I" in argv and "OUTPUT" in argv:
                self.iptables_rules.append("JUMP")
            elif "-A" in argv and "NEXUS_FAULT" in argv:
                self.iptables_rules.append(cmd_str)
            elif "-D" in argv and "NEXUS_FAULT" in argv:
                self.iptables_rules = [r for r in self.iptables_rules if "NEXUS_FAULT" not in r]
            elif "-S" in argv:
                body = ["-N NEXUS_FAULT"] + [r for r in self.iptables_rules if r != "JUMP"]
                return CommandResult(0, "\n".join(body) + "\n", "")
        return CommandResult(0, "", "")


def test_core_ip_resolution_ignores_edge_network() -> None:
    runner = FakeRunner()
    inj = FaultInjector(runner=runner)
    assert inj.resolve_container_core_ip("gateway") == "172.28.2.14"


def test_service_and_link_fault_commands_and_cleanup(tmp_path: Path) -> None:
    ledger = GroundTruthLedger(tmp_path / "ledger.db")
    runner = FakeRunner()

    specs = [
        FaultSpec(
            fault_class=FaultClass.NET_DELAY,
            target_type=TargetType.LINK,
            target="compute->storage",
            start_sec=5,
            duration_sec=10,
            params={"delay_ms": 120, "jitter_ms": 15},
        ),
        FaultSpec(
            fault_class=FaultClass.NET_PARTITION,
            target_type=TargetType.LINK,
            target="gateway->auth",
            start_sec=5,
            duration_sec=10,
        ),
        FaultSpec(
            fault_class=FaultClass.CPU_THROTTLE,
            target_type=TargetType.SERVICE,
            target="auth",
            start_sec=5,
            duration_sec=10,
            params={"cpus": 0.2},
        ),
        FaultSpec(
            fault_class=FaultClass.SERVICE_PAUSE,
            target_type=TargetType.SERVICE,
            target="storage",
            start_sec=5,
            duration_sec=10,
        ),
    ]

    with FaultInjector(ledger=ledger, runner=runner, dry_run=False) as inj:
        for s in specs:
            inj.inject("exp-fake", s)
        assert len(inj._active) == 4

    assert all(h.cleared for h in inj._active)
    events = ledger.list_events("exp-fake")
    assert len(events) == 4
    assert all(e.cleaned_up is True and e.t_clear_ns is not None for e in events)

    cmd_strings = [" ".join(c) for c in runner.calls]
    assert any("priomap 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0" in s for s in cmd_strings)
    assert any("tc qdisc replace dev eth1 parent 1:3 handle 30: netem delay 120.0ms 15.0ms" in s for s in cmd_strings)
    assert any("iptables -w -A NEXUS_FAULT -d 172.28.2.14 -j DROP" in s for s in cmd_strings)
    assert any("iptables -w -D NEXUS_FAULT -d 172.28.2.14 -j DROP" in s for s in cmd_strings)
    assert any("iptables -w -X NEXUS_FAULT" in s for s in cmd_strings)
    assert any("docker update --cpus 0.75 nexus-auth" in s for s in cmd_strings)
    assert any("docker unpause nexus-storage" in s for s in cmd_strings)


def test_refuses_to_clobber_preexisting_or_concurrent_qdisc(tmp_path: Path) -> None:
    preexisting = FakeRunner(tc_qdisc_stdout="qdisc htb 1: root refcnt 2 r2q 10 default 0\n")
    spec = FaultSpec(
        fault_class=FaultClass.NET_DELAY,
        target_type=TargetType.LINK,
        target="compute->storage",
        start_sec=0,
        duration_sec=5,
        params={"delay_ms": 50},
    )
    with pytest.raises(RuntimeError, match="Pre-existing non-default root qdisc"), FaultInjector(
        runner=preexisting
    ) as inj:
        inj.inject("exp-pre", spec)
    assert not any("tc qdisc del" in " ".join(c) for c in preexisting.calls)

    # Same (pid, iface) concurrent tc fault must also be rejected without wiping the first.
    runner = FakeRunner()
    with FaultInjector(runner=runner) as inj:
        inj.inject("exp-dup", spec)
        with pytest.raises(RuntimeError, match="Concurrent tc fault already active"):
            inj.inject("exp-dup", spec)
    assert sum("tc qdisc del dev eth1 root" in " ".join(c) for c in runner.calls) == 1


def test_partial_injection_failure_triggers_immediate_rollback(tmp_path: Path) -> None:
    ledger = GroundTruthLedger(tmp_path / "ledger.db")
    runner = FakeRunner(fail_on_substring="handle 30:")

    spec = FaultSpec(
        fault_class=FaultClass.NET_LOSS,
        target_type=TargetType.LINK,
        target="compute->storage",
        start_sec=5,
        duration_sec=10,
        params={"loss_pct": 20.0},
    )

    with (
        pytest.raises(RuntimeError, match="Simulated failure"),
        FaultInjector(ledger=ledger, runner=runner, dry_run=False) as inj,
    ):
        inj.inject("exp-fail", spec)

    assert any("tc qdisc del dev eth1 root" in " ".join(c) for c in runner.calls)


def test_sigint_triggers_cleanup_and_records_clear(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    runner = FakeRunner()
    spec = FaultSpec(
        fault_class=FaultClass.NET_DELAY,
        target_type=TargetType.LINK,
        target="compute->storage",
        start_sec=0,
        duration_sec=10,
        params={"delay_ms": 100},
    )

    def send_sigint() -> None:
        time.sleep(0.25)
        os.kill(os.getpid(), signal.SIGINT)

    t = threading.Thread(target=send_sigint, daemon=True)
    t.start()

    with pytest.raises(InterruptedError, match="Interrupted by signal"):
        run_fault_schedule(
            experiment_id="exp-sigint",
            faults=[spec],
            duration_sec=5,
            ledger_path=str(db_path),
            dry_run=False,
            runner=runner,
        )

    ledger = GroundTruthLedger(db_path)
    events = ledger.list_events("exp-sigint")
    assert len(events) == 1
    assert events[0].cleaned_up is True
    assert events[0].t_clear_ns is not None
    assert any("tc qdisc del dev eth1 root" in " ".join(c) for c in runner.calls)


def test_scheduled_end_cleanup_records_notes(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    runner = FakeRunner()
    spec = FaultSpec(
        fault_class=FaultClass.CPU_THROTTLE,
        target_type=TargetType.SERVICE,
        target="auth",
        start_sec=0,
        duration_sec=1,
        params={"cpus": 0.25},
    )
    run_fault_schedule(
        experiment_id="exp-sched",
        faults=[spec],
        duration_sec=1,
        ledger_path=str(db_path),
        dry_run=False,
        runner=runner,
    )
    events = GroundTruthLedger(db_path).list_events("exp-sched")
    assert len(events) == 1
    assert events[0].cleaned_up is True
    assert events[0].notes == "scheduled_end"


def test_dry_run_executes_zero_commands() -> None:
    runner = FakeRunner()
    spec = FaultSpec(
        fault_class=FaultClass.NET_BW_CAP,
        target_type=TargetType.LINK,
        target="compute->storage",
        start_sec=5,
        duration_sec=10,
        params={"rate_kbit": 256},
    )
    with FaultInjector(ledger=None, runner=runner, dry_run=True) as inj:
        h = inj.inject("exp-dry", spec)
        assert any("tbf rate 256kbit" in " ".join(c) for c in h.inject_cmds)
        assert any("tc qdisc del dev eth0 root" in " ".join(c) for c in h.cleanup_cmds)

    assert runner.calls == []


def test_non_injector_packages_do_not_reference_ground_truth_ledger() -> None:
    root = Path(__file__).resolve().parent.parent
    for pkg in ("control_plane", "telemetry", "loadgen", "services"):
        for pyfile in (root / pkg).rglob("*.py"):
            content = pyfile.read_text(encoding="utf-8")
            assert "GroundTruthLedger" not in content, f"{pyfile} must not import GroundTruthLedger"
            assert "/var/lib/nexus/ground_truth" not in content, f"{pyfile} must not reference ledger path"
