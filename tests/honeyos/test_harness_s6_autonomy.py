from __future__ import annotations

import pytest

from honeyos.harness.accounting import BudgetCaps
from honeyos.harness.autonomy import (
    ActivityAuthorizer,
    ActivityCategory,
    ActivityNotAuthorized,
    AutonomyService,
    GoalState,
    GoalStore,
)
from honeyos.harness.contracts import Lane, TaskPurpose, new_id
from honeyos.harness.fakes import FakeModelGateway, FakeToolExecutor
from honeyos.harness.identity import IdentityAuthority
from honeyos.harness.runtime import AdmissionRejected, HarnessRuntime


def _build(tmp_path, *, caps=None, grants=(), sink=None, provider="fake-provider"):
    base = tmp_path / "harness"
    authority = IdentityAuthority(base)
    model = FakeModelGateway(authority=authority, provider_id=provider)
    tools = FakeToolExecutor(authority=authority, workspace_roots=(str(tmp_path),))
    runtime = HarnessRuntime(
        base,
        model_gateway=model,
        tool_executor=tools,
        authority=authority,
        caps=caps,
    )
    service = AutonomyService(
        runtime=runtime,
        store=GoalStore(base),
        authorizer=ActivityAuthorizer(grants),
        experience_sink=sink,
    )
    return service, runtime, model, tools


READ_PLAN = {
    "adapter": "fake",
    "script": [
        {"kind": "model", "tokens_in": 100, "tokens_out": 40},
        {
            "kind": "tool",
            "tool_id": "read_file",
            "capability": "tool:read",
            "args": {"path": "/tmp/notes/a.txt"},
        },
        {"kind": "checkpoint", "phase": "after-reading"},
        {"kind": "model", "tokens_in": 80, "tokens_out": 60},
        {"kind": "complete"},
    ],
}


def test_full_reading_activity_chain(tmp_path):
    experiences = []
    service, runtime, model, tools = _build(tmp_path, sink=experiences.append)

    goal = service.propose(
        title="读一下最近记下的随笔",
        category=ActivityCategory.READING,
        source="memory",
        source_refs=("memory:note-1",),
    )
    assert goal.state is GoalState.CANDIDATE
    assert model.calls == 0  # candidate generation is programmatic

    assert service.choose(goal.goal_id).state is GoalState.CHOSEN
    assert service.plan(goal.goal_id).state is GoalState.PLANNED
    task = service.activate(goal.goal_id, adapter_plan=READ_PLAN)
    assert task.envelope.lane is Lane.HONEY

    finished = service.run(goal.goal_id)
    assert finished.state is GoalState.COMPLETED
    assert tools.call_count("read_file") == 1
    assert model.calls == 2
    history = service.history(goal.goal_id)
    assert len(history["receipts"]) == 3  # 2 model + 1 tool
    assert finished.activity_ids

    service.record_experience(
        goal.goal_id,
        kind="real_activity",
        summary="读完了一篇自己记下的随笔",
        receipt_ids=finished.activity_ids[:1],
        personally_meaningful=True,
    )
    assert len(experiences) == 1
    assert experiences[0].memory_candidate is True

    fiction = service.record_experience(
        goal.goal_id,
        kind="fiction",
        summary="想象了一封信",
        personally_meaningful=True,
    )
    assert fiction.memory_candidate is False
    assert len(experiences) == 1  # fiction never reaches the memory sink


def test_no_action_choice_is_recorded_without_execution(tmp_path):
    service, _, model, _ = _build(tmp_path)
    goal = service.propose(
        title="也许可以整理旧照片",
        category=ActivityCategory.READING,
        source="idle",
    )
    paused_goal = service.record_no_action(goal.goal_id, reason="今天想安静一会儿")
    assert paused_goal.state is GoalState.ABANDONED
    assert paused_goal.no_action_reason
    assert model.calls == 0
    assert service.store.get(goal.goal_id).task_id is None


def test_unauthorized_category_never_executes(tmp_path):
    service, runtime, model, _ = _build(tmp_path)
    goal = service.propose(
        title="写一篇小故事",
        category=ActivityCategory.CREATION,
        source="idle",
    )
    assert goal.blocked_reason
    assert goal.capabilities == ()
    service.choose(goal.goal_id)
    planned = service.plan(goal.goal_id)
    assert planned.state is GoalState.PAUSED
    with pytest.raises(ActivityNotAuthorized):
        service.activate(goal.goal_id, adapter_plan=READ_PLAN)
    assert model.calls == 0
    assert runtime.list_tasks() == []


def test_creation_runs_after_an_explicit_user_grant(tmp_path):
    service, _, model, _ = _build(tmp_path, grants=("activity:create",))
    goal = service.propose(
        title="写一段日记",
        category=ActivityCategory.CREATION,
        source="idle",
        scope=("honey:notes", "memory"),
    )
    assert "tool:write" in goal.capabilities
    service.choose(goal.goal_id)
    service.plan(goal.goal_id)
    service.activate(
        goal.goal_id,
        adapter_plan={
            "adapter": "fake",
            "script": [
                {"kind": "model", "tokens_in": 50, "tokens_out": 20},
                {
                    "kind": "tool",
                    "tool_id": "write_file",
                    "capability": "tool:write",
                    "args": {"path": str(tmp_path / "honey" / "notes.md")},
                },
                {"kind": "complete"},
            ],
        },
    )
    result = service.run(goal.goal_id)
    assert result.state is GoalState.COMPLETED
    assert model.calls == 1


def test_exhausted_honey_budget_blocks_activation(tmp_path):
    service, runtime, model, _ = _build(
        tmp_path, caps={Lane.HONEY: BudgetCaps(max_requests=0, max_tokens=0)}
    )
    goal = service.propose(
        title="看看今天的天气记录",
        category=ActivityCategory.READING,
        source="event",
    )
    assert "budget" in goal.blocked_reason
    service.choose(goal.goal_id)
    assert service.plan(goal.goal_id).state is GoalState.PAUSED
    with pytest.raises(ActivityNotAuthorized):
        service.activate(goal.goal_id, adapter_plan=READ_PLAN)
    assert model.calls == 0
    assert service.store.get(goal.goal_id).state is GoalState.PAUSED
    assert runtime.ledger.totals(lane=Lane.USER).requests == 0


def test_restart_does_not_repeat_confirmed_activity(tmp_path):
    service, runtime, model, _ = _build(tmp_path)
    goal = service.propose(
        title="整理阅读笔记",
        category=ActivityCategory.READING,
        source="memory",
    )
    service.choose(goal.goal_id)
    service.plan(goal.goal_id)
    service.activate(goal.goal_id, adapter_plan=READ_PLAN)
    runtime.step(goal.task_id)  # model
    runtime.step(goal.task_id)  # tool
    service.pause(goal.goal_id)
    assert model.calls == 1

    restarted_service, restarted_runtime, restarted_model, _ = _build(tmp_path)
    restarted_goal = restarted_service.store.get(goal.goal_id)
    assert restarted_goal.state is GoalState.PAUSED
    restarted_service.resume(goal.goal_id)
    final = restarted_service.run(goal.goal_id)

    assert final.state is GoalState.COMPLETED
    assert restarted_model.calls == 1  # the confirmed model step was not replayed
    assert restarted_runtime.ledger.totals(task_id=goal.task_id).requests == 3


def test_same_title_user_and_honey_goals_stay_separate(tmp_path):
    from honeyos.harness.autonomy import Goal

    service, _, _, _ = _build(tmp_path)
    honey_goal = service.propose(
        title="读一本书",
        category=ActivityCategory.READING,
        source="idle",
    )
    user_goal = service.store.save(
        Goal(
            goal_id=new_id("goal"),
            owner="user:local",
            title="读一本书",
            category=ActivityCategory.READING,
            state=GoalState.PLANNED,
            source="user",
            source_refs=("chat:1",),
            scope=("workspace",),
            capabilities=("model:request", "tool:read"),
            max_requests=2,
            max_tokens=1000,
            dedupe_key="user:read-a-book",
        )
    )
    assert {goal.goal_id for goal in service.store.list(owner="honey")} == {honey_goal.goal_id}
    assert {goal.goal_id for goal in service.store.list(owner="user:local")} == {user_goal.goal_id}
    assert service.store.get(honey_goal.goal_id).state is GoalState.CANDIDATE


def test_shared_task_with_one_consent_is_not_executed(tmp_path):
    _, runtime, model, _ = _build(tmp_path)
    task = runtime.create_task(
        owner="shared:pair-2",
        lane=Lane.SHARED,
        purpose=TaskPurpose.SHARED_TASK,
        capabilities=("model:request",),
        context_scope=("workspace",),
        max_requests=2,
        max_tokens=500,
        idempotency_key="shared-one-consent",
        adapter_plan={"adapter": "fake", "script": [{"kind": "model"}, {"kind": "complete"}]},
        shared_consents=("user",),
    )
    with pytest.raises(AdmissionRejected):
        runtime.start(task.envelope.task_id)
    assert model.calls == 0


def test_model_switch_keeps_the_goal_resumable(tmp_path):
    service, runtime, _, _ = _build(tmp_path)
    goal = service.propose(
        title="继续昨天的探索",
        category=ActivityCategory.EXPLORATION,
        source="memory",
    )
    service.choose(goal.goal_id)
    service.plan(goal.goal_id)
    service.activate(goal.goal_id, adapter_plan=READ_PLAN)
    runtime.step(goal.task_id)
    runtime.step(goal.task_id)
    service.pause(goal.goal_id)

    base = tmp_path / "harness"
    authority = IdentityAuthority(base)
    switched_model = FakeModelGateway(authority=authority, provider_id="other-provider")
    switched = HarnessRuntime(
        base,
        model_gateway=switched_model,
        tool_executor=FakeToolExecutor(authority=authority),
        authority=authority,
    )
    switched_service = AutonomyService(
        runtime=switched,
        store=GoalStore(base),
        authorizer=ActivityAuthorizer(),
    )
    switched_service.resume(goal.goal_id)
    final = switched_service.run(goal.goal_id)
    assert final.state is GoalState.COMPLETED
    assert switched_model.calls == 1
    assert switched_model.requests[0]["purpose"] == "work_step"


def test_repeated_proposal_is_deduplicated(tmp_path):
    service, _, model, _ = _build(tmp_path)
    first = service.propose(
        title="看看旧笔记",
        category=ActivityCategory.READING,
        source="idle",
        dedupe_key="idle:old-notes",
    )
    second = service.propose(
        title="看看旧笔记",
        category=ActivityCategory.READING,
        source="idle",
        dedupe_key="idle:old-notes",
    )
    assert first.goal_id == second.goal_id
    assert len(service.store.list(owner="honey")) == 1
    assert model.calls == 0
