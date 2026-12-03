"""Track endpoint ANC assignments across quota resets and worker restarts.

Revision ID: f2853e5d6c4a
Revises: 64e9e96c75c9
"""

import sqlalchemy as sa
from alembic import op

revision = "f2853e5d6c4a"
down_revision = "64e9e96c75c9"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "anc_managed_endpoints",
        sa.Column("origin", sa.String(255), primary_key=True),
        sa.Column("mac", sa.String(17), primary_key=True),
        sa.Column("username", sa.String(200), nullable=False),
        sa.Column("policy_name", sa.String(120), nullable=False),
    )
    op.create_index("ix_anc_managed_user", "anc_managed_endpoints", ["origin", "username"])


def downgrade():
    op.drop_table("anc_managed_endpoints")
