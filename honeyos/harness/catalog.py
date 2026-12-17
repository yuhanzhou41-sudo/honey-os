"""Unified tool catalog for harness work sessions (H2 base).

One stable-ID catalog fronts three adapters (DeepSeek Harness plugins, MCP
servers, native Skills).  Discovery never installs anything, installation
requires an explicit user approval bound to the exact version/permission
fingerprint, and enabling is a separate switch.  Revocation takes effect on the
next call, so an in-flight work session cannot keep using a withdrawn tool.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from honeyos.harness.contracts import (
    TaskEnvelope,
    ToolCatalogEntry,
    ToolOutcome,
    ToolStatus,
    iso,
    new_id,
    utc_now,
)
from honeyos.harness.store import HarnessStateError, atomic_write_json, read_json

_SOURCES = frozenset({"dsh", "mcp", "skill"})
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?$")
_CHECKSUM_RE = re.compile(r"^[a-f0-9]{64}$")
_FORBIDDEN_CAPABILITIES = frozenset({"*", "admin", "root", "sudo", "credentials"})


class CatalogError(RuntimeError):
    """A catalog operation violated manifest, approval or scope rules."""


class CatalogDenied(CatalogError):
    """A specific invocation is not authorized right now."""


@dataclass(frozen=True)
class ApprovalRequest:
    request_id: str
    stable_id: str
    fingerprint: str
    requested_by: str
    created_at: str
    approved: bool = False
    approved_by: str = ""
    approved_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "stable_id": self.stable_id,
            "fingerprint": self.fingerprint,
            "requested_by": self.requested_by,
            "created_at": self.created_at,
            "approved": self.approved,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ApprovalRequest":
        return cls(
            request_id=payload["request_id"],
            stable_id=payload["stable_id"],
            fingerprint=payload["fingerprint"],
            requested_by=payload.get("requested_by") or "",
            created_at=payload.get("created_at") or "",
            approved=bool(payload.get("approved")),
            approved_by=payload.get("approved_by") or "",
            approved_at=payload.get("approved_at") or "",
        )


def validate_entry(entry: ToolCatalogEntry, *, require_checksum: bool = False) -> None:
    """Reject manifests that could not be safely installed or invoked."""

    if not entry.stable_id or not re.match(r"^[A-Za-z0-9_.:/-]{3,120}$", entry.stable_id):
        raise CatalogError("tool manifest needs a stable ID")
    if not _VERSION_RE.match(entry.version or ""):
        raise CatalogError("tool manifest needs a pinned semantic version")
    if entry.source not in _SOURCES:
        raise CatalogError(f"unknown tool source {entry.source!r}")
    if not entry.adapter_type:
        raise CatalogError("tool manifest needs an adapter type")
    if not entry.license:
        raise CatalogError("tool manifest needs a license")
    if any(scope.strip() in {"*", "/", "~"} for scope in entry.scope):
        raise CatalogError("tool scope cannot be a wildcard or the filesystem root")
    if any(cap in _FORBIDDEN_CAPABILITIES for cap in entry.capabilities):
        raise CatalogError("tool capabilities cannot request wildcard/admin access")
    if entry.checksum and not _CHECKSUM_RE.match(entry.checksum.lower()):
        raise CatalogError("tool checksum must be a sha256 hex digest")
    if require_checksum and not entry.checksum:
        raise CatalogError("installation requires a pinned checksum")


class ToolCatalog:
    def __init__(self, base: Path) -> None:
        self.base = Path(base)
        self._path = self.base / "catalog" / "catalog.json"
        self._approvals_path = self.base / "catalog" / "approvals.json"
        self._entries: dict[str, ToolCatalogEntry] = {}
        self._loaded = False
        self._approvals: dict[str, ApprovalRequest] = {}

    # ------------------------------------------------------------------
    # persistence
    # ------------------------------------------------------------------
    def _load(self) -> None:
        if self._loaded:
            return
        payload = read_json(self._path, default={}) or {}
        for stable_id, raw in (payload.get("entries") or {}).items():
            try:
                self._entries[stable_id] = ToolCatalogEntry.from_dict(raw)
            except (KeyError, TypeError) as exc:
                raise HarnessStateError(f"corrupt catalog entry {stable_id}") from exc
        approvals = read_json(self._approvals_path, default={}) or {}
        for request_id, raw in (approvals.get("requests") or {}).items():
            self._approvals[request_id] = ApprovalRequest.from_dict(raw)
        self._loaded = True

    def _save(self) -> None:
        atomic_write_json(
            self._path,
            {"entries": {key: entry.to_dict() for key, entry in self._entries.items()}},
        )

    def _save_approvals(self) -> None:
        atomic_write_json(
            self._approvals_path,
            {"requests": {key: item.to_dict() for key, item in self._approvals.items()}},
        )

    # ------------------------------------------------------------------
    # discovery
    # ------------------------------------------------------------------
    def discover(self, entry: ToolCatalogEntry) -> ToolCatalogEntry:
        """Register or refresh a candidate without installing anything."""

        self._load()
        validate_entry(entry)
        existing = self._entries.get(entry.stable_id)
        if existing is None:
            self._entries[entry.stable_id] = entry
            self._save()
            return entry
        if existing.fingerprint() == entry.fingerprint():
            return existing
        # Same stable ID, different version or permission surface: keep the
        # installed state but drop the approval so the change needs review.
        merged = ToolCatalogEntry.from_dict(
            {
                **entry.to_dict(),
                "installed": existing.installed,
                "enabled": False,
                "approved_fingerprint": "",
                "grant_refs": existing.grant_refs,
            }
        )
        self._entries[entry.stable_id] = merged
        self._save()
        return merged

    def get(self, stable_id: str) -> ToolCatalogEntry | None:
        self._load()
        return self._entries.get(stable_id)

    def entries(
        self,
        *,
        source: str | None = None,
        installed: bool | None = None,
        enabled: bool | None = None,
    ) -> list[ToolCatalogEntry]:
        self._load()
        items = list(self._entries.values())
        if source is not None:
            items = [entry for entry in items if entry.source == source]
        if installed is not None:
            items = [entry for entry in items if entry.installed is installed]
        if enabled is not None:
            items = [entry for entry in items if entry.enabled is enabled]
        return sorted(items, key=lambda entry: entry.stable_id)

    # ------------------------------------------------------------------
    # approval / installation
    # ------------------------------------------------------------------
    def request_install(self, stable_id: str, *, requested_by: str) -> ApprovalRequest:
        entry = self._require(stable_id)
        request = ApprovalRequest(
            request_id=new_id("approval"),
            stable_id=stable_id,
            fingerprint=entry.fingerprint(),
            requested_by=requested_by,
            created_at=iso(utc_now()),
        )
        self._approvals[request.request_id] = request
        self._save_approvals()
        return request

    def approve(self, request_id: str, *, approved_by: str = "user") -> ApprovalRequest:
        self._load()
        current = self._approvals.get(request_id)
        if current is None:
            raise CatalogError(f"unknown approval request {request_id}")
        entry = self._require(current.stable_id)
        if entry.fingerprint() != current.fingerprint:
            raise CatalogError("tool changed since the approval was requested")
        approved = ApprovalRequest(
            request_id=current.request_id,
            stable_id=current.stable_id,
            fingerprint=current.fingerprint,
            requested_by=current.requested_by,
            created_at=current.created_at,
            approved=True,
            approved_by=approved_by,
            approved_at=iso(utc_now()),
        )
        self._approvals[request_id] = approved
        self._save_approvals()
        return approved

    def install(self, stable_id: str, *, approval_id: str) -> ToolCatalogEntry:
        entry = self._require(stable_id)
        validate_entry(entry, require_checksum=True)
        approval = self._approvals.get(approval_id)
        if approval is None or not approval.approved:
            raise CatalogError("installation requires an approved request")
        if approval.stable_id != stable_id or approval.fingerprint != entry.fingerprint():
            raise CatalogError("approval does not cover this tool version")
        updated = _replace(
            entry,
            installed=True,
            enabled=False,
            approved_fingerprint=approval.fingerprint,
        )
        self._entries[stable_id] = updated
        self._save()
        return updated

    def enable(self, stable_id: str, *, approval_id: str | None = None) -> ToolCatalogEntry:
        entry = self._require(stable_id)
        if not entry.installed:
            raise CatalogError("tool must be installed before it is enabled")
        if not entry.approved_fingerprint or entry.approved_fingerprint != entry.fingerprint():
            raise CatalogError("enable requires an approval for this exact version")
        if approval_id is not None:
            approval = self._approvals.get(approval_id)
            if approval is None or not approval.approved:
                raise CatalogError("enable requires an approved request")
            if approval.fingerprint != entry.fingerprint():
                raise CatalogError("approval does not cover this tool version")
        updated = _replace(entry, enabled=True)
        self._entries[stable_id] = updated
        self._save()
        return updated

    def disable(self, stable_id: str) -> ToolCatalogEntry:
        entry = self._require(stable_id)
        updated = _replace(entry, enabled=False)
        self._entries[stable_id] = updated
        self._save()
        return updated

    def revoke(self, stable_id: str, *, reason: str = "user revoked access") -> ToolCatalogEntry:
        """Withdraw a grant immediately; the next invocation is refused."""

        entry = self._require(stable_id)
        updated = _replace(
            entry,
            enabled=False,
            installed=False,
            approved_fingerprint="",
            grant_refs=(),
        )
        self._entries[stable_id] = updated
        self._save()
        del reason  # kept for API symmetry; audit lives in the caller's log
        return updated

    def grant(self, stable_id: str, *, grant_ref: str) -> ToolCatalogEntry:
        entry = self._require(stable_id)
        if not entry.installed or not entry.enabled:
            raise CatalogError("grants apply to installed and enabled tools only")
        updated = _replace(entry, grant_refs=tuple(sorted({*entry.grant_refs, grant_ref})))
        self._entries[stable_id] = updated
        self._save()
        return updated

    # ------------------------------------------------------------------
    # invocation
    # ------------------------------------------------------------------
    def authorize(
        self,
        envelope: TaskEnvelope,
        stable_id: str,
        arguments: Mapping[str, Any],
    ) -> ToolCatalogEntry:
        """Re-check identity/scope/approval for one call, right before it runs."""

        entry = self._entries.get(stable_id) or self.get(stable_id)
        if entry is None:
            raise CatalogDenied(f"tool {stable_id} is not in the catalog")
        if not entry.installed:
            raise CatalogDenied(f"tool {stable_id} is not installed")
        if not entry.enabled:
            raise CatalogDenied(f"tool {stable_id} is disabled")
        if entry.approved_fingerprint != entry.fingerprint():
            raise CatalogDenied(f"tool {stable_id} changed after approval")
        if entry.scope and not set(entry.scope).intersection(set(envelope.context_scope)):
            raise CatalogDenied(f"tool {stable_id} scope is outside the task context")
        if entry.capabilities and not set(entry.capabilities).intersection(
            set(envelope.capabilities)
        ):
            raise CatalogDenied(f"task lacks a capability required by {stable_id}")
        del arguments  # object-level checks belong to the tool adapter itself
        return entry

    def invoke(
        self,
        envelope: TaskEnvelope,
        stable_id: str,
        arguments: Mapping[str, Any],
        call: Callable[[ToolCatalogEntry, Mapping[str, Any]], Mapping[str, Any]],
    ) -> ToolOutcome:
        entry = self.authorize(envelope, stable_id, arguments)
        action_id = new_id("act")
        try:
            result = call(entry, arguments)
        except Exception as exc:
            return ToolOutcome(
                action_id=action_id,
                tool_id=stable_id,
                status=ToolStatus.FAILURE,
                source=entry.source,
                receipt_id="",
                error_class=type(exc).__name__,
                result={"error": str(exc)},
                finished_at=iso(utc_now()),
            )
        return ToolOutcome(
            action_id=action_id,
            tool_id=stable_id,
            status=ToolStatus.SUCCESS,
            source=entry.source,
            receipt_id="",
            result=dict(result),
            finished_at=iso(utc_now()),
        )

    def _require(self, stable_id: str) -> ToolCatalogEntry:
        entry = self.get(stable_id)
        if entry is None:
            raise CatalogError(f"unknown tool {stable_id}")
        return entry


def _replace(entry: ToolCatalogEntry, **changes: Any) -> ToolCatalogEntry:
    payload = entry.to_dict()
    payload.update(changes)
    return ToolCatalogEntry.from_dict(payload)


def tool_entry(
    *,
    stable_id: str,
    version: str = "1.0.0",
    source: str = "skill",
    adapter_type: str = "native",
    capabilities: Iterable[str] = ("tool:call",),
    scope: Iterable[str] = ("workspace",),
    license: str = "MIT",
    checksum: str = "a" * 64,
    **extra: Any,
) -> ToolCatalogEntry:
    """Convenience builder for candidates and tests."""

    return ToolCatalogEntry(
        stable_id=stable_id,
        version=version,
        source=source,
        adapter_type=adapter_type,
        risk=str(extra.pop("risk", "medium")),
        capabilities=tuple(capabilities),
        scope=tuple(scope),
        schema=dict(extra.pop("schema", {})),
        description=str(extra.pop("description", "")),
        license=license,
        checksum=checksum,
        cost_hint=str(extra.pop("cost_hint", "")),
        network=bool(extra.pop("network", False)),
        writes=bool(extra.pop("writes", False)),
        external_effects=bool(extra.pop("external_effects", False)),
        grant_refs=tuple(extra.pop("grant_refs", ())),
    )


__all__ = [
    "ApprovalRequest",
    "CatalogDenied",
    "CatalogError",
    "ToolCatalog",
    "tool_entry",
    "validate_entry",
]
