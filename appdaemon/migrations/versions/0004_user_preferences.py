"""Add reusable per-user preference storage.

Revision ID: 0004_user_preferences
Revises: 0003_session_indexes
"""

from alembic import op
import sqlalchemy as sa


revision = "0004_user_preferences"
down_revision = "0003_session_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auth_user_preferences",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("auth_users.id", ondelete="CASCADE"), primary_key=True, nullable=False),
        sa.Column("namespace", sa.String(64), primary_key=True, nullable=False),
        sa.Column("key", sa.String(128), primary_key=True, nullable=False),
        sa.Column("value_json", sa.Text(), nullable=False),
        sa.Column("modified_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_auth_user_preferences_user_namespace",
        "auth_user_preferences",
        ["user_id", "namespace"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_auth_user_preferences_user_namespace",
        table_name="auth_user_preferences",
    )
    op.drop_table("auth_user_preferences")
