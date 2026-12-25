"""One real Slack thread and the normal dispatcher, with a controlled transport."""

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.backend_failure import emit_backend_failure
from core.handlers.model_hub.provenance import QuotaCutFacts, QuotaNotice
from core.internal_server import _build_session_context
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store, quota_continuations as quota
from storage.models import agent_sessions, messages, scope_settings, state_meta
from storage.settings_service import upsert_scope
from tests.test_harness_failure_visibility import _workbench_session
from tests.test_model_hub_quota_cut import EXHAUSTED
from tests.test_quota_episode import _manager, episode  # noqa: F401

SID = "ses_im"
THREAD = "1700000000.000100"


class Room:
    def __init__(self, engine, scope):
        self.engine = engine
        self.scope = scope
        self.sends = []
        self.outcomes = []
        self.platform, self.user = "slack", "U1"
        self.start()

    def start(self):
        self.gate = gate = _manager(self.engine)
        self.controller = ctl = gate.controller
        ctl.config.platform = self.platform
        ctl.im_client = self
        ctl.im_clients = {self.platform: self}
        self.calls = []
        ctl._schedule_controller_callback = lambda callback, *args: self.calls.append((callback, args))
        ctl.get_im_client_for_context = lambda ctx: self
        ctl._session_id_from_context = lambda ctx: ctx.platform_specific["agent_session_id"]
        ctl.model_hub_service = SimpleNamespace(route_eligible_for_held_trial=AsyncMock(return_value=True),
                                                held_trial_matches_route=AsyncMock(return_value=True))
        ctl.scheduled_task_service = SimpleNamespace(_failure_notice_route=lambda sid: ("vibey", "fixture-model"))
        gate.bind_context(_build_session_context)
        gate._run = self.run

    def should_use_thread_for_reply(self):
        return True

    async def send_message(self, context, text, **kwargs):
        self.sends.append((context.channel_id, context.thread_id, text))
        result = self.outcomes.pop(0) if self.outcomes else f"m{len(self.sends)}"
        if isinstance(result, Exception):
            raise result
        return result

    async def run(self, session, context, text, **kwargs):
        self.current = context
        runtime = "rt-" + kwargs["logical_turn_id"]
        context.platform_specific.update(agent_backend="vibey", agent_runtime_turn_token=runtime)
        await self.gate.schedule_native_start(context, backend="vibey", runtime_key="base", runtime_turn_id=runtime)

    async def person(self, text):
        ctx = _build_session_context(SID, user_id=self.user, message_id=f"1700000000.{len(self.sends)+2:06d}")
        result = await self.gate.deliver(DeliveryRequest(session_id=SID, priority="p3", content=text, platform=self.platform,
                                                         scope_id=self.scope, author_id=self.user), context=ctx)
        assert result.turn_id

    async def trial(self):
        rows, _ = self.gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
        assert await self.gate.recover_outage_head(next(o for o in rows if o.session_id == SID))
        assert self.current.platform_specific["task_trigger_kind"] == "quota_continuation"

    async def flush(self):
        while self.calls:
            callback, args = self.calls.pop(0)
            await callback(*args)

    async def drain(self):
        with self.engine.begin() as conn:
            conn.execute(state_meta.update().where(state_meta.c.key.startswith("quota_due:")).values(
                updated_at="2020-01-01T00:00:00.000000Z"))
        await asyncio.to_thread(self.gate.scan_runtime_delivery_recovery, limit=50, occupied=frozenset())
        await self.flush()

    async def cut(self, *, wrote=False, lookup_error=False, flush=True, reset=None, model="fixture-model", notify=False):
        token = self.current.platform_specific["turn_token"]
        facts = QuotaCutFacts("quota_exhausted", "vibey", model, "source", "Fixture", reset, wrote, wrote)

        def lookup(t, backend):
            if lookup_error:
                raise RuntimeError("lookup failed")
            return facts if t == token else None

        self.controller.model_hub_turn_gateway = SimpleNamespace(correlation=SimpleNamespace(
            quota_cut_facts=lookup, terminal_projection=lambda t, backend: replace(EXHAUSTED, quota_notice=QuotaNotice("Fixture")),
        ))
        await emit_backend_failure(self.controller, self.current, "vibey", "raw provider text", notify_conversation=notify)
        for _ in range(150):
            with self.engine.connect() as conn:
                if store.get_turn(conn, token)["state"] == "terminal" and (self.calls or not conn.scalar(
                    select(state_meta.c.key).where(state_meta.c.key == f"quota_due:{token}")
                )):
                    break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("failure did not settle")
        if flush:
            await self.flush()
        return token


@pytest.fixture
def room(episode, monkeypatch):
    engine, _ = episode
    _workbench_session(SID, project="tmp_im")
    with engine.begin() as conn:
        scope = upsert_scope(conn, "slack", "channel", "C1", now=store.turn_now_iso())
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(
            scope_id=scope, session_anchor="slack_" + THREAD, agent_backend="vibey", model="fixture-model"))
    monkeypatch.setattr(store, "quota_trial_deferred", lambda *args: False)
    return Room(engine, scope)


def _bind_direct(room, platform, user, chat, *, anchor=SID):
    room.platform, room.user = platform, user
    with room.engine.begin() as conn:
        now = store.turn_now_iso()
        room.scope = upsert_scope(conn, platform, "user", user, now=now)
        conn.execute(scope_settings.insert().values(scope_id=room.scope, enabled=1, settings_version=1,
                     settings_json=json.dumps({"dm_chat_id": chat}), created_at=now, updated_at=now))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(scope_id=room.scope, session_anchor=anchor))
    room.start()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,user,chat", [("slack", "U1", "D1"), ("telegram", "123", "123")])
async def test_direct_chat_uses_bound_address_across_reopen(room, platform, user, chat):
    _bind_direct(room, platform, user, chat)
    await room.person("go")
    assert room.current.channel_id == chat
    await room.cut()
    room.engine.dispose()
    room.start()
    await room.trial()
    await room.cut()
    assert len(room.sends) == 1 and room.sends[0][:2] == (chat, None)
    assert "continues by itself" in room.sends[0][2]
    await room.person("again")
    await room.cut(flush=False)
    with room.engine.begin() as conn:
        conn.execute(scope_settings.update().where(scope_settings.c.scope_id == room.scope).values(
            settings_json=json.dumps({"dm_chat_id": "another"})))
    await room.flush()
    assert len(room.sends) == 1


async def _exhaust_unreachable_room(room, tid):
    from storage import quota_episode

    await room.flush()
    await room.drain()
    await room.drain()
    with room.engine.connect() as conn:
        assert not quota_episode._due(conn, tid) and not quota_episode._read(conn, SID)


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [False, True], ids=["lost-thread", "wrong-recipient"])
async def test_discord_deferred_line_never_changes_audience(room, monkeypatch, direct):
    import modules.im.discord as adapter
    from tests.test_discord_indicator_target import _bot, _TextChannel, _Thread

    if direct:
        _bind_direct(room, "discord", "42", "100")
    else:
        room.platform = "discord"
        with room.engine.begin() as conn:
            room.scope = upsert_scope(conn, "discord", "channel", "100", now=store.turn_now_iso())
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(
                scope_id=room.scope, session_anchor="discord_101"))
        room.start()
    monkeypatch.setattr(adapter.discord, "Thread", _Thread)
    monkeypatch.setattr(adapter.discord, "DMChannel", _TextChannel)
    channel = _TextChannel("100")
    channel.recipient = SimpleNamespace(id=42)
    channel.send = AsyncMock(return_value=SimpleNamespace(id=1))
    thread = _Thread("101", parent=channel)
    thread.guild = SimpleNamespace(id=10)
    thread.send = AsyncMock(return_value=SimpleNamespace(id=2))
    channels = {"100": channel, "101": thread}
    client = _bot(channels)
    client.config = SimpleNamespace(guild_allowlist=[], guild_denylist=[])
    client.settings_manager = None
    client._fetch_channel = AsyncMock(wraps=client._fetch_channel)
    room.controller.im_clients["discord"] = client
    await room.person("go")
    tid = await room.cut(flush=False)
    channels.pop("101")
    channel.recipient.id = 99
    await _exhaust_unreachable_room(room, tid)
    channel.send.assert_not_awaited()
    assert [c.args[0] for c in client._fetch_channel.await_args_list] == ["100" if direct else "101"] * 2
    channels["101"] = thread
    channel.recipient.id = 42
    await room.trial()
    await room.cut()
    (channel if direct else thread).send.assert_awaited_once()
    (thread if direct else channel).send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["thread", "dm-thread", "dm"])
async def test_slack_only_reopens_an_unthreaded_dm_for_the_same_person(room, kind):
    from modules.im.slack import SlackApiError, SlackBot

    if kind != "thread":
        _bind_direct(room, "slack", "U1", "D1", anchor=SID if kind == "dm" else "slack_" + THREAD)
    bot = object.__new__(SlackBot)
    bot.settings_manager = None
    bot.config = SimpleNamespace()
    bot._ensure_clients = lambda: None
    bot.markdown_converter = SimpleNamespace(convert=str)
    post = AsyncMock(return_value={"ts": "42"})
    opened = AsyncMock(return_value={"ok": True, "channel": {"id": "D2"}})
    bot.web_client = SimpleNamespace(chat_postMessage=post, conversations_open=opened)
    bot.send_message = AsyncMock(wraps=bot.send_message)
    room.controller.im_clients["slack"] = bot
    await room.person("go")
    tid = await room.cut(flush=False)
    lost = SlackApiError("gone", response={"error": "thread_not_found" if kind == "thread" else "channel_not_found"})
    if kind == "dm":
        post.side_effect = [lost, {"ts": "42"}]
        await room.flush()
        opened.assert_awaited_once_with(users=["U1"])
        assert [c.kwargs["channel"] for c in post.await_args_list] == ["D1", "D2"]
        with room.engine.begin() as conn:
            conn.execute(scope_settings.update().where(scope_settings.c.scope_id == room.scope).values(
                settings_json=json.dumps({"dm_chat_id": "D2"})))
    else:
        post.side_effect = lost
        await _exhaust_unreachable_room(room, tid)
        opened.assert_not_awaited()
        assert bot.send_message.await_args.args[0].platform_specific["exact_room"] is True
        assert [c.kwargs["thread_ts"] for c in post.await_args_list] == [THREAD, THREAD]
    post.side_effect = None
    await room.trial()
    await room.cut()
    assert post.await_count == (2 if kind == "dm" else 3)
    if kind != "dm":
        assert post.await_args.kwargs["thread_ts"] == THREAD


@pytest.mark.asyncio
async def test_slack_dm_receipt_never_silences_a_different_thread_or_person(room):
    _bind_direct(room, "slack", "U1", "D1")
    await room.person("go")
    await room.cut()
    for chat, thread in [("D1", THREAD), ("D2", THREAD), ("D2", None)]:
        with room.engine.begin() as conn:
            conn.execute(scope_settings.update().where(scope_settings.c.scope_id == room.scope).values(
                settings_json=json.dumps({"dm_chat_id": chat})))
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(
                session_anchor="slack_" + thread if thread else SID))
        await room.trial()
        await room.cut()
    _bind_direct(room, "slack", "U2", "D3")
    await room.trial()
    await room.cut()
    assert [(chat, thread) for chat, thread, _ in room.sends] == [
        ("D1", None), ("D1", THREAD), ("D2", THREAD), ("D2", None), ("D3", None),
    ]


@pytest.mark.asyncio
async def test_stop_deferral_cannot_overwrite_a_resumed_turns_replacement(room, monkeypatch):
    from storage import quota_episode
    from storage.agent_session_rows import try_reserve_write_lock
    from tests.test_quota_staged import _stage

    await room.person("go")
    tid = room.current.platform_specific["turn_token"]
    first = await _stage(room.current, tid)
    read = quota_episode._due
    with room.engine.connect() as conn:
        effect = read(conn, tid)["effect"]
    assert effect["mid"] == first and quota_episode.claim_room(room.engine, SID, effect)
    loop = asyncio.get_running_loop()
    replacement = []

    def race(conn, key):
        due = read(conn, key)
        # Let the new attempt commit in the read/write gap if the writer is free.
        with room.engine.connect() as other:
            free = try_reserve_write_lock(other)
        if free:
            replacement.append(asyncio.run_coroutine_threadsafe(_stage(room.current, tid, "new"), loop).result(3))
        return due

    with monkeypatch.context() as patch:
        patch.setattr(quota_episode, "_due", race)
        await asyncio.to_thread(quota_episode.finish_room, room.engine, SID, effect, "old", None, deferred=True)
    newest = replacement[0] if replacement else await _stage(room.current, tid, "new")
    with room.engine.connect() as conn:
        assert newest != first and read(conn, tid)["mid"] == newest
    await room.drain()
    assert room.sends == [("C1", THREAD, "new")]


@pytest.mark.asyncio
@pytest.mark.parametrize("open_wait", [False, True])
async def test_missing_client_expires_only_closed_outage(room, monkeypatch, open_wait):
    from storage import quota_episode

    class Later(datetime):
        @classmethod
        def now(cls, tz=timezone.utc):
            return datetime.now(tz) + timedelta(hours=2)

    await room.person("go")
    room.controller.im_clients.clear()
    tid = await room.cut()
    if not open_wait:
        assert quota.cancel_queued(room.engine, SID)
    monkeypatch.setattr(quota_episode, "datetime", Later)
    await room.drain()
    with room.engine.connect() as conn:
        assert bool(quota_episode._due(conn, tid)) == open_wait
    room.start()
    await room.drain()
    assert len(room.sends) == int(open_wait)


@pytest.mark.asyncio
async def test_refusal_including_rate_limit_is_retried_once(room):
    from modules.im.base import SendRejected

    await room.person("go")
    room.outcomes = [SendRejected("429"), SendRejected("429")]
    await room.cut()
    await room.drain()
    await room.drain()
    assert len(room.sends) == 2
    await room.trial()
    await room.cut()
    assert len(room.sends) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent_run", "scheduled"])
async def test_accepted_room_run_cannot_owe_a_second_failure(room, kind):
    from core.scheduled_tasks import TaskExecutionStore
    from core.scheduled_tasks_models import TaskExecutionRequest
    from tests.test_delegation_safety_net import _accept, _send

    requests = TaskExecutionStore()
    h = SimpleNamespace(engine=room.engine, requests=requests)
    if kind == "agent_run":
        run = _send(h, sender="ses_project", recipient=SID)
    else:
        run = TaskExecutionRequest(id="fire", request_type=kind, session_key="slack::channel::C1", session_policy="existing",
                                   session_id=SID, agent_backend="vibey", source_kind="scheduler", prompt="one event")
        requests.enqueue(run)
    spec = {"task_execution_id": run.id, "task_trigger_kind": kind, "source_kind": run.source_kind}
    tid = _accept(h, run, finish=False, provenance={run.id: {"platform_specific": spec}})
    room.current = _build_session_context(SID)
    room.current.platform_specific.update(spec, turn_token=tid, agent_backend="vibey", agent_runtime_turn_token=tid)
    room.controller.scheduled_task_service.request_store = requests
    await room.cut(notify=True, flush=False)
    assert not room.sends and not requests.sqlite_backend.owed_failure_notice(run.id)
    await room.flush()
    await room.drain()
    with room.engine.connect() as conn:
        assert quota.pending(conn, SID)
    assert len(room.sends) == 1 and "continues by itself" in room.sends[0][2]
    assert not requests.sqlite_backend.owed_failure_notice(run.id)
    assert requests.get_run(run.id)["status"] != "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("progress", [False, True])
async def test_room_recut_chain(room, episode, progress):
    await room.person("please do it")
    await room.cut()
    for index in range(3):
        if index == 1:
            room.engine.dispose()
            room.start()
        await room.trial()
        await room.cut(wrote=progress and index == 1)
    await room.person("are you there?")
    await room.cut()
    assert len(room.sends) == 2 + int(progress)
    assert all((channel, thread) == ("C1", THREAD) and "continues by itself" in text
               for channel, thread, text in room.sends)
    with room.engine.connect() as conn:
        assert quota.pending(conn, SID)
        assert not conn.scalar(select(state_meta.c.key).where(state_meta.c.key.startswith("quota_due:")))
    assert not episode[1]


@pytest.fixture
def room_queue(room, episode):
    from tests.test_quota_wait_queue import CALLER, _Queue

    _workbench_session(CALLER, project="proj_caller")
    q = _Queue(*episode, SID)
    ctl = q.gate.controller
    ctl.config.platform = "slack"
    ctl.im_client = room
    ctl.im_clients = ctl.platform_clients = {"slack": room, "avibe": room}
    ctl.platform_settings_managers = {"slack": object(), "avibe": object()}
    ctl.get_im_client_for_context = lambda _: room
    ctl._schedule_controller_callback = lambda callback, *args: room.calls.append((callback, args))
    room.controller, room.gate = ctl, q.gate
    room.gate.bind_context(_build_session_context)
    return q


async def _room_cut(room, q, *, output=False):
    room.current = await asyncio.wait_for(q.started.get(), 3)
    if output:
        from core import message_mirror

        message_mirror.persist_agent_message(room.current, "output", "Partial", metadata={"turn_id": q.turns[-1][0]})
    tid = await room.cut()
    await room.drain()
    with room.engine.connect() as conn:
        owner = quota.pending(conn, SID)
        assert quota.latest_cut_turn_id(owner) == tid
        return owner["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("trial", [False, True])
async def test_ten_room_callbacks_share_the_ack_across_a_recut(room, room_queue, trial):
    q = room_queue
    await room.person("Write the plan")
    owner = await _room_cut(room, q)
    ids = []
    for n in range(10):
        if trial and n == 5:
            await q.recover()
            replacement = await _room_cut(room, q)
            assert replacement != owner
            owner = replacement
        ids.append(await q.fire("callback", f"Child {n} finished"))
        assert await _room_cut(room, q) == owner
    assert len(room.sends) == 1 and not q.asks
    assert all(q.runs.get_run(rid)["wait_state"] == "waiting_for_quota" for rid in ids)
    await q.recover()
    await q.reply("quota_continuation", "All ten ready")
    await room.drain()
    assert room.sends[1:] == [("C1", THREAD, "All ten ready")]
    assert all(q.runs.get_run(rid)["result_text"] == "All ten ready" for rid in ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["output", "person", "thread", "stop", "cli"])
async def test_room_join_only_silences_its_own_empty_automatic_attempt(room, room_queue, change):
    q = room_queue
    await room.person("Write the plan")
    original = await _room_cut(room, q)
    thread = THREAD
    if change == "person":
        await room.person("Are you there?")
        assert await _room_cut(room, q) == original
        assert len(room.sends) == 2
    elif change == "thread":
        thread = "1700000000.000200"
        with room.engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(session_anchor="slack_" + thread))
    elif change == "stop":
        assert (await q.gate.cancel(SID, person_stop=True))["ok"]
    await q.fire("cli" if change == "cli" else "callback", "Check the build")
    owner = await _room_cut(room, q, output=change == "output")
    assert (owner != original) == (change == "stop")
    assert [s[1] for s in room.sends] == [THREAD, thread]
    assert all("continues by itself" in s[2] for s in room.sends)


@pytest.mark.asyncio
async def test_two_room_tasks_after_slash_stop_stay_quiet_and_stoppable(room, room_queue):
    from tests.test_quota_continuation import _im_stop

    q = room_queue
    await room.person("Write the plan")
    original = await _room_cut(room, q)
    one = await q.fire("scheduled", "First report")
    two = await q.fire("scheduled", "Second report")
    q.queued(one, two)
    handler, _, send = _im_stop(q.gate, AsyncMock())
    handler.controller.session_handler.get_session_info = lambda _: (SID, "/", SID)
    for press in (1, 2):
        assert await handler.handle_im_stop(_build_session_context(SID, user_id="U1"))
        await room.flush()
        assert send.await_count == press and send.await_args.args[1] == "command.stop.waitCanceled"
        with room.engine.connect() as conn:
            assert not quota.pending(conn, SID)
        if q.started.empty():
            await q.gate.drain_delivery_queue(SID)
        if press == 1:
            assert await _room_cut(room, q) != original
            q.queued(two)
            await q.recover()
            await _room_cut(room, q)
            assert q.runs.get_run(one)["wait_state"] == "waiting_for_quota"
    assert len(room.sends) == 1 and q.runs.get_run(one)["status"] == "canceled"
    await q.reply("scheduled", "Second ready")
    await room.drain()
    assert room.sends[1:] == [("C1", THREAD, "Second ready")]
    assert q.runs.get_run(two)["result_text"] == "Second ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["lookup_error", "stage_error", "ordinary"])
async def test_no_positive_receipt_sends_directly(room, mode):
    await room.person("go")
    if mode == "stage_error":
        with room.engine.begin() as conn:
            conn.exec_driver_sql("CREATE TRIGGER no_due BEFORE INSERT ON state_meta WHEN NEW.key LIKE 'quota_due:%' "
                                 "BEGIN SELECT RAISE(ABORT,'no pending receipt'); END")
    if mode == "ordinary":
        await emit_backend_failure(room.controller, room.current, "vibey", "ordinary failure")
    else:
        await room.cut(lookup_error=mode == "lookup_error", flush=False)
    assert not room.calls
    assert room.sends == [("C1", THREAD, "ordinary failure" if mode == "ordinary" else "Fixture quota used up.")]
    with room.engine.connect() as conn:
        assert conn.scalars(select(messages.c.type).where(messages.c.session_id == SID, messages.c.author == "agent")).all() == ["notify"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["busy", "lost_callback", "lost_reply", "two_unknowns", "lost_mark"])
async def test_room_recovers_at_most_one_unknown_send(room, mode, monkeypatch):
    from storage import quota_episode

    await room.person("go")
    tid = await room.cut(flush=False)
    assert not room.sends
    if mode == "busy":
        with room.engine.connect() as blocker:
            blocker.exec_driver_sql("BEGIN IMMEDIATE")
            await asyncio.wait_for(room.flush(), 1)
            assert not room.sends
    elif mode == "lost_mark":
        with monkeypatch.context() as patch:
            patch.setattr(quota_episode, "finish_room", lambda *args, **kwargs: None)
            await room.flush()
    elif mode != "lost_callback":
        room.outcomes = [RuntimeError("no acknowledgement")] + ([None] if mode == "two_unknowns" else [])
        await room.flush()
    with room.engine.connect() as conn:
        assert not quota_episode._read(conn, SID)
        assert quota_episode._due(conn, tid)
    room.engine.dispose()
    room.start()
    await room.drain()
    await room.drain()
    count = 1 if mode in ("busy", "lost_callback") else 2
    assert len(room.sends) == count
    with room.engine.connect() as conn:
        assert not quota_episode._due(conn, tid)
        receipt = quota_episode._read(conn, SID)
        if mode == "two_unknowns":
            assert not receipt
        else:
            assert receipt["push"] == "told"
            assert conn.scalar(select(messages.c.native_message_id).where(messages.c.id == receipt["first"])) == f"m{count}"
    await room.trial()
    await room.cut()
    assert len(room.sends) == count + int(mode == "two_unknowns")


@pytest.mark.asyncio
async def test_room_stop_before_handover_removes_wait_text_and_defeats_silence(room):
    from tests.test_quota_continuation import _im_stop

    await room.person("go")
    await room.cut()
    await room.trial()
    await room.cut(flush=False)
    interrupt = AsyncMock()
    handler, _, sent = _im_stop(room.gate, interrupt)
    handler.controller.session_handler.get_session_info = lambda _: (SID, "/", SID)
    incoming = _build_session_context(SID, user_id="U1")
    assert await handler.handle_im_stop(incoming)
    assert not interrupt.await_count and sent.await_count == 1
    with room.engine.connect() as conn:
        assert not quota.pending(conn, SID)
    await room.flush()
    assert room.sends[1:] == [("C1", THREAD, "Fixture quota used up.")]


@pytest.mark.asyncio
async def test_room_switch_keeps_ack_for_same_thread(room):
    await room.person("go")
    await room.cut()
    with room.engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(model="other-model"))
    hub = room.controller.model_hub_service
    room.controller.scheduled_task_service._failure_notice_route = lambda sid: ("vibey", "other-model")
    hub.held_trial_matches_route = AsyncMock(side_effect=lambda *args, route: args == route)
    hub._managed_recovery_route = AsyncMock(return_value=SimpleNamespace(backend="vibey", requested_model="other-model"))
    rows, _ = room.gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    assert not await room.gate.recover_outage_head(next(o for o in rows if o.session_id == SID))
    with room.engine.connect() as conn:
        assert store.outage_route(conn, quota.pending(conn, SID)) == ("vibey", "other-model")
    await room.trial()
    await room.cut(model="other-model")
    assert len(room.sends) == 1


@pytest.mark.asyncio
async def test_room_authorization_and_ack_never_cross_threads(room):
    await room.person("go")
    await room.cut()
    other = "1700000000.000200"
    with room.engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(session_anchor="slack_" + other))
    await room.trial()
    await room.cut()
    assert [s[1] for s in room.sends] == [THREAD, other]
    await room.person("again")
    await room.cut(flush=False)
    with room.engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(session_anchor="slack_" + THREAD))
    await room.flush()
    await room.drain()
    assert room.sends[2:] == [("C1", other, "Fixture quota used up.")]
    await room.trial()
    await room.cut()
    assert room.sends[-1][1] == THREAD and "continues by itself" in room.sends[-1][2]


@pytest.mark.asyncio
async def test_workbench_stop_defers_room_line_after_the_turn_has_ended(room, monkeypatch):
    from core.services.running_agents import _stop_active_agent

    await room.person("go")
    await room.cut(flush=False)
    with room.engine.connect() as conn:
        assert not store.active_turn(conn, SID) and quota.pending(conn, SID)
    during_stop = []

    async def interrupt(ctx):
        await room.flush()
        during_stop.extend(room.sends)
        return True

    retire = quota.cancel_queued
    loop = asyncio.get_running_loop()

    def retire_after_drain(*args, **kwargs):
        asyncio.run_coroutine_threadsafe(room.drain(), loop).result(3)
        during_stop.extend(room.sends)
        return retire(*args, **kwargs)

    monkeypatch.setattr(quota, "cancel_queued", retire_after_drain)
    room.controller.command_handler = SimpleNamespace(handle_stop=AsyncMock(side_effect=interrupt))
    result = await _stop_active_agent(room.controller, backend="codex", session_id=SID,
                                      composite_key=None, base_session_id=SID)
    room.controller.command_handler.handle_stop.assert_awaited_once()
    assert result["ok"] and not during_stop
    await room.drain()
    assert room.sends == [("C1", THREAD, "Fixture quota used up.")]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["web", "slash"])
async def test_room_defers_cut_during_busy_stop(room, entry, monkeypatch):
    from tests.test_quota_continuation import _im_stop, _web_stop

    await room.person("go")
    gate = room.gate
    tid = room.current.platform_specific["turn_token"]
    handler, _, _ = _im_stop(gate, AsyncMock())
    handler.controller.session_handler.get_session_info = lambda _: (SID, "/", SID)
    gate._interrupt_target = lambda *_: (None, room.current, None)
    before_release = []
    writer, resume = asyncio.Event(), asyncio.Event()
    wait = gate._wait_for_stop_writer

    async def pause_writer(note, *, accepted):
        if accepted:
            writer.set()
            await resume.wait()
        await wait(note, accepted=accepted)

    monkeypatch.setattr(gate, "_wait_for_stop_writer", pause_writer)

    async def interrupt(ctx):
        blocker.rollback()
        await room.cut()
        with room.engine.connect() as conn:
            before_release.append((bool(quota.pending(conn, SID)), list(room.sends)))
        return True

    handler.handle_stop = interrupt
    with room.engine.connect() as blocker:
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        if entry == "web":
            response, status = await _web_stop(gate, room.engine, monkeypatch)(SID)
            assert status == 200 and json.loads(response.body)["ok"]
        else:
            assert await handler.handle_im_stop(_build_session_context(SID, user_id="U1"))
    # The press has returned; the accepted Stop's writer still owns the fence.
    note = gate._early_stops[tid]
    try:
        await asyncio.wait_for(writer.wait(), 2)
        await room.drain()
        assert not room.sends
    finally:
        resume.set()
        await asyncio.wait_for(note.task, 3)
    assert before_release == [(True, [])]
    with room.engine.connect() as conn:
        assert not quota.pending(conn, SID)
    await room.drain()
    assert room.sends == [("C1", THREAD, "Fixture quota used up.")]


@pytest.mark.asyncio
@pytest.mark.parametrize("archived", [True, False])
async def test_moved_channel_only_gets_plain_original_unless_archived(room, archived):
    await room.person("go")
    await room.cut(flush=False)
    with room.engine.begin() as conn:
        scope = upsert_scope(conn, "slack", "channel", "C2", now=store.turn_now_iso())
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(
            scope_id=scope, status="archived" if archived else "active"))
    await room.flush()
    await room.drain()
    assert room.sends == ([] if archived else [("C1", THREAD, "Fixture quota used up.")])
    with room.engine.connect() as conn:
        assert not conn.scalar(select(state_meta.c.key).where(state_meta.c.key == f"quota_alert:{SID}"))


@pytest.mark.asyncio
@pytest.mark.parametrize("press", ["before", "after_claim", "other_session"])
async def test_room_stop_fence_is_local_checked_after_claim_and_expires(room, monkeypatch, press):
    from core import session_turns

    await room.person("go")
    await room.cut(flush=False)
    pressed, release = asyncio.Event(), asyncio.Event()
    clock = SimpleNamespace(monotonic=lambda: 1.0)
    monkeypatch.setattr(session_turns, "time", clock)

    async def stall(_):
        pressed.set()
        await release.wait()
        return "stale_released"

    monkeypatch.setattr(room.gate, "_early_person_stop", stall)
    claimed, hand_over = asyncio.Event(), asyncio.Event()
    run = room.gate._run_off_loop

    async def pause_after_claim(operation):
        result = await run(operation)
        if isinstance(result, str) and not claimed.is_set():
            claimed.set()
            await hand_over.wait()
        return result

    if press == "after_claim":
        monkeypatch.setattr(room.gate, "_run_off_loop", pause_after_claim)
        sending = asyncio.create_task(room.flush())
        await asyncio.wait_for(claimed.wait(), 2)
    sid = "ses_project" if press == "other_session" else SID
    task = asyncio.create_task(room.gate.cancel(sid, person_stop=True))
    try:
        await asyncio.wait_for(pressed.wait(), 1)
        if press == "after_claim":
            hand_over.set()
            await sending
            from storage import quota_episode

            with room.engine.connect() as conn:
                assert quota_episode._due(conn, room.current.platform_specific["turn_token"])["attempts"] == 0
        else:
            await room.flush()
        assert len(room.sends) == int(press == "other_session")
        clock.monotonic = lambda: 121.0
        await room.drain()
        assert len(room.sends) == 1
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_failed_stop_does_not_silence_room(room, monkeypatch):
    await room.person("go")
    with monkeypatch.context() as patch:
        patch.setattr(room.gate, "_early_person_stop", AsyncMock(side_effect=RuntimeError("stop failed")))
        with pytest.raises(RuntimeError, match="stop failed"):
            await room.gate.cancel(SID, person_stop=True)
    await room.cut()
    assert len(room.sends) == 1


@pytest.mark.asyncio
async def test_acknowledged_send_retries_only_its_mark_and_keeps_plain_history(room):
    await room.person("go")
    with room.engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER deny_mark BEFORE UPDATE OF type ON messages WHEN NEW.type='notify' "
                             "BEGIN SELECT RAISE(ABORT, 'no mark'); END")
    await room.cut()
    with room.engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER deny_mark")
    assert quota.cancel_queued(room.engine, SID)
    await room.drain()
    assert len(room.sends) == 1 and "continues by itself" in room.sends[0][2]
    with room.engine.connect() as conn:
        row = conn.execute(select(messages).where(messages.c.session_id == SID, messages.c.type == "notify")).one()
        assert row.native_message_id == "m1" and row.content_text == "Fixture quota used up."
        assert json.loads(row.metadata_json)["room_sent_text"] == room.sends[0][2]


@pytest.mark.asyncio
async def test_missing_platform_never_sends_through_the_default(room):
    await room.person("go")
    room.controller.im_clients = {"telegram": room}
    await room.cut()
    await room.drain()
    assert not room.sends


@pytest.mark.asyncio
async def test_recovery_does_not_overtake_slow_send(room):
    await room.person("go")
    await room.cut(flush=False)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def slow(*args, **kwargs):
        calls.append(True)
        started.set()
        if len(calls) == 1:
            await release.wait()
        return "slow"

    room.send_message = slow
    sending = asyncio.create_task(room.flush())
    try:
        await asyncio.wait_for(started.wait(), 2)
        await room.drain()
    finally:
        release.set()
        await sending
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_late_handover_does_not_borrow_a_successors_wait(room):
    await room.person("go")
    await room.cut(flush=False)
    first = room.calls.pop()
    await room.person("again")
    await room.cut()
    room.calls.append(first)
    await room.flush()
    assert len(room.sends) == 2 and room.sends[1][2] == "Fixture quota used up."


@pytest.mark.asyncio
async def test_crash_after_each_claim_cannot_send_a_third_time(room, monkeypatch):
    from storage import quota_episode

    await room.person("go")
    monkeypatch.setattr(quota_episode, "finish_room", lambda *args, **kwargs: None)
    tid = await room.cut()
    for _ in range(3):
        room.start()
        await room.drain()
    assert len(room.sends) == 2
    with room.engine.connect() as conn:
        assert not quota_episode._due(conn, tid) and not quota_episode._read(conn, SID)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["crash", "settlement"])
async def test_recovery_before_terminal_uses_the_same_room_and_no_web_push(room, episode, fault):
    from tests.test_quota_continuation import _evidence
    from tests.test_quota_staged import _end, _stage

    await room.person("go")
    tid = room.current.platform_specific["turn_token"]
    await _stage(room.current, tid)
    assert not room.sends
    if fault == "settlement":
        with room.engine.begin() as conn:
            conn.exec_driver_sql("CREATE TRIGGER no_end BEFORE UPDATE ON session_turns WHEN NEW.state='terminal' "
                                 "BEGIN SELECT RAISE(ABORT,'failed end'); END")
        result = await room.gate._schedule_delivered_terminal_off_loop(
            session_id=SID, turn_id=tid, outcome="failed", settled_by="result",
            evidence=_evidence(backend="vibey"), fallback_agent_status=None,
        )
        assert result.get("defer_queue_resume")
        await room.flush()
    else:
        room.engine.dispose()
        room.start()
        await room.drain()
    assert room.sends == [("C1", THREAD, "ordinary failure")]
    with room.engine.connect() as conn:
        assert store.get_turn(conn, tid)["state"] == "active"
    if fault == "crash":
        assert _end(room.gate, tid, evidence=_evidence(backend="vibey"))["changed"]
    await room.flush()
    await room.drain()
    assert len(room.sends) == 1 and not episode[1]


@pytest.mark.asyncio
async def test_saved_tool_is_progress_and_twelve_steps_take_one_writer(room, monkeypatch):
    from core.message_mirror import persist_agent_message_async
    from storage import agent_session_rows

    await room.person("go")
    await room.cut()
    await room.trial()
    with monkeypatch.context() as patch:
        reserve = agent_session_rows.try_reserve_write_lock
        attempts = []

        def counted(conn):
            attempts.append(True)
            return reserve(conn)

        patch.setattr(agent_session_rows, "try_reserve_write_lock", counted)
        for i in range(12):
            await persist_agent_message_async(room.current, "tool_call", f"checking {i}")
        assert len(attempts) == 1
    await room.cut()
    assert len(room.sends) == 2


@pytest.mark.asyncio
async def test_timed_room_line_uses_existing_localized_projection(room):
    room.controller.config.language = "zh"
    await room.person("go")
    reset = datetime.now(timezone.utc) + timedelta(minutes=12)
    await room.cut(reset=reset)
    assert len(room.sends) == 1
    assert room.sends[0][2] == "Fixture 额度已用完，约 15 分钟后恢复，届时自动继续。"
    assert reset.astimezone().strftime("%H:%M") not in room.sends[0][2]
    with room.engine.connect() as conn:
        stored = conn.execute(
            select(messages.c.content_text).where(messages.c.session_id == SID, messages.c.type == "notify")
        ).scalar_one()
        assert stored == "Fixture 额度已用完。"


@pytest.mark.asyncio
@pytest.mark.parametrize("language,timeless,timed_15m", [
    ("zh", "Fixture 额度已用完。", "Fixture 额度已用完，约 15 分钟后恢复。"),
    ("en", "Fixture quota used up.", "Fixture quota used up. Back in about 15 minutes."),
])
async def test_immediate_room_quota_send_computes_duration_and_stores_timeless(room, language, timeless, timed_15m):
    room.controller.config.language = language
    await room.person("go")
    token = room.current.platform_specific["turn_token"]
    reset = datetime.now(timezone.utc) + timedelta(minutes=12)
    room.controller.model_hub_turn_gateway = SimpleNamespace(correlation=SimpleNamespace(
        quota_cut_facts=lambda t, backend: None,
        terminal_projection=lambda t, backend: replace(EXHAUSTED, quota_notice=QuotaNotice("Fixture", reset_at=reset)),
    ))
    await emit_backend_failure(room.controller, room.current, "vibey", "raw provider text")
    for _ in range(150):
        with room.engine.connect() as conn:
            if store.get_turn(conn, token)["state"] == "terminal":
                break
        await asyncio.sleep(0.01)
    assert room.sends == [("C1", THREAD, timed_15m)]
    with room.engine.connect() as conn:
        stored = conn.execute(
            select(messages.c.content_text).where(messages.c.session_id == SID, messages.c.type == "notify")
        ).scalar_one()
        assert stored == timeless
