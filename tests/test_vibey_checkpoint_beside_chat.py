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
from tests.test_vibey_agent import SESSION, engine, session  # noqa: F401
from tests.test_vibey_agent_context import _texts, _turn, tokens
from tests.test_vibey_checkpoint_steps import Barrier, mind_edit, setup_checkpoint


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
        assert session_id == SESSION
        yield FakeModelRouter(self.provider, (selection,))


@pytest.mark.parametrize("hard", [False, True])
async def test_answer_while_checkpoint_is_held_and_publish_only_at_next_boundary(engine, session, tmp_path, hard):
    barrier = Barrier()

    async def chat(request, cancel):
        if is_checkpoint(request):
            await barrier.hold()  # a synchronous regression waits on the same barrier
        yield Done(assistant("first answer"))

    harness = setup_checkpoint(engine, tmp_path, chat, [Done(assistant("second answer"))], [Done(assistant("third"))])
    beside = Beside(harness, barrier.stream)
    await _turn(harness, tokens(23_700))
    first = asyncio.create_task(_turn(harness, tokens(26_500)))
    try:
        await asyncio.wait_for(barrier.entered.wait(), 5)
        await asyncio.wait_for(asyncio.shield(first), 1)
        assert _texts(harness, "result") == ["noted", "first answer"]
        assert not any(is_checkpoint(req) for req in harness.provider.requests)
        late = "after freeze" + (tokens(13_000) if hard else "")
        second = asyncio.create_task(_turn(harness, late))
        if hard:
            await asyncio.wait_for(beside.lane.waiting.wait(), 5)
            assert not second.done()
        else:
            await asyncio.wait_for(second, 5)
            assert _texts(harness, "result")[-1] == "second answer"
        assert len(beside.provider.requests) == 1
        assert not any(row.kind == "compaction" for row in await harness.context_rows())
    finally:
        barrier.release.set()
        await asyncio.wait_for(first, 5)
    await asyncio.wait_for(second, 5)
    await asyncio.wait_for(beside.lane.join(SESSION), 5)
    journal = harness.agent._transcript
    if not hard:
        assert Step.decode(await journal.checkpoint_work(SESSION), SESSION).complete
        assert not any(row.kind == "compaction" for row in await harness.context_rows())
        await _turn(harness, "last question")
    chat_request = harness.provider.requests[-1]
    assert checkpoint_message(chat_request)
    assert [row.kind for row in await harness.context_rows()].count("compaction") == 1
    assert await journal.checkpoint_work(SESSION) is None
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
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("in time"))])
    beside = Beside(harness, [Done(assistant("", calls=[mind_edit(tmp_path)]))], barrier.stream)
    await _turn(harness, tokens(23_700))
    request = harness.request(tokens(26_500))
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
            later = harness.request("stopped question " + tokens(13_000))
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
            harness.controller.hub_limits = {"context_window": 62_000, "max_output_tokens": 4_096}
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
