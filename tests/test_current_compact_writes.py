"""Real writer contracts on a service-prepared home, with and without inline history."""
from contextlib import contextmanager
from copy import deepcopy
import json

import pytest
from sqlalchemy import select

from core.agent_core.harness.cache_metrics import CacheTracker
from core.agent_core.messages import ToolCallBlock, ToolResultMessage, text
from core.message_mirror import persist_agent_message
from core.tool_activity import source_link, step_id
from modules.im.base import MessageContext
from storage import agent_events_service, compatibility, skill_observability, vault_service
from storage.agent_transcript import SQLiteTranscriptStore
from storage.db import create_sqlite_engine
from storage.models import agent_events, messages, vault_audit, vault_audit_access_snapshots
from tests.agent_core.fakes import assistant
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.fixtures.post_cut_graph import NEXT
from tests.fixtures.registry_positions import installed_head
from tests.test_session_cache_state import _record
from tests.test_skill_catalogs import catalog
from tests.test_skill_observability import NOW
from tests.test_tool_activity_projection import _mark, _rows, _store
from tests.test_vault_audit_snapshots import _member, _secret_snapshot
from tests.test_vibey_agent import SESSION, session  # noqa: F401

pytestmark = [pytest.mark.no_sqlite_template,
              pytest.mark.parametrize('registry_shape', ['installed', 'table'], indirect=True)]


@pytest.fixture
def engine(registry_shape, fresh_paired_home):
    db = create_sqlite_engine(fresh_paired_home / 'state' / 'vibe.sqlite')
    try:
        with db.connect() as conn:
            assert conn.exec_driver_sql('select version_num from alembic_version').scalar_one() == (
                NEXT if registry_shape != 'installed' else installed_head())
            assert compatibility.read_compatibility_epoch(conn.connection.driver_connection) == 4
        yield db
    finally:
        db.dispose()


@contextmanager
def writer(monkeypatch, *, inline):
    # Source fixture only: 3.2.12 had the same writers but no post-cut permission.
    # Do not change the DB epoch, the build literal, or synthesize storage rows.
    with monkeypatch.context() as previous:
        if inline:
            previous.setattr('storage.session_cache.permits_compact_writes', lambda _: False)
            previous.setattr(compatibility, 'permits_compact_writes', lambda _: False)
            previous.setattr(compatibility, 'permits_tool_trace_suppression', lambda _: False)
        yield


async def test_prepared_home_writes_short_forms_beside_intact_inline_history(engine, session, monkeypatch):
    store = await _store(engine)
    monkeypatch.setattr('core.message_mirror.get_cached_sqlite_engine', lambda: engine)
    ctx = MessageContext(user_id='test', channel_id='test', platform='avibe',
                         platform_specific={'agent_session_id': SESSION, 'suppress_delivery': True})
    calls, records, catalogs, attempts = [], [], {}, []
    for form in ('inline', 'compact'):
        inline = form == 'inline'
        _, _, cache = _record(model=form)
        observation = catalog(session_id=SESSION)
        call = ToolCallBlock('reused', 'read', {'path': f'/work/{form}'})
        with writer(monkeypatch, inline=inline):
            response = await store.append_response(SESSION, assistant('', calls=(call,)), final=False,
                                                   metadata=_mark(), cache=cache)
            attempts.append(await store.append_audit(SESSION, 'attempt', {'version': 1, 'cache': cache, 'cache_state': [cache]}))
            await store.append_tool_result(SESSION, ToolResultMessage(call.id, call.name, (text(form),)), details={})
            errors = []
            persist_agent_message(ctx, 'toolcall', form, metadata={'tool_call_source': source_link(response.row_id, call.id)},
                                  error_sink=errors)
            assert not errors
            with engine.begin() as conn:
                assert skill_observability.record(conn, observation, enabled=lambda: True, now=NOW) == 'accepted'
        calls.append(step_id(response.row_id, call.id))
        records.append((response.row_id, cache))
        catalogs[observation['id']] = observation['content']

    cold = SQLiteTranscriptStore(engine)
    runtime = await cold.load_for_run(SESSION)
    tracker = CacheTracker()
    tracker.restore((), (*runtime.cache_records, *await cold.load_cache_attempts(SESSION)))
    assert tracker.latest == {(rec['provider'], rec['model']): rec for _, rec in records}
    assert [r.message.content[0].text for r in runtime.entries if r.kind == 'tool_result'] == ['inline', 'compact']
    with engine.connect() as conn:
        for n, (row_id, rec) in enumerate(records):
            raw = conn.execute(select(messages.c.content_json).where(messages.c.id == row_id)).scalar_one()
            stored = json.loads(raw)['model']['cache']
            expected = rec if n == 0 else {k: v for k, v in rec.items() if k not in {'prefix', 'route_hashes', 'tool_hashes'}}
            assert stored == expected
            audit = conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == attempts[n])).scalar_one()
            assert json.loads(audit) == {'version': 1, 'cache': expected, **({'cache_state': [rec]} if n == 0 else {})}
        bodies = [json.loads(conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == event_id)).scalar_one())
                  for event_id in catalogs]
        assert bodies[0] == next(iter(catalogs.values()))
        assert 'entries_ref' in bodies[1] and 'entries' not in bodies[1]
        hydrated = agent_events_service.list_session_events(conn, session_id=SESSION, event_types=('skill.catalog_result',))
        assert {event['id']: event['content'] for event in hydrated} == catalogs
        traces = conn.execute(select(agent_events.c.metadata_json).where(agent_events.c.event_type == 'tool_call')).scalars()
        assert [json.loads(raw)['tool_call_source'] for raw in traces] == [source_link(records[0][0], 'reused')]
        assert [row['id'] for row in _rows(conn) if row['kind'] == 'tool_call'] == calls


def test_prepared_home_compact_audit_resolves_original_identity_and_denies_missing_policy(engine, monkeypatch):
    with engine.begin() as conn:
        original = _secret_snapshot(conn)
        # Members manage the instance; even private is visible to this principal.
        # An absent captured policy must instead fail closed, not use today's policy.
        denied = deepcopy(original)
        denied['resources'][0]['policy'] = None
        for form in ('inline', 'compact'):
            with writer(monkeypatch, inline=form == 'inline'):
                for outcome, snapshot in [('allowed', original), ('denied', denied)]:
                    vault_service.audit(conn, 'proxied', secret_name='KEY', access_snapshot=snapshot,
                                        delivery={'receipt': f'{form}-{outcome}'})
        vault_service.delete_secret(conn, 'KEY')
        replacement = _secret_snapshot(conn)
        assert replacement['resources'][0]['resource_id'] != original['resources'][0]['resource_id']
    with engine.connect() as conn:
        receipts = {}
        for raw in conn.execute(select(vault_audit.c.delivery).where(vault_audit.c.event == 'proxied')).scalars():
            delivery = json.loads(raw)
            receipts[delivery['receipt']] = delivery['_resource_access_snapshot']
        for outcome, snapshot in [('allowed', original), ('denied', denied)]:
            assert receipts[f'inline-{outcome}'] == snapshot
            ref = receipts[f'compact-{outcome}']
            assert set(ref) == {'ref'}
            raw = conn.execute(select(vault_audit_access_snapshots.c.snapshot).where(
                vault_audit_access_snapshots.c.id == ref['ref'])).scalar_one()
            assert json.loads(raw) == snapshot
        visible = vault_service.list_audit(conn, secret_name='KEY', user_context=_member())
        assert sorted(json.loads(row['delivery'])['receipt'] for row in visible if row['event'] == 'proxied') == [
            'compact-allowed', 'inline-allowed']
