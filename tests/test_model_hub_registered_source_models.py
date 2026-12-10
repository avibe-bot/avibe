"""Live registered routes, distinct from Source discovery and inferred route targets."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from tests.test_model_hub_runtime import _binding, _fixture_supervisor
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.client import EngineClient, EngineConnection
from vibe.model_hub_runtime.supervisor import RegistryBindings


@pytest.mark.reap_processes
@pytest.mark.asyncio
async def test_registry_tracks_applied_gemini_oauth_bindings_not_saved_model_ids(tmp_path, monkeypatch):
    supervisor, store = _fixture_supervisor(tmp_path)
    adapter = CLIProxyEngineAdapter(supervisor=supervisor)
    # Even prepared OAuth records must never authorize a start from a read.
    sources = ("src_gemini0001", "src_gemini0002", "src_gemini0003")
    bindings = []
    prefixes = []
    for source in sources:
        ref = store.bind_oauth_credential(source, "gemini", f"antigravity-{source}.json")
        prefixes.append(store.credential_metadata(ref)["prefix"])
        bindings.append(_binding(ref, source_id=source, vendor="gemini", base_url=None,
                                 allowed_origins=("vibey",), model_ids=("saved-but-unregistered",)))
    monkeypatch.setattr("vibe.model_hub_runtime.state.system_secrets.live_sealing_enabled", lambda: False)
    search = store.store_api_key("synthetic", vendor="tavily", protocol="search", base_url=None)
    bindings.append(_binding(search, source_id="src_search0001", vendor="tavily", protocol="search", base_url=None))
    store.sync_sources(bindings)
    assert await adapter.registered_source_models() is None
    assert not supervisor.is_running() and not supervisor._start_attempted

    shared, second = "gemini-3-flash", "gemini-3.8-flash-high"
    p1, p2, _ = prefixes
    listed = {f"{p1}/{shared}", f"{p2}/{shared}", f"{p2}/{second}", f"{p2}/vendor/slash-id",
              "unqualified", "foreign/grant-model"}
    loop_thread = threading.get_ident()
    read_started = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()

    def read(_client, *, timeout):
        assert timeout > 0 and threading.get_ident() != loop_thread
        if not resume.is_set():
            loop.call_soon_threadsafe(read_started.set)
            assert resume.wait(timeout)
        return frozenset(listed)

    try:
        await asyncio.to_thread(supervisor.ensure_running)
        monkeypatch.setattr(EngineClient, "list_model_ids", read)
        resume.set()
        assert await adapter.registered_source_models() == {
            sources[0]: frozenset({shared}), sources[1]: frozenset({shared, second, "vendor/slash-id"}),
            sources[2]: frozenset(),
        }
        listed.add(f"{p2}/{p1}/{shared}")
        assert await adapter.registered_source_models() is None
        listed.clear()
        assert await adapter.registered_source_models() == dict.fromkeys(sources, frozenset())
        # Same live port and even an unchanged prefix must not make a listing
        # taken across a rebind authoritative for the newer configuration.
        resume.clear()
        pending = asyncio.create_task(adapter.registered_source_models())
        await asyncio.wait_for(read_started.wait(), 2)
        await adapter.sync_sources([])
        resume.set()
        assert await pending is None
        assert await adapter.registered_source_models() == {}
    finally:
        resume.set()
        await asyncio.to_thread(supervisor.stop)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "length", "body", "expected"), [
    (200, None, b'{"object":"list","data":[]}', {"src": frozenset()}),
    (200, None, b'{"object":"list","data":[{"id":"p/gemini-3-flash"}]}', {"src": frozenset({"gemini-3-flash"})}),
    (503, None, b'{"object":"list","data":[]}', None),
    (206, None, b'{"object":"list","data":[]}', None),
    (200, 100, b'{"object":"list","data":[]}', None),  # valid JSON before declared EOF
    (200, "omit", b'{"object":"list","data":[]}' + b" " * 256, None),
    (200, None, b'{"object":"list","data":[', None),
    (200, None, b'{"object":"list","data":[{}]}', None),
    (200, None, b'{"object":"list","data":[],"has_more":true}', None),
])
async def test_only_complete_loopback_listing_establishes_a_registry(status, length, body, expected, monkeypatch):
    monkeypatch.setattr("vibe.model_hub_runtime.client._REGISTERED_MODEL_LIST_MAX_BYTES", 128)
    requests = []

    async def serve(reader, writer):
        requests.append(await reader.readuntil(b"\r\n\r\n"))
        length_header = "" if length == "omit" else f"Content-Length: {length or len(body)}\r\n"
        writer.write(f"HTTP/1.1 {status} fixture\r\n{length_header}\r\n".encode() + body)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        bindings = RegistryBindings(EngineConnection(f"http://127.0.0.1:{port}", "management", "fixture"), (("src", "p"),))
        adapter = CLIProxyEngineAdapter(supervisor=SimpleNamespace(registry_bindings=lambda: bindings, state_store=None))
        assert await adapter.registered_source_models() == expected
        request, = requests
        assert request.startswith(b"GET /v1/models ") and b"Authorization: Bearer fixture\r\n" in request
        assert b"management" not in request
