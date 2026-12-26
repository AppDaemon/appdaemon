"""Index session retention deadlines.

Revision ID: 0003_session_indexes
Revises: 0002_authentication
"""

from alembic import op

revision = "0003_session_indexes"
down_revision = "0002_authentication"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_auth_sessions_revoked_at", "auth_sessions", ["revoked_at"])
    op.create_index("ix_auth_sessions_last_activity_at", "auth_sessions", ["last_activity_at"])


def downgrade() -> None:
    op.drop_index("ix_auth_sessions_last_activity_at", table_name="auth_sessions")
    op.drop_index("ix_auth_sessions_revoked_at", table_name="auth_sessions")
