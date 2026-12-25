"""Refused pictures are repaired on the outgoing request, never in the transcript."""

import base64
import json
from dataclasses import replace

import httpx
import pytest

from core.agent_core.agent.events import RunEnded
from core.agent_core.agent.hooks import AgentInput
from core.agent_core.agent.models import ModelSelection, RetryPolicy
from core.agent_core.ai.provider import ModelCapabilities, ModelEndpoint
from core.agent_core.ai.registry import create_adapter
from core.agent_core.messages import ImageBlock, ToolCallBlock, ToolResultMessage, UserMessage, text
from modules.agents.vibey.media import MediaSnapshots
from tests.agent_core.agent.test_loop import make_agent
from tests.agent_core.ai.test_hosted_replay import _ANSWERED, _sse
from tests.agent_core.ai.test_image_limits import _png
from tests.agent_core.fakes import FakeModelRouter, InMemoryTranscriptStore, assistant, model_hub_error, user
from tests.test_transcript_store_contract import SESSION, _SQLite

BROKEN = b"\x89PNG\r\n\x1a\n"
GOOD = _png((40, 40))
PROTOCOLS = ("anthropic", "google", "openai_chat", "openai_responses")
ERROR = "Could not process image"
NOTE = "[a picture that could not be read: walk2.png]"


@pytest.fixture
def media(tmp_path):
    db = _SQLite(adapter=False)
    try:
        yield MediaSnapshots(db.engine, tmp_path / "pictures")
    finally:
        db.close()


async def picture(media, raw=BROKEN, name="walk2.png", mime="image/png"):
    token = await media.snapshot(raw, mime, session_id=SESSION, name=name)
    return ImageBlock(mime, token, name)


def sent(body, raw):
    return base64.b64encode(raw).decode() in json.dumps(body)


async def run(protocol, media, store, errors, *, blocks=(), identity="first", turn="next", status=400):
    bodies = []

    def respond(wire):
        bodies.append(json.loads(wire.content))
        if len(bodies) <= len(errors):
            error = errors[len(bodies) - 1]
            return httpx.Response(status, json=error if isinstance(error, dict) else model_hub_error(error))
        events = _ANSWERED.get(protocol, ({"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]},
                                                          "finishReason": "STOP"}]},))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=_sse(protocol, events))

    ep = ModelEndpoint(protocol, "https://model.test/v1", "model-x", "token", provider="fixture",
                       source_id="src_fixture", source_identity=identity)
    selection = ModelSelection(ep, ModelCapabilities(supports_images=True))
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = create_adapter(protocol, client=client, media_loader=media)
        agent = make_agent(adapter, store=store, session_id=SESSION, retry=RetryPolicy(max_retries=0))
        agent.models = FakeModelRouter(adapter, [selection])
        message = UserMessage((text("answer"), *blocks))
        ended = [event async for event in agent.run(AgentInput(turn, message), turn_id=turn) if isinstance(event, RunEnded)]
    return bodies, ended[-1].reason


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_historical_picture_does_not_mute_later_messages_or_a_restart(protocol, media):
    store = InMemoryTranscriptStore()
    bad, good = await picture(media), await picture(media, GOOD, "good.png")
    original = UserMessage((text("two"), text("parts"), bad))
    await store.consume_input(SESSION, "old", original)
    await store.consume_input(SESSION, "again", original)
    await store.consume_input(SESSION, "later", user("hello?"))
    bodies, reason = await run(protocol, media, store, [ERROR], blocks=(good,))
    assert reason == "completed" and len(bodies) == 2
    assert sent(bodies[0], BROKEN) and not sent(bodies[1], BROKEN)
    assert json.dumps(bodies[1]).count(NOTE) == 2 and sent(bodies[1], GOOD)
    assert (await store.load(SESSION))[0].message == original
    assert all(row.kind != "replay_refusal" for row in await store.load(SESSION))
    fresh = MediaSnapshots(media._engine, media._root)
    duplicate = await picture(fresh, BROKEN, "copy.png")
    bodies, reason = await run(protocol, fresh, store, [], turn="restart", blocks=(duplicate,))
    assert "[a picture that could not be read: copy.png]" in json.dumps(bodies[0])
    assert reason == "completed" and not sent(bodies[0], BROKEN) and sent(bodies[0], GOOD)
    bodies, _ = await run(protocol, fresh, store, [], turn="other", identity="second")
    assert sent(bodies[0], BROKEN)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_refusal_path_picks_one_valid_picture_in_new_input(protocol, media):
    first, second = await picture(media, GOOD, "keep"), await picture(media, _png((32, 32)), "omit")
    path = {"google": "contents[0].parts[2]", "openai_responses": "input[0].content[2]",
            "openai_chat": "messages[1].content[2].image_url"}.get(protocol, "messages.0.content.2.source")
    bodies, reason = await run(protocol, media, InMemoryTranscriptStore(), [f"{path}: {ERROR}"], blocks=(first, second))
    assert reason == "completed" and len(bodies) == 2
    assert sent(bodies[1], GOOD) and not sent(bodies[1], _png((32, 32)))
    assert "[a picture that could not be read: omit]" in json.dumps(bodies[1])


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_tool_result_loses_only_broken_and_truncated_images(protocol, media):
    store = InMemoryTranscriptStore()
    await store.consume_input(SESSION, "old", user("read"))
    await store.append_response(SESSION, assistant("", calls=(ToolCallBlock("call", "read", {}),)), final=False)
    images = (await picture(media), await picture(media, GOOD[:-28], None), await picture(media, GOOD, "keep"))
    await store.append_tool_result(SESSION, ToolResultMessage("call", "read", images), details={})
    bodies, reason = await run(protocol, media, store, [ERROR])
    assert reason == "completed" and len(bodies) == 2
    assert NOTE in json.dumps(bodies[1]) and "[a picture that could not be read]" in json.dumps(bodies[1])
    assert sent(bodies[1], GOOD) and not sent(bodies[1], BROKEN)


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("status,detail", [
    (400, "invalid tool parameters"), (429, ERROR), (403, ERROR), (500, ERROR),
    (400, "invalid image generation settings"), (413, "request body too large"),
])
async def test_other_errors_do_not_hide_images(protocol, media, status, detail):
    bodies, reason = await run(protocol, media, InMemoryTranscriptStore(), [detail] * 3,
                               blocks=(await picture(media),), status=status)
    assert reason == ("context_exhausted" if status == 413 else "error")
    assert bodies and all(sent(body, BROKEN) for body in bodies)


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("changed", [False, True])
async def test_missing_snapshot_is_temporary(protocol, media, changed):
    store = InMemoryTranscriptStore()
    block = await picture(media, GOOD, "a\n\x00b\u2028c" + "x" * 400)
    path, = media._root.glob("*.png")
    if changed:
        path.write_bytes(BROKEN)
    else:
        path.unlink()
    bodies, reason = await run(protocol, media, store, [], blocks=(block,))
    assert reason == "completed" and len(bodies) == 1
    note = json.dumps(bodies[0], ensure_ascii=False).split("[a picture that could not be read: ")[1].split("]")[0]
    assert 0 < len(note) <= 128 and all(c.isprintable() for c in note) and "\\" not in note
    path.write_bytes(GOOD)
    bodies, _ = await run(protocol, media, store, [], turn="restored")
    assert sent(bodies[0], GOOD)


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("failure", [False, True])
async def test_ambiguous_refusal_tries_recent_then_all_and_only_remembers_success(protocol, media, failure):
    store = InMemoryTranscriptStore()
    old = await picture(media, GOOD, "old")
    await store.consume_input(SESSION, "old", UserMessage((old,)))
    await store.append_response(SESSION, assistant(), final=True)
    new = _png((20, 20))
    recent = await picture(media, new, "new")
    bodies, reason = await run(protocol, media, store, ["Too many images"] * (3 if failure else 2), blocks=(recent,))
    assert [(sent(body, GOOD), sent(body, new)) for body in bodies] == [(True, True), (True, False), (False, False)]
    assert reason == ("error" if failure else "completed")
    bodies, _ = await run(protocol, media, store, [], turn="again")
    assert sent(bodies[0], GOOD) == sent(bodies[0], new) == failure


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("error,mime", [
    ("image exceeds 200 bytes maximum", "image/png"),
    ("image dimensions exceed max allowed size: 100 pixels", "image/png"),
    ("Image does not match the provided media type image/jpeg", "image/jpeg"),
])
async def test_limits_or_actual_type_pick_only_one(protocol, media, error, mime):
    other = _png((256, 256))
    assert len(other) > 200 > len(GOOD)
    blocks = (await picture(media, GOOD, "keep"), await picture(media, other, "bad", mime))
    bodies, reason = await run(protocol, media, InMemoryTranscriptStore(), [error], blocks=blocks)
    assert reason == "completed" and len(bodies) == 2
    assert sent(bodies[1], GOOD) and not sent(bodies[1], other)


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_third_refusal_stands_even_with_another_picture_to_try(protocol, media):
    store = InMemoryTranscriptStore()
    await store.consume_input(SESSION, "old", UserMessage((await picture(media, GOOD, "old"),)))
    await store.append_response(SESSION, assistant(), final=True)
    recent = _png((15, 15))
    blocks = (await picture(media, recent, "recent"), await picture(media))
    bodies, reason = await run(protocol, media, store, [ERROR] * 3, blocks=blocks)
    assert reason == "error" and len(bodies) == 3
    assert sent(bodies[1], recent) and not sent(bodies[1], BROKEN)
    assert not sent(bodies[2], recent) and sent(bodies[2], GOOD)
    bodies, _ = await run(protocol, media, store, [], turn="again")
    assert all(sent(bodies[0], raw) for raw in (GOOD, BROKEN, recent))


async def test_optional_records_cannot_lose_a_request_or_answer(media, monkeypatch):
    def unavailable(*args):
        raise OSError("unavailable")

    monkeypatch.setattr(media, "refused_images", unavailable)
    bodies, reason = await run("anthropic", media, InMemoryTranscriptStore(), [ERROR], blocks=(await picture(media),))
    assert reason == "completed" and len(bodies) == 2 and NOTE in json.dumps(bodies[1])


def test_records_are_bounded_and_independent_of_the_transcript(media):
    media.refused_images("first", {f"{i:064x}" for i in range(512)})
    media.refused_images("second", {"f" * 64})
    assert len(media.refused_images("first")) == 511 and media.refused_images("second") == {"f" * 64}


async def test_structured_parameter_and_code_select_the_image(media):
    error = {"error": {"code": "invalid_image", "message": "Invalid input", "param": "input[0].content[1].image_url"}}
    blocks = (await picture(media, _png((10, 10))), await picture(media, GOOD, "keep"))
    bodies, reason = await run("openai_responses", media, InMemoryTranscriptStore(), [error], blocks=blocks)
    assert reason == "completed" and len(bodies) == 2 and sent(bodies[1], GOOD) and NOTE in json.dumps(bodies[1])


async def test_anthropic_can_continue_after_repair(media):
    from tests.agent_core.ai.test_thread_bootstrap import served

    bodies = []

    def handle(wire):
        bodies.append(json.loads(wire.content))
        if len(bodies) == 1:
            return httpx.Response(400, json=model_hub_error(ERROR))
        return served(22000)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = create_adapter("anthropic", client=client, media_loader=media)
        agent = make_agent(adapter)
        ep = ModelEndpoint("anthropic", "https://model.test/v1", "claude-test", "token", provider="anthropic",
                           source_id="fixture", source_identity="first")
        agent.models = FakeModelRouter(adapter, [ModelSelection(ep, ModelCapabilities(supports_images=True))])
        for index in range(3):
            message = UserMessage((text("context " * 9000), await picture(media))) if not index else user("next")
            row = f"row{index}"
            events = [event async for event in agent.run(AgentInput(row, message), turn_id=row)]
            assert events[-1].reason == "completed"
    assert sent(bodies[0], BROKEN) and NOTE in json.dumps(bodies[1])
    assert [b.get("thread", {}).get("type", "full") for b in bodies[1:]] == ["full", "create", "continue"]


async def test_threshold_checkpoint_also_repairs_a_picture(media):
    from tests.agent_core.agent import test_compaction as compaction
    from tests.agent_core.ai.test_anthropic_prompt_cache import SUCCESS

    bodies = []

    def handle(wire):
        body = json.loads(wire.content)
        bodies.append(body)
        if len(bodies) == 1:
            return httpx.Response(400, json=model_hub_error(ERROR))
        reply = compaction.CHECKPOINT if len(bodies) == 2 else "ok"
        return httpx.Response(200, text=SUCCESS.replace('"ok"', json.dumps(reply)))

    store = InMemoryTranscriptStore()
    message = UserMessage((text(compaction.tokens(9_000)), await picture(media)))
    await store.consume_input(SESSION, "old", message)
    await store.append_response(SESSION, assistant(), final=True)
    selection = replace(compaction.ROOMY, endpoint=replace(compaction.ROOMY.endpoint, protocol="anthropic",
                        source_identity="first"), capabilities=replace(compaction.ROOMY.capabilities, supports_images=True))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = create_adapter("anthropic", client=client, media_loader=media)
        agent = compaction.make_agent(adapter, store=store, selection=selection)
        events = await compaction.cross(agent)
    assert events[-1].reason == "completed" and len(bodies) == 3
    assert "<context-checkpoint-request>" in json.dumps(bodies[0])
    assert sent(bodies[0], BROKEN) and NOTE in json.dumps(bodies[1])
    assert any(row.kind == "compaction" and row.payload["mode"] == "normal" for row in await store.load(SESSION))
