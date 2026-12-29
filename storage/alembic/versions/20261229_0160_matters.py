"""What a Session has in hand by name, and who waits for which of it."""
from alembic import op
import sqlalchemy as sa

revision = "20261229_0160"
down_revision = "20261229_0159"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "session_matters",
        sa.Column("session_id", sa.String(), primary_key=True), sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False), sa.Column("line", sa.Text(), nullable=False),
        sa.Column("set_at", sa.String(), nullable=False), sa.Column("set_turn", sa.String()),
        sa.Column("begun_at", sa.String(), nullable=False), sa.Column("begun_by", sa.String()),
        sa.Column("asked_at", sa.String()), sa.Column("told", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("told_with", sa.String()), sa.Column("ended", sa.String()),
        if_not_exists=True,
    )
    op.create_table(
        "session_waits",
        sa.Column("session_id", sa.String(), primary_key=True), sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False), sa.Column("message", sa.Text(), nullable=False),
        sa.Column("address", sa.Text(), nullable=False), sa.Column("on_session", sa.String()),
        sa.Column("on_key", sa.Text()), sa.Column("on_number", sa.Integer()),
        sa.Column("written_at", sa.String(), nullable=False), sa.Column("authority_json", sa.Text()),
        sa.Column("came_with", sa.String()),
        if_not_exists=True,
    )
    op.create_index("ix_waits_matter", "session_waits", ["on_session", "on_key"], sqlite_where=sa.text("on_session IS NOT NULL"), if_not_exists=True)
    op.create_index("ix_waits_number", "session_waits", ["on_number"], sqlite_where=sa.text("on_number IS NOT NULL"), if_not_exists=True)
    op.create_table(
        "matter_news",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("session_id", sa.String(), nullable=False), sa.Column("facts_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sqlite_autoincrement=True, if_not_exists=True,
    )


def downgrade() -> None:
    for table in ("matter_news", "session_waits", "session_matters"):
        op.drop_table(table, if_exists=True)
