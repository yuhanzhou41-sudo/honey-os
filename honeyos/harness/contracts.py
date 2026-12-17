"""Wire contracts shared by the Harness adapter layer.

These dataclasses are the authoritative vocabulary between HoneyOS (task
ownership, permissions, budget, receipts) and a replaceable work-session
harness (task steps, tool results, compaction).  Nothing here holds provider
credentials: the harness receives signed, scoped capabilities instead.

Field names follow the S6-S8/Harness unified plan (TaskEnvelope, Checkpoint,
ToolOutcome, ToolCatalogEntry, TaskEvent).  Values are plain JSON-safe
primitives so a checkpoint or ledger line can be persisted without a custom
serializer.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping


class Lane(str, Enum):
    """Who pays for a task run and who owns its result."""

    USER = "user"
    HONEY = "honey"
    SHARED = "shared"


class TaskPurpose(str, Enum):
    """Why the work session exists.  Ordinary chat is deliberately absent."""

    USER_WORK = "user_work"
    HONEY_AUTONOMY = "honey_autonomy"
    SHARED_TASK = "shared_task"
    STUDY = "study"


class TaskState(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"
    ABANDONED = "abandoned"


TERMINAL_STATES = frozenset(
    {TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELED, TaskState.ABANDONED}
)


class CheckpointState(str, Enum):
    RESUMABLE = "resumable"
    TERMINAL = "terminal"
    NEEDS_RECHECK = "needs_recheck"


class ToolStatus(str, Enum):
    SUCCESS = "success"
    FAILURE = "failure"
    # The call left the machine and the outcome is not confirmed yet.  A caller
    # must reconcile before retrying a write; never blind-retry.
    UNKNOWN = "unknown"


class ReceiptKind(str, Enum):
    MODEL = "model"
    TOOL = "tool"
    COMPACTION = "compaction"
    SUBAGENT = "subagent"
    FALLBACK = "fallback"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class BudgetRef:
    """A lane-scoped spend ceiling copied into the envelope at issuance."""

    lane: Lane
    max_requests: int
    max_tokens: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane": self.lane.value,
            "max_requests": self.max_requests,
            "max_tokens": self.max_tokens,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "BudgetRef":
        return cls(
            lane=Lane(payload["lane"]),
            max_requests=int(payload["max_requests"]),
            max_tokens=int(payload["max_tokens"]),
        )


@dataclass(frozen=True)
class TaskEnvelope:
    """Server-issued description of one work session.

    ``owner`` is authoritative: a harness, tool or plugin may never widen it.
    Child tasks inherit ``root_id``, owner, lane and budget scope.
    """

    task_id: str
    root_id: str
    owner: str
    lane: Lane
    purpose: TaskPurpose
    capabilities: tuple[str, ...]
    context_scope: tuple[str, ...]
    budget: BudgetRef
    idempotency_key: str
    parent_task_id: str | None = None
    deadline: str | None = None
    permission_revision: int = 1
    budget_revision: int = 1
    created_at: str = field(default_factory=lambda: iso(utc_now()))

    def allows(self, capability: str) -> bool:
        return capability in self.capabilities

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "root_id": self.root_id,
            "owner": self.owner,
            "lane": self.lane.value,
            "purpose": self.purpose.value,
            "capabilities": list(self.capabilities),
            "context_scope": list(self.context_scope),
            "budget": self.budget.to_dict(),
            "idempotency_key": self.idempotency_key,
            "parent_task_id": self.parent_task_id,
            "deadline": self.deadline,
            "permission_revision": self.permission_revision,
            "budget_revision": self.budget_revision,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "TaskEnvelope":
        return cls(
            task_id=payload["task_id"],
            root_id=payload["root_id"],
            owner=payload["owner"],
            lane=Lane(payload["lane"]),
            purpose=TaskPurpose(payload["purpose"]),
            capabilities=tuple(payload.get("capabilities") or ()),
            context_scope=tuple(payload.get("context_scope") or ()),
            budget=BudgetRef.from_dict(payload["budget"]),
            idempotency_key=payload["idempotency_key"],
            parent_task_id=payload.get("parent_task_id"),
            deadline=payload.get("deadline"),
            permission_revision=int(payload.get("permission_revision", 1)),
            budget_revision=int(payload.get("budget_revision", 1)),
            created_at=payload.get("created_at") or iso(utc_now()),
        )


@dataclass(frozen=True)
class Checkpoint:
    """Opaque resume reference plus the state needed to re-validate it.

    A checkpoint never carries credentials, provider tokens or raw memory.  On
    resume the runtime re-checks permission/budget revisions and refuses to
    revive scopes that were revoked after the checkpoint was written.
    """

    checkpoint_id: str
    task_id: str
    adapter_id: str
    provider_id: str
    resume_ref: str
    phase: str
    confirmed_receipt_ids: tuple[str, ...]
    pending_message_cursor: int
    permission_revision: int
    budget_revision: int
    state: CheckpointState
    created_at: str
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "task_id": self.task_id,
            "adapter_id": self.adapter_id,
            "provider_id": self.provider_id,
            "resume_ref": self.resume_ref,
            "phase": self.phase,
            "confirmed_receipt_ids": list(self.confirmed_receipt_ids),
            "pending_message_cursor": self.pending_message_cursor,
            "permission_revision": self.permission_revision,
            "budget_revision": self.budget_revision,
            "state": self.state.value,
            "created_at": self.created_at,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Checkpoint":
        return cls(
            checkpoint_id=payload["checkpoint_id"],
            task_id=payload["task_id"],
            adapter_id=payload["adapter_id"],
            provider_id=payload["provider_id"],
            resume_ref=payload["resume_ref"],
            phase=payload["phase"],
            confirmed_receipt_ids=tuple(payload.get("confirmed_receipt_ids") or ()),
            pending_message_cursor=int(payload.get("pending_message_cursor", 0)),
            permission_revision=int(payload.get("permission_revision", 1)),
            budget_revision=int(payload.get("budget_revision", 1)),
            state=CheckpointState(payload.get("state", CheckpointState.RESUMABLE.value)),
            created_at=payload.get("created_at") or iso(utc_now()),
            note=payload.get("note") or "",
        )


@dataclass(frozen=True)
class ToolOutcome:
    """Typed result of one authorized tool call."""

    action_id: str
    tool_id: str
    status: ToolStatus
    source: str
    receipt_id: str
    result: dict[str, Any] = field(default_factory=dict)
    artifact_refs: tuple[str, ...] = ()
    error_class: str = ""
    started_at: str = ""
    finished_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "tool_id": self.tool_id,
            "status": self.status.value,
            "source": self.source,
            "receipt_id": self.receipt_id,
            "result": self.result,
            "artifact_refs": list(self.artifact_refs),
            "error_class": self.error_class,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass(frozen=True)
class ToolCatalogEntry:
    """One discoverable tool, regardless of whether it comes from DSH, MCP
    or a native Skill.  Stable ID deduplicates the three sources."""

    stable_id: str
    version: str
    source: str
    adapter_type: str
    risk: str
    capabilities: tuple[str, ...] = ()
    scope: tuple[str, ...] = ()
    schema: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    license: str = ""
    checksum: str = ""
    cost_hint: str = ""
    network: bool = False
    writes: bool = False
    external_effects: bool = False
    installed: bool = False
    enabled: bool = False
    approved_fingerprint: str = ""
    grant_refs: tuple[str, ...] = ()

    def fingerprint(self) -> str:
        """Version + permission surface.  Any change demands new approval."""

        return digest(
            {
                "stable_id": self.stable_id,
                "version": self.version,
                "capabilities": sorted(self.capabilities),
                "scope": sorted(self.scope),
                "network": self.network,
                "writes": self.writes,
                "external_effects": self.external_effects,
                "checksum": self.checksum,
            }
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "stable_id": self.stable_id,
            "version": self.version,
            "source": self.source,
            "adapter_type": self.adapter_type,
            "risk": self.risk,
            "capabilities": list(self.capabilities),
            "scope": list(self.scope),
            "schema": self.schema,
            "description": self.description,
            "license": self.license,
            "checksum": self.checksum,
            "cost_hint": self.cost_hint,
            "network": self.network,
            "writes": self.writes,
            "external_effects": self.external_effects,
            "installed": self.installed,
            "enabled": self.enabled,
            "approved_fingerprint": self.approved_fingerprint,
            "grant_refs": list(self.grant_refs),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ToolCatalogEntry":
        return cls(
            stable_id=payload["stable_id"],
            version=payload["version"],
            source=payload["source"],
            adapter_type=payload["adapter_type"],
            risk=payload.get("risk") or "medium",
            capabilities=tuple(payload.get("capabilities") or ()),
            scope=tuple(payload.get("scope") or ()),
            schema=dict(payload.get("schema") or {}),
            description=payload.get("description") or "",
            license=payload.get("license") or "",
            checksum=payload.get("checksum") or "",
            cost_hint=payload.get("cost_hint") or "",
            network=bool(payload.get("network")),
            writes=bool(payload.get("writes")),
            external_effects=bool(payload.get("external_effects")),
            installed=bool(payload.get("installed")),
            enabled=bool(payload.get("enabled")),
            approved_fingerprint=payload.get("approved_fingerprint") or "",
            grant_refs=tuple(payload.get("grant_refs") or ()),
        )


@dataclass(frozen=True)
class TaskEvent:
    """Consumer-facing fact.  Consumers must be idempotent on ``event_id``."""

    event_id: str
    kind: str
    source: str
    owner: str
    task_id: str
    occurred_at: str
    payload: dict[str, Any] = field(default_factory=dict)
    receipt_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "kind": self.kind,
            "source": self.source,
            "owner": self.owner,
            "task_id": self.task_id,
            "occurred_at": self.occurred_at,
            "payload": self.payload,
            "receipt_ids": list(self.receipt_ids),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "TaskEvent":
        return cls(
            event_id=payload["event_id"],
            kind=payload["kind"],
            source=payload["source"],
            owner=payload["owner"],
            task_id=payload["task_id"],
            occurred_at=payload.get("occurred_at") or iso(utc_now()),
            payload=dict(payload.get("payload") or {}),
            receipt_ids=tuple(payload.get("receipt_ids") or ()),
        )


def new_id(prefix: str) -> str:
    """Random, server-side identity.  Models never mint these."""

    import uuid

    return f"{prefix}_{uuid.uuid4().hex}"


__all__ = [
    "BudgetRef",
    "Checkpoint",
    "CheckpointState",
    "Lane",
    "ReceiptKind",
    "TERMINAL_STATES",
    "TaskEnvelope",
    "TaskEvent",
    "TaskPurpose",
    "TaskState",
    "ToolCatalogEntry",
    "ToolOutcome",
    "ToolStatus",
    "canonical_json",
    "digest",
    "iso",
    "new_id",
    "utc_now",
]
