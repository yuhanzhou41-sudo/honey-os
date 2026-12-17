from __future__ import annotations

import pytest

from honeyos.harness.catalog import (
    CatalogDenied,
    CatalogError,
    ToolCatalog,
    tool_entry,
    validate_entry,
)
from honeyos.harness.contracts import (
    BudgetRef,
    Lane,
    TaskEnvelope,
    TaskPurpose,
    TaskState,
    ToolStatus,
    new_id,
)
from honeyos.harness.fakes import FakeModelGateway, FakeToolExecutor
from honeyos.harness.identity import IdentityAuthority
from honeyos.harness.runtime import HarnessRuntime


def _envelope(*, owner: str = "user:local", task_id: str = "task-h2") -> TaskEnvelope:
    return TaskEnvelope(
        task_id=task_id,
        root_id=task_id,
        owner=owner,
        lane=Lane.USER,
        purpose=TaskPurpose.USER_WORK,
        capabilities=("model:request", "tool:call", "task:complete"),
        context_scope=("workspace", "persona"),
        budget=BudgetRef(lane=Lane.USER, max_requests=5, max_tokens=500),
        idempotency_key=f"idem-{task_id}",
    )


def _installed_catalog(tmp_path, *, scope=("workspace",), capabilities=("tool:call",)):
    catalog = ToolCatalog(tmp_path / "harness")
    entry = tool_entry(
        stable_id="skill.demo",
        source="skill",
        scope=scope,
        capabilities=capabilities,
    )
    catalog.discover(entry)
    request = catalog.request_install(entry.stable_id, requested_by="honey")
    catalog.approve(request.request_id)
    catalog.install(entry.stable_id, approval_id=request.request_id)
    catalog.enable(entry.stable_id, approval_id=request.request_id)
    return catalog, entry.stable_id, request.request_id


def test_three_sources_share_one_stable_id_catalog(tmp_path):
    catalog = ToolCatalog(tmp_path / "harness")
    dsh = tool_entry(stable_id="web.read", source="dsh", adapter_type="dsh-plugin")
    mcp = tool_entry(stable_id="web.read", source="mcp", adapter_type="mcp-stdio")
    skill = tool_entry(stable_id="web.read", source="skill", adapter_type="native")
    catalog.discover(dsh)
    catalog.discover(mcp)
    catalog.discover(skill)

    entries = catalog.entries()
    assert len(entries) == 1  # one stable ID, not three parallel installs
    assert entries[0].enabled is False
    assert catalog.get("web.read").installed is False
    assert entries[0].source == "dsh"  # first registration wins the stable ID


def test_install_requires_approval_for_the_exact_version(tmp_path):
    catalog = ToolCatalog(tmp_path / "harness")
    entry = tool_entry(stable_id="mcp.clock", source="mcp", adapter_type="mcp-stdio")
    catalog.discover(entry)

    with pytest.raises(CatalogError):
        catalog.install(entry.stable_id, approval_id="missing")

    request = catalog.request_install(entry.stable_id, requested_by="honey")
    with pytest.raises(CatalogError):
        catalog.install(entry.stable_id, approval_id=request.request_id)  # not approved yet

    catalog.approve(request.request_id)
    installed = catalog.install(entry.stable_id, approval_id=request.request_id)
    assert installed.installed is True
    assert installed.enabled is False  # install is not execution permission

    with pytest.raises(CatalogError):
        catalog.enable(entry.stable_id, approval_id="stale")


def test_revoke_takes_effect_on_the_next_call(tmp_path):
    catalog, stable_id, _ = _installed_catalog(tmp_path)
    envelope = _envelope()
    assert catalog.authorize(envelope, stable_id, {}) is not None

    revoked = catalog.revoke(stable_id)
    assert revoked.enabled is False
    with pytest.raises(CatalogDenied):
        catalog.authorize(envelope, stable_id, {})


def test_upgrade_with_expanded_permissions_requires_new_approval(tmp_path):
    catalog, stable_id, first_request = _installed_catalog(tmp_path)

    upgraded = tool_entry(
        stable_id=stable_id,
        version="2.0.0",
        source="skill",
        scope=("workspace",),
        capabilities=("tool:call",),
        network=True,
        writes=True,
    )
    catalog.discover(upgraded)
    entry = catalog.get(stable_id)
    assert entry.enabled is False
    assert entry.approved_fingerprint == ""
    with pytest.raises(CatalogError):
        catalog.enable(stable_id, approval_id=first_request)

    new_request = catalog.request_install(stable_id, requested_by="honey")
    catalog.approve(new_request.request_id)
    catalog.install(stable_id, approval_id=new_request.request_id)
    assert catalog.enable(stable_id, approval_id=new_request.request_id).enabled is True


def test_plugin_exception_is_reported_as_failure(tmp_path):
    catalog, stable_id, _ = _installed_catalog(tmp_path)

    def explode(entry, arguments):
        raise RuntimeError("plugin crashed")

    outcome = catalog.invoke(_envelope(), stable_id, {}, explode)
    assert outcome.status is ToolStatus.FAILURE
    assert outcome.error_class == "RuntimeError"
    assert "plugin crashed" in outcome.result["error"]


def test_manifest_validation_rejects_unsafe_candidates(tmp_path):
    catalog = ToolCatalog(tmp_path / "harness")
    with pytest.raises(CatalogError):
        catalog.discover(tool_entry(stable_id="skill.wild", scope=("*",)))
    with pytest.raises(CatalogError):
        catalog.discover(tool_entry(stable_id="skill.licence", license=""))
    with pytest.raises(CatalogError):
        catalog.discover(tool_entry(stable_id="skill.checksum", checksum="not-a-digest"))
    with pytest.raises(CatalogError):
        catalog.discover(
            tool_entry(stable_id="skill.admin", capabilities=("admin",))
        )
    bad_version = tool_entry(stable_id="skill.version")
    with pytest.raises(CatalogError):
        validate_entry(
            type(bad_version)(
                **{**bad_version.to_dict(), "version": "latest"}
            )
        )


def test_scope_outside_the_task_context_is_denied(tmp_path):
    catalog, stable_id, _ = _installed_catalog(tmp_path, scope=("finance",))
    with pytest.raises(CatalogDenied):
        catalog.authorize(_envelope(), stable_id, {})


def test_runtime_denies_an_uninstalled_tool_with_zero_calls(tmp_path):
    base = tmp_path / "harness"
    authority = IdentityAuthority(base)
    catalog = ToolCatalog(base)
    catalog.discover(tool_entry(stable_id="mcp.uninstalled", source="mcp"))
    model = FakeModelGateway(authority=authority)
    tools = FakeToolExecutor(authority=authority)
    runtime = HarnessRuntime(
        base,
        model_gateway=model,
        tool_executor=tools,
        authority=authority,
        catalog=catalog,
    )
    task = runtime.create_task(
        owner="user:local",
        lane=Lane.USER,
        purpose=TaskPurpose.USER_WORK,
        capabilities=("model:request", "tool:call", "task:complete"),
        context_scope=("workspace",),
        max_requests=5,
        max_tokens=500,
        idempotency_key=new_id("idem"),
        adapter_plan={
            "adapter": "fake",
            "script": [{"kind": "tool", "tool_id": "mcp.uninstalled"}],
        },
    )
    task_id = task.envelope.task_id
    runtime.start(task_id)
    outcome = runtime.step(task_id)

    assert outcome.kind == "failed"
    assert "catalog denied" in runtime.get(task_id).error
    assert tools.call_count() == 0
    assert runtime.get(task_id).state is TaskState.FAILED


def test_enabled_tool_runs_through_the_catalog(tmp_path):
    base = tmp_path / "harness"
    authority = IdentityAuthority(base)
    catalog, stable_id, _ = _installed_catalog(base)
    model = FakeModelGateway(authority=authority)
    tools = FakeToolExecutor(
        authority=authority,
        handlers={stable_id: lambda args: {"echo": args.get("value", "")}},
    )
    runtime = HarnessRuntime(
        base,
        model_gateway=model,
        tool_executor=tools,
        authority=authority,
        catalog=catalog,
    )
    task = runtime.create_task(
        owner="user:local",
        lane=Lane.USER,
        purpose=TaskPurpose.USER_WORK,
        capabilities=("model:request", "tool:call", "task:complete"),
        context_scope=("workspace",),
        max_requests=5,
        max_tokens=500,
        idempotency_key=new_id("idem"),
        adapter_plan={
            "adapter": "fake",
            "script": [
                {"kind": "tool", "tool_id": stable_id, "args": {"value": "hi"}},
                {"kind": "complete"},
            ],
        },
    )
    task_id = task.envelope.task_id
    runtime.start(task_id)
    final = runtime.run(task_id)

    assert final.state is TaskState.COMPLETED
    assert tools.call_count(stable_id) == 1
    assert tools.calls[0]["arguments"] == {"value": "hi"}
