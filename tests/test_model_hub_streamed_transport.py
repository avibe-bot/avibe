"""Only a still-private Responses attempt may be replaced."""

import asyncio

from aiohttp import web
import pytest

from tests.test_model_hub_l3 import _source
from tests.test_model_hub_retry_lifecycle import configured_service, gateway_client, loopback_engine
from tests.test_model_hub_streamed_overload import THINKING, event, ending, output


CODE = "upstream_http2_stream_error"
DETAIL = "Upstream HTTP/2 stream failed"
READ_ERROR = "upstream_stream_read_error"
READ_DETAIL = "Upstream response stream was interrupted"


def failure(error):
    return event({"type": "error", **error})


def read_failure(envelope, *, output_snapshot=None, **fields):
    if envelope == "error":
        return failure({"code": READ_ERROR, "message": "different wording", **fields})
    wire = {
        "type": "response.failed",
        "response": {
            "status": "failed", "error": {"code": READ_ERROR, "message": READ_DETAIL},
            **({"output": output_snapshot} if output_snapshot is not None else {}),
        },
        **fields,
    }
    if envelope == "named_response.failed":
        return event(wire).replace(b'"type": "response.failed", ', b'', 1)
    return event(wire)


@pytest.mark.parametrize("first,prefix,tools,retry", [
    ({"code": CODE, "message": "different wording"}, b"", [], True),
    ({"error": {"code": CODE, "message": DETAIL}}, THINKING, [{"type": "function", "name": "fixture_tool"}], True),
    ({"message": DETAIL}, THINKING, [], False),
    ({"code": CODE, "error": {"code": "conflict"}, "message": DETAIL}, THINKING, [], False),
    ({"code": "unrelated", "message": DETAIL}, THINKING, [], False),
    ({"message": DETAIL + "."}, THINKING, [], False),
    ({"code": CODE, "message": DETAIL}, b"", [{"type": "web_search"}], True),
    ({"code": CODE, "message": DETAIL}, event({"type": "response.web_search_call.searching"}), [], False),
    ({"code": CODE, "message": DETAIL}, event({"type": "response.output_item.added", "item": {"type": "web_search_call"}}), [], False),
])
async def test_transport_replay_scope(tmp_path, first, prefix, tools, retry, caplog):
    """MH-RETRY-HTTP2-001: only an exact machine signal on a safe attempt earns one replay."""
    sources = [_source("src_exact001", "First"), _source("src_spare001", "Backup")]
    service, clock, models = configured_service(tmp_path, sources=sources)
    calls = []
    original = prefix + failure(first)
    final = output("winner") + ending()

    async def respond(request):
        calls.append(await request.json())
        return web.Response(body=original if len(calls) == 1 else final, content_type="text/event-stream")

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
            async with client.post(url, headers=headers, json={"model": "shared-model", "stream": True,
                    "input": [{"role": "user", "content": "whole history"}], "tools": tools}) as response:
                assert response.status == 200
                assert await response.read() == (final if retry else original)
            await gateway._drain_turn_requests("turn_lifecycle")
    assert calls == [calls[0]] * (2 if retry else 1)
    assert clock.delays == []
    assert service.store.load().sources[0].state_for("shared-model").status != "cooldown"
    audited = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Responses transport failure")]
    if retry:
        assert audited == ["Responses transport failure text_delivered=no hosted_tool_seen=False resent=True resend_outcome=succeeded"]
    elif b"web_search_call" in prefix:
        assert audited == ["Responses transport failure text_delivered=no hosted_tool_seen=True resent=False resend_outcome=not_resent"]
    else:
        assert audited == []


@pytest.mark.parametrize("wire,prefix,request_fields,retry,audited", [
    pytest.param(read_failure("error"), b"", {}, True, True, id="read-error-before-output"),
    pytest.param(read_failure("response.failed", output_snapshot=[]), THINKING, {}, True, True,
                 id="read-failed-during-thinking"),
    pytest.param(read_failure("named_response.failed"), b"", {}, True, True, id="read-failed-event-only"),
    pytest.param(read_failure("response.failed", code=CODE), THINKING, {}, False, False, id="read-conflicting-codes"),
    pytest.param(read_failure("response.failed", code={}), THINKING, {}, False, False, id="read-malformed-second-code"),
    pytest.param(failure({"message": READ_DETAIL}), THINKING, {}, False, False, id="read-message-is-not-a-code"),
    pytest.param(read_failure("response.failed"), event({"type": "response.web_search_call.searching"}),
                 {}, False, True, id="read-hosted-tool"),
    pytest.param(read_failure("response.failed", output_snapshot=[{"type": "web_search_call"}]), THINKING,
                 {}, False, True, id="read-hosted-tool-in-terminal-snapshot"),
    pytest.param(read_failure("response.failed"), THINKING, {"previous_response_id": "resp_fixture"},
                 False, True, id="read-previous-response"),
    pytest.param(read_failure("response.failed"), THINKING, {"conversation": "conv_fixture"},
                 False, True, id="read-conversation"),
    pytest.param(read_failure("response.failed"), THINKING, {"background": True}, False, True, id="read-background"),
])
async def test_stream_read_error_uses_private_replay_scope(tmp_path, wire, prefix, request_fields, retry, audited, caplog):
    """MH-RETRY-HTTP2-001: the missing exact code shares the existing replay and its guards."""
    service, clock, models = configured_service(tmp_path, sources=[
        _source("src_exact001", "First"), _source("src_spare001", "Backup"),
    ])
    calls = []
    original = prefix + wire
    final = output("winner") + ending()

    async def respond(request):
        calls.append(await request.json())
        return web.Response(body=original if len(calls) == 1 else final, content_type="text/event-stream")

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
            async with client.post(url, headers=headers, json={
                "model": "shared-model", "stream": True, "input": "committed history", **request_fields,
            }) as response:
                assert response.status == 200
                assert await response.read() == (final if retry else original)
            await gateway._drain_turn_requests("turn_lifecycle")
            if retry:
                assert gateway.correlation.terminal_projection("turn_lifecycle", backend="codex") is None
    assert calls == [calls[0]] * (2 if retry else 1)
    assert clock.delays == []
    assert service.store.load().sources[0].state_for("shared-model").status != "cooldown"
    replay_logs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Responses transport failure")]
    assert len(replay_logs) == int(audited)
    if replay_logs:
        assert f"resent={retry}" in replay_logs[0]


@pytest.mark.parametrize("second_envelope,private", [("http2", True), ("response.failed", True), ("response.failed", False)])
async def test_replacement_streams_live_and_cannot_replay_again(tmp_path, caplog, second_envelope, private):
    """MH-RETRY-HTTP2-001: after actual delivery, the error is terminal with or without a prior resend."""
    service, clock, models = configured_service(tmp_path)
    if not private:
        service.recovery.window_seconds = 0
    calls = 0
    release = asyncio.Event()
    final_text = output("delivered")
    final_error = (failure({"code": CODE, "message": "final error only"}) if second_envelope == "http2"
                   else read_failure(second_envelope))
    first_error = (failure({"code": CODE, "message": DETAIL}) if second_envelope == "http2"
                   else read_failure("error"))

    async def respond(request):
        nonlocal calls
        calls += 1
        if private and calls == 1:
            return web.Response(body=first_error, content_type="text/event-stream")
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(final_text)
        await release.wait()
        await response.write(final_error)
        return response

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
            try:
                async with client.post(url, headers=headers, json={"model": "shared-model", "stream": True}, timeout=3) as response:
                    assert await response.content.readexactly(len(final_text)) == final_text
                    release.set()
                    assert await response.read() == final_error
            finally:
                release.set()
            await gateway._drain_turn_requests("turn_lifecycle")
            projection = gateway.correlation.terminal_projection("turn_lifecycle", backend="codex")
            assert projection is not None and projection.outcome == "failed_terminal"
            assert projection.last_upstream_failure.detail == (
                "final error only" if second_envelope == "http2" else READ_DETAIL
            )
    assert calls == (2 if private else 1) and clock.delays == []
    reports = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Responses transport failure")]
    assert reports == ([
        "Responses transport failure text_delivered=no hosted_tool_seen=False resent=True resend_outcome=failed",
    ] if private else []) + [
        "Responses transport failure text_delivered=unknown hosted_tool_seen=False resent=False resend_outcome=not_resent",
    ]


@pytest.mark.parametrize("status,source_state", [(429, "cooldown"), (503, "cooldown"), (401, "needs_action")])
async def test_replacement_refusal_settles_source_without_another_send(tmp_path, status, source_state):
    """MH-RETRY-HTTP2-001: the resend budget is local; the replacement's health evidence is not."""
    source = _source("src_exact001", "Primary")
    service, clock, models = configured_service(tmp_path, sources=[source, _source("src_spare001", "Backup")])
    calls = []

    async def respond(request):
        calls.append(await request.json())
        if len(calls) == 1:
            return web.Response(body=failure({"code": CODE}), content_type="text/event-stream")
        return web.json_response({"error": {"message": "replacement refused"}}, status=status)

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
            async with client.post(url, headers=headers, json={"model": "shared-model", "stream": True}) as response:
                assert response.status == status
            await gateway._drain_turn_requests("turn_lifecycle")
    assert calls == [calls[0], calls[0]] and clock.delays == []
    primary = service.store.load().sources[0]
    assert primary.state_for("shared-model").status == source_state
    assert primary.state.status == "standby"


async def test_stop_before_replacement_admission(tmp_path, monkeypatch, caplog):
    """MH-RETRY-HTTP2-001: Stop revokes this request before a replacement can be sent."""
    service, clock, models = configured_service(tmp_path)
    preparing_resend = asyncio.Event()
    calls = 0
    prepare = service._prepare_engine_for_demand

    async def hold_admission(**kwargs):
        if calls:
            preparing_resend.set()
            await asyncio.Future()
        return await prepare(**kwargs)

    monkeypatch.setattr(service, "_prepare_engine_for_demand", hold_admission)

    async def respond(request):
        nonlocal calls
        calls += 1
        return web.Response(body=failure({"code": CODE}), content_type="text/event-stream")

    async with loopback_engine(tmp_path, service, respond) as (adapter, _):
        async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
            task = asyncio.create_task(client.post(url, headers=headers, json={"model": "shared-model", "stream": True}))
            try:
                await asyncio.wait_for(preparing_resend.wait(), 2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await gateway._drain_turn_requests("turn_lifecycle")
            assert not gateway.correlation.recovery_snapshot("turn_lifecycle")
            assert adapter._active_transports == 0
    assert calls == 1 and clock.delays == []
    assert "resent=False resend_outcome=not_resent" in caplog.text


@pytest.mark.parametrize("first_output", [
    pytest.param(event({"type": "response.output_text.delta", "delta": "hello"}), id="text"),
    pytest.param(event({"type": "response.output_item.added", "item": {
        "type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "fixture_tool", "arguments": "",
    }}), id="tool-start"),
])
@pytest.mark.parametrize("terminal", [ending(error="server_error"), failure({"code": CODE}),
                                      read_failure("response.failed")], ids=["overload", "http2", "read-error"])
async def test_first_output_flushes_prefix_and_blocks_replay(tmp_path, first_output, terminal):
    """MH-RETRY-HTTP2-001: a client must receive the complete prefix before upstream can finish."""
    service, clock, models = configured_service(tmp_path)
    continue_stream = asyncio.Event()
    release = asyncio.Event()
    calls = []
    # A tool can be the first event. Split reasoning and text across upstream reads.
    thinking = THINKING if b"output_text" in first_output else b""
    prefix = thinking + first_output
    next_chunk = event({"type": "response.output_text.delta", "delta": "next"})

    async def respond(request):
        calls.append(await request.json())
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if thinking:
            await response.write(thinking)
            await asyncio.sleep(0.05)
        await response.write(first_output)
        await continue_stream.wait()
        await response.write(next_chunk)
        await release.wait()
        await response.write(terminal)
        return response

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
            try:
                async with client.post(url, headers=headers, json={"model": "shared-model", "stream": True}, timeout=3) as response:
                    assert response.status == 200
                    assert await response.content.readexactly(len(prefix)) == prefix
                    continue_stream.set()
                    assert await response.content.readexactly(len(next_chunk)) == next_chunk
                    release.set()
                    assert await response.read() == terminal
            finally:
                continue_stream.set()
                release.set()
            await gateway._drain_turn_requests("turn_lifecycle")
    assert len(calls) == 1 and clock.delays == []


@pytest.mark.parametrize("start", [
    pytest.param(event({"type": f"response.output_item.{phase}", "item": {
        "type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "fixture_tool", "arguments": "{}",
    }}), id=f"function-{phase}") for phase in ("added", "done")
] + [
    pytest.param(event({"type": "response.custom_tool_call_input.delta", "delta": "input"}), id="custom-input"),
])
@pytest.mark.parametrize("terminal", [ending(error="server_error"), ending(error="insufficient_quota"), b""],
                         ids=["overload", "quota", "eof"])
async def test_tool_only_stream_ends_without_replay(tmp_path, start, terminal):
    """MH-RETRY-HTTP2-001: the tool alone commits delivery even if no text ever arrives."""
    service, clock, models = configured_service(tmp_path)
    release = asyncio.Event()
    calls = []

    async def respond(request):
        calls.append(await request.json())
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(start)
        await release.wait()
        if terminal:
            await response.write(terminal)
        return response

    async with loopback_engine(tmp_path, service, respond) as (adapter, _):
        async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
            try:
                async with client.post(url, headers=headers, json={"model": "shared-model", "stream": True}, timeout=3) as response:
                    assert response.status == 200
                    assert await response.content.readexactly(len(start)) == start
                    release.set()
                    tail = await response.read()
                    if terminal:
                        assert tail == terminal
                    else:
                        assert b"event: error" in tail
            finally:
                release.set()
            await gateway._drain_turn_requests("turn_lifecycle")
            assert adapter._active_transports == 0
    assert len(calls) == 1 and clock.delays == []
