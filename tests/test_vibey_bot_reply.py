"""Bot reply delivery over the real Vibey loop, dispatcher and isolated SQLite state.

MESSAGE-DELIVERY-334 / 335 / 339: unlike a normal final, a tool sends while
work remains; unlike narration, that send is a reply. A new process must be
able to tell which side of that particular call's delivery boundary it found.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from pathlib import Path

import pytest

from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.harness.projection import context_view
from core.agent_core.messages import ToolCallBlock, UserMessage, message_to_dict, text
from core.agent_core.cancel import CancelToken
from core.agent_core.tools.base import CallInstance, ToolContext
from core.agent_output import emit_output
from core.bots import BotService
from modules.agents.vibey.reply import ReplyTool
from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest
from storage import messages_service
from tests.agent_core.fakes import assistant
from tests.test_vibey_agent import (  # noqa: F401 (fixtures)
    SESSION, _Harness, _agent_store, _announced, _as_agent, _png, _recorded_pushes, _turn,
    engine, published, session,
)


@pytest.fixture
def bot_setup(engine, session, published):
    store = _agent_store(engine)
    try:
        bots = BotService(store)
        bot = bots.create_bot(display_name="Research", handle="research")
        from storage.bot_reply_setting import set_enabled

        with engine.begin() as conn:
            set_enabled(conn, True)
        yield store, bot
    finally:
        store.close()


def _run_setup(bot_setup, engine, tmp_path, scripts, *, ordinary=False):
    store, bot = bot_setup
    sid = SESSION if ordinary else bot.session_id
    h = _Harness(engine, tmp_path, "avibe", scripts, session_id=sid)
    h.controller.vibe_agent_store = store
    request = _as_agent(h.request("investigate the failure"), bot.agent)
    # Same Agent and working directory, but only its permanent Bot Session owns the switch.
    request.working_path = str(bot.directory)
    return h, request


def _reply(value, call_id="call_1"):
    return ToolCallBlock(id=call_id, name="reply", arguments={"text": value})


def _results(h):
    return [row for row in h.rows("result")
            if json.loads(row["metadata_json"]).get("output_id", "").startswith("reply:")]


def _check_sent(entry):
    assert entry.message.tool_name == "reply" and not entry.message.is_error
    assert entry.message.content == (text("Reply sent."),)
    assert entry.payload["details"]["reply_sent"] is True


def _wire(messages):
    return json.dumps([message_to_dict(message) for message in messages], ensure_ascii=False)


async def test_ordinary_session_cannot_call_an_enabled_bots_tool(bot_setup, engine, tmp_path):
    h, request = _run_setup(bot_setup, engine, tmp_path, [
        [Done(assistant("", calls=(_reply("Not allowed"),)))], [Done(assistant("Finished"))],
    ], ordinary=True)
    await h.agent.handle_message(request)
    assert "reply" not in {tool.name for tool in h.provider.requests[0].tools}
    [result] = [row for row in await h.context_rows() if row.kind == "tool_result"]
    assert result.message.is_error
    assert [row["content_text"] for row in h.rows("result")] == ["Finished"]


async def test_reply_is_visible_before_the_end_and_survives_model_retry(
    bot_setup, engine, tmp_path, published, monkeypatch,
):
    pushes = _recorded_pushes(monkeypatch)
    body = "The lock was held by worker seven."
    report = "Looking at the ledger.\nReading locks.\nChecking the owner.\nComparing times.\nContinuing the trace."
    while_working = []

    async def upstream_failure(_request, _cancel):
        while_working.append(([r["content_text"] for r in h.rows("result")], list(h.controller.terminals)))
        yield ProviderError("server", "temporary upstream failure", False, continuable=True)

    h, request = _run_setup(bot_setup, engine, tmp_path, [
        [Done(assistant(report, calls=(_reply(body),)))], upstream_failure, [Done(assistant("Fixed."))],
    ])
    await h.agent.handle_message(request)
    assert while_working == [([body], [])]
    [spec] = [tool for tool in h.provider.requests[0].tools if tool.name == "reply"]
    assert set(spec.input_schema["properties"]) == {"text"}
    assert spec.input_schema["properties"]["text"]["type"] == "string" and spec.input_schema["required"] == ["text"]
    [mid] = _results(h)
    rows = await h.context_rows()
    [response] = [row for row in rows if row.kind == "response" and row.message.tool_calls]
    meta = json.loads(mid["metadata_json"])
    assert meta["output_id"] == f"reply:{response.row_id}:call_1" and meta["turn_id"] == _turn(request.context)
    assert mid["context_seq"] is None and mid["read_at"] is None
    [tool_result] = [row for row in rows if row.kind == "tool_result"]
    _check_sent(tool_result)
    assert [r["content_text"] for r in h.rows("interim")] == [report]
    assert sorted(r["content_text"] for r in h.rows("result")) == sorted([body, "Fixed."])
    assert h.controller.terminal_texts == ["Fixed."]
    assert _announced(published, mid["id"]) == 1 and [p["message_id"] for p in pushes].count(mid["id"]) == 1
    # Neither live activity nor its reload projection should repeat the reply in the process area.
    from storage.tool_activity_service import response_steps

    with engine.connect() as conn:
        steps = response_steps(conn, session_id=h.session_id, response_ids=(response.row_id,))
    assert body not in json.dumps(steps)
    assert all(body not in json.dumps(payload) for name, payload in published
               if name.startswith("message.") and payload.get("type") == "tool_call")
    # C-9 compaction's projected units and both actual requests (first attempt + retry)
    # see the reply as a call and acknowledgment, not a second copy of its body.
    assert len(h.provider.requests) == 3
    for messages in (context_view(rows).messages, *(r.messages for r in h.provider.requests[1:])):
        assert _wire(messages).count(body) == 1 and _wire(messages).count("Reply sent.") == 1


async def test_presentation_failure_unblocks_the_reply_without_sending(bot_setup, engine, tmp_path, monkeypatch):
    # The producer can already be waiting to send while presentation consumes
    # MessageCommitted. Isolate its gate from independent stream-teardown cancellation.
    h, request = _run_setup(bot_setup, engine, tmp_path, [
        [Done(assistant("Checking.", calls=(_reply("Not delivered"),)))], [Done(assistant("Finished"))],
    ])
    on_event = h.agent._on_event
    reached = asyncio.Event()
    original_execute = ReplyTool.execute

    async def execute(tool, arguments, ctx):
        reached.set()
        return await original_execute(tool, arguments, ctx)

    class PresentationFault(Exception):
        pass

    async def fail_presentation(*args):
        await reached.wait()
        raise PresentationFault

    async def consume(run, event):
        try:
            await on_event(run, event)
        except PresentationFault:
            pass  # Keep consuming to prove closing the stream isn't what releases the tool.

    monkeypatch.setattr(ReplyTool, "execute", execute)
    monkeypatch.setattr(h.agent, "_emit_narration", fail_presentation)
    monkeypatch.setattr(h.agent, "_on_event", consume)
    await asyncio.wait_for(h.agent.handle_message(request), timeout=10)
    assert not _results(h)
    [result] = [row for row in await h.context_rows() if row.kind == "tool_result"]
    assert result.message.content == (text("No reply sent."),)


async def test_mid_turn_reply_uses_the_normal_controls_and_media(bot_setup, engine, tmp_path):
    report = tmp_path / "report.txt"
    report.write_text("Report", encoding="utf-8")
    chart = tmp_path / "chart.png"
    chart.write_bytes(_png(b"\x00\x00\xff\x00"))
    raw = (f"Findings <silent>private</silent>[report]({report.as_uri()}) and ![chart]({chart.as_uri()})"
           "\n\n---\n[Compare] | [Done]")
    h, request = _run_setup(bot_setup, engine, tmp_path, [
        [Done(assistant("", calls=(_reply(raw),)))], [Done(assistant("Finished"))],
    ])
    await h.agent.handle_message(request)
    [mid] = _results(h)
    content = json.loads(mid["content_json"])
    assert content["quick_replies"] == ["Compare", "Done"]
    assert re.fullmatch(r"Findings \[report\]\(/api/media/[^)]+\) and !\[chart\]\(/api/media/[^)]+\)", mid["content_text"])


@pytest.mark.parametrize("image", [True, False], ids=["image-only", "file-only"])
async def test_reply_can_send_just_an_attachment_without_a_label(bot_setup, engine, tmp_path, image):
    attachment = tmp_path / ("chart.png" if image else "report.txt")
    attachment.write_bytes(_png(b"\x00\x00\xff\x00") if image else b"Report")
    prefix = "!" if image else ""
    h, request = _run_setup(bot_setup, engine, tmp_path, [
        [Done(assistant("", calls=(_reply(f"{prefix}[]({attachment.as_uri()})"),)))], [Done(assistant("Finished"))],
    ])
    await h.agent.handle_message(request)
    [mid] = _results(h)
    assert re.fullmatch(rf"{prefix}\[[^\]]*\]\(/api/media/[^)]+\)", mid["content_text"])
    [result] = [row for row in await h.context_rows() if row.kind == "tool_result"]
    _check_sent(result)


@pytest.mark.parametrize("empty", ["   ", "<silent>internal</silent>", "<silent>internal</silent>\n\n---\n[Continue] | [Stop]"])
async def test_control_only_call_does_not_send_or_claim_success(bot_setup, engine, tmp_path, published, empty):
    h, request = _run_setup(bot_setup, engine, tmp_path, [
        [Done(assistant("", calls=(_reply(empty),)))], [Done(assistant("Finished"))],
    ])
    await h.agent.handle_message(request)
    assert [r["content_text"] for r in h.rows("result")] == ["Finished"]
    announced = [payload["text"] for name, payload in published
                 if name == "message.new" and payload.get("type") == "result"]
    assert announced == ["Finished"]
    [result] = [row for row in await h.context_rows() if row.kind == "tool_result"]
    assert not result.payload.get("details", {}).get("reply_sent") and result.message.content != (text("Reply sent."),)
    assert "internal" not in _wire([result.message])


async def test_stop_while_reply_commit_is_landing_recovers_the_sent_result(
    bot_setup, engine, tmp_path, published, monkeypatch,
):
    """Stop catches the live send after its SQLite commit, before publication or tool_result."""
    from core import message_mirror, runtime_work

    body = "Worker seven holds the lock."
    h, request = _run_setup(bot_setup, engine, tmp_path, [[Done(assistant("", calls=(_reply(body),)))]])
    loop = asyncio.get_running_loop()
    committed, cancelled = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    persist = message_mirror._persist_agent_message_attempt
    land = runtime_work.land_step

    def pause_committed_reply(ctx, kind, value, **kwargs):
        result = persist(ctx, kind, value, **kwargs)
        if kind == "result" and value == body:
            # Still in _land_mirror's worker. SQLite has committed; the controller
            # has not received this result or published it to subscribers yet.
            loop.call_soon_threadsafe(committed.set)
            assert release.wait(30), "reply worker was not released"
        return result

    async def observe_cancel(step, *, on_cancel=None):
        def caught():
            if on_cancel is not None:
                on_cancel()
            if committed.is_set():
                cancelled.set()

        return await land(step, on_cancel=caught)

    monkeypatch.setattr(message_mirror, "_persist_agent_message_attempt", pause_committed_reply)
    monkeypatch.setattr(runtime_work, "land_step", observe_cancel)
    running = asyncio.create_task(h.agent.handle_message(request))
    try:
        await asyncio.wait_for(committed.wait(), 10)
        [receipt] = _results(h)
        assert _announced(published, receipt["id"]) == 0
        assert not any(row.kind == "tool_result" for row in await h.context_rows())
        assert await h.agent.handle_stop(request)
        await asyncio.wait_for(cancelled.wait(), 10)  # the real land_step caught Stop; no timing sleeps
    finally:
        release.set()
        await asyncio.wait_for(running, 10)

    [result] = [row for row in await h.context_rows() if row.kind == "tool_result"]
    _check_sent(result)
    assert result.payload["details"]["recovered"] is True  # T2, not ordinary ToolFinished
    assert [row["id"] for row in h.rows("result")] == [receipt["id"]]
    assert _announced(published, receipt["id"]) == 1
    assert len(h.provider.requests) == 1
    assert h.controller.terminals == [{"turn": _turn(request.context), "is_error": False, "settled_by": "stopped"}]


@pytest.mark.parametrize("stored", [False, True], ids=["before-receipt", "after-receipt"])
async def test_restarted_adapter_settles_only_the_exact_durable_send(bot_setup, engine, tmp_path, published, stored):
    # A previous Turn in this Session used the very same provider call id.
    h, previous = _run_setup(bot_setup, engine, tmp_path, [
        [Done(assistant("", calls=(_reply("Earlier receipt"),)))], [Done(assistant("Earlier final"))],
    ])
    await h.agent.handle_message(previous)
    [earlier] = _results(h)
    request = h.request("investigate again")
    h.controller._native_start(request.context)
    await h.agent.store.consume_input(h.session_id, request.context.platform_specific["delivery_id"],
                                      UserMessage((text(request.message),)))
    # Stop the first process just before or just after outward delivery, without
    # ever committing the tool result. No recovery collaborator survives restart.
    opened = await h.agent.store.append_response(h.session_id, assistant("", calls=(_reply("Receipt probe"),)), final=False)
    if stored:
        async def deliver(_call, event):
            return (await emit_output(h.controller, request.context, event)).delivered

        instance = CallInstance(h.session_id, opened.row_id, opened.context_seq, "call_1")
        ctx = ToolContext(h.session_id, "call_1", instance, str(tmp_path), {}, CancelToken())
        for _ in range(2):  # replay of this call at the dispatcher boundary
            assert (await ReplyTool(deliver).execute({"text": "Receipt probe"}, ctx)).details["reply_sent"]
    expected = {row["id"] for row in _results(h)}
    assert earlier["id"] in expected and len(expected) == 1 + stored
    assert all(_announced(published, row_id) == 1 for row_id in expected)
    published.clear()
    restarted = h.new_agent()
    assert await restarted.recover_runtime_state(h.session_id) == []
    assert await restarted.recover_runtime_state(h.session_id) == []
    [result] = [entry for entry in await h.context_rows() if entry.kind == "tool_result" and entry.context_seq > opened.context_seq]
    if stored:
        _check_sent(result)
    else:
        assert result.message.is_error and not result.payload.get("details", {}).get("reply_sent")
    assert {row["id"] for row in _results(h)} == expected
    assert not any(name == "message.new" and data.get("type") == "result" for name, data in published)
    assert len(h.provider.requests) == 2  # the previous Turn only


def _queries(engine):
    from storage.read_only_query import run_read_only_query

    doc = Path(__file__).resolve().parents[1] / "docs/plans/bot-reply-queries.md"
    return [run_read_only_query(sql, db_path=Path(engine.url.database), page_request=None).rows
            for sql in re.findall(r"```sql\n(.*?)\n```", doc.read_text(encoding="utf-8"), re.S)]


async def test_usage_queries_only_match_replies_after_the_input_was_consumed(bot_setup, engine, tmp_path, monkeypatch):
    # Each question arrives while a response based on EARLIER context is in flight.
    # The first eligible reply to one question is a tool send, the next one's is the final.
    ids = []
    pending = []
    # The scripted model starts just before midnight UTC and finishes the next day.
    now = "2026-10-02T23:59:59.000000Z"
    monkeypatch.setattr(messages_service, "_utc_now_iso", lambda: now)

    async def steer(question):
        turn = _turn(request.context)
        native = h.controller.started[-1]
        monkeypatch.setattr("tests.test_vibey_agent.NOW", now)  # Delivery submission time
        delivery, attempt = h.open_steer(question, turn, native)
        receipt = await h.agent.steer_active_turn(
            SteerRequest(h.session_id, turn, native, question, attempt_id=attempt),
            ActiveSteerTarget("runtime", turn, request.context, request, h.agent),
        )
        assert receipt.outcome is SteerOutcome.ACCEPTED
        h.accept_steer(delivery, attempt, turn)
        ids.append(delivery)

    async def first(_request, _cancel):
        await steer("Who owns the lock?")
        yield Done(assistant("", calls=(_reply("I found the trace."),)))

    async def second(_request, _cancel):
        nonlocal now
        now = "2026-10-03T00:00:02.000000Z"
        await steer("Which host?")
        pending.extend(_queries(engine)[1])
        yield Done(assistant("", calls=(_reply("Worker seven."),)))

    async def third(_request, _cancel):
        nonlocal now
        now = "2026-10-03T00:00:07.000000Z"
        await steer("Never mind.")
        yield Done(assistant("The blue host."))

    h, request = _run_setup(bot_setup, engine, tmp_path, [first, second, third,
        [Done(assistant("<silent>noted</silent>"))], [Done(assistant("Unrelated later reply."))],
    ])
    await h.agent.handle_message(request)
    await h.agent.handle_message(h.request("different turn"))
    assert len(ids) == 3 and len(pending) == 2 and all(r["first_reply_id"] is None for r in pending)
    counts, latencies = _queries(engine)
    assert counts == [
        {"bot_session": h.session_id, "utc_day": day, "mid_turn_replies": 1}
        for day in ("2026-10-02", "2026-10-03")
    ]
    results = {r["content_text"]: r for r in h.rows("result")}
    assert {r["delivery_id"]: (r["first_reply_id"], r["seconds_to_reply"]) for r in latencies} == {
        ids[0]: (results["Worker seven."]["id"], 3.0),
        ids[1]: (results["The blue host."]["id"], 5.0),
        ids[2]: (None, None),  # A later Turn's reply does not answer this steer.
    }
    assert all(r["session_id"] == h.session_id and r["turn_id"] == _turn(request.context) for r in latencies)
