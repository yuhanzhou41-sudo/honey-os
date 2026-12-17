"""Checkpoint persistence and resume validation.

A checkpoint stores only an opaque resume reference plus the bookkeeping the
runtime needs to decide whether reviving it is still legal: permission and
budget revisions, confirmed receipt ids and the pending-message cursor.
Credentials never enter this file; ``_assert_no_secrets`` rejects obvious
secret material before it reaches disk.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from honeyos.harness.contracts import Checkpoint, CheckpointState, iso, utc_now
from honeyos.harness.store import atomic_write_json, read_json

_SECRET_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|secret|password|passwd|access[_-]?token|refresh[_-]?token|"
    r"authorization|bearer|private[_-]?key|client[_-]?secret|session[_-]?token)"
)
_SECRET_VALUE_RE = re.compile(r"(?i)\b(sk-[a-z0-9]{8,}|ghp_[a-z0-9]{8,}|xox[bp]-[a-z0-9-]{8,})")


class CheckpointError(RuntimeError):
    """A checkpoint cannot be persisted or safely resumed."""


def _assert_no_secrets(payload: Any, *, path: str = "checkpoint") -> None:
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if _SECRET_KEY_RE.search(str(key)):
                raise CheckpointError(f"refusing to persist secret field {path}.{key}")
            _assert_no_secrets(value, path=f"{path}.{key}")
    elif isinstance(payload, (list, tuple)):
        for index, value in enumerate(payload):
            _assert_no_secrets(value, path=f"{path}[{index}]")
    elif isinstance(payload, str):
        if _SECRET_VALUE_RE.search(payload):
            raise CheckpointError(f"refusing to persist credential-like value at {path}")


class CheckpointStore:
    def __init__(self, base: Path) -> None:
        self.base = Path(base)
        self._dir = self.base / "checkpoints"

    def _path(self, task_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id)
        return self._dir / f"{safe}.json"

    def save(self, checkpoint: Checkpoint) -> Checkpoint:
        payload = checkpoint.to_dict()
        _assert_no_secrets(payload)
        atomic_write_json(self._path(checkpoint.task_id), payload)
        return checkpoint

    def load(self, task_id: str) -> Checkpoint | None:
        payload = read_json(self._path(task_id))
        if payload is None:
            return None
        return Checkpoint.from_dict(payload)

    def exists(self, task_id: str) -> bool:
        return self._path(task_id).exists()

    def list(self) -> list[Checkpoint]:
        if not self._dir.exists():
            return []
        items: list[Checkpoint] = []
        for path in sorted(self._dir.glob("*.json")):
            payload = read_json(path)
            if payload:
                items.append(Checkpoint.from_dict(payload))
        return items

    def invalidate(self, task_id: str, *, note: str) -> Checkpoint | None:
        """Mark a checkpoint non-resumable without deleting its audit trail."""

        current = self.load(task_id)
        if current is None:
            return None
        updated = Checkpoint(
            checkpoint_id=current.checkpoint_id,
            task_id=current.task_id,
            adapter_id=current.adapter_id,
            provider_id=current.provider_id,
            resume_ref=current.resume_ref,
            phase=current.phase,
            confirmed_receipt_ids=current.confirmed_receipt_ids,
            pending_message_cursor=current.pending_message_cursor,
            permission_revision=current.permission_revision,
            budget_revision=current.budget_revision,
            state=CheckpointState.NEEDS_RECHECK,
            created_at=iso(utc_now()),
            note=note,
        )
        return self.save(updated)


def resume_blockers(
    checkpoint: Checkpoint,
    *,
    permission_revision: int,
    budget_revision: int,
    remaining_requests: int,
    remaining_tokens: int,
    revoked_scopes: Iterable[str] = (),
    required_scope: Iterable[str] = (),
) -> list[str]:
    """Return the reasons a checkpoint may not resume.  Empty means allowed."""

    blockers: list[str] = []
    if checkpoint.state is not CheckpointState.RESUMABLE:
        blockers.append(f"checkpoint state is {checkpoint.state.value}")
    if checkpoint.permission_revision != permission_revision:
        blockers.append("permission revision changed after checkpoint")
    if checkpoint.budget_revision != budget_revision:
        blockers.append("budget revision changed after checkpoint")
    if remaining_requests <= 0 or remaining_tokens <= 0:
        blockers.append("budget exhausted")
    revoked = set(revoked_scopes)
    lost = sorted(revoked.intersection(required_scope))
    if lost:
        blockers.append("revoked scope required by task: " + ", ".join(lost))
    return blockers


__all__ = ["CheckpointError", "CheckpointStore", "resume_blockers"]
