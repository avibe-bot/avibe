"""Track per-type resident definition mutations so external commits skip full scans.

An unrelated process (UI server or CLI) writing to other tables advances
``PRAGMA data_version`` and forces ``WatchStore`` / ``ScheduledTaskStore`` to
prove that ``run_definitions`` did not change. Keeping a 2-row monotonic
counter via SQLite triggers lets any reader verify zero resident mutations in
one 4 KiB page lookup while remaining exact under raw ``sqlite3`` edits and
older binaries during rollback.
"""

from alembic import op
import sqlalchemy as sa

revision = "20261230_0162"
down_revision = "20261230_0161"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "definition_revisions",
        sa.Column("definition_type", sa.Text(), primary_key=True, nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        if_not_exists=True,
    )
    op.execute("""CREATE TRIGGER IF NOT EXISTS definition_revisions_replace BEFORE INSERT ON run_definitions BEGIN
        INSERT INTO definition_revisions (definition_type, revision)
        SELECT coalesce(old_row.definition_type, ''), 1
        FROM run_definitions AS old_row
        WHERE old_row.id = new.id
          AND old_row.deleted_at IS NULL AND old_row.retired_at IS NULL
          AND (
              new.deleted_at IS NOT NULL OR new.retired_at IS NOT NULL
              OR coalesce(old_row.definition_type, '') IS NOT coalesce(new.definition_type, '')
          )
        ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1;
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS definition_revisions_replace_update BEFORE UPDATE OF id ON run_definitions
        WHEN new.id IS NOT old.id BEGIN
        INSERT INTO definition_revisions (definition_type, revision)
        SELECT coalesce(old_row.definition_type, ''), 1
        FROM run_definitions AS old_row
        WHERE old_row.id = new.id
          AND old_row.deleted_at IS NULL AND old_row.retired_at IS NULL
          AND (
              new.deleted_at IS NOT NULL OR new.retired_at IS NOT NULL
              OR coalesce(old_row.definition_type, '') IS NOT coalesce(new.definition_type, '')
          )
        ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1;
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS definition_revisions_insert AFTER INSERT ON run_definitions
        WHEN new.deleted_at IS NULL AND new.retired_at IS NULL BEGIN
        INSERT INTO definition_revisions (definition_type, revision) VALUES (coalesce(new.definition_type, ''), 1)
        ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1;
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS definition_revisions_update AFTER UPDATE ON run_definitions
        WHEN (old.deleted_at IS NULL AND old.retired_at IS NULL) OR (new.deleted_at IS NULL AND new.retired_at IS NULL) BEGIN
        INSERT INTO definition_revisions (definition_type, revision) VALUES (coalesce(new.definition_type, ''), 1)
        ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1;
        INSERT INTO definition_revisions (definition_type, revision)
        SELECT coalesce(old.definition_type, ''), 1 WHERE coalesce(old.definition_type, '') IS NOT coalesce(new.definition_type, '')
        ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1;
    END""")
    op.execute("""CREATE TRIGGER IF NOT EXISTS definition_revisions_delete AFTER DELETE ON run_definitions
        WHEN old.deleted_at IS NULL AND old.retired_at IS NULL BEGIN
        INSERT INTO definition_revisions (definition_type, revision) VALUES (coalesce(old.definition_type, ''), 1)
        ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1;
    END""")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS definition_revisions_replace")
    op.execute("DROP TRIGGER IF EXISTS definition_revisions_replace_update")
    op.execute("DROP TRIGGER IF EXISTS definition_revisions_insert")
    op.execute("DROP TRIGGER IF EXISTS definition_revisions_update")
    op.execute("DROP TRIGGER IF EXISTS definition_revisions_delete")
    op.drop_table("definition_revisions", if_exists=True)
