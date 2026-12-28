"""MESSAGE-DELIVERY-335: an IM send is tool activity, never a Web answer."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from sqlalchemy import event, select

from core.agent_core.ai.provider import Done
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import ToolCallBlock, UserMessage, text
from core.agent_core.tools.base import CallInstance, ToolContext, ToolResult
from core.bots import BotService
from core.handlers.im_delivery import RemovedBotNotice, reserve_bot_input
from core.im_input import admit_bot_im_input
from core.im_reply import Refused, destination, has_bound_room, parse_room
from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest
from core.session_turns import SessionTurnManager
from modules.agents.vibey.prompt import BOT_REPLY_RULE, FINAL_REPLY_RULE
from modules.agents.vibey.reply import ReplyTool
from modules.im import MessageContext
from modules.im.base import RoomNotBound, SendRejected
from storage import message_deliveries
from storage.models import agent_events, agents, scope_settings, session_envelopes
from storage.settings_service import upsert_scope
from tests.agent_core.fakes import FakeTool, assistant
from tests.test_vibey_agent import _Harness, _agent_store, _as_agent, _tool_turn, _turn, continuation_policy, engine, published, session  # noqa: F401


@pytest.fixture
def bot(engine, session):
    store = _agent_store(engine)
    try:
        yield BotService(store).create_bot(handle="research", display_name="Research"), store
    finally:
        store.close()


def bind(engine, room, *, handle="research", enabled=True, chat=""):
    platform, scope, native = room.split("::")
    now = "2026-12-15T00:00:00Z"
    settings = {"routing": {"bot_handle": handle}}
    if chat is not None:
        settings["dm_chat_id"] = chat
    with engine.begin() as conn:
        key = upsert_scope(conn, platform, scope, native, now=now)
        conn.execute(scope_settings.insert().values(
            scope_id=key, enabled=enabled, settings_version=1, created_at=now, updated_at=now,
            settings_json=json.dumps(settings),
            agent_name=None if handle else "agent",
        ))


def test_removed_bot_claim_uses_the_effective_binding_and_removal(engine, bot):
    from modules.im.base import FileAttachment
    from storage.models import media_objects, message_deliveries as deliveries, session_turns, state_meta

    service = BotService(bot[1])
    for room in ("telegram::channel::C", "telegram::thread::C/7", "telegram::user::A", "slack::channel::C"):
        bind(engine, room)
    service.remove_bot("research")

    def claim(mid, thread=None, *, dm=False, platform="telegram"):
        context = MessageContext("A", "D" if dm else "C", platform, thread, mid, {"is_dm": dm})
        return reserve_bot_input(context, "research", "not retained", "Pat", [
            FileAttachment("a", "text/plain", local_path="a"),
        ])

    first = claim("1", "8")
    assert first == RemovedBotNotice("Research")
    assert claim("2", "9") is claim("3") is None  # Both topics inherit the group.
    assert claim("4", "7") == claim("5", dm=True) == claim("6", platform="slack") == first
    assert claim("7", "7") is claim("8", dm=True) is claim("9", platform="slack") is None
    service.set_bot("research", display_name="Scholar")
    service.remove_bot("research")
    assert claim("10") == RemovedBotNotice("Scholar")
    assert claim("11") is None
    with engine.connect() as conn:
        for table in (deliveries, session_turns, media_objects):
            assert conn.execute(select(table).limit(1)).first() is None
        marks = conn.execute(select(state_meta.c.value_json).where(state_meta.c.key.startswith("im_removed_bot:")))
        values = [json.loads(mark) for mark in marks.scalars()]
        assert len(values) == 4 and all(handle == "research" for handle, _ in values)
        assert len({stamp for _, stamp in values}) == 2


def test_removed_bot_claim_only_after_authorization(engine, bot):
    bind(engine, "slack::channel::C")
    with engine.begin() as conn:
        conn.execute(scope_settings.update().where(scope_settings.c.scope_id == "slack::channel::C").values(
            settings_json=json.dumps({"routing": {"bot_handle": "research"}, "require_bind": True})))
    BotService(bot[1]).remove_bot("research")
    context = MessageContext("A", "C", "slack", None, "M")
    assert reserve_bot_input(context, "research", "hello", "Pat", []) is None
    bind(engine, "slack::user::A")
    assert reserve_bot_input(context, "research", "hello", "Pat", []) is not None


@pytest.mark.parametrize("state", ["disabled", "archived", "hidden", "missing_record", "rebound"])
def test_removed_bot_claim_fails_closed(engine, bot, state):
    from storage.models import agent_sessions

    research, store = bot
    bind(engine, "slack::channel::C", handle="other" if state == "rebound" else "research")
    if state != "disabled":
        BotService(store).remove_bot("research")
    with engine.begin() as conn:
        if state == "hidden":
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == research.session_id).values(
                visibility="background"))
        elif state != "rebound":
            changes = {"disabled": {"enabled": False}, "archived": {"archived_at": "today"},
                       "missing_record": {"metadata_json": "{}"}}
            conn.execute(agents.update().where(agents.c.id == research.agent.id).values(**changes[state]))
    context = MessageContext("A", "C", "slack", None, "M")
    assert reserve_bot_input(context, "research", "hello", "Pat", []) is None


def test_removed_bot_claim_rollback_cannot_escape_as_a_notice(engine, bot):
    from sqlalchemy.exc import IntegrityError

    bind(engine, "slack::channel::C")
    BotService(bot[1]).remove_bot("research")
    context = MessageContext("A", "C", "slack", None, "M")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER refuse_mark AFTER INSERT ON state_meta "
                             "BEGIN SELECT RAISE(ABORT, 'mark refused'); END")
    # The existing IM error boundary logs the failure without sending anything.
    with pytest.raises(IntegrityError, match="mark refused"):
        reserve_bot_input(context, "research", "hello", "Pat", [])
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER refuse_mark")
    assert reserve_bot_input(context, "research", "again", "Pat", []) == RemovedBotNotice("Research")


def test_removed_bot_claim_looks_up_only_the_retained_home(engine, bot, monkeypatch):
    bind(engine, "slack::channel::C")
    monkeypatch.setattr("core.handlers.im_delivery.get_cached_sqlite_engine", lambda: engine)
    lookups = []

    def capture(conn, cursor, sql, args, *rest):
        if sql.startswith("SELECT agents.metadata_json"):
            lookups.append((sql, args))

    context = MessageContext("A", "C", "slack", None, "M")
    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert isinstance(reserve_bot_input(context, "research", "hello", "Pat", []), dict)
        assert not lookups
        BotService(bot[1]).remove_bot("research")
        lookups.clear()
        context.message_id = "M2"
        assert reserve_bot_input(context, "research", "again", "Pat", []) == RemovedBotNotice("Research")
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    [(sql, args)] = lookups
    with engine.connect() as conn:
        plan = [row[-1] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args)]
    for table in ("agent_sessions", "agents"):
        assert any(f"SEARCH {table} " in step and "(id=?)" in step for step in plan), plan


def test_removed_bot_claim_single_winner(engine, bot):
    from concurrent.futures import ThreadPoolExecutor

    bind(engine, "slack::channel::C")
    BotService(bot[1]).remove_bot("research")

    def claim(mid):
        return reserve_bot_input(MessageContext("A", "C", "slack", None, mid), "research", "hello", "Pat", [])

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(result is not None for result in pool.map(claim, ["M1", "M2"])) == 1


def test_authorization_uses_exact_live_scope(engine, bot):
    research, _ = bot
    def resolve(room):
        return destination(engine, research.session_id, parse_room(room), None)

    bind(engine, "telegram::channel::C")
    bind(engine, "telegram::thread::C/1", handle="other")
    bind(engine, "telegram::thread::C/9", handle=None)
    bind(engine, "slack::user::A", chat="D")
    bind(engine, "slack::user::B", chat="D2", enabled=False)
    bind(engine, "slack::user::C", chat=None)
    bind(engine, "wechat::user::A", chat="other")
    bind(engine, "wechat::user::B", chat=None, enabled=False)
    bind(engine, "wechat::user::C", chat=None, handle="other")
    assert resolve("telegram::channel::C::thread::8").thread_id == "8"
    assert resolve("slack::user::A").channel_id == "D"
    bind(engine, "telegram::user::A", chat="other")
    for room in ("telegram::user::A", "telegram::channel::C", "telegram::channel::C::thread::1", "telegram::channel::C::thread::9",
                 "wechat::user::A", "wechat::user::B", "wechat::user::C",
                 "slack::channel::A", "slack::channel::A::thread::T", "slack::user::B", "slack::user::C"):
        with pytest.raises(Refused, match="not_bound"):
            resolve(room)
    for room in ("C", " slack::user::A", "slack::user::A::thread::", "telegram::channel::C::thread::01", "avibe::user::A",
                 "avibe::channel::top_" + "0" * 26):  # A room of the first topics, still in a partner's memory.
        with pytest.raises(Refused, match="invalid_room"):
            resolve(room)
    with engine.begin() as conn:
        conn.execute(agents.update().where(agents.c.id == research.agent.id).values(archived_at="today"))
    with pytest.raises(Refused, match="bot_unavailable"):
        resolve("slack::user::A")


@pytest.mark.parametrize("dm", [False, True], ids=["channel", "dm-without-chat-id"])
@pytest.mark.parametrize("steer", [False, True], ids=["start", "steer"])
def test_merged_im_witness_checks_the_later_room_and_message_together(engine, bot, steer, dm):
    sid = bot[0].session_id
    scope = "lark::user::A" if dm else "lark::channel::C2"
    bind(engine, scope)
    with engine.begin() as conn:
        def admit(channel, thread, mid):
            context = MessageContext("A", channel, "lark", thread, mid, {"is_dm": dm and channel == "C2"})
            return admit_bot_im_input(conn, context, session_id=sid, sender_name="Pat", text="hi").delivery

        start = [admit("C0", "T0", "M0")] if steer else [admit("C1", "T1", "M1"), admit("C2", "T2", "M2")]
        message_deliveries.claim_start_batch(
            conn, turn_id="turn_im", session_id=sid, backend="vibey", deliveries=start, dispatch_text="hi",
        )
        turn = message_deliveries.get_turn(conn, "turn_im")
        assert message_deliveries.bind_native_start(
            conn, "turn_im", expected_version=turn["version"], runtime_key="runtime",
            runtime_turn_id="turn_im", native_turn_id="native",
        )
        accepted = message_deliveries.materialize_start_acceptance(conn, turn_id="turn_im", evidence={})
        if steer:
            batch = [admit("C1", "T1", "M1"), admit("C2", "T2", "M2")]
            assert message_deliveries.open_steer_attempt_batch(
                conn, deliveries=batch, turn_id="turn_im", attempt_id="att_im", expected_native_turn_id="native",
            )
            accepted = message_deliveries.materialize_steer_acceptance(
                conn, leader_delivery_id=batch[0]["id"], expected_attempt_id="att_im", turn_id="turn_im", evidence={},
            )
        first, later = accepted
        assert first["message_id"] == later["message_id"] and later["snapshot_json"] is None
    room = parse_room(scope + "::thread::T2")
    target = destination(engine, sid, room, "M2")
    assert (target.channel_id, target.thread_id) == ("C2", "T2")
    with pytest.raises(Refused, match="unknown_reply_to"):
        destination(engine, sid, room, "M1")


@pytest.fixture
async def send(bot, engine, tmp_path, published):
    research, _ = bot
    sid = research.session_id
    h = _Harness(engine, tmp_path, "avibe", [], session_id=sid)
    client = SimpleNamespace(send_message=AsyncMock(return_value="out"), format_markdown=lambda value: value)
    h.controller.im_clients = {"avibe": h.controller.im_client}
    h.controller.im_clients.update({name: client for name in ("slack", "telegram", "lark", "wechat", "discord")})
    h.controller.is_im_transport_ready = lambda _: True
    call = ToolCallBlock("call1", "reply", {"room": "discord::channel::C", "text": "hi"})
    request = h.request("original")
    h.controller._native_start(request.context)
    h.agent.store.bind_agent(sid, None, turn_id=_turn(request.context))
    await h.agent.store.consume_input(sid, request.context.platform_specific["delivery_id"], UserMessage((text("original"),)))
    entry = await h.agent.store.append_response(sid, assistant("", calls=(call,)), final=False)
    instance = CallInstance(sid, entry.row_id, entry.context_seq, call.id)
    ctx = ToolContext(sid, call.id, instance, str(tmp_path), {}, CancelToken())

    async def invoke(room, body="hi", **kw):
        tool = ReplyTool(h.controller, engine, sid, lambda: True)
        result = await tool.execute({"room": room, "text": body, **kw}, ctx)
        assert not result.details
        return json.loads(result.content[0].text)
    invoke.harness = h
    return invoke, client, h.controller


async def test_reply_tool_strips_a_declaration_without_mirroring_it(send, engine, bot):
    invoke, client, _ = send
    room = "discord::channel::C"
    bind(engine, room)
    receipt = await invoke(room, "Please answer.\n<envelope subject=\"Need a decision\" expects=\"reply\" when=\"today\"/>")
    assert receipt["ok"]
    assert client.send_message.await_args.args[1] == "Please answer."
    with engine.connect() as conn:
        assert conn.execute(select(session_envelopes)).first() is None


async def test_reply_tool_refuses_envelope_only_closure_and_leaves_malformed_markup_visible(send, engine, bot):
    invoke, client, _ = send
    harness = invoke.harness
    room = "discord::channel::C"
    bind(engine, room)
    with engine.begin() as conn:
        conn.execute(session_envelopes.insert().values(message_id='old', session_id=bot[0].session_id,
                                                       subject='Need a decision', subject_key='need a decision',
                                                       expects='reply', when_='today', created_at='2026-01-01'))
    await invoke(room, "Initial question.\n<envelope closes=\"Need a decision\"/>")
    sent_before = client.send_message.await_count

    async def invoke_new(body, call_id):
        block = ToolCallBlock(call_id, "reply", {"room": room, "text": body})
        entry = await harness.agent.store.append_response(bot[0].session_id, assistant("", calls=(block,)), final=False)
        instance = CallInstance(bot[0].session_id, entry.row_id, entry.context_seq, call_id)
        ctx = ToolContext(bot[0].session_id, call_id, instance, str(harness.tmp_path), {}, CancelToken())
        return await ReplyTool(harness.controller, engine, bot[0].session_id, lambda: True).execute(
            {"room": room, "text": body}, ctx
        )

    closed = await invoke_new('<envelope closes="Need a decision"/>', "close")
    assert json.loads(closed.content[0].text)['code'] == 'unsupported'
    assert client.send_message.await_count == sent_before
    malformed = await invoke_new('Visible <envelope subject="broken"', "malformed")
    malformed_receipt = json.loads(malformed.content[0].text)
    assert malformed_receipt["ok"]
    assert client.send_message.await_args.args[1] == 'Visible <envelope subject="broken"'
    with engine.connect() as conn:
        assert conn.execute(select(session_envelopes.c.message_id, session_envelopes.c.closed_at)).one() == ('old', None)


async def test_restart_recovers_adapter_receipt_without_a_second_send(send, engine, bot):
    invoke, client, _ = send
    room = "discord::channel::C"
    bind(engine, room)
    assert (await invoke(room))["ok"]  # Stop after tool execution, before result append.
    h = invoke.harness
    h.new_agent()
    await h.agent.recover_runtime_state()
    rows = await h.agent.store.load(bot[0].session_id)
    [result] = [row.message for row in rows if row.kind == "tool_result"]
    assert not result.is_error
    assert json.loads(result.content[0].text) == {"ok": True, "room": room, "message_id": "out"}
    client.send_message.assert_awaited_once()


@pytest.mark.parametrize("platform", ["slack", "lark"])
@pytest.mark.parametrize("thread,parent,applied", [(None, "123", True), ("123", "123", True), ("100", "100", False)])
async def test_reply_receipt_matches_native_thread_parent(send, engine, bot, platform, thread, parent, applied):
    from config.v2_config import LarkConfig, SlackConfig
    from modules.im.feishu import FeishuBot
    from modules.im.slack import SlackBot

    invoke, _, controller = send
    if platform == "slack":
        client = SlackBot(SlackConfig(bot_token="xoxb-test"))
        client._ensure_clients = lambda: None
        post = AsyncMock(return_value={"ts": "out"})
        client.web_client = SimpleNamespace(chat_postMessage=post)
    else:
        client = FeishuBot(LarkConfig(app_id="app-id", app_secret="app-secret"))
        post = AsyncMock(return_value=SimpleNamespace(success=lambda: True, data={"message_id": "out"}))
        client._api = SimpleNamespace(reply_message=post)
    controller.im_clients[platform] = client
    dm = platform == "lark"
    scope = f"{platform}::user::A" if dm else f"{platform}::channel::C"
    room = scope + (f"::thread::{thread}" if thread else "")
    channel = "D" if dm else "C"
    bind(engine, scope, chat=channel)
    context = MessageContext("A", channel, platform, thread, "123", {"is_dm": dm})
    with engine.begin() as conn:
        admit_bot_im_input(conn, context, session_id=bot[0].session_id, sender_name="A", text="hello")
    receipt = await invoke(room, reply_to="123")
    post.assert_awaited_once()
    if platform == "slack":
        assert post.await_args.kwargs["channel"] == channel
        assert post.await_args.kwargs["thread_ts"] == parent
    else:
        assert post.await_args.args[0] == parent
        assert post.await_args.kwargs["reply_in_thread"] is True
    assert receipt == {"ok": True, "room": room, "message_id": "out", "reply_to_applied": applied, "threaded": True}


async def test_telegram_reply_targets_message_within_topic(send, engine, bot, monkeypatch):
    from config.v2_config import TelegramConfig
    from modules.im.telegram import TelegramBot, telegram_api

    invoke, _, controller = send
    controller.im_clients["telegram"] = TelegramBot(TelegramConfig(bot_token="123456:test-token"))
    post = AsyncMock(return_value={"result": {"message_id": 456}})
    monkeypatch.setattr(telegram_api, "call_api", post)
    bind(engine, "telegram::channel::C")
    room = "telegram::channel::C::thread::7"
    with engine.begin() as conn:
        context = MessageContext("A", "C", "telegram", "7", "123")
        admit_bot_im_input(conn, context, session_id=bot[0].session_id, sender_name="A", text="hello")
    receipt = await invoke(room, reply_to="123")
    assert receipt == {"ok": True, "room": room, "message_id": "456", "reply_to_applied": True}
    payload = post.await_args.args[2]
    assert payload["chat_id"] == "C" and payload["message_thread_id"] == 7
    assert payload["reply_parameters"] == {"message_id": 123}


@pytest.mark.parametrize("platform,channel", [("slack", "D1"), ("discord", "123"), ("lark", "oc_1"), ("telegram", "A")])
async def test_missing_dm_chat_uses_only_latest_admitted_dm(send, engine, bot, platform, channel):
    invoke, client, _ = send
    sid = bot[0].session_id
    room = f"{platform}::user::A"
    bind(engine, room)
    bind(engine, f"{platform}::user::B")
    bind(engine, f"{platform}::user::C", enabled=False)

    def admit(user, chat, mid, *, dm=True, thread=None):
        context = MessageContext(user, chat, platform, thread, mid, {"is_dm": dm})
        with engine.begin() as conn:
            admit_bot_im_input(conn, context, session_id=sid, sender_name=user, text="hello")

    admit("B", "other", "1")
    admit("A", "group", "2", dm=False)
    admit("C", "C", "3")
    for user in ("A", "C"):
        with pytest.raises(Refused, match="not_bound"):
            destination(engine, sid, parse_room(f"{platform}::user::{user}"), None)
    admit("A", "old", "99")
    admit("A", channel, "4", thread="T" if platform in {"slack", "lark"} else None)
    admit("A", "old", "99")  # A retry must not rewind the address.
    admit("B", "other", "5")
    assert (await invoke(room))["ok"]
    target = client.send_message.await_args.args[0]
    assert (target.user_id, target.channel_id) == ("A", channel)


def test_lark_dm_stored_chat_cannot_be_overridden_by_a_different_native_parent(engine, bot):
    sid = bot[0].session_id
    bind(engine, "lark::user::A", chat="stored")
    with engine.begin() as conn:
        context = MessageContext("A", "other", "lark", None, "M", {"is_dm": True})
        admit_bot_im_input(conn, context, session_id=sid, sender_name="A", text="hello")
    room = parse_room("lark::user::A")
    assert destination(engine, sid, room, None).channel_id == "stored"
    with pytest.raises(Refused, match="not_bound"):
        destination(engine, sid, room, "M")


async def test_legacy_wechat_dm_without_chat_id_uses_bound_recipient(send, engine):
    invoke, client, _ = send
    room = "wechat::user::wx-user"
    bind(engine, room, chat=None)
    assert (await invoke(room))["ok"]
    target = client.send_message.await_args.args[0]
    assert target.user_id == target.channel_id == "wx-user"


@pytest.mark.parametrize("room,channel", [("discord::channel::C", "C"), ("wechat::user::A", "A")])
async def test_room_only_send_does_not_claim_a_reply(send, engine, room, channel):
    invoke, client, _ = send
    bind(engine, room, chat=channel)
    receipt = await invoke(room, reply_to="123")
    assert receipt == {"ok": True, "room": room, "message_id": "out", "reply_to_applied": False}
    assert client.send_message.await_args.args[0].channel_id == channel
    assert client.send_message.await_args.kwargs["reply_to"] is None


@pytest.mark.parametrize("error,code", [
    (TimeoutError(), "uncertain"), (SendRejected("rate limit"), "failed"), (None, None),
    (aiohttp.ServerDisconnectedError(), "uncertain"), (aiohttp.ClientOSError(), "uncertain"),
    (aiohttp.ClientPayloadError(), "uncertain"), (aiohttp.ContentTypeError(None, ()), "uncertain"),
    (json.JSONDecodeError("invalid response", "", 0), "uncertain"),
    (aiohttp.ClientResponseError(None, (), status=502), "uncertain"),
    (RuntimeError("ilink/bot/sendmessage HTTP 504"), "uncertain"),
    (aiohttp.ClientResponseError(None, (), status=429, message="rate limit"), "failed"),
])
async def test_one_call_even_on_timeout_or_concurrent_retry(send, engine, error, code):
    invoke, client, _ = send
    room = "slack::user::A"
    bind(engine, room, chat="D")
    client.send_message.side_effect = error
    await asyncio.gather(invoke(room), invoke(room))
    receipt = await invoke(room)
    assert receipt.get("code") == code and receipt["ok"] is (code is None)
    if code == "failed":
        assert receipt["reason"] == "rate limit"
    client.send_message.assert_awaited_once()
    assert client.send_message.await_args.args[0].channel_id == "D"


@pytest.mark.parametrize("room,kwargs,code", [
    (123, {}, "invalid_room"),
    ("lark::channel::C", {"body": 123}, "unsupported"),
    ("lark::channel::C", {"reply_to": 123}, "unknown_reply_to"),
    ("lark::channel::C::thread::other", {}, "unknown_thread"),
    ("lark::channel::C", {"reply_to": "other"}, "unknown_reply_to"),
    ("lark::channel::C", {"body": "hi\n---\n[OK] | [Cancel]"}, "unsupported"),
    ("lark::channel::C", {"body": "[report](file:///tmp/report.txt)\n---\n[OK] | [Cancel]"}, "unsupported"),
    ("lark::channel::C", {"body": "Enter it here: $<openAiKey>"}, "unsupported"),
    ('lark::channel::C', {'body': '<envelope subject="Unsent"/>'}, 'unsupported'),
    ('lark::channel::C', {'body': '<envelope subject="Unsent" closes="Old"/>'}, 'unsupported'),
    ('lark::channel::C', {'body': 'Hi<silent>private</silent>\n<envelope subject="Unsent"/>'}, 'unsupported'),
    ("lark::channel::C", {}, "platform_unavailable"),
])
async def test_no_fallback(send, engine, room, kwargs, code):
    invoke, client, controller = send
    bind(engine, "lark::channel::C")
    controller.is_im_transport_ready = lambda _: False
    assert (await invoke(room, **kwargs))["code"] == code
    client.send_message.assert_not_awaited()


@pytest.mark.parametrize("platform,body", [("discord", "a" * 1901), ("wechat", "中" * 634)])
async def test_platform_limits_and_recheck_between_parts(send, engine, platform, body):
    invoke, client, _ = send
    room = "wechat::user::A" if platform == "wechat" else "discord::channel::C"
    bind(engine, room, chat="A")
    async def send_part(target, part, **kwargs):
        assert len(part.encode() if platform == "wechat" else part) <= 1900
        if platform == "discord":
            with engine.begin() as conn:
                conn.execute(scope_settings.update().where(scope_settings.c.scope_id == room).values(enabled=False))
        return "wc-1" if platform == "wechat" else "out"
    client.send_message.side_effect = send_part
    receipt = await invoke(room, body)
    if platform == "discord":
        assert receipt == {"ok": False, "code": "not_bound", "message_id": "out", "parts_sent": 1}
        client.send_message.assert_awaited_once()
    else:
        assert receipt["parts"] == 2 and receipt["message_id_native"] is False


@pytest.mark.parametrize("web", [False, True])
async def test_im_call_does_not_pay_web_debt(engine, bot, tmp_path, published, continuation_policy, web):
    research, store = bot
    continuation_policy(initial_delay_s=0)
    room = "discord::channel::C"
    bind(engine, room)
    call = ToolCallBlock("call1", "reply", {"room": room, "text": "room answer"})
    # Explicit <silent> is honored without forced retry on both IM and Web turns,
    # while turn_last_reply remains empty because the IM reply tool does not count as a Web reply.
    scripts = [[Done(assistant("", calls=(call,)))], [Done(assistant("<silent>done</silent>"))]]
    h = _Harness(engine, tmp_path, "avibe", scripts, session_id=research.session_id)
    h.controller.vibe_agent_store = store
    send = AsyncMock(return_value="out")
    h.controller.im_clients = {"avibe": h.controller.im_client, "discord": SimpleNamespace(send_message=send)}
    h.controller.is_im_transport_ready = lambda _: True
    request = h.request("please answer") if web else h.request("[Harness: IM discord]", author="harness", message_kind="unknown")
    _as_agent(request, research.agent)
    request.working_path = str(research.directory)
    await h.agent.handle_message(request)
    send.assert_awaited_once()
    assert [r["content_text"] for r in h.rows("result")] == []
    assert len(h.provider.requests) == 2
    assert not h.controller.terminals[-1]["is_error"]
    with engine.connect() as conn:
        assert not message_deliveries.turn_last_reply(conn, _turn(request.context))


async def test_im_call_followed_by_blank_stop_still_recovers_web_answer(engine, bot, tmp_path, published, continuation_policy):
    research, store = bot
    continuation_policy(initial_delay_s=0)
    room = "discord::channel::C"
    bind(engine, room)
    call = ToolCallBlock("call1", "reply", {"room": room, "text": "room answer"})
    scripts = [
        [Done(assistant("", calls=(call,)))],
        [Done(assistant(""))],
        [Done(assistant("Web answer"))],
    ]
    h = _Harness(engine, tmp_path, "avibe", scripts, session_id=research.session_id)
    h.controller.vibe_agent_store = store
    send = AsyncMock(return_value="out")
    h.controller.im_clients = {"avibe": h.controller.im_client, "discord": SimpleNamespace(send_message=send)}
    h.controller.is_im_transport_ready = lambda _: True
    request = h.request("please answer")
    _as_agent(request, research.agent)
    request.working_path = str(research.directory)
    await h.agent.handle_message(request)
    send.assert_awaited_once()
    assert [r["content_text"] for r in h.rows("result")] == ["Web answer"]
    assert len(h.provider.requests) == 3
    assert not h.controller.terminals[-1]["is_error"]


def test_reply_offer_checks_the_live_bot_and_only_its_enabled_settings(engine, bot):
    research, store = bot
    sid = research.session_id
    bind(engine, "slack::channel::C", handle="other")
    bind(engine, "telegram::thread::G/2", enabled=False)
    bind(engine, "discord::channel::C", handle=None)
    bind(engine, "slack::user::A", chat="D")
    with engine.begin() as conn:
        # Even a stale Bot handle on an Agent route cannot enable reply.
        conn.execute(scope_settings.update().where(scope_settings.c.scope_id == "slack::user::A").values(agent_name="pm"))
    assert not has_bound_room(engine, sid)
    bind(engine, "wechat::user::B", chat=None)
    BotService(store).update_bot("research", display_name="Renamed")
    assert has_bound_room(engine, sid)
    from core.im_reply import bound_room_counts

    bind(engine, "telegram::channel::G")
    bind(engine, "telegram::thread::G/3")
    def counts():
        with engine.connect() as conn:
            return bound_room_counts(conn, ["research"])["research"]

    # Only an explicit enabled topic counts separately from its group.
    assert counts() == {"groups": 2, "direct": 1}
    with engine.begin() as conn:
        conn.execute(agents.update().where(agents.c.id == research.agent.id).values(archived_at="today"))
    assert not has_bound_room(engine, sid)
    assert counts() == {"groups": 2, "direct": 1}


def test_reply_offer_searches_settings_by_room_key(engine, bot):
    statements = []

    def capture(conn, cursor, sql, params, context, many):
        if "scope_settings" in sql:
            statements.append((sql, params))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert not has_bound_room(engine, bot[0].session_id)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    [(sql, params)] = statements
    with engine.connect() as conn:
        plan = [r[-1] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
    assert any("SEARCH scope_settings" in step and "scope_id" in step for step in plan), plan
    assert not any("SCAN scope_settings" in step for step in plan), plan


async def test_reply_prefix_changes_only_on_first_and_last_binding(engine, bot, tmp_path, published):
    research, store = bot
    sid = research.session_id
    room = "slack::channel::C"

    async def bind_during_turn(request, cancel):
        bind(engine, room)
        yield Done(assistant("", calls=(ToolCallBlock("call1", "echo", {}),)))

    h = _Harness(engine, tmp_path, "avibe", [bind_during_turn, *[[Done(assistant("ok"))] for _ in range(6)]],
                 session_id=sid)
    h.controller.vibe_agent_store = store

    async def run():
        request = _as_agent(h.request("hello"), research.agent)
        request.working_path = str(research.directory)
        await h.agent.handle_message(request)
        return h.agent.prompt_snapshots.load(sid).snapshot.prefix.revision

    off = await run()
    assert len(h.provider.requests) == 2  # Both requests keep the tools from Turn start.
    on = await run()
    assert on != off
    bind(engine, "telegram::thread::G/7")
    assert await run() == on
    with engine.begin() as conn:
        conn.execute(scope_settings.delete().where(scope_settings.c.scope_id == room))
    assert await run() == on
    with engine.begin() as conn:
        conn.execute(scope_settings.update().where(scope_settings.c.scope_id == "telegram::thread::G/7").values(enabled=False))
    assert await run() == off
    assert await run() == off
    for sent, enabled in zip(h.provider.requests, (False, False, True, True, True, False, False), strict=True):
        assert ("reply" in {tool.name for tool in sent.tools}) == enabled
        rule = BOT_REPLY_RULE if enabled else FINAL_REPLY_RULE
        assert f"- {rule}" in sent.system.splitlines()
    with engine.connect() as conn:
        events = conn.scalars(select(agent_events.c.content_json).where(
            agent_events.c.session_id == sid, agent_events.c.event_type == "prompt.applied",
        ))
        assert sorted(json.loads(body)["reason"] for body in events) == ["session_start", "tier1", "tier1"]


@pytest.mark.parametrize("source, bound_at_start", [("im", False), ("im", True), ("user", False), ("harness", False)])
async def test_only_bot_im_needs_a_turn_with_reply(engine, bot, tmp_path, published, source, bound_at_start):
    """MESSAGE-DELIVERY-339: a refused IM steer waits in P3; Web and other Harness inputs still steer."""
    research, store = bot
    sid = research.session_id
    room = "slack::channel::C"
    if bound_at_start:
        bind(engine, room)
    started, release = asyncio.Event(), asyncio.Event()

    async def wait_for_steer(arguments, ctx):
        started.set()
        await release.wait()
        return ToolResult((text("done"),))

    h = _Harness(engine, tmp_path, "avibe", [*_tool_turn(), [Done(assistant("done"))]],
                 tools=[FakeTool(execute=wait_for_steer)], session_id=sid)
    h.controller.vibe_agent_store = store
    owner = SessionTurnManager(h.controller)
    owner._engine = engine
    request = _as_agent(h.request("Web question"), research.agent)
    request.working_path = str(research.directory)
    turn = _turn(request.context)
    running = asyncio.create_task(h.agent.handle_message(request))
    try:
        await asyncio.wait_for(started.wait(), 5)
        native = h.controller.started[0]
        if source == "im":
            if not bound_at_start:
                bind(engine, room)
            row = reserve_bot_input(MessageContext("A", "C", "slack", None, "M"), "research", "hello", "Pat", [])
            assert row and row["session_id"] == sid
            delivery, attempt, body = row["id"], "att_im", row["dispatch_text"]
            with engine.begin() as conn:
                assert message_deliveries.open_steer_attempt(
                    conn, delivery, expected_version=row["version"], turn_id=turn, attempt_id=attempt,
                    expected_native_turn_id=native,
                )
        else:
            body = "[Harness: IM slack] just text"
            delivery, attempt = h.open_steer(body, turn, native, author=source)
        receipt = await h.agent.steer_active_turn(
            SteerRequest(sid, turn, native, body, attempt_id=attempt),
            ActiveSteerTarget("runtime", turn, request.context, request, h.agent),
        )
        result = await owner._finish_steer(delivery, receipt, context=None, expected_attempt_id=attempt)
    finally:
        release.set()
        await asyncio.wait_for(running, 10)
    inputs = [row.row_id for row in await h.context_rows() if row.kind == "input"]
    if source != "im" or bound_at_start:
        assert receipt.outcome is SteerOutcome.ACCEPTED and result.admission == "steered"
        assert inputs.count(delivery) == 1
        return
    assert receipt.outcome is SteerOutcome.REFUSED and result.state == "queued"
    assert delivery not in inputs
    with engine.connect() as conn:
        assert message_deliveries.get_delivery(conn, delivery)["priority"] == "p3"
    queued = _as_agent(h.request(body, queued_id=delivery), research.agent)
    queued.working_path = str(research.directory)
    await h.agent.handle_message(queued)
    first, second, fresh = h.provider.requests
    assert all(BOT_REPLY_RULE not in req.system for req in (first, second))
    assert BOT_REPLY_RULE in fresh.system and "reply" in {tool.name for tool in fresh.tools}
    assert [row.row_id for row in await h.context_rows() if row.kind == "input"].count(delivery) == 1


async def test_ordinary_session_has_no_room_tool(engine, session, bot, published, tmp_path):
    bind(engine, "slack::channel::C")
    h = _Harness(engine, tmp_path, "avibe", [[Done(assistant("answer"))]])
    delegated = _as_agent(h.request("question"), bot[0].agent)
    await h.agent.handle_message(delegated)
    [request] = h.provider.requests
    assert "reply" not in {tool.name for tool in request.tools}


@pytest.mark.parametrize("parent", [None, "999"])
async def test_discord_never_redirects_an_exact_thread(monkeypatch, parent):
    import modules.im.discord as adapter
    from tests.test_discord_indicator_target import _Thread, _TextChannel, _bot

    monkeypatch.setattr(adapter.discord, "Thread", _Thread)
    channel = _TextChannel("100")
    channel.send = AsyncMock()
    thread = _Thread("101", parent=_TextChannel(parent))
    thread.send = AsyncMock()
    client = _bot({"100": channel, "101": thread if parent else None})
    context = MessageContext("", "100", "discord", "101", platform_specific={"exact_room": True})
    with pytest.raises(RuntimeError, match="Discord (thread|channel)"):
        await client.send_message(context, "hello")
    channel.send.assert_not_awaited()
    thread.send.assert_not_awaited()


@pytest.mark.parametrize("recovered", [False, True], ids=["down", "reconnected"])
async def test_lark_room_reply_follows_receiver_health(send, engine, monkeypatch, recovered):
    """MESSAGE-DELIVERY-335: a fresh tool call uses the live Lark transport gate."""
    from tests.feishu_fake import FakeFeishu, supervised_adapter

    invoke, client, controller = send
    room = "lark::channel::C"
    bind(engine, room)
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setattr("modules.im.feishu._RECONNECT_GRACE_SECONDS", 0.1)
    fake = FakeFeishu().start()
    try:
        with supervised_adapter(fake) as multi:
            controller.is_im_transport_ready = multi.is_transport_ready
            fake.wait_until(lambda: multi.is_transport_ready("lark"))
            fake.endpoint_code = 1  # temporarily busy
            fake.drop_connection()
            fake.wait_until(lambda: not multi.is_transport_ready("lark"), timeout=3)
            if recovered:
                fake.endpoint_code = 0
                fake.wait_until(lambda: multi.is_transport_ready("lark"))
                assert (await invoke(room))["ok"]
                client.send_message.assert_awaited_once()
            else:
                assert await invoke(room) == {"ok": False, "code": "platform_unavailable"}
                client.send_message.assert_not_awaited()
    finally:
        fake.close()


async def test_lark_no_broadcast_mentions(send, engine):
    invoke, client, _ = send
    room = "lark::channel::C"
    bind(engine, room)
    person = '<at id="ou_1"></at>'
    assert (await invoke(room, '<at id=all></at> <at id="all"></at> ' + person))["ok"]
    body = client.send_message.await_args.args[1]
    assert body.endswith(person)
    assert "<at id=all" not in body and '<at id="all"' not in body


async def test_slack_no_broadcast_after_markdown_conversion(send, engine):
    from config.v2_config import SlackConfig
    from modules.im.slack import SlackBot

    invoke, _, controller = send
    slack = SlackBot(SlackConfig(bot_token="xoxb-test"))
    slack._ensure_clients = lambda: None
    post = AsyncMock(return_value={"ts": "123"})
    slack.web_client = SimpleNamespace(chat_postMessage=post)
    controller.im_clients["slack"] = slack
    room = "slack::channel::C"
    bind(engine, room)
    raw = "<!channel> <!here> <!everyone> <!subteam^S123|ops>"
    escaped = raw.replace("!", r"\!")
    assert (await invoke(room, f"{raw}\n{escaped} <@U1>"))["ok"]
    payload = post.await_args.kwargs
    for body in (payload["text"], payload["blocks"][0]["text"]["text"]):
        assert "<!" not in body
        assert "<@U1>" in body


async def test_discord_effective_guild_policy_and_dm_recipient(monkeypatch, tmp_path):
    import modules.im.discord as adapter
    from tests.test_discord_indicator_target import _TextChannel, _bot

    attachment = tmp_path / "report.txt"
    attachment.write_text("report")

    target = _TextChannel("100")
    target.guild = SimpleNamespace(id=123)
    target.send = AsyncMock()
    client = _bot({"100": target})
    client.settings_manager = SimpleNamespace(has_guild_scope=lambda: True, is_guild_enabled=lambda gid: gid != "123")
    context = MessageContext("", "100", "discord", platform_specific={"exact_room": True})
    with pytest.raises(RoomNotBound, match="guild"):
        await client.send_message(context, "hello")
    with pytest.raises(RoomNotBound, match="guild"):  # A file goes only where its text may go.
        await client.upload_file_from_path(context, str(attachment))
    monkeypatch.setattr(adapter.discord, "DMChannel", _TextChannel)
    target.recipient = SimpleNamespace(id=42)
    context.user_id = "43"
    context.platform_specific["is_dm"] = True
    with pytest.raises(RoomNotBound, match="recipient"):
        await client.send_message(context, "hello")
    with pytest.raises(RoomNotBound, match="recipient"):
        await client.upload_file_from_path(context, str(attachment))
    target.send.assert_not_awaited()


def test_reply_tool_description_keeps_safety_rules():
    desc = ReplyTool.spec.description
    assert desc.startswith("Send into a room bound to you: text, and files as `![](file:///abs/path)` or ")
    assert "`room` is an IM line's `room=` verbatim (thread included)" in desc
    assert "After `uncertain`, or `failed` with `parts_sent`, some text may have arrived: do not resend." in desc
    assert "only those `failed` or `not_sent`" in desc
    assert "After `not_bound`, `unknown_thread`, `unknown_reply_to` or `invalid_room`, do not guess another address." in desc


# MESSAGE-DELIVERY-348: a Bot's reply carries files through the final reply's attachment path.


@pytest.fixture
def discord_room(send, engine, tmp_path, monkeypatch):
    from tests.test_discord_indicator_target import _TextChannel, _bot

    invoke, _, controller = send
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    channel = _TextChannel("100")
    channel.guild = SimpleNamespace(id=1)
    delivered, attempts, failures = [], [], {}

    async def deliver(content=None, file=None, **kwargs):
        attempts.append(file.filename if file else content)
        if file is not None:
            if file.filename in failures:
                raise failures[file.filename]
            delivered.append(("file", file.filename, file.fp.read()))
        else:
            delivered.append(("text", content))
        return SimpleNamespace(id=len(delivered))

    channel.send = deliver
    client = _bot({"100": channel})
    client.settings_manager = SimpleNamespace(has_guild_scope=lambda: True, is_guild_enabled=lambda _gid: True)
    controller.im_clients["discord"] = client
    room = "discord::channel::100"
    bind(engine, room)
    out = tmp_path / "out"
    out.mkdir()

    async def again(body, call_id):
        harness, sid = invoke.harness, invoke.harness.session_id
        block = ToolCallBlock(call_id, "reply", {"room": room, "text": body})
        entry = await harness.agent.store.append_response(sid, assistant("", calls=(block,)), final=False)
        ctx = ToolContext(sid, call_id, CallInstance(sid, entry.row_id, entry.context_seq, call_id),
                          str(harness.tmp_path), {}, CancelToken())
        result = await ReplyTool(harness.controller, engine, sid, lambda: True).execute({"room": room, "text": body}, ctx)
        return json.loads(result.content[0].text)

    return SimpleNamespace(invoke=lambda body: invoke(room, body), again=again, room=room, client=client, out=out,
                           delivered=delivered, attempts=attempts, failures=failures)


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


async def test_discord_reply_sends_its_text_then_an_image_and_a_file(discord_room):
    """MESSAGE-DELIVERY-348: text precedes image and file delivery."""
    chart, report = _write(discord_room.out / "chart.png", b"png"), _write(discord_room.out / "report.pdf", b"pdf")
    receipt = await discord_room.invoke(f"Here it is:\n![chart]({chart.as_uri()})\n[the report]({report.as_uri()})")
    assert discord_room.delivered == [
        ("text", "Here it is:\nchart\nthe report"), ("file", "chart.png", b"png"), ("file", "report.pdf", b"pdf"),
    ]
    assert receipt == {"ok": True, "room": discord_room.room, "message_id": "1", "files": [
        {"file": str(chart), "status": "sent", "id": "2"}, {"file": str(report), "status": "sent", "id": "3"},
    ]}


@pytest.mark.parametrize("case,reason", [
    ("secret", "secret_file"), ("state", "protected_path"), ("link", "protected_path"), ("missing", "not_found"),
    ("directory", "directory"), ("large", "too_large"),
])
async def test_discord_reply_with_a_refused_file_sends_nothing(discord_room, tmp_path, case, reason):
    """MESSAGE-DELIVERY-348: a refused attachment prevents the entire send."""
    ok = _write(discord_room.out / "ok.txt", b"ok")
    bad = {
        "secret": lambda: _write(discord_room.out / "machine.key", b"secret bytes"),
        "state": lambda: _write(tmp_path / "avibe" / "state" / "settings.json", b"{}"),
        "missing": lambda: discord_room.out / "missing.txt",
        "directory": lambda: discord_room.out,
        "large": lambda: _write(discord_room.out / "big.bin", b"x" * 11),
    }.get(case, lambda: None)()
    if case == "link":
        bad = discord_room.out / "notes.txt"
        bad.symlink_to(_write(tmp_path / "avibe" / "config" / "config.json", b"{}"))
    if case == "large":
        discord_room.client.max_upload_bytes = 10
    receipt = await discord_room.invoke(f"Files:\n[ok]({ok.as_uri()})\n[bad]({bad.as_uri()})")
    refused = {"file": str(bad), "status": "refused", "reason": reason}
    if case == "large":
        refused.update(size=11, limit=10)
    assert receipt == {
        "ok": False, "code": "attachment_refused",
        "reason": "Nothing was sent: a file was refused (see files). Drop or replace it and send again.",
        "files": [{"file": str(ok), "status": "not_sent"}, refused],
    }
    assert discord_room.attempts == []
    assert "secret bytes" not in json.dumps(receipt)


async def test_discord_partial_failure_reports_each_file_and_a_retry_sends_only_the_failed_one(discord_room):
    """MESSAGE-DELIVERY-348: retry preserves text and successful attachments."""
    first, second = _write(discord_room.out / "a.txt", b"a"), _write(discord_room.out / "b.pdf", b"b")
    discord_room.failures["b.pdf"] = aiohttp.ClientResponseError(None, (), status=413, message="Request entity too large")
    body = f"Done.\n[a]({first.as_uri()})\n[b]({second.as_uri()})"
    receipt = await discord_room.invoke(body)
    assert receipt == {
        "ok": False, "code": "failed", "reason": "Send again only the files marked failed or not_sent, without the text.",
        "message_id": "1", "parts_sent": 1, "files": [
            {"file": str(first), "status": "sent", "id": "2"},
            {"file": str(second), "status": "failed", "reason": "Request entity too large"},
        ],
    }
    assert await discord_room.invoke(body) == receipt  # The same call never sends again.
    del discord_room.failures["b.pdf"]
    retry = await discord_room.again(f"[]({second.as_uri()})", "retry")
    assert retry == {"ok": True, "room": discord_room.room, "files": [{"file": str(second), "status": "sent", "id": "3"}]}
    assert discord_room.delivered == [("text", "Done.\na\nb"), ("file", "a.txt", b"a"), ("file", "b.pdf", b"b")]
    assert discord_room.attempts.count("Done.\na\nb") == 1


async def test_an_uncertain_image_is_never_sent_again_as_a_file(discord_room):
    """MESSAGE-DELIVERY-348: uncertain image delivery never retries as a file."""
    chart = _write(discord_room.out / "chart.png", b"png")
    discord_room.failures["chart.png"] = TimeoutError()
    receipt = await discord_room.invoke(f"![]({chart.as_uri()})")
    assert receipt == {"ok": False, "code": "uncertain", "files": [{"file": str(chart), "status": "uncertain"}]}
    assert discord_room.attempts == ["chart.png"]


@pytest.mark.parametrize("client", ["without_upload", "removed_platform"])
async def test_a_room_that_cannot_take_files_refuses_before_sending_text(send, engine, tmp_path, client):
    """MESSAGE-DELIVERY-348: unsupported attachments prevent text delivery."""
    from core.controller import RemovedPlatformIMClient

    invoke, fake, controller = send
    room = "lark::channel::C"
    bind(engine, room)
    if client == "removed_platform":
        controller.im_clients["lark"] = RemovedPlatformIMClient("lark")
    report = _write(tmp_path / "report.txt", b"report")
    receipt = await invoke(room, f"See [report]({report.as_uri()})")
    assert receipt == {"ok": False, "code": "attachments_unsupported",
                       "reason": "This room cannot receive files; nothing was sent.",
                       "files": [{"file": str(report), "status": "not_sent"}]}
    fake.send_message.assert_not_awaited()


async def test_slack_reply_files_go_into_the_thread_the_reply_opens(send, engine, bot, tmp_path):
    """MESSAGE-DELIVERY-348: attachments retain the Slack reply thread."""
    from config.v2_config import SlackConfig
    from modules.im.slack import SlackBot

    invoke, _, controller = send
    client = SlackBot(SlackConfig(bot_token="xoxb-test"))
    client._ensure_clients = lambda: None
    post = AsyncMock(return_value={"ts": "out"})
    upload = AsyncMock(return_value={"file": {"id": "F1"}})
    client.web_client = SimpleNamespace(chat_postMessage=post, files_upload_v2=upload)
    controller.im_clients["slack"] = client
    bind(engine, "slack::channel::C")
    with engine.begin() as conn:
        admit_bot_im_input(conn, MessageContext("A", "C", "slack", None, "123"), session_id=bot[0].session_id,
                           sender_name="A", text="hello")
    report = _write(tmp_path / "report.txt", b"report")
    receipt = await invoke("slack::channel::C", f"Here.\n[report]({report.as_uri()})", reply_to="123")
    assert post.await_args.kwargs["thread_ts"] == "123"
    assert upload.await_args.kwargs | {"file": None} == {
        "channel": "C", "thread_ts": "123", "file": None, "filename": "report.txt", "title": "report.txt",
    }
    assert receipt["files"] == [{"file": str(report), "status": "sent", "id": "F1"}]


@pytest.mark.parametrize("thread", [None, "7"])
@pytest.mark.parametrize("kind,method,field", [("file", "sendDocument", "document"),
                                             ("image", "sendPhoto", "photo"), ("video", "sendDocument", "document")])
async def test_telegram_attachment_reply_keeps_the_requested_message_and_topic(
    send, engine, bot, tmp_path, monkeypatch, thread, kind, method, field,
):
    from config.v2_config import TelegramConfig
    from modules.im.telegram import TelegramBot

    invoke, _, controller = send
    controller.im_clients["telegram"] = TelegramBot(TelegramConfig(bot_token="123:fixture"))
    multipart = AsyncMock(return_value={"result": {"message_id": 456}})
    monkeypatch.setattr("modules.im.telegram.telegram_api.send_multipart_file", multipart)
    room = "telegram::channel::C" + (f"::thread::{thread}" if thread else "")
    bind(engine, f"telegram::thread::C/{thread}" if thread else "telegram::channel::C")
    with engine.begin() as conn:
        admit_bot_im_input(conn, MessageContext("A", "C", "telegram", thread, "123"),
                           session_id=bot[0].session_id, sender_name="A", text="hello")
    suffix = {"file": ".pdf", "image": ".png", "video": ".mp4"}[kind]
    report = _write(tmp_path / ("report" + suffix), b"content")
    receipt = await invoke(room, f"{'!' if kind == 'image' else ''}[]({report.as_uri()})", reply_to="123")
    assert receipt["ok"] and receipt["reply_to_applied"]
    payload = {"chat_id": "C", "caption": report.name, "reply_parameters": {"message_id": 123}}
    if thread:
        payload["message_thread_id"] = 7
    assert multipart.await_args.args[1:] == (method, payload, str(report), field)
    assert receipt["files"] == [{"file": str(report), "status": "sent", "id": "456"}]


@pytest.mark.parametrize("rejection,image,status", [
    ("image_upload", True, "sent"), ("image_message", True, "sent"),
    ("file_upload", False, "failed"), ("file_message", False, "failed"),
    ("timeout", True, "uncertain"), ("malformed_upload", True, "uncertain"), ("malformed_message", True, "uncertain"),
])
async def test_lark_attachment_rejections_allow_fallback_but_transport_failures_do_not(
    send, engine, tmp_path, monkeypatch, rejection, image, status,
):
    from config.v2_config import LarkConfig
    from modules.im.feishu import FeishuBot
    from modules.im.feishu_api import FeishuApiResponse

    invoke, _, controller = send
    client = FeishuBot(LarkConfig(app_id="fixture", app_secret="fixture"))
    client._get_tenant_token = AsyncMock(return_value="fixture-token")
    controller.im_clients["lark"] = client
    bind(engine, "lark::channel::C")
    posted = []

    def post(url, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        posted.append(endpoint)
        response = MagicMock()
        if rejection == "timeout":
            response.__aenter__.side_effect = TimeoutError()
        elif rejection == "malformed_upload":
            response.__aenter__.return_value.json = AsyncMock(return_value={})
        else:
            response.__aenter__.return_value.json = AsyncMock(return_value=(
                {"code": 234001, "msg": "fixture rejection"}
                if rejection == ("image_upload" if endpoint == "images" else "file_upload")
                else {"code": 0, "data": {"image_key": "img", "file_key": "file"}}
            ))
        return response

    http = MagicMock()
    http.return_value.__aenter__.return_value = SimpleNamespace(post=post)
    monkeypatch.setattr("modules.im.feishu.aiohttp.ClientSession", http)

    async def create_message(receive_id_type, receive_id, msg_type, content):
        if rejection == "malformed_message":
            return FeishuApiResponse()
        rejected = rejection == f"{msg_type}_message"
        return FeishuApiResponse(code=230001 if rejected else 0, msg="fixture rejection" if rejected else "ok",
                                 data={} if rejected else {"message_id": "out"})

    client._api = SimpleNamespace(create_message=AsyncMock(side_effect=create_message))
    report = _write(tmp_path / ("report.png" if image else "report.pdf"), b"content")
    receipt = await invoke("lark::channel::C", f"{'!' if image else ''}[]({report.as_uri()})")
    assert receipt["files"][0]["status"] == status
    assert receipt["ok"] == (status == "sent")
    assert posted == (["images", "files"] if status == "sent" else ["images" if image else "files"])
    if status == "failed":
        assert receipt["code"] == "failed" and "fixture rejection" in receipt["files"][0]["reason"]
    elif status == "uncertain":
        assert receipt["code"] == "uncertain"
        assert client._api.create_message.await_count == int(rejection == "malformed_message")


@pytest.mark.parametrize("kind", ["image", "file", "video"])
@pytest.mark.parametrize("stage,status", [("send", "failed"), ("send_timeout", "uncertain"),
    ("prepare", "failed"), ("prepare_http", "failed"), ("cdn_client", "failed"), ("cdn_server", "uncertain")])
async def test_wechat_attachment_rejections_keep_their_delivery_certainty(send, engine, tmp_path, monkeypatch, kind, stage, status):
    from config.v2_config import WeChatConfig
    from modules.im.wechat import WeChatBot
    from modules.im.wechat_cdn import _CdnUploadStatusError

    invoke, _, controller = send
    client = WeChatBot(WeChatConfig(bot_token="fixture", base_url="https://wechat.invalid"))
    client._get_context_token = lambda _context: "fixture-context"
    controller.im_clients["wechat"] = client
    bind(engine, "wechat::user::A", chat=None)
    prepare = AsyncMock(return_value={"upload_param": "fixture"})
    if stage == "prepare":
        prepare.return_value = {"ret": 400, "errmsg": "rejected"}
    elif stage == "prepare_http":
        prepare.side_effect = SendRejected("getUploadUrl HTTP 403")
    monkeypatch.setattr("modules.im.wechat_api._api_fetch", prepare)
    cdn = AsyncMock(return_value="download-param")
    if stage in {"cdn_client", "cdn_server"}:
        cdn.side_effect = _CdnUploadStatusError(403 if stage == "cdn_client" else 503, "CDN rejected", retryable=stage == "cdn_server")
    monkeypatch.setattr("modules.im.wechat_cdn.upload_buffer_to_cdn", cdn)
    native = AsyncMock(return_value={"ret": 400, "errmsg": "bad media"} if stage == "send" else {})
    if stage == "send_timeout":
        native.side_effect = TimeoutError()
    monkeypatch.setattr("modules.im.wechat.wechat_api.send_message", native)
    suffix = {"image": ".png", "file": ".pdf", "video": ".mp4"}[kind]
    report = _write(tmp_path / ("report" + suffix), b"content")
    receipt = await invoke("wechat::user::A", f"{'!' if kind == 'image' else ''}[]({report.as_uri()})")
    assert receipt["code"] == status and receipt["files"][0]["status"] == status
    attempts = 2 if kind == "image" and status == "failed" else 1
    assert prepare.await_count == attempts
    assert native.await_count == (attempts if stage.startswith("send") else 0)


@pytest.mark.parametrize("status,expected", [(403, "failed"), (503, "uncertain")])
async def test_slack_binary_upload_rejection_survives_sdk_error_conversion(send, engine, tmp_path, status, expected):
    from config.v2_config import SlackConfig
    from modules.im.slack import SlackBot
    from slack_sdk.web.async_client import AsyncWebClient

    invoke, _, controller = send
    client = SlackBot(SlackConfig(bot_token="fixture"))
    client._ensure_clients = lambda: None
    sdk = client.web_client = AsyncWebClient(token="fixture")
    sdk.files_getUploadURLExternal = AsyncMock(return_value={"file_id": "F", "upload_url": "https://slack.invalid"})
    sdk._upload_file = AsyncMock(return_value=SimpleNamespace(status=status, body="private response"))
    sdk.files_completeUploadExternal = AsyncMock()
    controller.im_clients["slack"] = client
    bind(engine, "slack::channel::C")
    report = _write(tmp_path / "report.pdf", b"content")
    receipt = await invoke("slack::channel::C", f"[]({report.as_uri()})")
    assert receipt["code"] == receipt["files"][0]["status"] == expected
    assert "private response" not in json.dumps(receipt)
    sdk.files_completeUploadExternal.assert_not_awaited()
