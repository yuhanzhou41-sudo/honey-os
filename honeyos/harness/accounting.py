"""Receipts and lane-scoped budget accounting for harness tasks.

Every model request, compaction pass, fallback, sub-agent hop and tool call
writes one receipt.  Receipts are append-only (JSONL) and deduplicated on
``(task_id, action_id)`` so a retried delivery, a restarted task or a resumed
checkpoint can never double-charge the user.

Budgets are kept per lane.  The Honey lane has its own ceiling and can never
spend the user's remaining balance: when it is exhausted the call is refused
(``BudgetExhausted``) instead of silently falling back to another account.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from honeyos.harness.contracts import (
    Lane,
    ReceiptKind,
    ToolStatus,
    iso,
    new_id,
    utc_now,
)
from honeyos.harness.store import (
    append_jsonl,
    file_lock,
    read_jsonl,
)

_RECONCILE = "reconcile"
_RECEIPT = "receipt"


class BudgetExhausted(RuntimeError):
    """No remaining budget on the requested lane."""


@dataclass(frozen=True)
class Receipt:
    receipt_id: str
    task_id: str
    root_id: str
    owner: str
    lane: Lane
    action_id: str
    kind: ReceiptKind
    status: ToolStatus
    idempotency_key: str
    tokens_in: int = 0
    tokens_out: int = 0
    requests: int = 0
    cost_micros: int = 0
    created_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": _RECEIPT,
            "receipt_id": self.receipt_id,
            "task_id": self.task_id,
            "root_id": self.root_id,
            "owner": self.owner,
            "lane": self.lane.value,
            "action_id": self.action_id,
            "kind": self.kind.value,
            "status": self.status.value,
            "idempotency_key": self.idempotency_key,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "requests": self.requests,
            "cost_micros": self.cost_micros,
            "created_at": self.created_at,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Receipt":
        return cls(
            receipt_id=payload["receipt_id"],
            task_id=payload["task_id"],
            root_id=payload.get("root_id") or payload["task_id"],
            owner=payload.get("owner") or "",
            lane=Lane(payload["lane"]),
            action_id=payload["action_id"],
            kind=ReceiptKind(payload.get("kind", ReceiptKind.MODEL.value)),
            status=ToolStatus(payload.get("status", ToolStatus.SUCCESS.value)),
            idempotency_key=payload.get("idempotency_key") or "",
            tokens_in=int(payload.get("tokens_in") or 0),
            tokens_out=int(payload.get("tokens_out") or 0),
            requests=int(payload.get("requests") or 0),
            cost_micros=int(payload.get("cost_micros") or 0),
            created_at=payload.get("created_at") or "",
            metadata=dict(payload.get("metadata") or {}),
        )


@dataclass(frozen=True)
class Usage:
    requests: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_micros: int = 0

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.requests + other.requests,
            self.tokens_in + other.tokens_in,
            self.tokens_out + other.tokens_out,
            self.cost_micros + other.cost_micros,
        )


@dataclass(frozen=True)
class BudgetCaps:
    max_requests: int
    max_tokens: int


@dataclass(frozen=True)
class BudgetAvailability:
    allowed: bool
    lane: Lane
    reason: str
    remaining: Usage


@dataclass
class _Reservation:
    lane: Lane
    tokens: int
    requests: int


class ReceiptLedger:
    """Append-only receipt log with deterministic deduplication."""

    def __init__(self, base: Path) -> None:
        self.base = Path(base)
        self._path = self.base / "ledger" / "receipts.jsonl"
        self._lock_path = self.base / "ledger" / ".lock"
        self._cache: dict[tuple[str, str], Receipt] | None = None

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------
    def _load(self) -> dict[tuple[str, str], Receipt]:
        if self._cache is not None:
            return self._cache
        effective: dict[tuple[str, str], Receipt] = {}
        for record in read_jsonl(self._path):
            if record.get("type") != _RECEIPT:
                continue
            receipt = Receipt.from_dict(record)
            effective[(receipt.task_id, receipt.action_id)] = receipt
        self._cache = effective
        return effective

    def get(self, task_id: str, action_id: str) -> Receipt | None:
        return self._load().get((task_id, action_id))

    def receipts(self, *, task_id: str | None = None) -> list[Receipt]:
        items = list(self._load().values())
        if task_id is not None:
            items = [item for item in items if item.task_id == task_id]
        return sorted(items, key=lambda item: (item.created_at, item.receipt_id))

    def confirmed_ids(self, task_id: str) -> tuple[str, ...]:
        return tuple(
            receipt.receipt_id
            for receipt in self.receipts(task_id=task_id)
            if receipt.status is not ToolStatus.UNKNOWN
        )

    def totals(
        self,
        *,
        task_id: str | None = None,
        lane: Lane | None = None,
        owner: str | None = None,
        root_id: str | None = None,
    ) -> Usage:
        usage = Usage()
        for receipt in self._load().values():
            if task_id is not None and receipt.task_id != task_id:
                continue
            if lane is not None and receipt.lane is not lane:
                continue
            if owner is not None and receipt.owner != owner:
                continue
            if root_id is not None and receipt.root_id != root_id:
                continue
            usage = usage + Usage(
                requests=receipt.requests,
                tokens_in=receipt.tokens_in,
                tokens_out=receipt.tokens_out,
                cost_micros=receipt.cost_micros,
            )
        return usage

    # ------------------------------------------------------------------
    # writes
    # ------------------------------------------------------------------
    def append(
        self,
        receipt: Receipt,
        *,
        transaction_id: str | None = None,
    ) -> Receipt:
        """Record a receipt once.  A repeated action returns the first one."""

        key = (receipt.task_id, receipt.action_id)
        with file_lock(self._lock_path):
            self._cache = None  # re-read: another process may have written
            existing = self._load().get(key)
            if existing is not None:
                return existing
            for known in self._load().values():
                if (
                    receipt.idempotency_key
                    and known.idempotency_key == receipt.idempotency_key
                ):
                    return known
            record = receipt.to_dict()
            if transaction_id:
                record["transaction_id"] = transaction_id
            append_jsonl(self._path, record)
            self._cache = None
            return receipt

    def reconcile(
        self,
        task_id: str,
        action_id: str,
        *,
        status: ToolStatus,
        note: str = "",
    ) -> Receipt:
        """Resolve an ``unknown`` external outcome after real reconciliation.

        Only unknown receipts may be reconciled.  A confirmed result is never
        rewritten, so history and totals stay stable across retries.
        """

        if status is ToolStatus.UNKNOWN:
            raise ValueError("reconcile requires a confirmed status")
        with file_lock(self._lock_path):
            self._cache = None
            current = self._load().get((task_id, action_id))
            if current is None:
                raise KeyError(f"no receipt for {task_id}/{action_id}")
            if current.status is not ToolStatus.UNKNOWN:
                raise ValueError("only unknown receipts can be reconciled")
            append_jsonl(
                self._path,
                {
                    "type": _RECONCILE,
                    "task_id": task_id,
                    "action_id": action_id,
                    "status": status.value,
                    "note": note,
                    "created_at": iso(utc_now()),
                },
            )
            updated = Receipt.from_dict({**current.to_dict(), "status": status.value})
            append_jsonl(self._path, updated.to_dict())
            self._cache = None
            return updated


class BudgetBook:
    """Lane ceilings compared against the ledger plus in-flight reservations."""

    def __init__(
        self,
        ledger: ReceiptLedger,
        caps: Mapping[Lane, BudgetCaps],
        *,
        max_concurrent_honey_tasks: int = 1,
    ) -> None:
        self.ledger = ledger
        self.caps = dict(caps)
        self.max_concurrent_honey_tasks = max_concurrent_honey_tasks
        self._reservations: dict[str, _Reservation] = {}

    def caps_for(self, lane: Lane) -> BudgetCaps:
        return self.caps.get(lane, BudgetCaps(max_requests=0, max_tokens=0))

    def spent(self, lane: Lane, *, owner: str | None = None) -> Usage:
        return self.ledger.totals(lane=lane, owner=owner)

    def _reserved(self, lane: Lane, *, owner: str | None = None) -> Usage:
        usage = Usage()
        for reservation in self._reservations.values():
            if reservation.lane is not lane:
                continue
            usage = usage + Usage(
                requests=reservation.requests, tokens_in=reservation.tokens
            )
        return usage

    def availability(
        self, lane: Lane, *, owner: str | None = None
    ) -> BudgetAvailability:
        caps = self.caps_for(lane)
        used = self.spent(lane, owner=owner) + self._reserved(lane, owner=owner)
        remaining = Usage(
            requests=max(0, caps.max_requests - used.requests),
            tokens_in=max(0, caps.max_tokens - used.tokens),
        )
        allowed = remaining.requests > 0 and remaining.tokens > 0
        reason = "" if allowed else f"{lane.value} budget exhausted"
        return BudgetAvailability(allowed, lane, reason, remaining)

    def reserve(
        self,
        reservation_id: str,
        lane: Lane,
        *,
        tokens: int,
        requests: int = 1,
        owner: str | None = None,
    ) -> None:
        """Reserve spend before the call leaves the process.

        The Honey lane never borrows the user's balance: the check is strictly
        per-lane, so an exhausted Honey budget refuses instead of falling
        through to a user-funded provider path.
        """

        if tokens < 0 or requests < 0:
            raise ValueError("reservation cannot be negative")
        availability = self.availability(lane, owner=owner)
        if not availability.allowed:
            raise BudgetExhausted(availability.reason)
        if requests > availability.remaining.requests:
            raise BudgetExhausted(f"{lane.value} request budget exhausted")
        if tokens > availability.remaining.tokens:
            raise BudgetExhausted(f"{lane.value} token budget exhausted")
        self._reservations[reservation_id] = _Reservation(lane, tokens, requests)

    def release(self, reservation_id: str) -> None:
        self._reservations.pop(reservation_id, None)

    def settle(self, reservation_id: str) -> None:
        self._reservations.pop(reservation_id, None)


def receipt_for(
    *,
    task_id: str,
    root_id: str,
    owner: str,
    lane: Lane,
    action_id: str,
    kind: ReceiptKind,
    status: ToolStatus,
    idempotency_key: str,
    tokens_in: int = 0,
    tokens_out: int = 0,
    requests: int = 0,
    cost_micros: int = 0,
    metadata: Mapping[str, Any] | None = None,
) -> Receipt:
    return Receipt(
        receipt_id=new_id("rcpt"),
        task_id=task_id,
        root_id=root_id,
        owner=owner,
        lane=lane,
        action_id=action_id,
        kind=kind,
        status=status,
        idempotency_key=idempotency_key,
        tokens_in=max(0, int(tokens_in)),
        tokens_out=max(0, int(tokens_out)),
        requests=max(0, int(requests)),
        cost_micros=max(0, int(cost_micros)),
        created_at=iso(utc_now()),
        metadata=dict(metadata or {}),
    )


def sum_usage(receipts: Iterable[Receipt]) -> Usage:
    usage = Usage()
    for receipt in receipts:
        usage = usage + Usage(
            requests=receipt.requests,
            tokens_in=receipt.tokens_in,
            tokens_out=receipt.tokens_out,
            cost_micros=receipt.cost_micros,
        )
    return usage


__all__ = [
    "BudgetAvailability",
    "BudgetBook",
    "BudgetCaps",
    "BudgetExhausted",
    "Receipt",
    "ReceiptLedger",
    "Usage",
    "receipt_for",
    "sum_usage",
]
