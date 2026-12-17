"""Replaceable work-session adapters.

The runtime owns identity, permission, budget and receipts; an adapter only
proposes the next step (a model request, a tool call, a checkpoint, or
completion).  This keeps the DeepSeek Harness dependency optional and
fail-closed: ``DshHarnessAdapter`` refuses to start unless it was explicitly
enabled *and* the pinned SDK imports, and it never inherits provider
credentials from the host environment.

``FakeHarnessAdapter`` is the deterministic adapter used by the H1 gate: it
executes a scripted plan so start/pause/resume/cancel, receipts, budget
refusal and restart idempotency can be verified without any network call.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol

from honeyos.harness.contracts import (
    Checkpoint,
    TaskEnvelope,
    ToolOutcome,
    ToolStatus,
)


class HarnessUnavailable(RuntimeError):
    """The requested adapter cannot run under the current environment."""


@dataclass(frozen=True)
class HarnessAction:
    kind: str
    payload: dict[str, Any]
    capability: str

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "payload": self.payload, "capability": self.capability}


@dataclass
class HarnessContext:
    """Bounded context handed to an adapter.  Contains no credentials."""

    identity_block: str = ""
    memory_blocks: tuple[str, ...] = ()
    message_refs: tuple[str, ...] = ()
    history_ref: str = ""
    artifacts: tuple[str, ...] = ()
    revoked_scopes: tuple[str, ...] = ()


class HarnessAdapter(Protocol):
    adapter_id: str
    provider_id: str

    def start(self, envelope: TaskEnvelope, context: HarnessContext) -> None: ...

    def restore(
        self, checkpoint: Checkpoint, envelope: TaskEnvelope, context: HarnessContext
    ) -> None: ...

    def next_action(self) -> HarnessAction | None: ...

    def record(self, action_id: str, outcome: ToolOutcome) -> None: ...

    def pause(self, task_id: str) -> str: ...

    def cancel(self, task_id: str) -> None: ...

    def close(self) -> None: ...


# ----------------------------------------------------------------------
# Deterministic adapter used by the fake gate
# ----------------------------------------------------------------------
_MODEL_STEP = "model"
_TOOL_STEP = "tool"
_CHECKPOINT_STEP = "checkpoint"
_COMPLETE_STEP = "complete"


@dataclass
class FakeHarnessAdapter:
    """Scripted adapter: one list entry per work step."""

    script: list[dict[str, Any]]
    adapter_id: str = "fake"
    provider_id: str = "fake-provider"
    _index: int = 0
    _trace: list[dict[str, Any]] = field(default_factory=list)
    _canceled: bool = False
    _started: bool = False
    _envelope: TaskEnvelope | None = None

    def start(self, envelope: TaskEnvelope, context: HarnessContext) -> None:
        self._envelope = envelope
        self._index = 0
        self._trace = []
        self._canceled = False
        self._started = True
        self._trace.append({"kind": "start", "message_refs": list(context.message_refs)})

    def restore(
        self, checkpoint: Checkpoint, envelope: TaskEnvelope, context: HarnessContext
    ) -> None:
        self._envelope = envelope
        self._canceled = False
        self._started = True
        try:
            self._index = int(checkpoint.resume_ref.split(":")[-1])
        except ValueError as exc:  # pragma: no cover - defensive
            raise HarnessUnavailable("checkpoint resume reference is not restorable") from exc
        self._trace.append(
            {
                "kind": "restore",
                "at": self._index,
                "message_refs": list(context.message_refs),
            }
        )

    def next_action(self) -> HarnessAction | None:
        if self._canceled or self._index >= len(self.script):
            return None
        step = self.script[self._index]
        kind = str(step.get("kind") or _MODEL_STEP)
        if kind == _COMPLETE_STEP:
            return HarnessAction(kind="complete", payload={}, capability="task:complete")
        if kind == _CHECKPOINT_STEP:
            return HarnessAction(
                kind="checkpoint",
                payload={"phase": step.get("phase") or f"step-{self._index}"},
                capability="task:checkpoint",
            )
        if kind == _TOOL_STEP:
            return HarnessAction(
                kind="tool_call",
                payload={
                    "tool_id": step.get("tool_id") or "noop",
                    "arguments": dict(step.get("args") or {}),
                    "source": step.get("source") or "native",
                    "result": dict(step.get("result") or {}),
                    "simulate": step.get("simulate") or "success",
                },
                capability=step.get("capability") or "tool:call",
            )
        return HarnessAction(
            kind="model_request",
            payload={
                "tokens_in": int(step.get("tokens_in") or 0),
                "tokens_out": int(step.get("tokens_out") or 0),
                "purpose": step.get("purpose") or "work_step",
                "provider_id": self.provider_id,
            },
            capability="model:request",
        )

    def record(self, action_id: str, outcome: ToolOutcome) -> None:
        self._trace.append(
            {
                "kind": "result",
                "action_id": action_id,
                "status": outcome.status.value,
                "tool_id": outcome.tool_id,
            }
        )
        if outcome.status is ToolStatus.UNKNOWN:
            # Do not advance: the runtime must reconcile before retrying.
            return
        self._index += 1

    def pause(self, task_id: str) -> str:
        return f"step:{self._index}"

    def cancel(self, task_id: str) -> None:
        self._canceled = True

    def close(self) -> None:
        self._started = False

    def transcript(self) -> list[dict[str, Any]]:
        return list(self._trace)

    @property
    def finished(self) -> bool:
        return self._index >= len(self.script) or self._canceled


def fake_plan(
    *,
    model_steps: int = 1,
    tool_id: str = "noop",
    tokens_in: int = 120,
    tokens_out: int = 40,
    checkpoint_every: int = 1,
    checkpoints: int = 1,
) -> list[dict[str, Any]]:
    """Build a small deterministic plan used by tests and the fake gate."""

    plan: list[dict[str, Any]] = []
    for index in range(model_steps):
        plan.append({"kind": _MODEL_STEP, "tokens_in": tokens_in, "tokens_out": tokens_out})
        plan.append({"kind": _TOOL_STEP, "tool_id": tool_id, "args": {"index": index}})
        if checkpoints and (index + 1) % max(1, checkpoint_every) == 0:
            plan.append({"kind": _CHECKPOINT_STEP, "phase": f"after-step-{index}"})
    plan.append({"kind": _COMPLETE_STEP})
    return plan


# ----------------------------------------------------------------------
# DeepSeek Harness adapter (fail-closed, never auto-enabled)
# ----------------------------------------------------------------------
# Verified 2026-12-17 against the official repository/release:
#   repo  https://github.com/deepseek-ai/deepseek-harness
#   tag   dsh-v0.3.0-rc.2 (commit 3c8592f5417a5cb74e52832ac656260f3a3b58ee)
#   sdist/wheel deepseek-harness-sdk==0.3.0rc2 (MIT)
# The upstream Python SDK exposes run/start_session/resume_session/close only:
# there is no pause, cancel or Codex/OAuth transport, so the H0 gate cannot be
# declared passed.  Keep the adapter unavailable until that is resolved.
PINNED_DSH_VERSION = "0.3.0rc2"
PINNED_DSH_TAG = "dsh-v0.3.0-rc.2"
PINNED_DSH_COMMIT = "3c8592f5417a5cb74e52832ac656260f3a3b58ee"

_SECRET_ENV_HINTS = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "CREDENTIAL",
    "AUTH",
    "PROXY",
    "SESSION",
    "COOKIE",
)
_SAFE_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TZ",
    "TMPDIR",
    "SYSTEMROOT",
    "WINDIR",
    "PATHEXT",
    "COMSPEC",
    "PYTHONPATH",
)


def build_isolated_env(
    base_env: Mapping[str, str] | None = None,
    *,
    dsh_home: Path,
    workspace: Path,
) -> dict[str, str]:
    """Return a minimal environment for an external harness process.

    Only a small allowlist survives and every credential-shaped variable is
    dropped, so a harness process cannot spend on a provider account or read a
    host session token.  ``DSH_HOME``/workspace point at the isolated dirs.
    """

    source = dict(os.environ if base_env is None else base_env)
    env: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        if key in source:
            env[key] = source[key]
    for key, value in source.items():
        upper = key.upper()
        if not upper.startswith("DSH_"):
            continue
        if any(hint in upper for hint in _SECRET_ENV_HINTS):
            continue
        env[key] = value
    env["DSH_HOME"] = str(dsh_home)
    env["DSH_WORKSPACE"] = str(workspace)
    env["HONEYOS_HARNESS"] = "1"
    env["HONEYOS_HARNESS_EXTERNAL"] = "1"
    return env


class DshHarnessAdapter:
    """Placeholder adapter for the upstream DeepSeek Harness SDK.

    The H0 gate (install a pinned official SDK, verify Codex transport and
    pause semantics in an isolated home) has not been completed in this
    repository, so the adapter is intentionally unavailable: constructing it
    without ``allow=True`` or without the SDK raises instead of silently
    falling back to a bundled provider.
    """

    adapter_id = "deepseek-harness"
    provider_id = "honeyos-model-gateway"

    def __init__(
        self,
        *,
        allow: bool = False,
        dsh_home: Path | None = None,
        workspace: Path | None = None,
    ) -> None:
        if not allow:
            raise HarnessUnavailable(
                "DeepSeek Harness adapter is disabled (H0 gate not passed)"
            )
        try:  # pragma: no cover - requires the optional upstream SDK
            import deepseek_harness  # noqa: F401
        except ImportError as exc:
            raise HarnessUnavailable(
                "DeepSeek Harness SDK is not installed; pin the official release before enabling"
            ) from exc
        if dsh_home is None or workspace is None:
            raise HarnessUnavailable("DSH_HOME and workspace must be explicit")
        self.env = build_isolated_env(dsh_home=dsh_home, workspace=workspace)

    def start(self, envelope: TaskEnvelope, context: HarnessContext) -> None:
        raise HarnessUnavailable("DeepSeek Harness start() is not implemented yet")

    def restore(
        self, checkpoint: Checkpoint, envelope: TaskEnvelope, context: HarnessContext
    ) -> None:
        raise HarnessUnavailable("DeepSeek Harness restore() is not implemented yet")

    def next_action(self) -> HarnessAction | None:
        raise HarnessUnavailable("DeepSeek Harness adapter is unavailable")

    def record(self, action_id: str, outcome: ToolOutcome) -> None:
        raise HarnessUnavailable("DeepSeek Harness adapter is unavailable")

    def pause(self, task_id: str) -> str:
        raise HarnessUnavailable("DeepSeek Harness pause() is not implemented yet")

    def cancel(self, task_id: str) -> None:
        raise HarnessUnavailable("DeepSeek Harness cancel() is not implemented yet")

    def close(self) -> None:
        return None


def dsh_available() -> bool:
    """Report whether the upstream SDK is importable (H0 evidence)."""

    try:  # pragma: no cover - depends on optional install
        import deepseek_harness  # noqa: F401
    except ImportError:
        return False
    return True


@dataclass(frozen=True)
class DshCapabilities:
    """What the pinned upstream SDK can and cannot do right now.

    Recorded from the real 0.3.0rc2 package: it can start a session, run one
    prompt and resume a session by id; it has no pause/cancel API and no
    Codex/OAuth transport, and every model route needs a credential.
    """

    sdk_available: bool
    sdk_version: str
    pinned_version: str = PINNED_DSH_VERSION
    pinned_tag: str = PINNED_DSH_TAG
    pinned_commit: str = PINNED_DSH_COMMIT
    resume_session: bool = True
    pause: bool = False
    cancel: bool = False
    codex_transport: bool = False
    requires_credential: bool = True
    credential_present: bool = False
    notes: str = (
        "pause is only a coordinator-side stop between steps; an in-flight "
        "request cannot be interrupted and must be reported as such"
    )


def probe_dsh(env: Mapping[str, str] | None = None) -> DshCapabilities:
    """Inspect the installed SDK without starting a runtime or spending tokens."""

    version = ""
    available = dsh_available()
    if available:  # pragma: no cover - depends on optional install
        try:
            from importlib import metadata

            version = metadata.version("deepseek-harness-sdk")
        except Exception:
            version = ""
    source = os.environ if env is None else env
    return DshCapabilities(
        sdk_available=available,
        sdk_version=version,
        credential_present=bool(source.get("DEEPSEEK_API_KEY", "").strip()),
    )


__all__ = [
    "DshCapabilities",
    "DshHarnessAdapter",
    "FakeHarnessAdapter",
    "HarnessAction",
    "HarnessAdapter",
    "HarnessContext",
    "HarnessUnavailable",
    "PINNED_DSH_COMMIT",
    "PINNED_DSH_TAG",
    "PINNED_DSH_VERSION",
    "build_isolated_env",
    "dsh_available",
    "fake_plan",
    "probe_dsh",
]
