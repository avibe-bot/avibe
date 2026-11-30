"""Cross-process, post-authorization private-store provider. Never run cutover or guess a path."""
from core.mobile_health_contract import MobileError


def serving_store(registry, *, create=False):
    from storage.device_cutover import CutoverNotReady, open_paired_source
    try:
        return open_paired_source(registry).mobile_store(create=create)
    except CutoverNotReady:
        raise MobileError('private_storage_unavailable', 503) from None
