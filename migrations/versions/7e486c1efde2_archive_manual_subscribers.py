"""Retain the history of manually added subscribers when they are deleted.

Revision ID: 7e486c1efde2
Revises: 568f824c7801
"""

import sqlalchemy as sa
from alembic import op

revision = "7e486c1efde2"
down_revision = "568f824c7801"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("manually_added", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("users", sa.Column("archived_at", sa.DateTime(timezone=True)))
    op.execute("""
        UPDATE users AS subscriber
        SET manually_added = true
        WHERE EXISTS (
            SELECT 1 FROM admin_audit AS entry
            WHERE entry.entity = 'user:' || subscriber.id
              AND (
                  entry.action = 'user.create'
                  OR (entry.action = 'assignment.create' AND entry.actor = 'demo'
                      AND subscriber.username = 'demo@example.com')
              )
        )
    """)


def downgrade():
    op.drop_column("users", "archived_at")
    op.drop_column("users", "manually_added")
