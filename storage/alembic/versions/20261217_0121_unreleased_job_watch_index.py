"""Stream only unreleased job watches in reconciliation order.

Keep the predicate identical to storage.job_watch_index. Both CASE guards
protect old writers and existing rows with malformed metadata during upgrade.
"""

from alembic import op
import sqlalchemy as sa

revision = "20261217_0121"
down_revision = "20261216_0120"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index(
        "ix_run_definitions_unreleased_job_watch",
        "run_definitions",
        ["created_at", "id"],
        unique=False,
        if_not_exists=True,
        sqlite_where=sa.text(
            "definition_type = 'watch' "
            "AND (CASE WHEN (json_valid(metadata_json) = 1) "
            "THEN json_extract(metadata_json, '$.watch_target.kind') END) = 'job' "
            "AND (CASE WHEN (json_valid(metadata_json) = 1) "
            "THEN json_extract(metadata_json, '$.watch_target.released_at') END) IS NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_run_definitions_unreleased_job_watch",
        table_name="run_definitions",
        if_exists=True,
    )
