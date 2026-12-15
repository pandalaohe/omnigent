"""Database package — SQLAlchemy models and Alembic migrations."""

# Registers the beta_factory_* and discussion_* tables on OmnigentBase.metadata, so
# schema builds from metadata (the CockroachDB bootstrap, the create_all fallback) include them.
from omnigent.db import beta_factory_models as _beta_factory_models  # noqa: F401
from omnigent.db import discussion_models as _discussion_models  # noqa: F401
from omnigent.db.db_models import (
    DEFAULT_WORKSPACE_ID,
    ConversationBase,
    OmnigentBase,
    SqlAgent,
    SqlConversation,
    SqlConversationItem,
    SqlFile,
    SqlSessionPermission,
    SqlSessionSearchIndex,
    SqlUser,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.query_context import current_query_name, query_name_scope
from omnigent.db.subagent_retry import SqlRetryControl, SqlRetryInput

__all__ = [
    "DEFAULT_WORKSPACE_ID",
    "ConversationBase",
    "OmnigentBase",
    "SqlAgent",
    "SqlConversation",
    "SqlConversationItem",
    "SqlFile",
    "SqlRetryControl",
    "SqlRetryInput",
    "SqlSessionPermission",
    "SqlSessionSearchIndex",
    "SqlUser",
    "current_query_name",
    "current_workspace_id",
    "query_name_scope",
    "workspace_scope",
]
