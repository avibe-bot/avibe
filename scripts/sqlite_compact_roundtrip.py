"""One compact-format release probe, loaded by path inside each selected wheel's -I process.

Each writer adds a cohort to the same fixture; independent cold readers verify every earlier
cohort against receipts containing the original submitted content. No release flags are patched.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys


COHORTS = ('history', 'before', 'short', 'after')
SECRET = 'COMPACT_ROUNDTRIP'


def report(path: Path, head: str, tag: str) -> None:
    from scripts.sqlite_predecessor_contract import _requires_3212

    strict = _requires_3212(tag or None)
    if not path.is_file():
        if not strict:
            print('Compact fall-back: NOT PROVED (non-strict rehearsal; no result).')
            return
        raise RuntimeError('Compact fall-back: strict failure; NOT PROVED (no completed real-wheel receipt)')
    result = json.loads(path.read_text())
    if not strict:
        if result != {'status': 'not proved', 'head': head}:
            raise RuntimeError('Unexpected non-strict compact rehearsal receipt')
        print('Compact fall-back: NOT PROVED (non-strict rehearsal).')
        return
    wheel = result.get('wheel', {})
    if (result.get('status') != 'passed' or result.get('head') != head or not re.fullmatch(r'[a-f0-9]{40}', head)
            or wheel.get('tag') != 'v3.2.12' or wheel.get('name') != 'avibe_os-3.2.12-py3-none-any.whl'
            or not re.fullmatch(r'sha256:[a-f0-9]{64}', wheel.get('digest', ''))):
        raise RuntimeError('Compact fall-back: strict failure; missing exact-head / stable-wheel evidence')
    print(f"Compact fall-back: passed; head={head} stable={wheel['name']} {wheel['digest']}")


def _member():
    from storage.resource_access_service import ResourceUserContext
    return ResourceUserContext(subject='reader', organization_id='org', organization_member_id='member',
                               organization_role='member', instance_role='member', is_remote=False,
                               instance_access_source='organization_group')


def _new_secret(conn):
    from sqlalchemy import select
    from storage import resource_access_service as acl, vault_service as vault
    from storage.models import vault_secrets
    from storage.vault_crypto import Sealed

    vault.create_secret(conn, name=SECRET, sealed=Sealed('fixture', 'fixture', 'fixture'))
    rid = conn.execute(select(vault_secrets.c.id).where(vault_secrets.c.name == SECRET)).scalar_one()
    acl.ensure_resource_policy(conn, resource_kind='vault_secret', resource_id=rid, organization_id='org',
                               owner_user_id='other', access_level='public', group_ids=[], policy_revision=1,
                               last_applied_control_plane_revision=1)
    return rid


def _high(conn):
    return int(conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key='vault_audit_snapshot_high_water'").scalar_one())


def _audit_write(conn, phase):
    from storage import vault_service as vault

    high = _high(conn)
    if phase in ('short', 'after'):
        vault.delete_secret(conn, SECRET)
    from sqlalchemy import select
    from storage.models import vault_secrets

    if phase != 'before':
        rid = _new_secret(conn)
    else:
        rid = conn.execute(select(vault_secrets.c.id).where(vault_secrets.c.name == SECRET)).scalar_one()
    original = vault._build_audit_access_snapshot(conn, [SECRET])
    resource, = original['resources']
    assert (resource['name'], resource['resource_id'], resource['policy']['resource_id'],
            resource['policy']['access_level']) == (SECRET, rid, rid, 'public'), 'incorrect captured identity/policy'
    denied = deepcopy(original)
    denied['resources'][0]['policy'] = None  # Member does not bypass missing historical evidence.
    result = {}
    for label, snapshot in [('allowed', original), ('again', original), ('denied', denied)]:
        request_id = f'{phase}-{label}'
        vault.audit(conn, 'proxied', secret_name=SECRET, request_id=request_id, access_snapshot=snapshot,
                    delivery={'status': 200})
        row_id, raw = conn.exec_driver_sql('SELECT id, delivery FROM vault_audit WHERE request_id=?', (request_id,)).one()
        result[label] = [row_id, raw, snapshot]
    compact = phase in ('history', 'short')
    assert _high(conn) == high + (2 if compact else 0), 'Vault snapshot allocator changed unexpectedly'
    return result


async def _write(engine, store, sid, phase):
    from sqlalchemy import select
    from core import skill_observability as obs
    from core.agent_core.messages import AssistantMessage, Origin, ToolCallBlock, ToolResultMessage, UserMessage, text
    from core.message_mirror import persist_agent_message
    from modules.im.base import MessageContext
    from storage import agent_events_service, messages_service, skill_observability as skills
    from storage.models import agent_events

    with engine.begin() as conn:
        user = messages_service.append(conn, session_id=sid, scope_id=None, platform='avibe', author='user',
                                       message_type='user', text=phase)
        legacy = agent_events_service.append(conn, scope_id=None, session_id=sid, platform='avibe', event_type='tool_call',
                                            text='legacy tool trace')['id'] if phase == 'history' else None
    inp = await store.consume_input(sid, user['id'], UserMessage((text(phase),)))
    record = {'version': 1, 'model': 'shared', 'provider': 'proof', 'route': 'proof', 'context_seq': inp.context_seq,
              'started_at': 100 + COHORTS.index(phase), 'input_tokens': 100, 'prefix': [[phase, 100, 0]]}
    spare = {**record, 'model': phase}  # Independent routes expose stale/missing state on cold restore.
    call = ToolCallBlock('reused', 'read', {'path': f'/work/{phase}'})
    msg = AssistantMessage((call,), Origin('proof', 'anthropic', 'shared'), 'tool_use')
    response = await store.append_response(sid, msg, final=False, cache=record, metadata={
        'tool_projection': {'version': 1, 'backend': 'vibey', 'platform': 'avibe', 'cwd': '/work'}})
    from core.agent_core.harness.cache_metrics import CacheTracker
    tracker = CacheTracker()
    tracker.restore((), [*await store.load_cache_attempts(sid), record, spare])
    state = list(tracker.latest.values())
    attempt = await store.append_audit(sid, 'attempt', {'version': 1, 'cache': record, 'cache_state': state})
    fork = await store.append_audit(sid, 'fork_turn', {'version': 1, 'cache_attempts': [{'cache': spare}],
                                                       'cache_state': state})
    failed = phase in ('before', 'after')
    await store.append_tool_result(sid, ToolResultMessage(call.id, call.name, (text(phase),), is_error=failed), details={})
    source = {'version': 1, 'response_id': response.row_id, 'call_id': call.id}
    errors = []
    ctx = MessageContext(user_id='proof', channel_id='proof', platform='avibe',
                         platform_specific={'agent_session_id': sid, 'suppress_delivery': True})
    persist_agent_message(ctx, 'toolcall', f'read {phase}', metadata={'tool_call_source': source}, error_sink=errors)
    assert not errors, errors
    now = datetime.now(timezone.utc)
    content = obs.catalog_result([obs.ManagedSkill(phase, 'nonempty proof', Path('/fixture') / phase, (0, 0))])
    observations = [obs.observation('skill.catalog_result', content, session_id=sid) for _ in range(2)]
    with engine.begin() as conn:
        for item in observations:
            item['metadata']['observed_at'] = skills.timestamp(now)
            assert skills.record(conn, item, enabled=lambda: True, now=now) == 'accepted'
        events = dict(conn.execute(select(agent_events.c.id, agent_events.c.content_json).where(
            agent_events.c.id.in_([item['id'] for item in observations]))).all())
        audits = _audit_write(conn, phase)
        return dict(response=response.row_id, attempt=attempt, fork=fork, record=record, spare=spare, state=state, events=events,
                    content=content, retry=observations[0], audits=audits, high=_high(conn), legacy=legacy)


def _check_rows(conn, phase, cohort):
    compact = phase in ('history', 'short')
    record, spare = cohort['record'], cohort['spare']
    def stored(rec):
        return {k: v for k, v in rec.items() if k != 'prefix'} if compact else rec
    raw = conn.exec_driver_sql('SELECT content_json FROM messages WHERE id=?', (cohort['response'],)).scalar_one()
    assert json.loads(raw)['model']['cache'] == stored(record), 'response cache representation'
    for row_id, body in [(cohort['attempt'], {'cache': stored(record)}),
                         (cohort['fork'], {'cache_attempts': [{'cache': stored(spare)}]})]:
        raw = conn.exec_driver_sql('SELECT content_json FROM agent_events WHERE id=?', (row_id,)).scalar_one()
        assert json.loads(raw) == {'version': 1, **body, **({} if compact else {'cache_state': cohort['state']})}, 'audit cache'
    for event_id, original in cohort['events'].items():
        raw = conn.exec_driver_sql('SELECT content_json FROM agent_events WHERE id=?', (event_id,)).scalar_one()
        assert raw == original, 'rewritten Skill receipt'
        body = json.loads(raw)
        assert ('entries_ref' in body, 'entries' in body) == (compact, not compact), 'catalog representation'
    if compact:
        refs = {json.loads(raw)['entries_ref'] for raw in cohort['events'].values()}
        assert len(refs) == 1 and len(cohort['events']) == 2, 'catalog snapshot not shared by both receipts'
    for label, (row_id, original, snapshot) in cohort['audits'].items():
        raw = conn.exec_driver_sql('SELECT delivery FROM vault_audit WHERE id=?', (row_id,)).scalar_one_or_none()
        assert raw == original, f'missing or rewritten {label} Vault audit'
        evidence = json.loads(raw)['_resource_access_snapshot']
        if compact:
            assert set(evidence) == {'ref'}, 'not a Vault reference'
            evidence = json.loads(conn.exec_driver_sql('SELECT snapshot FROM vault_audit_access_snapshots WHERE id=?',
                                                       (evidence['ref'],)).scalar_one())
        assert evidence == snapshot, 'Vault snapshot lost original identity or historical policy'


async def _read(engine, store, sid, cohorts, db):
    from core.agent_core.harness.cache_metrics import CacheTracker
    from core.agent_core.harness.projection import open_tool_calls
    from storage import agent_activity_service as activity, agent_events_service, vault_service as vault
    from storage.read_only_query import run_read_only_query
    from vibe.authorization import AuthorizationContext

    runtime = await store.load_for_run(sid)
    tracker = CacheTracker()
    tracker.restore((), (*runtime.cache_records, *await store.load_cache_attempts(sid)))
    last = list(cohorts)[-1]
    expected = {('proof', 'shared'): cohorts[last]['record']}
    expected.update({('proof', p): c['spare'] for p, c in cohorts.items()})
    assert tracker.latest == expected, 'unreadable short cache baseline'
    assert not open_tool_calls(runtime.entries), 'settled call was reopened'
    results = [row.message for row in runtime.entries if row.kind == 'tool_result']
    assert [(m.tool_call_id, m.content[0].text, m.is_error) for m in results] == [
        ('reused', p, p in ('before', 'after')) for p in cohorts], 'canonical tool results'
    contents = {key: c['content'] for c in cohorts.values() for key in c['events']}
    expected_steps = [(f"tool:{c['response']}:reused", 'failed' if p in ('before', 'after') else 'completed')
                      for p, c in cohorts.items()]
    def query(sql):
        # The reader authorizes SQL, do not open/hydrate these views ourselves.
        return run_read_only_query(sql, db_path=db, page_request=None, user_context=AuthorizationContext(instance_role='owner')).rows
    with engine.connect() as conn:
        for phase, c in cohorts.items():
            _check_rows(conn, phase, c)
        assert _high(conn) == cohorts[last]['high'], 'Vault allocator was reset'
        hydrated = agent_events_service.list_session_events(conn, session_id=sid, event_types=('skill.catalog_result',))
        assert {e['id']: e['content'] for e in hydrated} == contents, 'Skill catalog lost content'
        allowed = {entry[0] for c in cohorts.values() for label, entry in c['audits'].items() if label != 'denied'}
        visible = [r for r in vault.list_audit(conn, secret_name=SECRET, user_context=_member()) if r['event'] == 'proxied']
        assert {r['id'] for r in visible} == allowed and all(json.loads(r['delivery']) == {'status': 200} for r in visible), 'Vault ACL'
        assert not vault._audit_fast_path_allowed(_member())
        owner = [r for r in vault.list_audit(conn, secret_name=SECRET, user_context=AuthorizationContext(instance_role='owner'))
                 if r['event'] == 'proxied']
        assert {r['id'] for r in owner} == {entry[0] for c in cohorts.values() for entry in c['audits'].values()}
        assert all(json.loads(r['delivery']) == {'status': 200} for r in owner)
        raw_traces = conn.exec_driver_sql("SELECT id, metadata_json FROM agent_events WHERE session_id=? AND event_type='tool_call'", (sid,)).all()
        legacy = cohorts['history']['legacy']
        assert sum(row_id == legacy for row_id, _ in raw_traces) == 1
        trace_sources = [json.loads(raw)['tool_call_source']['response_id'] for row_id, raw in raw_traces if row_id != legacy]
        assert Counter(trace_sources) == Counter(c['response'] for p, c in cohorts.items() if p in ('before', 'after')), 'physical tool traces'
        groups = activity.list_turn_groups(conn, session_id=sid)['groups']
        rows = [r for g in groups for r in activity.get_turn_group(conn, session_id=sid, group_id=g['id'])['rows'] if r['kind'] == 'tool_call']
        assert [r['id'] for r in rows].count(legacy) == 1, 'missing or duplicate unlinked Activity trace'
        assert Counter((r['id'], r['status']) for r in rows if r['id'] != legacy) == Counter(expected_steps), 'duplicate or missing Activity step'
    assert {r['id']: json.loads(r['content_json']) for r in query('SELECT id, content_json FROM skill_events') if r['id'] in contents} == contents
    diagnostic = query('SELECT session_id, request_id, purpose, model, started_at FROM cache_requests')
    assert {(r['request_id'], r['purpose'], r['model'], r['started_at']) for r in diagnostic if r['session_id'] == sid} == {
        (row, purpose, model, c['record']['started_at']) for p, c in cohorts.items() for row, purpose, model in (
        (c['response'], 'conversation', 'shared'), (c['attempt'], 'attempt', 'shared'), (c['fork'] + ':0', 'fork_turn', p))}
    sql_steps = query('SELECT session_id, id, status, arguments_json FROM tool_calls ORDER BY order_micros, order_index, id')
    assert [r['id'] for r in sql_steps if r['session_id'] == sid].count(legacy) == 1, 'missing or duplicate unlinked SQL trace'
    assert [(r['id'], r['status'], json.loads(r['arguments_json'])) for r in sql_steps if r['session_id'] == sid and r['id'] != legacy] == [
        (*step, {'path': f'/work/{p}'}) for step, p in zip(expected_steps, cohorts)], 'duplicate, missing or incorrect SQL tool step'


def _return_controls(engine, store, sid, cohorts, db):
    """Separate owners, or rolled-back writes: none of the mixed witnesses is consumed."""
    from core import skill_observability as obs
    from core.agent_core.harness.cache_metrics import CacheTracker
    from storage import skill_observability as skills, vault_service as vault
    from storage.agent_events_retention import run_skill_retention
    from storage.sessions_service import SQLiteSessionsService
    from storage.workbench_sessions_service import archive_session
    from vibe.authorization import AuthorizationContext

    owner = AuthorizationContext(instance_role='owner')
    sessions = SQLiteSessionsService(db)
    try:
        # Anchor immediately before the next cohort begins, not at the present tip.
        child = sessions.reserve_standalone_agent_session(agent_backend='vibey', session_anchor='FORK_CONTROL',
            metadata={'fork_source_session_id': sid, 'fork_source_context_seq': cohorts['before']['record']['context_seq'] - 1},
            authorization_context=owner)
    finally:
        sessions.close()
    runtime = asyncio.run(store.load_for_run(child))
    tracker = CacheTracker()
    tracker.restore((), (*runtime.cache_records, *asyncio.run(store.load_cache_attempts(child))))
    old = cohorts['history']['record']
    assert tracker.latest == {('proof', 'shared'): {k: v for k, v in old.items() if k != 'prefix'}}, 'fork borrowed future cache state'
    restored = list(asyncio.run(store.load_cache_attempts(sid)))
    asyncio.run(store.append_audit(sid, 'attempt', {'version': 1, 'cache_state': restored}))
    from core.agent_core.messages import UserMessage, text
    from storage import messages_service
    with engine.begin() as conn:
        user = messages_service.append(conn, session_id=child, scope_id=None, platform='avibe', author='user',
                                       message_type='user', text='fork control')
    asyncio.run(store.consume_input(child, user['id'], UserMessage((text('fork control'),))))
    asyncio.run(store.append_audit(child, 'attempt', {'version': 1, 'cache': old}))
    with engine.begin() as conn:
        def routes(session):
            return {model: json.loads(raw) for model, raw in conn.exec_driver_sql(
                'SELECT model, record_json FROM session_cache_state WHERE session_id=?', (session,))}
        parent = routes(sid)
        assert parent['after'] == cohorts['after']['spare'], 'inline state not carried into the next compact audit'
        assert routes(child) == {'shared': old}
        archive_session(conn, child, authorization_context=owner)
        assert routes(child) == {} and routes(sid) == parent

    content = obs.catalog_result([obs.ManagedSkill('disposable', 'lifecycle', Path('/fixture/disposable'), (0, 0))])
    items = [obs.observation('skill.catalog_result', content, session_id=sid) for _ in range(2)]
    with engine.begin() as conn:
        for item in items:
            assert skills.record(conn, item, enabled=lambda: True) == 'accepted'
        digest, other = [json.loads(conn.exec_driver_sql('SELECT content_json FROM agent_events WHERE id=?', (i['id'],)).scalar_one())['entries_ref'] for i in items]
        assert digest == other
    for index, item in enumerate(items):
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE agent_events SET created_at='2000-01-01T00:00:00.000000Z' WHERE id=?", (item['id'],))
        assert run_skill_retention(engine)['events'] == 1
        with engine.connect() as conn:
            assert conn.exec_driver_sql('SELECT count(*) FROM skill_catalogs WHERE digest=?', (digest,)).scalar_one() == 1 - index

    # Exercise the actual allocator and ACL reader, then roll back the controls.
    with engine.connect() as conn:
        row, raw, original = cohorts['short']['audits']['allowed']
        ref = json.loads(raw)['_resource_access_snapshot']['ref']
        high = _high(conn)
        for request, snapshot, expected in [('repeat', original, ref), ('new', cohorts['after']['audits']['allowed'][2], high + 1)]:
            vault.audit(conn, 'proxied', secret_name=SECRET, request_id=request, access_snapshot=snapshot)
            delivery = conn.exec_driver_sql('SELECT delivery FROM vault_audit WHERE request_id=?', (request,)).scalar_one()
            assert json.loads(delivery)['_resource_access_snapshot'] == {'ref': expected}
        assert _high(conn) == high + 1
        conn.exec_driver_sql('UPDATE vault_audit SET delivery=? WHERE id=?',
                             (json.dumps({'_resource_access_snapshot': {'ref': high + 2}}), row))
        assert row not in {r['id'] for r in vault.list_audit(conn, secret_name=SECRET, user_context=_member())}


def run(action, home):
    from storage import skill_observability as skills
    from storage.agent_transcript import SQLiteTranscriptStore
    from storage.db import create_sqlite_engine
    from storage.sessions_service import SQLiteSessionsService
    from vibe.authorization import AuthorizationContext

    db = home / 'state/vibe.sqlite'
    manifest = home / 'compact-cohorts.json'
    engine = create_sqlite_engine(db)
    try:
        if action == 'history':
            sessions = SQLiteSessionsService(db)
            try:
                sid = sessions.reserve_standalone_agent_session(agent_backend='vibey', session_anchor='COMPACT_PROOF',
                    workdir=str(home / 'workspace'), authorization_context=AuthorizationContext(instance_role='owner'))
            finally:
                sessions.close()
            cohorts = {}
        else:
            sid, cohorts = json.loads(manifest.read_text())
        store = SQLiteTranscriptStore(engine)
        if action in COHORTS:
            assert list(cohorts) == list(COHORTS[:COHORTS.index(action)]), 'skipped compact writer stage'
            if cohorts:
                asyncio.run(_read(engine, store, sid, cohorts, db))
            if action == 'after':
                # Duplicate receipt on the released inline writer must not allocate or count again.
                item = cohorts['short']['retry']
                with engine.begin() as conn:
                    before = conn.exec_driver_sql('SELECT sum(catalog_offer_count) FROM skill_usage_daily').scalar_one()
                    assert skills.record(conn, item, enabled=lambda: True) == 'duplicate'
                    assert conn.exec_driver_sql('SELECT sum(catalog_offer_count) FROM skill_usage_daily').scalar_one() == before
            cohorts[action] = asyncio.run(_write(engine, store, sid, action))
            manifest.write_text(json.dumps([sid, cohorts]))
        else:
            assert (action, list(cohorts)) in [('read', list(COHORTS[:3])), ('return', list(COHORTS))], 'missing compact cohorts'
        asyncio.run(_read(engine, store, sid, cohorts, db))
        if action == 'return':
            _return_controls(engine, store, sid, cohorts, db)
            asyncio.run(_read(engine, store, sid, cohorts, db))
    finally:
        engine.dispose()


if __name__ == '__main__':
    report(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
