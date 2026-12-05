"""Only a still-private Responses attempt may be replaced."""

import asyncio

from aiohttp import web
import pytest

from tests.test_model_hub_l3 import _source
from tests.test_model_hub_retry_lifecycle import configured_service, gateway_client, loopback_engine
from tests.test_model_hub_streamed_overload import event, ending, output


CODE = "upstream_http2_stream_error"
DETAIL = "Upstream HTTP/2 stream failed"


def failure(error):
    return event({"type": "error", **error})


@pytest.mark.parametrize("first,prefix,tools,retry", [
    ({"code": CODE, "message": "different wording"}, b"", [], True),
    ({"error": {"code": CODE, "message": DETAIL}}, output("private"), [{"type": "function", "name": "fixture_tool"}], True),
    ({"message": DETAIL}, output("keep"), [], False),
    ({"code": CODE, "error": {"code": "conflict"}, "message": DETAIL}, output("keep"), [], False),
    ({"code": "unrelated", "message": DETAIL}, output("keep"), [], False),
    ({"message": DETAIL + "."}, output("keep"), [], False),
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
    assert service.store.load().sources[0].state.status != "cooldown"
    audited = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Responses transport failure")]
    if retry:
        assert audited == ["Responses transport failure text_delivered=no hosted_tool_seen=False resent=True resend_outcome=succeeded"]
    elif b"web_search_call" in prefix:
        assert audited == ["Responses transport failure text_delivered=no hosted_tool_seen=True resent=False resend_outcome=not_resent"]
    else:
        assert audited == []


async def test_replacement_streams_live_and_cannot_replay_again(tmp_path, caplog):
    """MH-RETRY-HTTP2-001: committed replacement output and its terminal failure are final."""
    service, clock, models = configured_service(tmp_path)
    calls = 0
    release = asyncio.Event()
    final_text = output("delivered")
    final_error = failure({"code": CODE, "message": "final error only"})

    async def respond(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return web.Response(body=failure({"code": CODE, "message": DETAIL}), content_type="text/event-stream")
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
    assert calls == 2 and clock.delays == []
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("Responses transport failure")] == [
        "Responses transport failure text_delivered=no hosted_tool_seen=False resent=True resend_outcome=failed",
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
    assert service.store.load().sources[0].state.status == source_state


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
