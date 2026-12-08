"""CLI entry point for NEXUS fault injector (defaults to --dry-run unless --execute is passed)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fault_injector.injector import run_fault_schedule
from schemas.ledger import DEFAULT_LEDGER_PATH
from schemas.models import ExperimentConfig


def main() -> None:
    parser = argparse.ArgumentParser(description="NEXUS privileged fault injector CLI")
    parser.add_argument("--config", type=Path, required=True, help="Experiment YAML config")
    parser.add_argument(
        "--ledger",
        type=Path,
        default=DEFAULT_LEDGER_PATH,
        help="Isolated ground-truth SQLite ledger path",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually run privileged tc/iptables/docker commands (otherwise dry-run)",
    )
    args = parser.parse_args()

    cfg = ExperimentConfig.from_yaml(args.config)
    dry_run = not args.execute
    handles = run_fault_schedule(
        experiment_id=cfg.experiment_id,
        faults=cfg.faults,
        duration_sec=cfg.duration_sec,
        ledger_path=None if dry_run else str(args.ledger),
        dry_run=dry_run,
    )

    output = [
        {
            "event_id": h.event_id,
            "fault_class": h.spec.fault_class.value,
            "target": h.spec.target,
            "dry_run": dry_run,
            "inject_cmds": [" ".join(c) for c in h.inject_cmds],
            "cleanup_cmds": [" ".join(c) for c in h.cleanup_cmds],
        }
        for h in handles
    ]
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
