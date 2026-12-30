from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import update

from core import async_timeouts
from core.agent_core.agent.loop import Agent
from core.agent_core.ai.anthropic import wire_request
from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.harness.context import compaction_payload
from core.agent_core.harness.projection import context_view
from core.agent_core.messages import ToolCallBlock, UserMessage, text
from core.agent_core.tools.base import JobStatus, ToolResult
from core.agent_input import AgentInputMetadata, format_harness_time
from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest
from core.control_requests import OPERATIONS
from core.session_turns import DeliveryRequest, SessionTurnManager, Turn
from core.tool_activity import PROJECTION_KEY, PROJECTION_VERSION
from modules.agents.vibey.tools import ToolSuite
from storage import agent_events_service, message_deliveries, messages_service, tool_activity_service
from storage.background import SQLiteBackgroundTaskStore
from storage.models import agent_sessions
from tests.agent_core.fakes import SELECTION, FakeJobHost, FakeModelRouter, ScriptedProvider, assistant, quiet_ends  # noqa: F401
from tests.test_vibey_agent import (  # noqa: F401 (fixtures)
    _SCOPES,
    _Harness,
    _insert_session,
    _owner_settled,
    _turn,
    engine,
    session,
)
from tests.test_session_delivery_fsm import _Controller as TurnController
from tests.test_session_delivery_fsm import _context
from tests.ui_server_test_helpers import csrf_headers, remote_peer, remote_session_cookie, save_config


pytestmark = pytest.mark.usefixtures("quiet_ends")


def _wire_bytes(request):
    return json.dumps(wire_request(request, request.messages, gateway=True).body, ensure_ascii=False).encode()


@pytest.mark.parametrize(("source", "has_example"), [
    (None, True), ("scheduled task reminders", True), ("watch delivered", True), (None, False),
])
async def test_reset_is_a_silent_drop_and_prefixes_only_the_first_model_request(
    engine, session, tmp_path, monkeypatch, source, has_example,
):
    bot_id = "ses_main"
    if not has_example:
        monkeypatch.setattr("core.agent_core.agent.loop.example_query", lambda *_, **__: None)
    from storage import session_digest
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
        session_digest.update_settings(conn, {'enabled': True})
    scripts = [[Done(assistant(content))] for content in ("old Bot reply", "fresh reply", "next reply")]
    bot = _Harness(engine, tmp_path, "avibe", scripts, session_id=bot_id)
    memory = tmp_path / "MEMORY.md"
    memory.write_text("memory stays\n")
    await bot.agent.handle_message(bot.request("old user conversation"))
    before = [*bot.rows("user"), *bot.rows("result")]

    # A conversation reset must clear both the upload and the previous answer, not just
    # the projected transcript. Preserve the cooldown and fence an in-flight completion.
    from datetime import timezone
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO session_status VALUES (?,?,'refreshing',NULL,'{}')", (bot_id, now.isoformat()))
    result = await bot.agent.reset_conversation(bot_id, notice="Conversation reset")
    assert result["ok"]
    with engine.connect() as conn:
        assert conn.exec_driver_sql(
            'SELECT status,digest_json FROM session_status WHERE session_id=?', (bot_id,),
        ).one() == ('failed', None)
    reset_at = result["message"]["created_at"]
    assert [*bot.rows("user"), *bot.rows("result")] == before
    assert memory.read_text() == "memory stays\n"
    divider, = bot.rows("notify")
    assert divider["context_seq"] is None
    assert divider["content_text"] == "Conversation reset"
    assert json.loads(divider["metadata_json"])["event"] == "conversation_reset"
    reset_view = context_view(await bot.context_rows())
    assert reset_view.messages == ()

    if source:
        # Render the same Harness sender head the Task and Watch delivery path supplies.
        body = AgentInputMetadata(harness_source=source).render("my next input", bot.controller.config)
    else:
        body = "my next input"
    await bot.agent.handle_message(bot.request(body))
    bot.new_agent()  # A fresh runtime cannot replay the consumed notice.
    await bot.agent.handle_message(bot.request("my second input"))
    pre_reset, first, second = bot.provider.requests
    assert first.system == pre_reset.system
    assert len(first.messages) == 1 and isinstance(first.messages[0], UserMessage)
    reset_time = format_harness_time(datetime.fromisoformat(reset_at).astimezone())
    example = (
        ' For example:\nvibe data query --sql "SELECT at, topic, role, substr(text,1,300) AS text, context_seq FROM transcript'
        f" WHERE session_id='{bot_id}' AND kind IN ('user','result') AND at <= '{reset_at}'"
        ' ORDER BY at DESC LIMIT 50" --limit 50 --format text'
    ) if has_example else ""
    notice = (
        f"[Harness: conversation reset by the user at {reset_time}. Nothing said before this point is in your "
        "context. Your memory directory still holds what you wrote down. The earlier messages of this conversation "
        f"are stored in Avibe's transcript view, session_id = '{bot_id}'; read them with `vibe data query`.{example}\n"
        "Read what you need for the message below, and no more than that.]"
    )
    assert first.messages[0].content[0].text.startswith(f"{notice}\n")
    assert _wire_bytes(first).count(b"[Harness: conversation reset by the user") == 1
    assert b"conversation reset by the user" not in _wire_bytes(second)
    assert b"old user conversation" not in _wire_bytes(first) + _wire_bytes(second)
    assert b"old Bot reply" not in _wire_bytes(first) + _wire_bytes(second)
    assert b"Conversation reset" not in _wire_bytes(first) + _wire_bytes(second)


@pytest.mark.parametrize('damage', ['json', 'version', 'input', 'overlong'])
async def test_partner_reset_survives_cold_reopen_without_rewriting_history(engine, session, tmp_path, damage, monkeypatch):
    sid = 'ses_main'
    with engine.begin() as conn:
        _insert_session(conn, sid, _SCOPES['avibe'])
    replies = ('fresh', 'again') if damage == 'overlong' else ('reply one', 'fresh', 'again')
    bot = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(t))] for t in replies], session_id=sid)
    first = bot.request('old input' if damage != 'overlong' else 'x' * 120_000)
    await bot.agent.handle_message(first)
    await bot.agent.store.append_payload(sid, 'replay_refusal', {
        'version': 1, 'source_identity': 'old-source', 'payloads': ['signature'],
    })
    if damage == 'overlong':
        assert not bot.provider.requests and bot.controller.terminals[-1]['is_error']
        _owner_settled(engine, first)
    else:
        with engine.begin() as conn:
            mid, raw = conn.exec_driver_sql(
                'SELECT id,content_json FROM messages WHERE session_id=? AND context_seq=?',
                (sid, 1 if damage == 'input' else 2),
            ).one()
            data = json.loads(raw)
            data['model']['version'] = 999
            broken = json.dumps(data) if damage == 'version' else '{'
            conn.exec_driver_sql('UPDATE messages SET content_json=? WHERE id=?', (broken, mid))
        bot.new_agent()
        failed = bot.request('does not reach the provider')
        await bot.agent.handle_message(failed)
        assert len(bot.provider.requests) == 1 and bot.controller.terminals[-1]['is_error']
        # The adapter fails before accepting this Delivery. A real reset joins
        # its owner; exercise both sides of the definitive not-written receipt.
        assert not (await bot.agent.reset_conversation(sid, notice='blocked'))['ok']
        with engine.begin() as conn:
            tid = _turn(failed.context)
            delivery, = message_deliveries.deliveries_for_turn(conn, tid)
            assert message_deliveries.terminalize_turn(
                conn, tid, outcome='not_written', settled_by='adapter', evidence_kind='prewrite',
            )['changed']
        assert not (await bot.agent.reset_conversation(sid, notice='blocked'))['ok']
        with engine.begin() as conn:
            assert message_deliveries.record_definitive_attempt(
                conn, delivery['id'], expected_version=delivery['version'], expected_states=('claimed',),
                outcome='not_written', next_state='retired',
            )

    def original():
        with engine.connect() as conn:
            return conn.exec_driver_sql(
                'SELECT * FROM messages WHERE session_id=? ORDER BY id', (sid,),
            ).all()

    if damage == 'version':
        from storage import agent_transcript as transcript

        # A newer reader understands both generations. No write to the old row.
        read_version = transcript._is_current_version
        with monkeypatch.context() as upgraded:
            upgraded.setattr(transcript, '_is_current_version', lambda p: p.get('version') == 999 or read_version(p))
            prior = await bot.agent.store.load_for_preview(sid)
            assert any(r.row_id == mid for r in prior.entries)
    before = original()
    cut = await bot.agent.reset_conversation(sid, notice='Conversation reset')
    assert cut['ok'] and cut['changed']
    assert set(before) <= set(original())
    engine.dispose()  # Reopen from disk with no warm connections or adapter state.
    bot.new_agent()
    await bot.agent.handle_message(bot.request('new question'))
    assert not bot.controller.terminals[-1]['is_error']
    assert b'new question' in _wire_bytes(bot.provider.requests[-1])
    assert b'conversation reset by the user' in _wire_bytes(bot.provider.requests[-1])
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_events SET metadata_json='{}' WHERE session_id=? AND event_type='context_compaction'", (sid,))
        if damage == 'version':
            monkeypatch.setattr(transcript, '_is_current_version', lambda p: p.get('version') == 999 or read_version(p))
            assert conn.exec_driver_sql('SELECT content_json FROM messages WHERE id=?', (mid,)).scalar_one() == broken
    bot.new_agent()
    await bot.agent.handle_message(bot.request('later question'))
    assert not bot.controller.terminals[-1]['is_error']
    assert set(before) <= set(original())
    wire = _wire_bytes(bot.provider.requests[-1])
    assert b'fresh' in wire and b'new question' in wire and b'later question' in wire
    assert b'conversation reset by the user' not in wire
    for request in bot.provider.requests[-2:]:
        assert ('old-source', 'signature') in request.endpoint.opaque_refused
        body = _wire_bytes(request)
        assert b'old input' not in body and b'reply one' not in body and b'x' * 1000 not in body


MARKER = 'words-of-the-damaged-row'


def _refused_as(caplog, why, row):
    """One line for whoever reads the log: the condition and the row, nothing the row holds."""
    lines = [record.getMessage() for record in caplog.records if record.name == 'storage.unreadable_reset']
    assert lines == ([] if why is None else [
        f'Reset over an unreadable history refused: {why}, Session=ses_main, row={row}'])
    assert MARKER not in caplog.text


@pytest.mark.parametrize(('risk', 'why'), [
    ('busy', 'open_work'), ('lineage', 'fork_or_return'), ('returned', 'fork_or_return'),
    ('unsettled', 'missing_completion_facts'), ('several', 'several_damaged_rows'),
    ('open', 'open_work'), ('slot', 'missing_completion_facts'), ('race', 'lost_race'), ('replace', 'lost_race'),
    ('read_fault', None), ('accepted', 'open_work'), ('lock', 'database_busy'),
    ('unknown_call', 'missing_completion_facts'),
])
async def test_reset_never_treats_uncertainty_as_empty_history(engine, session, tmp_path, monkeypatch, caplog, risk, why):
    from storage.agent_transcript import TranscriptError

    sid = 'ses_main'
    with engine.begin() as conn:
        _insert_session(conn, sid, _SCOPES['avibe'])
    bot = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('answer'))]], session_id=sid)
    first = bot.request('before')
    await bot.agent.handle_message(first)
    if risk == 'accepted':
        tid = _turn(first.context)
        delivery, attempt = bot.open_steer('not consumed yet', tid, bot.controller.started[-1])
        bot.accept_steer(delivery, attempt, tid)
    with engine.begin() as conn:
        if risk != 'busy':
            message_deliveries.terminalize_turn(
                conn, _turn(first.context), outcome='failed' if risk in ('unsettled', 'several') else 'completed',
                settled_by='adapter', evidence_kind='test',
            )
        if risk == 'unknown_call':
            conn.exec_driver_sql(
                "UPDATE messages SET content_json=json_set(content_json, '$.model.version', 999, "
                "'$.model.message.content[0].type', 'tool_call') WHERE session_id=? AND context_seq=2", (sid,),
            )
        else:
            conn.exec_driver_sql('UPDATE messages SET content_json=? WHERE session_id=? AND context_seq=2', ('{' + MARKER, sid))
        if risk == 'several':
            conn.exec_driver_sql('UPDATE messages SET content_json=? WHERE session_id=? AND context_seq=1', ('{' + MARKER, sid))
        if risk == 'slot':
            conn.exec_driver_sql(
                "UPDATE messages SET metadata_json=json_set(metadata_json, '$.call_job_slot_v1', 1) "
                'WHERE session_id=? AND context_seq=2', (sid,),
            )
        if risk == 'lineage':
            conn.exec_driver_sql(
                "UPDATE agent_sessions SET metadata_json=json_set(metadata_json, '$.fork_source_session_id', 'other') "
                'WHERE id=?', (sid,),
            )
    store = bot.agent.store
    if risk == 'open':
        call = ToolCallBlock(id='unresolved', name='bash', arguments={})
        await store.append_response(sid, assistant('', calls=(call,)), final=False)
    if risk == 'read_fault':
        monkeypatch.setattr(store, 'load_for_run', AsyncMock(side_effect=TranscriptError('not a decoder fault')))
    if risk == 'returned':
        from storage import unreadable_reset

        monkeypatch.setattr(unreadable_reset, 'read_projection', lambda *_: SimpleNamespace(boundary=object()))
    if risk in ('race', 'replace'):
        reset = store.reset_conversation

        async def write_before_cut(*args, **kwargs):
            if risk == 'race':
                await store.append_response(sid, assistant('other writer'), final=True)
            else:
                with engine.begin() as conn:
                    conn.exec_driver_sql("UPDATE messages SET content_json='{}' WHERE session_id=? AND context_seq=2", (sid,))
            return await reset(*args, **kwargs)

        monkeypatch.setattr(store, 'reset_conversation', write_before_cut)
    with engine.connect() as blocker:
        if risk == 'lock':
            blocker.exec_driver_sql('BEGIN IMMEDIATE')
        assert await bot.agent.reset_conversation(sid, notice='blocked') == {'ok': False, 'code': 'session_reset_busy'}
    assert not bot.rows('notify')
    with engine.connect() as conn:
        row = conn.exec_driver_sql('SELECT id FROM messages WHERE session_id=? AND context_seq=2', (sid,)).scalar_one()
    _refused_as(caplog, why, row)
    with engine.connect() as conn:
        assert not conn.exec_driver_sql(
            "SELECT id FROM agent_events WHERE session_id=? AND event_type='context_compaction'", (sid,),
        ).first()


@pytest.mark.parametrize('damaged', ['step', 'result', 'second_result', 'older_step', 'older_result', 'version_step', 'version_result'])
async def test_reset_crosses_a_settled_tool_batch_without_replaying_it(engine, session, tmp_path, damaged):
    from storage.agent_transcript import TranscriptError

    sid = 'ses_main'
    with engine.begin() as conn:
        _insert_session(conn, sid, _SCOPES['avibe'])
    call = ToolCallBlock('reused', 'read', {})
    calls = (call, ToolCallBlock('sibling', 'read', {})) if damaged == 'second_result' else (call,)
    scripts = [[Done(assistant('old step', calls=calls))], [Done(assistant('old answer'))]]
    if damaged.startswith('older'):
        scripts.append([Done(assistant('later answer'))])
    scripts.extend([[Done(assistant('new step', calls=(call,)))], [Done(assistant('new answer'))]])
    bot = _Harness(engine, tmp_path, 'avibe', scripts, session_id=sid)
    first = bot.request('old question')
    await bot.agent.handle_message(first)
    assert not bot.controller.terminals[-1]['is_error'] and len(bot.provider.requests) == 2
    last = first
    if damaged.startswith('older'):
        last = bot.request('later question')
        await bot.agent.handle_message(last)
    table = 'messages' if damaged.endswith('step') else 'agent_events'
    seq = 2 if damaged.endswith('step') else 4 if damaged == 'second_result' else 3
    with engine.begin() as conn:
        assert message_deliveries.terminalize_turn(
            conn, _turn(last.context), outcome='completed', settled_by='adapter', evidence_kind='test',
        )['changed']
        if damaged.startswith('version'):
            path = '$.model.version' if table == 'messages' else '$.version'
            change = 'json_set(content_json, ?, 999)'
            args = (path, sid, seq)
        else:
            change = "'{'"
            args = (sid, seq)
        assert conn.exec_driver_sql(
            f'UPDATE {table} SET content_json={change} WHERE session_id=? AND context_seq=?', args,
        ).rowcount == 1

    def history():
        with engine.connect() as conn:
            return {tuple(row) for name in ('messages', 'agent_events') for row in conn.exec_driver_sql(
                f'SELECT id,context_seq,content_json,metadata_json FROM {name} WHERE session_id=? AND context_seq IS NOT NULL',
                (sid,),
            )}

    before = history()
    bot.new_agent()
    with pytest.raises(TranscriptError):
        await bot.agent.store.load_for_run(sid)
    sent = len(bot.provider.requests)
    assert (await bot.agent.reset_conversation(sid, notice='reset'))['ok']
    assert len(bot.provider.requests) == sent
    engine.dispose()
    bot.new_agent()
    await bot.agent.handle_message(bot.request('new question'))
    assert not bot.controller.terminals[-1]['is_error'] and len(bot.provider.requests) == sent + 2
    assert before <= history()
    for request in bot.provider.requests[-2:]:
        body = _wire_bytes(request)
        assert b'new question' in body and b'old question' not in body and b'old step' not in body
        assert b'old answer' not in body and b'later answer' not in body
    assert b'new step' in _wire_bytes(bot.provider.requests[-1])


@pytest.mark.parametrize('risk', [
    'failed', 'no_successor', 'wrong_turn', 'unrecorded', 'other_open', 'changed_answer', 'wrong_id', 'extra_call',
])
async def test_tool_damage_requires_independent_settlement(engine, session, tmp_path, monkeypatch, caplog, risk):
    from storage import unreadable_reset

    sid = 'ses_main'
    with engine.begin() as conn:
        _insert_session(conn, sid, _SCOPES['avibe'])
    call = ToolCallBlock('read_1', 'read', {})
    bot = _Harness(engine, tmp_path, 'avibe', [
        [Done(assistant('', calls=(call,)))], [Done(assistant('answer'))],
    ], session_id=sid)
    first = bot.request('before')
    await bot.agent.handle_message(first)
    with engine.begin() as conn:
        assert message_deliveries.terminalize_turn(
            conn, _turn(first.context), outcome='failed' if risk == 'failed' else 'completed',
            settled_by='adapter', evidence_kind='test',
        )['changed']
        if risk == 'extra_call':
            conn.exec_driver_sql(
                "UPDATE messages SET content_json=json_set(content_json, '$.model.version', 999, "
                "'$.model.message.content[#]', json_object('type','tool_call','id','missing','name','read','arguments',json('{}'))) "
                'WHERE session_id=? AND context_seq=2', (sid,),
            )
        elif risk == 'wrong_id':
            conn.exec_driver_sql(
                "UPDATE agent_events SET content_json=json_set(content_json, '$.version', 999, '$.message.tool_call_id', 'other') "
                'WHERE session_id=? AND context_seq=3', (sid,),
            )
        else:
            assert conn.exec_driver_sql(
                "UPDATE agent_events SET content_json='{' WHERE session_id=? AND context_seq=3", (sid,),
            ).rowcount == 1
        if risk == 'no_successor':
            conn.exec_driver_sql('UPDATE messages SET context_seq=NULL WHERE session_id=? AND context_seq=4', (sid,))
        if risk == 'wrong_turn':
            conn.exec_driver_sql("UPDATE agent_events SET turn_id='other' WHERE session_id=? AND context_seq=3", (sid,))
        if risk == 'unrecorded':
            conn.exec_driver_sql(
                "UPDATE messages SET metadata_json=json_remove(metadata_json, '$.tool_projection.calls') "
                'WHERE session_id=? AND context_seq=2', (sid,),
            )
    if risk == 'other_open':
        await bot.agent.store.append_response(sid, assistant('', calls=(call,)), final=False)
    if risk == 'changed_answer':
        reserve = unreadable_reset.try_reserve_write_lock
        raced = []

        def change_before_reservation(conn):
            with engine.begin() as other:
                other.exec_driver_sql("UPDATE messages SET content_json='{}' WHERE session_id=? AND context_seq=4", (sid,))
            raced.append(True)
            return reserve(conn)

        monkeypatch.setattr(unreadable_reset, 'try_reserve_write_lock', change_before_reservation)
    assert await bot.agent.reset_conversation(sid, notice='reset') == {'ok': False, 'code': 'session_reset_busy'}
    assert not bot.rows('notify')
    if risk == 'changed_answer':
        assert raced == [True]
    with engine.connect() as conn:
        table, seq = ('messages', 2) if risk == 'extra_call' else ('agent_events', 3)
        row = conn.exec_driver_sql(f'SELECT id FROM {table} WHERE session_id=? AND context_seq=?', (sid, seq)).scalar_one()
    _refused_as(caplog, {'changed_answer': 'lost_race', 'other_open': 'open_work'}.get(risk, 'missing_completion_facts'), row)


@pytest.mark.parametrize('change', ['elsewhere', 'same_row', 'turn'])
async def test_reset_checks_local_evidence_not_database_wide_quiescence(engine, session, tmp_path, monkeypatch, change):
    from storage import unreadable_reset

    sid = 'ses_main'
    with engine.begin() as conn:
        _insert_session(conn, sid, _SCOPES['avibe'])
    bot = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('answer'))]], session_id=sid)
    first = bot.request('before')
    await bot.agent.handle_message(first)
    tid = _turn(first.context)
    with engine.begin() as conn:
        assert message_deliveries.terminalize_turn(
            conn, tid, outcome='completed', settled_by='adapter', evidence_kind='test',
        )['changed']
        conn.exec_driver_sql("UPDATE messages SET content_json='{' WHERE session_id=? AND context_seq=2", (sid,))

    # Commit during the expensive read, not while the final writer is held.
    read = unreadable_reset._range
    competed = []

    def concurrent_commit(*args, **kwargs):
        rows = read(*args, **kwargs)
        with engine.begin() as other:
            if change == 'same_row':
                other.exec_driver_sql("UPDATE messages SET content_json='{}' WHERE session_id=? AND context_seq=2", (sid,))
            elif change == 'turn':
                other.exec_driver_sql("UPDATE session_turns SET terminal_outcome='failed' WHERE id=?", (tid,))
            else:
                other.exec_driver_sql("INSERT INTO state_meta(key,value_json,updated_at) VALUES ('unrelated','1','now')")
        competed.append(True)
        return rows

    monkeypatch.setattr(unreadable_reset, '_range', concurrent_commit)
    result = await bot.agent.reset_conversation(sid, notice='reset')
    assert competed == [True]
    if change == 'elsewhere':
        assert result['ok'] and result['changed'] and len(bot.rows('notify')) == 1
    else:
        assert result == {'ok': False, 'code': 'session_reset_busy'} and not bot.rows('notify')


@pytest.mark.parametrize("retry_on_wire", [True, False])
async def test_reset_notice_survives_failed_attempts_until_a_response_commits(engine, session, tmp_path, retry_on_wire):
    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
    failed = (
        ProviderError("rate_limit", "try again", True, status=429)
        if retry_on_wire else
        ProviderError("network", "connection closed", False, partial=assistant("partial", stop_reason="error"))
    )
    bot = _Harness(engine, tmp_path, "avibe", [[failed], [Done(assistant("answered"))], [Done(assistant("later"))]],
                   session_id=bot_id)
    assert (await bot.agent.reset_conversation(bot_id, notice="Conversation reset"))["ok"]
    await bot.agent.handle_message(bot.request("first input"))
    if not retry_on_wire:
        assert len(bot.provider.requests) == 1
        # A later context drop and restart must not lose the unanswered reset.
        store = bot.agent.store
        view = context_view(await store.load(bot_id))
        await store.append_payload(bot_id, "compaction", compaction_payload(
            view, 1, mode="dropped", reason="overflow", checkpoint="", state=(), earlier_record=None,
            tokens_before=0, threshold=0, window=0, summarizer=None, usage=None,
        ))
        bot.new_agent()
        await bot.agent.handle_message(bot.request("try again"))
    bot.new_agent()
    await bot.agent.handle_message(bot.request("later input"))
    assert [b"conversation reset by the user" in _wire_bytes(request) for request in bot.provider.requests] == [
        True, True, False,
    ]
    assert all("conversation reset by the user" not in repr(row.message) for row in await bot.context_rows())


@pytest.mark.parametrize("recovering", [False, True])
async def test_reset_serializes_with_recovery_and_settles_old_calls(
    engine, session, tmp_path, monkeypatch, recovering,
):
    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
    jobs = FakeJobHost()
    jobs.states["old_job"] = JobStatus("running")
    started = asyncio.Event()
    release = asyncio.Event()

    async def render(call, job_id, status, watch_id):
        started.set()
        await release.wait()
        return ToolResult((text("old job recovered"),))

    suite = ToolSuite(jobs=jobs, create_tools=lambda *_: [], render_recovered=render, find_job=lambda _: "old_job")
    bot = _Harness(engine, tmp_path, "avibe", [], session_id=bot_id, suite=suite)
    store = bot.agent.store
    request = bot.request("old input")
    bot.controller._native_start(request.context)
    await store.consume_input(bot_id, request.context.platform_specific["delivery_id"], UserMessage((text("old input"),)))
    call = ToolCallBlock(id="old_call", name="bash", arguments={})
    await store.append_response(bot_id, assistant("", calls=(call,)), final=False)
    _owner_settled(engine, request)
    controller = TurnController()
    controller.agent_service.agents["vibey"] = bot.agent
    manager = SessionTurnManager(controller, build_context=_context)
    manager._engine = engine

    if recovering:
        # Hold a real T2 pass just before the late result can be committed.
        monkeypatch.setattr(bot.agent, "_sweep_media", AsyncMock())
        recovery = asyncio.create_task(bot.agent.recover_runtime_state(bot_id))
        try:
            await asyncio.wait_for(started.wait(), 3)
            assert await manager.reset_bot_conversation(bot_id, notice="Conversation reset") == {
                "ok": False, "session_id": bot_id, "code": "session_reset_busy",
            }
            assert not bot.rows("notify")
        finally:
            release.set()
            assert await asyncio.wait_for(recovery, 3) == []
    release.set()
    assert (await manager.reset_bot_conversation(bot_id, notice="Conversation reset"))["ok"]
    rows = await bot.context_rows()
    assert [row.kind for row in rows] == ["input", "response", "tool_result", "compaction"]
    assert "old job recovered" in rows[-2].message.content[0].text
    assert context_view(rows).messages == ()


async def test_other_session_wire_bytes_do_not_change(engine, session, tmp_path):
    with engine.begin() as conn:
        _insert_session(conn, "ses_main", _SCOPES["avibe"])
    unchanged = _Harness(engine, tmp_path, "avibe", [[Done(assistant("stay"))]], session_id=session)
    await unchanged.agent.handle_message(unchanged.request("the ordinary context"))
    probe = Agent(session_id=session, models=FakeModelRouter(ScriptedProvider([])), tools=(), hooks=(),
                  store=unchanged.agent.store, jobs=FakeJobHost(), cwd=str(tmp_path), system="ordinary system")
    before = await probe.dry_tick(selected=SELECTION)
    reset = await unchanged.agent.store.reset_conversation("ses_main", notice="Conversation reset")
    assert reset["ok"]
    after = await probe.dry_tick(selected=SELECTION)
    assert before.wire is not None and after.wire is not None
    assert hashlib.sha256(before.wire.body).digest() == hashlib.sha256(after.wire.body).digest()


async def test_storage_refuses_an_ordinary_session_and_non_vibey_bot(engine, session, tmp_path):
    with engine.begin() as conn:
        _insert_session(conn, "ses_main", _SCOPES["avibe"])
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == "ses_main").values(agent_backend="codex"))
    harness = _Harness(engine, tmp_path, "avibe", [])
    for target, code in ((session, "session_reset_not_bot"), ("ses_main", "session_reset_unsupported_backend")):
        assert await harness.agent.store.reset_conversation(target, notice="Conversation reset") == {
            "ok": False, "code": code,
        }
        assert await harness.agent.store.load(target) == []


@pytest.mark.parametrize("overlap", [False, True])
async def test_reset_joins_stop_and_defers_fifo_while_preserving_definitions(engine, session, tmp_path, overlap):
    from pathlib import Path

    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
    harness = _Harness(engine, tmp_path, "avibe", [], session_id=bot_id)
    controller = TurnController()
    controller.agent_service.agents["vibey"] = harness.agent

    def build_context(session_id):
        context = _context(session_id)
        context.platform_specific["agent_session_target"]["agent_backend"] = "vibey"
        return context

    manager = SessionTurnManager(controller, build_context=build_context)
    manager._engine = engine
    starts = []

    async def start(_session_id, context, text, **kwargs):
        starts.append((text, bool(harness.rows("notify"))))

    manager._run = start
    old = await manager.deliver(DeliveryRequest(session_id=bot_id, priority="p3", content="running"))
    assert old.turn_id
    context = build_context(bot_id)
    context.platform_specific.update(turn_token=old.turn_id, agent_runtime_turn_token="runtime-id")
    manager._active_identity = lambda backend, sid, logical_id: (logical_id, "native-id") if logical_id == old.turn_id else None
    manager.on_native_start(context, backend="vibey", runtime_key="runtime", runtime_turn_id="runtime-id")

    # Keep database reads deterministic so the overlapping call reaches its
    # wait before the new submission and before we let the old Turn finish.
    async def read_now(operation):
        return operation()

    manager._run_off_loop = read_now

    definitions = SQLiteBackgroundTaskStore(Path(engine.url.database))
    stamp = "2026-12-02T00:00:00Z"
    common = {"session_id": bot_id, "created_at": stamp, "updated_at": stamp, "enabled": True}
    definitions.upsert_scheduled_task({**common, "id": "t-reset", "schedule_type": "cron", "cron": "0 0 * * *"})
    definitions.upsert_watch({**common, "id": "w-reset", "command": ["true"], "mode": "forever"})
    before = (definitions.get_scheduled_task("t-reset"), definitions.get_watch("w-reset"))
    assert all(before)

    stop_requested = asyncio.Event()
    allow_cleanup = asyncio.Event()

    async def stop(_context):
        stop_requested.set()
        return True

    controller.command_handler.handle_stop = AsyncMock(side_effect=stop)

    async def old_writer():
        await allow_cleanup.wait()
        assert await manager.terminalize_turn(old.turn_id, outcome="canceled")
        manager.in_flight.pop(bot_id)

    holder = asyncio.create_task(old_writer())
    manager.in_flight[bot_id] = Turn(task=holder, context=context, logical_turn_id=old.turn_id)
    reset = asyncio.create_task(manager.reset_bot_conversation(bot_id, notice="Conversation reset"))
    duplicate = None
    try:
        await asyncio.wait_for(stop_requested.wait(), 3)
        if overlap:
            duplicate = asyncio.create_task(manager.reset_bot_conversation(bot_id, notice="Conversation reset"))
            await asyncio.sleep(0)
            assert not duplicate.done()
        queue = await manager.deliver(DeliveryRequest(session_id=bot_id, priority="p3", content="queued first"))
        assert queue.state == "queued"
        assert not reset.done() and not harness.rows("notify")
        assert starts == [("running", False)]
        assert not await manager.drain_delivery_queue(bot_id)
        allow_cleanup.set()
        result = await asyncio.wait_for(reset, 3)
        duplicate_result = await asyncio.wait_for(duplicate, 3) if duplicate is not None else None
        with engine.connect() as conn:
            assert message_deliveries.get_turn(conn, old.turn_id)["terminal_outcome"] == "canceled"
            assert message_deliveries.get_delivery(conn, queue.delivery_id)["state"] == "claimed"
        if duplicate is not None:
            assert duplicate_result == result
        divider, = harness.rows("notify")
        assert result == {"ok": True, "session_id": bot_id, "message_id": divider["id"],
                          "reset_at": divider["created_at"]}
        assert starts == [("running", False), ("queued first", True)]
        assert (definitions.get_scheduled_task("t-reset"), definitions.get_watch("w-reset")) == before
    finally:
        allow_cleanup.set()
        await asyncio.gather(*(task for task in (holder, reset, duplicate) if task is not None), return_exceptions=True)
        definitions.close()


async def _stopped(manager, turn_id, session_id):
    settled = await manager._terminalize_durable_turn_async(
        turn_id, "canceled", settled_by="stopped", evidence_kind="terminal_result",
    )
    assert settled["changed"]
    manager.in_flight.pop(session_id)
    await SessionTurnManager._resume_post_terminal(manager, session_id)


@pytest.mark.parametrize(("stop_order", "message_kind"), [
    pytest.param("reset", "unknown", id="reset"),
    pytest.param("manual", "unknown", id="manual"),
    pytest.param("manual_overlaps_reset", "unknown", id="manual_overlaps_reset"),
    pytest.param("reset", "forwarded", id="reset-forwarded"),
])
async def test_unread_words_run_once_after_a_stop_and_a_reset(engine, session, tmp_path, stop_order, message_kind):
    """MESSAGE-DELIVERY-346: The words stand behind the Stop's line, or behind the reset's, once."""
    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
    held = asyncio.Event()

    async def unfinished(_request, _cancel):
        held.set()
        await asyncio.Future()  # The Reset must interrupt this request.
        yield Done(assistant("not committed"))

    # Reset replays unhandled steers, but it must not recast a forward as a
    # direct message that owes a reply. The old replay dropped its kind.
    forwarded = message_kind == "forwarded"
    scripts = [unfinished, [Done(assistant("<silent>context only</silent>" if forwarded else "answer after reset"))]]
    if forwarded:
        scripts.append([Done(assistant("unexpected retry"))])
    bot = _Harness(engine, tmp_path, "avibe", scripts, session_id=bot_id)
    old = bot.request("discard old work")
    old_turn_id = old.context.platform_specific["turn_token"]
    controller = TurnController()
    controller.agent_service.agents["vibey"] = bot.agent
    manager = SessionTurnManager(controller, build_context=_context)
    manager._engine = engine

    async def stop(_context):
        return await bot.agent.handle_stop(replace(old, message="stop"))

    controller.command_handler.handle_stop = AsyncMock(side_effect=stop)

    old_may_finish = asyncio.Event()
    reset_checked_stop = asyncio.Event()
    reset = None

    async def old_turn():
        await bot.agent.handle_message(old)
        if stop_order == "manual_overlaps_reset":
            await old_may_finish.wait()
        await _stopped(manager, old_turn_id, bot_id)

    async def start(_session_id, context, message, **kwargs):
        await bot.agent.handle_message(replace(old, context=context, message=message, user_message=message))

    manager._run = start
    running = asyncio.create_task(old_turn())
    manager.in_flight[bot_id] = Turn(task=running, context=old.context, logical_turn_id=old_turn_id)
    try:
        await asyncio.wait_for(held.wait(), 3)
        native, = bot.controller.started
        manager._active_identity = lambda backend, session_id, turn_id: (turn_id, native)
        steers = ("steer first", "steer second")
        for body in steers:
            delivery_id, attempt_id = bot.open_steer(body, old_turn_id, native, message_kind=message_kind)
            receipt = await bot.agent.steer_active_turn(
                SteerRequest(bot_id, old_turn_id, native, body, attempt_id=attempt_id),
                ActiveSteerTarget("runtime", old_turn_id, old.context, old, bot.agent),
            )
            assert receipt.outcome is SteerOutcome.ACCEPTED
            bot.accept_steer(delivery_id, attempt_id, old_turn_id)
        if stop_order != "reset":
            assert (await manager.cancel(bot_id, person_stop=True))["ok"]
        if stop_order == "manual":
            await asyncio.wait_for(running, 3)
            async with async_timeouts.timeout(3):
                while len(bot.provider.requests) == 1:
                    await asyncio.sleep(0.01)
            _wire, new_wire = map(_wire_bytes, bot.provider.requests)
            places = [new_wire.index(body) for body in (b"discard old work", b"Stopped by the person", *map(str.encode, steers))]
            assert places == sorted(places)
            # Once each: the copies stand for the rows that the stopped Turn took in.
            assert all(new_wire.count(body.encode()) == 1 for body in steers)
            return
        if stop_order == "manual_overlaps_reset":
            cancel = manager.cancel

            async def check_stop(*args, **kwargs):
                result = await cancel(*args, **kwargs)
                reset_checked_stop.set()
                return result

            manager.cancel = check_stop
        reset = asyncio.create_task(manager.reset_bot_conversation(bot_id, notice="Conversation reset"))
        if stop_order == "manual_overlaps_reset":
            await asyncio.wait_for(reset_checked_stop.wait(), 3)
            assert controller.command_handler.handle_stop.await_count == 1
            old_may_finish.set()
        assert (await asyncio.wait_for(reset, 4))["ok"]
        with engine.connect() as conn:
            rows = messages_service.list_session_messages(conn, session_id=bot_id, types=messages_service.TRANSCRIPT_TYPES)
        visible = [row["text"] for row in rows["messages"]]
        assert len(bot.provider.requests) == 2, visible
        old_wire, new_wire = map(_wire_bytes, bot.provider.requests)
        assert b"discard old work" not in new_wire
        assert new_wire.count(b"conversation reset by the user") == 1
        first, second = (body.encode() for body in steers)
        assert first not in old_wire and second not in old_wire
        assert new_wire.count(first) == new_wire.count(second) == 1
        assert new_wire.index(b"conversation reset by the user") < new_wire.index(first) < new_wire.index(second)
        expected = ["discard old work", *steers, "Conversation reset"]
        assert visible == expected
        if not forwarded:
            assert any(
                row.kind == "response" and "answer after reset" in repr(row.message.content)
                for row in await bot.context_rows()
            )
    finally:
        running.cancel()
        if reset is not None:
            reset.cancel()
        await asyncio.gather(*(task for task in (running, reset) if task is not None), return_exceptions=True)


@pytest.mark.parametrize("response", ["reply", "tool", "error", "aborted", "error_with_tool_start"])
async def test_busy_reset_retry_keeps_only_the_unread_steers_of_its_stop(engine, session, tmp_path, response):
    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
    bot = _Harness(engine, tmp_path, "avibe", [], session_id=bot_id)
    old = bot.request("old input")
    turn_id = old.context.platform_specific["turn_token"]
    bot.controller._native_start(old.context)
    native, = bot.controller.started
    store = bot.agent.store
    await store.consume_input(bot_id, old.context.platform_specific["delivery_id"], UserMessage((text("old input"),)))
    first_id, attempt = bot.open_steer("already handled", turn_id, native)
    bot.accept_steer(first_id, attempt, turn_id)
    await store.consume_input(bot_id, first_id, UserMessage((text("already handled"),)))
    calls = () if response == "reply" else (ToolCallBlock(id="old_call", name="read", arguments={}),)
    stop_reason = {"error": "error", "aborted": "aborted", "error_with_tool_start": "error"}.get(response)
    message = assistant("response", calls=calls, stop_reason=stop_reason)
    if response == "error_with_tool_start":
        # The malformed-call recovery path can execute a valid sibling despite stop_reason=error.
        row = await store._store.append_response(
            bot_id, message, final=False,
            metadata={PROJECTION_KEY: {"version": PROJECTION_VERSION, "backend": "vibey"}},
        )
        with engine.begin() as conn:
            assert tool_activity_service.record_display_facts(
                conn, session_id=bot_id, response_id=row.row_id, call_id="old_call",
                started_at=datetime.fromtimestamp(row.created_at).isoformat(),
            )
    else:
        await store.append_response(bot_id, message, final=not calls)
    second_id, attempt = bot.open_steer("unhandled steer", turn_id, native)
    bot.accept_steer(second_id, attempt, turn_id)  # Late receipt; T3 has not added it to context yet.

    controller = TurnController()
    controller.agent_service.agents["vibey"] = bot.agent
    manager = SessionTurnManager(controller, build_context=_context)
    manager._engine = engine
    # Keep queued copies unclaimed so a second idle reset can race them.
    manager._resume_post_terminal = AsyncMock()
    stop_requested = asyncio.Event()

    async def stop(_context):
        stop_requested.set()
        return True

    controller.command_handler.handle_stop = AsyncMock(side_effect=stop)

    async def old_writer():
        await stop_requested.wait()
        await _stopped(manager, turn_id, bot_id)

    writer = asyncio.create_task(old_writer())
    manager.in_flight[bot_id] = Turn(task=writer, context=old.context, logical_turn_id=turn_id)
    try:
        # Recovery owns the adapter writer during the cut, but Stop has already joined the Turn.
        async with bot.agent._held(bot_id, wait=False) as runtime:
            assert runtime is not None
            assert (await manager.reset_bot_conversation(bot_id, notice="Conversation reset"))["code"] == "session_reset_busy"
        assert writer.done() and not bot.rows("notify")
    finally:
        writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)

    for _ in range(2):
        assert (await manager.reset_bot_conversation(bot_id, notice="Conversation reset"))["ok"]
    with engine.connect() as conn:
        assert [row["text"] for row in message_deliveries.list_queued(conn, bot_id)] == ["unhandled steer"]
    rows = await bot.context_rows()
    assert any(row.row_id == second_id and row.kind == "input" for row in rows)
    assert context_view(rows).messages == ()


@pytest.mark.parametrize("activity", ["none", "answered", "queued", "unanswered", "failed_turn", "agent_event"])
async def test_reset_reuses_divider_only_without_new_activity(engine, session, tmp_path, activity):
    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
    bot = _Harness(engine, tmp_path, "avibe", [[Done(assistant("reply"))]] * 2, session_id=bot_id)
    controller = TurnController()
    controller.agent_service.agents["vibey"] = bot.agent
    manager = SessionTurnManager(controller, build_context=_context)
    manager._engine = engine
    manager._resume_post_terminal = AsyncMock()
    first = await manager.reset_bot_conversation(bot_id, notice="Conversation reset")
    assert first["ok"]
    if activity == "answered":
        request = bot.request("new question")
        await bot.agent.handle_message(request)
        _owner_settled(engine, request)
    elif activity == "queued":
        queued = await manager.deliver(DeliveryRequest(
            session_id=bot_id, priority="p3", content="still waiting", admission_only=True,
        ))
        assert queued.state == "queued"
    elif activity in {"unanswered", "failed_turn", "agent_event"}:
        with engine.begin() as conn:
            if activity == "unanswered":
                row = messages_service.append(
                    conn, scope_id=None, session_id=bot_id, platform="avibe", author="user", text="not admitted",
                )
                assert row["type"] == "user"
            elif activity == "failed_turn":
                delivery_id = message_deliveries.new_delivery_id()
                message_deliveries.insert_delivery(
                    conn, delivery_id=delivery_id, session_id=bot_id, priority="p3", state="retired", dispatch_text="failed",
                    snapshot=message_deliveries.message_snapshot(
                        session_id=bot_id, scope_id=None, platform="avibe", author="user", source="user",
                        message_type="user", text="failed", content={}, metadata={},
                    ),
                )
                turn_id = message_deliveries.new_turn_id()
                message_deliveries.insert_turn(
                    conn, turn_id=turn_id, session_id=bot_id, initial_delivery_id=delivery_id, state="active", backend="vibey",
                )
                assert message_deliveries.terminalize_turn(
                    conn, turn_id, outcome="failed", settled_by="test", evidence_kind="test",
                )["changed"]
            else:
                agent_events_service.append(
                    conn, scope_id=None, session_id=bot_id, platform="avibe", event_type="model_attempt",
                    content={}, source="agent",
                )
    second = await manager.reset_bot_conversation(bot_id, notice="Conversation reset")
    assert second["ok"]
    dividers = bot.rows("notify")
    if activity == "none":
        assert second == first
        assert [row["id"] for row in dividers] == [first["message_id"]]
        assert [row.kind for row in await bot.context_rows()] == ["compaction"]
        assert not bot.provider.requests
    else:
        assert second["message_id"] != first["message_id"]
        assert [row["id"] for row in dividers] == [first["message_id"], second["message_id"]]
    if activity in {"none", "answered"}:
        await bot.agent.handle_message(bot.request("after second reset"))
        if activity == "none":
            await bot.agent.handle_message(bot.request("following input"))
            post_reset, following = map(_wire_bytes, bot.provider.requests)
            assert following.count(b"conversation reset by the user") == 0
        else:
            post_reset = _wire_bytes(bot.provider.requests[-1])
            assert b"new question" not in post_reset
        assert post_reset.count(b"conversation reset by the user") == 1


async def test_overlapping_resets_both_return_same_divider(engine, session, tmp_path, monkeypatch):
    from core.inbox_events import bus

    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
    bot = _Harness(engine, tmp_path, "avibe", [], session_id=bot_id)
    controller = TurnController()
    controller.agent_service.agents["vibey"] = bot.agent
    manager = SessionTurnManager(controller, build_context=_context)
    manager._engine = engine
    events = []
    monkeypatch.setattr(bus, "publish", lambda name, payload: events.append((name, payload)))
    entered, release = asyncio.Event(), asyncio.Event()
    real_cut = bot.agent.store.reset_conversation

    async def hold_first_cut(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await real_cut(*args, **kwargs)

    monkeypatch.setattr(bot.agent.store, "reset_conversation", hold_first_cut)

    async def reset():
        return await manager.reset_bot_conversation(bot_id, notice="Conversation reset")

    first = asyncio.create_task(reset())
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        second = asyncio.create_task(reset())
        await asyncio.sleep(0)  # The second request arrives while the first is inside the adapter writer.
        release.set()
        first_result, second_result = await asyncio.wait_for(asyncio.gather(first, second), 4)
        assert first_result["ok"] and second_result == first_result
        divider, = bot.rows("notify")
        assert divider["id"] == first_result["message_id"]
        assert [payload["id"] for name, payload in events if name == "message.new"] == [divider["id"]]
    finally:
        release.set()
        await asyncio.gather(*(task for task in (first, second) if task is not None), return_exceptions=True)


@pytest.mark.parametrize(("language", "expected"), [("en", "Conversation reset"), ("zh", "已重置对话")])
async def test_internal_reset_writes_localized_divider(engine, session, tmp_path, monkeypatch, language, expected):
    from core import inbox_events, internal_server
    from vibe.i18n import t

    from storage import seen_messages

    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
        # The eyes of a message that a crash left open: nobody is at it any more.
        seen_messages._hold(conn, bot_id, bot_id, {"message_id": "msg_left", "at": "2026-12-30T06:00:00.000000Z", "read": True}, "2026-12-30T06:00:00.000000Z")
    bot = _Harness(engine, tmp_path, "avibe", [], session_id=bot_id)
    controller = TurnController()
    controller.agent_service.agents["vibey"] = bot.agent
    controller.session_turns = SessionTurnManager(controller)
    controller.session_turns._engine = engine
    # create_app marks the process as the controller; restore the previous flag after this test.
    monkeypatch.setattr(inbox_events, "_CONTROLLER_PROCESS", False)
    app = internal_server.create_app(controller)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post(f"/internal/bots/reset-conversation/{bot_id}", params={"language": language})
        repeat = await client.post(f"/internal/bots/reset-conversation/{bot_id}", params={"language": language})
    assert response.status_code == repeat.status_code == 200, (response.text, repeat.text)
    assert response.json() == repeat.json()
    divider, = bot.rows("notify")
    assert divider["id"] == response.json()["message_id"]
    assert divider["content_text"] == t("error.conversationReset.divider", language) == expected
    with engine.connect() as conn:
        assert seen_messages._held(conn, bot_id)["over"]


@pytest.mark.parametrize("same_session", [True, False], ids=["own-turn", "other-session"])
async def test_cli_reset_protects_only_the_callers_active_turn(engine, session, tmp_path, same_session):
    from core.caller_context import CallerContext
    from core.handlers.cli_requests import handle_control_request
    from tests.test_cli_mutation_control_requests import _request

    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
    bot = _Harness(engine, tmp_path, "avibe", [], session_id=bot_id)
    current = bot.request("running")
    turn_id = current.context.platform_specific["turn_token"]
    bot.controller._native_start(current.context)
    controller = TurnController()
    controller.agent_service.agents["vibey"] = bot.agent
    turns = SessionTurnManager(controller, build_context=_context)
    controller.session_turns = turns
    turns._engine = engine
    stopped = asyncio.Event()

    async def stop(_context):
        stopped.set()
        return True

    controller.command_handler.handle_stop = AsyncMock(side_effect=stop)

    async def writer():
        await stopped.wait()
        assert await turns.terminalize_turn(turn_id, outcome="canceled")
        turns.in_flight.pop(bot_id)

    request = _request(
        "session.reset", ["session", "reset", "--session-id", bot_id, "--yes"],
        env=CallerContext(session_id=bot_id if same_session else session).to_env(),
    )
    running = asyncio.create_task(writer())
    turns.in_flight[bot_id] = Turn(task=running, context=current.context, logical_turn_id=turn_id)
    try:
        reply = await asyncio.wait_for(handle_control_request(controller, request.to_payload()), 5)
        payload = reply["payload"]
        with engine.connect() as conn:
            active = message_deliveries.active_turn(conn, bot_id)
        if same_session:
            assert reply["exit_code"] == 1 and payload["code"] == "session_reset_own_turn"
            assert "another Session" in payload["hint"] and "Web" in payload["hint"]
            assert "explicit confirmation in this conversation" in payload["hint"]
            assert active and active["id"] == turn_id and not running.done()
            controller.command_handler.handle_stop.assert_not_awaited()
            assert not bot.rows("notify")
        else:
            assert reply["exit_code"] == 0 and payload["ok"]
            assert active is None and running.done()
            controller.command_handler.handle_stop.assert_awaited_once()
            divider, = bot.rows("notify")
            assert divider["id"] == payload["message_id"]
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        controller.cli_control_stores.close()


async def test_cli_reset_recovers_a_repeatedly_rejected_bot(engine, session, tmp_path, monkeypatch, capsys):
    from core import inbox_events, internal_server
    from core.caller_context import CallerContext
    from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance, _snapshot
    from vibe import cli, internal_client

    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])

    async def reject_old_context(request, _cancel):
        assert b"old context marker" in _wire_bytes(request)
        yield ProviderError("invalid_request", "Upstream error: 400", False, status=400)

    async def accept_fresh_context(request, _cancel):
        assert b"old context marker" not in _wire_bytes(request)
        yield Done(assistant("recovered reply"))

    bot = _Harness(engine, tmp_path, "avibe", [
        [Done(assistant("old reply"))], reject_old_context, reject_old_context, accept_fresh_context,
    ], session_id=bot_id)
    await bot.agent.handle_message(bot.request("old context marker"))
    for index in range(2):
        failed = bot.request(f"failed input {index}")
        await bot.agent.handle_message(failed)
        _owner_settled(engine, failed)
    assert len(bot.provider.requests) == 3
    assert len(bot.rows("notify")) == 2
    history = [*bot.rows("user"), *bot.rows("assistant")]
    assert any(
        row.kind == "response" and "old reply" in repr(row.message.content)
        for row in await bot.context_rows()
    )

    controller = TurnController()
    controller.agent_service.agents["vibey"] = bot.agent
    controller.session_turns = SessionTurnManager(controller)
    controller.session_turns._engine = engine
    monkeypatch.setattr(inbox_events, "_CONTROLLER_PROCESS", False)
    app = internal_server.create_app(controller)
    loop = asyncio.get_running_loop()
    _pair_instance()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        async def submit(payload):
            response = await client.post("/internal/control", json=payload)
            assert response.status_code == 200
            return response.json()

        def transport(payload, **_kwargs):
            return asyncio.run_coroutine_threadsafe(submit(payload), loop).result(timeout=30)

        monkeypatch.setattr(internal_client, "control_request_sync", transport)
        argv = ["session", "reset", "--session-id", bot_id]
        assert await asyncio.to_thread(cli.cmd_session_reset, cli.build_parser().parse_args(argv)) == 1
        assert json.loads(capsys.readouterr().err)["code"] == "confirmation_required"
        args = cli.build_parser().parse_args([*argv, "--yes"])
        # A Viewer claiming to be the Bot has no more rights for it.
        for key, value in CallerContext(
            session_id=bot_id, is_remote=True, resource_user_context=_snapshot("viewer"),
        ).to_env().items():
            monkeypatch.setenv(key, value)
        assert await asyncio.to_thread(cli.cmd_session_reset, args) == 1
        denied = json.loads(capsys.readouterr().err)
        assert denied["details"]["minimum_role"] == "member"
        assert [*bot.rows("user"), *bot.rows("assistant")] == history
        for key, value in CallerContext(
            session_id=bot_id, is_remote=True, resource_user_context=_snapshot("member"),
        ).to_env().items():
            monkeypatch.setenv(key, value)
        controller.config.language = "zh"
        non_bot_args = cli.build_parser().parse_args(["session", "reset", "--session-id", session, "--yes"])
        assert await asyncio.to_thread(cli.cmd_session_reset, non_bot_args) == 1
        non_bot = json.loads(capsys.readouterr().err)
        from vibe.i18n import t

        assert non_bot["code"] == "session_reset_not_bot"
        assert non_bot["error"] == t("error.conversationReset.session_reset_not_bot", "en")
        assert await asyncio.to_thread(cli.cmd_session_reset, args) == 0
        receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] and receipt["session_id"] == bot_id
    assert [*bot.rows("user"), *bot.rows("assistant")] == history
    assert any(row["id"] == receipt["message_id"] and row["content_text"] == "已重置对话"
               for row in bot.rows("notify"))
    assert context_view(await bot.context_rows()).messages == ()
    await bot.agent.handle_message(bot.request("new input"))
    assert any(
        row.kind == "response" and "recovered reply" in repr(row.message.content)
        for row in await bot.context_rows()
    )
    with engine.connect() as conn:
        readable = messages_service.list_session_messages(conn, session_id=bot_id)["messages"]
    assert {row["id"] for row in bot.rows("user") if row["content_text"] != "new input"} <= {row["id"] for row in readable}
    controller.cli_control_stores.close()


@pytest.fixture
def reset_web_app(monkeypatch, tmp_path):
    from core.vibe_agents import VibeAgentStore
    from storage.importer import ensure_sqlite_state
    from vibe.ui_server import app

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
    finally:
        store.close()
    assert app.test_client().get("/api/bots").status_code == 200  # Ensure the Bot's permanent Session exists.
    return app


def test_web_reset_permissions_and_csrf(monkeypatch, tmp_path, reset_web_app):
    from vibe import internal_client, remote_access
    from vibe.authorization import http_authorization_policy

    app = reset_web_app
    local = app.test_client()
    reset = AsyncMock(return_value={"status_code": 200, "body": {"ok": True}})
    monkeypatch.setattr(internal_client, "reset_bot_conversation", reset)
    path = "/api/sessions/ses_main/reset"
    assert http_authorization_policy("POST", path) == http_authorization_policy("POST", "/api/sessions/ses_main/messages")
    assert OPERATIONS["session.reset"] == ("session", "reset")
    assert local.post(path, json={}).status_code == 403
    assert local.post(path, json={}, headers=csrf_headers(local)).status_code == 200
    assert reset.await_count == 1

    config = save_config(tmp_path)
    url = "https://alex.avibe.bot"
    guest = app.test_client()
    for caller in ({}, {"source": "harness", "caller_session_id": "ses_main"}, {"source": "agent"}):
        response = guest.post(path, json=caller, headers=csrf_headers(guest, base_url=url),
                              base_url=url, environ_base=remote_peer())
        assert response.status_code == 401
    for role, code in (("viewer", 403), ("member", 200), ("owner", 200)):
        remote = app.test_client()
        remote.set_cookie(remote_access.SESSION_COOKIE_NAME, remote_session_cookie(
            config, f"{role}@example.com", f"{role}-1", role=role,
            access_source="owner" if role == "owner" else "email",
        ), domain="alex.avibe.bot")
        response = remote.post(path, json={}, headers=csrf_headers(remote, base_url=url),
                               base_url=url, environ_base=remote_peer())
        assert response.status_code == code, response.get_json()
    assert reset.await_count == 3


@pytest.mark.parametrize("language", ["en", "zh"])
def test_web_reset_errors_use_localized_catalog_text(monkeypatch, reset_web_app, language):
    from tests.test_i18n_backend_keys import _bundle
    from vibe import internal_client
    from vibe.i18n import t

    catalog = _bundle(language)
    client = reset_web_app.test_client()
    headers = {**csrf_headers(client), "Accept-Language": language}
    for code, status in (
        ("session_reset_not_bot", 409),
        ("session_reset_unsupported_backend", 409),
        ("session_reset_busy", 409),
        ("session_reset_point_busy", 409),
        ("session_reset_stop_failed", 409),
        ("session_reset_unavailable", 503),
    ):
        reset = AsyncMock(return_value={"status_code": status, "body": {"ok": False, "code": code}})
        monkeypatch.setattr(internal_client, "reset_bot_conversation", reset)
        response = client.post("/api/sessions/ses_main/reset", json={}, headers=headers)
        assert response.status_code == status
        reset.assert_awaited_once_with("ses_main", language=language)
        key = f"error.conversationReset.{code}"
        assert response.get_json()["message"] == t(key, language) == catalog[key] != key


async def test_malformed_call_recovery_persists_tool_start_before_execution_for_reset_steer_guard(
    engine, session, tmp_path,
):
    """P1 regression for #5656: malformed-call recovery (``stop_reason='error'``) MUST
    persist ``started_at`` strictly BEFORE a valid sibling tool executes so a crash or
    Stop+Reset before ``tool_result`` commits never replays an already-handled steer."""
    from sqlalchemy import select

    from core.agent_core.ai.provider import MalformedToolCall
    from core.agent_core.messages import AssistantMessage, Usage
    from storage.models import messages
    from tests.agent_core.fakes import ORIGIN, FakeTool

    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])

    pre_call = ToolCallBlock(id="call_pre", name="pre_step", arguments={})
    valid = ToolCallBlock(id="call_valid", name="valid_sibling", arguments={"value": "ok"})
    malformed = ToolCallBlock(id="call_bad", name="valid_sibling", arguments={})
    partial = AssistantMessage(
        (text("before"), valid, malformed), ORIGIN, "error", usage=Usage(input_tokens=17, output_tokens=23),
    )
    failure = ProviderError(
        "invalid_request",
        "malformed tool arguments: expected a JSON object",
        False,
        partial=partial,
        continuable=True,
        malformed_tool_calls=(MalformedToolCall(id=malformed.id, name=malformed.name),),
    )

    pre_entered = asyncio.Event()
    pre_release = asyncio.Event()
    sibling_entered = asyncio.Event()
    sibling_release = asyncio.Event()
    started_at_seen_inside_tool: list[str | None] = []

    async def run_pre(_args, _ctx):
        pre_entered.set()
        await pre_release.wait()
        return ToolResult((text("pre ok"),))

    async def run_sibling(_args, _ctx):
        # Strictly BEFORE the tool performs any side effect or returns a result,
        # started_at MUST already be durable in SQLite on the stop_reason='error' response.
        with engine.connect() as conn:
            error_rows = conn.execute(
                select(messages.c.metadata_json, messages.c.content_json)
                .where(messages.c.session_id == bot_id, messages.c.context_seq.is_not(None))
                .order_by(messages.c.context_seq.desc())
            ).mappings().all()
            found_started = None
            for r in error_rows:
                meta = json.loads(r["metadata_json"] or "{}")
                cap = meta.get(PROJECTION_KEY) if isinstance(meta, dict) else None
                calls = cap.get("calls") if isinstance(cap, dict) else None
                if isinstance(calls, dict) and valid.id in calls:
                    found_started = calls[valid.id].get("started_at")
                    break
            started_at_seen_inside_tool.append(found_started)
        sibling_entered.set()
        await sibling_release.wait()
        return ToolResult((text("sibling ok"),))

    bot = _Harness(
        engine,
        tmp_path,
        "avibe",
        [[Done(assistant("", calls=(pre_call,)))], [failure], [Done(assistant("recovered"))]],
        tools=[FakeTool("pre_step", execute=run_pre), FakeTool("valid_sibling", execute=run_sibling)],
        session_id=bot_id,
    )
    old = bot.request("old input")
    turn_id = old.context.platform_specific["turn_token"]
    turn_task = asyncio.create_task(bot.agent.handle_message(old))
    try:
        await asyncio.wait_for(pre_entered.wait(), timeout=5)
        native, = bot.controller.started
        # Steer arrived BEFORE the malformed-recovery response and will be consumed
        # right after pre_step finishes (before Stream 2 returns stop_reason='error').
        handled_id, handled_attempt = bot.open_steer("already handled", turn_id, native)
        receipt = await bot.agent.steer_active_turn(
            SteerRequest(bot_id, turn_id, native, "already handled", attempt_id=handled_attempt),
            ActiveSteerTarget("runtime", turn_id, old.context, old, bot.agent),
        )
        assert receipt.outcome is SteerOutcome.ACCEPTED
        bot.accept_steer(handled_id, handled_attempt, turn_id)
        pre_release.set()

        await asyncio.wait_for(sibling_entered.wait(), timeout=5)

        # 1. started_at must already be durable inside tool.execute before any side effect.
        assert started_at_seen_inside_tool and started_at_seen_inside_tool[0], (
            "valid sibling in stop_reason='error' recovery ran without durable started_at"
        )

        # 2. Simulate crash / hard-stop before tool_result commits + a later unhandled steer
        #    consumed after the error response; the Stop must NOT put back the
        #    already-handled steer, while still putting back the later unhandled steer.
        unhandled_id, unhandled_attempt = bot.open_steer("unhandled steer", turn_id, native)
        bot.accept_steer(unhandled_id, unhandled_attempt, turn_id)
        await bot.agent.store.consume_input(bot_id, unhandled_id, UserMessage((text("unhandled steer"),)))

        with engine.begin() as conn:
            message_deliveries.terminalize_turn(
                conn, turn_id, outcome="canceled", settled_by="stopped", evidence_kind="test",
            )
            replayed = [row["text"] for row in message_deliveries.list_queued(conn, bot_id)]
        assert replayed == ["unhandled steer"]
    finally:
        pre_release.set()
        sibling_release.set()
        turn_task.cancel()
        await asyncio.gather(turn_task, return_exceptions=True)


async def test_error_partial_narration_and_record_tool_started_preserve_reset_steer_guard(
    engine, session, tmp_path, monkeypatch,
):
    """P1+P2 regression for #5656/#5658: narration on a malformed-call recovery
    (``stop_reason='error'``) partial response must hold SQLite's write lock across
    ``_write_committed_row`` so it cannot clobber ``record_tool_started``'s durable
    ``started_at`` and cause ``reset_bot_conversation`` to replay an already-handled steer."""
    import threading
    from sqlalchemy import event

    from core.agent_core.agent.events import ToolStarted
    from core.agent_core.ai.provider import MalformedToolCall
    from tests.agent_core.fakes import FakeTool

    bot_id = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, bot_id, _SCOPES["avibe"])
    monkeypatch.setattr("core.message_mirror.get_cached_sqlite_engine", lambda *a, **kw: engine)

    began, go, ran, mirrored = (asyncio.Event() for _ in range(4))
    narration_read = asyncio.Event()
    sibling_running = threading.Event()
    loop = asyncio.get_running_loop()
    observed: list[tuple[str, bool]] = []

    def interleave(conn, _cursor, statement, _parameters, _context, _many):
        sql = " ".join(statement.upper().split())
        if not observed and sql.startswith("UPDATE MESSAGES SET") and "CONTENT_JSON" in sql and "METADATA_JSON" in sql:
            # Narration just read its copy of the error response. A writer reservation
            # serializes this update with record_tool_started and closes the race.
            in_tx = bool(conn.connection.driver_connection.in_transaction)
            observed.append(("narration_holds_transaction", in_tx))
            loop.call_soon_threadsafe(narration_read.set)
            if not in_tx:
                observed.append(("sibling_started_before_narration_update", sibling_running.wait(4)))

    event.listen(engine, "before_cursor_execute", interleave)

    async def action(_arguments, ctx):
        if ctx.tool_call_id == "initial":
            began.set()
            await go.wait()
            return ToolResult((text("ok"),))
        assert ctx.tool_call_id == "valid"
        sibling_running.set()
        ran.set()
        await asyncio.Future()

    initial = ToolCallBlock("initial", "echo", {})
    valid = ToolCallBlock("valid", "echo", {"id": "1"})
    invalid = ToolCallBlock("invalid", "echo", {})
    err = ProviderError(
        "invalid_request",
        "malformed tool arguments",
        False,
        partial=assistant("Looking now.", calls=(valid, invalid), stop_reason="error"),
        continuable=True,
        malformed_tool_calls=(MalformedToolCall(id="invalid", name="echo"),),
    )
    fake = FakeTool("echo", execute=action)
    bot = _Harness(
        engine,
        tmp_path,
        "avibe",
        [[Done(assistant("", calls=(initial,)))], [err], [Done(assistant("post reset"))]],
        tools=[fake],
        session_id=bot_id,
    )
    record = bot.agent.store.record_tool_started

    async def schedule(*args, **kwargs):
        await asyncio.wait_for(narration_read.wait(), 4)
        return await record(*args, **kwargs)

    monkeypatch.setattr(bot.agent.store, "record_tool_started", schedule)

    req = bot.request("old input")
    tid = req.context.platform_specific["turn_token"]
    controller = TurnController()
    controller.agent_service.agents["vibey"] = bot.agent
    manager = SessionTurnManager(controller, build_context=_context)
    manager._engine = engine
    manager._resume_post_terminal = AsyncMock()

    async def stop(_context):
        return await bot.agent.handle_stop(replace(req, message="stop"))

    controller.command_handler.handle_stop = AsyncMock(side_effect=stop)
    original = bot.agent._on_event

    async def observe_event(run, ev):
        await original(run, ev)
        if isinstance(ev, ToolStarted) and ev.tool_call_id == "valid":
            mirrored.set()

    monkeypatch.setattr(bot.agent, "_on_event", observe_event)

    async def run():
        await bot.agent.handle_message(req)
        assert await manager.terminalize_turn(tid, outcome="canceled")
        manager.in_flight.pop(bot_id)

    task = asyncio.create_task(run())
    manager.in_flight[bot_id] = Turn(task=task, context=req.context, logical_turn_id=tid)
    try:
        await asyncio.wait_for(began.wait(), 6)
        native, = bot.controller.started
        manager._active_identity = lambda *args: (tid, native)
        body = "already handled"
        did, aid = bot.open_steer(body, tid, native)
        receipt = await bot.agent.steer_active_turn(
            SteerRequest(bot_id, tid, native, body, attempt_id=aid),
            ActiveSteerTarget("runtime", tid, req.context, req, bot.agent),
        )
        assert receipt.outcome is SteerOutcome.ACCEPTED
        bot.accept_steer(did, aid, tid)
        go.set()
        await asyncio.wait_for(asyncio.gather(ran.wait(), mirrored.wait()), 6)
        assert body in repr(bot.provider.requests[1].messages)
        result = await asyncio.wait_for(manager.reset_bot_conversation(bot_id, notice="Conversation reset"), 8)
        await task
        assert result["ok"], result
        with engine.connect() as conn:
            queued = [(r["id"], r["text"]) for r in message_deliveries.list_queued(conn, bot_id)]
            assert not queued
        assert ("narration_holds_transaction", True) in observed, observed
    finally:
        event.remove(engine, "before_cursor_execute", interleave)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("fault", [False, True])
async def test_a_reset_ends_what_it_had_in_hand_and_what_it_waited_for(engine, session, tmp_path, monkeypatch, fault):
    """Whoever waits for it is told. Its own notes would come back to somebody who does not know what they mean."""
    from datetime import timezone

    from core.agent_input import harness_source
    from storage import matters

    now, other = datetime.now(timezone.utc), "sesk8m4q2p7x"
    with engine.begin() as conn:
        for sid in ("ses_main", other):
            _insert_session(conn, sid, _SCOPES["avibe"])
        matters.hold(conn, "ses_main", "none", {"rc36": "signing"}, now)
        matters.hold(conn, other, "none", {"cards": "at it"}, now)
        matters.wait(conn, other, "cards", {"after": "main/rc36", "message": "push it"}, now)
        matters.wait(conn, "ses_main", "review", {"after": f"{other}/cards", "message": "read them"}, now)
        conn.exec_driver_sql("INSERT INTO session_who_lines (session_id, line, set_at) VALUES ('ses_main', 'rc36: signing', 'n')")

    def broken(*_, **__):
        raise RuntimeError("a fault of ours")

    if fault:
        monkeypatch.setattr(matters, "session_ended", broken)
    bot = _Harness(engine, tmp_path, "avibe", [], session_id="ses_main")
    result = await bot.agent.reset_conversation("ses_main", notice="Conversation reset")
    assert result["ok"] and result["changed"]  # Whatever is wrong in here, he gets his reset.
    with engine.connect() as conn:
        news = [(row[0], json.loads(row[1])) for row in conn.exec_driver_sql("SELECT session_id, facts_json FROM matter_news")]
        held, waits = matters.in_hand(conn, "ses_main"), matters.waits(conn, "ses_main")
        line = conn.exec_driver_sql("SELECT count(*) FROM session_who_lines").scalar()
    if fault:
        assert not news and held and waits and line
        return
    [(told, facts)] = news
    assert told == other and facts["next"]["message"] == "push it" and not held and not waits and not line
    assert harness_source({"task_trigger_kind": "agent_run", "source_kind": "callback", "source_actor": "matter", "matter": {**facts, "of": "main"}}) == (
        '"rc36" of main has ended: its memory was reset; ask it again if you still need this')


@pytest.mark.parametrize("damage", ["inline", "blob_missing", "blob_broken", "version_inline", "wrong_call", "whole"])
async def test_reset_past_a_damaged_blob(engine, session, tmp_path, damage, monkeypatch):
    """A compacted tool_result whose blob is damaged later stays one unreadable row so reset can cut past it."""
    from storage import payload_blobs
    from storage.agent_transcript import TranscriptError

    monkeypatch.setattr(payload_blobs, "MIN_SAVINGS_BYTES", -(10**12))
    sid = "ses_main"
    with engine.begin() as conn:
        _insert_session(conn, sid, _SCOPES["avibe"])
    call = ToolCallBlock("reused", "read", {})
    bot = _Harness(
        engine,
        tmp_path,
        "avibe",
        [
            [Done(assistant("old step", calls=(call,)))],
            [Done(assistant("old answer"))],
            [Done(assistant("new step", calls=(call,)))],
            [Done(assistant("new answer"))],
        ],
        session_id=sid,
    )
    first = bot.request("old question")
    await bot.agent.handle_message(first)
    with engine.begin() as conn:
        assert message_deliveries.terminalize_turn(
            conn, _turn(first.context), outcome="completed", settled_by="adapter", evidence_kind="test"
        )["changed"]
        if damage.startswith("version"):
            conn.exec_driver_sql(
                "UPDATE agent_events SET content_json=json_set(content_json,'$.version',999) "
                "WHERE session_id=? AND context_seq=3",
                (sid,),
            )
        if damage in ("blob_missing", "blob_broken", "wrong_call", "whole"):
            raw = conn.exec_driver_sql(
                "SELECT content_json FROM agent_events WHERE session_id=? AND context_seq=3",
                (sid,),
            ).scalar_one()
            done = payload_blobs.compact_tool_result(conn, raw, created_at="2026-01-01T00:00:00Z")
            assert done is not None
            conn.exec_driver_sql(
                "UPDATE agent_events SET content_json=? WHERE session_id=? AND context_seq=3",
                (done[0], sid),
            )
        if damage == "inline":
            conn.exec_driver_sql(
                "UPDATE agent_events SET content_json='{' WHERE session_id=? AND context_seq=3",
                (sid,),
            )
        if damage == "blob_missing":
            assert conn.exec_driver_sql("DELETE FROM payload_blobs").rowcount == 1
        if damage == "wrong_call":
            # Skeleton names another call_id: reset must veto.
            conn.exec_driver_sql("DELETE FROM payload_blobs")
            conn.exec_driver_sql(
                "UPDATE agent_events SET content_json=json_set(content_json,'$.message.tool_call_id','other') "
                "WHERE session_id=? AND context_seq=3",
                (sid,),
            )
        if damage == "blob_broken":
            conn.exec_driver_sql("UPDATE payload_blobs SET data=x'00'")
    bot.new_agent()
    if damage == "whole":
        await bot.agent.store.load_for_run(sid)
    else:
        with pytest.raises(TranscriptError) as caught:
            await bot.agent.store.load_for_run(sid)
        assert caught.value.model_row is not None
    out = await bot.agent.reset_conversation(sid, notice="reset")
    if damage == "wrong_call":
        assert out == {"ok": False, "code": "session_reset_busy"}
        return
    assert out.get("ok"), out
    engine.dispose()
    bot.new_agent()
    await bot.agent.handle_message(bot.request("new question"))
    assert not bot.controller.terminals[-1]["is_error"]
    assert b"old question" not in _wire_bytes(bot.provider.requests[-1])
