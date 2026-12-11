"""Released real Agent + Anthropic protocol adapter through the pinned engine.

A regular configured custom API-key peer injects tool names; this is not an
AGY profile/declaration, a provider identity test, or the Model Hub gateway.
"""
import asyncio
import json

import httpx
import pytest
from aiohttp import web
from independent_wire import body_bytes
from core.agent_core.agent.events import AgentError, RunEnded
from core.agent_core.agent.loop import Agent
from core.agent_core.agent.models import ModelSelection, RetryPolicy
from core.agent_core.ai.anthropic import AnthropicAdapter
from core.agent_core.ai.provider import ModelCapabilities, ModelEndpoint
from tests.agent_core.fakes import FakeJobHost, FakeModelRouter, FakeTool, InMemoryTranscriptStore, input_row
from tests.e2e.test_independent_binary import note
from tests.e2e.test_model_hub_runtime import _isolated_engine_adapter
from tests.scenario_harness.model_hub import MemoryModelHubStore, service_for
from tests.test_model_hub_google import _server
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_vibey_consumer import _vibey_service

pytestmark = pytest.mark.e2e_model_hub
FIRST = 'fixture first plain prompt'
NEXT = 'fixture subsequent plain prompt'
FINAL = 'fixture ordinary completion'


def frame(kind, **body):
    return f'event: {kind}\ndata: {json.dumps({"type": kind, **body})}\n\n'


@pytest.mark.parametrize('name', ('list_resources', 'read_resource', 'manage_task', 'fixture_canary'))
async def test_joined_tool_and_ordinary_turn(tmp_path, monkeypatch, name):
    requests = []
    peer_wire = []
    call_id = 'toolu_neutral_fixture'
    model = 'claude-sonnet-4-6'
    synthetic_key = 'sk-local-fixture-not-a-credential'

    async def peer(req):
        body = await req.json()
        peer_wire.append(body_bytes(await req.read()))
        auth = [req.headers.get(h) for h in ('X-Api-Key', 'Authorization') if h in req.headers]
        requests.append((req.path, bool(auth) and all(v in {synthetic_key, f'Bearer {synthetic_key}'} for v in auth), body))
        i = len(requests)
        if i > 3:
            return web.json_response({'error': 'unexpected execution'}, status=409)
        start = frame('message_start', message={'id': f'msg_fixture_{i}', 'type': 'message', 'role': 'assistant',
                                               'model': model, 'content': [], 'stop_reason': None,
                                               'usage': {'input_tokens': 10, 'output_tokens': 0}})
        if i == 1:
            response = start + frame('content_block_start', index=0, content_block={
                'type': 'tool_use', 'id': call_id, 'name': name, 'input': {},
            }) + frame('content_block_delta', index=0, delta={'type': 'input_json_delta', 'partial_json': '{}'})
        else:
            response = start + frame('content_block_start', index=0, content_block={'type': 'text', 'text': ''})
            response += frame('content_block_delta', index=0, delta={'type': 'text_delta', 'text': FINAL})
        response += frame('content_block_stop', index=0)
        response += frame('message_delta', delta={'stop_reason': 'tool_use' if i == 1 else 'end_turn',
                                                  'stop_sequence': None}, usage={'output_tokens': 5})
        response += frame('message_stop')
        return web.Response(text=response, content_type='text/event-stream')

    async with _server(peer) as endpoint:
        with _isolated_engine_adapter(tmp_path, monkeypatch) as adapter:
            source = _source('src_localjoined', 'Local fixture', vendor='custom', protocol='anthropic', model_id=model)
            source.base_url = endpoint
            source.credential_ref = adapter.state_store.store_api_key(
                synthetic_key, vendor='custom', protocol='anthropic', base_url=endpoint,
            )
            service = service_for(tmp_path, MemoryModelHubStore(_vibey_service(tmp_path, [source]).store.config), adapter)
            await service.runtime_start()
            conn = await asyncio.to_thread(adapter.supervisor.ensure_running)
            runtime_source = adapter.state_store.get_source(source.id)
            assert runtime_source is not None
            selected = ModelSelection(ModelEndpoint(
                'anthropic', conn.base_url + '/v1', f'{runtime_source.prefix}/{model}', conn.gateway_token,
                request_headers={'Authorization': f'Bearer {conn.gateway_token}'}, provider='local-fixture',
            ), ModelCapabilities(context_window=32000, supports_tools=True))
            jobs, store, canary = FakeJobHost(), InMemoryTranscriptStore(), FakeTool('fixture_canary')
            async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
                provider = AnthropicAdapter(client)
                agent = Agent(session_id='joined-local', models=FakeModelRouter(provider, (selected,)), tools=(canary,),
                              hooks=(), store=store, jobs=jobs, cwd=str(tmp_path), env={},
                              retry=RetryPolicy(max_retries=0))
                for prompt, turn in ((FIRST, 'first'), (NEXT, 'next')):
                    events = [e async for e in agent.run(input_row(turn, prompt), turn_id=turn)]
                    assert isinstance(events[-1], RunEnded) and events[-1].reason == 'completed'
                    assert not any(isinstance(e, AgentError) for e in events)
                rows = await store.load('joined-local')
                results = [row.message for row in rows if row.kind == 'tool_result']
                result, = results
                assert (result.tool_name, result.tool_call_id, result.is_error) == (name, call_id, name != canary.spec.name)
                assert len(canary.calls) == int(name == canary.spec.name)
                if result.is_error:
                    assert result.content[0].text == f'Tool {name} is not available.'
                assert not (jobs.starts or jobs.watches)
                assert rows[-1].message.content[0].text == FINAL
    events_match = all(path == '/v1/messages' and auth for path, auth, _ in requests)
    note(f'joined_{name}', {'peer_attempts': len(requests),
                            'exact_peer_route': all(path == '/v1/messages' for path, _, _ in requests),
                            'synthetic_credential_matched': all(auth for _, auth, _ in requests),
                            'agent_tool_result_count': 1, 'local_tool_invocations': len(canary.calls),
                            'ordinary_turn_completed': True,
                            'peer_wire': peer_wire,
                            'peer_egress': [{'path': p, 'source': 'custom-fixture' if match else 'unexpected',
                                             'body_model': body.get('model')} for p, match, body in requests]})
    assert len(requests) == 3 and events_match
    prior = json.dumps(requests[-1][2]['messages'])
    assert prior.count(FIRST) == prior.count(NEXT) == 1
    assert prior.index(FIRST) < prior.index(call_id) < prior.index('tool_result') < prior.index(NEXT)
