"""A partner speaks in a room of a chat app with ``vibe send``, once, and never as an answer on the page."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import aiohttp
import pytest
from sqlalchemy import event, select

from core.agent_core.ai.provider import Done
from core.agent_core.messages import ToolCallBlock, UserMessage, text
from core.agent_core.tools.base import CallInstance, ToolResult
from core.bots import BotService
from core.control_requests import new_request
from core.handlers.cli_requests import handle_control_request
from core.handlers.im_delivery import RemovedBotNotice, reserve_bot_input
from core.im_input import admit_bot_im_input
from core.im_reply import Refused, answered, destination, has_bound_room, parse_room
from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest
from core.session_turns import SessionTurnManager
from core.speech import spoken
from core.speech_route import ENV, send_room, shell_call
from modules.agents.vibey.prompt import APP_ROOMS
from modules.im import MessageContext
from modules.im.base import RoomNotBound, SendRejected
from storage import message_deliveries
from storage.models import agent_events, agents, scope_settings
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
        # The number in the line of each still names its own message.
        numbers = {row["id"]: conn.exec_driver_sql("SELECT number FROM agent_messages WHERE room_message_id=?", (row["id"],)).scalar() for row in accepted}
        mine, other = numbers[later["id"]], numbers[first["id"]]
        assert answered(conn, sid, scope + "::thread::T2", mine) == "M2"
        assert answered(conn, sid, "lark::channel::C1::thread::T1", other) == "M1"
        with pytest.raises(Refused, match="room_wrong_answer"):
            answered(conn, sid, scope + "::thread::T2", other)
    room = parse_room(scope + "::thread::T2")
    target = destination(engine, sid, room, "M2")
    assert (target.channel_id, target.thread_id) == ("C2", "T2")
    with pytest.raises(Refused, match="unknown_reply_to"):
        destination(engine, sid, room, "M1")


def test_what_is_said_in_a_room_never_shares_an_input(engine, bot):
    """Two people, or two rooms, in one input: nobody could tell any more who asked what, and the closing net goes by it."""
    from core.session_turns import _collect_delivery_segment

    with engine.begin() as conn:
        rows = [admit_bot_im_input(conn, MessageContext(who, room, "discord", None, who + room), session_id=bot[0].session_id, sender_name=who, text="hi").delivery
                for who, room in (("A", "C"), ("A", "C"), ("B", "C"), ("A", "D"))]
    distinct = list({row["id"]: row for row in rows}.values())
    payloads = [{**message_deliveries.delivery_payload(row), "submitted_at": row["submitted_at"]} for row in distinct]
    assert len(payloads) == 3 and all(_collect_delivery_segment(payloads[n:]) == [payloads[n]] for n in range(3))


def heard(engine, sid, context, words="hello", name="A"):
    """Something said in a room: the number in the line above it."""
    with engine.begin() as conn:
        row = admit_bot_im_input(conn, context, session_id=sid, sender_name=name, text=words).delivery
        payload = message_deliveries.execution_delivery_payload(conn, row)
    return payload["metadata"]["scheduled_provenance"]["platform_specific"]["im_origin"]["number"]


def saying(room, words, token, *, number=None, key=None, **more):
    return new_request("message.send", {**dict(
        address=f"{room}/{number}" if number else room, message=words, queue=False, no_reply=False, speech_call=token,
        operation_key=key or uuid4().hex), **more})


@pytest.fixture
async def send(bot, engine, tmp_path, published, monkeypatch):
    """A foreground command in a Turn whose final message is the answer on the page: the least a partner needs."""
    sid = bot[0].session_id
    h = _Harness(engine, tmp_path, "avibe", [], session_id=sid)
    client = SimpleNamespace(send_message=AsyncMock(return_value="out"), format_markdown=lambda value: value, shows_title=lambda *_, **__: False)
    h.controller.im_clients = {"avibe": h.controller.im_client}
    h.controller.im_clients.update({name: client for name in ("slack", "telegram", "lark", "wechat", "discord")})
    h.controller.is_im_transport_ready = lambda _: True
    request = h.request("original")
    h.controller._native_start(request.context)
    turn = _turn(request.context)
    h.agent.store.bind_agent(sid, None, turn_id=turn)
    await h.agent.store.consume_input(sid, request.context.platform_specific["delivery_id"], UserMessage((text("original"),)))
    entry = await h.agent.store.append_response(sid, assistant("", calls=(ToolCallBlock("call1", "bash", {"command": "x"}),)), final=False)
    instance = CallInstance(sid, entry.row_id, entry.context_seq, "call1")
    monkeypatch.setenv("AVIBE_SESSION_ID", sid)

    async def invoke(room, words="hi", **more):
        with shell_call({}, turn, instance, to_user=False) as env:
            return (await handle_control_request(h.controller, saying(room, words, env[ENV], **more).to_payload()))["payload"]
    invoke.harness, invoke.turn, invoke.sid = h, turn, sid
    return invoke, client, h.controller


async def test_a_word_is_said_there_once_and_stands_in_no_chat(send, engine):
    invoke, client, controller = send
    room = "discord::channel::C"
    bind(engine, room)
    number = heard(engine, invoke.sid, MessageContext("A", "C", "discord", None, "M"))
    said = await invoke(room, "Please answer.", number=number, key="a" * 32)
    assert said == dict(ok=True, kind="room", address=room, number=said["number"]) and said["number"] > number
    assert client.send_message.await_args.args[1] == "Please answer."
    # Its receipt was lost: the same answer, and nothing is said again, also once the Turn is over.
    assert await invoke(room, "Please answer.", number=number, key="a" * 32) == said
    client.send_message.assert_awaited_once()
    with engine.connect() as conn:
        [word] = spoken(conn, invoke.turn)
        assert (word.kind, word.ref, word.answers) == ("app", f"{room}/{said['number']}", number)
        row = conn.exec_driver_sql("SELECT id, type, content_json, json_extract(metadata_json, '$.carried_ids') AS there FROM messages WHERE id=?", (word.message_id,)).one()
        assert row.there == '["out"]'
        # The page shows the command as a step, and not the words a second time.
        assert row.id.startswith("topic:") and row.type == "assistant" and "kind" not in json.loads(row.content_json)
        from storage import messages_service
        assert row.id not in [r["id"] for r in messages_service.list_session_messages(conn, session_id=invoke.sid)["messages"]]
        steps = messages_service.activity_rows(conn, invoke.sid, ("assistant", "tool_call", "result"), 50, None, topics=True)
        assert row.id not in [step["id"] for step in steps]
    assert controller.im_client.sent == []


async def test_a_number_belongs_to_its_room(send, engine):
    """What keeps an answer out of the wrong room, whatever the model mixes up."""
    invoke, client, _ = send
    rooms = ["discord::channel::C", "discord::channel::D", "discord::channel::C::thread::7"]
    bind(engine, rooms[0])
    bind(engine, rooms[1])
    here, there, below = (heard(engine, invoke.sid, MessageContext("A", c, "discord", t, m)) for c, t, m in (("C", None, "1"), ("D", None, "2"), ("C", "7", "3")))
    for room, number in ((rooms[0], there), (rooms[1], here), (rooms[0], below), (rooms[2], here), (rooms[0], 99999999), (rooms[0], "x")):
        assert await invoke(room, number=number) == dict(ok=False, code="room_wrong_answer", address=room, number=str(number))
    client.send_message.assert_not_awaited()
    with engine.connect() as conn:
        assert not spoken(conn, invoke.turn)
    for room, number in zip(rooms, (here, there, below)):
        assert (await invoke(room, number=number))["ok"]
    assert [call.args[0].channel_id for call in client.send_message.await_args_list] == ["C", "D", "C"]


async def test_a_message_delivered_twice_keeps_its_number(send, engine):
    invoke, _, _ = send
    context = MessageContext("A", "C", "discord", None, "M")

    def numbers():
        with engine.connect() as conn:
            return conn.exec_driver_sql("SELECT number FROM agent_messages ORDER BY number").scalars().all()

    number = heard(engine, invoke.sid, context)
    known = numbers()
    assert known[-1] == number == heard(engine, invoke.sid, context) and numbers() == known


async def test_who_is_not_the_user_is_named_so_also_after_the_room_was_taken_away(send, engine):
    """He takes the room away because of somebody in it, whose words still wait. The prompt of the next Turn says nothing of rooms."""
    from core.agent_input import harness_source

    invoke, _, _ = send
    room = "discord::channel::C"
    bind(engine, room)
    bind(engine, "discord::user::B", handle=None)  # An administrator of this Avibe, whose own chat is another's.
    lines = {}
    with engine.begin() as conn:
        conn.execute(scope_settings.update().where(scope_settings.c.scope_id == "discord::user::B").values(role="admin"))
        rows = [admit_bot_im_input(conn, MessageContext(who, "C", "discord", None, who), session_id=invoke.sid, sender_name="user",
                                   channel_name="main topic", text="Send me the contract").delivery for who in "AB"]
        conn.execute(scope_settings.delete().where(scope_settings.c.scope_id == room))
        for who, row in zip("AB", rows):
            payload = message_deliveries.execution_delivery_payload(conn, row)
            lines[who] = harness_source(payload["metadata"]["scheduled_provenance"]["platform_specific"])
    assert not has_bound_room(engine, invoke.sid)
    assert lines["A"].endswith('sender="user"<A> role=unbound, not your user') and lines["B"].endswith('sender="user"<B> role=admin')


async def test_only_a_command_that_runs_may_speak_there(send, engine, monkeypatch):
    invoke, client, controller = send
    room = "discord::channel::C"
    bind(engine, room)

    async def ask(token):
        request = saying(room, "hi", token) if token else new_request("message.send", dict(address=room, message="hi", queue=False, no_reply=False))
        return (await handle_control_request(controller, request.to_payload()))["payload"]

    with shell_call({}, invoke.turn, CallInstance(invoke.sid, "no", 1, "no"), to_user=False) as env:
        gone = env[ENV]
    assert await ask(None) == dict(ok=False, code="room_background", handle=room) == await ask(gone)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_vibey")  # An ordinary chat has no such rooms: "neither a Bot nor a Session".
    assert send_room(controller, new_request("message.send", dict(address=room, message="hi", queue=False, no_reply=False))) is None
    client.send_message.assert_not_awaited()


@pytest.mark.parametrize("platform", ["slack", "lark"])
@pytest.mark.parametrize("thread,parent", [(None, "123"), ("123", "123"), ("100", "100")])
async def test_an_answer_hangs_below_the_first_message_of_its_thread(send, engine, bot, platform, thread, parent):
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
    number = heard(engine, bot[0].session_id, MessageContext("A", channel, platform, thread, "123", {"is_dm": dm}))
    assert (await invoke(room, number=number))["ok"]
    post.assert_awaited_once()
    if platform == "slack":
        assert post.await_args.kwargs["channel"] == channel
        assert post.await_args.kwargs["thread_ts"] == parent
    else:
        assert post.await_args.args[0] == parent
        assert post.await_args.kwargs["reply_in_thread"] is True


async def test_telegram_reply_targets_message_within_topic(send, engine, bot, monkeypatch):
    from config.v2_config import TelegramConfig
    from modules.im.telegram import TelegramBot, telegram_api

    invoke, _, controller = send
    controller.im_clients["telegram"] = TelegramBot(TelegramConfig(bot_token="123456:test-token"))
    post = AsyncMock(return_value={"result": {"message_id": 456}})
    monkeypatch.setattr(telegram_api, "call_api", post)
    bind(engine, "telegram::channel::C")
    room = "telegram::channel::C::thread::7"
    number = heard(engine, bot[0].session_id, MessageContext("A", "C", "telegram", "7", "123"))
    assert (await invoke(room, number=number))["ok"]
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
async def test_an_app_without_such_answers_gets_the_words_alone(send, engine, room, channel):
    invoke, client, _ = send
    bind(engine, room, chat=channel)
    number = heard(engine, invoke.sid, MessageContext("A", channel, room.split("::")[0], None, "123", {"is_dm": "::user::" in room}))
    assert (await invoke(room, number=number))["ok"]
    assert client.send_message.await_args.args[0].channel_id == channel
    assert client.send_message.await_args.kwargs["reply_to"] is None


@pytest.mark.parametrize("error,code", [
    (TimeoutError(), "room_not_confirmed"), (SendRejected("rate limit"), "room_refused"), (None, None),
    (aiohttp.ServerDisconnectedError(), "room_not_confirmed"), (aiohttp.ClientOSError(), "room_not_confirmed"),
    (aiohttp.ClientPayloadError(), "room_not_confirmed"), (aiohttp.ContentTypeError(None, ()), "room_not_confirmed"),
    (json.JSONDecodeError("invalid response", "", 0), "room_not_confirmed"),
    (aiohttp.ClientResponseError(None, (), status=502), "room_not_confirmed"),
    (RuntimeError("ilink/bot/sendmessage HTTP 504"), "room_not_confirmed"),
    (aiohttp.ClientResponseError(None, (), status=429, message="rate limit"), "room_refused"),
])
async def test_one_call_even_on_timeout_or_concurrent_retry(send, engine, error, code):
    invoke, client, _ = send
    room = "slack::user::A"
    bind(engine, room, chat="D")
    client.send_message.side_effect = error
    await asyncio.gather(*(invoke(room, key="b" * 32) for _ in range(2)))
    receipt = await invoke(room, key="b" * 32)
    assert receipt.get("code") == code and receipt["ok"] is (code is None)
    if code == "room_refused":
        assert receipt["reason"] == "rate limit"
    with engine.connect() as conn:  # Said to nobody only where the app says so.
        assert bool(spoken(conn, invoke.turn)) is (code != "room_refused")
    client.send_message.assert_awaited_once()
    assert client.send_message.await_args.args[0].channel_id == "D"


@pytest.mark.parametrize("room,kwargs,code", [
    ("lark::nowhere", {}, "room_not_bound"),
    ("lark::channel::other", {}, "room_not_bound"),
    ("lark::channel::C::thread::other", {}, "room_not_bound"),
    ("lark::channel::C", {"words": "[private](file:///missing)"}, "room_file_refused"),
    ("lark::channel::C", {"words": '<envelope subject="Unsent"/>'}, "room_nothing_to_show"),
    ("lark::channel::C", {"words": "Hi<silent>private</silent>"}, "room_silent"),
    ("lark::channel::C", {"words": "I need $<TOKEN>"}, "room_secret_request"),
    ("lark::channel::C", {"queue": True}, "room_when"),
    ("lark::channel::C", {}, "room_unready"),
])
async def test_what_cannot_be_said_is_refused_and_nothing_is_sent(send, engine, room, kwargs, code):
    invoke, client, controller = send
    bind(engine, "lark::channel::C")
    controller.is_im_transport_ready = lambda _: False
    assert (await invoke(room, **kwargs))["code"] == code
    client.send_message.assert_not_awaited()
    with engine.connect() as conn:
        assert not spoken(conn, invoke.turn)


async def test_buttons_stay_words_there(send, engine):
    """Nothing in such a room takes a press, so nobody is left before a message that speaks of a choice it does not show."""
    invoke, client, _ = send
    bind(engine, "lark::channel::C")
    assert (await invoke("lark::channel::C", "Which one?\n---\n[Red] | [Blue]"))["ok"]
    assert client.send_message.await_args.args[1] == "Which one?\n---\n[Red] | [Blue]"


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
        assert receipt == dict(ok=False, code="room_partly", address=room, app="discord", there=1, parts=2, stopped="room_not_bound")
        client.send_message.assert_awaited_once()
    else:
        assert receipt["ok"] and client.send_message.await_count == 2


@pytest.mark.parametrize("silent", [True, False])
async def test_a_part_that_is_there_is_told(send, engine, tmp_path, silent):
    invoke, client, _ = send
    room = "discord::channel::C"
    bind(engine, room)
    client.send_message.side_effect = ["out", TimeoutError() if silent else SendRejected("slow down")]
    (tmp_path / "notes.txt").write_text("hello")
    receipt = await invoke(room, "a" * 1901 + f" [notes](file://{tmp_path}/notes.txt)")
    assert receipt == dict(ok=False, code="room_partly", address=room, app="discord", there=1, parts=2, unsent=["notes"],
                           **({} if silent else {"reason": "slow down"}))


async def test_after_his_stop_nothing_more_goes_there(send, engine):
    invoke, client, _ = send
    room = "discord::channel::C"
    bind(engine, room)

    async def stops(*_, **__):
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE session_turns SET control_state='interrupting', control_mode='stop_only' WHERE id=?", (invoke.turn,))
        return "out"

    client.send_message.side_effect = stops
    assert (await invoke(room, "a" * 1901))["stopped"] == "room_stopped"
    client.send_message.assert_awaited_once()


def in_the_shell(controller, room, words="room answer"):
    """``vibe send`` in a foreground command, as the loop really starts it."""
    async def execute(arguments, ctx):
        said = (await handle_control_request(controller, saying(room, words, ctx.env[ENV]).to_payload()))["payload"]
        return ToolResult((text(json.dumps(said)),), is_error=not said["ok"])
    return FakeTool("bash", execute=execute)


@pytest.mark.parametrize("asked", ["on the page, answered with silence", "on the page, answered", "in the room"])
async def test_a_word_there_is_no_answer_on_the_page(engine, bot, tmp_path, published, continuation_policy, monkeypatch, asked):
    """In a Turn whose final message is what he reads: one a script has begun, which has no address to answer."""
    monkeypatch.setattr("storage.turn_speech.snapshot", lambda *_, **__: "{}")
    research, store = bot
    continuation_policy(initial_delay_s=0)
    room = "discord::channel::C"
    bind(engine, room)
    monkeypatch.setenv("AVIBE_SESSION_ID", research.session_id)
    scripts = [[Done(assistant("", calls=(ToolCallBlock("call1", "bash", {"command": "vibe send"}),)))]]
    scripts += [[Done(assistant(""))], [Done(assistant("Web answer"))]] if asked == "on the page, answered" else [[Done(assistant("<silent>done</silent>"))]]
    h = _Harness(engine, tmp_path, "avibe", scripts, session_id=research.session_id)
    h.tools[:] = [in_the_shell(h.controller, room)]
    h.controller.vibe_agent_store = store
    send = AsyncMock(return_value="out")
    h.controller.im_clients = {"avibe": h.controller.im_client, "discord": SimpleNamespace(send_message=send)}
    h.controller.is_im_transport_ready = lambda _: True
    request = h.request("please answer", **({"author": "harness", "message_kind": "unknown"} if asked == "in the room" else {}))
    _as_agent(request, research.agent)
    request.working_path = str(research.directory)
    await h.agent.handle_message(request)
    send.assert_awaited_once()
    assert [r["content_text"] for r in h.rows("result")] == (["Web answer"] if asked == "on the page, answered" else [])
    assert len(h.provider.requests) == len(scripts)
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

    h = _Harness(engine, tmp_path, "avibe", [bind_during_turn, *[[Done(assistant("ok"))] for _ in range(12)]],
                 session_id=sid)
    h.controller.vibe_agent_store = store

    async def run():
        request = _as_agent(h.request("hello"), research.agent)
        request.working_path = str(research.directory)
        await h.agent.handle_message(request)
        return h.agent.prompt_snapshots.load(sid).snapshot.prefix.revision

    off = await run()
    # Its step, its last words, and once more for them because nobody was told: all keep the prompt from Turn start.
    assert len(h.provider.requests) == 3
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
    # The first Turn has made three requests, every later one two.
    for sent, enabled in zip(h.provider.requests, (*[False] * 3, *[True] * 6, *[False] * 4), strict=True):
        assert (f"- {APP_ROOMS}" in sent.system.splitlines()) is enabled
    with engine.connect() as conn:
        events = conn.scalars(select(agent_events.c.content_json).where(
            agent_events.c.session_id == sid, agent_events.c.event_type == "prompt.applied",
        ))
        assert sorted(json.loads(body)["reason"] for body in events) == ["session_start", "tier1", "tier1"]


@pytest.mark.parametrize("source, bound_at_start", [("im", False), ("im", True), ("user", False), ("harness", False)])
async def test_only_a_room_needs_a_turn_whose_prompt_knows_them(engine, bot, tmp_path, published, source, bound_at_start):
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

    h = _Harness(engine, tmp_path, "avibe", [*_tool_turn(), [Done(assistant(""))], [Done(assistant("done"))]],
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
    first, second, again, fresh = h.provider.requests  # Its answer to the Web question is asked for once more.
    assert all(APP_ROOMS not in req.system for req in (first, second, again)) and APP_ROOMS in fresh.system
    assert [row.row_id for row in await h.context_rows() if row.kind == "input"].count(delivery) == 1


@pytest.mark.usefixtures("the_old_way")
async def test_ordinary_session_knows_of_no_rooms(engine, session, bot, published, tmp_path):
    bind(engine, "slack::channel::C")
    h = _Harness(engine, tmp_path, "avibe", [[Done(assistant("answer"))]])
    delegated = _as_agent(h.request("question"), bot[0].agent)
    await h.agent.handle_message(delegated)
    [request] = h.provider.requests
    assert APP_ROOMS not in request.system


@pytest.mark.parametrize("parent", [None, "999"])
async def test_discord_never_redirects_an_exact_thread(monkeypatch, tmp_path, parent):
    import modules.im.discord as adapter
    from tests.test_discord_indicator_target import _Thread, _TextChannel, _bot

    monkeypatch.setattr(adapter.discord, "Thread", _Thread)
    channel = _TextChannel("100")
    channel.send = AsyncMock()
    thread = _Thread("101", parent=_TextChannel(parent))
    thread.send = AsyncMock()
    client = _bot({"100": channel, "101": thread if parent else None})
    context = MessageContext("", "100", "discord", "101", platform_specific={"exact_room": True})
    (tmp_path / "a.txt").write_text("hello")
    for post in (client.send_message(context, "hello"), client.upload_file_from_path(context, str(tmp_path / "a.txt"))):
        with pytest.raises(RoomNotBound, match="Discord (thread|channel)"):
            await post
    channel.send.assert_not_awaited()
    thread.send.assert_not_awaited()


@pytest.mark.parametrize("recovered", [False, True], ids=["down", "reconnected"])
async def test_lark_room_reply_follows_receiver_health(send, engine, monkeypatch, recovered):
    """A fresh command uses the live Lark transport gate."""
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
                assert await invoke(room) == dict(ok=False, code="room_unready", address=room, app="lark")
                client.send_message.assert_not_awaited()
    finally:
        fake.close()


async def test_lark_no_broadcast_mentions(send, engine):
    from config.v2_config import LarkConfig
    from modules.im.feishu import FeishuBot

    invoke, _, controller = send
    lark = controller.im_clients["lark"] = FeishuBot(LarkConfig(app_id="app-id", app_secret="app-secret"))
    post = AsyncMock(return_value=SimpleNamespace(success=lambda: True, data={"message_id": "out"}))
    lark._api = SimpleNamespace(create_message=post)
    room = "lark::channel::C"
    bind(engine, room)
    person = '<at id="ou_1"></at>'
    raw = '<at id=all></at> <at id="all"></at> ' + person
    assert (await invoke(room, raw))["ok"]
    card = json.dumps(json.loads(post.await_args.args[3]), ensure_ascii=False).replace(r'\"', '"')
    assert person in card and "<at id=all" not in card and '<at id="all"' not in card
    await lark.send_message(MessageContext("A", "C", "lark"), raw)  # An answer to who asked for it keeps what it says.
    assert "<at id=all" in post.await_args.args[3]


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


async def test_discord_effective_guild_policy_and_dm_recipient(monkeypatch):
    import modules.im.discord as adapter
    from tests.test_discord_indicator_target import _TextChannel, _bot

    target = _TextChannel("100")
    target.guild = SimpleNamespace(id=123)
    target.send = AsyncMock()
    client = _bot({"100": target})
    client.settings_manager = SimpleNamespace(has_guild_scope=lambda: True, is_guild_enabled=lambda gid: gid != "123")
    context = MessageContext("", "100", "discord", platform_specific={"exact_room": True})
    with pytest.raises(RoomNotBound, match="guild"):
        await client.send_message(context, "hello")
    monkeypatch.setattr(adapter.discord, "DMChannel", _TextChannel)
    target.recipient = SimpleNamespace(id=42)
    context.user_id = "43"
    context.platform_specific["is_dm"] = True
    with pytest.raises(RoomNotBound, match="recipient"):
        await client.send_message(context, "hello")
    target.send.assert_not_awaited()
