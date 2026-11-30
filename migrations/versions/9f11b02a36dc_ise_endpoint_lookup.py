"""Index recent native Cisco ISE accounting for the endpoint list.

Revision ID: 9f11b02a36dc
Revises: b7814cd3f6a2
"""

from alembic import op
from sqlalchemy import text

revision = "9f11b02a36dc"
down_revision = "b7814cd3f6a2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        "ix_ise_accounting_observed_at",
        "accounting_records",
        ["observed_at"],
        postgresql_where=text("source = 'cisco-ise-jsonl'"),
    )


def downgrade():
    op.drop_index("ix_ise_accounting_observed_at", table_name="accounting_records")
