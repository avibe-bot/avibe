"""Expand Vault factor metadata; old named-column writers omit all eight fields."""
import sqlalchemy as sa
from alembic import op

revision = "20261228_0155"
down_revision = "20261228_0154"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    if "aaguid" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("vault_auth_factors")}:
        op.add_column("vault_auth_factors", sa.Column("aaguid", sa.String(36), nullable=True))
    if "provider_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("vault_auth_factors")}:
        op.add_column("vault_auth_factors", sa.Column("provider_id", sa.String(64), nullable=True))
    if "probe_salt" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("vault_auth_factors")}:
        op.add_column("vault_auth_factors", sa.Column("probe_salt", sa.Text(), nullable=True))
    if "probe_fp" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("vault_auth_factors")}:
        op.add_column("vault_auth_factors", sa.Column("probe_fp", sa.String(64), nullable=True))
    if "status" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("vault_auth_factors")}:
        op.add_column("vault_auth_factors", sa.Column("status", sa.String(32), nullable=True))
    if "last_verified_at" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("vault_auth_factors")}:
        op.add_column("vault_auth_factors", sa.Column("last_verified_at", sa.String(), nullable=True))
    if "verified_surfaces_json" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("vault_auth_factors")}:
        op.add_column("vault_auth_factors", sa.Column("verified_surfaces_json", sa.Text(), nullable=True))
    if "user_handle" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("vault_auth_factors")}:
        op.add_column("vault_auth_factors", sa.Column("user_handle", sa.Text(), nullable=True))


def downgrade() -> None:
    # Same-epoch rollback selects the older binary. Retain custody and handle metadata.
    pass
