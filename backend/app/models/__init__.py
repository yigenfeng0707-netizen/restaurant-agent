"""ORM 模型汇总导入（Alembic metadata 需要）。"""

from app.models.ai import (  # noqa: F401
    ForecastAccuracy,
    GuardrailAudit,
    GuardrailRule,
    IntentRule,
    LlmModel,
    LlmRoute,
    LlmUsageLog,
    PromptTemplate,
)
from app.models.audit import (  # noqa: F401
    Alert,
    AuditLog,
    IdempotencyKey,
    PendingAction,
    ScheduledJobRun,
    SyncCursor,
)
from app.models.message import (  # noqa: F401
    AgentReply,
    DialogLog,
    Intent,
    Message,
    Session,
)
from app.models.quota import (  # noqa: F401
    QuotaUsage,
    QuotaUsageDaily,
    RateLimitCounter,
)
from app.models.privacy import PrivacyRequest  # noqa: F401
from app.models.report import (  # noqa: F401
    Briefing,
    DailyMetric,
    Invoice,
    ReconciliationDiff,
    RestockSuggestion,
    Subscription,
)
from app.models.tenant import (  # noqa: F401
    Customer,
    EncryptionKey,
    PlatformAccount,
    Store,
    Tenant,
    User,
    UserStoreLink,
)
from app.models.trade import Order, OrderItem, Review  # noqa: F401
from app.models.kb import (  # noqa: F401
    KbChunk,
    KbDocument,
    KbImportBatch,
    KbVersion,
    MenuItem,
    Script,
)

__all__ = [
    "AgentReply", "Alert", "AuditLog", "Briefing", "Customer", "DailyMetric",
    "DialogLog", "EncryptionKey", "ForecastAccuracy", "GuardrailAudit", "GuardrailRule",
    "IdempotencyKey", "Intent", "IntentRule", "Invoice", "KbChunk", "KbDocument",
    "KbImportBatch", "KbVersion", "LlmModel", "LlmRoute", "LlmUsageLog", "MenuItem",
    "Message", "Order", "OrderItem", "PendingAction", "PlatformAccount", "PrivacyRequest",
    "PromptTemplate",
    "QuotaUsage", "QuotaUsageDaily", "RateLimitCounter", "ReconciliationDiff",
    "RestockSuggestion", "Review", "ScheduledJobRun", "Script", "Session",
    "Store", "Subscription", "SyncCursor", "Tenant", "User", "UserStoreLink",
]
