"""Record the time covered by newly calculated cumulative accounting deltas.

Revision ID: 86ba615ad94b
Revises: 7e486c1efde2
"""

import sqlalchemy as sa
from alembic import op

revision = "86ba615ad94b"
down_revision = "7e486c1efde2"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("accounting_records", sa.Column("upload_since", sa.DateTime(timezone=True)))
    op.add_column("accounting_records", sa.Column("download_since", sa.DateTime(timezone=True)))


def downgrade():
    # The preceding release assigns each delta to its report timestamp.
    op.execute("""
        WITH affected AS (
            SELECT DISTINCT user_id FROM accounting_records
            WHERE upload_since IS NOT NULL OR download_since IS NOT NULL
        ), totals AS (
            SELECT period.id, coalesce(sum(record.upload_bytes), 0) AS upload_bytes,
                   coalesce(sum(record.download_bytes), 0) AS download_bytes
            FROM quota_periods AS period
            JOIN affected ON affected.user_id = period.user_id
            LEFT JOIN accounting_records AS record
              ON record.user_id = period.user_id
             AND record.observed_at >= period.starts_at AND record.observed_at < period.ends_at
            GROUP BY period.id
        )
        UPDATE quota_periods AS period
        SET upload_bytes = totals.upload_bytes, download_bytes = totals.download_bytes
        FROM totals WHERE totals.id = period.id
    """)
    op.drop_column("accounting_records", "download_since")
    op.drop_column("accounting_records", "upload_since")
