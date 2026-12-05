"""Deferred local-address revocation. Owned by Health, not binding admission."""
from datetime import datetime
import json

KEY = 'device.health.address-cutoff.v1'


def pending(reg):
    execute = getattr(reg, 'exec_driver_sql', None) or reg.execute
    return execute('SELECT value_json FROM state_meta WHERE key=?', (KEY,)).fetchone()


def defer_if_unpaired(cutoff, *, private_unavailable=False):
    from storage.db import get_cached_sqlite_engine
    from storage.device_legacy_provider import serving_layout

    # Serialize the layout decision and cutoff against service staging and Clear.
    with get_cached_sqlite_engine().begin() as reg:
        reg.exec_driver_sql('BEGIN IMMEDIATE')
        prior = pending(reg)
        if not private_unavailable and not prior and serving_layout(reg) == 'paired':
            return False
        if not prior or datetime.fromisoformat(json.loads(prior[0])) < datetime.fromisoformat(cutoff):
            reg.exec_driver_sql('INSERT OR REPLACE INTO state_meta(key,value_json,updated_at) '
                                'VALUES(?,?,CURRENT_TIMESTAMP)', (KEY, json.dumps(cutoff)))
        return True


def settle(reg):
    """Called only by the admitted start, under the selected main writer. Private commits first."""
    from storage.device_cutover import open_paired_source

    row = pending(reg)
    if row is None:
        return
    before = datetime.fromisoformat(json.loads(row[0]))
    store = open_paired_source(reg).existing_store()
    if store is not None:
        with store.transaction(timeout=0) as private:
            for device, created in private.execute('SELECT id,created_at FROM devices WHERE revoked_at IS NULL').fetchall():
                try:
                    keep = datetime.fromisoformat(created) >= before
                except (TypeError, ValueError):
                    keep = False
                if not keep:
                    store.revoke_locked(private, device_id=device, caller='address_change')
    reg.execute('DELETE FROM state_meta WHERE key=?', (KEY,))
