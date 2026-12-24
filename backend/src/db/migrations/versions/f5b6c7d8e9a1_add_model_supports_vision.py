"""add models.supports_vision

Issue #791 — an attached image is only sent to a model that declares it can
see one.  The capability is a column on ``models`` rather than a check on
``models.provider``: the provider string cannot tell a vision model from a
text-only one on the same endpoint.

Evidence (live API, 2026-12-24): ``GET /models`` answers
``input_modalities: ["text", "image"]`` for ``deepseek-flash`` and
``["text"]`` for ``deepseek-v4-pro``; a PNG sent to ``deepseek-v4-pro``
returned HTTP 200 with the image silently dropped (22 prompt tokens against
201 for the same request on Flash).  Fail-closed is therefore required, and
only the vision-capable DeepSeek names are backfilled:

* ``deepseek-flash`` — the current name (pricing page footnote 1);
* ``deepseek-v4-flash`` — the legacy name still served by Flash;
* ``deepseek-v4-flash-vision-exp`` — the retired experimental name.

Every other row keeps ``supports_vision = 0`` until an administrator enables
it.  The column is added with ``server_default`` (MySQL needs a default for a
NOT NULL column on a populated table) and the default stays: a freshly
inserted model is text-only unless the API says otherwise.

Revision ID: f5b6c7d8e9a1
Revises: i4j5k6l7m8n9
Create Date: 2026-12-24 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f5b6c7d8e9a1"
down_revision: Union[str, None] = "i4j5k6l7m8n9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


#: Model ids that the DeepSeek vision guide / models endpoint reports as
#: accepting images.  Matched together with ``provider = 'deepseek'`` so an
#: OpenAI or custom-endpoint row that happens to share a name is untouched.
_VISION_MODEL_IDS = (
    "deepseek-flash",
    "deepseek-v4-flash",
    "deepseek-v4-flash-vision-exp",
)


def upgrade() -> None:
    op.add_column(
        "models",
        sa.Column(
            "supports_vision",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.execute(
        "UPDATE models SET supports_vision = 1 "
        "WHERE provider = 'deepseek' AND model_id IN ('"
        + "', '".join(_VISION_MODEL_IDS)
        + "')"
    )


def downgrade() -> None:
    op.drop_column("models", "supports_vision")
