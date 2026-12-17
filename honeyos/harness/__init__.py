"""HoneyOS Harness layer: task identity, budget, receipts and work sessions.

Ordinary chat never imports this package.  A work session is created only by
an explicit entry point (User Work, Honey autonomy, approved Shared task), and
every model/tool call inside it passes through :class:`HarnessRuntime`.
"""

from honeyos.harness.contracts import (
    BudgetRef,
    Checkpoint,
    CheckpointState,
    Lane,
    TaskEnvelope,
    TaskEvent,
    TaskPurpose,
    TaskState,
    ToolCatalogEntry,
    ToolOutcome,
    ToolStatus,
)
from honeyos.harness.accounting import (
    BudgetBook,
    BudgetCaps,
    BudgetExhausted,
    Receipt,
    ReceiptLedger,
    Usage,
)
from honeyos.harness.adapter import (
    DshHarnessAdapter,
    FakeHarnessAdapter,
    HarnessAdapter,
    HarnessContext,
    HarnessUnavailable,
    dsh_available,
    fake_plan,
)
from honeyos.harness.runtime import (
    AdmissionRejected,
    HarnessRuntime,
    ModelResult,
    TaskRecord,
    ToolCallResult,
)
from honeyos.harness.autonomy import (
    ActivityAuthorizer,
    ActivityCategory,
    ActivityNotAuthorized,
    AutonomyService,
    Goal,
    GoalState,
    GoalStore,
)
from honeyos.harness.catalog import ApprovalRequest, CatalogDenied, CatalogError, ToolCatalog
from honeyos.harness.messages import MessageInbox, MessageState, PendingMessage

__all__ = [
    "ActivityAuthorizer",
    "ActivityCategory",
    "ActivityNotAuthorized",
    "AdmissionRejected",
    "ApprovalRequest",
    "AutonomyService",
    "BudgetBook",
    "BudgetCaps",
    "BudgetExhausted",
    "BudgetRef",
    "CatalogDenied",
    "CatalogError",
    "Checkpoint",
    "CheckpointState",
    "DshHarnessAdapter",
    "FakeHarnessAdapter",
    "Goal",
    "GoalState",
    "GoalStore",
    "HarnessAdapter",
    "HarnessContext",
    "HarnessRuntime",
    "HarnessUnavailable",
    "Lane",
    "MessageInbox",
    "MessageState",
    "ModelResult",
    "PendingMessage",
    "Receipt",
    "ReceiptLedger",
    "TaskEnvelope",
    "TaskEvent",
    "TaskPurpose",
    "TaskRecord",
    "TaskState",
    "ToolCallResult",
    "ToolCatalog",
    "ToolCatalogEntry",
    "ToolOutcome",
    "ToolStatus",
    "Usage",
    "dsh_available",
    "fake_plan",
]
