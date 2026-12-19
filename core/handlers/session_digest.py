"""Controller admission and lifecycle of the standard read-only Session question."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import math

from core.agent_core.agent.side_question import Guards, Rejected, ask
from core.services.digest_question import COPY, question
from core.services.who import Roster
from modules.agents.vibey.side_question import SentRequests, SideTransport
from storage import agent_transcript, carry_projection, session_digest as store

logger = logging.getLogger(__name__)


def _now():
    return datetime.now(timezone.utc)


def _reply(code, sid, *, digest=None, **slots):
    if digest:
        minutes = max(0, int((_now() - datetime.fromisoformat(digest['finished_at'])).total_seconds() // 60))
        slots['age'] = f'{minutes} min'
    line = COPY['refresh.' + code].format(sid=sid, **slots)
    result = dict(ok=code in ('started', 'done'), code=code, session_id=sid, message=line)
    if code == 'done':
        result['digest'] = digest
    return result


def _current(conn, sid, prefix) -> bool:
    if not store.enabled(conn):
        return False
    row = Roster(conn, None, _now()).session(sid)
    if not row or row['status'] != 'active':
        return False
    carry = carry_projection.read_projection(conn, agent_transcript._ancestry(conn, sid))
    return carry.identity == prefix.projection and carry.floor <= prefix.context_seq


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

    def _read(self, caller, sid):
        with self.engine.connect() as conn:
            conn.exec_driver_sql('BEGIN')
            if not store.enabled(conn):
                return _reply('switch_off', sid), None
            if not sid or not Roster(conn, caller, _now()).session(sid):
                return _reply('not_visible', sid), None
            backend = conn.exec_driver_sql('SELECT agent_backend FROM agent_sessions WHERE id=?', (sid,)).scalar()
            if backend != 'vibey':
                return _reply('not_vibey', sid, backend=backend), None
            previous = store.read(conn, sid)
            if previous:
                seconds = (datetime.fromisoformat(previous['cooldown_until']) - _now()).total_seconds()
                if seconds > 0:
                    digest = previous['digest']
                    minutes = int(store.period(conn).total_seconds() / 60)
                    return _reply('cooling' if digest else 'cooling_none', sid, min=math.ceil(seconds / 60),
                                  period=minutes, digest=digest), None
            return None, previous

    async def refresh(self, sid, caller, wait):
        refusal, previous = await asyncio.to_thread(self._read, caller, sid)
        if refusal and refusal['code'] not in ('cooling', 'cooling_none'):
            return refusal
        if sid in self.tasks:
            return _reply('running', sid)
        if refusal:
            return refusal
        prefix = self.sent.latest.get(sid) if self.sent else None
        if not prefix:
            return _reply('no_request', sid)
        task = asyncio.create_task(self._run(sid, prefix, previous))
        self.tasks[sid] = task
        task.add_done_callback(lambda _: self.tasks.pop(sid, None))
        return await asyncio.shield(task) if wait else _reply('started', sid)

    async def _run(self, sid, prefix, previous):
        started = _now()
        transport = SideTransport(self.controller.model_hub_runtime.service, prefix)
        digest = error = None
        reserved = False

        def reserve():
            with self.engine.begin() as conn:
                if not _current(conn, sid, prefix) or not store.reserve(conn, sid, started):
                    raise Rejected('stale_request')

        async def admit():
            nonlocal reserved
            await asyncio.to_thread(reserve)
            reserved = True

        def settle():
            with self.engine.begin() as conn:
                if not transport.admitted:
                    store.withdraw(conn, sid, started, previous)
                    return False
                current = _current(conn, sid, prefix)
                return store.finish(conn, sid, started, digest=digest,
                                    error=error if current else 'stale_request') and current

        # Only this route preserved every cached token with tool_choice=none in paired trials.
        endpoint = prefix.request.endpoint
        disable = (endpoint.protocol, endpoint.model_id) == ('anthropic', 'claude-opus-5-5')
        guards = Guards(admit=admit, lock_prefix=True, cut_hosted=True, disable_tools=disable)
        try:
            language = 'Chinese' if self.controller.config.language == 'zh' else 'English'
            prompt = question(started, previous and previous['digest'], language)
            parsed, usage = await asyncio.wait_for(ask(prompt, transport.send, guards), timeout=120)
            digest = dict(**parsed, started_at=started.isoformat(), finished_at=_now().isoformat(),
                          context_seq=prefix.context_seq, projection=prefix.projection, model=prefix.model, usage=usage)
        except Rejected as exc:
            error = exc.args[0]
            detail = exc.args[1] if len(exc.args) > 1 else ''
        except Exception as exc:
            error, detail = 'model', type(exc).__name__
        finally:
            if reserved and not await asyncio.to_thread(settle):
                error, detail = 'stale_request', ''
        if error == 'vendor_cut':
            def remaining():
                with self.engine.connect() as conn:
                    return max(1, math.ceil((started + store.period(conn) - _now()).total_seconds() / 60))
            return _reply(error, sid, tool='hosted tool', min=await asyncio.to_thread(remaining))
        if error:
            reason = COPY['refresh.reason.' + error].format(error_ids=detail, detail=detail or 'provider')
            return _reply('failed', sid, reason=reason)
        return _reply('done', sid, digest=digest)


async def handle(controller, data: dict) -> dict:
    backend = getattr(getattr(controller, 'agent_service', None), 'agents', {}).get('vibey')
    sid = data.get('session_id')
    if not isinstance(sid, str) or len(sid) > 256 or not sid.isprintable():
        sid = ''
    if not backend:
        return _reply('switch_off', sid)
    service = backend.digests
    if 'settings' in data:
        from core.handlers.request_preview import require_preview_owner
        require_preview_owner(data.get('authority'))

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
    return await service.refresh(sid, data.get('caller'), data.get('wait') is True)
