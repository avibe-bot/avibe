"""Reserve rc7's revision without scanning messages or retiring its optional indexes."""

revision = "20261220_0129"
down_revision = "20261220_0128"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
