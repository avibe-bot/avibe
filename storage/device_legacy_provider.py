"""Optional Health projection on an already-admitted registry transaction; never create or recover."""
from contextlib import contextmanager

from core.mobile_health_contract import MobileError


def serving_resolver(opener=None):
    """Select a resolver, never a file: invoke it in the releasing main transaction."""
    from core import device_channel_release
    if opener is None and device_channel_release.SHIPS_V1:
        from storage.device_cutover import open_paired_source
        return open_paired_source
    return opener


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
