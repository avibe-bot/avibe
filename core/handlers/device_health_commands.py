"""Agent-side Health request admission and operation-selected observations."""
from contextlib import ExitStack, contextmanager, nullcontext

from core import device_channel_contract as wire
from core.handlers import devices, device_health_service as health, device_schedule as schedule, device_health_transaction as tx
from core.mobile_health_authority import require_health_owner
from core.mobile_health_contract import MobileError, object_fields, text
from storage import device_request_store as queue
from storage.resource_access_service import metadata_with_resource_user_context
from vibe.system_secrets import remote_config_lock as config_file_lock
from vibe.authorization import current_invocation_authority


def create_command(receipt, ctx, operation, args, device, until, *, reuse_open=False, check_device=None):
    with health.admitted(ctx) as expected, ExitStack() as stack:
        connect = operation == 'health.connect'
        object_fields(args, set(), set() if connect else {'metrics', 'person'})
        if not connect and device is not None:
            raise MobileError('invalid_payload')
        if connect:
            require_health_owner(ctx.authority, 'connect')
        else:
            health.persons.require_reader(ctx)
        health._preflight(ctx,connect=connect,device=device,expected=expected,open_source=ctx.open_source)
        # The incarnation must commit before the first accepted request. Do not
        # initialize the private file on a selector refusal or a refresh without a source.
        observation = devices._live_observation()
        with devices._observed_transaction(observation) as (reg, owner, now, _):
            devices.require_health_instance()
            health._check_scope(expected, (owner.instance, owner.binding, owner.pairing_epoch))
            if check_device is not None:
                check_device(reg, now)
            health._session(reg,ctx)
            if connect:
                selected, _ = schedule._select_args(reg,owner,now,device,'health',{},ctx.authority)
            else:
                legacy = None
                if args.get('person') is not None and ctx.open_source is not None:
                    source = health.retire.paired(reg, ctx.open_source)
                    legacy = health._legacy(reg, owner, source.existing_store(), source)
                account = health.persons.resolve(reg, owner, ctx, args.get('person'), refresh=True, legacy=legacy)
                selected = health.sources.current(reg,owner,now,account).link
                if selected is None or selected['subject'] != schedule.acting_subject(ctx.authority, owner):
                    raise MobileError('not_connected', 409)
            health._prepare(reg,owner,create=True,source=health.retire.paired(reg,ctx.open_source))
        with tx.live_writer(receipt=receipt, observation=observation, open_source=ctx.open_source,
                            new_health_work=True) as w:
            if check_device is not None:
                check_device(w.reg, w.now)
            health._session(w.reg,ctx)
            if connect:
                row, _ = schedule._select_args(w.reg,w.owner,w.now,device,'health',{},ctx.authority)
            else:
                row = w._source(selected['subject']).link
            if row is None or any(row[k] != selected[k] for k in ('binding','subject','device_id','epoch','grant_revision')):
                raise MobileError('instance_eligibility_unavailable', 503)
            w.service_link = row
            eligible = None
            if reuse_open:
                from core.handlers.device_native_delivery import _eligible
                eligible = lambda link, req: req['session_id'] is None or _eligible(w.reg, link, req)
            req, _ = w.enqueue(row['subject'],row['device_id'],row['epoch'],operation,args.get('metrics'),ctx.session_id,
                               reuse_open=reuse_open, eligible=eligible,
                               metadata=metadata_with_resource_user_context(None,ctx.authority))
            if req is None:
                return {'connected':True, 'already_connected':True}
            public = queue.public(req)
            receipt.stage({'request':public})
            waiter = schedule._reserve_wait(stack,w.private,row,req,ctx,until)
        return receipt.observed(schedule._follow_up(ctx, public, waiter, until, observation=observation))


def request_hint(ctx,rid, *, open_source=None):
    """Never emit hinted data. Select a policy, not a target or a grant."""
    text(rid)
    active = current_invocation_authority()
    if not isinstance(ctx,schedule.Invocation) or (active is not None and ctx.authority != active):
        raise MobileError('instance_access_forbidden', 403)
    # The hint requires admission by at least one of the two existing floors.
    # A schedule-only caller never acquires Health authority from this lookup.
    try:
        schedule._caller(ctx)
        admission = nullcontext()
    except MobileError:
        admission = health.admitted(ctx, existing_work=True)
    with admission, config_file_lock(), devices._preflight_read() as reg:
        scope = schedule._command_scope()
        if (schedule.links.device_registry.binding_retired(reg, scope[1])
                or (ctx.authority.is_remote and ctx.authority.instance_id != scope[0])):
            raise MobileError('instance_access_forbidden',403)
        health._session(reg,ctx)
        if ctx.authority.is_remote:
            subject = ctx.authority.subject
        else:
            owner = health.retire.observed_owner(reg, scope)
            if owner is None:
                return None
            subject = owner.subject
        if not schedule._local_links(reg, *scope, int(schedule.time.time()),
                                     subject=subject if ctx.authority.is_remote else None):
            if ctx.authority.is_remote:
                raise MobileError('request_not_found', 404)
            raise MobileError('device_unavailable', 409)
        marker = schedule._incarnation(reg)
        if marker is None:
            return None
        from storage.device_legacy_provider import serving_errors, serving_resolver
        open_source = serving_resolver(open_source)
        with (serving_errors() if open_source is not None else nullcontext()), queue.snapshot(
                marker, source=open_source(reg) if open_source is not None else None) as private:
            row = private.execute('SELECT operation FROM channel_requests WHERE id=? AND instance_id=? AND subject=?',
                                  (rid, scope[0], subject)).fetchone()
            return row[0] if row else None


@contextmanager
def alert_release(ctx, rid, prepared):
    """At transport handoff use only the live observation captured before I/O."""
    with health.admitted(ctx), ExitStack() as stack:
        observation = prepared or devices._live_observation()
        reg, owner, now, started = stack.enter_context(devices._observed_transaction(observation))
        health._session(reg,ctx)
        with tx.private_writer(reg,owner,started=started,source=health.retire.paired(reg,ctx.open_source)) as w:
            req = queue.find_request(w.private,rid,instance=owner.instance)
            row = schedule._matching_link(reg,owner,w.now,req) if req and req['operation'] == 'health.connect' else None
            if not row:
                raise MobileError('request_not_found',404)
            w.service_link = row
            health.sources.validate_grant_fields(row)
            yield reg,w.private,owner,w.now,row,req,observation


@contextmanager
def stored(ctx, rid, *, receipt=None, show=False):
    hinted = request_hint(ctx,rid,open_source=ctx.open_source)
    if hinted not in wire.HEALTH:
        try:
            with schedule._release(ctx=ctx,existing_queue=True,receipt=receipt,allow_empty=True) as (reg,private,owner,now,_):
                row, req = schedule._stored_schedule(private, reg, owner, now, rid, show=show,
                                                     subject=schedule.acting_subject(ctx.authority, owner))
                yield reg, private, owner, now, row, req
        except schedule._NoAccountLink:
            raise MobileError('request_not_found', 404) from None
        return
    with health.admitted(ctx, existing_work=True), tx.live_writer(receipt=receipt, open_source=ctx.open_source) as w:
        health._session(w.reg,ctx)
        req = queue.find_request(w.private, rid, instance=w.owner.instance,
                                 subject=schedule.acting_subject(ctx.authority, w.owner))
        if req is None or req['operation'] != hinted:
            raise MobileError('request_not_found',404)
        row = schedule._matching_link(w.reg,w.owner,w.now,req)
        if row is None:
            raise MobileError('request_not_found',404)
        w.service_link = row
        target = w.reconcile_work(row)
        if queue.expire(w.private,target,w.now,health_only=True):
            w.work_changed = True
        req = queue.lookup(w.private,target.epoch,rid,instance=target.instance,device_id=target.device_id,subject=target.subject)
        yield w.reg, w.private, w.owner, w.now, row, req
