"""Small filesystem helpers for the harness state directory.

The harness keeps its own state under ``<HONEYOS_HOME>/harness`` so the live
release, the memory database and user configuration are never touched by a
work session.  Each store takes an explicit base path (tests pass ``tmp_path``)
and resolves the default lazily so importing this module never creates files.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterator, Mapping

try:  # pragma: no cover - platform dependent
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]


class HarnessStateError(RuntimeError):
    """Raised when persisted harness state is unreadable or inconsistent."""


def default_harness_home() -> Path:
    from honeyos.core.constants import get_honeyos_home

    return get_honeyos_home() / "harness"


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessStateError(f"unreadable harness state: {path}") from exc


def atomic_write_json(path: Path, payload: Any) -> None:
    """Write JSON without leaving a half-written file on crash/power loss."""

    ensure_dir(path.parent)
    descriptor, temp_path = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise


def append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    ensure_dir(path.parent)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise HarnessStateError(f"corrupt harness log line in {path}") from exc
    return records


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Serialise writers across threads/processes where the OS supports it."""

    ensure_dir(path.parent)
    with open(path, "a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


__all__ = [
    "HarnessStateError",
    "append_jsonl",
    "atomic_write_json",
    "default_harness_home",
    "ensure_dir",
    "file_lock",
    "read_json",
    "read_jsonl",
]
