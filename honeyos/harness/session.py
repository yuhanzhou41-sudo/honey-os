"""Work-session context assembly, compaction and artifact storage.

Rules enforced here (H1-03):

* identity/persona and memory blocks are selected by the task's authorized
  context scope; a scope that was revoked is filtered out even if a checkpoint
  still references it;
* compaction applies to the *work* history only, and keeps the real message
  ids as references instead of rewriting chat history;
* oversized tool output is externalized to an owner-scoped artifact store and
  passed as a reference, never inlined into the next request.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, Sequence

from honeyos.harness.adapter import HarnessContext
from honeyos.harness.contracts import TaskEnvelope, iso, utc_now
from honeyos.harness.store import atomic_write_json, ensure_dir, read_json


class ScopeDenied(RuntimeError):
    """The caller asked for context or an artifact outside its authorized scope."""


@dataclass(frozen=True)
class ContextItem:
    item_id: str
    kind: str
    scope: str
    text: str
    revoked: bool = False


class ContextSource(Protocol):
    def items(self, scopes: Iterable[str]) -> Sequence[ContextItem]: ...


@dataclass(frozen=True)
class CompactedHistory:
    kept: tuple[dict[str, Any], ...]
    message_refs: tuple[str, ...]
    dropped_count: int
    externalized_refs: tuple[str, ...] = ()
    summary: str = ""


@dataclass(frozen=True)
class ArtifactRecord:
    ref: str
    owner: str
    task_id: str
    scope: str
    kind: str
    size: int
    sha256: str
    created_at: str
    shared_with: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "owner": self.owner,
            "task_id": self.task_id,
            "scope": self.scope,
            "kind": self.kind,
            "size": self.size,
            "sha256": self.sha256,
            "created_at": self.created_at,
            "shared_with": list(self.shared_with),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ArtifactRecord":
        return cls(
            ref=payload["ref"],
            owner=payload["owner"],
            task_id=payload["task_id"],
            scope=payload["scope"],
            kind=payload.get("kind") or "tool_result",
            size=int(payload.get("size") or 0),
            sha256=payload.get("sha256") or "",
            created_at=payload.get("created_at") or "",
            shared_with=tuple(payload.get("shared_with") or ()),
        )


class ArtifactStore:
    """Owner/scope-scoped blobs used for large tool results and outputs."""

    def __init__(self, base: Path, *, inline_limit: int = 2000) -> None:
        self.base = Path(base)
        self._root = self.base / "artifacts"
        self._index = self.base / "artifacts" / "index.json"
        self.inline_limit = inline_limit

    def _load(self) -> dict[str, dict[str, Any]]:
        return read_json(self._index, default={}) or {}

    def _blob_path(self, ref: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", ref)
        return self._root / f"{safe}.bin"

    def put(
        self,
        data: bytes | str,
        *,
        envelope: TaskEnvelope,
        scope: str,
        kind: str = "tool_result",
    ) -> str:
        raw = data.encode("utf-8") if isinstance(data, str) else data
        ref = f"art_{hashlib.sha256(raw).hexdigest()[:24]}"
        ensure_dir(self._root)
        path = self._blob_path(ref)
        if not path.exists():
            path.write_bytes(raw)
        index = self._load()
        index[ref] = ArtifactRecord(
            ref=ref,
            owner=envelope.owner,
            task_id=envelope.task_id,
            scope=scope,
            kind=kind,
            size=len(raw),
            sha256=hashlib.sha256(raw).hexdigest(),
            created_at=iso(utc_now()),
        ).to_dict()
        atomic_write_json(self._index, index)
        return ref

    def record(self, ref: str) -> ArtifactRecord | None:
        payload = self._load().get(ref)
        return ArtifactRecord.from_dict(payload) if payload else None

    def read(self, ref: str, *, envelope: TaskEnvelope, revoked_scopes: Iterable[str] = ()) -> bytes:
        record = self.record(ref)
        if record is None:
            raise KeyError(f"unknown artifact {ref}")
        if record.scope in set(revoked_scopes):
            raise ScopeDenied(f"artifact scope {record.scope} was revoked")
        if record.owner != envelope.owner and envelope.owner not in record.shared_with:
            raise ScopeDenied("artifact belongs to another owner")
        task_scope = f"task:{envelope.task_id}"
        if (
            record.scope not in envelope.context_scope
            and record.scope != task_scope
            and record.scope not in record.shared_with
        ):
            raise ScopeDenied("artifact scope is outside the task context scope")
        return self._blob_path(ref).read_bytes()

    def share(self, ref: str, *, envelope: TaskEnvelope, with_owner: str) -> ArtifactRecord:
        """Explicitly share one artifact version; the original stays private."""

        record = self.record(ref)
        if record is None:
            raise KeyError(f"unknown artifact {ref}")
        if record.owner != envelope.owner:
            raise ScopeDenied("only the owner can share this artifact")
        if with_owner in record.shared_with:
            return record
        index = self._load()
        updated = ArtifactRecord(
            ref=record.ref,
            owner=record.owner,
            task_id=record.task_id,
            scope=record.scope,
            kind=record.kind,
            size=record.size,
            sha256=record.sha256,
            created_at=record.created_at,
            shared_with=record.shared_with + (with_owner,),
        )
        index[ref] = updated.to_dict()
        atomic_write_json(self._index, index)
        return updated


@dataclass
class WorkSession:
    """Assemble one bounded work context for a task envelope."""

    artifacts: ArtifactStore
    source: ContextSource | None = None
    inline_limit: int = 2000
    last_context: HarnessContext = field(default_factory=HarnessContext)

    def build(
        self,
        envelope: TaskEnvelope,
        *,
        history: Sequence[Mapping[str, Any]] = (),
        revoked_scopes: Iterable[str] = (),
        identity_block: str = "",
    ) -> HarnessContext:
        revoked = tuple(sorted(set(revoked_scopes)))
        blocks: list[str] = []
        if self.source is not None:
            for item in self.source.items(envelope.context_scope):
                if item.revoked or item.scope in revoked:
                    continue
                if item.kind == "identity":
                    identity_block = identity_block or item.text
                    continue
                if item.kind == "memory":
                    blocks.append(item.text)
        compacted = self.compact(history, envelope=envelope, revoked_scopes=revoked)
        context = HarnessContext(
            identity_block=identity_block,
            memory_blocks=tuple(blocks),
            message_refs=compacted.message_refs,
            history_ref=self._persist_history(envelope, compacted),
            artifacts=compacted.externalized_refs,
            revoked_scopes=revoked,
        )
        self.last_context = context
        return context

    def _persist_history(self, envelope: TaskEnvelope, compacted: CompactedHistory) -> str:
        if not compacted.kept and not compacted.message_refs:
            return ""
        payload = {
            "task_id": envelope.task_id,
            "owner": envelope.owner,
            "kept": list(compacted.kept),
            "message_refs": list(compacted.message_refs),
            "dropped_count": compacted.dropped_count,
            "externalized_refs": list(compacted.externalized_refs),
            "summary": compacted.summary,
            "written_at": iso(utc_now()),
        }
        path = self.artifacts.base / "sessions" / f"{envelope.task_id}.json"
        atomic_write_json(path, payload)
        return str(path.name)

    def compact(
        self,
        history: Sequence[Mapping[str, Any]],
        *,
        envelope: TaskEnvelope,
        keep_last: int = 4,
        revoked_scopes: Iterable[str] = (),
    ) -> CompactedHistory:
        """Compact work history, preserving every real message reference."""

        revoked = set(revoked_scopes)
        messages = [
            dict(message)
            for message in history
            if str(message.get("scope") or "") not in revoked
        ]
        refs = tuple(str(message.get("id") or "") for message in messages if message.get("id"))
        if len(messages) <= keep_last:
            return CompactedHistory(tuple(messages), refs, 0)

        head = messages[:1]
        tail = messages[-keep_last:]
        dropped = messages[1:-keep_last]
        externalized: list[str] = []
        for message in tail:
            content = message.get("content")
            if isinstance(content, str) and len(content) > self.inline_limit:
                ref = self.artifacts.put(
                    content,
                    envelope=envelope,
                    scope=str(message.get("scope") or f"task:{envelope.task_id}"),
                    kind="compacted_message",
                )
                message["content"] = f"[externalized {ref}]"
                externalized.append(ref)
        summary = json.dumps(
            {"dropped_messages": len(dropped), "message_refs": [str(m.get("id") or "") for m in dropped]},
            ensure_ascii=False,
        )
        for message in dropped:
            content = message.get("content")
            if isinstance(content, str) and len(content) > self.inline_limit:
                ref = self.artifacts.put(
                    content,
                    envelope=envelope,
                    scope=str(message.get("scope") or f"task:{envelope.task_id}"),
                    kind="compacted_message",
                )
                externalized.append(ref)
        return CompactedHistory(
            kept=tuple(head + tail),
            message_refs=refs,
            dropped_count=len(dropped),
            externalized_refs=tuple(externalized),
            summary=summary,
        )


__all__ = [
    "ArtifactRecord",
    "ArtifactStore",
    "CompactedHistory",
    "ContextItem",
    "ContextSource",
    "ScopeDenied",
    "WorkSession",
]
