"""S7 pending-message inbox for natural interruptions.

While Honey is running a work session, an incoming user message is persisted
once and waits for a natural interruption point (a finished step, an atomic
tool action, a checkpoint).  Presentation is a program action: it records that
the message reached the decision context, not that Honey replied, and it never
calls a model by itself.

States mirror the product contract:
``saved`` (system stored it) → ``presented`` (in the model decision context) →
``replied`` (Honey answered), or ``deferred`` (Honey chose to continue first).
Terminal completion/failure triggers exactly one reminder for unanswered
messages, and the reminder flag is persisted so a restart cannot repeat it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from honeyos.harness.contracts import iso, new_id, utc_now
from honeyos.harness.store import atomic_write_json, read_json


class MessageState(str, Enum):
    SAVED = "saved"
    PRESENTED = "presented"
    DEFERRED = "deferred"
    REPLIED = "replied"


@dataclass
class PendingMessage:
    message_id: str
    task_id: str
    seq: int
    text: str
    state: MessageState = MessageState.SAVED
    saved_at: str = field(default_factory=lambda: iso(utc_now()))
    presented_at: str = ""
    replied_at: str = ""
    reply_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "task_id": self.task_id,
            "seq": self.seq,
            "text": self.text,
            "state": self.state.value,
            "saved_at": self.saved_at,
            "presented_at": self.presented_at,
            "replied_at": self.replied_at,
            "reply_text": self.reply_text,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PendingMessage":
        return cls(
            message_id=payload["message_id"],
            task_id=payload["task_id"],
            seq=int(payload["seq"]),
            text=payload["text"],
            state=MessageState(payload.get("state", MessageState.SAVED.value)),
            saved_at=payload.get("saved_at") or "",
            presented_at=payload.get("presented_at") or "",
            replied_at=payload.get("replied_at") or "",
            reply_text=payload.get("reply_text") or "",
        )


class MessageInbox:
    def __init__(self, base: Path) -> None:
        self.base = Path(base) / "messages"

    def _path(self, task_id: str):
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in task_id)
        return self.base / f"{safe}.json"

    def _load(self, task_id: str) -> dict[str, Any]:
        payload = read_json(self._path(task_id))
        if payload is None:
            return {
                "task_id": task_id,
                "messages": [],
                "terminal_reminder_sent": False,
                "immediate_requested": False,
            }
        return payload

    def _save(self, task_id: str, payload: Mapping[str, Any]) -> None:
        atomic_write_json(self._path(task_id), dict(payload))

    # ------------------------------------------------------------------
    # writes
    # ------------------------------------------------------------------
    def save(
        self,
        task_id: str,
        text: str,
        *,
        message_id: str | None = None,
    ) -> PendingMessage:
        """Persist one incoming message exactly once."""

        payload = self._load(task_id)
        messages = [PendingMessage.from_dict(raw) for raw in payload["messages"]]
        target_id = message_id or new_id("msg")
        for message in messages:
            if message.message_id == target_id:
                return message  # duplicate delivery: keep the original only
        seq = max((message.seq for message in messages), default=0) + 1
        message = PendingMessage(
            message_id=target_id,
            task_id=task_id,
            seq=seq,
            text=str(text),
        )
        messages.append(message)
        payload["messages"] = [item.to_dict() for item in messages]
        self._save(task_id, payload)
        return message

    def present_pending(self, task_id: str) -> list[PendingMessage]:
        """Batch-present unanswered messages at one natural checkpoint."""

        payload = self._load(task_id)
        messages = [PendingMessage.from_dict(raw) for raw in payload["messages"]]
        waiting = [
            message
            for message in messages
            if message.state in {MessageState.SAVED, MessageState.DEFERRED}
        ]
        if not waiting:
            return []
        moment = iso(utc_now())
        for message in waiting:
            message.state = MessageState.PRESENTED
            message.presented_at = moment
        payload["messages"] = [item.to_dict() for item in messages]
        self._save(task_id, payload)
        return waiting

    def defer(self, message_id: str, *, task_id: str) -> PendingMessage:
        payload = self._load(task_id)
        messages = [PendingMessage.from_dict(raw) for raw in payload["messages"]]
        for message in messages:
            if message.message_id == message_id:
                if message.state is MessageState.REPLIED:
                    return message
                message.state = MessageState.DEFERRED
                payload["messages"] = [item.to_dict() for item in messages]
                self._save(task_id, payload)
                return message
        raise KeyError(f"unknown message {message_id}")

    def bind_reply(self, task_id: str, message_id: str, reply_text: str) -> PendingMessage:
        payload = self._load(task_id)
        messages = [PendingMessage.from_dict(raw) for raw in payload["messages"]]
        for message in messages:
            if message.message_id != message_id:
                continue
            if message.state is MessageState.REPLIED:
                return message  # a retried reply is not counted twice
            message.state = MessageState.REPLIED
            message.replied_at = iso(utc_now())
            message.reply_text = str(reply_text)
            payload["messages"] = [item.to_dict() for item in messages]
            self._save(task_id, payload)
            return message
        raise KeyError(f"unknown message {message_id}")

    def request_immediate(self, task_id: str) -> None:
        payload = self._load(task_id)
        payload["immediate_requested"] = True
        self._save(task_id, payload)

    def clear_immediate(self, task_id: str) -> None:
        payload = self._load(task_id)
        payload["immediate_requested"] = False
        self._save(task_id, payload)

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------
    def messages(self, task_id: str) -> list[PendingMessage]:
        return [
            PendingMessage.from_dict(raw)
            for raw in self._load(task_id)["messages"]
        ]

    def pending(self, task_id: str) -> list[PendingMessage]:
        return [
            message
            for message in self.messages(task_id)
            if message.state in {MessageState.SAVED, MessageState.PRESENTED, MessageState.DEFERRED}
        ]

    def unanswered(self, task_id: str) -> list[PendingMessage]:
        return [
            message
            for message in self.messages(task_id)
            if message.state in {MessageState.PRESENTED, MessageState.DEFERRED}
        ]

    def cursor(self, task_id: str) -> int:
        presented = [
            message.seq
            for message in self.messages(task_id)
            if message.presented_at
        ]
        return max(presented, default=0)

    def immediate_requested(self, task_id: str) -> bool:
        return bool(self._load(task_id).get("immediate_requested"))

    def status(self, task_id: str) -> dict[str, Any]:
        messages = self.messages(task_id)
        counts = {state.value: 0 for state in MessageState}
        for message in messages:
            counts[message.state.value] += 1
        return {
            "task_id": task_id,
            "messages": counts,
            "pending": counts[MessageState.SAVED.value]
            + counts[MessageState.PRESENTED.value]
            + counts[MessageState.DEFERRED.value],
            "immediate_requested": self.immediate_requested(task_id),
        }

    def terminal_reminder(self, task_id: str) -> str | None:
        """Return a one-time reminder for messages still awaiting a reply."""

        payload = self._load(task_id)
        if payload.get("terminal_reminder_sent"):
            return None
        waiting = self.unanswered(task_id)
        if not waiting:
            return None
        payload["terminal_reminder_sent"] = True
        payload["terminal_reminder_at"] = iso(utc_now())
        self._save(task_id, payload)
        count = len(waiting)
        return (
            f"还有 {count} 条消息在等你：活动结束后可以简短回应，或说明稍后再聊。"
        )


__all__ = ["MessageInbox", "MessageState", "PendingMessage"]
