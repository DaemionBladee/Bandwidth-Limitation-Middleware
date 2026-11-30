"""Store endpoint details reported by Cisco ISE accounting.

Revision ID: b7814cd3f6a2
Revises: 6be91c3a8d24
"""

from alembic import op
from sqlalchemy import Column
from sqlalchemy.dialects.postgresql import JSONB

revision = "b7814cd3f6a2"
down_revision = "6be91c3a8d24"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("accounting_records", Column("session_details", JSONB(), nullable=True))


def downgrade():
    op.drop_column("accounting_records", "session_details")
