"""An existing silent reset remains the model's boundary across failed-input carry."""
import asyncio

import pytest

from core.agent_core.harness.context import compaction_payload
from core.agent_core.harness.projection import context_view
from storage.agent_transcript import SQLiteTranscriptStore
from core.agent_core.agent.loop import Agent
from tests.agent_core.fakes import FakeJobHost, FakeModelRouter, ScriptedProvider, SELECTION
from tests.test_agent_transcript import _assistant, _row, _user
from tests.test_session_delivery_fsm import _activate, _fsm_schema_template, managers  # noqa: F401
from tests.test_turn_input_handoff import _end, _merge


@pytest.mark.parametrize('carry_first', [True, False])
def test_carry_cannot_remove_an_existing_reset(managers, carry_first):
    manager, _, engine, _, _ = managers
    sid = 'ses_fsm'
    store = SQLiteTranscriptStore(engine)
    run = asyncio.run
    failed, _ = run(_activate(manager, text='fixture'))
    mid = _merge(manager, 'pending report')
    run(store.consume_input(sid, mid, _user('pending report')))
    sentinel = run(store.append_response(sid, _assistant('old reply'), final=True))

    def settle():
        with engine.begin() as conn:
            _end(conn, failed, kind='server')
        assert run(store.load_for_preview(sid)).carry_projection

    if carry_first:
        settle()
    view = context_view(run(store.load_for_preview(sid)).entries)
    reset = run(store.append_payload(sid, 'compaction', compaction_payload(
        view, len(view.units), mode='dropped', reason='overflow', checkpoint='', state=(), earlier_record=None,
        tokens_before=0, threshold=0, window=0, summarizer=None, usage=None, reset_seq=sentinel.context_seq + 1,
    )))
    assert 'carry_projection' not in reset.payload
    if not carry_first:
        run(store.load_for_run(sid))  # Warm the capsule before a new carry edge changes the prefix.
        settle()
    for runtime in (run(store.load_for_preview(sid, context_seq=reset.context_seq)),
                    run(store.load_for_preview(sid)), run(store.load_for_run(sid))):
        projected = context_view(runtime.entries)
        assert projected.messages == ()
        assert projected.reset == reset
        assert [row.context_seq for row in runtime.entries] == sorted(row.context_seq for row in runtime.entries)
        assert not any(row.context_seq < reset.context_seq for row in runtime.entries)

    # The indexed seek must select the cut, not scan lifetime history and get the
    # right messages only by accident on the full-read fallback.
    from storage.agent_runtime_transcript import _checkpoint
    from storage.carry_projection import read_projection

    with engine.connect() as conn:
        chain = [(sid, None)]
        assert _checkpoint(conn, chain, projection=read_projection(conn, chain))['id'] == reset.row_id

    probe = Agent(session_id=sid, models=FakeModelRouter(ScriptedProvider([])), tools=(), hooks=(),
                  store=store, jobs=FakeJobHost(), cwd='/tmp', system='fixture')
    for i in range(2):
        body = f'probe {i}'
        with engine.begin() as conn:
            mid = _row(conn, sid, None, body)
        run(store.consume_input(sid, mid, _user(body)))
        preview = run(probe.dry_tick(selected=SELECTION))
        assert preview.wire is not None
        assert b'old reply' not in preview.wire.body
        assert len(preview.request.messages) == 2 * i + 1
        run(store.append_response(sid, _assistant('ack'), final=True))

    runtime = run(store.load_for_run(sid))
    view = context_view(runtime.entries)
    assert all(unit.seq > reset.context_seq for unit in view.units)
    payload = compaction_payload(view, 2, mode='normal', reason='threshold', checkpoint='fixture summary',
                                state=(), earlier_record=None, tokens_before=0, threshold=0, window=1024,
                                summarizer=None, usage=None)
    assert payload['previous_compaction_id'] == reset.row_id
    successor = run(store.append_payload(sid, 'compaction', {**payload, 'carry_projection': runtime.carry_projection}))
    for loader in (store.load_for_preview, store.load_for_run):
        after = context_view(run(loader(sid)).entries)
        assert after.compaction.row_id == successor.row_id
        assert [unit.seq for unit in after.units] == [unit.seq for unit in view.units[2:]]
        assert b'old reply' not in run(probe.dry_tick(selected=SELECTION)).wire.body
