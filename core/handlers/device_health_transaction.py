"""Live admission for channel Health mutations. No route or release switch consumer in C1."""
from contextlib import contextmanager
import json
import sqlite3
import time

from sqlalchemy.exc import SQLAlchemyError

from core.handlers.device_schedule import _incarnation
from core.handlers.devices import _live_transaction
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_health_source as sources, device_request_store as queue
from storage.device_health_consent import _HealthWriter
from storage.mobile_store import MobileStore


@contextmanager
def live_writer():
    """Borrow the ordered live owner transaction, never a scheduling witness.

    The caller must first reconcile private ownership and initialize the shared
    request store. The erase fence is tested before opening any private file.
    Each invocation stages at most one publication; it cannot recover its own
    uncommitted grant. A subsequent transaction can recover after a lost reply.
    """
    started = time.monotonic()
    try:
        with _live_transaction() as (reg, owner, _):
            sources.admit(reg, owner)
            marker = _incarnation(reg)
            try:
                expected = json.loads(marker)
            except (TypeError, ValueError, RecursionError):
                raise MobileError('private_storage_unavailable', 503) from None
            if not registry.usable_epoch(expected):
                raise MobileError('private_storage_unavailable', 503)
            store = MobileStore(existing_only=True)
            with store.transaction() as private:
                queue.require_incarnation(private,expected)
                if not 0 <= time.monotonic() - started < 180:
                    raise MobileError('instance_eligibility_unavailable', 503)
                yield _HealthWriter(reg, private, store, owner, time.time())
    except (sqlite3.Error, OSError):
        raise MobileError('private_storage_unavailable', 503) from None
    except SQLAlchemyError:
        raise MobileError('registry_unavailable', 503) from None
