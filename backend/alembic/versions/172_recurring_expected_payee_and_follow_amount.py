"""Expected payee and last confirmed amount (and when it was paid) for recurring bills.

Revision ID: 172
Revises: 171
"""
from alembic import op
import sqlalchemy as sa

revision = "172"
down_revision = "171"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Fork: f012 already added recurring_transactions.payee_id, its foreign key
    # and ix_recurring_transactions_payee_id, earlier in the chain.
    op.add_column("recurring_transactions", sa.Column("follow_last_amount", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("recurring_transactions", sa.Column("last_followed_on", sa.Date(), nullable=True))


def downgrade() -> None:
    # Fork: payee_id stays for f012 to drop.
    op.drop_column("recurring_transactions", "last_followed_on")
    op.drop_column("recurring_transactions", "follow_last_amount")
