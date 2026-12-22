"""Prospective Bot reply heads, immutable displays and Delivery witnesses."""

from alembic import op
import sqlalchemy as sa

revision = "20261222_0137"
down_revision = "20261221_0136"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "additive"
MIGRATION_COMPATIBILITY = "additive"


def upgrade() -> None:
    op.create_table(
        "message_revision_heads",
        sa.Column("session_id", sa.String(), primary_key=True),
        sa.Column("message_id", sa.String(), nullable=False),
        sa.Column("author_agent_id", sa.String(), nullable=False),
        sa.Column("generation", sa.String(), nullable=False),
        sa.Column("root_event_id", sa.String()),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("reason", sa.String()),
        sa.Column("revision", sa.Integer()),
        sa.Column("freeze_delivery_id", sa.String()),
        sa.Column("attempt_fence", sa.String()),
        sa.Column("revising_until", sa.String()),
        if_not_exists=True,
    )
    op.create_index("ix_message_revision_heads_expiry", "message_revision_heads", ["revising_until", "session_id"],
                    if_not_exists=True)
    op.create_table(
        "message_revisions",
        sa.Column("message_id", sa.String(), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("author_session_id", sa.String(), nullable=False),
        sa.Column("author_agent_id", sa.String(), nullable=False),
        sa.Column("at", sa.String(), nullable=False),
        sa.Column("display_json", sa.Text(), nullable=False),
        sa.Column("op_key", sa.String(), unique=True),
        sa.Column("receipt_json", sa.Text()),
        if_not_exists=True,
    )
    op.create_table(
        "message_revision_splits",
        sa.Column("delivery_id", sa.String(), primary_key=True),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("message_id", sa.String(), nullable=False),
        sa.Column("answered_message_id", sa.String()),
        sa.Column("answered_revision", sa.Integer()),
        sa.Column("newer_revision", sa.Integer()),
        sa.Column("frozen_revision", sa.Integer()),
        sa.Column("choice", sa.Text()),
        sa.Column("answer_kind", sa.String()),
        sa.Column("successor_id", sa.String(), unique=True),
        sa.Column("state", sa.String(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_message_revision_splits_pending", "message_revision_splits", ["state", "delivery_id"],
                    if_not_exists=True)


def downgrade() -> None:
    op.drop_table("message_revision_splits", if_exists=True)
    op.drop_table("message_revisions", if_exists=True)
    op.drop_table("message_revision_heads", if_exists=True)
