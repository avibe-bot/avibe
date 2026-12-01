"""Optional Health projection on an already-admitted registry transaction; never create or recover."""
from contextlib import contextmanager

from core.mobile_health_contract import MobileError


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
    with serving_errors():
        # None is positive evidence of an empty store, unlike a failed open or
        # a replaced file detected by the handle's transaction guard.
        yield open_paired_source(registry).existing_store()
