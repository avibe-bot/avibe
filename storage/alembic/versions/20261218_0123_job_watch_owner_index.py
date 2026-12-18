"""Seek a job's oldest Watch, including released and removed owners.

Keep both guarded expressions identical to storage.job_watch_index. Legacy
metadata need not be valid JSON, during the build or on subsequent writes.
"""

from alembic import op
import sqlalchemy as sa

revision = "20261218_0123"
down_revision = "20261217_0122"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_index(
        "ix_run_definitions_job_owner",
        "run_definitions",
        [
            sa.text(
                "(CASE WHEN (json_valid(metadata_json) = 1) "
                "THEN json_extract(metadata_json, '$.watch_target.job_id') END)"
            ),
            "created_at",
            "id",
        ],
        unique=False,
        if_not_exists=True,
        sqlite_where=sa.text(
            "definition_type = 'watch' "
            "AND (CASE WHEN (json_valid(metadata_json) = 1) "
            "THEN json_extract(metadata_json, '$.watch_target.kind') END) = 'job'"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_run_definitions_job_owner", table_name="run_definitions", if_exists=True)
