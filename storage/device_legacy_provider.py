"""Optional Health projection on an already-admitted registry transaction; never create or recover."""
from contextlib import contextmanager

from core.mobile_health_contract import MobileError


def serving_resolver(opener=None):
    """Select a resolver, never a file: invoke it in the releasing main transaction."""
    from core import device_channel_release
    if opener is None and device_channel_release.SHIPS_V1:
        return _serving_source
    return opener


def _serving_source(registry):
    from storage.device_cutover import open_paired_source, verified_predecessor
    if verified_predecessor(registry):
        raise MobileError('device_channel_not_ready', 503)
    return open_paired_source(registry)


def predecessor_health_absent(registry):
    """Observation only: neither a missing main link nor a missing file alone proves absence."""
    from config.paths import get_sqlite_state_path
    from storage.device_empty_move import released_health_absent
    from storage.device_cutover import _registered, _registry_transaction

    main = get_sqlite_state_path()
    return (not _registered(_registry_transaction(registry))
            and all(released_health_absent(p) for p in {main, main.resolve(strict=True)}))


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
