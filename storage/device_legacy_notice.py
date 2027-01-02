"""End sealed attempts without executing anything. The append and its receipt share one main commit.

A private candidate survives a failed main commit. If the main commit wins but its private
checkpoint is lost, the same immutable key finds the receipt instead of appending again.
The caller may retry independently of link/command readiness. No callback producer lives here.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
from typing import TYPE_CHECKING

from core.mobile_health_contract import MobileError

from storage import device_legacy_schedule_evidence as evidence
from storage.device_cut_notice_text import LANGUAGES, REASONS, render
from storage.device_legacy_cut import ATTEMPTS, OPS, readonly, require
from vibe.message_identity import NOTIFY_TYPE


if TYPE_CHECKING:
    from storage.device_cutover import SealedSource


@dataclass(frozen=True)
class Notice:
    request: str
    kind: str
    session: str
    reason: str
    run: str | None = None


def _schedules(source):
    with readonly(source.main) as main:
        for raw in evidence.raw_rows(main, f'SELECT * FROM {OPS} o WHERE EXISTS (SELECT 1 FROM {ATTEMPTS} a '
                               "WHERE a.operation_id=o.operation_id AND (claim_state IN ('pending','claimed') OR "
                               "(action='create' AND terminal_state='cancelled' AND receipt_json IS NOT NULL)))"):
            try:
                op = evidence.decoded(raw)
                evidence.released._kind(op['kind'])
                evidence.identifier(op['session_id'], 'session_id')
                timeline = evidence.timeline(main, ATTEMPTS, op)
            except evidence.BAD_VALUE:
                continue  # no reliable recipient/fact for this item; leave siblings independent
            create, scheduled = next(p for p in timeline if p[0]['action'] == 'create')
            removals = [(a, r) for a, r in timeline if a['action'] == 'cancel']
            removed = any(r and r['state'] == 'cancelled' for _, r in removals)
            last_set = (scheduled and scheduled['state'] == 'scheduled' and create['terminal_state'] == 'scheduled'
                        and (scheduled['fireAt'], scheduled['timeZone']) == (op['fire_at'], op['time_zone']))
            for a, receipt in timeline:
                if a['action'] == 'create':
                    if removed or (a['claim_state'] == 'settled' and not (
                            a['terminal_state'] == 'cancelled' and receipt and receipt['state'] == 'scheduled')):
                        continue
                    reason = 'schedule_create_unconfirmed' if a['lease_token'] else 'schedule_create_unissued'
                elif a['claim_state'] == 'settled' or removed:
                    continue
                elif a['lease_token']:
                    reason = 'schedule_remove_unconfirmed'
                else:
                    uncertain = any(prev['generation'] < a['generation'] and evidence.removal_effect(prev, result) == 'uncertain'
                                    for prev, result in removals)
                    reason = 'schedule_remove_unissued_last_set' if last_set and not uncertain else 'schedule_remove_unissued'
                yield Notice(a['request_id'], op['kind'], op['session_id'], reason)


def _health(source, now):
    if source.private is None:
        return
    store = source.mobile_store()
    from storage import device_evidence_read as history
    from storage.device_legacy_cut import witness
    with witness(source, 'private') as frozen:
        for row in history.requests(frozen):
            rid = row['id']
            require(re.fullmatch(r'mreq_[0-9a-f]{32}',rid))
            ended = row['state'] in ('queued','claimed')
            reason = 'health_ended_at_upgrade' if ended else 'health_previously_' + row['state']
            require(reason in REASONS)
            with store.transaction() as private:
                if ended:
                    private.execute("UPDATE requests SET state='expired',ended_at=?,waiter_id=NULL,waiter_until=NULL "
                                    "WHERE id=? AND state IN ('queued','claimed')",(now,rid))
            if row['callback_session'] and row['callback_state'] not in ('sent','consumed'):
                yield Notice(rid,'health',row['callback_session'],reason,row['callback_run'])


def stage(source: SealedSource):
    """After item classification. Replaying reads the cut's facts, not an invented expiry clock."""
    from itertools import chain
    now = datetime.now(timezone.utc).isoformat()
    any_debt = False
    for n in chain(_schedules(source), _health(source, now)):
        if not n.session:
            continue
        with source.mobile_store(create=True).transaction() as private:
            private.execute('CREATE TABLE IF NOT EXISTS channel_legacy_notices(cut TEXT, request TEXT, kind TEXT, '
                            'session TEXT, reason TEXT, run TEXT, settled INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(cut,request))')
            private.execute('INSERT OR IGNORE INTO channel_legacy_notices(cut,request,kind,session,reason,run) VALUES(?,?,?,?,?,?)',
                            (source.cut,n.request,n.kind,n.session,n.reason,n.run))
        any_debt = True
    return any_debt


def _run_fact(rows, n):
    if not rows:
        return 'absent'
    expected = (n.run, 'agent_run', 'callback', 'mobile:'+n.request, n.session)
    return 'delivered' if len(rows)==1 and tuple(rows[0]) == expected else 'uncertain'


class _LanguageRequired(Exception):
    """Only a new append requires the current language, not suppression or replay."""


def _settle(reg, frozen, private_history, n, source, now, language):
    from sqlalchemy import select
    from storage import device_evidence_read as history
    from storage.models import agent_sessions, messages, state_meta
    digest = hashlib.sha256((source.cut+':'+n.request).encode()).hexdigest()
    key, mid = 'device.legacy.notice.v1:'+digest, 'msg_'+digest
    if n.kind == 'health':
        if source.private is None or n.reason not in REASONS or not n.reason.startswith('health_'):
            return False
        old = history.prior_notice(private_history, n.kind, n.request)
        if not old or tuple(old) != (n.session,n.run):
            return False
    else:
        old = history.prior_notice(frozen, n.kind, n.request)
        if not old or tuple(old) != (n.session,n.kind) or n.reason not in REASONS or not n.reason.startswith('schedule_'):
            return False
    old = reg.execute(select(messages).where(messages.c.id == mid)).mappings().first()
    mark = reg.scalar(select(state_meta.c.value_json).where(state_meta.c.key==key))
    if mark is not None:
        receipt = json.loads(mark)
        if receipt == 'suppressed':
            return old is None
        # No release wrote an earlier append receipt. Message and language commit
        # together: a missing/unknown language is a contradiction, never a default.
        if (old is None or not isinstance(receipt, dict) or set(receipt) != {'disposition', 'language'}
                or receipt['disposition'] != 'appended' or receipt['language'] not in LANGUAGES):
            return False
        text = render(n.reason, n.kind, n.request, receipt['language'])
        return ((old['session_id'], old['platform'], old['type'], old['author'], old['source'], old['content_text'])
                == (n.session, 'web', NOTIFY_TYPE, 'system', 'device_update', text)
                and json.loads(old['content_json']) == {'text': text})
    if old is not None:
        return False  # No receipt for this ID: never certify or overwrite a collision.
    suppress = False
    if n.kind == 'health':
        with source.mobile_store().transaction(read_only=True) as private:
            live = private.execute('SELECT callback_session,callback_run,callback_state FROM requests WHERE id=?',(n.request,)).fetchone()
        if live and (not live['callback_session'] or live['callback_state'] in ('sent','consumed')):
            suppress = True
        elif not live or tuple(live[:2]) != (n.session,n.run) or live['callback_state'] not in ('pending','claimed') or not (
                isinstance(n.run,str) and re.fullmatch('[0-9a-f]{32}',n.run)):
            return False
        else:
            actor = 'mobile:'+n.request
            fields = 'id,run_type,source_kind,source_actor,session_id'
            query = f"SELECT {fields} FROM agent_runs WHERE id=? OR (source_kind='callback' AND source_actor=?) LIMIT 2"
            before = _run_fact(history.runs(frozen, n.request, n.run), n)
            current = _run_fact(reg.exec_driver_sql(query,(n.run,actor)).fetchall(), n)
            if 'delivered' in (before,current):
                suppress = True
            elif 'uncertain' in (before,current):
                return False
    destination = reg.execute(select(agent_sessions.c.status,agent_sessions.c.scope_id).where(agent_sessions.c.id==n.session)).first()
    prior = history.destination(frozen, n.kind, n.request, n.session)
    if not prior or not destination or 'archived' in (prior[0],destination.status):
        suppress = True
    elif prior[0] != 'active' or destination.status != 'active':
        return False
    receipt = 'suppressed'
    if not suppress:
        if language is None:
            raise _LanguageRequired
        text = render(n.reason, n.kind, n.request, language)
        reg.execute(messages.insert().values(id=mid,scope_id=destination.scope_id,session_id=n.session,platform='web',
                    author='system',type=NOTIFY_TYPE,source='device_update',content_text=text,content_json=json.dumps({'text':text}),
                    metadata_json='{}',created_at=now,updated_at=now))
        from storage.context_boundary import stamp_message

        stamp_message(reg, n.session, mid)
        receipt = {'disposition': 'appended', 'language': language}
    reg.execute(state_meta.insert().values(key=key,value_json=json.dumps(receipt),updated_at=now))
    return True


def _settle_row(engine, frozen, private_history, notice, source):
    def attempt(language):
        with engine.begin() as reg:
            reg.exec_driver_sql('BEGIN IMMEDIATE')
            return _settle(reg, frozen, private_history, notice, source, datetime.now(timezone.utc).isoformat(), language)

    try:
        return attempt(None)
    except _LanguageRequired:
        pass
    # Release the registry writer before loading config. Then recheck the
    # destination, prior delivery and receipt before committing the append.
    from config.v2_config import V2Config
    language = V2Config.load().language
    return attempt(language) if language in LANGUAGES else False


# A startup hint, not authority: the worker must resolve the current pair again.
def retry_pending():
    """The settled flag belongs to the home, not the worker which staged it."""
    from storage.db import get_cached_sqlite_engine
    from storage.device_cutover import open_paired_source
    from vibe.runtime import current_process_owns_service_instance
    if not current_process_owns_service_instance():
        return
    engine = get_cached_sqlite_engine()
    with engine.connect() as reg:
        reg.exec_driver_sql('BEGIN')
        source = open_paired_source(reg)
    store = source.existing_store()
    if store is None:
        return
    with store.transaction(read_only=True) as private:
        if not private.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='channel_legacy_notices'").fetchone():
            return
        if not private.execute('SELECT 1 FROM channel_legacy_notices WHERE cut=? AND settled=0 LIMIT 1', (source.cut,)).fetchone():
            return
    reconcile(source, engine)


def reconcile(source: SealedSource, engine):
    """The caller only invokes this for staged debt; failure or uncertainty is retryable, not a readiness gate."""
    from sqlalchemy.exc import SQLAlchemyError

    store = source.mobile_store()
    cursor = ''
    complete = True
    from storage.device_legacy_cut import witness
    with witness(source, 'main') as frozen, (witness(source, 'private') if source.private else nullcontext()) as private_history:
        while True:
            with store.transaction(read_only=True) as private:
                rows = private.execute('SELECT request,kind,session,reason,run FROM channel_legacy_notices WHERE cut=? AND settled=0 '
                                       'AND request>? ORDER BY request LIMIT 64',(source.cut,cursor)).fetchall()
            if not rows:
                return complete
            for row in rows:
                n = Notice(*row)
                try:
                    decided = _settle_row(engine, frozen, private_history, n, source)
                except (ValueError, TypeError, RecursionError, sqlite3.Error, SQLAlchemyError, OSError, MobileError):
                    decided = False  # leave private debt, try the next recorded destination
                if decided:
                    with store.transaction() as private:
                        private.execute('UPDATE channel_legacy_notices SET settled=1 WHERE cut=? AND request=?',(source.cut,n.request))
                else:
                    complete = False
                cursor = n.request
