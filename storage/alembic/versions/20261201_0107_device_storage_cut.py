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
    from storage.device_migration_target import live_guard
    from alembic import context
    cfg = context.config
    guard = live_guard(cfg.get_main_option('sqlalchemy.url'))
    if guard is not None:
        seal_schedule(op.get_bind(), guard=guard)
        return
    from storage.device_empty_move import seal_empty
    seal_empty(op.get_bind(), cfg, revision, down_revision)


def downgrade() -> None:
    raise RuntimeError("The device storage cut is forward-only; do not downgrade or restamp either store.")
