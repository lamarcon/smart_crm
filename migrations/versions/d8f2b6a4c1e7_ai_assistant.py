"""add AI assistant conversations, messages and pending actions

Revision ID: d8f2b6a4c1e7
Revises: c6e3a9f1d7b4
Create Date: 2026-12-08 12:00:00.000000

* ``ai_conversations``: chats of the in-app assistant, private to one user.
* ``ai_messages``: the messages of a chat in order (``sequence``), with the
  Anthropic Messages API content blocks as JSONB and the token usage of each
  assistant reply.
* ``ai_pending_actions``: writes the assistant proposed; they only run after the
  user confirms, and expire otherwise.

Messages and pending actions go away with their conversation (ON DELETE
CASCADE), which the 90-day retention relies on. All three tables carry the
tenant row-level security of the other tables.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "d8f2b6a4c1e7"
down_revision: Union[str, Sequence[str], None] = "c6e3a9f1d7b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


TABLES = ("ai_conversations", "ai_messages", "ai_pending_actions")


def _enable_rls(table: str) -> None:
    op.execute(sa.text(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'))
    op.execute(sa.text(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY'))
    op.execute(
        sa.text(
            f'CREATE POLICY smartcrm_workspace_scope ON "{table}" FOR ALL '
            "USING (workspace_id = current_setting('smartcrm.workspace_id', true)) "
            "WITH CHECK (workspace_id = current_setting('smartcrm.workspace_id', true))"
        )
    )


def _disable_rls(table: str) -> None:
    op.execute(sa.text(f'DROP POLICY smartcrm_workspace_scope ON "{table}"'))
    op.execute(sa.text(f'ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY'))
    op.execute(sa.text(f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY'))


def upgrade() -> None:
    op.create_table(
        "ai_conversations",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("workspace_id", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=200), server_default=sa.text("''"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"],
            name=op.f("fk_ai_conversations_workspace_id_workspaces"), ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["crm_users.id"],
            name=op.f("fk_ai_conversations_user_id_crm_users"), ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_conversations")),
    )
    op.create_index(
        "ix_ai_conversations_workspace_user_updated",
        "ai_conversations",
        ["workspace_id", "user_id", "updated_at"],
        unique=False,
    )

    op.create_table(
        "ai_messages",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("workspace_id", sa.String(length=64), nullable=False),
        sa.Column("conversation_id", sa.String(length=36), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("role IN ('user', 'assistant')", name=op.f("ck_ai_messages_valid_role")),
        sa.CheckConstraint("sequence >= 0", name=op.f("ck_ai_messages_sequence_nonnegative")),
        sa.CheckConstraint(
            "(input_tokens IS NULL OR input_tokens >= 0) "
            "AND (output_tokens IS NULL OR output_tokens >= 0) "
            "AND (cache_read_tokens IS NULL OR cache_read_tokens >= 0)",
            name=op.f("ck_ai_messages_tokens_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"],
            name=op.f("fk_ai_messages_workspace_id_workspaces"), ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["ai_conversations.id"],
            name=op.f("fk_ai_messages_conversation_id_ai_conversations"), ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_messages")),
        sa.UniqueConstraint("conversation_id", "sequence", name=op.f("uq_ai_messages_conversation_id_sequence")),
    )
    op.create_index("ix_ai_messages_workspace_created", "ai_messages", ["workspace_id", "created_at"], unique=False)

    op.create_table(
        "ai_pending_actions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("workspace_id", sa.String(length=64), nullable=False),
        sa.Column("conversation_id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column("tool_use_id", sa.String(length=128), nullable=False),
        sa.Column("tool_name", sa.String(length=128), nullable=False),
        sa.Column("tool_input", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("preview", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending', 'confirmed', 'cancelled', 'expired', 'failed')",
            name=op.f("ck_ai_pending_actions_valid_status"),
        ),
        sa.CheckConstraint(
            "(status = 'pending') = (resolved_at IS NULL)",
            name=op.f("ck_ai_pending_actions_resolved_when_final"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"],
            name=op.f("fk_ai_pending_actions_workspace_id_workspaces"), ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["ai_conversations.id"],
            name=op.f("fk_ai_pending_actions_conversation_id_ai_conversations"), ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["crm_users.id"],
            name=op.f("fk_ai_pending_actions_user_id_crm_users"), ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_pending_actions")),
    )
    op.create_index(
        "ix_ai_pending_actions_conversation", "ai_pending_actions", ["conversation_id"], unique=False
    )
    op.create_index(
        "ix_ai_pending_actions_workspace_status_expires",
        "ai_pending_actions",
        ["workspace_id", "status", "expires_at"],
        unique=False,
    )

    for table in TABLES:
        _enable_rls(table)


def downgrade() -> None:
    for table in reversed(TABLES):
        _disable_rls(table)
    op.drop_index("ix_ai_pending_actions_workspace_status_expires", table_name="ai_pending_actions")
    op.drop_index("ix_ai_pending_actions_conversation", table_name="ai_pending_actions")
    op.drop_table("ai_pending_actions")
    op.drop_index("ix_ai_messages_workspace_created", table_name="ai_messages")
    op.drop_table("ai_messages")
    op.drop_index("ix_ai_conversations_workspace_user_updated", table_name="ai_conversations")
    op.drop_table("ai_conversations")
