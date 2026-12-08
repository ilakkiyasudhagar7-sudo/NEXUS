"""Privileged fault injector with guaranteed cleanup and isolated ground-truth logging."""

from __future__ import annotations

import json
import signal
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Self

from fault_injector.commands import (
    NEXUS_IPTABLES_CHAIN,
    CommandRunner,
    SubprocessRunner,
    build_link_fault_commands,
    build_service_fault_commands,
    container_name,
    is_default_root_qdisc,
)
from schemas.ledger import DEFAULT_LEDGER_PATH, GroundTruthLedger
from schemas.models import FaultClass, FaultSpec, GroundTruthEvent, TargetType


@dataclass
class FaultHandle:
    """Tracks an active injected fault and its exact rollback commands."""

    event_id: str
    spec: FaultSpec
    inject_cmds: list[list[str]]
    cleanup_cmds: list[list[str]]
    tc_key: tuple[int, str] | None = None
    iptables_pid: int | None = None
    cleared: bool = False


@dataclass
class FaultInjector:
    """Applies timed faults to NEXUS containers/links and guarantees LIFO cleanup."""

    ledger: GroundTruthLedger | None = None
    runner: CommandRunner = field(default_factory=SubprocessRunner)
    dry_run: bool = False
    _active: list[FaultHandle] = field(default_factory=list, init=False)
    _owned_tc_ifaces: set[tuple[int, str]] = field(default_factory=set, init=False)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.cleanup_all()

    def resolve_container_pid(self, service: str) -> int:
        res = self.runner.run(
            ["docker", "inspect", "-f", "{{.State.Pid}}", container_name(service)]
        )
        pid = int(res.stdout.strip())
        if pid <= 0:
            raise RuntimeError(f"Container for {service} is not running (pid={pid})")
        return pid

    def resolve_container_core_ip(self, service: str, network_suffix: str = "nexus_core") -> str:
        res = self.runner.run(
            ["docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", container_name(service)]
        )
        networks = json.loads(res.stdout.strip() or "{}")
        if not isinstance(networks, dict) or not networks:
            raise RuntimeError(f"No Docker networks attached to {service}")

        # Prefer exact match or Compose-prefixed <project>_nexus_core deterministically.
        for net_name in sorted(networks):
            if net_name == network_suffix or net_name.endswith(f"_{network_suffix}"):
                ip = networks[net_name].get("IPAddress", "")
                if ip:
                    return ip

        raise RuntimeError(
            f"Service {service} is not attached to *{network_suffix}; found={sorted(networks)}"
        )

    def resolve_egress_iface(self, src_pid: int, dst_ip: str) -> str:
        res = self.runner.run(
            ["nsenter", "-t", str(src_pid), "-n", "ip", "-o", "route", "get", dst_ip]
        )
        tokens = res.stdout.strip().split()
        if "dev" in tokens:
            return tokens[tokens.index("dev") + 1]
        raise RuntimeError(f"Could not determine egress interface to {dst_ip}: {res.stdout}")

    def _assert_safe_tc_interface(self, src_pid: int, iface: str) -> None:
        key = (src_pid, iface)
        if key in self._owned_tc_ifaces:
            raise RuntimeError(
                f"Concurrent tc fault already active on pid={src_pid} iface={iface}; "
                "refusing to clobber active root qdisc."
            )
        res = self.runner.run(
            ["nsenter", "-t", str(src_pid), "-n", "tc", "qdisc", "show", "dev", iface]
        )
        if not is_default_root_qdisc(res.stdout):
            raise RuntimeError(
                f"Pre-existing non-default root qdisc found on pid={src_pid} iface={iface}; "
                f"refusing to overwrite:\n{res.stdout.strip()}"
            )

    def _ensure_iptables_chain(self, src_pid: int) -> None:
        ns = ["nsenter", "-t", str(src_pid), "-n"]
        self.runner.run(ns + ["iptables", "-w", "-N", NEXUS_IPTABLES_CHAIN], check=False)
        chk = self.runner.run(
            ns + ["iptables", "-w", "-C", "OUTPUT", "-j", NEXUS_IPTABLES_CHAIN],
            check=False,
        )
        if chk.returncode != 0:
            self.runner.run(ns + ["iptables", "-w", "-I", "OUTPUT", "1", "-j", NEXUS_IPTABLES_CHAIN])

    def _cleanup_iptables_chain_if_empty(self, src_pid: int) -> None:
        ns = ["nsenter", "-t", str(src_pid), "-n"]
        listed = self.runner.run(ns + ["iptables", "-w", "-S", NEXUS_IPTABLES_CHAIN], check=False)
        if listed.returncode != 0:
            return
        # Only "-N NEXUS_FAULT" remains when chain is empty.
        rules = [ln for ln in listed.stdout.splitlines() if ln.strip() and not ln.startswith("-N ")]
        if not rules:
            self.runner.run(
                ns + ["iptables", "-w", "-D", "OUTPUT", "-j", NEXUS_IPTABLES_CHAIN],
                check=False,
            )
            self.runner.run(ns + ["iptables", "-w", "-X", NEXUS_IPTABLES_CHAIN], check=False)

    def plan_commands(
        self, spec: FaultSpec
    ) -> tuple[list[list[str]], list[list[str]], tuple[int, str] | None, int | None]:
        if spec.target_type == TargetType.SERVICE:
            inj, cln = build_service_fault_commands(spec)
            return inj, cln, None, None

        src, dst = spec.target.split("->", 1)
        if self.dry_run:
            inj, cln = build_link_fault_commands(
                spec,
                src_pid=12345,
                src_iface="eth0",
                dst_ip=f"<{dst}-ip>",
            )
            return inj, cln, None, None

        src_pid = self.resolve_container_pid(src)
        dst_ip = self.resolve_container_core_ip(dst)
        iface = self.resolve_egress_iface(src_pid, dst_ip)
        inj, cln = build_link_fault_commands(spec, src_pid=src_pid, src_iface=iface, dst_ip=dst_ip)
        if spec.fault_class == FaultClass.NET_PARTITION:
            return inj, cln, None, src_pid
        return inj, cln, (src_pid, iface), None

    def inject(self, experiment_id: str, spec: FaultSpec) -> FaultHandle:
        inject_cmds, cleanup_cmds, tc_key, iptables_pid = self.plan_commands(spec)
        event_id = f"{experiment_id}-{uuid.uuid4().hex[:10]}"
        handle = FaultHandle(
            event_id=event_id,
            spec=spec,
            inject_cmds=inject_cmds,
            cleanup_cmds=cleanup_cmds,
            tc_key=tc_key,
            iptables_pid=iptables_pid,
        )

        if not self.dry_run:
            if tc_key is not None:
                self._assert_safe_tc_interface(*tc_key)
                self._owned_tc_ifaces.add(tc_key)
            if iptables_pid is not None:
                try:
                    self._ensure_iptables_chain(iptables_pid)
                except Exception:
                    self._cleanup_iptables_chain_if_empty(iptables_pid)
                    raise

        # Register before executing so partial failures still trigger cleanup_all().
        self._active.append(handle)
        t_inject_ns = time.time_ns()

        if not self.dry_run:
            try:
                for cmd in inject_cmds:
                    self.runner.run(cmd)
            except Exception:
                self.clear(handle, notes="partial_inject_rollback")
                raise

            if self.ledger is not None:
                self.ledger.record_fault_inject(
                    GroundTruthEvent(
                        event_id=event_id,
                        experiment_id=experiment_id,
                        fault_class=spec.fault_class,
                        target_type=spec.target_type,
                        target_id=spec.target,
                        params=spec.params,
                        t_inject_ns=t_inject_ns,
                    )
                )
        return handle

    def clear(self, handle: FaultHandle, notes: str = "clean_exit") -> None:
        if handle.cleared:
            return
        errors: list[str] = []
        if not self.dry_run:
            for cmd in handle.cleanup_cmds:
                res = self.runner.run(cmd, check=False)
                if res.returncode != 0:
                    errors.append(f"{' '.join(cmd)} -> {res.stderr.strip()}")
            if handle.tc_key is not None:
                self._owned_tc_ifaces.discard(handle.tc_key)
            if handle.iptables_pid is not None:
                self._cleanup_iptables_chain_if_empty(handle.iptables_pid)
            if self.ledger is not None:
                self.ledger.record_fault_clear(
                    handle.event_id,
                    t_clear_ns=time.time_ns(),
                    cleaned_up=(len(errors) == 0),
                    notes="; ".join(errors) if errors else notes,
                )
        handle.cleared = True

    def cleanup_all(self) -> list[str]:
        """Idempotently clear all active faults in reverse injection order."""
        failed: list[str] = []
        for handle in reversed(self._active):
            if not handle.cleared:
                try:
                    self.clear(handle, notes="cleanup_all")
                except Exception as exc:
                    failed.append(f"{handle.event_id}: {exc}")
        return failed


def run_fault_schedule(
    experiment_id: str,
    faults: list[FaultSpec],
    duration_sec: int,
    ledger_path: str | None = str(DEFAULT_LEDGER_PATH),
    dry_run: bool = False,
    runner: CommandRunner | None = None,
) -> list[FaultHandle]:
    """Execute a timed fault schedule with SIGINT/SIGTERM cleanup protection."""
    ledger = None if dry_run or ledger_path is None else GroundTruthLedger(ledger_path)
    handles: list[FaultHandle] = []
    cmd_runner = runner or SubprocessRunner()

    with FaultInjector(ledger=ledger, runner=cmd_runner, dry_run=dry_run) as injector:
        is_main = threading.current_thread() is threading.main_thread()
        prev_sigint = signal.getsignal(signal.SIGINT) if is_main else None
        prev_sigterm = signal.getsignal(signal.SIGTERM) if is_main else None

        def _handle_signal(signum, _frame):
            injector.cleanup_all()
            raise InterruptedError(f"Interrupted by signal {signum}; faults cleaned up")

        if is_main:
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)
        try:
            if dry_run:
                for spec in faults:
                    handles.append(injector.inject(experiment_id, spec))
                return handles

            t0 = time.monotonic()
            pending_start = sorted(enumerate(faults), key=lambda x: x[1].start_sec)
            active_end: list[tuple[float, FaultHandle]] = []

            for _, spec in pending_start:
                while time.monotonic() - t0 < spec.start_sec:
                    now = time.monotonic() - t0
                    still_active = []
                    for end_t, h in active_end:
                        if now >= end_t:
                            injector.clear(h, notes="scheduled_end")
                        else:
                            still_active.append((end_t, h))
                    active_end = still_active
                    time.sleep(0.05)

                h = injector.inject(experiment_id, spec)
                handles.append(h)
                active_end.append((spec.start_sec + spec.duration_sec, h))

            while time.monotonic() - t0 < duration_sec:
                now = time.monotonic() - t0
                still_active = []
                for end_t, h in active_end:
                    if now >= end_t:
                        injector.clear(h, notes="scheduled_end")
                    else:
                        still_active.append((end_t, h))
                active_end = still_active
                time.sleep(0.05)

            for end_t, h in active_end:
                if (time.monotonic() - t0) >= end_t or end_t <= duration_sec:
                    injector.clear(h, notes="scheduled_end")
        finally:
            if is_main:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)

    return handles
