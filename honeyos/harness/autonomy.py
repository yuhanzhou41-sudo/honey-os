"""S6 autonomous goals and real experiences.

Distinguishes a passing thought (candidate) from a chosen intention, a plan, an
active activity and its outcome.  Candidates are filtered by program rules
first — dedupe, budget, capability — so an idle cycle performs zero model
calls.  Execution always goes through :class:`HarnessRuntime`, which means a
Honey activity has the same receipts, permission gate and budget ceiling as a
user work session.

Nothing here fabricates an outcome: when there is no budget, no capability or
no tool, the goal stays recorded and the missing prerequisite is reported.
Fiction and tool logs are stored with their own kind and are never promoted to
real experience or long-term memory.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

from honeyos.harness.contracts import (
    Lane,
    TaskPurpose,
    TaskState,
    iso,
    new_id,
    utc_now,
)
from honeyos.harness.runtime import AdmissionRejected, HarnessRuntime, TaskRecord
from honeyos.harness.store import HarnessStateError, atomic_write_json, read_json


class ActivityNotAuthorized(RuntimeError):
    """The requested activity category has no user grant."""


class GoalState(str, Enum):
    CANDIDATE = "candidate"
    CHOSEN = "chosen"
    PLANNED = "planned"
    ACTIVE = "active"
    PAUSED = "paused"
    ABANDONED = "abandoned"
    COMPLETED = "completed"


class ActivityCategory(str, Enum):
    READING = "reading"
    EXPLORATION = "exploration"
    CREATION = "creation"
    RESEARCH = "research"
    PLUGIN_SEARCH = "plugin_search"
    ISOLATED_DEV = "isolated_dev"


_CATEGORY_CAPABILITIES: dict[ActivityCategory, tuple[str, ...]] = {
    # Read-only, local, no external effect: allowed without an extra grant.
    ActivityCategory.READING: ("model:request", "tool:read", "task:checkpoint", "task:complete"),
    ActivityCategory.EXPLORATION: (
        "model:request",
        "tool:read",
        "task:checkpoint",
        "task:complete",
    ),
    ActivityCategory.PLUGIN_SEARCH: (
        "model:request",
        "tool:read",
        "task:checkpoint",
        "task:complete",
    ),
    # Writes stay inside Honey's own namespace and need an explicit grant.
    ActivityCategory.CREATION: (
        "model:request",
        "tool:read",
        "tool:write",
        "task:checkpoint",
        "task:complete",
    ),
    ActivityCategory.RESEARCH: (
        "model:request",
        "tool:read",
        "tool:network",
        "task:checkpoint",
        "task:complete",
    ),
    ActivityCategory.ISOLATED_DEV: (
        "model:request",
        "tool:read",
        "tool:write",
        "tool:process",
        "task:checkpoint",
        "task:complete",
    ),
}

_GRANT_FOR_CATEGORY: dict[ActivityCategory, str | None] = {
    ActivityCategory.READING: None,
    ActivityCategory.EXPLORATION: None,
    ActivityCategory.PLUGIN_SEARCH: None,
    ActivityCategory.CREATION: "activity:create",
    ActivityCategory.RESEARCH: "activity:network",
    ActivityCategory.ISOLATED_DEV: "activity:isolated_dev",
}


class ActivityAuthorizer:
    """Maps an activity category onto the narrowest capability set."""

    def __init__(self, grants: Iterable[str] = ()) -> None:
        self._grants = frozenset(grants)

    def grant(self, grant: str) -> None:
        self._grants = self._grants | {grant}

    def revoke(self, grant: str) -> None:
        self._grants = self._grants - {grant}

    def capabilities_for(self, category: ActivityCategory) -> tuple[str, ...]:
        required = _GRANT_FOR_CATEGORY[category]
        if required is not None and required not in self._grants:
            raise ActivityNotAuthorized(
                f"activity {category.value} requires user grant {required}"
            )
        return _CATEGORY_CAPABILITIES[category]

    def allows(self, category: ActivityCategory) -> bool:
        required = _GRANT_FOR_CATEGORY[category]
        return required is None or required in self._grants


@dataclass
class Goal:
    goal_id: str
    owner: str
    title: str
    category: ActivityCategory
    state: GoalState
    source: str
    source_refs: tuple[str, ...]
    scope: tuple[str, ...]
    capabilities: tuple[str, ...]
    max_requests: int
    max_tokens: int
    dedupe_key: str
    version: int = 1
    task_id: str | None = None
    activity_ids: tuple[str, ...] = ()
    no_action_reason: str = ""
    blocked_reason: str = ""
    created_at: str = field(default_factory=lambda: iso(utc_now()))
    updated_at: str = field(default_factory=lambda: iso(utc_now()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal_id": self.goal_id,
            "owner": self.owner,
            "title": self.title,
            "category": self.category.value,
            "state": self.state.value,
            "source": self.source,
            "source_refs": list(self.source_refs),
            "scope": list(self.scope),
            "capabilities": list(self.capabilities),
            "max_requests": self.max_requests,
            "max_tokens": self.max_tokens,
            "dedupe_key": self.dedupe_key,
            "version": self.version,
            "task_id": self.task_id,
            "activity_ids": list(self.activity_ids),
            "no_action_reason": self.no_action_reason,
            "blocked_reason": self.blocked_reason,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Goal":
        return cls(
            goal_id=payload["goal_id"],
            owner=payload["owner"],
            title=payload["title"],
            category=ActivityCategory(payload["category"]),
            state=GoalState(payload["state"]),
            source=payload.get("source") or "event",
            source_refs=tuple(payload.get("source_refs") or ()),
            scope=tuple(payload.get("scope") or ()),
            capabilities=tuple(payload.get("capabilities") or ()),
            max_requests=int(payload.get("max_requests") or 0),
            max_tokens=int(payload.get("max_tokens") or 0),
            dedupe_key=payload.get("dedupe_key") or "",
            version=int(payload.get("version") or 1),
            task_id=payload.get("task_id"),
            activity_ids=tuple(payload.get("activity_ids") or ()),
            no_action_reason=payload.get("no_action_reason") or "",
            blocked_reason=payload.get("blocked_reason") or "",
            created_at=payload.get("created_at") or iso(utc_now()),
            updated_at=payload.get("updated_at") or iso(utc_now()),
        )


@dataclass(frozen=True)
class Experience:
    experience_id: str
    goal_id: str
    kind: str
    summary: str
    receipt_ids: tuple[str, ...]
    personally_meaningful: bool
    created_at: str
    memory_candidate: bool = False


class ExperienceSink(Protocol):
    def __call__(self, experience: Experience) -> None: ...


class GoalStore:
    def __init__(self, base: Path) -> None:
        self._path = Path(base) / "goals" / "goals.json"
        self._goals: dict[str, Goal] | None = None

    def _load(self) -> dict[str, Goal]:
        if self._goals is not None:
            return self._goals
        payload = read_json(self._path, default={"goals": {}}) or {"goals": {}}
        goals: dict[str, Goal] = {}
        for goal_id, raw in (payload.get("goals") or {}).items():
            try:
                goals[goal_id] = Goal.from_dict(raw)
            except (KeyError, TypeError) as exc:
                raise HarnessStateError(f"corrupt goal {goal_id}") from exc
        self._goals = goals
        return goals

    def _save(self) -> None:
        goals = self._load()
        atomic_write_json(
            self._path, {"goals": {key: goal.to_dict() for key, goal in goals.items()}}
        )

    def save(self, goal: Goal) -> Goal:
        goals = self._load()
        goals[goal.goal_id] = goal
        self._save()
        return goal

    def get(self, goal_id: str) -> Goal | None:
        return self._load().get(goal_id)

    def list(
        self,
        *,
        owner: str | None = None,
        state: GoalState | None = None,
    ) -> list[Goal]:
        items = list(self._load().values())
        if owner is not None:
            items = [goal for goal in items if goal.owner == owner]
        if state is not None:
            items = [goal for goal in items if goal.state is state]
        return sorted(items, key=lambda goal: goal.created_at)


@dataclass
class AutonomyService:
    runtime: HarnessRuntime
    store: GoalStore
    authorizer: ActivityAuthorizer
    experience_sink: Callable[[Experience], None] | None = None
    owner: str = "honey"

    # ------------------------------------------------------------------
    # candidate lifecycle
    # ------------------------------------------------------------------
    def propose(
        self,
        *,
        title: str,
        category: ActivityCategory,
        source: str,
        source_refs: Sequence[str] = (),
        scope: Sequence[str] = ("honey:notes", "memory"),
        max_requests: int = 4,
        max_tokens: int = 20_000,
        dedupe_key: str | None = None,
    ) -> Goal:
        """Record a candidate.  Purely programmatic: no model call here."""

        key = dedupe_key or f"{source}:{title}"
        for existing in self.store.list(owner=self.owner):
            if existing.dedupe_key == key and existing.state in {
                GoalState.CANDIDATE,
                GoalState.CHOSEN,
                GoalState.PLANNED,
                GoalState.ACTIVE,
            }:
                return existing
        capabilities: tuple[str, ...] = ()
        blocked = ""
        if self.authorizer.allows(category):
            capabilities = self.authorizer.capabilities_for(category)
        else:
            blocked = (
                f"activity {category.value} is not authorized by the user yet"
            )
        availability = self.runtime.budget.availability(Lane.HONEY)
        if availability.remaining.requests <= 0 or availability.remaining.tokens <= 0:
            blocked = blocked or "Honey budget is exhausted"
        goal = Goal(
            goal_id=new_id("goal"),
            owner=self.owner,
            title=title,
            category=category,
            state=GoalState.CANDIDATE,
            source=source,
            source_refs=tuple(source_refs),
            scope=tuple(scope),
            capabilities=capabilities,
            max_requests=max_requests,
            max_tokens=max_tokens,
            dedupe_key=key,
            blocked_reason=blocked,
        )
        return self.store.save(goal)

    def choose(self, goal_id: str) -> Goal:
        goal = self._require(goal_id)
        if goal.state is not GoalState.CANDIDATE:
            raise ValueError("only candidates can be chosen")
        goal.state = GoalState.CHOSEN
        goal.updated_at = iso(utc_now())
        return self.store.save(goal)

    def plan(self, goal_id: str) -> Goal:
        goal = self._require(goal_id)
        if goal.state is not GoalState.CHOSEN:
            raise ValueError("only chosen goals can be planned")
        if not goal.capabilities or goal.blocked_reason:
            goal.blocked_reason = goal.blocked_reason or "no capability granted"
            goal.state = GoalState.PAUSED
            return self.store.save(goal)
        goal.state = GoalState.PLANNED
        goal.updated_at = iso(utc_now())
        return self.store.save(goal)

    def record_no_action(self, goal_id: str, *, reason: str) -> Goal:
        """Honey may deliberately do nothing; the thought is kept, not forced."""

        goal = self._require(goal_id)
        goal.no_action_reason = reason
        goal.state = GoalState.ABANDONED
        goal.updated_at = iso(utc_now())
        return self.store.save(goal)

    # ------------------------------------------------------------------
    # execution
    # ------------------------------------------------------------------
    def activate(self, goal_id: str, *, adapter_plan: Mapping[str, Any]) -> TaskRecord:
        goal = self._require(goal_id)
        if goal.task_id is not None:
            return self.runtime.get(goal.task_id)
        if goal.state not in {GoalState.PLANNED, GoalState.PAUSED}:
            raise ValueError("goal must be planned before it can run")
        if goal.blocked_reason:
            raise ActivityNotAuthorized(goal.blocked_reason)
        capabilities = goal.capabilities or self.authorizer.capabilities_for(goal.category)
        task = self.runtime.create_task(
            owner=self.owner,
            lane=Lane.HONEY,
            purpose=TaskPurpose.HONEY_AUTONOMY,
            capabilities=capabilities,
            context_scope=goal.scope,
            max_requests=goal.max_requests,
            max_tokens=goal.max_tokens,
            idempotency_key=goal.goal_id,
            adapter_plan=adapter_plan,
            budget_revision=goal.version,
        )
        goal.task_id = task.envelope.task_id
        goal.state = GoalState.ACTIVE
        goal.updated_at = iso(utc_now())
        self.store.save(goal)
        return self.runtime.start(task.envelope.task_id)

    def run(self, goal_id: str, *, max_steps: int = 20) -> Goal:
        goal = self._require(goal_id)
        if goal.task_id is None:
            raise ValueError("goal has no task; activate it first")
        record = self.runtime.run(goal.task_id, max_steps=max_steps)
        return self._sync(goal, record)

    def pause(self, goal_id: str, *, reason: str = "user") -> Goal:
        goal = self._require(goal_id)
        if goal.task_id is None:
            return goal
        record = self.runtime.pause(goal.task_id, reason=reason)
        return self._sync(goal, record)

    def resume(self, goal_id: str) -> Goal:
        goal = self._require(goal_id)
        if goal.task_id is None:
            return goal
        record = self.runtime.resume(goal.task_id)
        return self._sync(goal, record)

    def abandon(self, goal_id: str, *, reason: str = "honey") -> Goal:
        goal = self._require(goal_id)
        if goal.task_id is not None:
            record = self.runtime.abandon(goal.task_id, reason=reason)
            self._sync(goal, record)
        goal.state = GoalState.ABANDONED
        goal.no_action_reason = reason
        goal.updated_at = iso(utc_now())
        return self.store.save(goal)

    def complete(self, goal_id: str) -> Goal:
        goal = self._require(goal_id)
        if goal.task_id is not None:
            record = self.runtime.get(goal.task_id)
            if record.state is not TaskState.COMPLETED:
                raise ValueError("task is not complete yet")
            goal.activity_ids = tuple(
                receipt.receipt_id
                for receipt in self.runtime.ledger.receipts(task_id=goal.task_id)
            )
        goal.state = GoalState.COMPLETED
        goal.updated_at = iso(utc_now())
        return self.store.save(goal)

    def _sync(self, goal: Goal, record: TaskRecord) -> Goal:
        if record.state is TaskState.COMPLETED:
            goal.state = GoalState.COMPLETED
        elif record.state in {TaskState.FAILED, TaskState.CANCELED, TaskState.ABANDONED}:
            goal.state = GoalState.ABANDONED
            goal.blocked_reason = record.error or record.pause_reason
        elif record.state is TaskState.PAUSED:
            goal.state = GoalState.PAUSED
            goal.blocked_reason = record.pause_reason
        elif record.state is TaskState.RUNNING:
            goal.state = GoalState.ACTIVE
        if record.state is TaskState.COMPLETED and record.envelope.task_id:
            goal.activity_ids = tuple(
                receipt.receipt_id
                for receipt in self.runtime.ledger.receipts(task_id=record.envelope.task_id)
            )
        goal.updated_at = iso(utc_now())
        return self.store.save(goal)

    # ------------------------------------------------------------------
    # experiences
    # ------------------------------------------------------------------
    def record_experience(
        self,
        goal_id: str,
        *,
        kind: str,
        summary: str,
        receipt_ids: Sequence[str] = (),
        personally_meaningful: bool = False,
    ) -> Experience:
        """Record what actually happened, tagged by source kind.

        Only ``real_activity`` with personal meaning is offered to the memory
        distiller; fiction, tool logs and subjective narration never are.
        """

        goal = self._require(goal_id)
        if kind not in {"real_activity", "fiction", "tool_log", "subjective"}:
            raise ValueError(f"unknown experience kind {kind}")
        candidate = kind == "real_activity" and personally_meaningful
        experience = Experience(
            experience_id=new_id("exp"),
            goal_id=goal.goal_id,
            kind=kind,
            summary=summary,
            receipt_ids=tuple(receipt_ids),
            personally_meaningful=personally_meaningful,
            created_at=iso(utc_now()),
            memory_candidate=candidate,
        )
        goal.activity_ids = tuple(dict.fromkeys((*goal.activity_ids, *receipt_ids)))
        goal.updated_at = iso(utc_now())
        self.store.save(goal)
        if candidate and self.experience_sink is not None:
            self.experience_sink(experience)
        return experience

    # ------------------------------------------------------------------
    def history(self, goal_id: str) -> dict[str, Any]:
        goal = self._require(goal_id)
        receipts = (
            self.runtime.ledger.receipts(task_id=goal.task_id) if goal.task_id else []
        )
        return {
            "goal": goal.to_dict(),
            "receipts": [receipt.to_dict() for receipt in receipts],
        }

    def _require(self, goal_id: str) -> Goal:
        goal = self.store.get(goal_id)
        if goal is None:
            raise KeyError(f"unknown goal {goal_id}")
        return goal


__all__ = [
    "ActivityAuthorizer",
    "ActivityCategory",
    "ActivityNotAuthorized",
    "AutonomyService",
    "Experience",
    "Goal",
    "GoalState",
    "GoalStore",
]
