"""Shared container/command runner abstractions for NEXUS planes."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Protocol

CONTAINER_PREFIX = "nexus-"

# Matches docker-compose.yml baseline resource caps for clean restoration.
BASELINE_SERVICE_CAPS: dict[str, dict[str, str]] = {
    "gateway": {"cpus": "1.0", "memory": "160m"},
    "auth": {"cpus": "0.75", "memory": "128m"},
    "compute": {"cpus": "0.75", "memory": "128m"},
    "storage": {"cpus": "0.75", "memory": "128m"},
}


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    """Protocol for executing host/container commands (injectable for tests)."""

    def run(self, argv: list[str], check: bool = True) -> CommandResult: ...


class SubprocessRunner:
    """Real subprocess command runner."""

    def run(self, argv: list[str], check: bool = True) -> CommandResult:
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"Command failed ({proc.returncode}): {' '.join(argv)}\nstderr={proc.stderr.strip()}"
            )
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)


def container_name(service: str) -> str:
    return f"{CONTAINER_PREFIX}{service}"
