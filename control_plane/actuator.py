"""Safe, reversible remediation actuator for NEXUS control plane."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from schemas.commands import (
    BASELINE_SERVICE_CAPS,
    CommandRunner,
    SubprocessRunner,
    container_name,
)
from schemas.models import ActionType, RemediationAction


class PolicyTransport(Protocol):
    """HTTP transport abstraction for reading and updating service runtime policies."""

    def get_policy(self) -> dict[str, Any]: ...
    def set_policy(self, policy: dict[str, Any]) -> dict[str, Any]: ...
    def set_compute_policy(self, policy: dict[str, Any]) -> dict[str, Any]: ...


class HttpPolicyTransport:
    """Real HTTP policy client talking to gateway's /_policy endpoints."""

    def __init__(self, base_url: str = "http://127.0.0.1:8080", timeout_sec: float = 2.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = timeout_sec

    def get_policy(self) -> dict[str, Any]:
        resp = httpx.get(f"{self.base_url}/_policy", timeout=self.timeout_sec)
        resp.raise_for_status()
        return resp.json()

    def set_policy(self, policy: dict[str, Any]) -> dict[str, Any]:
        resp = httpx.post(f"{self.base_url}/_policy", json=policy, timeout=self.timeout_sec)
        resp.raise_for_status()
        return resp.json()

    def set_compute_policy(self, policy: dict[str, Any]) -> dict[str, Any]:
        resp = httpx.post(f"{self.base_url}/_policy/compute", json=policy, timeout=self.timeout_sec)
        resp.raise_for_status()
        return resp.json()


@dataclass
class ActionExecutionHandle:
    """Snapshot required to cleanly roll back an executed remediation action."""

    action: RemediationAction
    reversible: bool
    pre_gateway_policy: dict[str, Any] | None = None
    pre_compute_policy: dict[str, Any] | None = None
    rollback_cmd: list[str] | None = None
    rolled_back: bool = False


@dataclass
class Actuator:
    """Executes bounded, reversible remediation actions with before-state snapshots."""

    policy_client: PolicyTransport = field(default_factory=HttpPolicyTransport)
    runner: CommandRunner = field(default_factory=SubprocessRunner)
    dry_run: bool = False
    allowed_services: frozenset[str] = field(default_factory=lambda: frozenset(BASELINE_SERVICE_CAPS))

    def execute(self, action: RemediationAction) -> ActionExecutionHandle:
        """Apply ``action`` and return an ``ActionExecutionHandle`` for verification/rollback."""
        if action.action_type == ActionType.ABSTAIN:
            return ActionExecutionHandle(action=action, reversible=False)

        if action.action_type in {
            ActionType.SHED_LOAD,
            ActionType.ENABLE_CACHE_FALLBACK,
            ActionType.OPEN_CIRCUIT_BREAKER,
            ActionType.TUNE_TIMEOUTS,
        }:
            return self._execute_policy_action(action)

        if action.action_type == ActionType.RESTORE_CPU_QUOTA:
            svc = action.target
            if svc not in self.allowed_services:
                raise ValueError(f"Unknown service target: {svc}")
            pre_cpus = BASELINE_SERVICE_CAPS.get(svc, {"cpus": "0.5"})["cpus"]
            target_cpus = str(action.params.get("cpus", pre_cpus))
            if not self.dry_run:
                self.runner.run(["docker", "update", "--cpus", target_cpus, container_name(svc)])
            return ActionExecutionHandle(
                action=action,
                reversible=True,
                rollback_cmd=["docker", "update", "--cpus", pre_cpus, container_name(svc)],
            )

        if action.action_type == ActionType.RESTART_SERVICE:
            svc = action.target
            if svc not in self.allowed_services:
                raise ValueError(f"Unknown service target: {svc}")
            if not self.dry_run:
                self.runner.run(["docker", "compose", "restart", svc])
            return ActionExecutionHandle(action=action, reversible=False)

        raise ValueError(f"Unsupported action_type: {action.action_type}")

    def _execute_policy_action(self, action: RemediationAction) -> ActionExecutionHandle:
        if self.dry_run:
            return ActionExecutionHandle(action=action, reversible=True, pre_gateway_policy={})

        pre = self.policy_client.get_policy()
        updated = dict(pre)

        if action.action_type == ActionType.SHED_LOAD:
            updated["max_rps"] = float(action.params.get("max_rps", 18.0))
            self.policy_client.set_policy(updated)
            return ActionExecutionHandle(action=action, reversible=True, pre_gateway_policy=pre)

        if action.action_type == ActionType.ENABLE_CACHE_FALLBACK:
            updated["read_cache_fallback"] = bool(action.params.get("enabled", True))
            self.policy_client.set_policy(updated)
            return ActionExecutionHandle(action=action, reversible=True, pre_gateway_policy=pre)

        if action.action_type == ActionType.OPEN_CIRCUIT_BREAKER:
            updated["circuit_breaker_open"] = bool(action.params.get("open", True))
            if "read_cache_fallback" in action.params:
                updated["read_cache_fallback"] = bool(action.params["read_cache_fallback"])
            self.policy_client.set_policy(updated)
            return ActionExecutionHandle(action=action, reversible=True, pre_gateway_policy=pre)

        # TUNE_TIMEOUTS
        if action.target == "compute":
            comp_pol = {
                "storage_timeout_ms": float(action.params.get("timeout_ms", 450.0)),
                "retries": int(action.params.get("retries", 0)),
            }
            self.policy_client.set_compute_policy(comp_pol)
            return ActionExecutionHandle(
                action=action,
                reversible=True,
                pre_compute_policy={"storage_timeout_ms": 700.0, "retries": 1},
            )

        if "auth_timeout_ms" in action.params:
            updated["auth_timeout_ms"] = float(action.params["auth_timeout_ms"])
        if "compute_timeout_ms" in action.params:
            updated["compute_timeout_ms"] = float(action.params["compute_timeout_ms"])
        if "retries" in action.params:
            updated["retries"] = int(action.params["retries"])
        self.policy_client.set_policy(updated)
        return ActionExecutionHandle(action=action, reversible=True, pre_gateway_policy=pre)

    def rollback(self, handle: ActionExecutionHandle) -> bool:
        """Revert a reversible action back to its captured pre-action state."""
        if handle.rolled_back or not handle.reversible:
            return False
        if not self.dry_run:
            if handle.pre_gateway_policy is not None:
                self.policy_client.set_policy(handle.pre_gateway_policy)
            if handle.pre_compute_policy is not None:
                self.policy_client.set_compute_policy(handle.pre_compute_policy)
            if handle.rollback_cmd is not None:
                self.runner.run(handle.rollback_cmd)
        handle.rolled_back = True
        return True
