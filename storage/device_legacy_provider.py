"""Optional Health projection on an already-admitted registry transaction; never create or recover."""
from contextlib import contextmanager

from core.mobile_health_contract import MobileError


def serving_resolver(opener=None):
    """Select a resolver, never a file: invoke it in the releasing main transaction."""
    from core import device_channel_release
    if opener is None and device_channel_release.SHIPS_V1:
        return _serving_source
    return opener


def serving_layout(registry):
    """Optional device evidence on an already-admitted main transaction, not main availability."""
    from storage.device_cutover import CutoverNotReady, _registry_transaction, _serving_main_sql, verified_predecessor
    from vibe.device_storage_state import RESTAGE_KEY, UNUSABLE_KEY
    from storage.device_pool_erase import CLEANUP_ONLY, INTENT

    db = _registry_transaction(registry)
    with _serving_main_sql():
        if db.execute('SELECT 1 FROM state_meta WHERE key IN (?,?,?,?) LIMIT 1',
                      (RESTAGE_KEY, UNUSABLE_KEY, INTENT, CLEANUP_ONLY)).fetchone():
            return 'unavailable'
    try:
        return 'predecessor' if verified_predecessor(registry) else 'paired'
    except CutoverNotReady:
        return 'unavailable'


def _serving_source(registry):
    from storage.device_cutover import open_paired_source
    from storage.device_health_address import pending as address_cutoff_pending
    if serving_layout(registry) != 'paired':
        raise MobileError('device_channel_not_ready', 503)
    if address_cutoff_pending(registry):
        raise MobileError('private_storage_unavailable', 503)
    with serving_errors():
        # Main pairing is proven. Failure to open its private store is not
        # the unstaged-channel condition returned above.
        return open_paired_source(registry)


def predecessor_health_absent(registry):
    """Observation only: neither a missing main link nor a missing file alone proves absence."""
    from config.paths import get_sqlite_state_path
    from storage.device_empty_move import released_health_absent
    from storage.device_cutover import _registered, _registry_transaction, _serving_main_sql

    main = get_sqlite_state_path()
    with _serving_main_sql():
        registered = _registered(_registry_transaction(registry))
    return not registered and all(released_health_absent(p) for p in {main, main.resolve(strict=True)})


@contextmanager
def resolved_snapshot(opener):
    from storage.db import get_cached_sqlite_engine
    with get_cached_sqlite_engine().connect() as reg:
        reg.exec_driver_sql('BEGIN')
        yield opener(reg)


@contextmanager
def serving_errors():
    from storage.device_cutover import CutoverNotReady
    try:
        yield
    except CutoverNotReady:
        raise MobileError('private_storage_unavailable', 503) from None


@contextmanager
def catalog_store(registry):
    from storage.device_cutover import open_paired_source
    from storage.device_health_source import require_transfer_settled
    with serving_errors():
        require_transfer_settled(registry)
        # None is positive evidence of an empty store, unlike a failed open or
        # a replaced file detected by the handle's transaction guard.
        yield open_paired_source(registry).existing_store()
