"""Keep configured assistant launch settings separate from generic config and Agent reads."""

from alembic import op
import sqlalchemy as sa

revision = "20261201_0106"
down_revision = "20261201_0105"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "configured_assistants",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("command", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Integer(), nullable=False),
        sa.Column("can_resume", sa.Integer(), nullable=False),
        sa.Column("models_json", sa.Text(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    # Explicit schema downgrade, not supported same-epoch binary rollback.
    op.drop_table("configured_assistants")
