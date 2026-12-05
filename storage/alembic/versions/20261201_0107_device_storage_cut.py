"""Seal the released schedule namespace; private storage is not a registry dependency."""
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
    import json
    import secrets
    from pathlib import Path
    from storage.compatibility import advance_compatibility_epoch
    from vibe.runtime import service_preparation_owns

    conn = op.get_bind()
    registry = Path(conn.exec_driver_sql('PRAGMA database_list').first()[2])
    if not service_preparation_owns(registry):
        raise RuntimeError('Only the preparing service can advance its registry epoch')
    # No assertion about the private file is made in this transaction. Even a
    # missing schedule table is a device failure, not a reason to stop here.
    names = dict(conn.exec_driver_sql('SELECT name, type FROM sqlite_schema').all())
    intact = True
    for table in ('system_schedule_operations', 'system_schedule_attempts'):
        sealed = 'device_sealed_' + table
        if names.get(table) == 'table' and sealed not in names:
            conn.exec_driver_sql(f'ALTER TABLE {table} RENAME TO {sealed}')
        else:
            intact = False
    receipt = json.dumps({'cut': secrets.token_hex(16), 'phase': 'uninspected'})
    result = conn.exec_driver_sql("INSERT OR IGNORE INTO state_meta(key,value_json,updated_at) "
                                  "VALUES('device.storage.cut.v1',?,CURRENT_TIMESTAMP)", (receipt,))
    if not intact or not result.rowcount:
        conn.exec_driver_sql("INSERT OR REPLACE INTO state_meta(key,value_json,updated_at) "
                             "VALUES('device.storage.unusable.v1','true',CURRENT_TIMESTAMP)")
    advance_compatibility_epoch(conn, COMPATIBILITY_EPOCH)


def downgrade() -> None:
    raise RuntimeError("The device storage cut is forward-only; do not downgrade or restamp either store.")
