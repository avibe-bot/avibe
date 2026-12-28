"""Raw-file and token guardrails cannot bound a provider's serialized POST. Observe actual sends."""

import json
from dataclasses import replace

import httpx
import pytest

from core.agent_core.ai import wire_json
from core.agent_core.ai.anthropic import AnthropicAdapter
from core.agent_core.ai.body_budget import BodyBudget
from core.agent_core.ai.image_recovery import ImageTrial, _pictures
from core.agent_core.ai.provider import CheckpointThread, Done, ProviderError, ThreadObservation
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import ToolCallBlock, ToolResultMessage, UserMessage, text
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.vibey.media import MediaSnapshots
from modules.agents.vibey.models import selection_from_hop
from tests.agent_core.ai.test_anthropic_prompt_cache import SUCCESS, _request
from tests.agent_core.ai.test_image_recovery import PROTOCOLS, media, picture, run, sent  # noqa: F401
from tests.agent_core.ai.test_lossless_webp import _noise_png
from tests.agent_core.fakes import InMemoryTranscriptStore, assistant
from tests.test_model_hub_l3 import InvokeHandle, _outcome, _source
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.test_transcript_store_contract import SESSION


def size(body):
    return len(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode())


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("remote", [False, True])
async def test_only_a_refused_or_oversize_body_sheds_history_in_one_batch(protocol, media, monkeypatch, remote):
    # Each snapshot fits the existing per-image guard and the entire history fits the raw byte guard.
    # The last occurrence reuses the oldest token. A digest-wide cut would silently drop the new input.
    store = InMemoryTranscriptStore()
    raw = [_noise_png((w, 80)) for w in (80, 81, 82, 83)]
    pictures = [await picture(media, data, f"{i}.png") for i, data in enumerate(raw)]
    for i, block in enumerate(pictures):
        await store.consume_input(SESSION, f"old-{i}", UserMessage((text(f"- Image: /picture/{i}.png"), block)))
        await store.append_response(SESSION, assistant(), final=True)
    original = await store.load(SESSION)
    if not remote:
        monkeypatch.setattr(wire_json, "MAX_BODY_BYTES", 90_000, raising=False)
    bodies, reason = await run(protocol, media, store, ["size"] if remote else [], status=413, blocks=(pictures[0],))
    assert reason == "completed"
    assert len(bodies) == (2 if remote else 1)
    if remote:
        assert len(list(_pictures(bodies[0]))) == 5
    else:
        assert all(size(body) <= 90_000 for body in bodies)
    last = bodies[-1]
    assert all(f"/picture/{i}.png" in json.dumps(last) for i in range(4))
    assert sent(last, raw[0]) and not sent(last, raw[1])
    assert not sent(last, raw[2]) and (remote or sent(last, raw[3]))
    assert len(list(_pictures(last))) == (1 if remote else 2)
    assert (await store.load(SESSION))[:len(original)] == original
    assert not media.refused_images("first")
    cold = MediaSnapshots(media._engine, media._root)
    later, reason = await run(protocol, cold, store, [], turn="later")
    assert reason == "completed" and len(later) == 1
    assert [data for _, _, data in _pictures(later[0])] == [data for _, _, data in _pictures(last)]


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("case", ["text", "pictures", "after_cut"])
async def test_provider_decides_when_the_question_alone_exceeds_the_target(protocol, media, monkeypatch, case):
    monkeypatch.setattr(wire_json, "MAX_BODY_BYTES", 4096)
    store = InMemoryTranscriptStore()
    if case == "after_cut":
        old = await picture(media, _noise_png((79, 80)))
        await store.consume_input(SESSION, "old", UserMessage((text("/old.png"), old)))
        await store.append_response(SESSION, assistant(), final=True)
    raw = [] if case == "text" else [_noise_png((w, 80)) for w in (80, 81)]
    blocks = tuple([await picture(media, data) for data in raw]) or (text("新" * 2000),)
    bodies, reason = await run(protocol, media, store, [], blocks=blocks)
    assert reason == "completed" and len(bodies) == 1 and size(bodies[0]) > 4096
    assert len(list(_pictures(bodies[0]))) == len(raw) and all(sent(bodies[0], data) for data in raw)
    if case == "text":
        assert "新" * 2000 in json.dumps(bodies[0], ensure_ascii=False)
    if case == "after_cut":
        assert "/old.png" in json.dumps(bodies[0])


async def test_reusing_a_token_in_a_replaced_history_does_not_reuse_the_cut(media):
    block = await picture(media, _noise_png((75, 75)))
    for i in range(2):
        store = InMemoryTranscriptStore()
        await store.consume_input(SESSION, f"input-{i}", UserMessage((text(f"- Image: /picture/{i}.png"), block)))
        await store.append_response(SESSION, assistant(), final=True)
        bodies, reason = await run("google", media, store, ["size"] if not i else [], status=413)
        assert reason == "completed"
        assert len(list(_pictures(bodies[-1]))) == i


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_read_paths_survive_and_the_latest_tool_result_is_not_history(protocol, media):
    store = InMemoryTranscriptStore()
    await store.consume_input(SESSION, "input", UserMessage((text("read both"),)))
    for i in range(2):
        call = ToolCallBlock(f"call{i}", "read", {"path": f"/p/{i}.png"})
        await store.append_response(SESSION, assistant("", calls=(call,)), final=False)
        image = await picture(media, _noise_png((75 + i, 72)))
        await store.append_tool_result(SESSION, ToolResultMessage(call.id, "read", (text("image"), image)), details={})
    await store.append_response(SESSION, assistant("", calls=(ToolCallBlock("later", "bash", {}),)), final=False)
    await store.append_tool_result(SESSION, ToolResultMessage("later", "bash", (text("result"),)), details={})
    bodies, reason = await run(protocol, media, store, ["size"], status=413)
    assert reason == "completed" and len(bodies) == 2
    assert all(f"/p/{i}.png" in json.dumps(bodies[-1]) for i in range(2))
    assert not sent(bodies[-1], _noise_png((75, 72))) and sent(bodies[-1], _noise_png((76, 72)))


def _image_route():
    from tests.agent_core.agent.test_compaction import ROOMY

    return replace(ROOMY, endpoint=replace(ROOMY.endpoint, protocol="anthropic", source_identity="first"),
                   capabilities=replace(ROOMY.capabilities, supports_images=True))


async def test_413_does_not_retry_a_closing_request(media, monkeypatch):
    from core.agent_core.ai.registry import create_adapter
    from tests.agent_core.agent import test_compaction as compaction
    from tests.agent_core.fakes import input_row

    store = InMemoryTranscriptStore()
    image = await picture(media, _noise_png((80, 80)))
    await store.consume_input(SESSION, "old", UserMessage((text("/old.png"), image)))
    await store.append_response(SESSION, assistant(), final=True)
    seen = []

    async def closing(message):
        monkeypatch.setattr(wire_json, "MAX_BODY_BYTES", 4096)
        return input_row("closing", "last request")

    def handle(packet):
        seen.append(json.loads(packet.content))
        return httpx.Response(413, text="size") if len(seen) > 1 else httpx.Response(200, text=SUCCESS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = create_adapter("anthropic", client=client, media_loader=media)
        agent = compaction.make_agent(adapter, store=store, selection=_image_route(), closing=closing)
        await compaction.run(agent)
    assert agent.closed and len(seen) == 2
    assert "last request" in json.dumps(seen[1]) and len(list(_pictures(seen[1]))) == 1


@pytest.mark.parametrize("ending, remote, kept", [("stop", False, 1), ("stop", True, 0), ("interrupted", False, 3),
                                                  ("length", False, 3)])
async def test_a_read_batch_does_not_force_a_local_history_drop(media, monkeypatch, ending, remote, kept):
    from core.agent_core.ai.registry import create_adapter
    from tests.agent_core.agent import test_compaction as compaction

    store = InMemoryTranscriptStore()
    await store.consume_input(SESSION, "old", UserMessage((text("compare these"),)))
    calls = tuple(ToolCallBlock(f"call{i}", "read", {"path": f"/p/{i}.png"}) for i in range(3))
    await store.append_response(SESSION, assistant("", calls=calls), final=False)
    for i, call in enumerate(calls):
        image = await picture(media, _noise_png((80 + i, 80)))
        await store.append_tool_result(SESSION, ToolResultMessage(call.id, "read", (text("Read image file"), image)), details={})
    if ending != "interrupted":
        await store.append_response(SESSION, assistant("comparison", stop_reason=ending), final=True)
    if ending == "stop":
        for i in range(3):
            await store.consume_input(SESSION, f"later-{i}", UserMessage((text(f"question {i}"),)))
            await store.append_response(SESSION, assistant(), final=True)
    if not remote:
        monkeypatch.setattr(wire_json, "MAX_BODY_BYTES", 56_000)
    seen = []

    def handle(packet):
        seen.append(json.loads(packet.content))
        if remote and len(packet.content) > 56_000:
            return httpx.Response(413, text="size")
        return httpx.Response(200, text=SUCCESS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = create_adapter("anthropic", client=client, media_loader=media)
        events = await compaction.run(compaction.make_agent(adapter, store=store, selection=_image_route()), "hello")
    assert events[-1].reason == "completed"
    assert [r.payload["mode"] for r in await store.load(SESSION) if r.kind == "compaction"] == []
    assert len(seen) == (2 if remote else 1)
    assert len(list(_pictures(seen[-1]))) == kept
    delivered = json.dumps(seen[-1])
    assert "compare these" in delivered and "hello" in delivered
    if ending == "stop":
        assert "comparison" in delivered
    assert all(call.arguments["path"] in delivered for call in calls)


@pytest.mark.parametrize("remote", [False, True])
async def test_obsolete_cuts_do_not_crowd_out_new_cuts_on_cold_replay(media, monkeypatch, remote):
    scope = (SESSION, "conversation", "first")
    stale = [f"{i:064x}" for i in range(250)]
    media.image_cut(scope, stale)
    store = InMemoryTranscriptStore()
    for i in range(9):
        image = await picture(media, _noise_png((80 + i, 80)))
        await store.consume_input(SESSION, f"old-{i}", UserMessage((text(f"/picture/{i}.png"), image)))
        await store.append_response(SESSION, assistant(), final=True)
    if not remote:
        monkeypatch.setattr(wire_json, "MAX_BODY_BYTES", 90_000)

    def refuse_large(body):
        return "size" if size(body) > 90_000 else None

    for turn in ("cut", "cold"):
        cold = MediaSnapshots(media._engine, media._root)
        bodies, reason = await run("anthropic", cold, store, refuse_large, status=413, turn=turn)
        assert reason == "completed" and len(bodies) == (2 if remote and turn == "cut" else 1)
        count = len(list(_pictures(bodies[-1])))
        assert count == (0 if remote else 2)
        keys = cold.image_cut(scope)
        assert len(keys) == 9 - count and not set(keys).intersection(stale)


@pytest.mark.parametrize("remote", [True, False])
async def test_tool_call_does_not_turn_the_question_into_history(media, monkeypatch, remote):
    from tests.agent_core.ai.test_anthropic_deferred import CLIENT, _sse as tool_response
    from tests.agent_core.ai.test_image_recovery import stream
    from tests.agent_core.fakes import FakeTool

    store = InMemoryTranscriptStore()
    images = [await picture(media, _noise_png((i, 80))) for i in (80, 81, 82)]
    await store.consume_input(SESSION, "old", UserMessage((text("/old.png"), images[0])))
    await store.append_response(SESSION, assistant(), final=True)
    tool = FakeTool("read")

    def respond(body):
        if not tool.calls:
            if not remote:
                monkeypatch.setattr(wire_json, "MAX_BODY_BYTES", 61_000)
            return stream(tool_response([CLIENT]))
        if remote and sent(body, _noise_png((80, 80))):
            return "size"

    bodies, reason = await run("anthropic", media, store, respond, blocks=tuple(images[1:]), status=413, tools=(tool,))
    assert reason == "completed" and len(tool.calls) == 1
    assert [len(list(_pictures(b))) for b in bodies] == ([3, 3, 2] if remote else [3, 2])
    assert all(sent(bodies[-1], _noise_png((i, 80))) for i in (81, 82))


async def test_checkpoint_borrows_the_accepted_chat_cut_on_a_cold_load(media):
    from core.agent_core.ai.registry import create_adapter
    from tests.agent_core.agent import test_compaction as compaction

    store = InMemoryTranscriptStore()
    block = await picture(media, _noise_png((80, 80)))
    await store.consume_input(SESSION, "old", UserMessage((text(compaction.tokens(9_000)), block)))
    await store.append_response(SESSION, assistant(), final=True)
    bodies, reason = await run("anthropic", media, store, ["size"], status=413, turn="first")
    assert reason == "completed" and not list(_pictures(bodies[-1]))
    seen = []

    def handle(packet):
        body = json.loads(packet.content)
        seen.append(body)
        reply = compaction.CHECKPOINT if "<context-checkpoint-request>" in json.dumps(body) else "ok"
        return httpx.Response(200, text=SUCCESS.replace('"ok"', json.dumps(reply)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = create_adapter("anthropic", client=client, media_loader=MediaSnapshots(media._engine, media._root))
        events = await compaction.cross(compaction.make_agent(adapter, store=store, selection=_image_route()))
    assert events[-1].reason == "completed" and "<context-checkpoint-request>" in json.dumps(seen[0])
    assert not list(_pictures(seen[0]))


async def test_over_target_input_is_reported_sent_once_even_on_provider_413(monkeypatch):
    from core.agent_core.agent.events import InputsSent
    from core.agent_core.agent.hooks import AgentInput
    from core.agent_core.agent.models import ModelSelection
    from core.agent_core.ai.provider import ModelCapabilities
    from tests.agent_core.agent.test_loop import make_agent
    from tests.agent_core.fakes import FakeModelRouter

    monkeypatch.setattr(wire_json, "MAX_BODY_BYTES", 4096)
    seen = []

    def refuse(packet):
        seen.append(len(packet.content))
        return httpx.Response(413, text="size")

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        adapter = AnthropicAdapter(client)
        agent = make_agent(adapter)
        agent.models = FakeModelRouter(adapter, [ModelSelection(_request().endpoint, ModelCapabilities())])
        request = AgentInput("current", UserMessage((text("large" * 1000),)))
        events = [e async for e in agent.run(request, turn_id="current")]
    assert len(seen) == 1 and seen[0] > 4096 and events[-1].reason == "context_exhausted"
    assert [e.message_ids for e in events if isinstance(e, InputsSent)] == [("current",)]


@pytest.mark.parametrize("private", [False, True])
async def test_short_continuation_is_allowed_even_when_full_replay_exceeds_target(media, monkeypatch, private):
    seen = []
    checkpoint = CheckpointThread() if private else None

    def observe():
        return ThreadObservation(None if private else "body-continuation", checkpoint=checkpoint)

    def send(packet):
        seen.append((len(packet.content), json.loads(packet.content)["thread"]["type"]))
        return httpx.Response(200, text=SUCCESS.replace('"usage":{"input_tokens":1}',
                                                       '"id":"msg_budget","usage":{"input_tokens":23000}'))

    first = UserMessage((text("long history /old.png " * 4000), await picture(media, _noise_png((80, 80)))))
    trial = ImageTrial(set(), set(), body=BodyBudget(SESSION, "checkpoint" if private else "conversation", "base"))
    req = replace(_request(messages=(first,)), thread_observation=observe(), supports_images=True, image_trial=trial)
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        adapter = AnthropicAdapter(client, media_loader=media)
        initial = [e async for e in adapter.stream(req, CancelToken())]
        assert isinstance(initial[-1], Done)
        monkeypatch.setattr(wire_json, "MAX_BODY_BYTES", seen[0][0])
        follow = replace(req, thread_observation=observe(), messages=(first, initial[-1].message, UserMessage((text("next"),))))
        events = [e async for e in adapter.stream(follow, CancelToken())]
        assert isinstance(events[-1], Done)
        assert [kind for _, kind in seen] == ["create", "continue"] and seen[1][0] < seen[0][0] // 4


async def test_native_responses_envelope_is_measured_before_admission(media, monkeypatch):
    from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
    from tests.agent_core.ai.test_provider_adapters import _request as responses_request

    seen = []
    req = responses_request("openai_responses", supports_images=True)
    obs = ThreadObservation("body-native")
    ep = replace(req.endpoint, via_hub=True, native_responses_grant="fixture", source_id="src_budget",
                 source_identity="fixture", base_url="http://127.0.0.1:1234/v1")
    old = UserMessage((text("/old.png"), await picture(media, _noise_png((80, 80)))))
    req = replace(req, endpoint=ep, messages=(old, assistant(), UserMessage((text("new"),))))

    def send(packet):
        seen.append(len(packet.content))
        return httpx.Response(400)

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        adapter = OpenAIResponsesAdapter(client, gateway=True, media_loader=media)
        control = replace(req, thread_observation=ThreadObservation("native-control"))
        _ = [e async for e in adapter.stream(control, CancelToken())]
        (envelope,) = seen
        assert envelope > 20_000
        monkeypatch.setattr(wire_json, "MAX_BODY_BYTES", envelope - 1)
        trial = ImageTrial(set(), set(), body=BodyBudget(SESSION, "conversation", "base"))
        req = replace(req, thread_observation=obs, image_trial=trial)
        events = [e async for e in adapter.stream(req, CancelToken())]
    assert seen == [envelope] and obs.attempts == []
    assert isinstance(events[-1], ProviderError) and events[-1].oversized_bytes == envelope


async def test_local_cut_does_not_spend_a_later_413_recovery(media, monkeypatch):
    monkeypatch.setattr(wire_json, "MAX_BODY_BYTES", 90_000)
    store = InMemoryTranscriptStore()
    for i in range(4):
        block = await picture(media, _noise_png((80 + i, 80)))
        await store.consume_input(SESSION, f"in{i}", UserMessage((text(f"- Image: /p/{i}.png"), block)))
        await store.append_response(SESSION, assistant(), final=True)
    bodies, reason = await run("openai_chat", media, store, ["size"], status=413)
    assert reason == "completed" and len(bodies) == 2
    assert [len(list(_pictures(body))) for body in bodies] == [2, 0]
    assert all(size(body) <= 90_000 for body in bodies)
    assert not media.refused_images("first")


async def test_refused_small_copies_recheck_the_larger_ordinary_fit(media, monkeypatch):
    store = InMemoryTranscriptStore()
    for i in range(4):
        block = await picture(media, _noise_png((130 + i, 120)))
        await store.consume_input(SESSION, f"in{i}", UserMessage((text(f"- Image: /p/{i}.png"), block)))
        await store.append_response(SESSION, assistant(), final=True)
    monkeypatch.setattr(wire_json, "MAX_BODY_BYTES", 90_000)
    current = await picture(media, _noise_png((120, 120)))
    bodies, reason = await run("openai_chat", media, store, ["unsupported image format"], blocks=(current,))
    assert reason == "completed" and len(bodies) == 2
    assert all(size(body) <= 90_000 for body in bodies)
    first = [mime for _, mime, _ in _pictures(bodies[0])]
    assert 1 < len(first) < 5 and set(first) == {"image/webp"}
    assert [mime for _, mime, _ in _pictures(bodies[1])] == ["image/png"]
    assert sent(bodies[1], _noise_png((120, 120))) and not media.refused_images("first")


async def test_vibey_hub_preserves_opaque_upstream_413_for_size_recovery(tmp_path):
    # An opaque HTTP 413 normally becomes upstream_request_invalid/400 through generic Hub settlement.
    primary = _source("src_primary01", "Claude", vendor="anthropic", protocol="anthropic", model_id="claude-test")
    refusal = _outcome(RawOutcomeKind.HTTP_ERROR, status=413)
    svc = _vibey_service(tmp_path, [primary], handles=[InvokeHandle(refusal)])
    gateway = ModelHubTurnGateway(svc)
    router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
    adapter = AnthropicAdapter(gateway=True)
    try:
        hop = await router.resolve_hop("menu-alias", process_scope="vibey:budget", turn_id="size")
        request = replace(_request(messages=(UserMessage((text("hello"),)),)), endpoint=selection_from_hop(hop).endpoint)
        events = [e async for e in adapter.stream(request, CancelToken())]
        assert len(svc.adapter.requests) == 1
        assert isinstance(events[-1], ProviderError)
        assert (events[-1].status, events[-1].kind) == (413, "overflow")
    finally:
        await adapter.aclose()
        await gateway.close()
