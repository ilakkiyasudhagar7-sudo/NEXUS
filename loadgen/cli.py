"""CLI entry point for NEXUS deterministic traffic generator."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from loadgen.runner import format_summary_table, run_loadgen
from schemas.models import ExperimentConfig, WorkloadConfig, WorkloadProfile


def main() -> None:
    parser = argparse.ArgumentParser(description="NEXUS deterministic load generator")
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--config", type=Path, help="Experiment YAML config path")
    parser.add_argument("--profile", choices=[p.value for p in WorkloadProfile], default="steady")
    parser.add_argument("--base-rps", type=float, default=15.0)
    parser.add_argument("--peak-rps", type=float, default=None)
    parser.add_argument("--spike-start", type=int, default=None)
    parser.add_argument("--spike-duration", type=int, default=None)
    parser.add_argument("--duration", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--format", choices=["json", "table"], default="json")
    args = parser.parse_args()

    if args.config is not None:
        exp = ExperimentConfig.from_yaml(args.config)
        workload = exp.workload
        seed = exp.seed
        duration = exp.duration_sec
        label = exp.experiment_id
    else:
        if args.duration <= 0:
            parser.error("--duration must be > 0")
        workload = WorkloadConfig(
            profile=WorkloadProfile(args.profile),
            base_rps=args.base_rps,
            peak_rps=args.peak_rps,
            spike_start_sec=args.spike_start,
            spike_duration_sec=args.spike_duration,
        )
        seed = args.seed
        duration = args.duration
        label = args.profile

    summary = asyncio.run(
        run_loadgen(
            base_url=args.url,
            workload=workload,
            seed=seed,
            duration_sec=duration,
            output_jsonl=args.out,
        )
    )
    if args.format == "table":
        print(format_summary_table(summary, label=label))
    else:
        print(json.dumps(summary.__dict__, indent=2))


if __name__ == "__main__":
    main()
