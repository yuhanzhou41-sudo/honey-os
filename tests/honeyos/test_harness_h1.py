from __future__ import annotations

import pytest

from honeyos.harness.accounting import BudgetCaps, Usage
from honeyos.harness.adapter import (
    DshHarnessAdapter,
    HarnessUnavailable,
    build_isolated_env,
    dsh_available,
)
from honeyos.harness.contracts import Lane, TaskPurpose, TaskState, ToolStatus, new_id
from honeyos.harness.fakes import FakeModelGateway, FakeToolExecutor
from honeyos.harness.identity import IdentityAuthority, IdentityError
from honeyos.harness.runtime import AdmissionRejected, HarnessRuntime
from honeyos.harness.session import (
    ArtifactStore,
    ContextItem,
    ScopeDenied,
    WorkSession,
)


CAPABILITIES = ("model:request", "tool:call", "task:checkpoint", "task:complete")


def make_runtime(tmp_path, *, caps=None):
    base = tmp_path / "harness"
    authority = IdentityAuthority(base)
    model = FakeModelGateway(authority=authority)
    tools = FakeToolExecutor(authority=authority, workspace_roots=(str(tmp_path / "work"),))
    runtime = HarnessRuntime(
        base,
        model_gateway=model,
        tool_executor=tools,
        caps=caps,
        authority=authority,
    )
    return runtime, model, tools, authority


def create_task(
    runtime,
    *,
    script,
    lane=Lane.USER,
    owner="user:local",
    purpose=TaskPurpose.USER_WORK,
    capabilities=CAPABILITIES,
    max_requests=10,
    max_tokens=10_000,
    shared_consents=(),
    idempotency_key=None,
):
    return runtime.create_task(
        owner=owner,
        lane=lane,
        purpose=purpose,
        capabilities=capabilities,
        context_scope=("persona", "memory", "workspace"),
        max_requests=max_requests,
        max_tokens=max_tokens,
        idempotency_key=idempotency_key or new_id("idem"),
        adapter_plan={"adapter": "fake", "script": list(script)},
        shared_consents=shared_consents,
    )


# ----------------------------------------------------------------------
# H1-01 identity
# ----------------------------------------------------------------------
def test_identity_rejects_forged_and_expired_tokens(tmp_path):
    authority = IdentityAuthority(tmp_path / "harness")
    token = authority.issue(
        task_id="task-1",
        owner="user:local",
        lane=Lane.USER,
        purpose=TaskPurpose.USER_WORK,
        capabilities=["model:request"],
        budget_tokens=100,
        budget_requests=1,
        ttl_seconds=60,
        now=1000,
    )
    claims = authority.verify(token, now=1001)
    assert claims.allows("model:request")
    assert not claims.allows("tool:call")

    forged = token[:-2] + ("aa" if not token.endswith("aa") else "bb")
    with pytest.raises(IdentityError):
        authority.verify(forged, now=1001)
    with pytest.raises(IdentityError):
        authority.verify(token, now=2000)
    with pytest.raises(IdentityError):
        authority.verify(token, now=1001, expected_owner="honey")


def test_child_task_cannot_escalate_scope_or_budget(tmp_path):
    runtime, _, _, _ = make_runtime(tmp_path)
    parent = create_task(
        runtime,
        script=[{"kind": "complete"}],
        max_requests=2,
        max_tokens=100,
    )
    with pytest.raises(IdentityError):
        runtime.create_task(
            owner="honey",
            lane=Lane.HONEY,
            purpose=TaskPurpose.HONEY_AUTONOMY,
            capabilities=["model:request"],
            context_scope=("memory",),
            max_requests=1,
            max_tokens=10,
            idempotency_key="child-1",
            parent_task_id=parent.envelope.task_id,
        )
    with pytest.raises(IdentityError):
        runtime.create_task(
            owner="user:local",
            lane=Lane.USER,
            purpose=TaskPurpose.USER_WORK,
            capabilities=["model:request", "tool:admin"],
            context_scope=("memory",),
            max_requests=1,
            max_tokens=10,
            idempotency_key="child-2",
            parent_task_id=parent.envelope.task_id,
        )
    child = runtime.create_task(
        owner="user:local",
        lane=Lane.USER,
        purpose=TaskPurpose.USER_WORK,
        capabilities=["model:request"],
        context_scope=("memory",),
        max_requests=1,
        max_tokens=50,
        idempotency_key="child-3",
        parent_task_id=parent.envelope.task_id,
    )
    assert child.envelope.root_id == parent.envelope.root_id
    assert child.envelope.owner == parent.envelope.owner
    assert child.envelope.capabilities == ("model:request",)


def test_idempotent_create_returns_the_same_task(tmp_path):
    runtime, _, _, _ = make_runtime(tmp_path)
    first = create_task(
        runtime, script=[{"kind": "complete"}], idempotency_key="same-key"
    )
    second = create_task(
        runtime, script=[{"kind": "complete"}], idempotency_key="same-key"
    )
    assert first.envelope.task_id == second.envelope.task_id


# ----------------------------------------------------------------------
# H1 lifecycle and ledger
# ----------------------------------------------------------------------
def test_user_work_completes_with_consistent_receipts(tmp_path):
    runtime, model, tools, _ = make_runtime(tmp_path)
    task = create_task(
        runtime,
        script=[
            {"kind": "model", "tokens_in": 100, "tokens_out": 40},
            {"kind": "tool", "tool_id": "read_file", "args": {"path": str(tmp_path / "work" / "a.txt")}},
            {"kind": "checkpoint", "phase": "after-read"},
            {"kind": "complete"},
        ],
    )
    runtime.start(task.envelope.task_id)
    final = runtime.run(task.envelope.task_id)

    assert final.state is TaskState.COMPLETED
    usage = runtime.ledger.totals(task_id=final.envelope.task_id)
    assert usage.requests == 2
    assert usage.tokens_in == 100
    assert usage.tokens_out == 40
    assert model.calls == 1
    assert tools.call_count("read_file") == 1
    assert runtime.checkpoints.load(final.envelope.task_id).state.value == "terminal"
    kinds = [event.kind for event in runtime.events.events(task_id=final.envelope.task_id)]
    assert "task.completed" in kinds
    assert kinds.count("task.checkpoint") == 1


def test_pause_and_resume_does_not_duplicate_receipts(tmp_path):
    runtime, model, _, _ = make_runtime(tmp_path)
    task = create_task(
        runtime,
        script=[
            {"kind": "model", "tokens_in": 10, "tokens_out": 5},
            {"kind": "checkpoint", "phase": "p1"},
            {"kind": "model", "tokens_in": 10, "tokens_out": 5},
            {"kind": "complete"},
        ],
    )
    task_id = task.envelope.task_id
    runtime.start(task_id)
    runtime.step(task_id)
    runtime.step(task_id)
    paused = runtime.pause(task_id)
    assert paused.state is TaskState.PAUSED
    assert runtime.ledger.totals(task_id=task_id).requests == 1

    resumed = runtime.resume(task_id)
    assert resumed.state is TaskState.RUNNING
    final = runtime.run(task_id)
    assert final.state is TaskState.COMPLETED
    assert runtime.ledger.totals(task_id=task_id).requests == 2
    assert model.calls == 2


def test_cancel_marks_terminal_and_is_not_resumable(tmp_path):
    runtime, _, _, _ = make_runtime(tmp_path)
    task = create_task(runtime, script=[{"kind": "model"}, {"kind": "complete"}])
    task_id = task.envelope.task_id
    runtime.start(task_id)
    runtime.step(task_id)
    canceled = runtime.cancel(task_id)
    assert canceled.state is TaskState.CANCELED
    assert runtime.checkpoints.load(task_id).state.value == "terminal"
    with pytest.raises(AdmissionRejected):
        runtime.resume(task_id)


# ----------------------------------------------------------------------
# H1 budget boundaries
# ----------------------------------------------------------------------
def test_honey_budget_exhaustion_blocks_outbound_and_keeps_user_balance(tmp_path):
    runtime, model, _, _ = make_runtime(
        tmp_path, caps={Lane.HONEY: BudgetCaps(max_requests=1, max_tokens=1000)}
    )
    task = create_task(
        runtime,
        script=[
            {"kind": "model", "tokens_in": 100, "tokens_out": 40},
            {"kind": "model", "tokens_in": 100, "tokens_out": 40},
            {"kind": "complete"},
        ],
        lane=Lane.HONEY,
        owner="honey",
        purpose=TaskPurpose.HONEY_AUTONOMY,
    )
    task_id = task.envelope.task_id
    runtime.start(task_id)
    final = runtime.run(task_id)

    assert final.state is TaskState.PAUSED
    assert "budget" in final.pause_reason
    assert model.calls == 1  # second request never left the process
    assert runtime.ledger.totals(lane=Lane.HONEY).requests == 1
    assert runtime.ledger.totals(lane=Lane.USER).requests == 0
    assert runtime.budget.availability(Lane.USER).remaining.requests > 0


def test_task_envelope_budget_bounds_its_own_requests(tmp_path):
    runtime, model, _, _ = make_runtime(tmp_path)
    task = create_task(
        runtime,
        script=[
            {"kind": "model", "tokens_in": 10, "tokens_out": 5},
            {"kind": "model", "tokens_in": 10, "tokens_out": 5},
            {"kind": "complete"},
        ],
        max_requests=1,
    )
    task_id = task.envelope.task_id
    runtime.start(task_id)
    final = runtime.run(task_id)

    assert final.state is TaskState.PAUSED
    assert "task request budget" in final.pause_reason
    assert model.calls == 1


def test_honey_lane_is_serial_while_user_lane_is_not(tmp_path):
    runtime, _, _, _ = make_runtime(tmp_path)
    honey_one = create_task(
        runtime,
        script=[{"kind": "model"}, {"kind": "complete"}],
        lane=Lane.HONEY,
        owner="honey",
        purpose=TaskPurpose.HONEY_AUTONOMY,
    )
    honey_two = create_task(
        runtime,
        script=[{"kind": "model"}, {"kind": "complete"}],
        lane=Lane.HONEY,
        owner="honey",
        purpose=TaskPurpose.HONEY_AUTONOMY,
    )
    user_task = create_task(runtime, script=[{"kind": "model"}, {"kind": "complete"}])

    runtime.start(honey_one.envelope.task_id)
    with pytest.raises(AdmissionRejected):
        runtime.start(honey_two.envelope.task_id)
    runtime.start(user_task.envelope.task_id)  # user lane is never blocked by Honey

    assert runtime.get(user_task.envelope.task_id).state is TaskState.RUNNING


def test_shared_task_requires_both_consents(tmp_path):
    runtime, _, _, _ = make_runtime(tmp_path)
    blocked = create_task(
        runtime,
        script=[{"kind": "complete"}],
        lane=Lane.SHARED,
        owner="shared:pair-1",
        purpose=TaskPurpose.SHARED_TASK,
        shared_consents=("user",),
    )
    with pytest.raises(AdmissionRejected):
        runtime.start(blocked.envelope.task_id)

    approved = create_task(
        runtime,
        script=[{"kind": "complete"}],
        lane=Lane.SHARED,
        owner="shared:pair-1",
        purpose=TaskPurpose.SHARED_TASK,
        shared_consents=("user", "honey"),
    )
    assert runtime.start(approved.envelope.task_id).state is TaskState.RUNNING


# ----------------------------------------------------------------------
# H1 unknown result + restart
# ----------------------------------------------------------------------
def test_unknown_tool_outcome_pauses_until_reconciled(tmp_path):
    runtime, _, _, _ = make_runtime(tmp_path)
    task = create_task(
        runtime,
        script=[
            {"kind": "tool", "tool_id": "write_file", "args": {"path": "x"}, "simulate": "unknown"},
            {"kind": "complete"},
        ],
    )
    task_id = task.envelope.task_id
    runtime.start(task_id)
    outcome = runtime.step(task_id)

    assert outcome.kind == "unknown"
    record = runtime.get(task_id)
    assert record.state is TaskState.PAUSED
    assert record.pending_reconcile is not None
    receipt = runtime.ledger.receipts(task_id=task_id)[0]
    assert receipt.status is ToolStatus.UNKNOWN
    with pytest.raises(AdmissionRejected):
        runtime.resume(task_id)

    runtime.reconcile_tool(task_id, receipt.action_id, status=ToolStatus.SUCCESS, note="confirmed")
    assert runtime.ledger.receipts(task_id=task_id)[0].status is ToolStatus.SUCCESS
    runtime.resume(task_id)
    assert runtime.run(task_id).state is TaskState.COMPLETED


def test_restart_resumes_without_replaying_confirmed_steps(tmp_path):
    runtime, model, _, authority = make_runtime(tmp_path)
    task = create_task(
        runtime,
        script=[
            {"kind": "model", "tokens_in": 10, "tokens_out": 5},
            {"kind": "checkpoint", "phase": "p1"},
            {"kind": "model", "tokens_in": 10, "tokens_out": 5},
            {"kind": "complete"},
        ],
    )
    task_id = task.envelope.task_id
    runtime.start(task_id)
    runtime.step(task_id)
    runtime.step(task_id)
    runtime.pause(task_id)
    assert model.calls == 1

    # Simulate a process restart: new runtime, same state directory.
    restarted_model = FakeModelGateway(authority=authority)
    restarted_tools = FakeToolExecutor(authority=authority)
    restarted = HarnessRuntime(
        tmp_path / "harness",
        model_gateway=restarted_model,
        tool_executor=restarted_tools,
        authority=authority,
    )
    assert restarted.resume(task_id).state is TaskState.RUNNING
    assert restarted.run(task_id).state is TaskState.COMPLETED
    assert restarted_model.calls == 1  # only the unconfirmed step ran
    assert restarted.ledger.totals(task_id=task_id).requests == 2


def test_permission_boundary_blocks_unattended_external_write(tmp_path):
    runtime, _, tools, _ = make_runtime(tmp_path)
    task = create_task(
        runtime,
        script=[
            {"kind": "tool", "tool_id": "write_file", "args": {"path": "/etc/passwd"}},
        ],
        lane=Lane.HONEY,
        owner="honey",
        purpose=TaskPurpose.HONEY_AUTONOMY,
    )
    task_id = task.envelope.task_id
    runtime.start(task_id)
    outcome = runtime.step(task_id)

    assert outcome.kind == "failed"
    assert tools.call_count() == 0
    assert "blocked" in runtime.get(task_id).error


# ----------------------------------------------------------------------
# H1-03 context, compaction, artifacts
# ----------------------------------------------------------------------
class _Source:
    def __init__(self, items):
        self._items = list(items)

    def items(self, scopes):
        return [item for item in self._items if item.scope in set(scopes)]


def test_compaction_keeps_message_refs_and_externalizes_large_results(tmp_path):
    store = ArtifactStore(tmp_path / "harness", inline_limit=100)
    source = _Source(
        [
            ContextItem("i1", "identity", "persona", "Honey persona"),
            ContextItem("m1", "memory", "memory", "likes tea"),
            ContextItem("m2", "memory", "private:diary", "secret diary"),
        ]
    )
    session = WorkSession(store, source=source, inline_limit=100)
    history = [
        {"id": f"msg-{index}", "role": "user", "content": "x" * 400 if index == 3 else "hi"}
        for index in range(8)
    ]
    envelope = _envelope()
    context = session.build(envelope, history=history, revoked_scopes=("private:diary",))

    assert context.identity_block == "Honey persona"
    assert context.memory_blocks == ("likes tea",)
    assert len(context.message_refs) == 8
    assert context.artifacts  # oversized content externalized
    assert "msg-0" in context.message_refs  # dropped turns keep real references
    stored = store.read(context.artifacts[0], envelope=envelope)
    assert len(stored) == 400


def test_artifact_access_is_owner_scoped(tmp_path):
    store = ArtifactStore(tmp_path / "harness")
    owner = _envelope(owner="honey", task_id="task-owner")
    stranger = _envelope(owner="user:local", task_id="task-stranger")
    ref = store.put(b"private notes", envelope=owner, scope="workspace")

    assert store.read(ref, envelope=owner) == b"private notes"
    with pytest.raises(ScopeDenied):
        store.read(ref, envelope=stranger)
    with pytest.raises(ScopeDenied):
        store.read(ref, envelope=owner, revoked_scopes=("workspace",))


def test_revoked_scope_is_not_reinjected_on_resume(tmp_path):
    store = ArtifactStore(tmp_path / "harness")
    source = _Source([ContextItem("m1", "memory", "memory", "kept fact")])
    session = WorkSession(store, source=source)
    envelope = _envelope()
    assert session.build(envelope).memory_blocks == ("kept fact",)
    assert session.build(envelope, revoked_scopes=("memory",)).memory_blocks == ()


# ----------------------------------------------------------------------
# H1-05 metrics and DSH fail-closed evidence
# ----------------------------------------------------------------------
def test_metrics_compare_against_the_original_path(tmp_path):
    runtime, _, _, _ = make_runtime(tmp_path)
    task = create_task(
        runtime,
        script=[{"kind": "model", "tokens_in": 100, "tokens_out": 40}, {"kind": "complete"}],
    )
    task_id = task.envelope.task_id
    runtime.start(task_id)
    runtime.run(task_id)

    metrics = runtime.metrics(task_id, baseline=Usage(requests=2, tokens_in=300, tokens_out=200))
    assert metrics["requests"] == 1
    assert metrics["delta"]["requests"] == -1
    assert metrics["delta"]["tokens_in"] == -200


def test_dsh_adapter_is_fail_closed_and_env_is_sanitized(tmp_path):
    with pytest.raises(HarnessUnavailable):
        DshHarnessAdapter(allow=False)
    if not dsh_available():
        with pytest.raises(HarnessUnavailable):
            DshHarnessAdapter(
                allow=True,
                dsh_home=tmp_path / "dsh-home",
                workspace=tmp_path / "work",
            )

    env = build_isolated_env(
        {
            "PATH": "/usr/bin",
            "HOME": "/home/user",
            "OPENAI_API_KEY": "sk-live-1234567890",
            "HONEYOS_FEISHU_APP_SECRET": "secret",
            "DSH_MODEL_KEY": "sk-should-not-leak",
            "DSH_DEBUG": "1",
        },
        dsh_home=tmp_path / "dsh-home",
        workspace=tmp_path / "work",
    )
    assert env["PATH"] == "/usr/bin"
    assert env["DSH_HOME"] == str(tmp_path / "dsh-home")
    assert env["DSH_WORKSPACE"] == str(tmp_path / "work")
    assert "OPENAI_API_KEY" not in env
    assert "HONEYOS_FEISHU_APP_SECRET" not in env
    assert "DSH_MODEL_KEY" not in env
    assert env["DSH_DEBUG"] == "1"


def test_dsh_probe_records_verified_capability_gaps(monkeypatch):
    from honeyos.harness.adapter import (
        PINNED_DSH_TAG,
        PINNED_DSH_VERSION,
        probe_dsh,
    )

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    caps = probe_dsh(env={})
    assert caps.pinned_version == PINNED_DSH_VERSION == "0.3.0rc2"
    assert caps.pinned_tag == PINNED_DSH_TAG == "dsh-v0.3.0-rc.2"
    assert caps.resume_session is True
    assert caps.pause is False
    assert caps.cancel is False
    assert caps.codex_transport is False
    assert caps.credential_present is False
    assert probe_dsh(env={"DEEPSEEK_API_KEY": "x"}).credential_present is True


def _envelope(*, owner: str = "user:local", task_id: str = "task-ctx"):
    from honeyos.harness.contracts import BudgetRef, TaskEnvelope

    return TaskEnvelope(
        task_id=task_id,
        root_id=task_id,
        owner=owner,
        lane=Lane.HONEY if owner == "honey" else Lane.USER,
        purpose=TaskPurpose.HONEY_AUTONOMY if owner == "honey" else TaskPurpose.USER_WORK,
        capabilities=CAPABILITIES,
        context_scope=("persona", "memory", "workspace"),
        budget=BudgetRef(lane=Lane.USER, max_requests=10, max_tokens=1000),
        idempotency_key=f"idem-{task_id}",
    )


def test_harness_is_disabled_by_default(monkeypatch):
    from honeyos.harness.settings import dsh_enabled, harness_enabled, lane_caps

    monkeypatch.delenv("HONEYOS_HARNESS_ENABLED", raising=False)
    monkeypatch.delenv("HONEYOS_HARNESS_DSH", raising=False)
    assert harness_enabled() is False
    assert dsh_enabled() is False

    caps = lane_caps({"HONEYOS_HARNESS_HONEY_REQUESTS": "3", "HONEYOS_HARNESS_USER_REQUESTS": "9"})
    assert caps[Lane.HONEY].max_requests == 3
    assert caps[Lane.USER].max_requests == 9
    assert caps[Lane.HONEY] is not caps[Lane.USER]
