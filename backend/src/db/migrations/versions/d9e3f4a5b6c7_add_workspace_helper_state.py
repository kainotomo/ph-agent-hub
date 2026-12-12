"""add_workspace_helper_state

Remote-workspace helper install/update state (Issue #697).

Records which ``phub-remote`` build the hub installed on a workspace host, when
it was installed and when it was last verified.  The helper lives in the SSH
account's ``~/.local/bin`` and every connection is one SSH account, so the state
is per connection.  These columns are display/state only: the install decision
is driven by the hub's own pinned artifact, never by these values alone.

Revision ID: d9e3f4a5b6c7
Revises: c8d2e3f4a5b6
Create Date: 2026-12-12 09:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d9e3f4a5b6c7"
down_revision: Union[str, None] = "c8d2e3f4a5b6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("helper_version", sa.String(64)),
    ("helper_protocol", sa.String(64)),
    ("helper_sha256", sa.String(64)),
    ("helper_installed_at", sa.DateTime(timezone=True)),
    ("helper_checked_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    for name, type_ in _COLUMNS:
        op.add_column(
            "workspace_connections", sa.Column(name, type_, nullable=True)
        )


def downgrade() -> None:
    for name, _type in reversed(_COLUMNS):
        op.drop_column("workspace_connections", name)
