"""Failed model request artifacts (``core/agent_core/ai/request_artifacts.py``).

Inside a capture scope only non-successes are published, with the exact request, typed facts and bounded response.
Successful requests never touch disk for capture. Outside a scope nothing is staged.
"""

from __future__ import annotations

import asyncio
import concurrent.futures.thread as pool
import hashlib
import json
import os
import subprocess
import sys
import threading
import weakref
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from core.agent_core.ai import _common, request_artifacts
from core.agent_core.ai.provider import Done, ModelEndpoint, ModelRequest, ProviderError
from core.agent_core.ai.registry import create_adapter
from core.agent_core.ai.request_artifacts import (
    META_FILE,
    REQUEST_FILE,
    RESPONSE_FILE,
    STREAM_HEAD_BYTES,
    STREAM_TAIL_BYTES,
    RequestArtifactStore,
    capture_model_requests,
)
from core import private_fs
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import AssistantMessage, Origin, TextBlock, UserMessage
from core.read_attribution import read_stats_snapshot
from tests.agent_core.ai.test_hosted_pause_turn import _request as _anthropic_hub_request
from tests.agent_core.ai.test_hosted_pause_turn import _response, _served, _text
from tests.fake_pid_helpers import fake_pid

SECRET = "sk-test-credential-never-stored"
PROMPT = "private prompt text"
ENDPOINTS = {
    "anthropic": ("https://api.anthropic.invalid/v1", "claude-opus-5-5", "anthropic"),
    "openai_responses": ("https://api.openai.invalid/v1", "gpt-5.6", "openai"),
    "openai_chat": ("https://chat.invalid/v1", "chat-model", "openai"),
    "google": ("https://gemini.invalid/v1beta?key=" + SECRET, "gemini-4-argon", "google"),
}
REFUSAL = {"type": "error", "error": {"type": "invalid_request_error", "message": f"refused: {PROMPT}"}}


def _direct_request(protocol: str) -> ModelRequest:
    base_url, model, provider = ENDPOINTS[protocol]
    return ModelRequest(
        endpoint=ModelEndpoint(protocol, base_url, model, SECRET, provider=provider, source_id="src_direct0001"),  # type: ignore[arg-type]
        system="system",
        messages=(UserMessage((TextBlock(PROMPT),)),),
        tools=(),
        max_tokens=64,
        cache="none",
    )


async def _run(
    request: ModelRequest,
    answer: Callable[[httpx.Request], httpx.Response],
    store: RequestArtifactStore | None,
    *,
    gateway: bool = False,
    cancel: CancelToken | None = None,
    consume: Callable[[Any], Any] | None = None,
) -> tuple[list[httpx.Request], list[Any]]:
    sent: list[httpx.Request] = []

    def transport(wire: httpx.Request) -> httpx.Response:
        sent.append(wire)
        return answer(wire)

    async def stream() -> list[Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            adapter = create_adapter(request.endpoint.protocol, client=client, gateway=gateway)
            events = []
            async with aclosing(adapter.stream(request, cancel or CancelToken())) as stream:
                async for event in stream:
                    events.append(event)
                    if consume is not None and consume(event):
                        break
            return events

    if store is None:
        return sent, await stream()
    with capture_model_requests(store, session_id="ses_artifacts", turn_id="trn_artifacts", version="9.9.9"):
        events = await stream()
    # A Stop or a closed stream does not wait for its artifact's write; it lands once the worker gets to it.
    await _drain_worker()
    return sent, events


def _kept(store: RequestArtifactStore) -> list[dict[str, Any]]:
    return store.entries()


def _io() -> dict[str, int]:
    return read_stats_snapshot()["logical"]["request_artifact_io"]


def _assert_request(store, meta, wire):
    directory = store.path(meta["id"])
    assert (directory / REQUEST_FILE).read_bytes() == wire.content
    assert meta["request"]["body_sha256"] == hashlib.sha256(wire.content).hexdigest()
    assert meta["request"]["body_bytes"] == len(wire.content)
    assert meta["finished_at"] and meta["state"] != "pending"
    assert request_artifacts._owner_alive(meta["owner"])


@pytest.fixture
def store(tmp_path: Path) -> RequestArtifactStore:
    return RequestArtifactStore(tmp_path / "state" / "model-requests")


@pytest.mark.parametrize("protocol", sorted(ENDPOINTS))
@pytest.mark.parametrize("status", [400, 503])
async def test_a_refused_request_keeps_the_exact_bytes_sent_with_typed_facts_only(store, protocol, status):
    """Every adapter goes through the shared driver: the kept body is the transport's own bytes, and the metadata
    names the hop without its credential, the URL's query, or the provider's message."""

    response = httpx.Response(status, json=REFUSAL)
    sent, events = await _run(_direct_request(protocol), lambda _: response, store)

    assert isinstance(events[-1], ProviderError)
    (meta,) = _kept(store)
    directory = store.path(meta["id"])
    _assert_request(store, meta, sent[0])
    assert (directory / RESPONSE_FILE).read_bytes() == response.content
    assert meta["state"] == "failed"
    assert meta["outcome"] == {
        "kind": "http_error", "error_kind": events[-1].kind, "http_status": status, "exception_type": None,
    }
    assert meta["session_id"] == "ses_artifacts" and meta["turn_id"] == "trn_artifacts"
    assert meta["avibe_version"] == "9.9.9"
    assert meta["request"]["protocol"] == protocol and meta["request"]["model"] == ENDPOINTS[protocol][1]
    assert meta["response"]["read_to_end"] and not meta["response"]["truncated"]
    text = (directory / META_FILE).read_text()
    assert SECRET not in text and PROMPT not in text and "?" not in meta["request"]["url"]
    for path in (store.root, directory, *(directory / name for name in (REQUEST_FILE, RESPONSE_FILE, META_FILE))):
        assert private_fs.is_private(path, os.lstat(path).st_mode), path


@pytest.mark.parametrize("protocol", ENDPOINTS)
async def test_wire_tree_released_before_stream_failure_keeps_exact_artifact(store, protocol, monkeypatch):
    import importlib

    module = importlib.import_module(f"core.agent_core.ai.{protocol}")
    render = module.wire_request
    trees = []
    alive = []

    class Body(dict):
        pass

    def tracked(*args, **kwargs):
        wire = render(*args, **kwargs)
        body = Body(wire.body)
        trees.append(weakref.ref(body))
        return replace(wire, body=body)

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b": keep-alive\n\n"
            alive.extend(ref() is not None for ref in trees)
            looked.set()
            raise httpx.ReadError("fixture disconnect")

    # The worker thread that made the bytes has told its result and not yet had its next turn, as on a busy machine.
    looked, run = threading.Event(), pool._WorkItem.run

    def told_first(item, *args):
        run(item, *args)
        looked.wait(5)

    monkeypatch.setattr(pool._WorkItem, "run", told_first)
    monkeypatch.setattr(module, "wire_request", tracked)
    sent, events = await _run(_direct_request(protocol), lambda _: httpx.Response(200, stream=BrokenStream()), store)
    assert alive == [False]
    assert isinstance(events[-1], ProviderError)
    meta, = _kept(store)
    _assert_request(store, meta, sent[0])


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "google"])
async def test_one_shot_render_drops_input_before_waiting_for_headers(protocol):
    alive = []

    def handle(packet):
        alive.append(held() is not None)
        raise httpx.ConnectError("fixture disconnect")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = create_adapter(protocol, client=client, gateway=False)
        request = _direct_request(protocol)
        held = weakref.ref(request.messages[0])
        stream = adapter.stream(request, CancelToken())
        del request
        events = [event async for event in stream]
    assert alive == [False]
    assert isinstance(events[-1], ProviderError)


async def test_a_request_that_never_got_a_response_is_kept_as_a_network_error(store):
    def answer(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    sent, events = await _run(_direct_request("anthropic"), answer, store)

    assert isinstance(events[-1], ProviderError)
    (meta,) = _kept(store)
    _assert_request(store, meta, sent[0])
    assert not (store.path(meta["id"]) / RESPONSE_FILE).exists()
    assert meta["outcome"]["kind"] == "network_error" and meta["outcome"]["exception_type"] == "ConnectError"


async def test_a_stream_that_ends_in_an_error_after_http_200_is_kept_with_its_end(store):
    """HTTP 200 alone is not success: a stream whose terminal is an error keeps the request and the stream's head and
    tail, so the error event at its end survives a long response."""

    filler = "x" * (STREAM_HEAD_BYTES + STREAM_TAIL_BYTES)
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": filler}},
        {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
    ]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)

    sent, result = await _run(
        _anthropic_hub_request(), lambda _: httpx.Response(200, headers=_served(), text=body), store, gateway=True
    )

    assert isinstance(result[-1], ProviderError)
    (meta,) = _kept(store)
    kept = (store.path(meta["id"]) / RESPONSE_FILE).read_bytes()
    assert meta["outcome"]["kind"] == "stream_error" and meta["outcome"]["http_status"] == 200
    assert meta["response"]["truncated"] and meta["response"]["truncation"] == "middle"
    assert meta["response"]["omitted_bytes"] == len(body.encode()) - len(kept)
    assert kept == body.encode()[:STREAM_HEAD_BYTES] + body.encode()[-STREAM_TAIL_BYTES:]
    assert meta["response"]["headers"]["x-avibe-served-hop"]
    _assert_request(store, meta, sent[0])


async def test_an_error_body_is_kept_whole_up_to_its_limit_and_the_cut_is_stated(store, monkeypatch):
    monkeypatch.setattr(request_artifacts, "ERROR_BODY_LIMIT", 1024)
    body = b"e" * 5000

    await _run(_direct_request("openai_chat"), lambda _: httpx.Response(500, content=body), store)

    (meta,) = _kept(store)
    kept = (store.path(meta["id"]) / RESPONSE_FILE).read_bytes()
    assert kept == body[:1024]
    assert meta["response"]["truncated"] and meta["response"]["truncation"] == "end"
    assert meta["response"]["read_bytes"] == 5000 and meta["response"]["omitted_bytes"] == 5000 - 1024


async def test_a_successful_request_and_a_paused_sub_request_are_not_kept(store):
    """Normal pause and Done write nothing; a continuation that fails is kept on its own."""

    def answer(number: int) -> httpx.Response:
        if number == 1:
            body = _response(_text("part 1"), stop_reason="pause_turn", input_tokens=10, output_tokens=1)
        elif number == 2:
            body = _response(_text("done"), stop_reason="end_turn", input_tokens=10, output_tokens=1)
        else:
            return httpx.Response(500, json={"type": "error", "error": {"type": "api_error", "message": "boom"}})
        return httpx.Response(200, headers=_served(), text=body)

    calls = iter(range(1, 10))
    before = _io()
    sent, events = await _run(_anthropic_hub_request(), lambda _: answer(next(calls)), store, gateway=True)

    assert len(sent) == 2 and isinstance(events[-1], Done)
    assert not store.root.exists() and _io() == before

    calls = iter((1, 3))
    sent, events = await _run(_anthropic_hub_request(), lambda _: answer(next(calls)), store, gateway=True)

    assert len(sent) == 2 and isinstance(events[-1], ProviderError)
    (meta,) = _kept(store)
    _assert_request(store, meta, sent[1])


async def test_a_refusal_response_keeps_its_request_and_response_artifacts_under_failed_retention(store):
    """A model refusal ends as HTTP 200 SSE ``Done(stop_reason='refusal')``; keep its request/response artifact
    under the same retention as a provider error while non-refusal ``Done`` responses are discarded."""

    refusal_events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 12}}},
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": "refusal",
                "stop_details": {
                    "category": "reasoning_extraction",
                    "explanation": "Blocked by classifier.",
                },
            },
            "usage": {"output_tokens": 0},
        },
        {"type": "message_stop"},
    ]
    refusal_body = "".join(f"data: {json.dumps(event)}\n\n" for event in refusal_events)

    sent, events = await _run(
        _anthropic_hub_request(),
        lambda _: httpx.Response(200, headers=_served(), text=refusal_body),
        store,
        gateway=True,
    )

    assert isinstance(events[-1], Done) and events[-1].message.stop_reason == "refusal"
    (meta,) = _kept(store)
    assert meta["state"] == "failed"
    assert meta["outcome"] == {
        "kind": "refusal",
        "error_kind": "refusal",
        "http_status": 200,
        "exception_type": None,
    }
    _assert_request(store, meta, sent[0])
    kept_response = (store.path(meta["id"]) / RESPONSE_FILE).read_bytes()
    assert kept_response == refusal_body.encode()

    # Ordinary non-refusal Done responses leave the earlier failure alone.
    ok_body = _response(_text("answered"), stop_reason="end_turn", input_tokens=10, output_tokens=2)
    await _run(
        _anthropic_hub_request(),
        lambda _: httpx.Response(200, headers=_served(), text=ok_body),
        store,
        gateway=True,
    )
    assert [entry["id"] for entry in _kept(store)] == [meta["id"]]


async def test_a_cancelled_request_is_kept_as_cancelled(store):
    cancel = CancelToken()

    def answer(_: httpx.Request) -> httpx.Response:
        cancel.cancel("stop")
        return httpx.Response(200, headers=_served(), text=_response(_text("x"), stop_reason="end_turn", input_tokens=1, output_tokens=1))

    sent, events = await _run(_anthropic_hub_request(), answer, store, gateway=True, cancel=cancel)

    assert isinstance(events[-1], ProviderError) and events[-1].kind == "aborted"
    (meta,) = _kept(store)
    _assert_request(store, meta, sent[0])
    assert not (store.path(meta["id"]) / RESPONSE_FILE).exists()
    assert meta["state"] == "cancelled" and meta["outcome"]["kind"] == "cancelled"


async def test_a_request_whose_consumer_stopped_reading_is_unknown_to_every_reader(store, tmp_path):
    """No outcome is known, and never a success: the entry is marked ``unknown`` on disk, so another process (the
    CLI) sees the same state while the owner still runs, not ``pending``."""

    body = _response(_text("partial"), stop_reason="end_turn", input_tokens=1, output_tokens=1)
    sent, _ = await _run(
        _anthropic_hub_request(),
        lambda _: httpx.Response(200, headers=_served(), text=body),
        store,
        gateway=True,
        consume=lambda event: not isinstance(event, (Done, ProviderError)),
    )

    (meta,) = _kept(store)
    on_disk = json.loads((store.path(meta["id"]) / META_FILE).read_text())
    assert on_disk["state"] == "unknown"
    assert on_disk["outcome"] == {"kind": "unknown", "error_kind": None, "http_status": None, "exception_type": None}
    assert (store.path(meta["id"]) / RESPONSE_FILE).read_bytes() == body.encode()
    _assert_request(store, meta, sent[0])


async def _drain_worker() -> None:
    await asyncio.get_running_loop().run_in_executor(request_artifacts._worker(), lambda: None)


async def test_success_neither_hashes_nor_writes_nor_waits_for_the_worker(store, monkeypatch):
    request = _direct_request("anthropic")
    body = _response(_text("ok"), stop_reason="end_turn", input_tokens=1, output_tokens=1)

    def answer(_):
        assert not store.root.exists()
        return httpx.Response(200, text=body)

    # Account for the adapter's JSON envelope so the actual POST is exactly 600 KiB.
    sample, _ = await _run(request, answer, None)
    size = 600 * 1024
    request = replace(request, system=request.system + "x" * (size - len(sample[0].content)))
    hashed = []
    sha256 = hashlib.sha256

    def observe(data=b"", **kwargs):
        if len(data) == size:
            hashed.append(threading.current_thread().name)
        return sha256(data, **kwargs)

    monkeypatch.setattr(hashlib, "sha256", observe)
    before = _io()
    held = _Held()
    held.hold()
    try:
        with capture_model_requests(store):
            sent, events = await asyncio.wait_for(_run(request, answer, None), timeout=2)
        assert not held.blocker.done() and isinstance(events[-1], Done)
        assert len(sent) == 1 and len(sent[0].content) == size
    finally:
        await held.release()
    assert not store.root.exists() and not hashed
    assert _io() == before


@pytest.mark.parametrize("ending", ["pin_unavailable", "refused", "http_error", "refusal", "close"])
@pytest.mark.parametrize("private", [True, False])
async def test_speculative_payloads_need_a_classified_non_private_failure(store, ending, private):
    origin = Origin("anthropic", "anthropic", "model")
    assembler = _common.StreamAssembler(origin=origin, protocol="anthropic")
    sent = []
    if ending == "pin_unavailable":
        response = httpx.Response(409, json={"error": {"type": "model_hub_pin_unavailable", "code": ending}})
    elif ending in ("refused", "http_error"):
        response = httpx.Response(400, json=REFUSAL)
    else:
        response = httpx.Response(200, headers=_served(), content=b"data: payload\n\n")

    def answer(wire):
        sent.append(wire)
        return response

    async def translate(events):
        async for event in events:
            if ending == "close":
                yield event
            else:
                yield Done(AssistantMessage((), origin, "refusal"))

    before = _io()
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        with capture_model_requests(store):
            stream = _common.drive_sse_stream(
                client, method="POST", url="https://hub.invalid/messages", json_body={"prompt": PROMPT},
                headers={_common.PIN_SOURCE_HEADER: "src_direct0001"}, cancel=CancelToken(), assembler=assembler,
                endpoint=_anthropic_hub_request().endpoint, resolver=None, gateway=True, translate=translate,
                refused=lambda _: ending == "refused", private_failure=lambda: private,
            )
            async with aclosing(stream):
                event = await anext(stream)
    await _drain_worker()
    if ending == "pin_unavailable":
        assert isinstance(event, _common.PinUnavailable)
    elif ending == "refused":
        assert event is _common.REFUSED
    elif ending == "http_error":
        assert isinstance(event, ProviderError)
    elif ending == "refusal":
        assert isinstance(event, Done)
    else:
        assert event.data == "payload"
    if private or ending == "close":
        assert _io() == before and not store.root.exists() and store.entries() == []
    else:
        (meta,) = store.entries()
        assert meta["outcome"]["kind"] == ("http_error" if ending == "refused" else ending)
        assert meta["outcome"]["http_status"] == response.status_code
        _assert_request(store, meta, sent[0])
        assert (store.path(meta["id"]) / RESPONSE_FILE).read_bytes() == response.content


@pytest.mark.parametrize("phase", ["headers", "http_body", "sse", "read_error"])
async def test_unclassified_speculative_interruptions_write_nothing(store, phase):
    """A false privacy flag before classification is not permission to persist a partial exchange."""
    cancel = CancelToken()
    interrupted = []

    class PartialBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b": private stream\n\n" if phase == "sse" else b'{"error":"private'
            # The transport has consumed the first chunk and asked for another.
            interrupted.append(phase)
            if phase == "read_error":
                raise httpx.ReadError("connection reset")
            cancel.cancel("stop")
            await asyncio.Event().wait()

    async def answer(wire):
        if phase == "headers":
            interrupted.append(phase)
            cancel.cancel("stop")
            await asyncio.Event().wait()
        return httpx.Response(200 if phase == "sse" else 400, headers=_served(), stream=PartialBody())

    origin = Origin("anthropic", "anthropic", "model")
    before = _io()
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        with capture_model_requests(store):
            stream = _common.drive_sse_stream(
                client, method="POST", url="https://hub.invalid/messages", json_body={"prompt": PROMPT},
                headers={}, cancel=cancel, assembler=_common.StreamAssembler(origin=origin, protocol="anthropic"),
                endpoint=_anthropic_hub_request().endpoint, resolver=None, gateway=True, translate=lambda events: events,
                private_failure=lambda: False,
            )
            async with aclosing(stream):
                event = await asyncio.wait_for(anext(stream), timeout=2)
    await _drain_worker()
    assert interrupted == [phase] and isinstance(event, ProviderError)
    if phase == "read_error":
        assert event.status == 400 and event.kind != "aborted"
    else:
        assert event.kind == "aborted"
    assert _io() == before and not store.root.exists() and store.entries() == []


async def test_task_cancellation_during_header_wait_cleanup_leaves_the_sent_request_unknown(store):
    """Joining the driver's cancelled token waiter must not swallow cancellation of the driver itself."""

    sent: list[httpx.Request] = []
    joining, resume = asyncio.Event(), asyncio.Event()

    class HoldHeaderCleanup(CancelToken):
        async def wait(self) -> None:
            try:
                await super().wait()
            finally:
                if sent and not joining.is_set():
                    joining.set()
                    await resume.wait()

    def answer(wire: httpx.Request) -> httpx.Response:
        sent.append(wire)
        return httpx.Response(400, json=REFUSAL)

    task = asyncio.create_task(_run(_direct_request("anthropic"), answer, store, cancel=HoldHeaderCleanup()))
    try:
        await asyncio.wait_for(joining.wait(), timeout=5)
        assert task.cancel()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await _drain_worker()

    (meta,) = _kept(store)
    assert meta["state"] == "unknown" and meta["id"] not in request_artifacts._ACTIVE
    _assert_request(store, meta, sent[0])


@pytest.mark.parametrize("phase", ["queued", "writing"])
async def test_a_final_write_queued_behind_other_work_survives_its_tasks_cancellation(store, monkeypatch, phase):
    """After the failure is submitted, cancellation interrupts the caller but not the worker."""

    held = _Held()
    loop = asyncio.get_running_loop()
    submitted = loop.create_future()
    release_write = threading.Event()
    writing = asyncio.Event()
    sent: list[httpx.Request] = []
    response = httpx.Response(400, json=REFUSAL)
    failed, record = request_artifacts.RequestAttempt.failed, store.record

    def observe_failed(attempt, **kwargs):
        future = failed(attempt, **kwargs)
        if attempt.store is store and future is not None:
            submitted.set_result(future)
        return future

    def hold_write(*args):
        loop.call_soon_threadsafe(writing.set)
        if not release_write.wait(5):
            raise TimeoutError("test did not release the final write")
        return record(*args)

    monkeypatch.setattr(request_artifacts.RequestAttempt, "failed", observe_failed)
    monkeypatch.setattr(store, "record", hold_write)

    def answer(wire: httpx.Request) -> httpx.Response:
        sent.append(wire)
        held.hold()
        return response

    task = asyncio.create_task(_run(_direct_request("anthropic"), answer, store))
    try:
        written = await asyncio.wait_for(submitted, timeout=5)
        assert not held.blocker.done()
        if phase == "writing":
            held.gate.set()
            await asyncio.wait_for(writing.wait(), timeout=5)
        assert task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert not written.done()
        assert not store.root.exists()
    finally:
        release_write.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await held.release()

    (meta,) = _kept(store)
    assert meta["state"] == "failed" and meta["outcome"]["http_status"] == 400
    _assert_request(store, meta, sent[0])
    assert (store.path(meta["id"]) / RESPONSE_FILE).read_bytes() == response.content


class _PrefixThenReset(httpx.AsyncByteStream):
    def __init__(self, prefix: bytes) -> None:
        self.prefix = prefix

    async def __aiter__(self):
        yield self.prefix
        raise httpx.ReadError("connection reset")


async def test_an_error_body_is_kept_as_far_as_classification_read_it_and_no_further(store):
    """Capture only sees the reads the transport makes anyway: past the 64 KiB the error is classified by, nothing
    more is read, so a body that would fail later changes neither the error nor its timing, and the artifact says
    the body was not read to its end."""

    message = "prompt is too long: 250000 tokens > 200000 maximum"
    prefix = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": message}}).encode()
    prefix += b" " * (64 * 1024)

    def answer(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, headers={"content-type": "application/json"}, stream=_PrefixThenReset(prefix))

    _, plain = await _run(_direct_request("anthropic"), answer, None)
    _, captured = await _run(_direct_request("anthropic"), answer, store)

    assert isinstance(plain[-1], ProviderError)
    assert (captured[-1].kind, captured[-1].message, captured[-1].status) == (
        plain[-1].kind, plain[-1].message, plain[-1].status,
    )
    (meta,) = _kept(store)
    assert meta["outcome"]["kind"] == "http_error" and meta["outcome"]["exception_type"] is None
    assert not meta["response"]["read_to_end"] and not meta["response"]["truncated"]
    assert (store.path(meta["id"]) / RESPONSE_FILE).read_bytes() == prefix


async def test_nothing_is_written_outside_a_capture_scope(tmp_path):
    await _run(_direct_request("anthropic"), lambda _: httpx.Response(400, json=REFUSAL), None)

    assert not any(tmp_path.rglob("request.bin"))


async def test_the_store_works_off_the_event_loop_and_its_failure_changes_no_outcome(tmp_path, monkeypatch, caplog):
    """Artifact work runs on its own thread; a store that cannot be written leaves the request's events exactly as
    they are without capture, and logs no payload."""

    threads: list[str] = []
    sha256 = hashlib.sha256

    def digest(data=b"", **kwargs):
        if PROMPT.encode() in data:
            threads.append(threading.current_thread().name)
        return sha256(data, **kwargs)

    monkeypatch.setattr(hashlib, "sha256", digest)
    working = RequestArtifactStore(tmp_path / "ok")
    await _run(_direct_request("anthropic"), lambda _: httpx.Response(400, json=REFUSAL), working)
    assert threads and all(name.startswith("avibe-request-artifacts") for name in threads)
    assert threading.current_thread().name not in threads

    (tmp_path / "blocked").write_text("not a directory")
    broken = RequestArtifactStore(tmp_path / "blocked")
    def answer(_):
        return httpx.Response(400, json=REFUSAL)

    _, plain = await _run(_direct_request("anthropic"), answer, None)
    with caplog.at_level("WARNING", logger="core.agent_core.ai.request_artifacts"):
        _, captured = await _run(_direct_request("anthropic"), answer, broken)

    assert isinstance(captured[-1], ProviderError)
    assert captured[-1].message == plain[-1].message and captured[-1].status == plain[-1].status
    assert any("keep a request" in record.getMessage() for record in caplog.records)
    assert all(PROMPT not in record.getMessage() for record in caplog.records)


async def test_failed_publication_removes_partial_and_leaves_the_provider_outcome(store, monkeypatch, caplog):
    write = request_artifacts._write_private

    def fail_meta(path, data):
        if path.name == META_FILE:
            assert path.parent.name.endswith(".partial") and not store.entries()
            assert (path.parent / REQUEST_FILE).exists() and (path.parent / RESPONSE_FILE).exists()
            raise OSError(PROMPT)
        write(path, data)

    monkeypatch.setattr(request_artifacts, "_write_private", fail_meta)
    _, events = await _run(_direct_request("anthropic"), lambda _: httpx.Response(503, json=REFUSAL), store)
    assert isinstance(events[-1], ProviderError) and events[-1].status == 503
    assert "OSError" in caplog.text and PROMPT not in caplog.text
    assert list(store.root.iterdir()) == []


def _write(store: RequestArtifactStore, *, created_at: str, size: int = 10, owner: dict | None = None,
           state: str = "failed") -> str:
    meta = {"state": state, "created_at": created_at, "owner": owner or {"pid": 0, "started": None}}
    artifact_id = store.begin(meta, b"x" * size)
    # Written as found on disk: not this process's active attempt, whatever its recorded state and owner.
    request_artifacts._ACTIVE.discard(artifact_id)
    return artifact_id


@pytest.fixture
def other_process():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        yield process.pid
    finally:
        process.kill()
        process.wait()


def test_retention_drops_expired_and_oldest_attempts_but_never_an_active_one(tmp_path, other_process):
    store = RequestArtifactStore(tmp_path / "requests", retention_s=3600)
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    expired = _write(store, created_at=(now - timedelta(hours=2)).isoformat())
    old = _write(store, created_at=(now - timedelta(minutes=30)).isoformat(), size=900)
    new = _write(store, created_at=(now - timedelta(minutes=10)).isoformat(), size=900)
    # Pending and owned by another live process: active, never removed, however old or over quota.
    live = {"pid": other_process, "started": request_artifacts._process_start(other_process)}
    active = _write(store, created_at=(now - timedelta(hours=5)).isoformat(), size=900, owner=live, state="pending")
    # Pending but its owner is gone: unknown, never a success, and removable like any finished attempt.
    orphan = _write(
        store, created_at=(now - timedelta(minutes=20)).isoformat(), owner={"pid": fake_pid(), "started": 1.0},
        state="pending",
    )
    # This process's own pending attempt that it no longer sends (``abandon``): unknown as well.
    own = _write(
        store, created_at=(now - timedelta(minutes=5)).isoformat(),
        owner={"pid": os.getpid(), "started": request_artifacts._process_start(os.getpid())}, state="pending",
    )

    entries = {meta["id"]: meta for meta in store.entries()}
    assert entries[active]["state"] == "pending"
    assert entries[orphan]["state"] == "unknown" and entries[own]["state"] == "unknown"
    # Room for exactly the newest finished attempts and the active one.
    store.quota_bytes = sum(entries[key]["size_bytes"] for key in (active, new, own))

    store.prune()

    remaining = {meta["id"] for meta in store.entries()}
    # Past retention it goes; over quota, the oldest finished ones go first; the active one stays though oldest.
    assert remaining == {active, new, own}
    assert expired not in remaining and old not in remaining and orphan not in remaining


def test_prune_does_not_stat_through_a_symlinked_root(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir()
    root = tmp_path / "link"
    root.symlink_to(target, target_is_directory=True)
    stat = os.stat

    def no_follow(path, *args, **kwargs):
        if path == root or path == str(root):
            assert not kwargs.get("follow_symlinks", True), "prune followed the root symlink"
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", no_follow)
    RequestArtifactStore(root).prune()


def test_an_attempt_is_read_only_from_the_store_and_exported_into_a_new_private_directory(tmp_path):
    store = RequestArtifactStore(tmp_path / "requests")
    artifact_id = _write(store, created_at=_meta_now()["created_at"])
    destination = tmp_path / "export"

    target = store.export(artifact_id, destination)

    assert target == destination / artifact_id
    assert (target / REQUEST_FILE).read_bytes() == b"x" * 10
    for path in (target, *target.iterdir()):
        assert private_fs.is_private(path, os.lstat(path).st_mode), path
    with pytest.raises(FileExistsError):
        store.export(artifact_id, destination)
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(request_artifacts.ArtifactStoreError):
        store.export(artifact_id, link)
    for bad in ("../requests", "mr_x", f"{artifact_id}/../.."):
        with pytest.raises(request_artifacts.ArtifactStoreError):
            store.path(bad)


async def test_concurrent_requests_each_keep_their_own_bytes(store):
    async def one(protocol: str) -> tuple[list[httpx.Request], list[Any]]:
        request = _direct_request(protocol)
        request = replace(request, messages=(UserMessage((TextBlock(f"{PROMPT} {protocol}"),)),))
        return await _run(request, lambda _: httpx.Response(400, content=protocol.encode()), store)

    results = await asyncio.gather(*(one(protocol) for protocol in sorted(ENDPOINTS)))
    kept = {meta["request"]["protocol"]: meta for meta in _kept(store)}
    assert len(kept) == len(results)
    for protocol, (sent, _) in zip(sorted(ENDPOINTS), results):
        meta = kept[protocol]
        _assert_request(store, meta, sent[0])
        assert (store.path(meta["id"]) / RESPONSE_FILE).read_bytes() == protocol.encode()


def _meta_now(state: str = "pending") -> dict[str, Any]:
    from datetime import datetime, timezone

    return {"state": state, "created_at": datetime.now(timezone.utc).isoformat(),
            "owner": {"pid": os.getpid(), "started": request_artifacts._process_start(os.getpid())}}


@pytest.mark.parametrize("ending", ["failed", "not_sent", "unknown"])
def test_every_kept_ending_applies_retention_and_never_removes_an_active_attempt(tmp_path, ending):
    """With a quota smaller than any attempt, each kept ending removes what it can: older finished attempts and
    itself, but never an attempt this process is still sending."""

    store = RequestArtifactStore(tmp_path / "requests", quota_bytes=1)
    _write(store, created_at=_meta_now()["created_at"])
    active = store.begin(_meta_now(), b"in flight")
    ending_id = store.begin(_meta_now(), b"ending")
    try:
        request_artifacts._release(ending_id)
        if ending == "failed":
            store.fail(ending_id, {"state": "failed", "outcome": {"kind": "http_error"}}, None)
        else:
            state = "cancelled" if ending == "not_sent" else "unknown"
            store.close(ending_id, state=state, kind=ending)

        assert {meta["id"] for meta in store.entries()} == {active}
    finally:
        request_artifacts._release(active)


def test_record_preserves_supplied_digest_and_applies_quota_without_mutating_metadata(store, monkeypatch):
    body = b"kept request"
    digest = hashlib.sha256(body).hexdigest()
    meta = {**_meta_now(), "request": {"body_sha256": digest}}
    outcome = {"state": "failed", "outcome": {"kind": "network_error"}}
    original = json.loads(json.dumps(meta))
    sha256 = hashlib.sha256

    def observe(data=b"", **kwargs):
        assert data != body, "a supplied digest should not be recomputed"
        return sha256(data, **kwargs)

    monkeypatch.setattr(hashlib, "sha256", observe)
    before = _io()
    artifact_id = store.record(meta, body, outcome)
    assert meta == original
    assert store.meta(artifact_id)["request"]["body_sha256"] == digest
    size = len(body) + (store.path(artifact_id) / META_FILE).stat().st_size
    assert _io() == {**before, "written_bytes": before["written_bytes"] + size, "retained": before["retained"] + 1}
    store.quota_bytes = 1
    store.record(meta, body, outcome)
    assert store.entries() == []


async def test_a_process_with_only_successes_still_expires_old_attempts(tmp_path, monkeypatch):
    """Success queues maintenance at the interval, without writing its own payload."""

    clock = [1000.0]
    monkeypatch.setattr(request_artifacts, "_monotonic", lambda: clock[0])
    store = RequestArtifactStore(tmp_path / "requests", retention_s=3600)
    expired = _write(store, created_at="2000-01-01T00:00:00+00:00")
    before = _io()
    body = _response(_text("ok"), stop_reason="end_turn", input_tokens=1, output_tokens=1)
    for step in (0, request_artifacts.MAINTENANCE_INTERVAL_S):
        clock[0] += step
        _, events = await _run(_direct_request("anthropic"), lambda _: httpx.Response(200, text=body), store)
        assert isinstance(events[-1], Done)
        assert [meta["id"] for meta in store.entries()] == ([expired] if step == 0 else [])
    assert _io() == {**before, "removed": before["removed"] + 1}


async def test_waiting_for_the_artifact_write_never_counts_as_provider_silence(tmp_path, monkeypatch):
    """The silence policy is decided before the artifact's final write is awaited: an error just inside the silence
    bound keeps its recovery permissions even when the write takes longer than what is left of the bound."""

    clock = [5000.0]

    class Clock:
        def __getattr__(self, name: str) -> Any:
            import time

            return getattr(time, name)

        @staticmethod
        def monotonic() -> float:
            return clock[0]

    monkeypatch.setattr(_common, "time", Clock())
    record = RequestArtifactStore.record

    def slow_record(self, *args, **kwargs):
        clock[0] += 10  # the worker's write, past the rest of the bound
        return record(self, *args, **kwargs)

    monkeypatch.setattr(RequestArtifactStore, "record", slow_record)

    def answer(_: httpx.Request) -> httpx.Response:
        clock[0] += _common.PROVIDER_SILENCE_TIMEOUT_S - 1
        return httpx.Response(503, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}})

    _, plain = await _run(_direct_request("anthropic"), answer, None)
    _, captured = await _run(_direct_request("anthropic"), answer, RequestArtifactStore(tmp_path / "requests"))

    assert plain[-1].retryable or plain[-1].continuable
    assert (captured[-1].retryable, captured[-1].continuable) == (plain[-1].retryable, plain[-1].continuable)


@pytest.mark.parametrize("chunks", [[3 * STREAM_TAIL_BYTES], [STREAM_TAIL_BYTES // 3 + 7] * 7, [10, 3 * STREAM_TAIL_BYTES, 5]],
                         ids=["one-large-chunk", "many-chunks", "large-between-small"])
def test_a_streams_kept_end_stays_within_its_bound_whatever_the_chunking(chunks):
    capture = request_artifacts.ResponseCapture()
    capture.response(200, {})
    stream = bytes(index % 251 for index in range(STREAM_HEAD_BYTES + sum(chunks)))
    capture.feed(stream[:STREAM_HEAD_BYTES])
    offset = STREAM_HEAD_BYTES
    for size in chunks:
        capture.feed(stream[offset:offset + size])
        offset += size
        assert capture._tail_size <= STREAM_TAIL_BYTES and sum(map(len, capture._tail)) == capture._tail_size

    kept = capture.body()
    assert kept == stream[:STREAM_HEAD_BYTES] + stream[-STREAM_TAIL_BYTES:]
    summary = capture.summary()
    assert summary["captured_bytes"] == len(kept)
    assert summary["omitted_bytes"] == len(stream) - len(kept) and summary["truncation"] == "middle"



# -- Stop through the Agent loop's real owner (``RunScope.call``) while the artifact worker is held ------------------


class _Held:
    """The artifact worker held by a gate, as a stalled filesystem would hold it."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.blocker: Any = None

    def hold(self) -> None:
        self.blocker = request_artifacts._worker().submit(self.gate.wait, 30)

    async def release(self) -> None:
        self.gate.set()
        await _drain_worker()


async def _drive_in_run_scope(request: ModelRequest, answer, store, *, cancel: CancelToken, stop, ready, trace=None):
    """Read the adapter stream the way the Agent loop does, each step owned by ``RunScope.call``; ``stop`` is called
    once ``ready()`` signals the phase to interrupt."""

    from core.agent_core.agent.lifecycle import RunAborted, RunScope

    scope = RunScope(cancel)
    events: list[Any] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        adapter = create_adapter(request.endpoint.protocol, client=client, gateway=False)
        with capture_model_requests(store, session_id="ses_artifacts", turn_id="trn_artifacts"):
            stream = adapter.stream(request, cancel)
            iterator = stream.__aiter__()

            async def read() -> None:
                while True:
                    try:
                        events.append(await scope.call(iterator.__anext__))
                    except StopAsyncIteration:
                        return

            reading = asyncio.create_task(read())
            while not ready() and not reading.done():
                await asyncio.sleep(0.005)
            assert not reading.done()
            if trace is not None:
                chains = []
                for task in scope._operations:
                    awaitable = task.get_coro()
                    names = []
                    while awaitable is not None:
                        names.append(getattr(awaitable, "__qualname__", type(awaitable).__name__))
                        awaitable = getattr(awaitable, "cr_await", None) or getattr(awaitable, "ag_await", None)
                    chains.append("/".join(names))
                trace(f"stop_issued owned={','.join(chains)}")
            started = asyncio.get_running_loop().time()
            await stop(reading)
            try:
                await asyncio.wait_for(reading, timeout=2)
            except (asyncio.CancelledError, RunAborted):
                pass
            elapsed = asyncio.get_running_loop().time() - started
            if trace is not None:
                trace(f"joined={elapsed:.6f}")
    return events, elapsed


class _Hanging(httpx.AsyncByteStream):
    """A stream that sends its start and then nothing, as a slow model does."""

    def __init__(self, first: bytes, started: threading.Event) -> None:
        self.first = first
        self.started = started

    async def __aiter__(self):
        yield self.first
        self.started.set()
        await asyncio.Event().wait()


async def test_silence_timeout_keeps_the_stream_prefix(store, monkeypatch):
    monkeypatch.setattr(_common, "PROVIDER_SILENCE_TIMEOUT_S", 0.1)
    prefix = b": keepalive\n\n"
    response = httpx.Response(200, stream=_Hanging(prefix, threading.Event()))
    sent, events = await _run(_direct_request("anthropic"), lambda _: response, store)
    assert isinstance(events[-1], ProviderError) and events[-1].silence_exhausted
    (meta,) = _kept(store)
    _assert_request(store, meta, sent[0])
    assert meta["outcome"]["exception_type"] == "ProviderStalled"
    assert (store.path(meta["id"]) / RESPONSE_FILE).read_bytes() == prefix


async def test_completed_post_survives_task_cancel_during_response_cleanup(store, monkeypatch):
    closing = asyncio.Event()
    sent = []
    close = _common.close_opening

    async def gated(opening):
        try:
            closing.set()
            await asyncio.Event().wait()
        finally:
            await close(opening)

    monkeypatch.setattr(_common, "close_opening", gated)

    def answer(wire):
        sent.append(wire)
        return httpx.Response(200, text=_response(_text('done'), stop_reason='end_turn', input_tokens=1, output_tokens=1))

    async def stop(reading):
        reading.cancel()

    request = replace(_direct_request('anthropic'), successful_wires=[])
    events, _ = await _drive_in_run_scope(request, answer, store, cancel=CancelToken(), stop=stop, ready=closing.is_set)
    await _drain_worker()
    assert sum(isinstance(event, Done) for event in events) == 1
    assert [r['body_bytes'] for r in request.successful_wires] == [len(sent[0].content)]
    assert not store.root.exists()


@pytest.mark.parametrize("phase,stop_kind", [
    (phase, stop) for phase in ("streaming", "final_write")
    for stop in ("cancel_token", "task_cancel")
] + [("before_commit", "cancel_token")])
async def test_a_stop_ends_at_once_while_the_artifact_worker_is_held(store, monkeypatch, stop_kind, phase):
    """A Stop never waits for diagnostics. Once the worker is free, the queued write lands exactly once."""

    from time import monotonic_ns

    sequence = []
    def trace(event):
        sequence.append((monotonic_ns(), event))

    held = _Held()
    sent: list[httpx.Request] = []
    entered = threading.Event()
    body_entered, resume_body = asyncio.Event(), asyncio.Event()
    first = b'data: {"type": "message_start", "message": {"usage": {"input_tokens": 1}}}\n\n'
    response = httpx.Response(400, json=REFUSAL)
    if phase == "final_write":
        record = store.record

        def hold_write(*args):
            entered.set()
            held.gate.wait(30)
            return record(*args)

        monkeypatch.setattr(store, "record", hold_write)
        ready = entered.is_set
    elif phase == "before_commit":
        read_body = _common.read_response_body

        async def observe_read(response, *args, **kwargs):
            body_entered.set()
            await resume_body.wait()
            return await read_body(response, *args, **kwargs)

        monkeypatch.setattr(_common, "read_response_body", observe_read)
        ready = body_entered.is_set
    else:
        started = threading.Event()
        ready = started.is_set

    def answer(wire: httpx.Request) -> httpx.Response:
        sent.append(wire)
        trace("mock_POST")
        if phase != "final_write":
            held.hold()
        if phase == "streaming":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Hanging(first, started))
        return response

    cancel = CancelToken()

    async def stop(reading: asyncio.Task) -> None:
        if phase == "before_commit":
            resume_body.set()
        if stop_kind == "cancel_token":
            cancel.cancel("stop")
        else:
            reading.cancel()

    try:
        try:
            _, elapsed = await _drive_in_run_scope(
                _direct_request("anthropic"), answer, store, cancel=cancel, stop=stop, ready=ready, trace=trace
            )
            assert elapsed < 1.5
        finally:
            resume_body.set()
            await held.release()
        (meta,) = _kept(store)
        trace(f"final_state={meta['id']}:{meta['state']}")
        assert meta["id"] not in request_artifacts._ACTIVE
        assert len(sent) == 1
        _assert_request(store, meta, sent[0])
        if phase == "streaming":
            assert meta["state"] in {"unknown", "cancelled"}
            if stop_kind == "task_cancel":
                assert meta["state"] == "unknown"
            assert (store.path(meta["id"]) / RESPONSE_FILE).read_bytes() == first
        elif phase == "before_commit":
            assert meta["state"] == "cancelled"
        else:
            assert meta["state"] == "failed" and meta["outcome"]["http_status"] == 400
            assert (store.path(meta["id"]) / RESPONSE_FILE).read_bytes() == response.content
    except (AssertionError, TimeoutError, ValueError):
        states = [(m['id'], m['state']) for m in _kept(store)]
        trace(f"after_drain={states}")
        print("stop sequence: " + " -> ".join(f"{t}:{event}" for t, event in sorted(sequence)))
        raise


async def test_a_consumer_that_closes_the_stream_never_waits_for_the_held_worker(store):
    """A consumer's ``aclose`` queues the ``unknown`` write and returns: nothing in the driver's cleanup waits for
    diagnostics. The write lands once the worker is free."""

    held = _Held()
    body = _response(_text("partial"), stop_reason="end_turn", input_tokens=1, output_tokens=1)

    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, headers=_served(), text=body)
    )) as client:
        adapter = create_adapter("anthropic", client=client, gateway=True)
        with capture_model_requests(store, session_id="ses_artifacts", turn_id="trn_artifacts"):
            stream = adapter.stream(_anthropic_hub_request(), CancelToken())
            await stream.__anext__()
            assert not store.root.exists()
            held.hold()
            try:
                await asyncio.wait_for(stream.aclose(), timeout=1)
            finally:
                await held.release()

    (meta,) = _kept(store)
    assert meta["state"] == "unknown" and meta["id"] not in request_artifacts._ACTIVE


async def test_a_stalled_worker_neither_delays_send_nor_loses_the_final_failure(store, monkeypatch):
    monkeypatch.setattr(_common, "ARTIFACT_WAIT_S", 0.05)
    held = _Held()
    held.hold()
    response = httpx.Response(400, json=REFUSAL)
    try:
        with capture_model_requests(store):
            sent, events = await asyncio.wait_for(_run(_direct_request("anthropic"), lambda _: response, None), 2)
        assert not held.blocker.done() and not store.root.exists()
        assert len(sent) == 1 and isinstance(events[-1], ProviderError) and events[-1].status == 400
    finally:
        await held.release()
    (meta,) = _kept(store)
    assert meta["state"] == "failed" and meta["outcome"]["kind"] == "http_error"
    _assert_request(store, meta, sent[0])
    assert (store.path(meta["id"]) / RESPONSE_FILE).read_bytes() == response.content
