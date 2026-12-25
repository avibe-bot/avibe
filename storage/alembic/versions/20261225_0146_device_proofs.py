"""Optional personal-device observations. Older writers omit the session link."""
from alembic import op
import sqlalchemy as sa

revision = "20261225_0146"
down_revision = "20261225_0145"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "proof_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("remote_device_sessions")}:
        op.add_column("remote_device_sessions", sa.Column("proof_id", sa.String()))
    op.create_table(
        "remote_device_proofs",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("digest", sa.String(), unique=True, nullable=False),
        sa.Column("binding", sa.String(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("confirmed_role", sa.String(), nullable=False),
        sa.Column("access_source", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("display_name", sa.String()),
        sa.Column("custody", sa.String(), nullable=False),
        sa.Column("first_used_at", sa.Integer(), nullable=False),
        sa.Column("last_used_at", sa.Integer(), nullable=False),
        sa.Column("renewed_at", sa.Integer(), nullable=False),
        sa.Column("preexisting", sa.Boolean(), nullable=False),
        sa.Column("revoked_at", sa.Integer()),
        if_not_exists=True,
    )
    op.create_index("ix_proofs_live", "remote_device_proofs",
                    ["revoked_at", "binding", "subject", "last_used_at", "id"], if_not_exists=True)
    op.create_index("ix_proofs_subject", "remote_device_proofs",
                    ["binding", "subject", "last_used_at", "id"], if_not_exists=True)
    op.create_index("ix_proofs_age", "remote_device_proofs", ["last_used_at"], if_not_exists=True)


def downgrade() -> None:
    # A previous binary simply ignores these observations.
    pass
