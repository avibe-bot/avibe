"""Ordinary 3.2.8 Hub-managed OAuth routes using only file fixtures and loopback."""

import asyncio
import copy
import gzip
import json
import os
import signal
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from aiohttp import web
from independent_wire import body_bytes

from tests.e2e.sync_grouping_tls_peer import tls_grant_peer
from tests.e2e.test_model_hub_runtime import _isolated_engine_adapter
from tests.e2e.test_sync_grouping_ordinary import (
    ARGS,
    CALL,
    TOOL,
    _check,
    _exercise,
    _response,
    _safe_headers,
    _write_row,
)
from tests.test_model_hub_google import GOOGLE_RESPONSE, _server, _sse
from tests.test_model_hub_l3 import _source

pytestmark = pytest.mark.e2e_model_hub

# Vendor, grant provider, frontend, upstream response protocol, route model,
# and optional official-shaped TLS target for grants without an override.
OAUTH_ROUTES = (
    ('anthropic', 'claude', 'anthropic', 'anthropic', 'claude-sonnet-4-6', ('api.anthropic.com',)),
    ('openai', 'codex', 'openai_responses', 'openai_responses', 'gpt-6-sol', ('chatgpt.com',)),
    ('gemini', 'antigravity', 'openai_chat', 'google', 'gemini-3-flash', ()),
    ('kimi', 'kimi', 'openai_chat', 'openai_chat', 'kimi-k2.6', ()),
    ('xai', 'xai', 'openai_chat', 'openai_responses', 'grok-4.7-build-fast', ()),
)


def test_oauth_inventory_matches_installed_wheel():
    from vibe.model_hub_runtime.adapter import _HUB_SUBSCRIPTION_PROTOCOLS, _OAUTH_ENDPOINTS

    observed = {key: val[2] for key, val in _OAUTH_ENDPOINTS.items()}
    assert observed.pop('codex') == observed['openai']  # Same grant provider and start flow; not a second executor.
    assert observed == {vendor: provider for vendor, provider, *_ in OAUTH_ROUTES}
    assert _HUB_SUBSCRIPTION_PROTOCOLS == {vendor: client for vendor, _, client, *_ in OAUTH_ROUTES
                                          if vendor in {'gemini', 'kimi', 'xai'}}


@pytest.mark.parametrize(('vendor', 'provider', 'frontend', 'upstream', 'model', 'authorities'), OAUTH_ROUTES,
                         ids=[spec[0] for spec in OAUTH_ROUTES])
async def test_oauth_ordinary_turn(tmp_path, monkeypatch, vendor, provider, frontend, upstream, model, authorities):
    seen = []
    controls = []
    stages = []
    gateway_stages = []
    stack_probe = provider == 'claude' and os.environ.get('MATRIX_CLAUDE_STACK') == '1'
    python_probe = provider == 'claude' and os.environ.get('MATRIX_CLAUDE_STACK') == 'python'
    recovery_probe = provider == 'claude' and os.environ.get('MATRIX_CLAUDE_STACK') == 'recovery'
    failure_trace = []
    python_stacks = []
    stderr_path = tmp_path / 'private-engine-stderr'
    killed = False
    key = f'synthetic-ordinary-{provider}'
    if provider == 'claude':
        key = f'sk-ant-oat-{key}'
    if provider == 'antigravity':
        key = f'ya29.{key}'
    # Kimi subscription execution strips the public alias's kimi- prefix.
    upstream_model = model.removeprefix('kimi-') if provider == 'kimi' else model

    async def peer(request):
        stages.append('headers')
        raw = await request.read()
        peer_bytes = body_bytes(raw)
        stages.append('read')
        if request.headers.get('Content-Encoding', '').lower() == 'gzip' and raw.startswith(b'\x1f\x8b'):
            raw = gzip.decompress(raw)
        body = json.loads(raw) if raw else {}
        if request.path.endswith(':fetchAvailableModels') and provider == 'antigravity':
            controls.append(request.path)
            return web.json_response({'models': {model: {}}})
        if request.path.endswith((':loadCodeAssist', ':fetchQuotaStatus')) and provider == 'antigravity':
            controls.append(request.path)
            return web.json_response({'cloudaicompanionProject': 'fixture-project'})
        seen.append({'method': request.method, 'path': request.path, 'query': dict(request.query),
                     'headers': _safe_headers(request.headers, key), 'body': body, 'peer_body_bytes': peer_bytes})
        ordinal = len(seen)
        if ordinal > 3:
            return web.json_response({'error': 'duplicate fixture call'}, status=409)
        if provider != 'antigravity' or ordinal == 3:
            response = _response(upstream, upstream_model, ordinal, stream=body.get('stream') is True)
            stages.append('return')
            if provider == 'claude':
                # Exercise a normal finite HTTP/1.1 reply and expose the flush boundary.
                response.force_close()
                await response.prepare(request)
                await response.write_eof()
                stages.append('flushed')
            return response
        obj = copy.deepcopy(GOOGLE_RESPONSE)
        if ordinal == 1:
            obj['candidates'][0]['content']['parts'] = [{'functionCall': {'id': CALL, 'name': TOOL['name'], 'args': ARGS}}]
        if 'streamGenerateContent' in request.path:
            return web.Response(body=_sse({'response': obj}), content_type='text/event-stream')
        return web.json_response({'response': obj})

    async with AsyncExitStack() as peers:
        root = await peers.enter_async_context(_server(peer))
        env = {}
        dial = []
        credentials = {
            'type': provider, 'email': 'ordinary-fixture@example.invalid', 'access_token': key,
            'refresh_token': '', 'expired': '2099-01-01T00:00:00Z', 'expires_at': '2099-01-01T00:00:00Z',
            'account_id': 'ordinary-fixture-account', 'plan_type': 'pro',
        }
        if authorities:
            proxy, ca, dial = await peers.enter_async_context(tls_grant_peer(tmp_path, authorities, peer))
            credentials['proxy_url'] = proxy
            env['SSL_CERT_FILE'] = ca
        else:
            credentials['base_url'] = root
        if provider == 'antigravity':
            credentials['project_id'] = 'fixture-project'
            env['ANTIGRAVITY_MODEL_ENDPOINT_URL'] = root
        with _isolated_engine_adapter(tmp_path, monkeypatch) as adapter:
            spawn = adapter.supervisor._process_factory

            spawned = []

            def start_with_fixture_environment(args, **kwargs):
                adjusted = {**kwargs, 'env': {**kwargs['env'], **env}}
                if not stack_probe:
                    return spawn(args, **adjusted)
                adjusted['env']['GOTRACEBACK'] = 'all'
                with stderr_path.open('ab') as stderr:
                    process = spawn(args, **{**adjusted, 'stderr': stderr})
                spawned.append(process)
                return process

            async def dump_fixture_engine_if_stuck():
                nonlocal killed
                for _ in range(100):
                    if gateway_stages and len(seen) == 1:
                        break
                    await asyncio.sleep(0.1)
                await asyncio.sleep(5)
                if gateway_stages != ['1:post'] or len(seen) != 1:
                    return
                if python_probe:
                    for task in asyncio.all_tasks():
                        if task is asyncio.current_task():
                            continue
                        coro = task.get_coro()
                        stack = []
                        for _ in range(50):
                            if coro is None:
                                break
                            frame = getattr(coro, 'cr_frame', None) or getattr(coro, 'gi_frame', None)
                            if frame is not None:
                                name = frame.f_globals.get('__name__', '')
                                if name.startswith(('vibe.', 'core.', 'aiohttp.', 'modules.agents.', 'tests.e2e.')):
                                    stack.append(f'{name}.{frame.f_code.co_name}')
                            coro = getattr(coro, 'cr_await', None) or getattr(coro, 'gi_yieldfrom', None)
                        if stack:
                            python_stacks.append(stack)
                if stack_probe and len(spawned) == 1 and spawned[0].poll() is None:
                    killed = True
                    spawned[0].send_signal(signal.SIGQUIT)

            monkeypatch.setattr(adapter.supervisor, '_process_factory', start_with_fixture_environment)
            auth_name = f'{provider}-ordinary-fixture.json'
            source_id = 'src_ordinary001'
            source = _source(source_id, 'Synthetic subscription', vendor=vendor, protocol=frontend, model_id=model)
            source.kind = 'subscription'
            source.billing = 'monthly'
            if provider in {'claude', 'codex'}:
                source.credential_ref = adapter.state_store.stage_oauth_credential(source_id, vendor, auth_name, credentials)
                await adapter.activate_oauth_credential(source.credential_ref)
            else:
                # Resume the persisted Hub OAuth ownership, whose browser/device grant is populated by CPA.
                source.credential_ref = adapter.state_store.bind_oauth_credential(source_id, vendor, auth_name)
                bound = adapter.state_store.credential_metadata(source.credential_ref)
                adapter.state_store.write_oauth_auth_file(auth_name, {**credentials, 'prefix': bound['prefix']})
            watchdog = (asyncio.create_task(dump_fixture_engine_if_stuck()) if stack_probe or python_probe else None)
            try:
                turns = await _exercise(tmp_path, adapter, source, frontend, seen, trace=gateway_stages,
                                        failure_trace=failure_trace if recovery_probe else None)
            except TimeoutError:
                turns = None
            finally:
                if watchdog:
                    watchdog.cancel()
                    await asyncio.gather(watchdog, return_exceptions=True)
            if turns is None or killed:
                diagnostic = {'proxy': dial[:8], 'peer_stages': stages[:8], 'inference_requests': len(seen),
                              'control_requests': len(controls), 'gateway_stages': gateway_stages[:14],
                              'python_symbols': sorted(python_stacks)[:20], 'failure_trace': failure_trace[:12]}
                diag_path = Path(os.environ['MATRIX_ROWS']).parent / 'diag' / f'oauth-{vendor}.json'
                diag_path.parent.mkdir(exist_ok=True)
                if killed:
                    if spawned[0].poll() is None:
                        await asyncio.to_thread(spawned[0].wait, 5)
                    stderr_path.replace(diag_path.with_suffix('.private-stack'))
                diag_path.write_text(json.dumps(diagnostic), encoding='utf-8')
                pytest.fail('fixture stalled; redacted transport stages in evidence', pytrace=False)
    _write_row(f'oauth-{vendor}-{frontend}', turns)
    assert 'rejected' not in dial, 'unexpected authority, refused locally'
    if authorities:
        assert dial, 'OAuth route did not dial the synthetic provider peer'
    _check(turns, source, upstream_model, frontend,
           expected_text='Answer: 上海' if provider == 'antigravity' else 'mock response')
