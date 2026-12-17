"""Deterministic doubles for the harness gate tests.

They exercise the real gating path (signed action token, lane budget, effect
policy) while never touching the network, a provider account or a real tool.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from honeyos.harness.contracts import TaskEnvelope, ToolStatus
from honeyos.harness.identity import IdentityAuthority, IdentityError
from honeyos.harness.policy import gate_tool_effect
from honeyos.harness.runtime import ModelResult, ToolCallResult


class ToolPermissionDenied(RuntimeError):
    pass


@dataclass
class FakeModelGateway:
    """Counts requests and returns scripted token usage."""

    provider_id: str = "fake-provider"
    authority: IdentityAuthority | None = None
    fail: bool = False
    default_tokens_in: int = 100
    default_tokens_out: int = 40
    requests: list[dict[str, Any]] = field(default_factory=list)

    @property
    def calls(self) -> int:
        return len(self.requests)

    def complete(
        self,
        envelope: TaskEnvelope,
        request: dict[str, Any],
        *,
        action_token: str,
        action_id: str,
    ) -> ModelResult:
        if self.authority is not None:
            self.authority.verify_action(
                action_token,
                task_id=envelope.task_id,
                action_id=action_id,
                capability="model:request",
            )
        self.requests.append(
            {
                "task_id": envelope.task_id,
                "owner": envelope.owner,
                "lane": envelope.lane.value,
                "account": request.get("account"),
                "purpose": request.get("purpose"),
                "tokens_in": int(request.get("tokens_in") or self.default_tokens_in),
                "tokens_out": int(request.get("tokens_out") or self.default_tokens_out),
            }
        )
        if self.fail:
            raise RuntimeError("simulated provider outage")
        return ModelResult(
            tokens_in=int(request.get("tokens_in") or self.default_tokens_in),
            tokens_out=int(request.get("tokens_out") or self.default_tokens_out),
            provider_id=self.provider_id,
        )


@dataclass
class FakeToolExecutor:
    """Executes registered fake tools behind the real permission gate."""

    authority: IdentityAuthority | None = None
    handlers: Mapping[str, Callable[[dict[str, Any]], dict[str, Any]]] = field(
        default_factory=dict
    )
    workspace_roots: tuple[str, ...] = ()
    deny_consent_effects: bool = True
    calls: list[dict[str, Any]] = field(default_factory=list)

    def execute(
        self,
        *,
        envelope: TaskEnvelope,
        action_token: str,
        action_id: str,
        capability: str,
        tool_id: str,
        arguments: dict[str, Any],
        unattended: bool,
    ) -> ToolCallResult:
        if self.authority is not None:
            claims = self.authority.verify_action(
                action_token,
                task_id=envelope.task_id,
                action_id=action_id,
                capability=capability,
            )
            if claims.owner != envelope.owner:
                raise IdentityError("action token owner does not match the task owner")
        if self.deny_consent_effects:
            denial = gate_tool_effect(
                tool_id,
                arguments,
                unattended=unattended,
                workspace_roots=self.workspace_roots,
            )
            if denial:
                raise ToolPermissionDenied(denial)
        self.calls.append(
            {
                "task_id": envelope.task_id,
                "owner": envelope.owner,
                "lane": envelope.lane.value,
                "tool_id": tool_id,
                "arguments": dict(arguments),
            }
        )
        handler = self.handlers.get(tool_id)
        result = handler(dict(arguments)) if handler else {"ok": True, "tool": tool_id}
        return ToolCallResult(
            status=ToolStatus.SUCCESS,
            result=dict(result),
            source="fake",
        )

    def call_count(self, tool_id: str | None = None) -> int:
        if tool_id is None:
            return len(self.calls)
        return sum(1 for call in self.calls if call["tool_id"] == tool_id)


def fixed_usage(requests: int, tokens_in: int, tokens_out: int):
    from honeyos.harness.accounting import Usage

    return Usage(requests=requests, tokens_in=tokens_in, tokens_out=tokens_out)


__all__: Sequence[str] = [
    "FakeModelGateway",
    "FakeToolExecutor",
    "ToolPermissionDenied",
    "fixed_usage",
]
