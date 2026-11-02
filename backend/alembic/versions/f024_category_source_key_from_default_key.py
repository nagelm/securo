"""default categories keep their identity under upstream's source_key

Revision ID: f024
Revises: 170
Create Date: 2026-12-16

The fork found a default category by `default_key` (f009). Upstream now finds
it by `source_key` with `source` empty, and its own backfill (158) only
matched default rows by their original name, so a renamed default kept no
key. Each default row whose `source_key` is still empty takes its
`default_key`, unless the workspace already has a default row with that key.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f024"
down_revision: Union[str, None] = "170"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_BACKFILL = """
UPDATE categories AS c
SET source_key = c.default_key
WHERE c.default_key IS NOT NULL
  AND c.source IS NULL
  AND c.source_key IS NULL
  AND NOT EXISTS (
    SELECT 1 FROM categories AS o
    WHERE o.workspace_id = c.workspace_id
      AND o.source IS NULL
      AND o.source_key = c.default_key
  )
"""


def upgrade() -> None:
    op.execute(sa.text(_BACKFILL))


def downgrade() -> None:
    # The keys stay: a row cannot tell this backfill from upstream's own.
    pass
