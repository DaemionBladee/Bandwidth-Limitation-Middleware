"""Record when worker jobs last failed.

Revision ID: b92d48ea17c3
Revises: 86ba615ad94b
"""

import sqlalchemy as sa
from alembic import op

revision = "b92d48ea17c3"
down_revision = "86ba615ad94b"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("jobs", sa.Column("last_error_at", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column("jobs", "last_error_at")
