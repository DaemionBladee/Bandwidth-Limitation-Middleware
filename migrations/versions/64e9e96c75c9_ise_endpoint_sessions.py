"""Store Cisco ISE endpoint presence separately from quota accounting.

Revision ID: 64e9e96c75c9
Revises: 9f11b02a36dc
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "64e9e96c75c9"
down_revision = "9f11b02a36dc"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ise_endpoint_sessions",
        sa.Column("username", sa.String(200), primary_key=True),
        sa.Column("session_id", sa.String(250), primary_key=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("external_id", sa.String(250), nullable=False),
        sa.Column("session_details", JSONB(), nullable=False),
    )
    op.create_index("ix_ise_endpoint_sessions_observed_at", "ise_endpoint_sessions", ["observed_at"])
    op.execute("""CREATE TRIGGER dashboard_changed AFTER INSERT OR UPDATE OR DELETE ON ise_endpoint_sessions
                  FOR EACH STATEMENT EXECUTE FUNCTION bandwidth_dashboard_changed()""")


def downgrade():
    op.execute("DELETE FROM jobs WHERE dedupe_key = 'periodic:ise_endpoints'")
    op.execute("DELETE FROM accounting_checkpoints WHERE source = 'cisco-ise-endpoints'")
    op.drop_table("ise_endpoint_sessions")
