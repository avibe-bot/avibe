"""Add short-lived staged envelope table for signing-key Standard->Protected conversion."""

from alembic import op
import sqlalchemy as sa

revision = "20261215_0118"
down_revision = "20261214_0117"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("vault_standard_upgrade_staged"):
        op.create_table(
            "vault_standard_upgrade_staged",
            sa.Column("verify_challenge_id", sa.String(), primary_key=True),
            sa.Column("commit_id", sa.String(), nullable=False, unique=True),
            sa.Column("secret_id", sa.String(), nullable=False),
            sa.Column("secret_name", sa.String(), nullable=False),
            sa.Column("mode", sa.String(), nullable=False),
            sa.Column("secret_updated_at", sa.String(), nullable=False),
            sa.Column("secret_use_count", sa.Integer(), nullable=False),
            sa.Column("secret_last_used_at", sa.String(), nullable=True),
            sa.Column("ciphertext", sa.Text(), nullable=False),
            sa.Column("nonce", sa.Text(), nullable=False),
            sa.Column("wrap_meta", sa.Text(), nullable=False),
            sa.Column("staged_envelope_sha256", sa.String(), nullable=False),
            sa.Column("proof_nonce", sa.String(), nullable=False),
            sa.Column("slots_json", sa.Text(), nullable=False),
            sa.Column("expected_public_json", sa.Text(), nullable=False),
            sa.Column("enabled_account_count", sa.Integer(), nullable=True),
            sa.Column("owner_session_binding", sa.String(), nullable=False),
            sa.Column("rp_id", sa.String(), nullable=False),
            sa.Column("origin", sa.Text(), nullable=False),
            sa.Column("factor_id", sa.String(), nullable=True),
            sa.Column("expires_at", sa.String(), nullable=False),
            sa.Column("created_at", sa.String(), nullable=False),
        )
    existing_indexes = {idx["name"] for idx in sa.inspect(bind).get_indexes("vault_standard_upgrade_staged")}
    if "ix_vault_standard_upgrade_staged_secret" not in existing_indexes:
        op.create_index(
            "ix_vault_standard_upgrade_staged_secret",
            "vault_standard_upgrade_staged",
            ["secret_name", "expires_at"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("vault_standard_upgrade_staged"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("vault_standard_upgrade_staged")}
        if "ix_vault_standard_upgrade_staged_secret" in existing_indexes:
            op.drop_index("ix_vault_standard_upgrade_staged_secret", table_name="vault_standard_upgrade_staged")
        op.drop_table("vault_standard_upgrade_staged")
