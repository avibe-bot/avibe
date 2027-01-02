"""Health command admission. Never use a scheduling witness to establish consent."""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager, nullcontext
from datetime import timedelta
import os
import sqlite3
import time

from sqlalchemy.exc import SQLAlchemyError

from config.v2_config import V2Config
from vibe.system_secrets import remote_config_lock as config_file_lock
from core.handlers import devices, device_schedule as schedule, device_health_transaction as tx
from core.handlers import device_health_people as persons
from core.handlers.mobile_health import reconcile_live_owner
from core.mobile_health_authority import HEALTH_AUTHORITY_REQUIRED, admitted_health_command
from core.mobile_health_contract import MobileError, day, metrics
from storage import device_health_source as sources, device_health_data as data, device_health_retirement as retire
from storage import device_request_store as queue, mobile_read_proof as proof
from storage.device_cutover_admission import CutoverNotReady
from storage.mobile_store import MobileStore, existing_mobile_store_path
from vibe.authorization import current_invocation_authority
from vibe.connection_settings import suspend_elapsed


@contextmanager
def admitted(ctx, *, existing_work=False):
    devices._enabled()
    active = current_invocation_authority()
    if not isinstance(ctx, schedule.Invocation) or active is not None and active != ctx.authority:
        raise MobileError(HEALTH_AUTHORITY_REQUIRED, 403)
    with ExitStack() as admission:
        with config_file_lock() if ctx.authority.is_remote else nullcontext():
            admission.enter_context(admitted_health_command(ctx.authority))
            if not existing_work:
                devices.require_health_instance()
            expected = devices._scope(V2Config.load()) if ctx.authority.is_remote else None
            if expected and expected[0] != ctx.authority.instance_id:
                raise MobileError(HEALTH_AUTHORITY_REQUIRED, 403)
        try:
            yield expected
        except (sqlite3.Error, OSError, CutoverNotReady):
            raise MobileError('private_storage_unavailable', 503) from None
        except SQLAlchemyError:
            raise MobileError('registry_unavailable', 503) from None


def _caller():
    return os.environ.get('AVIBE_AGENT_NAME') or os.environ.get('AVIBE_CALLER_BACKEND') or 'local'


def _check_scope(expected, actual):
    if expected is not None and expected != actual:
        raise MobileError(HEALTH_AUTHORITY_REQUIRED, 403)


def _session(reg, ctx):
    schedule._session(reg, ctx.session_id, ctx.authority)


def _preflight(ctx, *, connect=False, device=None, expected=None, open_source=None, person=None):
    with config_file_lock(), devices._preflight_read() as reg:
        if expected is not None:
            _check_scope(expected, devices._scope(V2Config.load()))
        _session(reg, ctx)
        intent = retire.pending(reg)
        # Do not make a member or a named read settle another phone's debt.
        # The selected producer's own fence is checked in sources.current.
        withdrawal = retire.pending_withdrawal(reg) if person is None and ctx.authority.owns_instance else None
        if connect:
            scope = devices._scope(V2Config.load())
            if ctx.authority.is_remote and ctx.authority.instance_id != scope[0]:
                raise MobileError(HEALTH_AUTHORITY_REQUIRED, 403)
            observed = None if ctx.authority.is_remote else retire.observed_owner(reg, scope)
            subject = ctx.authority.subject if ctx.authority.is_remote else observed.subject if observed else None
            rows = schedule._local_links(reg, *scope, int(time.time()), subject=subject) if subject else []
            selected = [r for r in rows if device is None or r['device_id'] == device]
            if not selected and device is not None and ctx.authority.is_remote and ctx.authority.is_instance_owner:
                from core.handlers.device_discovery import refuse_unlinked
                refuse_unlinked(reg,scope[1],ctx.authority.subject,device)
            if device is not None and any(r['link_state'] == 'indeterminate' for r in selected):
                raise MobileError('instance_eligibility_unavailable',503)
            if not any(r['link_state'] == 'usable' and
                       data.stored_manifest(r).get('capabilities',{}).get('health') == 'available' for r in selected):
                raise MobileError('device_unavailable',409)
    selection = {'open_source':open_source} if open_source is not None else {}
    retire.finish_erase(intent, **selection)
    retire.finish_withdrawal(withdrawal, **selection)


def _prepare(reg, owner, *, create, source=None):
    sources.admit(reg, owner)  # before opening, let alone migrating, the file
    marker = schedule._incarnation(reg)
    if source is not None:
        store = source.existing_store()
        if store is None:
            if marker is not None or sources.slot(reg,owner) is not None:
                raise MobileError('private_storage_unavailable', 503)
            if not create:
                return None
            store = source.mobile_store(create=True)
        if marker is not None:
            with store.transaction(read_only=True) as db:
                queue.require_incarnation(db, queue.marker_identity(marker))
        elif create:
            sources._set_meta(reg,schedule._QUEUE_KEY,queue.install(store),time.time())
        return store
    path = existing_mobile_store_path()
    if path is None and (marker is not None or sources.slot(reg, owner) is not None):
        raise MobileError('private_storage_unavailable', 503)
    if path is None and not create:
        return None
    if marker is not None:
        # A registered queue identifies this private root independently of its
        # path. Do not reconcile (and possibly retire history in) a substitute.
        with queue.snapshot(marker):
            pass
    store = MobileStore(existing_only=path is not None)
    observed = store.active_device()
    # The live transaction already proved this immutable subject. Never guess continuity from a name/email.
    identity = {'id': owner.instance, 'owner_subject': owner.subject, 'owner': ''}
    reconcile_live_owner(store, identity, observed, True, reg, owner.binding)
    if create and marker is None:
        sources._set_meta(reg, schedule._QUEUE_KEY, queue.install(store), time.time())
    return store


def _source(reg, owner, store, now, *, source=None, account=None):
    src = sources.current(reg, owner, now, account)
    if store is None:
        return src
    with store.transaction() as private:
        if source is None and not store.read_owner_settled(private, owner.subject):
            raise MobileError('instance_eligibility_unavailable', 503)
        if source is not None and schedule._incarnation(reg) is not None:
            from storage.device_health_partition import split
            split(reg, private, retire._queue_id(reg))
        if src.grant:
            queue.require_incarnation(private, queue.marker_identity(schedule._incarnation(reg)))
            # Queue creation uses fractional seconds. The registry's integer
            # activity stamp can predate a request created in this same second.
            data.activate(private, src.grant, src.link, time.time(), source=source)
        elif src.legacy:
            if not sources.legacy_device(reg, private, owner, src.legacy, now, allow_ended=True, source=source):
                return sources.end_legacy(reg,owner,src.legacy,now)
        elif account is not None and account != owner.subject:
            return src
        elif source is not None:
            from storage.device_health_selection import local_source
            return local_source(reg,private,owner,src,now)
        elif src.stamp == 'initial' and store.active_device(private) is not None:
            raise MobileError('instance_eligibility_unavailable', 503, details={'reason':'legacy_owner_unproven'})
    return src


class LiveRead:
    """Released optimistic reducer and final private audit, without an optional schedule witness."""
    def __init__(self, owner, src, dev, started, *, selection=None, open_source=None):
        self.open_source = open_source
        self.owner, self.src, self.dev, self.started, self.selection = owner, src, dev, started, selection
        self.source_zone = data.stored_manifest(src.link).get('timezone') if src.grant else None
        self.source_device = ((src.grant.device, src.link['display_name'] or 'iPhone') if src.grant else None)

    def check_external(self):
        with config_file_lock(), devices._preflight_read() as reg:
            devices.require_health_instance()
            o = self.owner
            if devices._scope(V2Config.load()) != (o.instance,o.binding,o.pairing_epoch):
                raise MobileError('instance_eligibility_unavailable', 503)
            current = sources.current(reg,o,time.time(),self.src.grant.account if self.src.grant else o.subject)
            if self.selection is not None and retire.paired(reg,self.open_source) != self.selection.source:
                raise MobileError('private_storage_unavailable',503)
            if self.selection is not None and self.selection.history_owner is not None:
                if self.selection.for_history(reg, o.subject, o.email) != self.selection:
                    raise MobileError('health_read_changed', 503)
            if self.selection is not None and current.stamp == 'initial':
                from storage.device_health_selection import local_source
                with self.selection.source.mobile_store().transaction(read_only=True) as db:
                    current = local_source(reg,db,o,current,time.time())
            if current.stamp != self.src.stamp or proof._pending(reg,self.dev['id']) or proof._retired(reg,o.binding):
                raise MobileError('instance_eligibility_unavailable', 503)
            if current.grant:
                if data.stored_manifest(current.link).get('timezone') != self.source_zone:
                    raise MobileError('health_read_changed',503)
                self.source_device = (current.grant.device, current.link['display_name'] or 'iPhone')
            elif current.legacy:
                sources._association(reg,o,current.legacy['account'],current.legacy['device'],self.dev['id'])
                # Preserve the released enrollment name, but address this phone
                # by its independently proven installation, not a private row id.
                self.source_device = (current.legacy['device'], None)
            self._age()

    def _age(self):
        if not 0 <= suspend_elapsed() - self.started < 180:
            raise MobileError('instance_eligibility_unavailable', 503)

    def check_producer(self, db, device):
        if not device or device['id'] != self.dev['id']:
            raise MobileError('instance_eligibility_unavailable', 503)
        self.check_release(db)

    def check_release(self, db):
        if self.selection is not None:
            from storage.device_health_selection import enrollment
            valid = enrollment(self.selection.device(db)) == self.dev
        else:
            valid = MobileStore.read_enrollment(db) == self.dev and MobileStore.read_owner_settled(db,self.owner.subject)
        if not valid:
            raise MobileError('instance_eligibility_unavailable', 503)
        self._age()


def _read(ctx, operation, expected, *, status=False, open_source=None, person=None):
    _preflight(ctx, expected=expected, open_source=open_source, person=person)
    def cached_read(store, admission):
        instance, pairing, binding = admission.record['scope']
        _check_scope(expected, (instance,binding,pairing))
        subject = admission.record['subject']
        if ctx.authority.is_remote and ctx.authority.subject != subject:
            return None
        from storage.device_channel_registry import Owner
        with devices._preflight_read() as reg:
            who = persons.label(reg, Owner(binding, instance, subject, pairing), subject, subject)
        return {**operation(store,admission), 'person': who}
    if person is None and ctx.authority.owns_instance:
        cached = proof.local_result(cached_read, open_source=open_source) if open_source is not None else proof.local_result(cached_read)
        if cached is not None:
            return cached
    result = _live_read(ctx, operation, expected, status=status, open_source=open_source, person=person)
    if result is None:
        # Commit the former enrollment's exact retirement before reporting the
        # new instance's disconnected state. A refusal inside rolls main back.
        raise MobileError('not_connected', 409)
    return result


def _live_read(ctx, operation, expected, *, status, open_source, person=None):
    with devices._live_transaction() as (reg,owner,now,started):
        devices.require_health_instance()
        _check_scope(expected, (owner.instance,owner.binding,owner.pairing_epoch))
        _session(reg,ctx)
        source = retire.paired(reg, open_source)
        store = _prepare(reg,owner,create=False,source=source)
        account = persons.resolve(reg, owner, ctx, person, legacy=_legacy(reg, owner, store, source) if person else None)
        if source is not None and not status:
            from storage.device_health_instance_repair import retire_observed
            retire_observed(reg, owner, started, source, account=account)
        who = persons.label(reg, owner, account, schedule.acting_subject(ctx.authority, owner))
        src = _source(reg,owner,store,time.time(),source=source,account=account)
        if src.grant is None and src.legacy is None and not src.stamp.startswith('local:'):
            if status:
                return {'read_allowed': True, 'connected': False, 'metrics': {}}
            return None
        selection = None
        with store.transaction(read_only=True) as db:
            if source is not None:
                from storage.device_health_selection import Selection, enrollment as sealed_enrollment
                marker = schedule._incarnation(reg)
                selection = Selection(source, owner.instance, src.prior_mobile, grant=src.grant, subject=owner.subject,
                                      digest=src.legacy['digest'] if src.legacy else src.local_digest,
                                      queue_id=queue.marker_identity(marker) if marker is not None else None)
                enrollment = sealed_enrollment(selection.device(db))
                if not status:
                    selection = selection.for_history(reg, owner.subject, owner.email)
            else:
                enrollment = store.read_enrollment(db)
                if (not enrollment or (enrollment['id'],enrollment['instance_id'],enrollment['owner_subject']) !=
                        (src.prior_mobile,owner.instance,owner.subject)):
                    raise MobileError('instance_eligibility_unavailable', 503)
        admission = LiveRead(owner,src,enrollment,started,selection=selection,open_source=open_source)
    admission.check_external()
    return {**operation(selection if selection is not None else store,admission), 'person': who}


def _legacy(reg, owner, store, source):
    from storage.device_health_selection import catalog_device
    if source is None or store is None or sources.fenced(reg, owner, None) or sources.current(reg, owner, time.time()).grant:
        return None
    with store.transaction(read_only=True) as db:
        return catalog_device(reg, db, source, owner.instance, owner.binding, owner.subject, time.time())


def people(ctx):
    with admitted(ctx) as expected, config_file_lock(), devices._preflight_read() as reg:
        persons.require_reader(ctx)
        _session(reg, ctx)
        scope = devices._scope(V2Config.load())
        _check_scope(expected, scope)
        owner = retire.observed_owner(reg, scope)
        if proof._retired(reg, scope[1]):
            raise MobileError('instance_eligibility_unavailable', 503)
        if owner is None:
            return {'people': []}
        source = retire.paired(reg, ctx.open_source)
        legacy = _legacy(reg, owner, source.existing_store(), source)
        rows = persons.connected(reg, owner, schedule.acting_subject(ctx.authority, owner), legacy=legacy)
        return {'people': list(rows.values())}


def _paired_status(ctx, expected, opener, person=None):
    """Read only the remembered owner and the producer selected in this main snapshot."""
    from vibe.device_storage_state import READY, DeviceStorageState, recheck_state
    from vibe.internal_client import health_identity_sync
    from storage.device_health_selection import APPROVED_WAITING_FOR_PHONE, Selection, local_source, unavailable
    # Sampling the controller may block on IPC. It is not a grant to read Health.
    sampled = DeviceStorageState.from_health(health_identity_sync())
    with config_file_lock(), devices._preflight_read() as reg:
        devices.require_health_instance()
        _session(reg, ctx)
        scope = devices._scope(V2Config.load())
        _check_scope(expected, scope)
        owner = retire.observed_owner(reg, scope)
        if proof._retired(reg, scope[1]):
            raise unavailable()
        if owner is None:
            if (sampled == READY and recheck_state(sampled, reg) == READY
                    and not sources.health_serving_pending(reg)
                    and reg.exec_driver_sql('SELECT 1 FROM device_channel_links '
                                            'WHERE instance_id=? AND binding=? AND pairing_epoch=? LIMIT 1',
                                            scope).first() is None):
                return {'read_allowed': False, 'sync_state': 'unknown', 'diagnostic': {'code': 'no_linked_device'}}
            raise unavailable()
        now = time.time()
        source = retire.paired(reg, opener)
        store = source.existing_store()
        account = persons.resolve(reg, owner, ctx, person, legacy=_legacy(reg, owner, store, source) if person else None)
        who = persons.label(reg, owner, account, schedule.acting_subject(ctx.authority, owner))
        src = sources.current(reg, owner, now, account)
        if src.prior_mobile and proof._pending(reg, src.prior_mobile):
            raise unavailable()
        empty = {'read_allowed': True, 'connected': False, 'metrics': {}}
        if person is not None:
            empty['person'] = who
        if not src.grant and account != owner.subject:
            return empty
        marker = schedule._incarnation(reg)
        if store is None:
            if marker is not None or src.stamp != 'initial':
                raise MobileError('private_storage_unavailable', 503)
            return empty
        with closing(store.open_reader(5)) as db:
            db.row_factory = sqlite3.Row
            if marker is not None:
                queue.require_incarnation(db, queue.marker_identity(marker))
            if src.grant:
                selected = Selection.published(source, reg, {'published_identity': src.grant.identity})
                if selected.awaiting_application(db):
                    return {'read_allowed': False, 'sync_state': 'unknown', 'person': who,
                            'diagnostic': {'code': APPROVED_WAITING_FOR_PHONE}}
            else:
                if src.legacy:
                    if sources.legacy_device(reg, db, owner, src.legacy, now, allow_ended=True, source=source) is None:
                        return empty
                    sources._association(reg, owner, src.legacy['account'], src.legacy['device'], src.prior_mobile)
                else:
                    src = local_source(reg, db, owner, src, now)
                    if not src.local_digest:
                        return empty
                selected = Selection(source, owner.instance, src.prior_mobile, subject=owner.subject,
                                     digest=src.legacy['digest'] if src.legacy else src.local_digest)
            row = selected.device(db)
            result = store._status_snapshot(db, row)
            if src.grant:
                result['device'].update(id=src.grant.device, name=src.link['display_name'] or 'iPhone')
            elif src.legacy:
                result['device']['id'] = src.legacy['device']
            return {'read_allowed': True, 'person': who, **result}


def status(ctx, *, open_source=None, person=None):
    def snapshot(store, admission):
        result = store.status(proof=admission)
        if admission.source_device:
            device, name = admission.source_device
            result['device'] = {**result['device'], 'id':device, 'name':name or result['device']['name']}
        return {'read_allowed': True, **result}
    try:
        with admitted(ctx) as expected:
            persons.require_reader(ctx)
            if open_source is not None:
                return _paired_status(ctx, expected, open_source, person)
            return _read(ctx,snapshot,expected,status=True,person=person)
    except MobileError as error:
        if error.code not in {'instance_eligibility_unavailable','instance_not_eligible','registry_unavailable','private_storage_unavailable',
                              'contract_unsupported','health_read_changed'}:
            raise
        diagnostic = {'code':error.code}
        if error.details and error.details.get('reason'):
            diagnostic['details'] = {'reason':error.details['reason']}
        return {'read_allowed':False,'sync_state':'unknown','diagnostic':diagnostic}


def read(ctx,names,*,period=None,start=None,end=None,by=None,max_age=None,open_source=None,person=None):
    def window(today):
        if start is not None or end is not None:
            if period or not start or not end or day(start) > day(end):
                raise MobileError('invalid_window')
            return start,end
        periods = {None:1,'today':1,'yesterday':1,'last7d':7,'last30d':30}
        if period not in periods:
            raise MobileError('invalid_window')
        last = today - timedelta(days=int(period == 'yesterday'))
        return (last - timedelta(days=periods[period]-1)).isoformat(), last.isoformat()
    with admitted(ctx) as expected:
        persons.require_reader(ctx)
        names = metrics(names)
        return _read(ctx, lambda store, admission: store.read(names,None,None,caller=_caller(),session_id=ctx.session_id,
                     by=by,max_age=max_age,proof=admission,window=window), expected, open_source=open_source, person=person)


def stop(reg, owner, scope, authority, *, device=None, session=None, caller='devices', source=None, open_source=None):
    if not owner and not authority.owns_instance:
        raise MobileError('instance_eligibility_unavailable', 503)
    account = schedule.acting_subject(authority, owner) if owner else None
    if owner and account == owner.subject and not authority.owns_instance:
        raise MobileError(HEALTH_AUTHORITY_REQUIRED, 403)
    key = sources.person_key(sources.WITHDRAW_PERSON, owner, account)
    result = retire.withdraw(reg, owner, scope=scope, account=account, device=device, session=session,
                             caller=caller, source=source, open_source=open_source)
    return result, key, retire.pending_withdrawal(reg, key) if 'reason' not in result else None


def disconnect(ctx, *, device=None, open_source=None):
    with admitted(ctx, existing_work=True) as expected:
        with retire.writer() as reg:
            _session(reg,ctx)
            scope = devices._scope(V2Config.load())
            _check_scope(expected, scope)
            owner = retire.observed_owner(reg,scope)
            result, key, obligation = stop(reg, owner, scope, ctx.authority, device=device, session=ctx.session_id,
                                           caller=_caller(), open_source=open_source)
        retire.finish_withdrawal(obligation, key=key, open_source=open_source)
    if result.get('reason') != 'not_source':
        tx.changed()
    return result


def erase(ctx, *, device=None, open_source=None):
    with admitted(ctx, existing_work=True) as expected:
        if device is not None:
            raise MobileError('invalid_payload')
        from storage import device_health_personal as personal
        with retire.writer() as reg:
            _session(reg,ctx)
            config = V2Config.load()
            scope = devices._scope(config) if expected or config.remote_access.vibe_cloud.runtime_credentials() else None
            _check_scope(expected, scope)
            intent = personal.begin(reg, ctx.authority, scope, retire.paired(reg,open_source),
                                    caller=_caller(), session=ctx.session_id)
        personal.finish(intent, open_source=open_source)
    tx.changed()
    return {'purged':True}
