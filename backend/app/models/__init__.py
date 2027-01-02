"""ORM 模型汇总导入（Alembic metadata 需要）。"""

from app.models.ai import (
    ActionProposal,
    AgentFeedback,
    AgentMemory,
    ForecastAccuracy,
    GuardrailAudit,
    GuardrailRule,
    IntentRule,
    LlmModel,
    LlmRoute,
    LlmUsageLog,
    PromptTemplate,
)
from app.models.audit import (
    Alert,
    AlertSetting,
    AuditLog,
    IdempotencyKey,
    PendingAction,
    ScheduledJobRun,
    SyncCursor,
)
from app.models.kb import (
    KbChunk,
    KbDocument,
    KbImportBatch,
    KbVersion,
    MenuItem,
    Script,
)
from app.models.message import (
    AgentReply,
    DialogLog,
    Intent,
    Message,
    Session,
)
from app.models.payment import Payment
from app.models.print import Printer, PrintJob
from app.models.privacy import PrivacyRequest
from app.models.quota import (
    QuotaUsage,
    QuotaUsageDaily,
    RateLimitCounter,
)
from app.models.report import (
    Briefing,
    DailyMetric,
    Invoice,
    ReconciliationDiff,
    RestockSuggestion,
    Subscription,
)
from app.models.tenant import (
    Customer,
    EncryptionKey,
    PlatformAccount,
    Store,
    Tenant,
    User,
    UserStoreLink,
)
from app.models.trade import Order, OrderItem, Review

__all__ = [
    "ActionProposal", "AgentFeedback", "AgentMemory", "AgentReply", "Alert", "AlertSetting", "AuditLog", "Briefing", "Customer", "DailyMetric",
    "DialogLog", "EncryptionKey", "ForecastAccuracy", "GuardrailAudit", "GuardrailRule",
    "IdempotencyKey", "Intent", "IntentRule", "Invoice", "KbChunk", "KbDocument",
    "KbImportBatch", "KbVersion", "LlmModel", "LlmRoute", "LlmUsageLog", "MenuItem",
    "Message", "Order", "OrderItem", "Payment", "PendingAction", "PlatformAccount",
    "PrintJob", "Printer", "PrivacyRequest",
    "PromptTemplate",
    "QuotaUsage", "QuotaUsageDaily", "RateLimitCounter", "ReconciliationDiff",
    "RestockSuggestion", "Review", "ScheduledJobRun", "Script", "Session",
    "Store", "Subscription", "SyncCursor", "Tenant", "User", "UserStoreLink",
]
