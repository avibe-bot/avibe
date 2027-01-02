"""Service-owned GC settings before and after the watchdog's one-shot freeze."""

import gc
import sys


# An embedded controller with no observation keeps the empty-generation guard.
_startup_count: int | None = None

# In a busy warmed service, 83 of 91 full-sweep intervals spanned exactly
# 11 middle-generation collections. Space those scans by 33 instead, without
# delaying either younger generation or the full sweep that triggers freeze.
SERVICE_GC_THRESHOLD = (10_000, 10, 10)
_WARM_THRESHOLD = (10_000, 10, 32)
_owns_classic_threshold = False


def set_service_threshold(target: tuple[int, int, int]) -> None:
    """Called only when the service replaces a stock interpreter policy."""
    global _owns_classic_threshold
    gc.set_threshold(*target)
    _owns_classic_threshold = target == SERVICE_GC_THRESHOLD


def pace_warm_collections() -> bool:
    if not _owns_classic_threshold or not gc.isenabled() or gc.get_threshold() != SERVICE_GC_THRESHOLD:
        return False
    gc.set_threshold(*_WARM_THRESHOLD)
    return True


def restore_service_threshold() -> None:
    # Don't undo a subsequent change by another component.
    if gc.get_threshold() == _WARM_THRESHOLD:
        gc.set_threshold(*SERVICE_GC_THRESHOLD)


def observe_service_startup() -> None:
    """Sample once, before the controller loop, never from a later watchdog."""
    global _startup_count
    if _startup_count is not None:
        return
    _startup_count = 0
    count = gc.get_freeze_count()
    if not count or sys.implementation.name != "cpython":
        return
    # Free-threaded collectors do not all exclude frozen objects from
    # get_objects(). Don't use that observation to authorize a nonempty heap.
    from sysconfig import get_config_var

    if get_config_var("Py_GIL_DISABLED"):
        return
    # In CPython's generational collector a foreign freeze takes sys, a
    # process-lifetime tracked module, OUT of the collectible generations.
    # Interpreter initialization can populate the permanent generation while
    # leaving sys collectible. Don't learn a site hook's foreign freeze.
    try:
        collectible = gc.get_objects()
    except Exception:
        return  # e.g. an audit hook denied inspection; keep the safe default
    if any(obj is sys for obj in collectible):
        _startup_count = count


def can_freeze() -> bool:
    # No heap snapshot in the collector, on the loop or at watchdog creation.
    count = gc.get_freeze_count()
    return not count or count == _startup_count
