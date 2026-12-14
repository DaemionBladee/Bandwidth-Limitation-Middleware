"""Track which errors have been cleared from the dashboard log.

Revision ID: e7bf32ac6195
Revises: b92d48ea17c3
"""

import sqlalchemy as sa
from alembic import op

revision = "e7bf32ac6195"
down_revision = "b92d48ea17c3"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("jobs", sa.Column("last_error_dismissed", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("jobs", "last_error_dismissed")
