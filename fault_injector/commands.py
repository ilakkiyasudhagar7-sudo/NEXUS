"""Command planning and runner abstractions for NEXUS fault injection."""

from __future__ import annotations

from schemas.commands import (
    BASELINE_SERVICE_CAPS,
    CONTAINER_PREFIX,
    CommandResult,
    CommandRunner,
    SubprocessRunner,
    container_name,
)
from schemas.models import FaultClass, FaultSpec

NEXUS_IPTABLES_CHAIN = "NEXUS_FAULT"
DEFAULT_QDISC_KINDS = frozenset({"noqueue", "pfifo_fast", "mq", "fq_codel", "clsact"})

__all__ = [
    "BASELINE_SERVICE_CAPS",
    "CONTAINER_PREFIX",
    "DEFAULT_QDISC_KINDS",
    "NEXUS_IPTABLES_CHAIN",
    "CommandResult",
    "CommandRunner",
    "SubprocessRunner",
    "build_link_fault_commands",
    "build_service_fault_commands",
    "container_name",
    "is_default_root_qdisc",
]


def is_default_root_qdisc(qdisc_show_output: str) -> bool:
    """Return True if ``tc qdisc show dev <iface>`` shows only a default kernel qdisc."""
    lines = [ln.strip() for ln in qdisc_show_output.splitlines() if ln.strip()]
    if not lines:
        return True
    for line in lines:
        parts = line.split()
        # Example: "qdisc noqueue 0: root refcnt 2"
        if len(parts) >= 2 and parts[0] == "qdisc" and "root" in parts and parts[1] not in DEFAULT_QDISC_KINDS:
            return False
    return True


def build_service_fault_commands(
    spec: FaultSpec,
) -> tuple[list[list[str]], list[list[str]]]:
    """Return (inject_cmds, cleanup_cmds) for a service-targeted fault."""
    cname = container_name(spec.target)
    caps = BASELINE_SERVICE_CAPS[spec.target]

    if spec.fault_class == FaultClass.CPU_THROTTLE:
        cpus = str(spec.params.get("cpus", 0.15))
        return (
            [["docker", "update", "--cpus", cpus, cname]],
            [["docker", "update", "--cpus", caps["cpus"], cname]],
        )

    if spec.fault_class == FaultClass.MEM_PRESSURE:
        mem_mb = int(spec.params.get("memory_mb", 64))
        mem_flag = f"{mem_mb}m"
        base_mem = caps["memory"]
        return (
            [["docker", "update", "--memory", mem_flag, "--memory-swap", mem_flag, cname]],
            [["docker", "update", "--memory", base_mem, "--memory-swap", base_mem, cname]],
        )

    if spec.fault_class == FaultClass.SERVICE_PAUSE:
        return (
            [["docker", "pause", cname]],
            [["docker", "unpause", cname]],
        )

    raise ValueError(f"Unsupported service fault_class: {spec.fault_class}")


def build_link_fault_commands(
    spec: FaultSpec,
    src_pid: int,
    src_iface: str,
    dst_ip: str,
) -> tuple[list[list[str]], list[list[str]]]:
    """Return (inject_cmds, cleanup_cmds) for a directional link fault (src -> dst)."""
    ns = ["nsenter", "-t", str(src_pid), "-n"]

    if spec.fault_class == FaultClass.NET_PARTITION:
        # Isolate all fault rules in a dedicated NEXUS_FAULT chain so pre-existing rules are untouched.
        return (
            [
                ns + ["iptables", "-w", "-A", NEXUS_IPTABLES_CHAIN, "-d", dst_ip, "-j", "DROP"],
            ],
            [
                ns + ["iptables", "-w", "-D", NEXUS_IPTABLES_CHAIN, "-d", dst_ip, "-j", "DROP"],
            ],
        )

    # Zeroed priomap sends all unmatched traffic to band 1:1; only u32 dst_ip match enters 1:3.
    prio_setup = [
        ns
        + [
            "tc",
            "qdisc",
            "replace",
            "dev",
            src_iface,
            "root",
            "handle",
            "1:",
            "prio",
            "bands",
            "3",
            "priomap",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
        ],
        ns
        + [
            "tc",
            "filter",
            "add",
            "dev",
            src_iface,
            "protocol",
            "ip",
            "parent",
            "1:",
            "prio",
            "1",
            "u32",
            "match",
            "ip",
            "dst",
            f"{dst_ip}/32",
            "flowid",
            "1:3",
        ],
    ]
    cleanup = [ns + ["tc", "qdisc", "del", "dev", src_iface, "root"]]

    if spec.fault_class == FaultClass.NET_DELAY:
        delay_ms = float(spec.params.get("delay_ms", 100.0))
        jitter_ms = float(spec.params.get("jitter_ms", 0.0))
        netem_args = ["netem", "delay", f"{delay_ms}ms"]
        if jitter_ms > 0:
            netem_args.append(f"{jitter_ms}ms")
        qdisc_leaf = (
            ns + ["tc", "qdisc", "replace", "dev", src_iface, "parent", "1:3", "handle", "30:"] + netem_args
        )
        return (prio_setup + [qdisc_leaf], cleanup)

    if spec.fault_class == FaultClass.NET_LOSS:
        loss_pct = float(spec.params.get("loss_pct", 10.0))
        qdisc_leaf = ns + [
            "tc",
            "qdisc",
            "replace",
            "dev",
            src_iface,
            "parent",
            "1:3",
            "handle",
            "30:",
            "netem",
            "loss",
            f"{loss_pct}%",
        ]
        return (prio_setup + [qdisc_leaf], cleanup)

    if spec.fault_class == FaultClass.NET_BW_CAP:
        rate_kbit = int(spec.params.get("rate_kbit", 512))
        burst_kb = int(spec.params.get("burst_kb", 32))
        qdisc_leaf = ns + [
            "tc",
            "qdisc",
            "replace",
            "dev",
            src_iface,
            "parent",
            "1:3",
            "handle",
            "30:",
            "tbf",
            "rate",
            f"{rate_kbit}kbit",
            "burst",
            f"{burst_kb}kb",
            "latency",
            "50ms",
        ]
        return (prio_setup + [qdisc_leaf], cleanup)

    raise ValueError(f"Unsupported link fault_class: {spec.fault_class}")
