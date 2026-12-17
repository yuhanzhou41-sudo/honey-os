from __future__ import annotations

from honeyos.harness.contracts import Lane, TaskPurpose, new_id
from honeyos.harness.fakes import FakeModelGateway, FakeToolExecutor
from honeyos.harness.identity import IdentityAuthority
from honeyos.harness.messages import MessageInbox, MessageState
from honeyos.harness.runtime import HarnessRuntime


def _build(tmp_path):
    base = tmp_path / "harness"
    authority = IdentityAuthority(base)
    model = FakeModelGateway(authority=authority)
    inbox = MessageInbox(base)
    runtime = HarnessRuntime(
        base,
        model_gateway=model,
        tool_executor=FakeToolExecutor(authority=authority),
        authority=authority,
        message_inbox=inbox,
    )
    return runtime, inbox, model, authority


def _create(runtime):
    return runtime.create_task(
        owner="honey",
        lane=Lane.HONEY,
        purpose=TaskPurpose.HONEY_AUTONOMY,
        capabilities=("model:request", "tool:call", "task:checkpoint", "task:complete"),
        context_scope=("honey:notes", "memory"),
        max_requests=10,
        max_tokens=10_000,
        idempotency_key=new_id("idem"),
        adapter_plan={
            "adapter": "fake",
            "script": [
                {"kind": "model", "tokens_in": 50, "tokens_out": 20},
                {"kind": "checkpoint", "phase": "after-reading"},
                {"kind": "model", "tokens_in": 50, "tokens_out": 20},
                {"kind": "complete"},
            ],
        },
    )


def test_messages_are_presented_once_at_the_next_checkpoint(tmp_path):
    runtime, inbox, model, _ = _build(tmp_path)
    task = _create(runtime)
    task_id = task.envelope.task_id
    runtime.start(task_id)

    inbox.save(task_id, "你在忙吗？", message_id="m-1")
    inbox.save(task_id, "等你回来说说", message_id="m-2")
    assert [message.state for message in inbox.messages(task_id)] == [
        MessageState.SAVED,
        MessageState.SAVED,
    ]

    runtime.step(task_id)  # model
    runtime.step(task_id)  # checkpoint -> presents the batch
    messages = inbox.messages(task_id)
    assert [message.state for message in messages] == [
        MessageState.PRESENTED,
        MessageState.PRESENTED,
    ]
    assert messages[0].presented_at == messages[1].presented_at
    assert inbox.present_pending(task_id) == []  # no repeated delivery
    assert model.calls == 1


def test_reply_binding_is_idempotent(tmp_path):
    _, inbox, _, _ = _build(tmp_path)
    inbox.save("task-reply", "晚安", message_id="m-1")
    inbox.present_pending("task-reply")

    first = inbox.bind_reply("task-reply", "m-1", "我在，晚安")
    second = inbox.bind_reply("task-reply", "m-1", "再回一次")
    assert first.state is MessageState.REPLIED
    assert second.reply_text == "我在，晚安"
    assert inbox.status("task-reply")["messages"]["replied"] == 1


def test_deferred_message_reminds_exactly_once_across_restart(tmp_path):
    runtime, inbox, _, authority = _build(tmp_path)
    task = _create(runtime)
    task_id = task.envelope.task_id
    runtime.start(task_id)
    inbox.save(task_id, "今天还聊吗", message_id="m-1")
    runtime.step(task_id)  # model
    runtime.step(task_id)  # checkpoint -> message presented
    inbox.defer("m-1", task_id=task_id)
    runtime.run(task_id)

    reminders = [
        event
        for event in runtime.events.events(task_id=task_id)
        if event.kind == "message.reminder"
    ]
    assert len(reminders) == 1
    assert "还剩" in reminders[0].payload["text"] or "还有" in reminders[0].payload["text"]
    assert inbox.terminal_reminder(task_id) is None

    # Restart: the sent flag is persisted, so no second reminder.
    restarted_inbox = MessageInbox(tmp_path / "harness")
    assert restarted_inbox.terminal_reminder(task_id) is None
    assert len(restarted_inbox.messages(task_id)) == 1

    restarted_runtime = HarnessRuntime(
        tmp_path / "harness",
        model_gateway=FakeModelGateway(authority=authority),
        tool_executor=FakeToolExecutor(authority=authority),
        authority=authority,
        message_inbox=restarted_inbox,
    )
    assert restarted_runtime.status(task_id)["state"] == "completed"


def test_message_saved_once_even_if_delivery_retries(tmp_path):
    _, inbox, _, _ = _build(tmp_path)
    first = inbox.save("task-dup", "hello", message_id="same")
    second = inbox.save("task-dup", "hello", message_id="same")
    assert first.message_id == second.message_id
    assert len(inbox.messages("task-dup")) == 1


def test_immediate_contact_request_is_visible(tmp_path):
    _, inbox, _, _ = _build(tmp_path)
    inbox.save("task-contact", "在吗", message_id="m-1")
    assert inbox.immediate_requested("task-contact") is False
    inbox.request_immediate("task-contact")
    status = inbox.status("task-contact")
    assert status["immediate_requested"] is True
    assert status["pending"] == 1
    inbox.clear_immediate("task-contact")
    assert inbox.immediate_requested("task-contact") is False


def test_message_bookkeeping_never_calls_the_model(tmp_path):
    _, inbox, model, _ = _build(tmp_path)
    inbox.save("task-idle", "第一条", message_id="m-1")
    inbox.save("task-idle", "第二条", message_id="m-2")
    inbox.present_pending("task-idle")
    inbox.defer("m-1", task_id="task-idle")
    inbox.terminal_reminder("task-idle")
    inbox.bind_reply("task-idle", "m-2", "等下细说")
    assert model.calls == 0
