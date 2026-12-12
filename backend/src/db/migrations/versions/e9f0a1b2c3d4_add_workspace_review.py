"""add_workspace_review

Reviewable remote workspace edits (Issue #695).

Adds the per-connection review mode and the plan metadata stored on a pending
file-change approval. The exact proposed content stays on the remote helper;
the hub stores only the plan id/hashes, a bounded encrypted diff preview and
line counts.

Revision ID: e9f0a1b2c3d4
Revises: d9e3f4a5b6c7
Create Date: 2026-12-12 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import CHAR


revision: str = "e9f0a1b2c3d4"
down_revision: Union[str, None] = "d9e3f4a5b6c7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- per-connection review mode -------------------------------------
    op.add_column(
        "workspace_connections",
        sa.Column(
            "review_mode",
            sa.String(16),
            nullable=False,
            server_default="destructive",
        ),
    )

    # --- plan metadata on a pending file-change approval ----------------
    op.add_column(
        "chat_run_approvals", sa.Column("plan_id", CHAR(32), nullable=True)
    )
    op.add_column(
        "chat_run_approvals", sa.Column("plan_sha256", CHAR(64), nullable=True)
    )
    op.add_column(
        "chat_run_approvals",
        sa.Column("expected_sha256", CHAR(64), nullable=True),
    )
    op.add_column(
        "chat_run_approvals", sa.Column("path", sa.String(1024), nullable=True)
    )
    op.add_column(
        "chat_run_approvals", sa.Column("operation", sa.String(16), nullable=True)
    )
    op.add_column(
        "chat_run_approvals", sa.Column("diff", sa.Text(), nullable=True)
    )
    op.add_column(
        "chat_run_approvals",
        sa.Column(
            "diff_truncated",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "chat_run_approvals", sa.Column("additions", sa.Integer(), nullable=True)
    )
    op.add_column(
        "chat_run_approvals", sa.Column("deletions", sa.Integer(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("chat_run_approvals", "deletions")
    op.drop_column("chat_run_approvals", "additions")
    op.drop_column("chat_run_approvals", "diff_truncated")
    op.drop_column("chat_run_approvals", "diff")
    op.drop_column("chat_run_approvals", "operation")
    op.drop_column("chat_run_approvals", "path")
    op.drop_column("chat_run_approvals", "expected_sha256")
    op.drop_column("chat_run_approvals", "plan_sha256")
    op.drop_column("chat_run_approvals", "plan_id")
    op.drop_column("workspace_connections", "review_mode")
