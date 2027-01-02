"""Live admission for channel Health. One GET outside config → registry → private."""
from contextlib import ExitStack, contextmanager
import sqlite3
import time

from sqlalchemy.exc import SQLAlchemyError

from core.handlers.device_schedule_admission import TargetVeto
from core.handlers.device_schedule import _incarnation
from core.handlers.devices import _existing_store, _live_transaction, require_health_instance
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_health_source as sources, device_request_store as queue
from storage.device_cutover_admission import CutoverNotReady
from storage.device_legacy_provider import serving_resolver
from storage.device_health_consent import _HealthWriter
from vibe.connection_settings import suspend_elapsed


@contextmanager
def private_writer(reg, owner, *, started, attachment=None, token=None, receipt=None, source=None):
    """Borrow an already live registry writer; never prepare proof under it."""
    sources.admit(reg, owner)
    expected = queue.marker_identity(_incarnation(reg))
    store = source.mobile_store() if source is not None else _existing_store()
    with ExitStack() as guard, store.transaction(exclusive=attachment is not None or receipt is not None,
            before_commit=receipt.attempting_commit if receipt else None, after_commit=receipt.committed if receipt else None) as private:
        queue.require_incarnation(private, expected)
        now = time.time()
        row = registry.known_device(reg, token, now) if token is not None else None
        if row is not None:
            registry.require_pairing(row, owner)
        w = _HealthWriter(reg, private, store, owner, now, source=source)
        try:
            yield w
            if source is not None and w.consumed_consent:
                from storage.device_health_instance_repair import retire_observed
                retire_observed(reg, owner, started, source, private=private, account=w.consumed_consent)
        finally:
            # Even a refusal that lets native discard a kept receipt must be
            # current. The exception still rolls back both writers; never stamp it.
            if attachment is not None:
                guard.enter_context(attachment.guard)
                if attachment.is_set():
                    raise MobileError('poll_detached', 409)
            if not 0 <= suspend_elapsed() - started < 180:
                raise MobileError('instance_eligibility_unavailable', 503)
            admitted = time.time()
            if w.service_link is not None:
                seen = w.service_link['last_seen']
                if not seen <= admitted < seen + registry.IDLE:
                    raise TargetVeto()
            if row is not None and not row['last_seen'] <= admitted < row['last_seen'] + registry.IDLE:
                raise MobileError('instance_eligibility_unavailable', 503)
        if row is not None:
            if w.delivery_deadline is not None and admitted >= w.delivery_deadline:
                raise MobileError('request_terminal', 409)
            reg.execute(registry.links.update().where(registry.links.c.credential_hash == row['credential_hash'],
                        registry.links.c.epoch == row['epoch']).values(last_seen=int(admitted)))


@contextmanager
def live_writer(*, attachment=None, token=None, callback=False, upload=None, receipt=None, observation=None,
                open_source=None, new_health_work=False):
    """Caller preflights credentials locally. Only a committed change may wake consumers."""
    open_source = serving_resolver(open_source)
    try:
        if new_health_work:
            require_health_instance()
        if observation is None:
            transaction = _live_transaction(callback=True) if callback else _live_transaction()
        else:
            from core.handlers.devices import _observed_transaction
            transaction = _observed_transaction(observation, callback=callback)
        with transaction as (reg, owner, now, started):
            if new_health_work:
                require_health_instance()
            if token is not None:
                row = registry.known_device(reg, token, now)
                registry.require_pairing(row, owner)
                if upload is not None and (row['grant_id'] is None or row['grant_id'] != upload.get('grant_id')):
                    # A never-granted link has no reason to have a private store.
                    # Establish retirement from the registry, not a missing file.
                    sources.exact(reg, owner, row, upload.get('grant_id'), now)
            from storage.device_health_retirement import paired
            selected = {'source': paired(reg, open_source)} if open_source is not None else {}
            with private_writer(reg, owner, attachment=attachment, started=started, token=token, receipt=receipt, **selected) as w:
                yield w
    except (sqlite3.Error, OSError, CutoverNotReady):
        raise MobileError('private_storage_unavailable', 503) from None
    except SQLAlchemyError:
        raise MobileError('registry_unavailable', 503) from None
    if w.published or w.work_changed:
        changed()


def changed():
    from core import device_poll_wake
    from core.handlers.device_schedule_recovery import changed as rearm
    device_poll_wake.changed()
    rearm()
