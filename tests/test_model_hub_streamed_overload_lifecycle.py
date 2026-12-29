"""Buffering must preserve caller identity, recovery clocks, and cancellation.

These are distinct from the exact-error matrix: they exercise real in-flight
HTTP ownership and the Vibey pin/fallback boundary, which fixed response bodies
cannot protect.
"""

import asyncio
import json

import aiohttp
from aiohttp import web
import pytest

from core.handlers.model_hub import turn_gateway
from core.handlers.model_hub.provenance import SERVED_HOP_HEADER
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
from tests.test_model_hub_l3 import _source, _usage_of
from tests.test_model_hub_retry_policy import Clock, WIRE
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.test_model_hub_retry_lifecycle import BACKENDS, configured_service, gateway_client, loopback_engine
from tests.test_model_hub_streamed_overload import OVERLOAD, THINKING, output, ending, event


@pytest.mark.parametrize("pinned,transport", [(False, False), (True, False), (True, True)])
def test_vibey_overload_uses_backup_without_leaking_origin_or_pinned_content(tmp_path, pinned, transport):
    """MH-RETRY-OVERLOAD-001: real Vibey caller, fallback headers and pin handback."""
    async def run():
        primary = _source("src_primary01", "Primary")
        backup = _source("src_backup001", "Backup")
        service = _vibey_service(tmp_path, [primary, backup])
        clock = Clock()
        service.now, service.recovery = clock.now, clock.policy()
        calls = []
        first = THINKING + (
            event({"type": "error", "error": {"code": "upstream_http2_stream_error"}})
            if transport else ending(error="server_error")
        )
        final = output("winner") + ending()

        async def respond(request):
            calls.append(await request.json())
            return web.Response(body=first if len(calls) == 1 else final, content_type="text/event-stream")

        async with loopback_engine(tmp_path, service, respond) as (adapter, _):
            gateway = ModelHubTurnGateway(service)
            base, token = await gateway.endpoint(
                "vibey", process_scope="buffered", turn_id="turn_vibey",
                requested_model_id="menu-alias", resolved_model_id="shared-model", source_id=primary.id,
            )
            try:
                headers = {"Authorization": f"Bearer {token}", "x-avibe-turn-id": "turn_vibey"}
                if pinned:
                    headers.update({"x-avibe-pin-source": primary.id, "x-avibe-pin-model": "shared-model"})
                async with aiohttp.ClientSession(trust_env=False) as client:
                    async with client.post(
                        f"{base}/v1/responses", headers=headers,
                        json={"model": "shared-model", "stream": True, "input": "fixture prompt"},
                    ) as response:
                        if pinned and not transport:
                            assert response.status == 409
                            assert (await response.json())["error"]["code"] == "pin_unavailable"
                            assert SERVED_HOP_HEADER not in response.headers
                        else:
                            assert response.status == 200 and await response.read() == final
                            assert json.loads(response.headers[SERVED_HOP_HEADER])["source"] == (primary.id if transport else backup.id)
                await gateway._drain_turn_requests("turn_vibey")
                assert len(calls) == (1 if pinned and not transport else 2)
                assert clock.delays == []  # A ready backup is not the cooling primary.
                assert adapter._active_transports == 0
                assert _usage_of(service, primary.id)["requests"] == (2 if transport else 1)
                if transport:
                    assert calls[0] == calls[1]
                elif pinned:
                    assert gateway.correlation.terminal_projection("turn_vibey", backend="vibey") is None
                else:
                    assert _usage_of(service, backup.id)["requests"] == 1
                    gateway.correlation.settle("turn_vibey", settled_by=SETTLED_BY_TERMINAL_RESULT)
                    assert service.provenance.get("turn_vibey")["served"]["source_id"] == backup.id
            finally:
                await gateway.close()
    asyncio.run(run())


@pytest.mark.parametrize('mode', ['pinned', 'plain_thread', 'exact_replay'])
async def test_vibey_single_send_keeps_full_first_byte_patience(tmp_path, monkeypatch, mode):
    """MH-RUNTIME-013: the short deadline is unsafe when there is no ordinary retry."""
    from core.anthropic_thread_errors import THREAD_RECOVERY_HEADER
    from vibe.model_hub_runtime import client as transport

    monkeypatch.setattr(transport, '_VIBEY_FIRST_BYTE_SECONDS', 0.15)
    replay = mode == 'exact_replay'
    source = (_source('src_primary01', 'Primary') if replay else
              _source('src_primary01', 'Primary', vendor='anthropic', protocol='anthropic'))
    service = _vibey_service(tmp_path, [source])
    clock = Clock()
    service.now, service.recovery = clock.now, clock.policy()
    calls = []
    final = output('winner') + ending() if replay else b''.join(WIRE['anthropic'][:3])

    async def respond(request):
        calls.append(await request.json())
        if replay and len(calls) == 1:
            dropped = event({'type': 'error', 'error': {'code': 'upstream_http2_stream_error'}})
            return web.Response(body=THINKING + dropped, content_type='text/event-stream')
        await asyncio.sleep(0.3)
        return web.Response(body=final, content_type='text/event-stream')

    async with loopback_engine(tmp_path, service, respond):
        gateway = ModelHubTurnGateway(service)
        try:
            base, token = await gateway.endpoint(
                'vibey', process_scope='single', turn_id='turn_single', requested_model_id='menu-alias',
                resolved_model_id='shared-model', source_id=source.id,
            )
            headers = {'Authorization': f'Bearer {token}', 'x-avibe-turn-id': 'turn_single'}
            if not replay:
                headers.update({'x-avibe-pin-source': source.id, 'x-avibe-pin-model': 'shared-model'})
                if mode == 'plain_thread':
                    headers[THREAD_RECOVERY_HEADER] = '1'
            endpoint = 'responses' if replay else 'messages'
            async with aiohttp.ClientSession(trust_env=False) as client:
                async with client.post(f'{base}/v1/{endpoint}', headers=headers,
                                       json={'model': 'shared-model', 'stream': True}) as response:
                    assert response.status == 200 and await response.read() == final
            assert len(calls) == (2 if replay else 1)
        finally:
            await gateway.close()


async def test_opencode_replaces_a_private_tool_attempt_without_exposing_it(tmp_path, monkeypatch):
    """MH-RETRY-OVERLOAD-002: OpenCode must never execute a discarded call."""
    service, clock, models = configured_service(tmp_path)
    monkeypatch.setitem(BACKENDS, "opencode", ("responses", "openai_responses"))
    attempts = [output("discarded") + ending(error="server_error"), output("winner") + ending()]
    calls = []

    async def respond(request):
        calls.append(await request.json())
        return web.Response(body=attempts[len(calls) - 1], content_type="text/event-stream")

    async with loopback_engine(tmp_path, service, respond):
        async with gateway_client(service, "opencode", models["opencode"]) as (_, client, url, headers):
            async with client.post(url, headers=headers, json={"model": "shared-model", "stream": True}) as response:
                assert await response.read() == attempts[1]
    assert len(calls) == 2 and clock.delays == [30]


@pytest.mark.parametrize("cancel", [False, True])
def test_initial_response_waits_for_terminal_and_owns_spool_until_cleanup(tmp_path, monkeypatch, cancel):
    """MH-RETRY-OVERLOAD-002: no early downstream bytes, bounded RAM, disconnect cleanup."""
    async def run():
        service, _clock, models = configured_service(tmp_path)
        monkeypatch.setitem(BACKENDS, "opencode", ("responses", "openai_responses"))
        rolled_to_disk, release, upstream_closed, spool_closed = (asyncio.Event() for _ in range(4))
        loop = asyncio.get_running_loop()
        body = output("before-terminal-" + "x" * 300_000)
        files = []

        class TrackedSpool(turn_gateway.tempfile.SpooledTemporaryFile):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                files.append(self)

            def close(self):
                super().close()
                loop.call_soon_threadsafe(spool_closed.set)

            def rollover(self):
                super().rollover()
                # The gateway writes on a worker thread; signal only after the real spill.
                loop.call_soon_threadsafe(rolled_to_disk.set)

        monkeypatch.setattr(turn_gateway.tempfile, "SpooledTemporaryFile", TrackedSpool)

        async def respond(request):
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            try:
                await response.write(body)
                await release.wait()
                await response.write(ending())
                await response.write_eof()
                return response
            finally:
                upstream_closed.set()

        async with loopback_engine(tmp_path, service, respond) as (adapter, _):
            async with gateway_client(service, "opencode", models["opencode"]) as (_, client, url, headers):
                task = asyncio.create_task(client.post(url, headers=headers, json={"model": "shared-model", "stream": True}))
                try:
                    await asyncio.wait_for(rolled_to_disk.wait(), 2)
                    assert not (await asyncio.wait({task}, timeout=0.05))[0], "headers committed before terminal"
                    if cancel:
                        task.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await task
                        await asyncio.wait_for(upstream_closed.wait(), 2)
                    else:
                        release.set()
                        response = await asyncio.wait_for(task, 2)
                        assert await response.read() == body + ending()
                    # OpenCode shares a server across turns, so a turn drain cannot observe cleanup.
                    await asyncio.wait_for(spool_closed.wait(), 2)
                    assert adapter._active_transports == 0
                    assert files and all(payload.closed for payload in files)
                    assert any(payload._rolled for payload in files)
                finally:
                    release.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            assert _usage_of(service, service.store.load().sources[0].id)["requests"] == 1
    asyncio.run(run())


@pytest.mark.parametrize("late_seconds,expected_calls", [(0, 3), (121, 2)])
def test_replay_keeps_preoutput_recovery_window(tmp_path, late_seconds, expected_calls):
    """MH-RETRY-OVERLOAD-003: an earlier refusal's window must not reset at replay."""
    async def run():
        service, clock, models = configured_service(tmp_path)
        calls = []
        first = THINKING + ending(error="server_error")
        final = output("final") + ending()

        async def respond(request):
            calls.append(await request.json())
            if len(calls) == 1:
                return web.json_response({"error": {"type": "server_error"}}, status=503)
            if len(calls) == 2:
                clock.advance(late_seconds)
            else:
                assert not any(event["kind"] == "recover" for event in service.events.list())
            return web.Response(body=first if len(calls) == 2 else final, content_type="text/event-stream")

        async with loopback_engine(tmp_path, service, respond):
            async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
                async with client.post(url, headers=headers, json={"model": "shared-model", "stream": True}) as response:
                    if late_seconds:
                        assert response.status == 400
                        assert (await response.json())["error"]["code"] == "model_hub_recovery_exhausted"
                    else:
                        assert response.status == 200 and await response.read() == final
                await gateway._drain_turn_requests("turn_lifecycle")
                assert len(calls) == expected_calls
                assert clock.delays == ([30] if late_seconds else [30, 60])
                assert sum(event["kind"] == "recover" for event in service.events.list()) == (0 if late_seconds else 1)
                assert gateway.correlation.recovery_snapshot("turn_lifecycle") == []
    asyncio.run(run())


@pytest.mark.parametrize("backend,protocol", [("claude", "anthropic"), ("opencode", "openai_chat")])
def test_other_protocols_still_stream_before_terminal_and_never_replay(tmp_path, backend, protocol):
    """MH-RETRY-OVERLOAD-001: the exception must not broaden to other wire protocols."""
    async def run():
        source = _source("src_other001", "Other", protocol=protocol, vendor="anthropic" if backend == "claude" else "openai")
        service, clock, models = configured_service(tmp_path, sources=[source])
        prefix = WIRE[protocol][0] + WIRE[protocol][1]
        error = (b'data: ' if protocol == "openai_chat" else b'event: error\ndata: ') + json.dumps({
            "type": "error", "error": {"type": "server_error", "message": OVERLOAD},
        }).encode() + b"\n\n"
        release = asyncio.Event()
        calls = 0

        async def respond(request):
            nonlocal calls
            calls += 1
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            await response.write(prefix)
            await release.wait()
            await response.write(error)
            return response

        async with loopback_engine(tmp_path, service, respond):
            async with gateway_client(service, backend, models[backend]) as (_, client, url, headers):
                try:
                    response = await asyncio.wait_for(client.post(
                        url, headers=headers, json={"model": "shared-model", "stream": True},
                    ), 2)
                    assert await asyncio.wait_for(response.content.readexactly(len(prefix)), 2) == prefix
                    release.set()
                    assert await response.read() == error
                    assert calls == 1 and clock.delays == []
                finally:
                    release.set()
    asyncio.run(run())


@pytest.mark.parametrize("stage,terminal", [
    ("write", True), ("read", True), ("limit", True),
    ("write", False), ("limit", False), ("read", False),
])
def test_spool_io_failure_is_local_metered_and_never_replayed(tmp_path, monkeypatch, stage, terminal):
    """MH-RETRY-OVERLOAD-002: added disk I/O cannot lose usage or blame the provider."""
    async def run():
        service, clock, models = configured_service(tmp_path)
        original = turn_gateway.tempfile.SpooledTemporaryFile
        files = []
        calls = 0
        upstream_closed = asyncio.Event()
        body = THINKING + ending() if terminal else event({
            "type": "response.created", "response": {"usage": {"input_tokens": 13, "output_tokens": 1}},
        }) + THINKING

        live_read = stage == "read" and not terminal
        first_text = event({"type": "response.output_text.delta", "delta": "first live text"})
        prefix_written = asyncio.Event()
        loop = asyncio.get_running_loop()

        def faulty_spool(*args, **kwargs):
            payload = original(*args, **kwargs)
            files.append(payload)

            def fail_io(*_args):
                raise OSError(28 if stage == "write" else 5, "fixture local disk error")

            if live_read:
                write = payload.write

                def signal_write(chunk):
                    size = write(chunk)
                    loop.call_soon_threadsafe(prefix_written.set)
                    return size

                payload.write = signal_write
            if stage != "limit":
                setattr(payload, stage, fail_io)
            return payload

        monkeypatch.setattr(turn_gateway.tempfile, "SpooledTemporaryFile", faulty_spool)
        if stage == "limit":
            monkeypatch.setattr(turn_gateway, "_MAX_REPLAY_BUFFER_BYTES", len(body) - 1)

        async def respond(request):
            nonlocal calls
            calls += 1
            if terminal:
                return web.Response(body=body, content_type="text/event-stream")
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            try:
                await response.write(body)
                if live_read:
                    # Keep the engine prelude private until the gateway owns the spool.
                    await prefix_written.wait()
                    await response.write(first_text)
                # No terminal exists when storage fails. Only gateway teardown
                # may close this still-live upstream, not a fixture timeout.
                await asyncio.Future()
            finally:
                upstream_closed.set()

        async with loopback_engine(tmp_path, service, respond) as (adapter, _):
            async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
                async with client.post(url, headers=headers, json={"model": "shared-model", "stream": True}, timeout=4) as response:
                    response_body = await response.read()
                    assert response.status == (200 if stage == "read" else 502)
                    assert b"engine_down" in response_body
                await gateway._drain_turn_requests("turn_lifecycle")
                if not terminal:
                    await asyncio.wait_for(upstream_closed.wait(), 2)
                assert adapter._active_transports == 0 and clock.delays == [] and calls == 1
                assert files and all(payload.closed for payload in files)
                source = service.store.load().sources[0]
                assert _usage_of(service, source.id)["requests"] == 1
                if not terminal:
                    assert _usage_of(service, source.id)["input_tokens"] == 13
                assert source.state.status == "standby"
                gateway.correlation.settle("turn_lifecycle", settled_by=SETTLED_BY_TERMINAL_RESULT)
                assert service.provenance.get("turn_lifecycle")["terminal_error"]["reason"] == "engine_down"
    asyncio.run(run())


def test_cancellation_during_replay_wait_keeps_only_the_metered_failed_attempt(tmp_path):
    """MH-RETRY-OVERLOAD-002: dropping the first body must reset every attempt-owned debt."""
    async def run():
        service, _clock, models = configured_service(tmp_path)
        waiting = asyncio.Event()
        calls = 0

        async def wait_for_cancel(_seconds):
            waiting.set()
            await asyncio.Future()

        service.recovery.sleep = wait_for_cancel

        async def respond(request):
            nonlocal calls
            calls += 1
            return web.Response(body=THINKING + ending(error="server_error"), content_type="text/event-stream")

        async with loopback_engine(tmp_path, service, respond) as (adapter, _):
            async with gateway_client(service, "codex", models["codex"]) as (gateway, client, url, headers):
                task = asyncio.create_task(client.post(url, headers=headers, json={"model": "shared-model", "stream": True}))
                try:
                    await asyncio.wait_for(waiting.wait(), 2)
                    progress = gateway.correlation.recovery_snapshot("turn_lifecycle")
                    assert progress and progress[0]["phase"] == "waiting"
                    assert gateway.correlation.terminal_projection("turn_lifecycle", backend="codex") is None
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await gateway._drain_turn_requests("turn_lifecycle")
                assert adapter._active_transports == 0 and calls == 1
                source = service.store.load().sources[0]
                assert _usage_of(service, source.id)["requests"] == 1
                assert service.recovery._sources[source.id, "shared-model"].owner is None
                assert gateway.correlation.recovery_snapshot("turn_lifecycle") == []
    asyncio.run(run())
