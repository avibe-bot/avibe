"""An existing silent reset remains the model's boundary across failed-input carry."""
import asyncio

import pytest

from core.agent_core.harness.context import compaction_payload
from core.agent_core.harness.projection import context_view
from storage.agent_transcript import SQLiteTranscriptStore
from tests.test_agent_transcript import _assistant, _user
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
