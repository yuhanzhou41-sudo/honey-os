"""Harness runtime: the single top-level orchestrator for work sessions.

The runtime is the only place that (a) admits a task, (b) checks the lane
budget, (c) issues per-action capability tokens, (d) calls the model gateway or
tool executor, and (e) writes receipts.  Adapters never call providers or
tools directly, so every paid or externally visible call has exactly one
gated send point.

Lifecycle: create -> start -> step* -> (pause | resume)* -> completed |
failed | canceled | abandoned.  State, adapter plan and checkpoint are
persisted so a process restart resumes from the last confirmed checkpoint
instead of re-executing confirmed steps.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from honeyos.harness.accounting import (
    BudgetBook,
    BudgetCaps,
    BudgetExhausted,
    Receipt,
    ReceiptLedger,
    Usage,
)
from honeyos.harness.contracts import (
    Checkpoint,
    CheckpointState,
    Lane,
    ReceiptKind,
    TERMINAL_STATES,
    TaskEnvelope,
    TaskEvent,
    TaskPurpose,
    TaskState,
    ToolOutcome,
    ToolStatus,
    iso,
    new_id,
    utc_now,
)
from honeyos.harness.checkpoints import CheckpointStore, resume_blockers
from honeyos.harness.catalog import CatalogDenied, ToolCatalog
from honeyos.harness.events import EventBus
from honeyos.harness.adapter import (
    FakeHarnessAdapter,
    HarnessAction,
    HarnessAdapter,
    HarnessContext,
    HarnessUnavailable,
)
from honeyos.harness.identity import IdentityAuthority, IdentityError
from honeyos.harness.session import ArtifactStore, WorkSession
from honeyos.harness.store import atomic_write_json, ensure_dir, read_json


class AdmissionRejected(RuntimeError):
    """A task may not start under the current ownership/concurrency rules."""


class TaskNotFound(KeyError):
    pass


class ModelGateway(Protocol):
    def complete(
        self,
        envelope: TaskEnvelope,
        request: dict[str, Any],
        *,
        action_token: str,
        action_id: str,
    ) -> "ModelResult": ...


class ToolExecutor(Protocol):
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
    ) -> "ToolCallResult": ...


@dataclass(frozen=True)
class ModelResult:
    tokens_in: int
    tokens_out: int
    status: ToolStatus = ToolStatus.SUCCESS
    provider_id: str = ""
    error_class: str = ""

    @property
    def cost_tokens(self) -> int:
        return max(0, self.tokens_in) + max(0, self.tokens_out)


@dataclass(frozen=True)
class ToolCallResult:
    status: ToolStatus
    result: dict[str, Any] = field(default_factory=dict)
    source: str = "native"
    artifact_refs: tuple[str, ...] = ()
    error_class: str = ""
    cost_tokens: int = 0
    cost_micros: int = 0


@dataclass
class TaskRecord:
    envelope: TaskEnvelope
    token: str
    state: TaskState = TaskState.PENDING
    adapter_id: str = "fake"
    checkpoint_id: str | None = None
    pause_reason: str = ""
    error: str = ""
    pending_reconcile: tuple[str, str] | None = None
    shared_consents: tuple[str, ...] = ()
    created_at: str = field(default_factory=lambda: iso(utc_now()))
    updated_at: str = field(default_factory=lambda: iso(utc_now()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "envelope": self.envelope.to_dict(),
            "token": self.token,
            "state": self.state.value,
            "adapter_id": self.adapter_id,
            "checkpoint_id": self.checkpoint_id,
            "pause_reason": self.pause_reason,
            "error": self.error,
            "pending_reconcile": list(self.pending_reconcile) if self.pending_reconcile else None,
            "shared_consents": list(self.shared_consents),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "TaskRecord":
        pending = payload.get("pending_reconcile")
        return cls(
            envelope=TaskEnvelope.from_dict(payload["envelope"]),
            token=payload["token"],
            state=TaskState(payload.get("state", TaskState.PENDING.value)),
            adapter_id=payload.get("adapter_id") or "fake",
            checkpoint_id=payload.get("checkpoint_id"),
            pause_reason=payload.get("pause_reason") or "",
            error=payload.get("error") or "",
            pending_reconcile=(str(pending[0]), str(pending[1])) if pending else None,
            shared_consents=tuple(payload.get("shared_consents") or ()),
            created_at=payload.get("created_at") or iso(utc_now()),
            updated_at=payload.get("updated_at") or iso(utc_now()),
        )


@dataclass(frozen=True)
class StepOutcome:
    task_id: str
    kind: str
    state: TaskState
    detail: str = ""
    receipt_id: str = ""


class _ActionPlanStore:
    """Persist the adapter plan so a restart can rebuild the same work step."""

    def __init__(self, base: Path) -> None:
        self._dir = Path(base) / "tasks"

    def _path(self, task_id: str) -> Path:
        return self._dir / f"{task_id}.json"

    def save(self, record: TaskRecord, plan: Mapping[str, Any] | None) -> None:
        payload = {"record": record.to_dict(), "adapter_spec": dict(plan or {})}
        atomic_write_json(self._path(record.envelope.task_id), payload)

    def load(self, task_id: str) -> tuple[TaskRecord, dict[str, Any]] | None:
        payload = read_json(self._path(task_id))
        if not payload:
            return None
        return (
            TaskRecord.from_dict(payload["record"]),
            dict(payload.get("adapter_spec") or {}),
        )

    def list(self) -> list[TaskRecord]:
        records: list[TaskRecord] = []
        if not self._dir.exists():
            return records
        for path in sorted(self._dir.glob("*.json")):
            payload = read_json(path)
            if payload and payload.get("record"):
                records.append(TaskRecord.from_dict(payload["record"]))
        return records


class HarnessRuntime:
    def __init__(
        self,
        base: Path,
        *,
        model_gateway: ModelGateway,
        tool_executor: ToolExecutor,
        caps: Mapping[Lane, BudgetCaps] | None = None,
        authority: IdentityAuthority | None = None,
        ledger: ReceiptLedger | None = None,
        checkpoints: CheckpointStore | None = None,
        events: EventBus | None = None,
        artifacts: ArtifactStore | None = None,
        sessions: WorkSession | None = None,
        catalog: ToolCatalog | None = None,
        message_inbox: Any | None = None,
        budget_book: BudgetBook | None = None,
        max_concurrent_honey_tasks: int = 1,
        clock: Callable[[], Any] = utc_now,
    ) -> None:
        self.base = ensure_dir(Path(base))
        self.authority = authority or IdentityAuthority(self.base)
        self.ledger = ledger or ReceiptLedger(self.base)
        self.checkpoints = checkpoints or CheckpointStore(self.base)
        self.events = events or EventBus(self.base)
        self.artifacts = artifacts or ArtifactStore(self.base)
        self.sessions = sessions or WorkSession(self.artifacts)
        self.catalog = catalog
        self.model_gateway = model_gateway
        self.tool_executor = tool_executor
        self.message_inbox = message_inbox
        self.clock = clock
        self.plans = _ActionPlanStore(self.base)
        lane_caps = dict(caps or {})
        lane_caps.setdefault(Lane.USER, BudgetCaps(max_requests=200, max_tokens=1_000_000))
        lane_caps.setdefault(Lane.HONEY, BudgetCaps(max_requests=40, max_tokens=120_000))
        lane_caps.setdefault(Lane.SHARED, BudgetCaps(max_requests=40, max_tokens=120_000))
        self.budget = budget_book or BudgetBook(
            self.ledger,
            lane_caps,
            max_concurrent_honey_tasks=max_concurrent_honey_tasks,
        )
        self._records: dict[str, TaskRecord] = {}
        self._adapters: dict[str, HarnessAdapter] = {}
        self._plans: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # creation and admission
    # ------------------------------------------------------------------
    def create_task(
        self,
        *,
        owner: str,
        lane: Lane,
        purpose: TaskPurpose,
        capabilities: Sequence[str],
        context_scope: Sequence[str],
        max_requests: int,
        max_tokens: int,
        idempotency_key: str,
        adapter_plan: Mapping[str, Any] | None = None,
        parent_task_id: str | None = None,
        deadline: str | None = None,
        shared_consents: Sequence[str] = (),
        permission_revision: int = 1,
        budget_revision: int = 1,
    ) -> TaskRecord:
        existing = self._find_by_idempotency(idempotency_key)
        if existing is not None:
            return existing
        root_id = parent_task_id or new_id("root")
        parent = None
        if parent_task_id:
            parent = self.get(parent_task_id)
            if owner != parent.envelope.owner:
                raise IdentityError("child task must inherit the parent owner")
            if max_tokens > parent.envelope.budget.max_tokens:
                raise IdentityError("child task cannot exceed the parent token budget")
            root_id = parent.envelope.root_id
            token = self.authority.derive_child(
                parent.token,
                task_id=new_id("task"),
                capabilities=capabilities,
                budget_tokens=max_tokens,
                budget_requests=max_requests,
            )
        else:
            token = self.authority.issue(
                task_id=new_id("task"),
                root_id=root_id,
                owner=owner,
                lane=lane,
                purpose=purpose,
                capabilities=capabilities,
                budget_tokens=max_tokens,
                budget_requests=max_requests,
                permission_revision=permission_revision,
                budget_revision=budget_revision,
            )
        claims = self.authority.verify(token)
        if claims.owner != owner:
            raise IdentityError("issued task identity does not match owner")
        envelope = TaskEnvelope(
            task_id=claims.task_id,
            root_id=claims.root_id,
            owner=claims.owner,
            lane=lane,
            purpose=purpose,
            capabilities=tuple(claims.capabilities),
            context_scope=tuple(context_scope),
            budget=_budget_ref(lane, max_requests, max_tokens),
            idempotency_key=idempotency_key,
            parent_task_id=parent_task_id,
            deadline=deadline,
            permission_revision=permission_revision,
            budget_revision=budget_revision,
        )
        record = TaskRecord(
            envelope=envelope,
            token=token,
            adapter_id=str((adapter_plan or {}).get("adapter") or "fake"),
            shared_consents=tuple(shared_consents),
        )
        self._records[envelope.task_id] = record
        self._plans[envelope.task_id] = dict(adapter_plan or {})
        self.plans.save(record, self._plans[envelope.task_id])
        self.events.publish(self._event(record, "task.created", {"purpose": purpose.value}))
        return record

    def _find_by_idempotency(self, key: str) -> TaskRecord | None:
        for record in self.list_tasks():
            if record.envelope.idempotency_key == key:
                return record
        return None

    def list_tasks(self) -> list[TaskRecord]:
        if not self._records:
            for record in self.plans.list():
                self._records[record.envelope.task_id] = record
        return sorted(self._records.values(), key=lambda item: item.created_at)

    def get(self, task_id: str) -> TaskRecord:
        record = self._records.get(task_id)
        if record is not None:
            return record
        loaded = self.plans.load(task_id)
        if loaded is None:
            raise TaskNotFound(task_id)
        record, plan = loaded
        self._records[task_id] = record
        self._plans[task_id] = plan
        return record

    def _admit(self, record: TaskRecord) -> None:
        envelope = record.envelope
        if envelope.lane is Lane.HONEY:
            active = [
                item
                for item in self.list_tasks()
                if item.envelope.lane is Lane.HONEY
                and item.state is TaskState.RUNNING
                and item.envelope.task_id != envelope.task_id
            ]
            if len(active) >= self.budget.max_concurrent_honey_tasks:
                raise AdmissionRejected(
                    "Honey lane already has an active task; user lane is unaffected"
                )
        if envelope.lane is Lane.SHARED:
            consents = set(record.shared_consents)
            if not {"user", "honey"} <= consents:
                raise AdmissionRejected(
                    "shared task requires both owner consents before execution"
                )

    # ------------------------------------------------------------------
    # adapter wiring
    # ------------------------------------------------------------------
    def _build_adapter(self, record: TaskRecord) -> HarnessAdapter:
        plan = self._plans.get(record.envelope.task_id) or {}
        adapter_kind = str(plan.get("adapter") or record.adapter_id or "fake")
        if adapter_kind == "fake":
            script = plan.get("script") or [{"kind": "complete"}]
            return FakeHarnessAdapter(script=list(script))
        raise HarnessUnavailable(f"adapter {adapter_kind} is not available")

    def _context(self, record: TaskRecord, history: Sequence[Mapping[str, Any]] = ()) -> HarnessContext:
        return self.sessions.build(
            record.envelope,
            history=history,
            revoked_scopes=self._revoked_scopes(record),
        )

    def _revoked_scopes(self, record: TaskRecord) -> tuple[str, ...]:
        plan = self._plans.get(record.envelope.task_id) or {}
        return tuple(plan.get("revoked_scopes") or ())

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def start(
        self,
        task_id: str,
        *,
        adapter: HarnessAdapter | None = None,
        history: Sequence[Mapping[str, Any]] = (),
    ) -> TaskRecord:
        record = self.get(task_id)
        if record.state is TaskState.RUNNING:
            return record
        if record.state in TERMINAL_STATES:
            raise AdmissionRejected(f"task is already {record.state.value}")
        self._admit(record)
        self.authority.verify(record.token, expected_owner=record.envelope.owner)
        work_adapter = adapter or self._build_adapter(record)
        context = self._context(record, history)
        work_adapter.start(record.envelope, context)
        self._adapters[task_id] = work_adapter
        record.state = TaskState.RUNNING
        record.updated_at = iso(utc_now())
        self._persist(record)
        self.events.publish(self._event(record, "task.started", {"adapter": record.adapter_id}))
        return record

    def pause(self, task_id: str, *, reason: str = "user") -> TaskRecord:
        record = self.get(task_id)
        if record.state in TERMINAL_STATES:
            return record
        adapter = self._adapters.get(task_id)
        resume_ref = adapter.pause(task_id) if adapter is not None else "step:0"
        checkpoint = self._write_checkpoint(record, resume_ref=resume_ref, phase="paused", note=reason)
        record.state = TaskState.PAUSED
        record.pause_reason = reason
        record.checkpoint_id = checkpoint.checkpoint_id
        record.updated_at = iso(utc_now())
        self._persist(record)
        self.events.publish(self._event(record, "task.paused", {"reason": reason}))
        return record

    def resume(
        self,
        task_id: str,
        *,
        history: Sequence[Mapping[str, Any]] = (),
    ) -> TaskRecord:
        record = self.get(task_id)
        if record.state is TaskState.RUNNING:
            return record
        if record.state in TERMINAL_STATES:
            raise AdmissionRejected(f"task is already {record.state.value}")
        if record.pending_reconcile is not None:
            raise AdmissionRejected(
                "an unknown tool outcome must be reconciled before resuming"
            )
        checkpoint = self.checkpoints.load(task_id)
        availability = self.budget.availability(record.envelope.lane)
        blockers = (
            resume_blockers(
                checkpoint,
                permission_revision=record.envelope.permission_revision,
                budget_revision=record.envelope.budget_revision,
                remaining_requests=availability.remaining.requests,
                remaining_tokens=availability.remaining.tokens,
                revoked_scopes=self._revoked_scopes(record),
                required_scope=record.envelope.context_scope,
            )
            if checkpoint is not None
            else ["no checkpoint to resume"]
        )
        if blockers:
            record.state = TaskState.PAUSED
            record.pause_reason = "; ".join(blockers)
            record.updated_at = iso(utc_now())
            self._persist(record)
            return record
        self._admit(record)
        adapter = self._adapters.get(task_id)
        if adapter is None:
            adapter = self._build_adapter(record)
            adapter.restore(checkpoint, record.envelope, self._context(record, history))
            self._adapters[task_id] = adapter
        record.state = TaskState.RUNNING
        record.pause_reason = ""
        record.updated_at = iso(utc_now())
        self._persist(record)
        self.events.publish(
            self._event(record, "task.resumed", {"checkpoint": checkpoint.checkpoint_id})
        )
        return record

    def cancel(self, task_id: str, *, reason: str = "user") -> TaskRecord:
        record = self.get(task_id)
        adapter = self._adapters.pop(task_id, None)
        if adapter is not None:
            adapter.cancel(task_id)
        record.state = TaskState.CANCELED
        record.pause_reason = reason
        record.updated_at = iso(utc_now())
        self._persist(record)
        self._write_checkpoint(record, resume_ref="", phase="canceled", note=reason, terminal=True)
        self._after_terminal(record)
        self.events.publish(self._event(record, "task.canceled", {"reason": reason}))
        return record

    def abandon(self, task_id: str, *, reason: str = "honey") -> TaskRecord:
        record = self.get(task_id)
        adapter = self._adapters.pop(task_id, None)
        if adapter is not None:
            adapter.cancel(task_id)
        record.state = TaskState.ABANDONED
        record.pause_reason = reason
        record.updated_at = iso(utc_now())
        self._persist(record)
        self._write_checkpoint(record, resume_ref="", phase="abandoned", note=reason, terminal=True)
        self._after_terminal(record)
        self.events.publish(self._event(record, "task.abandoned", {"reason": reason}))
        return record

    def _after_terminal(self, record: TaskRecord) -> None:
        if self.message_inbox is None:
            return
        reminder = self.message_inbox.terminal_reminder(record.envelope.task_id)
        if reminder:
            self.events.publish(
                self._event(record, "message.reminder", {"text": reminder})
            )

    # ------------------------------------------------------------------
    # execution
    # ------------------------------------------------------------------
    def step(self, task_id: str) -> StepOutcome:
        record = self.get(task_id)
        if record.state is not TaskState.RUNNING:
            return StepOutcome(task_id, "skipped", record.state, record.pause_reason)
        adapter = self._adapters.get(task_id)
        if adapter is None:
            return StepOutcome(task_id, "skipped", record.state, "adapter not started")
        action = adapter.next_action()
        if action is None:
            return self._complete(record)
        if record.envelope.deadline and _past_deadline(record.envelope.deadline, self.clock()):
            record.state = TaskState.FAILED
            record.error = "task deadline exceeded"
            record.updated_at = iso(utc_now())
            self._persist(record)
            self._after_terminal(record)
            self.events.publish(self._event(record, "task.failed", {"error": record.error}))
            return StepOutcome(task_id, "failed", record.state, record.error)
        if action.kind == "checkpoint":
            return self._checkpoint(record, adapter, action)
        if action.kind == "complete":
            return self._complete(record)
        if not record.envelope.allows(action.capability):
            return self._fail(record, f"capability {action.capability} is not granted")
        if action.kind == "model_request":
            return self._model_step(record, adapter, action)
        if action.kind == "tool_call":
            return self._tool_step(record, adapter, action)
        return self._fail(record, f"unknown harness action {action.kind}")

    def run(self, task_id: str, *, max_steps: int = 40) -> TaskRecord:
        for _ in range(max_steps):
            record = self.get(task_id)
            if record.state is not TaskState.RUNNING:
                break
            self.step(task_id)
        return self.get(task_id)

    def _model_step(
        self, record: TaskRecord, adapter: HarnessAdapter, action: HarnessAction
    ) -> StepOutcome:
        action_id = new_id("act")
        action_token = self.authority.issue_action(
            record.token, action_id=action_id, capability=action.capability
        )
        request = dict(action.payload)
        request["account"] = _account_ref(record.envelope)
        estimated = int(request.get("tokens_in") or 0) + int(request.get("tokens_out") or 0)
        task_block = self._task_budget_block(record, tokens=estimated, requests=1)
        if task_block:
            return self._pause_for_budget(record, task_block)
        try:
            self.budget.reserve(
                action_id,
                record.envelope.lane,
                tokens=estimated,
                requests=1,
            )
        except BudgetExhausted as exc:
            return self._pause_for_budget(record, str(exc))
        try:
            result = self.model_gateway.complete(
                record.envelope,
                request,
                action_token=action_token,
                action_id=action_id,
            )
        except Exception as exc:  # provider/transport failure is classified, not retried blindly
            self.budget.release(action_id)
            return self._fail(record, f"model gateway error: {type(exc).__name__}")
        finally:
            self.budget.settle(action_id)
        receipt = self.ledger.append(
            Receipt(
                receipt_id=new_id("rcpt"),
                task_id=record.envelope.task_id,
                root_id=record.envelope.root_id,
                owner=record.envelope.owner,
                lane=record.envelope.lane,
                action_id=action_id,
                kind=ReceiptKind.MODEL,
                status=result.status,
                idempotency_key=f"{record.envelope.task_id}:{action_id}",
                tokens_in=result.tokens_in,
                tokens_out=result.tokens_out,
                requests=1,
                cost_micros=0,
                created_at=iso(utc_now()),
                metadata={"provider_id": result.provider_id, "purpose": request.get("purpose")},
            )
        )
        adapter.record(action_id, _outcome_from_model(action_id, result))
        self.events.publish(
            self._event(
                record,
                "model.request",
                {
                    "tokens_in": result.tokens_in,
                    "tokens_out": result.tokens_out,
                    "provider_id": result.provider_id,
                },
                receipt_ids=(receipt.receipt_id,),
            )
        )
        if result.status is not ToolStatus.SUCCESS:
            return self._fail(record, result.error_class or "model request failed", receipt.receipt_id)
        return StepOutcome(record.envelope.task_id, "model", record.state, receipt_id=receipt.receipt_id)

    def _tool_step(
        self, record: TaskRecord, adapter: HarnessAdapter, action: HarnessAction
    ) -> StepOutcome:
        action_id = new_id("act")
        action_token = self.authority.issue_action(
            record.token, action_id=action_id, capability=action.capability
        )
        tool_id = str(action.payload.get("tool_id") or "noop")
        arguments = dict(action.payload.get("arguments") or {})
        simulate = str(action.payload.get("simulate") or "success")
        estimated = int(action.payload.get("cost_tokens") or 0)
        task_block = self._task_budget_block(record, tokens=estimated, requests=1)
        if task_block:
            return self._pause_for_budget(record, task_block)
        try:
            self.budget.reserve(
                action_id, record.envelope.lane, tokens=estimated, requests=1
            )
        except BudgetExhausted as exc:
            return self._pause_for_budget(record, str(exc))
        try:
            if simulate == "unknown":
                call = ToolCallResult(
                    status=ToolStatus.UNKNOWN,
                    result={"note": "external result pending reconciliation"},
                    source=str(action.payload.get("source") or "native"),
                    error_class="unknown_external_result",
                )
            elif simulate == "failure":
                call = ToolCallResult(
                    status=ToolStatus.FAILURE,
                    result={},
                    source=str(action.payload.get("source") or "native"),
                    error_class="tool_reported_failure",
                )
            elif simulate == "exception":
                raise RuntimeError("simulated tool exception")
            else:
                if self.catalog is not None:
                    try:
                        self.catalog.authorize(record.envelope, tool_id, arguments)
                    except CatalogDenied as exc:
                        self.budget.release(action_id)
                        return self._fail(record, f"catalog denied: {exc}")
                call = self.tool_executor.execute(
                    envelope=record.envelope,
                    action_token=action_token,
                    action_id=action_id,
                    capability=action.capability,
                    tool_id=tool_id,
                    arguments=arguments,
                    unattended=record.envelope.lane is not Lane.USER,
                )
        except IdentityError as exc:
            self.budget.release(action_id)
            return self._fail(record, f"tool authorization failed: {exc}")
        except Exception as exc:
            self.budget.release(action_id)
            return self._fail(record, f"tool raised {type(exc).__name__}: {exc}")
        finally:
            self.budget.settle(action_id)
        call = self._externalize_result(record, call)
        receipt = self.ledger.append(
            Receipt(
                receipt_id=new_id("rcpt"),
                task_id=record.envelope.task_id,
                root_id=record.envelope.root_id,
                owner=record.envelope.owner,
                lane=record.envelope.lane,
                action_id=action_id,
                kind=ReceiptKind.TOOL,
                status=call.status,
                idempotency_key=f"{record.envelope.task_id}:{action_id}",
                tokens_in=0,
                tokens_out=0,
                requests=1,
                cost_micros=call.cost_micros,
                created_at=iso(utc_now()),
                metadata={"tool_id": tool_id, "source": call.source},
            )
        )
        outcome = ToolOutcome(
            action_id=action_id,
            tool_id=tool_id,
            status=call.status,
            source=call.source,
            receipt_id=receipt.receipt_id,
            result=call.result,
            artifact_refs=call.artifact_refs,
            error_class=call.error_class,
            finished_at=iso(utc_now()),
        )
        adapter.record(action_id, outcome)
        self.events.publish(
            self._event(
                record,
                "tool.result",
                {"tool_id": tool_id, "status": call.status.value, "source": call.source},
                receipt_ids=(receipt.receipt_id,),
            )
        )
        if call.status is ToolStatus.UNKNOWN:
            record.state = TaskState.PAUSED
            record.pending_reconcile = (action_id, tool_id)
            record.pause_reason = "tool outcome unknown; reconcile before retrying"
            record.updated_at = iso(utc_now())
            checkpoint = self._write_checkpoint(
                record,
                resume_ref=adapter.pause(record.envelope.task_id),
                phase="needs_reconcile",
                note=record.pause_reason,
            )
            record.checkpoint_id = checkpoint.checkpoint_id
            self._persist(record)
            self.events.publish(
                self._event(record, "task.needs_reconcile", {"tool_id": tool_id})
            )
            return StepOutcome(
                record.envelope.task_id, "unknown", record.state, record.pause_reason, receipt.receipt_id
            )
        if call.status is ToolStatus.FAILURE:
            return self._fail(record, call.error_class or "tool failed", receipt.receipt_id)
        return StepOutcome(
            record.envelope.task_id, "tool", record.state, receipt_id=receipt.receipt_id
        )

    def _externalize_result(self, record: TaskRecord, call: ToolCallResult) -> ToolCallResult:
        """Move oversized tool output into the owner-scoped artifact store."""

        if call.status is not ToolStatus.SUCCESS or not call.result:
            return call
        inline_limit = self.sessions.inline_limit
        artifacts = list(call.artifact_refs)
        result: dict[str, Any] = {}
        for key, value in call.result.items():
            if isinstance(value, str) and len(value) > inline_limit:
                ref = self.artifacts.put(
                    value,
                    envelope=record.envelope,
                    scope=f"task:{record.envelope.task_id}",
                    kind="tool_result",
                )
                artifacts.append(ref)
                result[key] = f"[externalized {ref}]"
            else:
                result[key] = value
        return ToolCallResult(
            status=call.status,
            result=result,
            source=call.source,
            artifact_refs=tuple(artifacts),
            error_class=call.error_class,
            cost_tokens=call.cost_tokens,
            cost_micros=call.cost_micros,
        )

    def _checkpoint(
        self, record: TaskRecord, adapter: HarnessAdapter, action: HarnessAction
    ) -> StepOutcome:
        resume_ref = adapter.pause(record.envelope.task_id)
        phase = str(action.payload.get("phase") or "checkpoint")
        checkpoint = self._write_checkpoint(record, resume_ref=resume_ref, phase=phase)
        record.checkpoint_id = checkpoint.checkpoint_id
        record.updated_at = iso(utc_now())
        self._persist(record)
        presented: list[str] = []
        if self.message_inbox is not None:
            presented = [
                message.message_id
                for message in self.message_inbox.present_pending(record.envelope.task_id)
            ]
        self.events.publish(
            self._event(
                record,
                "task.checkpoint",
                {"phase": phase, "checkpoint": checkpoint.checkpoint_id, "presented": presented},
            )
        )
        adapter.record(
            new_id("act"),
            ToolOutcome(
                action_id="",
                tool_id="checkpoint",
                status=ToolStatus.SUCCESS,
                source="harness",
                receipt_id="",
                finished_at=iso(utc_now()),
            ),
        )
        return StepOutcome(record.envelope.task_id, "checkpoint", record.state, phase)

    def _complete(self, record: TaskRecord) -> StepOutcome:
        record.state = TaskState.COMPLETED
        record.updated_at = iso(utc_now())
        self._persist(record)
        self._write_checkpoint(record, resume_ref="", phase="completed", note="", terminal=True)
        self._adapters.pop(record.envelope.task_id, None)
        self._after_terminal(record)
        self.events.publish(self._event(record, "task.completed", {}))
        return StepOutcome(record.envelope.task_id, "completed", record.state)

    def _fail(self, record: TaskRecord, error: str, receipt_id: str = "") -> StepOutcome:
        record.state = TaskState.FAILED
        record.error = error
        record.updated_at = iso(utc_now())
        self._persist(record)
        self._write_checkpoint(record, resume_ref="", phase="failed", note=error, terminal=True)
        self._adapters.pop(record.envelope.task_id, None)
        self._after_terminal(record)
        self.events.publish(self._event(record, "task.failed", {"error": error}))
        return StepOutcome(record.envelope.task_id, "failed", record.state, error, receipt_id)

    def _task_budget_block(
        self, record: TaskRecord, *, tokens: int, requests: int = 1
    ) -> str:
        """Envelope-level ceiling: a child/task cannot exceed its own grant."""

        usage = self.ledger.totals(task_id=record.envelope.task_id)
        if usage.requests + requests > record.envelope.budget.max_requests:
            return "task request budget exhausted"
        if usage.tokens + tokens > record.envelope.budget.max_tokens:
            return "task token budget exhausted"
        return ""

    def _pause_for_budget(self, record: TaskRecord, reason: str) -> StepOutcome:
        record.state = TaskState.PAUSED
        record.pause_reason = reason
        record.updated_at = iso(utc_now())
        adapter = self._adapters.get(record.envelope.task_id)
        checkpoint = self._write_checkpoint(
            record,
            resume_ref=adapter.pause(record.envelope.task_id) if adapter is not None else "step:0",
            phase="budget",
            note=reason,
        )
        record.checkpoint_id = checkpoint.checkpoint_id
        self._persist(record)
        self.events.publish(self._event(record, "task.paused", {"reason": reason}))
        return StepOutcome(record.envelope.task_id, "budget_blocked", record.state, reason)

    # ------------------------------------------------------------------
    # reconciliation, checkpoints, status
    # ------------------------------------------------------------------
    def reconcile_tool(
        self, task_id: str, action_id: str, *, status: ToolStatus, note: str = ""
    ) -> TaskRecord:
        record = self.get(task_id)
        self.ledger.reconcile(task_id, action_id, status=status, note=note)
        pending = record.pending_reconcile
        if pending is not None and pending[0] == action_id:
            record.pending_reconcile = None
            if record.state is TaskState.PAUSED:
                record.pause_reason = "reconciled; ready to resume"
            adapter = self._adapters.get(task_id)
            if adapter is not None:
                adapter.record(
                    action_id,
                    ToolOutcome(
                        action_id=action_id,
                        tool_id=pending[1],
                        status=status,
                        source="reconcile",
                        receipt_id="",
                        finished_at=iso(utc_now()),
                    ),
                )
        record.updated_at = iso(utc_now())
        self._persist(record)
        self.events.publish(
            self._event(record, "tool.reconciled", {"action_id": action_id, "status": status.value})
        )
        return record

    def status(self, task_id: str) -> dict[str, Any]:
        record = self.get(task_id)
        usage = self.ledger.totals(task_id=task_id)
        return {
            "task_id": task_id,
            "state": record.state.value,
            "lane": record.envelope.lane.value,
            "owner": record.envelope.owner,
            "checkpoint_id": record.checkpoint_id,
            "pause_reason": record.pause_reason,
            "error": record.error,
            "requests": usage.requests,
            "tokens_in": usage.tokens_in,
            "tokens_out": usage.tokens_out,
        }

    def metrics(
        self,
        task_id: str,
        *,
        baseline: Usage | None = None,
        elapsed_seconds: float | None = None,
    ) -> dict[str, Any]:
        usage = self.ledger.totals(task_id=task_id)
        payload: dict[str, Any] = {
            "task_id": task_id,
            "requests": usage.requests,
            "tokens_in": usage.tokens_in,
            "tokens_out": usage.tokens_out,
            "elapsed_seconds": elapsed_seconds,
        }
        if baseline is not None:
            payload["baseline"] = {
                "requests": baseline.requests,
                "tokens_in": baseline.tokens_in,
                "tokens_out": baseline.tokens_out,
            }
            payload["delta"] = {
                "requests": usage.requests - baseline.requests,
                "tokens_in": usage.tokens_in - baseline.tokens_in,
                "tokens_out": usage.tokens_out - baseline.tokens_out,
            }
        return payload

    def _write_checkpoint(
        self,
        record: TaskRecord,
        *,
        resume_ref: str,
        phase: str,
        note: str = "",
        terminal: bool = False,
    ) -> Checkpoint:
        cursor = 0
        if self.message_inbox is not None:
            cursor = int(self.message_inbox.cursor(record.envelope.task_id))
        checkpoint = Checkpoint(
            checkpoint_id=new_id("ckpt"),
            task_id=record.envelope.task_id,
            adapter_id=record.adapter_id,
            provider_id=self._provider_id(),
            resume_ref=resume_ref,
            phase=phase,
            confirmed_receipt_ids=self.ledger.confirmed_ids(record.envelope.task_id),
            pending_message_cursor=cursor,
            permission_revision=record.envelope.permission_revision,
            budget_revision=record.envelope.budget_revision,
            state=CheckpointState.TERMINAL if terminal else CheckpointState.RESUMABLE,
            created_at=iso(utc_now()),
            note=note,
        )
        return self.checkpoints.save(checkpoint)

    def _provider_id(self) -> str:
        gateway = getattr(self.model_gateway, "provider_id", "")
        return str(gateway or "honeyos-model-gateway")

    def _persist(self, record: TaskRecord) -> None:
        self.plans.save(record, self._plans.get(record.envelope.task_id))

    def _event(
        self,
        record: TaskRecord,
        kind: str,
        payload: Mapping[str, Any],
        *,
        receipt_ids: Sequence[str] = (),
    ) -> TaskEvent:
        return TaskEvent(
            event_id=f"{record.envelope.task_id}:{kind}:{new_id('evt').split('_', 1)[1]}",
            kind=kind,
            source="harness",
            owner=record.envelope.owner,
            task_id=record.envelope.task_id,
            occurred_at=iso(utc_now()),
            payload=dict(payload),
            receipt_ids=tuple(receipt_ids),
        )


def _budget_ref(lane: Lane, max_requests: int, max_tokens: int):
    from honeyos.harness.contracts import BudgetRef

    return BudgetRef(lane=lane, max_requests=max_requests, max_tokens=max_tokens)


def _account_ref(envelope: TaskEnvelope) -> str:
    """Resolve spend to the HoneyOS lane account, never a harness account."""

    return f"honeyos:{envelope.lane.value}:{envelope.owner}"


def _past_deadline(deadline: str, now: Any) -> bool:
    from datetime import datetime, timezone

    try:
        parsed = datetime.fromisoformat(deadline)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return now > parsed


def _outcome_from_model(action_id: str, result: ModelResult) -> ToolOutcome:
    return ToolOutcome(
        action_id=action_id,
        tool_id="model",
        status=result.status,
        source="model-gateway",
        receipt_id="",
        result={"tokens_in": result.tokens_in, "tokens_out": result.tokens_out},
        error_class=result.error_class,
        finished_at=iso(utc_now()),
    )


def dump_task(record: TaskRecord) -> str:
    return json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True)


__all__ = [
    "AdmissionRejected",
    "HarnessRuntime",
    "ModelGateway",
    "ModelResult",
    "StepOutcome",
    "TaskNotFound",
    "TaskRecord",
    "ToolCallResult",
    "ToolExecutor",
]
