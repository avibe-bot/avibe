"""Seal the released schedule tables under the live service handoff."""
from alembic import op

revision = "20261201_0107"
down_revision = "20261201_0106"
branch_labels = None
depends_on = None
MIGRATION_SAFETY = "backfill"
DEVICE_STORAGE_CUT = True
MIGRATION_COMPATIBILITY = "breaking"
COMPATIBILITY_EPOCH = 4


def upgrade() -> None:
    from storage.device_cutover import seal_schedule
    from vibe.device_cutover_handoff import current_guard

    seal_schedule(op.get_bind(), guard=current_guard())


def downgrade() -> None:
    raise RuntimeError("The device storage cut is forward-only; do not downgrade or restamp either store.")
