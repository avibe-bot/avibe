"""Tripwires for behavior the sealed reader/importer/workers must never call.

Install only after the released writer and the seal. Fail before a legacy
helper can change the test home, and name the entry point that was reached.
"""
from functools import wraps

import pytest

from core.handlers import device_health_service, mobile_health
from storage.mobile_store import MobileStore


def guard_released_calls(patch, *, root_erase=False):
    def forbid(name):
        def rejected(*args, **kwargs):
            pytest.fail(f'sealed Health entered released {name}')
        return rejected

    # Catch both retain/retire flags and the alias imported by command admission.
    for module in (mobile_health, device_health_service):
        patch.setattr(module, 'reconcile_live_owner', forbid('reconcile_live_owner'))
    for method in ('retire_other_identities', '_migrate_owner', '_settle_history_owner',
                   'read_owner_settled', 'revoke_confirmed_pairing', 'authenticate', 'cleanup'):
        patch.setattr(MobileStore, method, forbid(method))

    revoke_device = MobileStore._revoke_device
    @wraps(revoke_device)
    def revoke_without_purge(db, device, now, *, purge=False):
        if purge:
            pytest.fail('sealed Health entered _revoke_device(purge=True)')
        return revoke_device(db, device, now, purge=False)
    patch.setattr(MobileStore, '_revoke_device', staticmethod(revoke_without_purge))

    revoke_locked = MobileStore.revoke_locked
    @wraps(revoke_locked)
    def revoke_exact(store, db, *, device_id=None, caller, session_id=None, erase_at=None):
        if device_id is None and not (root_erase and erase_at is not None):
            pytest.fail('sealed Health entered unscoped revoke_locked without an authorized root erase')
        return revoke_locked(store, db, device_id=device_id, caller=caller, session_id=session_id, erase_at=erase_at)
    patch.setattr(MobileStore, 'revoke_locked', revoke_exact)
