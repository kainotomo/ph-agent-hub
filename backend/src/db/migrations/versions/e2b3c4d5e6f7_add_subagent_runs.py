"""add subagent_runs (Issue #758)

Continuable sub-agents: one persisted row per delegated child, keyed by the
child id the SSE events already carry, carrying its depth/ancestry, status,
bounded transcript and usage.

Revision ID: e2b3c4d5e6f7
Revises: c7d4e2f1a9b3
Create Date: 2026-12-17 18:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e2b3c4d5e6f7"
down_revision: Union[str, None] = "c7d4e2f1a9b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "subagent_runs",
        sa.Column("id", sa.CHAR(36), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.CHAR(36), nullable=False),
        sa.Column("user_id", sa.CHAR(36), nullable=False),
        sa.Column("session_id", sa.CHAR(36), nullable=False),
        sa.Column("run_id", sa.CHAR(36), nullable=True),
        sa.Column("parent_call_id", sa.String(64), nullable=False),
        sa.Column("parent_child_id", sa.CHAR(36), nullable=True),
        sa.Column("persona_tool_id", sa.CHAR(36), nullable=False),
        sa.Column("persona_name", sa.String(255), nullable=False, server_default=""),
        sa.Column("depth", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("ancestry", sa.JSON(), nullable=True),
        sa.Column("provider", sa.String(32), nullable=False, server_default="hub"),
        sa.Column("model_role", sa.String(64), nullable=False, server_default=""),
        sa.Column("model_name", sa.String(255), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="running"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("transcript", sa.JSON(), nullable=True),
        sa.Column("tools", sa.JSON(), nullable=True),
        sa.Column("tokens_in", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tokens_out", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("steps", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_subagent_runs_session_status",
        "subagent_runs",
        ["session_id", "status"],
    )
    op.create_index(
        "ix_subagent_runs_parent_child",
        "subagent_runs",
        ["parent_child_id"],
    )
    op.create_index(
        "ix_subagent_runs_tenant_session",
        "subagent_runs",
        ["tenant_id", "session_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_subagent_runs_tenant_session", table_name="subagent_runs")
    op.drop_index("ix_subagent_runs_parent_child", table_name="subagent_runs")
    op.drop_index("ix_subagent_runs_session_status", table_name="subagent_runs")
    op.drop_table("subagent_runs")
