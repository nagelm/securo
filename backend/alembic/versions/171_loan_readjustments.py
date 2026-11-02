"""accounts.loan_readjustments: the corrections of an indexed loan contract

Revision ID: 171
Revises: f024
"""

import sqlalchemy as sa

from alembic import op

revision = "171"
# Fork: after the fork chain's last migration (f024, which follows 170), so
# the chain stays one line.
down_revision = "f024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("loan_readjustments", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("accounts", "loan_readjustments")
