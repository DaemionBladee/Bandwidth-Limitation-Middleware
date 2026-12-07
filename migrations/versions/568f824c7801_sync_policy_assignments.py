"""Synchronize current and scheduled assignments with the latest quota plan.

Revision ID: 568f824c7801
Revises: 2d6ad93bd27f
"""

from alembic import op

revision = "568f824c7801"
down_revision = "2d6ad93bd27f"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        WITH latest AS (
            SELECT DISTINCT ON (version.policy_id) version.policy_id, version.id
            FROM policy_versions AS version
            JOIN policies AS policy ON policy.id = version.policy_id
            WHERE policy.archived_at IS NULL
            ORDER BY version.policy_id, version.revision DESC
        ), outdated AS (
            SELECT assignment.*, latest.id AS latest_version_id, statement_timestamp() AS synced_at
            FROM assignments AS assignment
            JOIN policy_versions AS version ON version.id = assignment.version_id
            JOIN latest ON latest.policy_id = version.policy_id
            WHERE assignment.version_id <> latest.id
              AND NOT assignment.cancelled
              AND (assignment.effective_until IS NULL OR assignment.effective_until > statement_timestamp())
        ), scheduled AS (
            UPDATE assignments AS assignment
            SET version_id = outdated.latest_version_id
            FROM outdated
            WHERE assignment.id = outdated.id AND outdated.effective_from >= outdated.synced_at
        ), current AS (
            UPDATE assignments AS assignment
            SET effective_until = outdated.synced_at
            FROM outdated
            WHERE assignment.id = outdated.id AND outdated.effective_from < outdated.synced_at
            RETURNING outdated.user_id, outdated.latest_version_id, outdated.enabled, outdated.synced_at,
                      outdated.effective_until, outdated.fresh_from
        )
        INSERT INTO assignments (user_id, version_id, enabled, effective_from, effective_until, fresh_from, cancelled)
        SELECT user_id, latest_version_id, enabled, synced_at, effective_until, fresh_from, false
        FROM current
    """)


def downgrade():
    # The synchronized assignments and their history are valid on the previous revision.
    pass
