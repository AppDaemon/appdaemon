"""Add AppDaemon authentication and authorization tables.

Revision ID: 0002_authentication
Revises: 0001_baseline
Create Date: 2026-12-24
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0002_authentication"
down_revision: Union[str, Sequence[str], None] = "0001_baseline"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "auth_users",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("username", sa.String(255), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("modified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("username"),
    )
    op.create_index("ix_auth_users_enabled_username", "auth_users", ["enabled", "username"])

    op.create_table(
        "auth_capabilities",
        sa.Column("id", sa.String(128), primary_key=True, nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
    )
    op.create_table(
        "auth_capability_groups",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("is_system", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("name"),
    )
    op.create_table(
        "auth_user_groups",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("auth_users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("group_id", sa.String(36), sa.ForeignKey("auth_capability_groups.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_table(
        "auth_group_capabilities",
        sa.Column("group_id", sa.String(36), sa.ForeignKey("auth_capability_groups.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("capability_id", sa.String(128), sa.ForeignKey("auth_capabilities.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_table(
        "auth_access_tokens",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("auth_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("credential_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("credential_hash"),
    )
    op.create_index("ix_auth_access_tokens_user_id", "auth_access_tokens", ["user_id"])
    op.create_index("ix_auth_tokens_expiration", "auth_access_tokens", ["expires_at", "revoked_at"])
    op.create_table(
        "auth_token_capabilities",
        sa.Column("token_id", sa.String(36), sa.ForeignKey("auth_access_tokens.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("capability_id", sa.String(128), sa.ForeignKey("auth_capabilities.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_table(
        "auth_sessions",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("auth_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("credential_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("credential_hash"),
    )
    op.create_index("ix_auth_sessions_user_id", "auth_sessions", ["user_id"])
    op.create_index("ix_auth_sessions_expiration", "auth_sessions", ["expires_at", "revoked_at"])


def downgrade() -> None:
    op.drop_index("ix_auth_sessions_expiration", table_name="auth_sessions")
    op.drop_index("ix_auth_sessions_user_id", table_name="auth_sessions")
    op.drop_table("auth_sessions")
    op.drop_table("auth_token_capabilities")
    op.drop_index("ix_auth_tokens_expiration", table_name="auth_access_tokens")
    op.drop_index("ix_auth_access_tokens_user_id", table_name="auth_access_tokens")
    op.drop_table("auth_access_tokens")
    op.drop_table("auth_group_capabilities")
    op.drop_table("auth_user_groups")
    op.drop_table("auth_capability_groups")
    op.drop_table("auth_capabilities")
    op.drop_index("ix_auth_users_enabled_username", table_name="auth_users")
    op.drop_table("auth_users")
