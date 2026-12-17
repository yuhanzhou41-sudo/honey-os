"""Task event log with idempotent consumers.

Events are facts emitted by the harness runtime (task started, model request,
tool result, checkpoint, message presented, task finished).  Consumers record
their cursor per event id, so a restart or a duplicate publish cannot make a
consumer act twice — the S7/S6 rule that "a restart must not repeat messages,
tools or memory" is enforced here rather than by each consumer.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Iterable, Mapping

from honeyos.harness.contracts import TaskEvent
from honeyos.harness.store import append_jsonl, atomic_write_json, read_json, read_jsonl

EventHandler = Callable[[TaskEvent], None]


class EventBus:
    def __init__(self, base: Path) -> None:
        self.base = Path(base)
        self._log = self.base / "events" / "events.jsonl"
        self._cursor_dir = self.base / "events" / "consumers"
        self._handlers: dict[str, tuple[EventHandler, frozenset[str] | None]] = {}
        self._published: set[str] | None = None

    # ------------------------------------------------------------------
    def _published_ids(self) -> set[str]:
        if self._published is None:
            self._published = {
                str(record.get("event_id"))
                for record in read_jsonl(self._log)
                if record.get("event_id")
            }
        return self._published

    def publish(self, event: TaskEvent, *, notify: bool = True) -> bool:
        """Persist an event once.  Returns False when it is a duplicate."""

        if event.event_id in self._published_ids():
            return False
        append_jsonl(self._log, event.to_dict())
        self._published_ids().add(event.event_id)
        if notify:
            self.deliver(event)
        return True

    def events(self, *, task_id: str | None = None) -> list[TaskEvent]:
        items = [
            TaskEvent.from_dict(record)
            for record in read_jsonl(self._log)
            if record.get("event_id")
        ]
        if task_id is not None:
            items = [item for item in items if item.task_id == task_id]
        return items

    # ------------------------------------------------------------------
    def subscribe(
        self,
        consumer_id: str,
        handler: EventHandler,
        *,
        kinds: Iterable[str] | None = None,
    ) -> None:
        self._handlers[consumer_id] = (
            handler,
            None if kinds is None else frozenset(kinds),
        )

    def _cursor_path(self, consumer_id: str):
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in consumer_id)
        return self._cursor_dir / f"{safe}.json"

    def _delivered(self, consumer_id: str) -> set[str]:
        payload = read_json(self._cursor_path(consumer_id), default={"delivered": []})
        return set(payload.get("delivered") or [])

    def _mark_delivered(self, consumer_id: str, delivered: set[str]) -> None:
        atomic_write_json(
            self._cursor_path(consumer_id),
            {"consumer_id": consumer_id, "delivered": sorted(delivered)},
        )

    def deliver(self, event: TaskEvent) -> int:
        """Deliver one event to every matching consumer exactly once."""

        delivered_count = 0
        for consumer_id, (handler, kinds) in list(self._handlers.items()):
            if kinds is not None and event.kind not in kinds:
                continue
            delivered = self._delivered(consumer_id)
            if event.event_id in delivered:
                continue
            handler(event)
            delivered.add(event.event_id)
            self._mark_delivered(consumer_id, delivered)
            delivered_count += 1
        return delivered_count

    def replay_pending(self) -> int:
        """Deliver persisted events a consumer has not seen yet (after restart)."""

        total = 0
        for event in self.events():
            total += self.deliver(event)
        return total

    def snapshot(self) -> Mapping[str, object]:
        return {"events": len(read_jsonl(self._log))}


__all__ = ["EventBus", "EventHandler"]
