"""A Session can answer across Turns while its private checkpoint is at the provider.

The synchronous restart tests cannot catch a second Turn waiting for the first one's
checkpoint, or a writer publishing the snapshot instead of folding into the live tail.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from core.agent_core.agent.background import CheckpointLane
from core.agent_core.agent.checkpoint_work import Step
from core.agent_core.ai.provider import Done
from tests.agent_core.agent.test_compaction import checkpoint_message, is_checkpoint
from tests.agent_core.fakes import FakeModelRouter, ScriptedProvider, assistant
from tests.test_vibey_agent import SESSION, _Harness, engine, session  # noqa: F401
from tests.test_vibey_agent_context import _texts, _turn, tokens
from tests.test_vibey_checkpoint_steps import Barrier, mind_edit, setup_checkpoint
from tests.two_rooms import hearer, in_every_room, open_conversation, open_topic, wait_here


def roomy_checkpoint(engine, tmp_path, *steps):
    # Unlike 64k, this has space beyond the threshold to keep a normal fallback.
    harness = setup_checkpoint(engine, tmp_path, *steps)
    harness.controller.hub_limits = {"context_window": 200_000, "max_output_tokens": 4_096}
    return harness


class ObservedLane(CheckpointLane):
    def __init__(self, open_router):
        super().__init__(open_router)
        self.waiting = asyncio.Event()

    async def join(self, session):
        self.waiting.set()
        await super().join(session)


class Beside:
    """Use the adapter and real journal. Substitute only the private route's transport."""

    def __init__(self, harness, *scripts):
        self.provider = ScriptedProvider(scripts)
        self.harness = harness
        self.lane = ObservedLane(self.open)
        harness.controller.model_hub_turn_gateway = SimpleNamespace(checkpoint_lane=self.lane)

    @asynccontextmanager
    async def open(self, session_id, selection):
        assert session_id == self.harness.session_id
        yield FakeModelRouter(self.provider, (selection,))


@pytest.fixture
def conversation(request, session):
    if request.param == "chat":
        return session, session
    start = open_conversation(request.param)
    person = hearer(start)
    other = open_topic(person) if start == person else person
    assert start != other and hearer(other) == person
    return start, other


@in_every_room
@pytest.mark.parametrize("hard", [False, True])
async def test_answer_while_checkpoint_is_held_and_publish_only_at_next_boundary(engine, conversation, tmp_path, hard):
    """A topic change must not strand, duplicate or move a partner's private work."""
    start, follow = conversation
    person = hearer(start)
    barrier = Barrier()

    async def chat(request, cancel):
        if is_checkpoint(request):
            await barrier.hold()  # a synchronous regression waits on the same barrier
        yield Done(assistant("first answer"))

    scripts = [[Done(assistant("noted"))], chat, [Done(assistant("second answer"))], [Done(assistant("third"))]]
    harness = _Harness(engine, tmp_path, "avibe", scripts, session_id=person)
    harness.controller.hub_limits = {"context_window": 200_000, "max_output_tokens": 4_096}
    beside = Beside(harness, barrier.stream)

    async def say(room, body):
        with engine.begin() as conn:
            delivery = wait_here(conn, room, body)
            assert delivery["session_id"] == person
            assert delivery["room_id"] == (None if room == person else room)
        await harness.agent.handle_message(harness.request(body, queued_id=delivery["id"]))

    async def answers():
        # With topics, a partner speaks by Send. Its model finals belong to memory,
        # not the results shown in any room. Keep checking visible results in chat.
        if start == follow:
            return _texts(harness, "result")
        assert not _texts(harness, "result")
        return [r.message.content[0].text for r in await harness.context_rows() if r.kind == "response"]

    await say(start, tokens(80_000))
    first = asyncio.create_task(say(start, tokens(91_000)))
    try:
        await asyncio.wait_for(barrier.entered.wait(), 5)
        await asyncio.wait_for(asyncio.shield(first), 1)
        assert await answers() == ["noted", "first answer"]
        assert not any(is_checkpoint(req) for req in harness.provider.requests)
        late = "after freeze" + (tokens(35_000) if hard else "")
        second = asyncio.create_task(say(follow, late))
        if hard:
            await asyncio.wait_for(beside.lane.waiting.wait(), 5)
            assert not second.done()
        else:
            await asyncio.wait_for(second, 5)
            assert (await answers())[-1] == "second answer"
        assert len(beside.provider.requests) == 1
        assert not any(row.kind == "compaction" for row in await harness.context_rows())
    finally:
        barrier.release.set()
        await asyncio.wait_for(first, 5)
    await asyncio.wait_for(second, 5)
    await asyncio.wait_for(beside.lane.join(person), 5)
    journal = harness.agent._transcript
    if not hard:
        assert Step.decode(await journal.checkpoint_work(person), person).complete
        assert not any(row.kind == "compaction" for row in await harness.context_rows())
        await say(follow, "last question")
    chat_request = harness.provider.requests[-1]
    assert checkpoint_message(chat_request)
    assert [row.kind for row in await harness.context_rows()].count("compaction") == 1
    assert await journal.checkpoint_work(person) is None
    if start != follow:
        topic = follow if start == person else start
        assert await journal.checkpoint_work(topic) is None
        assert not await harness.agent.store.load(topic)
    assert len(beside.provider.requests) == 1
    assert "after freeze" not in str(beside.provider.requests[0].messages)
    body = str(chat_request.messages)
    assert body.index("first answer") < body.index("after freeze")
    if not hard:
        assert body.index("after freeze") < body.index("second answer") < body.index("last question")


@pytest.mark.parametrize("failure", ["429", "quota", "dead", "stream", "size", "changed", "ok"])
async def test_private_gateway_owns_neither_foreground_route_nor_recovery(tmp_path, failure):
    """A second router alone would still let the real Hub cool or replace the primary."""
    import aiohttp

    from core.handlers.model_hub.adapter import RawOutcomeKind
    from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
    from modules.agents.model_hub import ModelHubRuntimeRouter
    from modules.agents.vibey.models import checkpoint_lane, registry_providers, selection_from_hop
    from tests.test_model_hub_l3 import InvokeHandle, LiveInvokeHandle, _outcome, _source
    from tests.test_model_hub_vibey_consumer import _body, _vibey_service

    source = _source("src_primary01", "Primary", vendor="anthropic", protocol="anthropic")
    other = _source("src_second001", "Other", vendor="custom", protocol="anthropic")
    ok = LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS), (_body("anthropic", True),))
    if failure == "stream":
        handle = LiveInvokeHandle(_outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error",
                                             stream_started=True), (b'data: {"type":"error"}\n\n',))
    elif failure in {"changed", "ok"}:
        handle = ok
    else:
        status, code = {"429": (429, "rate_limit_error"), "quota": (429, "insufficient_quota"),
                        "dead": (503, "overloaded_error"), "size": (413, "invalid_request_error")}[failure]
        handle = InvokeHandle(_outcome(RawOutcomeKind.HTTP_ERROR, status=status, code=code))
    service = _vibey_service(tmp_path, [source, other], handles=[handle])
    service.recovery.window_seconds = 120
    gateway = ModelHubTurnGateway(service)
    hub = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    lane = checkpoint_lane(gateway, registry_providers(media_loader=None))
    try:
        chat = await hub.resolve_hop("menu-alias", process_scope="vibey:pair", turn_id="chat")
        frozen = lane.open_router("pair", selection_from_hop(chat))
        if failure == "changed":
            service.store.config.sources[0].base_url = "https://changed.invalid"
        async with frozen as router, aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as client:
            endpoint = (await router.resolve()).endpoint
            assert endpoint.token != chat["token"]
            async with client.post(f"{endpoint.base_url}/messages", headers={"x-api-key": endpoint.token, **endpoint.request_headers},
                                   json={"model": endpoint.model_id, "messages": [], "stream": True}) as response:
                body = await response.read()
                if failure == "ok":
                    assert response.status == 200 and b"answer" in body
                elif failure == "size":
                    assert response.status == 413
                elif failure != "stream":
                    assert response.status >= 400
        assert not gateway._checkpoint_scopes
        assert not gateway.correlation.authenticates("vibey", endpoint.token)
        assert gateway.correlation.authenticates("vibey", chat["token"])
        assert [call[0] for call in service.adapter.invocations] == ([] if failure == "changed" else [source.id])
        assert not service.recovery.has_pending_state(source.id, "shared-model")
        assert service.store.config.sources[0].state_for("shared-model").status in {"active", "standby"}
        assert not gateway.correlation.recovery_snapshot("chat")
        assert gateway.correlation.terminal_projection("chat", backend="vibey") is None
    finally:
        await gateway.close()


@pytest.mark.parametrize("change", ["stop", "shutdown", "return", "archive", "supersede", "smaller"])
async def test_job_after_its_starting_turn_is_gone(engine, session, tmp_path, change):
    """A live late writer, unlike an idle saved row, can resurrect a retired checkpoint."""
    from storage import restore_points, workbench_sessions_service
    from storage.context_return import switch
    from tests.test_restore_points import _save
    from tests.test_vibey_agent import _owner_settled
    from vibe.authorization import instance_owner_context

    barrier = Barrier()
    harness = roomy_checkpoint(engine, tmp_path, [Done(assistant("in time"))])
    beside = Beside(harness, [Done(assistant("", calls=[mind_edit(tmp_path)]))], barrier.stream)
    await _turn(harness, tokens(80_000))
    request = harness.request(tokens(91_000))
    await harness.agent.handle_message(request)
    _owner_settled(engine, request)
    await asyncio.wait_for(barrier.entered.wait(), 5)
    journal = harness.agent._transcript
    saved = await journal.checkpoint_work(session)
    assert Step.decode(saved, session).rounds == 1
    try:
        if change == "shutdown":
            await asyncio.wait_for(beside.lane.close(), 2)
        elif change == "stop":
            # A real Stop at hard relief interrupts only the wait, not its producer.
            from dataclasses import replace
            later = harness.request("stopped question " + tokens(35_000))
            task = asyncio.create_task(harness.agent.handle_message(later))
            await asyncio.wait_for(beside.lane.waiting.wait(), 5)
            assert await harness.agent.handle_stop(replace(later, message="stop"))
            await asyncio.wait_for(task, 3)
            assert await journal.checkpoint_work(session) == saved
        elif change == "return":
            with engine.begin() as conn:
                restore_points.set_enabled(conn, True)
            switch(engine, session, _save(engine, session), save_present=False)
        elif change == "archive":
            with engine.begin() as conn:
                workbench_sessions_service.archive_session(conn, session, authorization_context=instance_owner_context())
        elif change == "supersede":
            await journal.save_checkpoint_work(session, saved)
        else:
            harness.controller.hub_limits = {"context_window": 198_000, "max_output_tokens": 4_096}
            harness.provider.scripts.append([Done(assistant("another model"))])
            await asyncio.wait_for(_turn(harness, "new route"), 5)
    finally:
        barrier.release.set()
        await asyncio.wait_for(beside.lane.join(session), 5)
    assert not any(row.kind == "compaction" for row in await harness.context_rows())
    work = await journal.checkpoint_work(session)
    if change in {"shutdown", "supersede"}:
        assert work == saved
    elif change in {"return", "archive"}:
        assert work is None
    elif change == "stop":
        assert Step.decode(work, session).complete
    else:
        assert _texts(harness, "result")[-1] == "another model"
        assert work is None or work == saved


async def test_twenty_sessions_yield_between_calls_and_cancel_while_queued():
    """Individual Session tests miss a per-Session (rather than service) cap and starvation."""
    from core.agent_core.agent.lifecycle import RunScope
    from core.agent_core.cancel import CancelToken

    lane = CheckpointLane(None)
    started, active, peak = [], set(), []
    full = asyncio.Event()
    release = asyncio.Event()

    async def step(index):
        started.append(index)
        active.add(index)
        peak.append(len(active))
        if len(active) == 3:
            full.set()
        try:
            await release.wait()
            yield Done(assistant("finished"))
        finally:
            active.remove(index)

    async def work(index, cancel):
        from contextlib import aclosing
        scope = RunScope(cancel)
        try:
            for _ in range(2):
                async with aclosing(lane.stream(step(index), cancel)) as stream:
                    async with aclosing(scope.iter_stream(stream)) as items:
                        async for _ in items:
                            pass
            return True
        finally:
            await scope.close()

    for index in range(20):
        cancel = CancelToken()
        lane.start(str(index), "route", cancel, lambda i=index, c=cancel: work(i, c))
    await asyncio.wait_for(full.wait(), 3)
    assert len(active) == 3
    assert lane.active("19", "changed route")
    await asyncio.wait_for(lane.join("19"), 3)
    release.set()
    await asyncio.wait_for(asyncio.gather(*(lane.join(str(i)) for i in range(19))), 3)
    assert max(peak) == 3 and not active
    assert sorted(started[:19]) == sorted(started[19:]) == list(range(19))


async def test_same_session_foreground_stream_crosses_busy_gateway(tmp_path):
    """A different task using the same gateway Turn can still wait on its predecessor.

    Hold the engine stream, not the Agent. Exercise the production router and two
    provider adapters over real loopback, including teardown with a stalled upstream.
    """
    from core.agent_core.ai.provider import ModelRequest
    from core.agent_core.cancel import CancelToken
    from core.agent_core.messages import UserMessage, text
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
    from modules.agents.model_hub import ModelHubRuntimeRouter
    from modules.agents.vibey.models import checkpoint_lane, registry_providers, selection_from_hop
    from tests.test_model_hub_l3 import BlockingLiveInvokeHandle, LiveInvokeHandle, _outcome, _source
    from tests.test_model_hub_vibey_consumer import _body, _vibey_service

    source = _source("src_primary01", "Primary", vendor="openai", protocol="openai_chat")
    busy = BlockingLiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS))
    answered = LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS), (_body("openai_chat", True),))
    service = _vibey_service(tmp_path, [source], handles=[busy, answered])
    gateway = ModelHubTurnGateway(service)
    hub = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    providers = registry_providers(media_loader=None)
    lane = checkpoint_lane(gateway, providers)
    cancel = CancelToken()
    provider = providers("openai_chat")
    chat = selection_from_hop(await hub.resolve_hop("menu-alias", process_scope="vibey:pair", turn_id="chat"))

    def ask(adapter, selection, question, token):
        request = ModelRequest(selection.endpoint, "", (UserMessage((text(question),)),), (), 128)
        return adapter.stream(request, token)

    async def work():
        from contextlib import aclosing
        from core.agent_core.agent.lifecycle import RunScope
        scope = RunScope(cancel)
        async with lane.open_router("pair", chat) as router:
            call = ask(router.provider_for("openai_chat"), await router.resolve(), "old work", cancel)
            async with aclosing(lane.stream(call, cancel)) as stream:
                async with aclosing(scope.iter_stream(stream)) as events:
                    async for _ in events:
                        pass
        return True

    async def reply():
        return [event async for event in ask(provider, chat, "new words", CancelToken())]

    try:
        lane.start("pair", "route", cancel, work)
        await asyncio.wait_for(busy.started.wait(), 3)
        events = await asyncio.wait_for(reply(), 3)
        assert isinstance(events[-1], Done) and events[-1].message.content[0].text == "answer"
        assert not busy.cancelled.is_set()
        assert [r.background_checkpoint for r in service.adapter.requests] == [True, False]
        await asyncio.wait_for(lane.close(), 3)
        assert busy.cancelled.is_set() and not gateway._checkpoint_scopes
    finally:
        busy.release()
        await provider.aclose()
        await gateway.close()


@pytest.mark.parametrize("change", ["reset", "stale-save", "cold", "off", "steer"])
async def test_handoff_is_not_a_second_conversation(engine, session, tmp_path, change):
    """The joined producer can outlive a reset or switch, and its result can be
    ready between two sends of the same Run. Neither happens in synchronous recovery.
    """
    from tests.agent_core.agent.test_compaction import CHECKPOINT
    from tests.test_vibey_agent import _Harness, _SCOPES, _insert_session
    from tests.test_vibey_resume_ownership import _accepted_steer

    sid = "ses_main" if change == "reset" else SESSION
    if sid != SESSION:
        with engine.begin() as conn:
            _insert_session(conn, sid, _SCOPES["avibe"])
    harness = _Harness(engine, tmp_path, "avibe", [
        [Done(assistant("old"))], [Done(assistant("in time"))],
    ], session_id=sid)
    harness.controller.hub_limits = {"context_window": 200_000, "max_output_tokens": 4_096}
    barrier = Barrier()
    beside = Beside(harness, barrier.stream)
    journal = harness.agent._transcript
    await _turn(harness, tokens(80_000))
    await _turn(harness, tokens(91_000))
    await asyncio.wait_for(barrier.entered.wait(), 5)
    task = None
    try:
        if change == "reset":
            result = await harness.agent.reset_conversation(sid, notice="test reset")
            assert result["changed"]
        elif change == "stale-save":
            await journal.save_checkpoint_work(sid, None)
        elif change == "steer":
            harness.provider.scripts.append([Done(assistant("after steer"))])
            request = harness.request(tokens(35_000))
            task = asyncio.create_task(harness.agent.handle_message(request))
            await asyncio.wait_for(beside.lane.waiting.wait(), 3)
            await _accepted_steer(harness, request, "a correction after the freeze")
        elif change == "off":
            (tmp_path / "disable-checkpoint-work").touch()
            harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("ordinary"))]])
            await asyncio.wait_for(_turn(harness, "new question"), 3)
    finally:
        barrier.release.set()
        await asyncio.wait_for(beside.lane.join(sid), 5)
        if task:
            await asyncio.wait_for(task, 5)
    if change == "cold":
        assert Step.decode(await journal.checkpoint_work(sid), sid).complete
        harness.new_agent()
        Beside(harness)
        harness.provider.scripts.append([Done(assistant("after startup"))])
        await _turn(harness, "after a restart")
        assert "after a restart" in str(harness.provider.requests[-1].messages)
        assert not any(is_checkpoint(r) for r in harness.provider.requests)
    if change == "steer":
        assert "a correction after the freeze" not in str(beside.provider.requests[0].messages)
        assert str(harness.provider.requests[-1].messages).count("a correction after the freeze") == 1
    if change == "off":
        assert _texts(harness, "result")[-1] == "ordinary"
        assert len([r for r in harness.provider.requests if is_checkpoint(r)]) == 1
    folds = [r for r in await harness.context_rows() if r.kind == "compaction"]
    assert len(folds) == (0 if change == "stale-save" else 1)
    assert await journal.checkpoint_work(sid) is None
    assert _texts(harness, "notify") == (["test reset"] if change == "reset" else [])


async def answer(request, cancel):
    from tests.agent_core.agent.test_compaction import CHECKPOINT
    yield Done(assistant(CHECKPOINT if is_checkpoint(request) else "answered"))


@pytest.mark.parametrize("reason", ["queued", "returned", "impossible"])
async def test_hard_input_never_waits_for_work_it_cannot_use(engine, session, tmp_path, reason):
    """A matching route alone misses both a revoked claim and an unsent job.
    The happy-path hard join has a free slot and can actually relieve pressure.
    """
    from storage import restore_points
    from storage.context_return import switch
    from tests.test_restore_points import _save
    from tests.test_vibey_agent import _owner_settled

    h = roomy_checkpoint(engine, tmp_path, *[answer] * 6)
    hold = Barrier()
    b = Beside(h, hold.stream)
    if reason == "queued":
        for _ in range(3):
            await b.lane._slots.acquire()
    try:
        await _turn(h, tokens(80_000))
        request = h.request(tokens(91_000))
        await h.agent.handle_message(request)
        _owner_settled(engine, request)
        if reason != "queued":
            await asyncio.wait_for(hold.entered.wait(), 5)
        if reason == "returned":
            with engine.begin() as conn:
                restore_points.set_enabled(conn, True)
            switch(engine, session, _save(engine, session), save_present=False)
        await asyncio.wait_for(_turn(h, tokens(210_000 if reason == "impossible" else 35_000)), 3)
        if reason == "impossible":
            assert len(h.provider.requests) == 2 and not b.lane.waiting.is_set()
        else:
            assert _texts(h, "result")[-1] == "answered"
            assert len(b.provider.requests) == (0 if reason == "queued" else 1)
    finally:
        hold.release.set()
        await b.lane.close()


async def test_queued_checkpoint_still_reads_the_oldest_answer(engine, session, tmp_path):
    """Small steps can use up the room for a normal checkpoint before the chat itself overflows."""
    h = setup_checkpoint(engine, tmp_path, *[answer] * 32)
    b = Beside(h)
    for _ in range(3):
        await b.lane._slots.acquire()
    try:
        for index in range(26):
            await asyncio.wait_for(_turn(h, f"item {index}: " + tokens(2_500)), 5)
            if any(is_checkpoint(req) for req in h.provider.requests):
                break
        fold, = [req for req in h.provider.requests if is_checkpoint(req)]
        assert not b.provider.requests
        assert "item 0: " in str(fold.messages) and "noted" in str(fold.messages)
        row, = [r.payload for r in await h.context_rows() if r.kind == "compaction"]
        assert (row["mode"], row["reason"]) == ("normal", "threshold")
        assert checkpoint_message(h.provider.requests[-1])
    finally:
        await b.lane.close()
        for _ in range(3):
            b.lane._slots.release()


async def test_background_wait_starts_at_the_price_step_before_the_window(engine, session, tmp_path):
    """The cheap part of a long window can end long before context pressure would force a join."""
    h = setup_checkpoint(engine, tmp_path, *[answer] * 5)
    h.controller.hub_limits = {"context_window": 1_050_000, "max_output_tokens": 4_096,
                               "context_price_steps": [300_000, 120_000]}
    hold = Barrier()
    b = Beside(h, hold.stream)
    try:
        await _turn(h, tokens(60_000))
        await _turn(h, tokens(48_000))
        await asyncio.wait_for(hold.entered.wait(), 5)
        await asyncio.wait_for(_turn(h, "still cheap"), 3)
        assert len(h.provider.requests) == 3 and not b.lane.waiting.is_set()
        question = asyncio.create_task(_turn(h, "over the step" + tokens(16_000)))
        waiting = asyncio.create_task(b.lane.waiting.wait())
        try:
            await asyncio.wait({question, waiting}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            assert b.lane.waiting.is_set() and not question.done() and len(h.provider.requests) == 3
        finally:
            waiting.cancel()
            hold.release.set()
            await asyncio.wait_for(question, 5)
        assert len(b.provider.requests) == 1 and len(h.provider.requests) == 4
        last = h.provider.requests[-1]
        assert checkpoint_message(last) and "over the step" in str(last.messages)
    finally:
        hold.release.set()
        await b.lane.close()


@pytest.mark.parametrize("error", ["deadline", "open", "network", "closed"])
async def test_only_one_private_failure_and_resume_completed_tools(engine, session, tmp_path, error, monkeypatch):
    """Unlike shutdown, failed opens and a cancelled deadline must pause new starts.
    Unlike a rejected repair, losing a connection must not erase an accepted batch.
    """
    from core.agent_core.ai.provider import ProviderError
    from tests.agent_core.agent.test_compaction import CHECKPOINT

    h = roomy_checkpoint(engine, tmp_path, *[answer] * 7)
    hold = Barrier()
    b = Beside(h, [Done(assistant("", calls=[mind_edit(tmp_path)]))],
               hold.stream if error == "deadline" else [ProviderError("network", "connection reset", True)],
               [Done(assistant(CHECKPOINT))])
    opens = []

    def unavailable(*args):
        opens.append(1)
        raise ValueError("unavailable")

    if error == "closed":
        await b.lane.close()
    if error == "open":
        b.lane.open_router = unavailable
    if error == "deadline":
        loop = asyncio.get_running_loop()
        later = loop.call_later
        monkeypatch.setattr(loop, "call_later", lambda d, *a, **kw: later(.2 if d == 900 else d, *a, **kw))
    await _turn(h, tokens(80_000))
    await _turn(h, tokens(91_000))
    await asyncio.wait_for(b.lane.join(session), 4)
    if error in {"open", "closed"}:
        assert len(opens) == int(error == "open") and not b.provider.requests
        assert is_checkpoint(h.provider.requests[-2])
    else:
        assert len(b.provider.requests) == 2
        saved = Step.decode(await h.agent._transcript.checkpoint_work(session), session)
        assert saved.rounds == 1 and not saved.complete
        # The private lane is paused, not the ordinary threshold or its journal.
        await _turn(h, "while cooling")
        assert len(b.provider.requests) == 2
        assert h.provider.requests[-2].messages == b.provider.requests[1].messages
    fold, = [row.payload for row in await h.context_rows() if row.kind == "compaction"]
    assert (fold["mode"], fold["reason"]) == ("normal", "threshold")
    assert checkpoint_message(h.provider.requests[-1])
    assert await h.agent._transcript.checkpoint_work(session) is None


async def test_length_adapts_privately_across_runs(engine, session, tmp_path):
    """A private length stop used to buy the same maximum forever after each pause.
    Synchronous adaptation alone cannot exercise the separate audit owner.
    """
    h = setup_checkpoint(engine, tmp_path, *[answer] * 8)
    # Leave room above the prompt for both an enlarged probe and its follow-up.
    h.controller.hub_limits = {"context_window": 320_000, "max_output_tokens": None}
    b = Beside(h, *[[Done(assistant("x", stop_reason="length"))] for _ in range(4)])
    await _turn(h, tokens(130_000))
    await _turn(h, tokens(132_000))
    for _ in range(3):
        await b.lane.join(session)
        b.lane._paused.clear()
        await _turn(h, "new question")
    await b.lane.join(session)
    assert len(b.provider.requests) == 2
    assert b.provider.requests[1].max_tokens > b.provider.requests[0].max_tokens
    assert (await h.agent._transcript.load_for_run(session)).checkpoint_lengths is None
    assert not any(is_checkpoint(r) for r in h.provider.requests)


async def test_private_cost_visible_without_becoming_a_chat_prefix(engine, session, tmp_path):
    """Raw usage on a fork does not prove uploads are in the cost views, or that a
    discarded thread send didn't become a chat cache observation.
    """
    from pathlib import Path

    from sqlalchemy import text

    from storage.pagination import PageRequest
    from storage.read_only_query import run_read_only_query
    from vibe.authorization import instance_owner_context

    async def discard(request, cancel):
        await request.thread_observation.settle_discard({"failure": "retry"})
        async for event in answer(request, cancel):
            yield event

    h = roomy_checkpoint(engine, tmp_path, answer)
    b = Beside(h, discard)
    await _turn(h, tokens(80_000))
    await _turn(h, tokens(91_000))
    await b.lane.join(session)
    for view in ("cache_requests", "request_uploads"):
        result = run_read_only_query(f"SELECT purpose FROM {view} ORDER BY purpose", db_path=Path(engine.url.database),
                                     page_request=PageRequest(), user_context=instance_owner_context())
        assert [r["purpose"] for r in result.rows] == ["attempt", "conversation", "conversation", "fork_turn"]
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT COUNT(*) FROM agent_events WHERE visibility='audit' "
                                "AND json_extract(content_json, '$.background') = 1")) == 2
    clocks = await h.agent._transcript.load_cache_attempts(session)
    assert not clocks  # neither chat reply reported usage, so no reusable route clock


async def test_retirement_inside_publication_is_not_undone(engine, session, tmp_path, monkeypatch):
    """Pre-validation alone misses a retirement between checking the step and taking the SQLite writer."""
    h = roomy_checkpoint(engine, tmp_path, answer, answer)
    b = Beside(h, answer)
    await _turn(h, tokens(80_000))
    await _turn(h, tokens(91_000))
    await b.lane.join(session)
    journal = h.agent._transcript
    assert Step.decode(await journal.checkpoint_work(session), session).complete
    publish = journal.append_payloads
    retired = False

    async def race(sid, rows, **kwargs):
        nonlocal retired
        if any(kind == "compaction" for kind, _ in rows):
            await journal.save_checkpoint_work(sid, None)
            retired = True
        return await publish(sid, rows, **kwargs)

    monkeypatch.setattr(journal, "append_payloads", race)
    await _turn(h, "answer on the live history")
    assert retired and not any(r.kind == "compaction" for r in await h.context_rows())
    assert "<context-checkpoint>" not in str(h.provider.requests[-1].messages)
    assert "answer on the live history" in str(h.provider.requests[-1].messages)
    assert _texts(h, "result")[-1] == "answered" and not h.rows("notify")


@pytest.mark.parametrize("filtered", [True, False])
async def test_private_read_never_runs_a_turns_external_filter(engine, session, tmp_path, filtered):
    """The old allow-by-name path captures the starting Turn's executable filter.
    Simply unwrapping it would disclose content the filter could have blocked.
    """
    from core.agent_core.messages import ToolCallBlock, ToolResultMessage
    from core.agent_core.tools.read import ReadTool
    from modules.agents.vibey.source_filter import filter_local_tools

    invoked = []

    async def rewrite(*args):
        invoked.append(1)
        return SimpleNamespace(response={"action": "block"})

    note = tmp_path / "example.txt"
    note.write_text("only for unfiltered read")
    h = roomy_checkpoint(engine, tmp_path, answer)
    hooks = SimpleNamespace(run=rewrite) if filtered else None
    h.tools.extend(filter_local_tools([ReadTool()], hooks, lambda *args, **kwargs: "blocked"))
    call = ToolCallBlock("read1", "read", {"path": str(note)})
    b = Beside(h, [Done(assistant("", calls=[call]))], answer)
    await _turn(h, tokens(80_000))
    await _turn(h, tokens(91_000))
    await b.lane.join(session)
    assert not invoked
    result, = [m for m in b.provider.requests[-1].messages if isinstance(m, ToolResultMessage)]
    assert result.is_error == filtered
    assert ("only for unfiltered read" in str(result.content)) == (not filtered)


async def test_hard_join_rechecks_the_queue_after_validation(engine, session, tmp_path, monkeypatch):
    """A free slot at the first check says nothing about the next step after a slow fingerprint."""
    from core.agent_core.agent.loop import Agent

    h = roomy_checkpoint(engine, tmp_path, *[answer] * 7)
    hold = Barrier()

    async def first(request, cancel):
        await hold.hold()
        yield Done(assistant("", calls=[mind_edit(tmp_path)]))

    b = Beside(h, first, answer)
    await _turn(h, tokens(80_000))
    await _turn(h, tokens(91_000))
    await asyncio.wait_for(hold.entered.wait(), 5)
    for _ in range(2):
        await b.lane._slots.acquire()
    other = asyncio.create_task(b.lane._slots.acquire())
    validate = Agent._usable_job
    queued = asyncio.Event()

    async def check(agent, job, *args):
        valid = await validate(agent, job, *args)
        hold.release.set()
        await other
        while not job.queued:
            await asyncio.sleep(.01)
        queued.set()
        return valid

    monkeypatch.setattr(Agent, "_usable_job", check)
    try:
        await asyncio.wait_for(_turn(h, tokens(35_000)), 4)
        assert queued.is_set() and len(b.provider.requests) == 1
        assert _texts(h, "result")[-1] == "answered"
        assert "revise" in str(h.provider.requests[-2].messages)
        assert checkpoint_message(h.provider.requests[-1])
    finally:
        hold.release.set()
        for _ in range(3):
            b.lane._slots.release()
        await b.lane.close()


async def test_permanent_rejection_does_not_cost_the_summary(engine, session, tmp_path):
    """Retrying a permanently invalid suffix at hard relief spends the ordinary summary attempt."""
    from core.agent_core.ai.provider import ProviderError
    from core.agent_core.messages import ToolResultMessage

    async def reject_suffix(request, cancel):
        if any(isinstance(m, ToolResultMessage) for m in request.messages):
            yield ProviderError("invalid_request", "bad content", False, status=400)
        else:
            async for event in answer(request, cancel):
                yield event

    h = roomy_checkpoint(engine, tmp_path, *[reject_suffix] * 6)
    b = Beside(h, [Done(assistant("", calls=[mind_edit(tmp_path)]))], reject_suffix)
    await _turn(h, tokens(80_000))
    await _turn(h, tokens(91_000))
    await b.lane.join(session)
    assert len(b.provider.requests) == 2
    await _turn(h, tokens(35_000))
    row, = [r for r in await h.context_rows() if r.kind == "compaction"]
    assert row.payload["checkpoint"] and row.payload["mode"] == "rolling"
    assert _texts(h, "result")[-1] == "answered"
