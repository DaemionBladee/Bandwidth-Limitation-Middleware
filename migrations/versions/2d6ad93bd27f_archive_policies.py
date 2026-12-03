"""Keep policy history when removing a policy from the library.

Revision ID: 2d6ad93bd27f
Revises: f2853e5d6c4a
"""

import sqlalchemy as sa
from alembic import op

revision = "2d6ad93bd27f"
down_revision = "f2853e5d6c4a"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("policies", sa.Column("archived_at", sa.DateTime(timezone=True)))
    op.create_index(
        "uq_active_policy_name", "policies", ["name"], unique=True, postgresql_where=sa.text("archived_at IS NULL")
    )
    op.drop_constraint("policies_name_key", "policies", type_="unique")


def downgrade():
    op.create_unique_constraint("policies_name_key", "policies", ["name"])
    op.drop_index("uq_active_policy_name", table_name="policies")
    op.drop_column("policies", "archived_at")
