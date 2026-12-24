"""Controller admission and lifecycle of the standard read-only Session question."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import math

from core.agent_core.agent.side_question import Guards, Rejected, ask
from core.handlers.request_preview import require_ipc_role, require_preview_owner
from core.services.digest_question import COPY, question
from core.services.who import Roster
from modules.agents.vibey.side_question import SentRequests, SideTransport, TooLarge
from storage import agent_transcript, carry_projection, session_digest as store
from storage.workbench_sessions_service import get_active_session
from vibe.authorization import AuthorizationContext, InstanceAuthorizationError

logger = logging.getLogger(__name__)


def _now():
    return datetime.now(timezone.utc)


def _age(finished: str) -> str:
    minutes = max(0, int((_now() - datetime.fromisoformat(finished)).total_seconds() // 60))
    if minutes < 60:
        return f'{minutes} min' if minutes else '<1 min'
    return f'{minutes // 60} h' if minutes < 48 * 60 else f'{minutes // 1440} d'


def _reply(code, sid, *, digest=None, **slots):
    key = 'not_visible_blank' if code == 'not_visible' and not sid else code
    line = COPY['refresh.' + key].format(sid=sid, **slots)
    result = dict(ok=code in ('started', 'done'), code=code, session_id=sid, message=line)
    if code == 'done':
        result['digest'] = digest
    return result


def _visible(conn, sid, caller, authority):
    if not sid or not authority.has_role('member'):
        return None
    try:
        row = get_active_session(conn, sid, authorization_context=authority)
    except (LookupError, PermissionError):
        return None
    if row['status'] == 'active' and Roster(conn, caller, _now()).session(sid):
        return row
    return None


def _current(conn, sid, prefix, caller, authority) -> bool:
    if not store.enabled(conn) or not _visible(conn, sid, caller, authority):
        return False
    # A reset is a drop compaction, not a context return. It has no new projection identity.
    if conn.exec_driver_sql(
        "SELECT 1 FROM agent_events WHERE session_id=? AND event_type='context_compaction' AND context_seq>? LIMIT 1",
        (sid, prefix.context_seq),
    ).first():
        return False
    carry = carry_projection.read_projection(conn, agent_transcript._ancestry(conn, sid))
    return carry.identity == prefix.projection and carry.floor <= prefix.context_seq


def _open_envelopes(engine, sid, authority):
    from storage import envelopes

    with engine.connect() as conn:
        return envelopes.open_for_sessions(conn, [sid], context=authority, limit=10).get(sid, [])


class Digests:
    def __init__(self, engine, controller):
        self.engine = engine
        self.controller = controller
        self.tasks = {}
        self.sent = None
        self.loaded = False

    def configure(self, value):
        if value and self.sent is None:
            self.sent = SentRequests()
        elif not value:
            self.sent = None
        self.loaded = True

    def forget(self, sid):
        if self.sent is not None:
            self.sent.forget(sid)

    def _enabled(self):
        with self.engine.connect() as conn:
            return store.enabled(conn)

    async def initialize(self):
        if not self.loaded:
            try:
                value = await asyncio.to_thread(self._enabled)
            except Exception:
                logger.warning('Session status setting unavailable')
                return
            if not self.loaded:
                self.configure(value)

    def _read(self, caller, sid, authority):
        with self.engine.connect() as conn:
            conn.exec_driver_sql('BEGIN')
            if not store.enabled(conn):
                return _reply('switch_off', sid), None
            row = _visible(conn, sid, caller, authority)
            if not row:
                return _reply('not_visible', sid), None
            if row['agent_backend'] != 'vibey':
                return _reply('not_vibey', sid, backend=row['agent_backend']), None
            previous = store.read(conn, sid)
            if previous:
                seconds = (datetime.fromisoformat(previous['cooldown_until']) - _now()).total_seconds()
                if seconds > 0:
                    digest = previous['digest']
                    minutes = int(store.period(conn).total_seconds() / 60)
                    return _reply('cooling' if digest else 'cooling_none', sid, min=math.ceil(seconds / 60),
                                  period=minutes, age=_age(digest['finished_at']) if digest else ''), None
            return None, previous

    async def refresh(self, sid, caller, wait, *, authority: AuthorizationContext):
        from storage.agent_session_rows import TOPIC_NOT_RUNNABLE, is_partner_topic

        if is_partner_topic(sid):
            return dict(ok=False, code=TOPIC_NOT_RUNNABLE, session_id=sid, message=TOPIC_NOT_RUNNABLE)
        refusal, previous = await asyncio.to_thread(self._read, caller, sid, authority)
        if refusal and refusal['code'] not in ('cooling', 'cooling_none'):
            return refusal
        if sid in self.tasks:
            return _reply('running', sid)
        if refusal:
            return refusal
        prefix = self.sent.get(sid) if self.sent else None
        if not prefix:
            miss = self.sent.misses.get(sid) if self.sent else None
            if isinstance(miss, TooLarge):
                reply = _reply('too_large', sid, size_mb=math.ceil(miss.size_bytes / 1024**2),
                               cap_mb=miss.cap_bytes // 1024**2)
                return dict(reply, size_bytes=miss.size_bytes, cap_bytes=miss.cap_bytes)
            return _reply(miss or 'no_request', sid)
        task = asyncio.create_task(self._run(sid, prefix, previous, caller, authority, self.sent))
        self.tasks[sid] = task
        task.add_done_callback(lambda _: self.tasks.pop(sid, None))
        return await asyncio.shield(task) if wait else _reply('started', sid)

    async def _run(self, sid, prefix, previous, caller, authority, captures):
        started = _now()
        digest = error = None
        usage = {}
        open_rows_handed_in = 0
        detail = ''
        reserved = False

        def current(conn):
            return self.sent is captures and _current(conn, sid, prefix, caller, authority)

        def reserve():
            with self.engine.begin() as conn:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
                if not current(conn) or not store.reserve(conn, sid, started):
                    raise Rejected('stale_request')

        async def admit():
            nonlocal reserved
            await asyncio.to_thread(reserve)
            reserved = True

        def settle():
            with self.engine.begin() as conn:
                if not transport.admitted:
                    store.withdraw(conn, sid, started, previous)
                    return True  # Preserve the original local refusal.
                conn.exec_driver_sql('BEGIN IMMEDIATE')
                valid = current(conn)
                finished = _now()
                outcome = error if valid else 'stale_request'
                settled = store.finish(conn, sid, started, digest=digest if valid else None, error=outcome)
                if not settled:
                    # Reset/return fences the answer, not the bill. A hard delete
                    # removes the Session under this same write lock.
                    if not conn.exec_driver_sql('SELECT 1 FROM agent_sessions WHERE id=?', (sid,)).first():
                        return False
                    valid, outcome = False, 'stale_request'
                store.record_run(
                    conn,
                    session_id=sid,
                    started_at=started,
                    finished_at=finished,
                    outcome=outcome or 'ready',
                    model=prefix.model,
                    usage=usage,
                    seconds=(finished - started).total_seconds(),
                    open_rows_handed_in=open_rows_handed_in,
                )
                return valid

        # The paired cache trials support the Anthropic protocol; the transport drops
        # the optional hint for a route if a measured side request loses most of its prefix.
        disable = prefix.request.endpoint.protocol == 'anthropic'
        guards = Guards(admit=admit, lock_prefix=True, cut_hosted=True, disable_tools=disable)
        try:
            transport = SideTransport(self.controller.model_hub_runtime.service, prefix)
            language = 'Chinese' if self.controller.config.language == 'zh' else 'English'
            open_envelopes = await asyncio.to_thread(_open_envelopes, self.engine, sid, authority)
            open_rows_handed_in = len(open_envelopes)
            prompt = question(started, previous and previous['digest'], language, open_envelopes)
            parsed, usage = await asyncio.wait_for(ask(prompt, transport.send, guards, usage_out=usage), timeout=120)
            digest = dict(**parsed, started_at=started.isoformat(), finished_at=_now().isoformat(),
                          context_seq=prefix.context_seq, projection=prefix.projection, model=prefix.model, usage=usage)
        except Rejected as exc:
            error = exc.args[0]
            if len(exc.args) > 1:
                detail = COPY['refresh.model.' + exc.args[1]] if error == 'model' else exc.args[1]
        except asyncio.CancelledError:
            error = 'interrupted'
            raise
        except asyncio.TimeoutError:
            error, detail = 'model', COPY['refresh.model.timeout']
        except Exception as exc:
            error, detail = 'model', COPY['refresh.model.exception'].format(ExceptionName=type(exc).__name__[:64])
        finally:
            if reserved and not await asyncio.to_thread(settle):
                error, detail = 'stale_request', ''
        if error == 'vendor_cut':
            def remaining():
                with self.engine.connect() as conn:
                    return max(1, math.ceil((started + store.period(conn) - _now()).total_seconds() / 60))
            return _reply(error, sid, tool='hosted tool', min=await asyncio.to_thread(remaining))
        if error:
            key = 'model_detail' if error == 'model' and detail else error
            reason = COPY['refresh.reason.' + key].format(detail=detail)
            return _reply('failed', sid, reason=reason)
        return _reply('done', sid, digest=digest)


async def handle(controller, data: dict) -> dict:
    sid = data.get('session_id')
    if not isinstance(sid, str) or not sid.strip() or len(sid) > 256 or not sid.isprintable():
        sid = ''
    editing = 'settings' in data
    try:
        if editing:
            authority = await asyncio.to_thread(require_preview_owner, data.get('authority'))
        else:
            authority = await asyncio.to_thread(require_ipc_role, data.get('authority'), 'member')
    except InstanceAuthorizationError:
        return {'ok': False, 'code': 'not_owner'} if editing else _reply('not_visible', sid)
    backend = getattr(getattr(controller, 'agent_service', None), 'agents', {}).get('vibey')
    if not backend:
        return _reply('unavailable', sid)
    service = backend.digests
    if editing:
        def update():
            with service.engine.begin() as conn:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
                return store.update_settings(conn, data['settings'])
        try:
            result = await asyncio.to_thread(update)
        except ValueError:
            return {'ok': False, 'code': 'invalid_payload'}
        service.configure(result['enabled'])
        return result
    return await service.refresh(sid, data.get('caller'), data.get('wait') is True, authority=authority)
