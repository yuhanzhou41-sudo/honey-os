"""Permission adapter between harness tool calls and the effect policy.

Harness work runs unattended: there is no interactive approval prompt inside a
model-driven work loop.  Therefore an effect that the shared policy classifies
as ``CONSENT`` (crossing a user boundary, external commit, destructive, or
unattended) is refused rather than auto-approved.  Only ``DIRECT`` effects with
an explicit capability grant proceed, which keeps S5-style consent boundaries
intact for autonomous and background work.
"""

from __future__ import annotations

from typing import Iterable, Mapping

from honeyos.tools.permission_policy import Effect, RiskTier, decide_effect

_WRITE_TOOLS = frozenset({"write_file", "edit_file", "patch", "document_create"})
_SEND_TOOLS = frozenset({"send_message", "email_send", "post_message"})
_EXTERNAL_TOOLS = frozenset({"web_fetch", "web_search", "browser_navigate", "x_search"})
_SECRET_TOOLS = frozenset({"read_secret", "credential_read"})


def effect_for_tool(
    tool_id: str,
    arguments: Mapping[str, object],
    *,
    unattended: bool,
    workspace_roots: Iterable[str] = (),
) -> Effect:
    """Normalize one tool call into the shared effect vocabulary."""

    target = str(arguments.get("path") or arguments.get("target") or arguments.get("url") or "")
    roots = tuple(str(root).rstrip("/") for root in workspace_roots if root)
    in_workspace = bool(target) and any(
        target == root or target.startswith(root + "/") for root in roots
    )
    if tool_id in _SECRET_TOOLS:
        return Effect("read_secret", target=target, internal_secret=True)
    if tool_id in _SEND_TOOLS:
        return Effect("send", target=target, external_commit=True, unattended=unattended)
    if tool_id in _WRITE_TOOLS:
        return Effect(
            "write_file",
            target=target,
            in_workspace=in_workspace,
            destructive=bool(arguments.get("destructive")),
            unattended=unattended and not in_workspace,
        )
    if tool_id in _EXTERNAL_TOOLS:
        return Effect("network", target=target, external_commit=True, unattended=unattended)
    # Ordinary local reads inside an authorized scope are not boundary events.
    return Effect("tool_call", target=target)


def gate_tool_effect(
    tool_id: str,
    arguments: Mapping[str, object],
    *,
    unattended: bool,
    workspace_roots: Iterable[str] = (),
) -> str | None:
    """Return a refusal reason, or ``None`` when the call may proceed."""

    effect = effect_for_tool(
        tool_id,
        arguments,
        unattended=unattended,
        workspace_roots=workspace_roots,
    )
    decision = decide_effect(effect)
    if decision.tier is RiskTier.DIRECT:
        return None
    if decision.tier is RiskTier.HARD_BLOCK:
        return "blocked: internal credential access is never allowed"
    return f"blocked: {decision.reason} (unattended work cannot approve it)"


__all__ = ["effect_for_tool", "gate_tool_effect"]
