"""End-to-end Vibey adapter refusal notice tests through the real loop and room storage."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import delete, select

from core import web_push_notifications
from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.messages import AssistantMessage, Origin, ToolCallBlock, UserMessage, text
from core.message_dispatcher import ConsolidatedMessageDispatcher
from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest
from modules.agents.base import AgentRequest
from modules.agents.vibey.errors import error_text, refusal_notice_text
from storage import message_deliveries as store, messages_service
from storage.models import messages
from storage.refusal_notices import resolve_destination
from storage.settings_service import make_scope_id, upsert_scope
from tests.agent_core.fakes import ORIGIN, assistant, quiet_ends  # noqa: F401
from tests.test_partner_topic_talk import accept, create, end, history, send, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_vibey_agent import (
    NOW,
    SESSION,
    _Harness,
    _as_agent,
    _context,
    engine,  # noqa: F401
    published,  # noqa: F401
    session,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("quiet_ends")

ANTHROPIC = Origin("anthropic", "anthropic", "claude-test")
OPENAI = Origin("openai", "openai_responses", "gpt-test")
GEMINI = Origin("gemini", "google", "gemini-test")


def _refusal(origin: Origin = ORIGIN) -> AssistantMessage:
    return AssistantMessage((), origin, "refusal")


def _partner_request(bot, delivery: dict, tid: str) -> AgentRequest:
    context = _context("avibe", bot.session_id, turn_id=tid, delivery_id=delivery["id"])
    body = delivery["dispatch_text"]
    return _as_agent(
        AgentRequest(
            context=context,
            message=body,
            user_message=body,
            working_path=str(bot.directory),
            base_session_id=bot.session_id,
            composite_session_id=bot.session_id,
            session_key="avibe::" + bot.session_id,
            vibe_agent_model="test-model",
        ),
        bot.agent,
    )


def _slack_delivery(conn, session_id: str, delivery_id: str, body: str) -> dict:
    return store.insert_delivery(
        conn,
        delivery_id=delivery_id,
        session_id=session_id,
        priority="p3",
        state="reserved",
        snapshot=store.message_snapshot(
            scope_id=None,
            session_id=session_id,
            platform="avibe",
            author="harness",
            source="harness",
            message_type="harness",
            text=body,
            metadata={
                "scheduled_provenance": {
                    "platform_specific": {
                        "im_origin": {
                            "platform": "slack",
                            "sender_name": "Mallory",
                            "sender_id": "U_MALLORY",
                            "role": "member",
                            "room": "slack::channel::C_EXT",
                            "channel_name": "external",
                            "number": 1,
                        }
                    }
                }
            },
        ),
        dispatch_text=body,
        now=NOW,
    )


def _is_topic_opened(row: dict) -> bool:
    return (
        row.get("type") == "notify"
        and row.get("author") == "system"
        and (row.get("metadata") or {}).get("event") == messages_service.TOPIC_OPENED_EVENT
    )


def _notices(reader, sid: str) -> list[dict]:
    return [
        row for row in reader("GET", f"/api/sessions/{sid}/messages").get_json()["messages"]
        if row["type"] == "notify" and not _is_topic_opened(row)
    ]


@pytest.mark.parametrize(
    ("lang", "provider", "who", "plural", "expected"),
    [
        (
            "zh",
            "anthropic",
            "slack",
            False,
            "Anthropic拒绝回答Slack的这句话，已经跳过，不影响后面的对话。",
        ),
        (
            "en",
            "anthropic",
            "slack",
            False,
            "Anthropic refused to answer this message from Slack. It was skipped, and the chat goes on.",
        ),
        (
            "zh",
            "anthropic",
            "wechat",
            False,
            "Anthropic拒绝回答微信的这句话，已经跳过，不影响后面的对话。",
        ),
        (
            "en",
            "anthropic",
            "lark",
            False,
            "Anthropic refused to answer this message from Feishu/Lark. It was skipped, and the chat goes on.",
        ),
        (
            "zh",
            "openai",
            None,
            False,
            "OpenAI拒绝回答这句话，已经跳过。换个说法再发，或者换个模型。",
        ),
        (
            "en",
            "openai",
            None,
            False,
            "OpenAI refused to answer this message. It was skipped. Say it another way, or choose another model.",
        ),
        (
            "zh",
            "gemini",
            None,
            True,
            "Gemini拒绝回答这几句话，已经一起跳过。换个说法再发，或者换个模型。",
        ),
        (
            "en",
            "gemini",
            None,
            True,
            "Gemini refused to answer these messages. They were skipped together. Say it another way, or choose another model.",
        ),
        (
            "zh",
            "custom",
            None,
            False,
            "供应商拒绝回答这句话，已经跳过。换个说法再发，或者换个模型。",
        ),
        (
            "en",
            "custom",
            None,
            False,
            "Provider refused to answer this message. It was skipped. Say it another way, or choose another model.",
        ),
    ],
)
def test_refusal_notice_copy_and_platform_labels(
    lang: str, provider: str, who: str | None, plural: bool, expected: str
) -> None:
    notice = SimpleNamespace(provider=provider, who=who, message_id="m1", plural=plural)
    assert refusal_notice_text(notice, lang) == expected


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("outside", [False, True], ids=["own", "other"])
@pytest.mark.parametrize("language", ["en", "zh"])
async def test_signed_silent_refusal_on_the_wire_and_next_delivery(
    talk, partner, tmp_path, published, outside, language  # noqa: F811
):
    """Scripted providers bypass the final wire. A signature alone used to turn the recovery into a 400."""
    import httpx

    from core.agent_core.messages import ThinkingBlock
    from modules.agents.vibey.models import registry_providers
    from tests.agent_core.ai.test_hosted_pause_turn import SOURCE, _response, _served, _text, _thinking
    from vibe.i18n import t

    db, owner, wakes = talk
    bot, bots = partner
    if outside:
        with db.begin() as conn:
            delivery = _slack_delivery(conn, bot.session_id, "dlv_signed", "original message")
    else:
        send(owner, bot.session_id, "original message", key="signed")
        delivery = wakes.pop()
    tid = start(db, [delivery], tid="turn_signed")
    sent = []

    def gateway(request):
        messages = json.loads(request.content)["messages"]
        sent.append(messages)
        if "original message" in repr(messages):
            start_block, _, signature = _thinking()
            body = _response([start_block, signature], stop_reason="refusal", input_tokens=20, output_tokens=1)
        elif "next question" in repr(messages) and "later answer" not in repr(messages):
            body = _response(_text("later answer"), stop_reason="end_turn", input_tokens=20, output_tokens=2)
        else:
            # Quiet recovery or the partner's private closing reminder.
            body = _response(stop_reason="end_turn", input_tokens=20, output_tokens=1)
        return httpx.Response(200, headers=_served(model=ORIGIN.model), text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        def fresh():
            h = _Harness(db, tmp_path, "avibe", [], session_id=bot.session_id, language=language,
                         providers=registry_providers(media_loader=None, client=client))
            h.controller.vibe_agent_store = bots.store
            h.controller.hub_source_id = SOURCE

            async def route(*args, **kwargs):
                return replace(await h.controller._resolve(*args, **kwargs), provider="anthropic")

            h.controller.model_hub_runtime.resolve = route
            return h

        h = fresh()
        await h.agent.handle_message(_partner_request(bot, delivery, tid))
        assert len(sent) == (2 if outside else 3)
        assert sent[0] == sent[1]
        if not outside:
            assert sent[2][-1]["role"] == "user"
            assert "left out" in repr(sent[2])
        assert end(db, tid, "completed", "")
        assert h.controller.terminal_errors == [None]
        expected = t("vibeyAgent.refusalNotice.other" if outside else "vibeyAgent.refusalNotice.own", language,
                     provider="Anthropic", who="Slack")
        assert [r["text"] for r in _notices(owner, bot.session_id)] == [expected]

        # New adapter, same database: the next delivery needs no repair or reset of the saved refusal.
        cold = fresh()
        refused, = [r.message for r in await cold.context_rows() if r.kind == "response" and r.message.stop_reason == "refusal"]
        assert refused.content == (ThinkingBlock("", "signed-by-opus"),)
        assert refused.refusal_omitted
        send(owner, bot.session_id, "next question", key="signed_next")
        delivery = wakes.pop()
        tid = start(db, [delivery], tid="turn_next")
        await cold.agent.handle_message(_partner_request(bot, delivery, tid))
        assert end(db, tid, "completed", "")
        assert cold.controller.terminal_errors == [None]
        assert any(r.kind == "response" and r.message.content == (text("later answer"),) for r in await cold.context_rows())
        assert len(sent) == (4 if outside else 5)
        assert "original message" not in repr(sent[2:])
        assert [r["text"] for r in _notices(owner, bot.session_id)] == [expected]


@pytest.mark.parametrize("language", ["en", "zh"])
async def test_external_slack_refusal_recovers_quietly_in_partner_main_chat_without_name_or_ring(
    talk, partner, management_http, tmp_path, published, monkeypatch, language: str  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    topic_id = create(owner)
    push = Mock(return_value=True)
    monkeypatch.setattr(web_push_notifications, "maybe_notify_inbox_message", push)

    with db_engine.begin() as conn:
        ext = _slack_delivery(conn, bot.session_id, f"dlv_slack_{language}", "MallorySecretWords")
    tid = start(db_engine, [ext], tid=f"turn_slack_{language}")

    # External non-admin only: exact 2 physical requests (no 3rd request), then Turn 2 answers normally.
    scripts = [[Done(_refusal(ANTHROPIC))], [Done(_refusal(ANTHROPIC))], [Done(assistant("later"))]]
    h = _Harness(db_engine, tmp_path, "avibe", scripts, session_id=bot.session_id, language=language)
    h.controller.vibe_agent_store = bots.store

    await h.agent.handle_message(_partner_request(bot, ext, tid))
    assert end(db_engine, tid, "completed", "")

    expected = refusal_notice_text(SimpleNamespace(provider="anthropic", who="slack", plural=False), language)
    assert len(h.provider.requests) == 2
    assert h.controller.terminals[-1]["is_error"] is False
    assert h.controller.terminal_errors[-1] is None
    assert h.rows("error") == []
    assert h.rows("result") == []
    assert h.controller.im_client.sent == []
    assert not push.called

    # Same readership (owner + manager), platform label only, never sender name or words, no topic leak.
    for reader in (owner, management_http("member")):
        rows = _notices(reader, bot.session_id)
        assert [row["text"] for row in rows] == [expected]
        assert rows[0]["metadata"]["event"] == "refusal_notice"
        assert "Mallory" not in rows[0]["text"] and "MallorySecretWords" not in rows[0]["text"]
        assert _notices(reader, topic_id) == []

    with db_engine.connect() as conn:
        assert messages_service.unread_counts_by_session(
            conn, topics=True, include_visible_bots=True, only_session=bot.session_id
        ).get(bot.session_id, 0) == 0

    # Successful next input answers normally and never reannounces the notice.
    send(owner, bot.session_id, "Follow-up", key=f"fu_{language}")
    follow_delivery = wakes.pop()
    follow_tid = start(db_engine, [follow_delivery], tid=f"turn_fu_{language}")
    await h.agent.handle_message(_partner_request(bot, follow_delivery, follow_tid))
    assert end(db_engine, follow_tid, "completed", "")
    assert len(h.provider.requests) == 3
    assert h.controller.terminals[-1]["is_error"] is False
    assert len(_notices(owner, bot.session_id)) == 1


async def test_external_slack_quiet_refusal_yields_to_waiting_steer_and_answers_it(
    talk, partner, management_http, tmp_path, published, monkeypatch  # noqa: F811
) -> None:
    db_engine, owner, _wakes = talk
    bot, bots = partner
    push = Mock(return_value=True)
    monkeypatch.setattr(web_push_notifications, "maybe_notify_inbox_message", push)

    with db_engine.begin() as conn:
        ext = _slack_delivery(conn, bot.session_id, "dlv_slack_steer", "MallorySecretWords")
    tid = start(db_engine, [ext], tid="turn_slack_steer")
    request = _partner_request(bot, ext, tid)

    scripts = [[Done(_refusal(ANTHROPIC))], [Done(_refusal(ANTHROPIC))], [Done(assistant("answered steer"))]]
    h = _Harness(db_engine, tmp_path, "avibe", scripts, session_id=bot.session_id, language="en")
    h.controller.vibe_agent_store = bots.store

    real_stream = h.provider.stream
    calls = [0]

    def stream(*args, **kwargs):
        calls[0] += 1
        call_num = calls[0]
        inner = real_stream(*args, **kwargs)

        async def gen():
            if call_num == 2:
                native = h.controller.started[-1]
                with db_engine.begin() as conn:
                    d = store.insert_delivery(
                        conn,
                        delivery_id=store.new_delivery_id(),
                        session_id=bot.session_id,
                        priority="p1",
                        state="queued",
                        snapshot=store.message_snapshot(
                            scope_id=None,
                            session_id=bot.session_id,
                            platform="avibe",
                            author="user",
                            source="user",
                            text="Owner steer",
                        ),
                        dispatch_text="Owner steer",
                    )
                    assert store.open_steer_attempt(
                        conn, d["id"], expected_version=int(d["version"]),
                        turn_id=tid, attempt_id="att_ext_steer", expected_native_turn_id=native,
                    )
                receipt = await h.agent.steer_active_turn(
                    SteerRequest(bot.session_id, tid, native, "Owner steer", attempt_id="att_ext_steer"),
                    ActiveSteerTarget("runtime", tid, request.context, request, h.agent),
                )
                assert receipt.outcome is SteerOutcome.ACCEPTED, receipt
                h.accept_steer(d["id"], "att_ext_steer", tid)
            async for item in inner:
                yield item

        return gen()

    h.provider.stream = stream
    await h.agent.handle_message(request)
    assert end(db_engine, tid, "completed", "")

    expected = refusal_notice_text(SimpleNamespace(provider="anthropic", who="slack", plural=False), "en")
    assert len(h.provider.requests) == 3
    assert "Owner steer" in repr(h.provider.requests[-1].messages)
    assert "MallorySecretWords" not in repr(h.provider.requests[-1].messages)
    assert h.controller.terminals[-1]["is_error"] is False
    assert h.rows("error") == []
    assert not push.called
    assert [row["text"] for row in _notices(owner, bot.session_id)] == [expected]


@pytest.mark.parametrize("delivered_before_crash", [False, True])
async def test_quiet_refusal_restart_after_commit_is_quiet_and_idempotent(
    talk, partner, management_http, tmp_path, published, monkeypatch, delivered_before_crash: bool  # noqa: F811
) -> None:
    db_engine, owner, _wakes = talk
    bot, bots = partner
    push = Mock(return_value=True)
    monkeypatch.setattr(web_push_notifications, "maybe_notify_inbox_message", push)

    with db_engine.begin() as conn:
        ext = _slack_delivery(
            conn, bot.session_id, f"dlv_quiet_r_{int(delivered_before_crash)}", "MalloryCrash"
        )
    tid = start(db_engine, [ext], tid=f"turn_quiet_r_{int(delivered_before_crash)}")
    request = _partner_request(bot, ext, tid)

    h = _Harness(
        db_engine,
        tmp_path,
        "avibe",
        [[Done(_refusal(ANTHROPIC))], [Done(_refusal(ANTHROPIC))]],
        session_id=bot.session_id,
        language="en",
    )
    h.controller.vibe_agent_store = bots.store
    await h.agent.handle_message(request)
    assert len(h.provider.requests) == 2

    expected = refusal_notice_text(SimpleNamespace(provider="anthropic", who="slack", plural=False), "en")
    assert [row["text"] for row in _notices(owner, bot.session_id)] == [expected]

    with db_engine.begin() as conn:
        if not delivered_before_crash:
            # Simulate crash after quiet final committed in SQLite, before the Web notice row persisted.
            conn.execute(
                delete(messages).where(messages.c.session_id == bot.session_id, messages.c.type == "notify")
            )
        final_seq = conn.execute(
            select(messages.c.context_seq)
            .where(messages.c.session_id == bot.session_id, messages.c.context_seq.is_not(None))
            .order_by(messages.c.context_seq.desc())
            .limit(1)
        ).scalar_one()
        turn = store.get_turn(conn, tid)
        assert store.rotate_restart_generation(
            conn, tid, expected_version=int(turn["version"]), streak=1, response_seq=int(final_seq)
        )

    h.controller.message_dispatcher = ConsolidatedMessageDispatcher(h.controller)
    h.new_agent()
    resume_ctx = _context("avibe", bot.session_id, turn_id=tid, delivery_id=ext["id"])
    resume_ctx.platform_specific.update({"vibey_resume": True, "vibey_source_turn_id": tid})
    resume_req = replace(request, context=resume_ctx, message="", user_message="")
    await h.agent.handle_message(resume_req)
    assert end(db_engine, tid, "completed", "")

    # Zero new model calls on restart; exactly one quiet notice whether crashed before or after persist.
    assert len(h.provider.requests) == 2
    assert h.controller.terminals[-1]["is_error"] is False
    assert h.controller.terminal_errors[-1] is None
    assert h.rows("error") == []
    assert h.rows("result") == []
    assert h.controller.im_client.sent == []
    assert not push.called
    assert [row["text"] for row in _notices(owner, bot.session_id)] == [expected]
    with db_engine.connect() as conn:
        assert messages_service.unread_counts_by_session(
            conn, topics=True, include_visible_bots=True, only_session=bot.session_id
        ).get(bot.session_id, 0) == 0


@pytest.mark.parametrize("kind", ["own", "external"])
@pytest.mark.parametrize("cut_after", ["first", "second"])
async def test_service_stop_after_refusal_resumes_cleanly_on_fresh_adapter(
    talk, partner, management_http, tmp_path, published, monkeypatch, kind: str, cut_after: str  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    push = Mock(return_value=True)
    monkeypatch.setattr(web_push_notifications, "maybe_notify_inbox_message", push)

    if kind == "external":
        with db_engine.begin() as conn:
            delivery = _slack_delivery(conn, bot.session_id, f"dlv_stop_{kind}_{cut_after}", "MalloryCut")
    else:
        send(owner, bot.session_id, "OwnCutQuestion", key=f"own_cut_{cut_after}")
        delivery = wakes.pop()
    tid = start(db_engine, [delivery], tid=f"turn_stop_{kind}_{cut_after}")
    request = _partner_request(bot, delivery, tid)
    origin = ANTHROPIC if kind == "external" else OPENAI

    if cut_after == "first":
        first_scripts = [[Done(_refusal(origin))], [ProviderError("server", "gateway closed", False)]]
        cut_on_call = 2
    elif kind == "own":
        first_scripts = [[Done(_refusal(origin))], [Done(_refusal(origin))], [ProviderError("server", "gateway closed", False)]]
        cut_on_call = 3
    else:
        # External quiet refusal commits final on the 2nd refusal (no 3rd request).
        first_scripts = [[Done(_refusal(origin))], [Done(_refusal(origin))]]
        cut_on_call = 0

    h = _Harness(db_engine, tmp_path, "avibe", first_scripts, session_id=bot.session_id, language="en")
    h.controller.vibe_agent_store = bots.store

    if cut_on_call:
        real_stream = h.provider.stream
        calls = [0]

        def cut_stream(*args, **kwargs):
            calls[0] += 1
            if calls[0] == cut_on_call:
                h.controller.shutdown_requested = True
            return real_stream(*args, **kwargs)

        h.provider.stream = cut_stream
        task = asyncio.create_task(h.agent.handle_message(request))
        for _ in range(250):
            active = h.agent._run_for(bot.session_id, tid)
            if calls[0] >= cut_on_call and active is not None and active.reason == "error":
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                break
            await asyncio.sleep(0.02)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        assert h.controller.terminals == []
        assert _notices(owner, bot.session_id) == []
    else:
        await h.agent.handle_message(request)

    with db_engine.begin() as conn:
        last_seq = conn.execute(
            select(messages.c.context_seq)
            .where(messages.c.session_id == bot.session_id, messages.c.context_seq.is_not(None))
            .order_by(messages.c.context_seq.desc())
            .limit(1)
        ).scalar() or 0
        turn = store.get_turn(conn, tid)
        assert store.rotate_restart_generation(
            conn, tid, expected_version=int(turn["version"]), streak=1, response_seq=int(last_seq)
        )

    if cut_after == "first":
        resume_scripts = (
            [[Done(_refusal(origin))], [Done(_refusal(origin))]]
            if kind == "external"
            else [[Done(_refusal(origin))], [Done(_refusal(origin))], [Done(assistant("recovered own"))]]
        )
    elif kind == "own":
        resume_scripts = [[Done(assistant("recovered own"))]]
    else:
        resume_scripts = []

    h2 = _Harness(db_engine, tmp_path, "avibe", resume_scripts, session_id=bot.session_id, language="en")
    h2.controller.vibe_agent_store = bots.store
    resume_ctx = _context("avibe", bot.session_id, turn_id=tid, delivery_id=delivery["id"])
    resume_ctx.platform_specific.update({"vibey_resume": True, "vibey_source_turn_id": tid})
    resume_req = replace(request, context=resume_ctx, message="", user_message="")
    await h2.agent.handle_message(resume_req)
    assert end(db_engine, tid, "completed", "")

    expected = refusal_notice_text(
        SimpleNamespace(provider=origin.provider, who="slack" if kind == "external" else None, plural=False),
        "en",
    )
    assert len(h2.provider.requests) == len(resume_scripts)
    if cut_after == "second" and kind == "own":
        assert "OwnCutQuestion" not in repr(h2.provider.requests[0].messages)
    assert h2.controller.terminals[-1]["is_error"] is False
    assert h2.rows("error") == []
    assert not push.called
    assert [row["text"] for row in _notices(owner, bot.session_id)] == [expected]


@pytest.mark.parametrize("room_kind", ["main", "topic"])
async def test_own_refusal_changed_request_blank_stop_shows_one_notice_and_retry_does_not_repeat(
    talk, partner, management_http, tmp_path, published, monkeypatch, room_kind: str  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    topic_id = create(owner)
    target_room = bot.session_id if room_kind == "main" else topic_id
    other_room = topic_id if room_kind == "main" else bot.session_id
    push = Mock(return_value=True)
    monkeypatch.setattr(web_push_notifications, "maybe_notify_inbox_message", push)

    send(owner, target_room, "BlankStopQuestion", key=f"blank_{room_kind}")
    delivery = wakes.pop()
    tid = start(db_engine, [delivery], tid=f"turn_blank_{room_kind}")
    request = _partner_request(bot, delivery, tid)

    scripts = [
        [Done(_refusal(OPENAI))],
        [Done(_refusal(OPENAI))],
        [Done(assistant(""))],
        [Done(assistant("retried answer"))],
    ]
    h = _Harness(db_engine, tmp_path, "avibe", scripts, session_id=bot.session_id, language="en")
    h.controller.vibe_agent_store = bots.store
    await h.agent.handle_message(request)

    expected = refusal_notice_text(SimpleNamespace(provider="openai", who=None, plural=False), "en")
    assert len(h.provider.requests) == 3
    assert end(db_engine, tid, "completed", "")
    assert h.controller.terminals[-1]["is_error"] is False

    refusal_rows = [row for row in _notices(owner, target_room) if row["metadata"].get("event") == "refusal_notice"]
    assert [row["text"] for row in refusal_rows] == [expected]
    assert [row for row in _notices(owner, other_room) if row["metadata"].get("event") == "refusal_notice"] == []
    assert [
        row["text"] for row in _notices(management_http("member"), target_room)
        if row["metadata"].get("event") == "refusal_notice"
    ] == [expected]
    assert not push.called

    # Subsequent input after the blank stop never repeats the refusal notice.
    send(owner, target_room, "Follow up after blank", key=f"blank_fu_{room_kind}")
    follow_delivery = wakes.pop()
    follow_tid = start(db_engine, [follow_delivery], tid=f"turn_blank_fu_{room_kind}")
    await h.agent.handle_message(_partner_request(bot, follow_delivery, follow_tid))
    assert end(db_engine, follow_tid, "completed", "retried answer")
    assert h.controller.terminals[-1]["is_error"] is False
    assert "BlankStopQuestion" not in repr(h.provider.requests[-1].messages)
    refusal_rows_after = [
        row for row in _notices(owner, target_room) if row["metadata"].get("event") == "refusal_notice"
    ]
    assert [row["text"] for row in refusal_rows_after] == [expected]


@pytest.mark.usefixtures("the_old_way")
async def test_ordinary_session_own_refusal_blank_stop_shows_one_notice_without_repeat(
    engine, session, tmp_path, published, monkeypatch  # noqa: F811
) -> None:
    push = Mock(return_value=True)
    monkeypatch.setattr(web_push_notifications, "maybe_notify_inbox_message", push)

    harness = _Harness(
        engine,
        tmp_path,
        "avibe",
        [
            [Done(_refusal(OPENAI))],
            [Done(_refusal(OPENAI))],
            [Done(assistant(""))],
            [Done(assistant("follow-up answer"))],
        ],
        language="en",
    )
    await harness.agent.handle_message(harness.request("BlankStopOrdinary"))

    expected = refusal_notice_text(SimpleNamespace(provider="openai", who=None, plural=False), "en")
    assert len(harness.provider.requests) == 3
    assert harness.controller.terminals[-1]["is_error"] is True
    [err_row] = harness.rows("error")
    assert err_row["content_text"] == error_text("empty_response", "en")
    refusal_rows = [
        row for row in harness.rows("notify")
        if json.loads(row["metadata_json"]).get("event") == "refusal_notice"
    ]
    assert [row["content_text"] for row in refusal_rows] == [expected]
    assert refusal_rows[0]["read_at"] is not None
    assert all(call.args[0]["type"] != "notify" for call in push.call_args_list)
    with engine.connect() as conn:
        assert messages_service.unread_counts_by_session(
            conn, topics=True, include_visible_bots=True, only_session=SESSION
        ).get(SESSION, 0) == 0

    await harness.agent.handle_message(harness.request("Follow up ordinary"))
    assert harness.controller.terminals[-1]["is_error"] is False
    assert "BlankStopOrdinary" not in repr(harness.provider.requests[-1].messages)
    refusal_rows_after = [
        row for row in harness.rows("notify")
        if json.loads(row["metadata_json"]).get("event") == "refusal_notice"
    ]
    assert [row["content_text"] for row in refusal_rows_after] == [expected]


@pytest.mark.parametrize("room_kind", ["main", "topic"])
async def test_own_refusal_changed_request_network_error_shows_one_notice_and_retry_does_not_repeat(
    talk, partner, management_http, tmp_path, published, monkeypatch, room_kind: str  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    topic_id = create(owner)
    target_room = bot.session_id if room_kind == "main" else topic_id
    other_room = topic_id if room_kind == "main" else bot.session_id

    send(owner, target_room, "NetErrQuestion", key=f"net_{room_kind}")
    delivery = wakes.pop()
    tid = start(db_engine, [delivery], tid=f"turn_net_{room_kind}")
    request = _partner_request(bot, delivery, tid)

    scripts = [
        [Done(_refusal(OPENAI))],
        [Done(_refusal(OPENAI))],
        [ProviderError("network", "connection reset", False)],
        [Done(assistant("retried after network"))],
    ]
    h = _Harness(db_engine, tmp_path, "avibe", scripts, session_id=bot.session_id, language="en")
    h.controller.vibe_agent_store = bots.store
    await h.agent.handle_message(request)
    assert end(db_engine, tid, "failed", error_text("network", "en"))

    expected = refusal_notice_text(SimpleNamespace(provider="openai", who=None, plural=False), "en")
    assert len(h.provider.requests) == 3
    assert h.controller.terminals[-1]["is_error"] is True

    # One quiet refusal notice stands in target_room (even for topic), separate from the network backend_failure.
    refusal_rows = [row for row in _notices(owner, target_room) if row["metadata"].get("event") == "refusal_notice"]
    assert [row["text"] for row in refusal_rows] == [expected]
    assert [row for row in _notices(owner, other_room) if row["metadata"].get("event") == "refusal_notice"] == []
    assert [
        row["text"] for row in _notices(management_http("member"), target_room)
        if row["metadata"].get("event") == "refusal_notice"
    ] == [expected]

    [fail_row] = [row for row in _notices(owner, bot.session_id) if row["metadata"].get("event") == "backend_failure"]
    resp = owner("POST", f"/api/sessions/{bot.session_id}/messages", payload={"retry_for": fail_row["id"]})
    assert resp.status_code in (200, 202), resp.text
    retry_delivery = wakes.pop()
    retry_tid = start(db_engine, [retry_delivery], tid=f"turn_net_retry_{room_kind}")
    retry_req = _partner_request(bot, retry_delivery, retry_tid)
    retry_req.context.platform_specific["vibey_source_turn_id"] = tid
    await h.agent.handle_message(retry_req)
    assert end(db_engine, retry_tid, "completed", "retried after network")

    assert h.controller.terminals[-1]["is_error"] is False
    assert "NetErrQuestion" not in repr(h.provider.requests[-1].messages)
    refusal_rows_after = [row for row in _notices(owner, target_room) if row["metadata"].get("event") == "refusal_notice"]
    assert [row["text"] for row in refusal_rows_after] == [expected]


@pytest.mark.parametrize("room_kind", ["main", "topic"])
@pytest.mark.parametrize("language", ["en", "zh"])
async def test_web_recovery_notice_binds_to_skipped_room_for_managers_without_ring_even_if_another_room_joins(
    talk, partner, management_http, tmp_path, published, monkeypatch, room_kind: str, language: str  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    topic_id = create(owner)
    other_topic = create(owner)
    target_room = bot.session_id if room_kind == "main" else topic_id
    other_room = topic_id if room_kind == "main" else bot.session_id
    push = Mock(return_value=True)
    monkeypatch.setattr(web_push_notifications, "maybe_notify_inbox_message", push)

    send(owner, target_room, "BlockedWebQuestion", key=f"web_{room_kind}_{language}")
    delivery = wakes.pop()
    tid = start(db_engine, [delivery], tid=f"turn_web_{room_kind}_{language}")

    scripts = [[Done(_refusal(OPENAI))], [Done(_refusal(OPENAI))], [Done(assistant("recovered"))]]
    h = _Harness(db_engine, tmp_path, "avibe", scripts, session_id=bot.session_id, language=language)
    h.controller.vibe_agent_store = bots.store

    # On the 3rd (recovery) attempt, accept a main-chat input into this topic Turn so
    # topic_only(tid) flips to False; notice binding to message_id must keep it in topic_id.
    if room_kind == "topic":
        real_stream = h.provider.stream
        calls = [0]

        def stream(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 3:
                native = h.controller.started[-1]
                with db_engine.begin() as conn:
                    d = store.insert_delivery(
                        conn,
                        delivery_id=store.new_delivery_id(),
                        session_id=bot.session_id,
                        priority="p1",
                        state="queued",
                        snapshot=store.message_snapshot(
                            scope_id=None,
                            session_id=bot.session_id,
                            platform="avibe",
                            author="user",
                            source="user",
                            text="Main chat joined",
                        ),
                        dispatch_text="Main chat joined",
                    )
                    assert store.open_steer_attempt(
                        conn, d["id"], expected_version=int(d["version"]),
                        turn_id=tid, attempt_id="att_join", expected_native_turn_id=native,
                    )
                    assert store.materialize_steer_acceptance(
                        conn, leader_delivery_id=d["id"], expected_attempt_id="att_join",
                        turn_id=tid, evidence={},
                    )
            return real_stream(*args, **kwargs)

        h.provider.stream = stream

    await h.agent.handle_message(_partner_request(bot, delivery, tid))
    assert end(db_engine, tid, "completed", "")

    expected = refusal_notice_text(SimpleNamespace(provider="openai", who=None, plural=False), language)
    assert h.controller.terminals[-1]["is_error"] is False
    assert not push.called

    # Stands where the skipped message stands; visible to owner AND managers; never moved to another room.
    for reader in (owner, management_http("member")):
        rows = _notices(reader, target_room)
        assert [row["text"] for row in rows] == [expected]
        assert rows[0]["metadata"]["event"] == "refusal_notice"
        assert _notices(reader, other_room) == []
        assert _notices(reader, other_topic) == []

    with db_engine.connect() as conn:
        for sid in (bot.session_id, topic_id):
            assert messages_service.unread_counts_by_session(
                conn, topics=True, include_visible_bots=True, only_session=sid
            ).get(sid, 0) == 0


@pytest.mark.parametrize("room_kind", ["main", "topic"])
@pytest.mark.parametrize("language", ["en", "zh"])
async def test_mixed_further_refusal_terminal_uses_plural_copy_once_in_existing_private_path(
    talk, partner, management_http, tmp_path, published, room_kind: str, language: str  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    topic_id = create(owner)
    other_topic = create(owner)
    target_room = bot.session_id if room_kind == "main" else topic_id

    h = _Harness(
        db_engine,
        tmp_path,
        "avibe",
        [[Done(_refusal(GEMINI))], [Done(_refusal(GEMINI))], [Done(_refusal(GEMINI))]],
        session_id=bot.session_id,
        language=language,
    )
    h.controller.vibe_agent_store = bots.store

    # Prior unanswered external Slack input in the same partner transcript makes the next user Turn mixed.
    prior_tid = f"turn_prior_{room_kind}_{language}"
    with db_engine.begin() as conn:
        ext = _slack_delivery(conn, bot.session_id, f"dlv_prior_{room_kind}_{language}", "MalloryPrior")
        store.claim_start_batch(
            conn, turn_id=prior_tid, session_id=bot.session_id, backend="vibey",
            deliveries=[ext], dispatch_text="MalloryPrior",
        )
        t_ext = store.get_turn(conn, prior_tid)
        assert store.bind_native_start(
            conn, prior_tid, expected_version=int(t_ext["version"]),
            runtime_key="runtime", runtime_turn_id=prior_tid, native_turn_id="native_prior",
        )
        assert store.materialize_start_acceptance(conn, turn_id=prior_tid, evidence={})
        ext_msg_id = store.get_delivery(conn, ext["id"])["message_id"]
    await h.agent.store.consume_input(bot.session_id, ext_msg_id, UserMessage((text("MalloryPrior"),)))
    assert end(db_engine, prior_tid, "failed", "prior")

    send(owner, target_room, "PrivateBlockedQuestion", key=f"mix_{room_kind}_{language}")
    delivery = wakes.pop()
    tid = start(db_engine, [delivery], tid=f"turn_mix_{room_kind}_{language}")

    await h.agent.handle_message(_partner_request(bot, delivery, tid))
    expected = refusal_notice_text(SimpleNamespace(provider="gemini", who=None, plural=True), language)
    old_copy = error_text("refusal", language)
    assert end(db_engine, tid, "failed", expected)

    assert len(h.provider.requests) == 3
    assert h.controller.terminals[-1]["is_error"] is True
    assert h.controller.terminal_errors[-1] == expected

    main_rows = [
        row for row in owner("GET", f"/api/sessions/{bot.session_id}/messages").get_json()["messages"]
        if not _is_topic_opened(row)
    ]
    main_notices = [row for row in main_rows if row["type"] == "notify"]
    assert len(main_notices) == 1
    assert main_notices[0]["text"] == f"❌ {expected}"
    assert old_copy not in main_notices[0]["text"]
    assert main_notices[0]["metadata"]["event"] == "backend_failure"
    if room_kind == "topic":
        assert "PrivateBlockedQuestion" not in repr(main_rows)
        assert main_notices[0]["metadata"].get("retry_owner_only") is True
        assert history(db_engine, topic_id) == [("user", "PrivateBlockedQuestion")]
    else:
        assert history(db_engine, topic_id) == []
    assert history(db_engine, other_topic) == []
    with db_engine.connect() as conn:
        topic_rows = conn.execute(select(messages.c.type).where(messages.c.session_id == topic_id)).scalars().all()
    assert "notify" not in topic_rows and "error" not in topic_rows


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("language", ["en", "zh"])
async def test_tool_result_alone_shows_no_notice_and_falls_back_to_existing_refusal_copy(
    engine, session, tmp_path, published, language: str  # noqa: F811
) -> None:
    call1 = ToolCallBlock("c1", "echo", {"text": "first"})
    call2 = ToolCallBlock("c2", "echo", {"text": "second"})
    harness = _Harness(
        engine,
        tmp_path,
        "telegram",
        [
            [Done(assistant("", calls=(call1,)))],
            [Done(_refusal())],
            [Done(_refusal())],
            [Done(assistant("recovered after tool"))],
            [Done(assistant("", calls=(call2,)))],
            [Done(_refusal())],
            [Done(_refusal())],
            [Done(_refusal())],
        ],
        language=language,
    )
    await harness.agent.handle_message(harness.request("run tool one"))
    await harness.agent.handle_message(harness.request("run tool two"))

    old_copy = error_text("refusal", language)
    assert harness.controller.im_client.sent[-1] == old_copy
    assert "recovered after tool" in harness.controller.im_client.sent
    assert [t["is_error"] for t in harness.controller.terminals] == [False, True]
    assert harness.controller.terminal_errors == [None, old_copy]
    assert harness.rows("notify") == []
    assert [row["content_text"] for row in harness.rows("error")] == [old_copy]


def test_missing_topic_or_delivery_for_topic_prefixed_input_never_falls_back_to_main(
    talk, partner  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, _bots = partner
    topic_id = create(owner)
    other_partner_topic = create(owner, "main")
    send(owner, topic_id, "orphan", key="k_orphan")
    dlv = wakes.pop()
    tid = start(db_engine, [dlv], tid="turn_orphan")
    with db_engine.begin() as conn:
        assert accept(conn, tid)
        orphan_msg_id = store.get_delivery(conn, dlv["id"])["message_id"]
        # Missing delivery for a topic:-prefixed message id must fail closed, never fall back to main.
        assert (
            resolve_destination(
                conn,
                session_id=bot.session_id,
                context_platform="avibe",
                skipped_message_id="topic:missing_msg",
                external=False,
            )
            is None
        )
        # A stale room mapping must not send to main, a missing topic or another partner's topic.
        for wrong_room in (bot.session_id, "top_deleted_room", other_partner_topic):
            conn.exec_driver_sql(
                "UPDATE message_deliveries SET room_id = ? WHERE id = ?",
                (wrong_room, dlv["id"]),
            )
            assert (
                resolve_destination(
                    conn,
                    session_id=bot.session_id,
                    context_platform="avibe",
                    skipped_message_id=orphan_msg_id,
                    external=False,
                )
                is None
            )
        # Missing message_id on a topic-started context must also fail closed.
        assert (
            resolve_destination(
                conn,
                session_id=bot.session_id,
                context_platform="avibe",
                context_delivery_id="topic:dlv_ctx",
                skipped_message_id=None,
                external=False,
            )
            is None
        )


def test_notice_stays_with_the_original_partner_even_if_the_topic_survives_removal(
    talk, partner  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    topic_id = create(owner)
    send(owner, topic_id, "retained", key="k_retained")
    delivery = wakes.pop()
    tid = start(db_engine, [delivery], tid="turn_retained")
    with db_engine.begin() as conn:
        assert accept(conn, tid)
        message_id = store.get_delivery(conn, delivery["id"])["message_id"]
        # A delivery from before room_id was recorded still identifies its topic by key.
        scope = f"avibe::channel::{topic_id}"
        conn.exec_driver_sql(
            "UPDATE message_deliveries SET room_id = NULL, dedupe_key = ? WHERE id = ?",
            (f"avibe:avibe:scope:{len(scope)}:{scope}:k_retained", delivery["id"]),
        )

    def destination():
        with db_engine.connect() as conn:
            return resolve_destination(
                conn, session_id=bot.session_id, context_platform="avibe",
                skipped_message_id=message_id, external=False,
            )

    assert end(db_engine, tid, "completed", "")
    assert destination().room_id == topic_id
    bots.remove_bot(bot.handle)
    assert destination() is None


def test_external_admin_origin_always_routes_to_partner_web_main_chat(
    talk, partner  # noqa: F811
) -> None:
    db_engine, _owner, _wakes = talk
    bot, _bots = partner
    with db_engine.begin() as conn:
        admin_ext = messages_service.append(
            conn,
            scope_id=None,
            session_id=bot.session_id,
            platform="avibe",
            author="harness",
            source="harness",
            message_type="harness",
            text="Admin Slack words",
            metadata={
                "scheduled_provenance": {
                    "platform_specific": {
                        "im_origin": {
                            "platform": "slack",
                            "sender_name": "Owner",
                            "sender_id": "U_OWNER",
                            "role": "admin",
                            "room": "slack::channel::C_EXT",
                        }
                    }
                }
            },
        )
        # Even if external=False or the active context were Slack, im_origin routes ONLY to Web main chat.
        dest = resolve_destination(
            conn,
            session_id=bot.session_id,
            context_platform="slack",
            context_scope_id=make_scope_id("slack", "channel", "C_EXT"),
            skipped_message_id=admin_ext["id"],
            external=False,
        )
        assert dest is not None and dest.room_id == bot.session_id and dest.platform == "avibe"


def test_direct_im_notice_requires_matching_platform_scope_and_thread(
    engine, session  # noqa: F811
) -> None:
    # Direct own IM chat: sends only when active context matches exact platform, scope, and thread.
    with engine.begin() as conn:
        scope_c1 = upsert_scope(conn, platform="telegram", scope_type="channel", native_id="C1", now=NOW)
        scope_c2 = make_scope_id("telegram", "channel", "C2")
        im_msg = messages_service.append(
            conn,
            scope_id=scope_c1,
            session_id=SESSION,
            platform="telegram",
            author="user",
            source="user",
            message_type="user",
            text="Direct telegram input",
            parent_native_message_id="thread-1",
        )
        matched = resolve_destination(
            conn,
            session_id=SESSION,
            context_platform="telegram",
            context_scope_id=scope_c1,
            context_thread_id="thread-1",
            skipped_message_id=im_msg["id"],
            external=False,
        )
        assert matched is not None and matched.platform == "telegram" and matched.scope_id == scope_c1
        assert (
            resolve_destination(
                conn,
                session_id=SESSION,
                context_platform="telegram",
                context_scope_id=scope_c2,
                context_thread_id="thread-1",
                skipped_message_id=im_msg["id"],
                external=False,
            )
            is None
        )
        assert (
            resolve_destination(
                conn,
                session_id=SESSION,
                context_platform="telegram",
                context_scope_id=scope_c1,
                context_thread_id="thread-2",
                skipped_message_id=im_msg["id"],
                external=False,
            )
            is None
        )
        assert (
            resolve_destination(
                conn,
                session_id=SESSION,
                context_platform="avibe",
                context_scope_id=None,
                context_thread_id=None,
                skipped_message_id=im_msg["id"],
                external=False,
            )
            is None
        )
