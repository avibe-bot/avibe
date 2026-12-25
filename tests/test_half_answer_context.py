"""After a break the model has the half its person was shown, and one line on how the Turn ended."""

import json

import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.ai.transform import transform_messages
from core.agent_core.messages import AssistantMessage, ToolCallBlock, text
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store, person_stop
from storage.agent_activity_service import list_turn_groups
from storage.models import message_deliveries, messages, session_turns
from tests.agent_core.fakes import assistant
from tests.test_half_answer_in_chat import LONG, _cut, _shown
from tests.test_person_stop import _stop
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, managers  # noqa: F401
from tests.test_vibey_agent import (  # noqa: F401
    ORIGIN, SESSION, _Harness, _turn, continuation_policy, engine, published, session, speech_partner,
)


def _end(conn, turn_id, outcome="failed", **evidence):
    """The end the Turn owner writes, with what the failure itself recorded."""
    notice = conn.scalar(select(messages.c.metadata_json).where(messages.c.type == "notify").order_by(
        messages.c.created_at.desc(), messages.c.id.desc()).limit(1))
    return store.terminalize_turn(conn, turn_id, outcome=outcome, settled_by="result", evidence_kind="terminal_result",
                                  evidence={"output_provenance": json.loads(notice or "{}"), **evidence})["turn"]


def _sent(harness):
    """What the last request says after the opening question, role by role."""
    request = harness.provider.requests[-1]
    return [(message.role, "".join(block.text for block in message.content))
            for message in transform_messages(request.messages, ORIGIN).messages][1:]


def _stamp(turn):
    return person_stop.fact(turn["terminal_at"]).model_text.split(" at ")[1].split(", before")[0]


async def _broken(engine, tmp_path, *scripts, end=_end, **kwargs):  # noqa: F811
    harness = _Harness(engine, tmp_path, "avibe", [*scripts, [Done(assistant("More."))]])
    first = harness.request("write")
    await harness.agent.handle_message(first)
    with engine.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == _turn(first.context)).values(
            start_receipt_outcome="accepted", state="active", terminal_outcome=None, terminal_at=None))
        turn = end(conn, _turn(first.context), **kwargs)
    return harness, turn


@pytest.mark.parametrize("half,shown", [
    ("Half.", "Half."), (LONG, LONG), ("Half.\n<silent>secret", "Half."), ('Half.\n<envelope subject="secret', "Half."),
])
async def test_the_model_gets_exactly_what_was_shown(
    engine, session, tmp_path, published, continuation_policy, half, shown,  # noqa: F811
):
    continuation_policy(initial_delay_s=0)
    harness, turn = await _broken(engine, tmp_path, _cut(half, again=False))
    before = harness.provider.requests[0].messages
    chat = _shown(harness)
    assert chat[0][0] == shown
    with engine.connect() as conn:  # Nobody pressed Stop, so his chat has no word of one.
        assert not conn.scalar(select(messages.c.id).where(messages.c.type == person_stop.STOPPED_TYPE))
    await harness.agent.handle_message(harness.request("go on"))
    line = f"[The connection to the model was lost at {_stamp(turn)}, before this Turn finished.]"
    assert _sent(harness) == [("assistant", shown), ("user", line), ("user", "go on")]
    assert "secret" not in str(transform_messages(harness.provider.requests[-1].messages, ORIGIN).messages)
    # Everything sent before stays as it was, so the cache holds.
    assert harness.provider.requests[-1].messages[:len(before)] == before


@pytest.mark.parametrize("marked", [True, False])
@pytest.mark.parametrize("half", ["Half.", LONG], ids=["short", "long"])
async def test_a_half_nobody_was_shown_is_not_given_as_read(
    engine, session, speech_partner, tmp_path, published, continuation_policy, marked, half,  # noqa: F811
):
    """A partner that speaks by sending shows no other text: no bubble, and nothing the next Turn takes for read."""
    from storage.models import state_meta

    continuation_policy(initial_delay_s=0)
    if not marked:
        with engine.begin() as conn:
            conn.execute(state_meta.delete().where(state_meta.c.key == "experimental.speaks_by_send.ses_main"))
    harness = _Harness(engine, tmp_path, "avibe", [_cut(half, again=False), [Done(assistant("More."))]],
                       session_id="ses_main")
    first = harness.request("write", message_kind="original")
    await harness.agent.handle_message(first)
    assert [row["content_text"] for row in harness.rows("interim")] == ([] if marked else [half])
    assert half in [row["content_text"] for row in harness.rows("assistant")]
    if marked:
        assert _shown(harness) == (["notify"], [half])
    tid = _turn(first.context)
    with engine.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == tid).values(
            start_receipt_outcome="accepted", state="active", terminal_outcome=None, terminal_at=None))
        turn = _end(conn, tid)
        assert turn["terminal_outcome"] == "failed"
        assert (conn.scalar(select(messages.c.id).where(messages.c.id == f"half:{tid}")) is None) is marked
    await harness.agent.handle_message(harness.request("go on", message_kind="original"))
    sent = _sent(harness)
    assert (("assistant", half) in sent) is not marked
    # How it ended is true either way.
    assert ("user", f"[The connection to the model was lost at {_stamp(turn)}, before this Turn finished.]") in sent


def _fails(kind, half=None, *, again=False):
    partial = AssistantMessage((text(half),), ORIGIN, "error", error_kind=kind) if half else None
    return [ProviderError(kind, "failed", False, partial=partial, continuable=again)]


@pytest.mark.parametrize("scripts,kept,line", [
    ([_fails("network", "Half.")], "Half.", True), ([_fails("interrupted", "Half.")], "Half.", True),
    ([_fails("stalled")], None, True),
    # Never reached, or the provider answered with an error: nothing was lost.
    ([_fails("network")], None, False), ([_fails("server", "Half.")], "Half.", False),
    # The last tries reach nothing: what broke the half decides, and only the last half stays.
    ([_fails("network", "One.", again=True), _fails("network", "Two.", again=True), _fails("network")], "Two.", True),
    ([_fails("server", "One.", again=True), _fails("network")], "One.", False),
])
async def test_the_line_stands_only_where_a_connection_broke(
    engine, session, tmp_path, published, continuation_policy, scripts, kept, line,  # noqa: F811
):
    continuation_policy(initial_delay_s=0)
    harness, turn = await _broken(engine, tmp_path, *scripts)
    await harness.agent.handle_message(harness.request("go on"))
    lost = f"[The connection to the model was lost at {_stamp(turn)}, before this Turn finished.]"
    assert _sent(harness) == [
        *([("assistant", kept)] if kept else []), *([("user", lost)] if line else []), ("user", "go on"),
    ]


async def test_a_whole_answer_or_nothing_shown_adds_no_row(
    engine, session, tmp_path, published, continuation_policy,  # noqa: F811
):
    continuation_policy(initial_delay_s=0)
    harness, _ = await _broken(engine, tmp_path, _cut("One."), [Done(assistant("Whole."))], outcome="completed")
    with engine.connect() as conn:
        assert not conn.scalars(select(messages.c.id).where(messages.c.id.like("half:%"))).all()
    harness, _ = await _broken(engine, tmp_path, _cut(again=False))
    with engine.connect() as conn:
        assert not conn.scalars(select(messages.c.id).where(messages.c.id.like("half:%"))).all()


@pytest.mark.parametrize("half", ["Half.", LONG], ids=["short", "long"])
async def test_after_a_stop_the_model_gets_the_fact_and_no_half(
    engine, session, tmp_path, published, continuation_policy, half,  # noqa: F811
):
    continuation_policy(initial_delay_s=0)
    harness, turn = await _broken(engine, tmp_path, _cut(half, again=False), end=lambda conn, tid: _stop(conn, tid))
    await harness.agent.handle_message(harness.request("go on"))
    assert _sent(harness) == [("user", person_stop.fact(turn["terminal_at"]).model_text), ("user", "go on")]


async def test_a_half_that_cannot_be_kept_costs_neither_the_end_nor_its_line(
    engine, session, tmp_path, published, continuation_policy, caplog,  # noqa: F811
):
    def end(conn, tid):
        conn.exec_driver_sql("CREATE TRIGGER no_half BEFORE INSERT ON messages WHEN NEW.id LIKE 'half:%' "
                             "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        return _end(conn, tid)

    continuation_policy(initial_delay_s=0)
    harness, turn = await _broken(engine, tmp_path, _cut("Half.", again=False), end=end)
    await harness.agent.handle_message(harness.request("go on"))
    line = f"[The connection to the model was lost at {_stamp(turn)}, before this Turn finished.]"
    assert _sent(harness) == [("user", line), ("user", "go on")]
    assert caplog.text.count("Could not keep the half answer") == 1


async def test_the_page_shows_the_half_once_and_the_row_nowhere(
    engine, session, tmp_path, published, continuation_policy,  # noqa: F811
):
    continuation_policy(initial_delay_s=0)
    harness = _Harness(engine, tmp_path, "avibe", [_cut("Half.", again=False)])
    first = harness.request("write")
    await harness.agent.handle_message(first)
    with engine.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == _turn(first.context)).values(
            start_receipt_outcome="accepted", state="active", terminal_outcome=None, terminal_at=None))
        before = _shown(harness)
        groups = list_turn_groups(conn, session_id=SESSION)
        _end(conn, _turn(first.context))
        row = conn.execute(select(messages).where(messages.c.id.like("half:%"))).mappings().one()
        assert row["content_text"] is None and row["read_at"] and "turn_id" not in json.loads(row["metadata_json"])
        assert len(list_turn_groups(conn, session_id=SESSION)["groups"]) == len(groups["groups"])
    assert _shown(harness) == before == (["Half.", "notify"], [])


async def test_a_quota_cut_keeps_the_half_and_speaks_for_itself(
    engine, session, tmp_path, published, continuation_policy,  # noqa: F811
):
    from tests.test_quota_continuation import _evidence

    continuation_policy(initial_delay_s=0)
    _, turn = await _broken(
        engine, tmp_path, _cut("Half.", again=False), **_evidence(backend="vibey"),
    )
    with engine.connect() as conn:
        assert conn.scalar(select(messages.c.id).where(messages.c.id == f"half:{turn['id']}"))
        assert not person_stop._pending(conn, SESSION) and "cut" not in json.loads(turn["terminal_evidence_json"])


async def test_a_later_turn_never_takes_an_earlier_ones_half(
    engine, session, tmp_path, published, continuation_policy, monkeypatch,  # noqa: F811
):
    continuation_policy(initial_delay_s=0)
    with monkeypatch.context() as patch:
        patch.setattr("storage.agent_transcript.append_shown_half", lambda conn, turn: False)
        harness, _ = await _broken(engine, tmp_path, _cut("Half.", again=False), _fails("server"))
    second = harness.request("again")
    await harness.agent.handle_message(second)
    with engine.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == _turn(second.context)).values(
            start_receipt_outcome="accepted", state="active", terminal_outcome=None, terminal_at=None))
        _end(conn, _turn(second.context))
        assert not conn.scalars(select(messages.c.id).where(messages.c.id.like("half:%"))).all()


async def test_an_open_server_search_keeps_the_half_out(
    engine, session, tmp_path, published, continuation_policy, monkeypatch,  # noqa: F811
):
    monkeypatch.setattr("storage.agent_transcript.pending_hosted", lambda message: message.stop_reason == "tool_use")
    call = ToolCallBlock(id="call_1", name="echo", arguments={"path": "src"})
    await _broken(
        engine, tmp_path, [Done(assistant("Looking.", calls=(call,)))], _cut("Half.", again=False),
    )
    with engine.connect() as conn:
        assert not conn.scalars(select(messages.c.id).where(messages.c.id.like("half:%"))).all()


@pytest.mark.parametrize("backend_text,history,said", [
    ("Next", None, True), ("continue", {"kind": store.FAILURE_RETRY_HISTORY_KIND}, True),
    ("Your previous Turn failed at noon.", {"kind": store.FAILURE_RETRY_HISTORY_KIND}, False),
    ("Next", {"kind": "turn_carry"}, False), ("Next", "quota", False),
])
async def test_the_line_is_left_out_where_another_one_speaks(managers, backend_text, history, said):  # noqa: F811
    gate, restarted, db, _, _ = managers
    tid, _ = await _activate(gate)
    with db.begin() as conn:
        turn = _end(conn, tid, terminal_error=person_stop.BACKEND_EXITED)
    successor = (await restarted.deliver(DeliveryRequest("ses_fsm", "p3", backend_text), context=_context())).turn_id
    with db.begin() as conn:
        [row] = store.initial_deliveries_for_turn(conn, successor)
        values = {"dedupe_key": "quota:ses_fsm"} if history == "quota" else {}
        if isinstance(history, dict):
            saved = json.loads(row["delivery_history_json"])
            values = {"delivery_history_json": json.dumps({**saved, "events": [*saved["events"], history]})}
        if values:
            conn.execute(message_deliveries.update().where(message_deliveries.c.id == row["id"]).values(**values))
    line = f"[The Codex process ended at {_stamp(turn)}, before this Turn finished.]"
    assert person_stop.native_context(db, "ses_fsm", successor, "codex") == (line if said else None)


@pytest.mark.parametrize("evidence,cause", [
    ({"output_provenance": {"connection_lost": True}}, "connection_lost"),
    ({"output_provenance": {"process_ended": True}}, "process_ended"),
    ({"terminal_error": "backend_runtime_exited_before_terminal\nResource diagnosis: memory"}, "process_ended"),
    ({"output_provenance": {"error_kind": "network"}}, None), ({"terminal_error": "boom"}, None), ({}, None),
])
def test_a_line_only_where_it_is_true(evidence, cause):
    assert person_stop.cut_cause(evidence) == cause
