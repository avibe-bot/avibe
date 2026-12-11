"""Linux scratch ordinary-turn fixture; run only from the installed 3.2.8 harness."""

import copy
import json
import os
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

import aiohttp
import pytest
from aiohttp import web

from core.handlers.model_hub.provenance import SERVED_HOP_HEADER
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
from independent_wire import body_bytes
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.e2e.drivers.mock_llm_upstream import _buffered_response, _stream_frames
from tests.e2e.test_model_hub_runtime import _isolated_engine_adapter
from tests.scenario_harness.model_hub import MemoryModelHubStore, service_for
from tests.test_model_hub_google import GOOGLE_RESPONSE, _server, _sse
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_vibey_consumer import _vibey_service

pytestmark = pytest.mark.e2e_model_hub

# Exact installed-wheel preset inventory, not aliases for executor classes.
PRESETS = {
    'openai_responses': ('openai', 'xai'),
    'anthropic': ('anthropic', 'minimax'),
    'google': ('gemini',),
    'openai_chat': ('deepseek', 'qwen', 'kimi', 'openrouter', 'zhipuai', 'siliconflow',
                    'volcengine', 'mistral', 'groq', 'together', 'fireworks'),
}
PATH = {'openai_responses': '/v1/responses', 'anthropic': '/v1/messages',
        'openai_chat': '/v1/chat/completions', 'google': '/v1beta/models/'}
MODEL = 'fixture-model'
FIRST = 'first turn: 上海'
SECOND = 'second turn: use the observed forecast'
SEEN = 'forecast: 晴朗'
TOOL = dict(name='lookup_weather', description='Fixture weather', parameters={
    'type': 'object', 'properties': {'city': {'type': 'string'}}, 'required': ['city'],
})
ARGS = {'city': '上海'}
CALL = 'call_fixture'
FIXTURE_VERSION = 1


def wire_request(protocol, model, ordinal):
    stream = ordinal == 2
    history = ordinal == 2
    prompt = FIRST if ordinal == 1 or history else 'fixture reject once'
    if protocol == 'google':
        contents = [{'role': 'user', 'parts': [{'text': prompt}]}]
        if history:
            contents += [
                {'role': 'model', 'parts': [{'functionCall': {'name': TOOL['name'], 'args': ARGS}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': TOOL['name'], 'response': {'result': SEEN}}}]},
                {'role': 'user', 'parts': [{'text': SECOND}]},
            ]
        method = 'streamGenerateContent?alt=sse' if stream else 'generateContent'
        return f'{PATH[protocol]}{quote(model, safe="")}:{method}', {
            'contents': contents, 'tools': [{'functionDeclarations': [TOOL]}],
        }
    body = {'model': model, 'stream': stream}
    if protocol == 'openai_responses':
        body.update(input=[{'role': 'user', 'content': prompt}], max_output_tokens=64,
                    tools=[{'type': 'function', **TOOL}])
        if history:
            body['input'] += [
                {'type': 'function_call', 'call_id': CALL, 'name': TOOL['name'], 'arguments': json.dumps(ARGS)},
                {'type': 'function_call_output', 'call_id': CALL, 'output': SEEN},
                {'role': 'user', 'content': SECOND},
            ]
    elif protocol == 'anthropic':
        body.update(max_tokens=64, tools=[{'name': TOOL['name'], 'description': TOOL['description'],
                                          'input_schema': TOOL['parameters']}],
                    messages=[{'role': 'user', 'content': prompt}])
        if history:
            body['messages'] += [
                {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': CALL, 'name': TOOL['name'], 'input': ARGS}]},
                {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': CALL, 'content': SEEN},
                                             {'type': 'text', 'text': SECOND}]},
            ]
    else:
        body.update(max_completion_tokens=64, tools=[{'type': 'function', 'function': TOOL}],
                    messages=[{'role': 'user', 'content': prompt}])
        if history:
            body['stream_options'] = {'include_usage': True}
            body['messages'] += [
                {'role': 'assistant', 'content': None, 'tool_calls': [
                    {'type': 'function', 'id': CALL, 'function': {'name': TOOL['name'], 'arguments': json.dumps(ARGS)}}]},
                {'role': 'tool', 'tool_call_id': CALL, 'content': SEEN},
                {'role': 'user', 'content': SECOND},
            ]
    return PATH[protocol], body


def _response(protocol, model, ordinal, *, stream=False):
    if ordinal == 3:
        error = {'message': 'fixture rejected request', 'type': 'invalid_request_error',
                 'code': 400 if protocol == 'google' else 'fixture_rejected'}
        envelope = {'type': 'error', 'error': {**error, 'type': 'invalid_request_error'}} if protocol == 'anthropic' else {
            'error': error,
        }
        return web.json_response(envelope, status=400)
    if protocol == 'google':
        obj = copy.deepcopy(GOOGLE_RESPONSE)
        if ordinal == 1:
            obj['candidates'][0]['content']['parts'] = [{'functionCall': {'name': TOOL['name'], 'args': ARGS}}]
            return web.json_response(obj)
        return web.Response(body=_sse(obj), content_type='text/event-stream')
    obj = _buffered_response(protocol, {'model': model})
    if ordinal == 1:
        if protocol == 'openai_responses':
            obj['output'] = [{'type': 'function_call', 'id': 'fc_fixture', 'call_id': CALL, 'name': TOOL['name'],
                              'arguments': json.dumps(ARGS), 'status': 'completed'}]
        elif protocol == 'anthropic':
            obj.update(content=[{'type': 'tool_use', 'id': CALL, 'name': TOOL['name'], 'input': ARGS}],
                       stop_reason='tool_use')
        else:
            obj['choices'] = [{'index': 0, 'message': {'role': 'assistant', 'content': None, 'tool_calls': [
                {'type': 'function', 'id': CALL, 'function': {'name': TOOL['name'], 'arguments': json.dumps(ARGS)}}]},
                'finish_reason': 'tool_calls'}]
        if protocol == 'openai_responses' and stream:
            frames = _stream_frames(protocol, {'model': model})
            response = {'type': 'response.completed', 'sequence_number': 7, 'response': obj}
            return web.Response(body=frames[0] + b'event: response.completed\n' + _sse(response),
                                content_type='text/event-stream')
        return web.json_response(obj)
    return web.Response(body=b''.join(_stream_frames(protocol, {'model': model})), content_type='text/event-stream')


def _parse(raw, mime):
    if mime == 'text/event-stream':
        # Preserve event names, frame order, sentinel, and missing/null. HTTP chunk boundaries are not SSE frames.
        frames = []
        for block in raw.replace('\r\n', '\n').split('\n\n'):
            fields = [line.split(':', 1) for line in block.splitlines() if ':' in line]
            data = '\n'.join(value.removeprefix(' ') for key, value in fields if key == 'data')
            if data:
                events = [val.removeprefix(' ') for key, val in fields if key == 'event']
                frames.append({'event': events, 'data': data if data == '[DONE]' else json.loads(data)})
        return frames
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _walk(node):
    """Yield JSON nodes, decoding only known JSON-encoded argument fields."""
    yield node
    if isinstance(node, dict):
        for key, value in node.items():
            if key == 'arguments' and isinstance(value, str):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError:
                    pass
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _terminal(protocol, frames):
    events = [row['data'] for row in frames]
    if protocol == 'openai_responses':
        return any(isinstance(e, dict) and e.get('type') == 'response.completed' for e in events)
    if protocol == 'anthropic':
        return any(isinstance(e, dict) and e.get('type') == 'message_stop' for e in events)
    if protocol == 'google':
        return any(isinstance(e, dict) and any(c.get('finishReason') == 'STOP' for c in e.get('candidates', []))
                   for e in events)
    return events[-1:] == ['[DONE]'] and any(isinstance(e, dict) and any(
        c.get('finish_reason') == 'stop' for c in e.get('choices', [])) for e in events)


def _safe_headers(headers, expected_key):
    names = ('Authorization', 'X-Api-Key', 'X-Goog-Api-Key')
    credential = {}
    for name in names:
        value = headers.get(name)
        if value is not None:
            credential[name.lower()] = 'selected' if value in (expected_key, f'Bearer {expected_key}') else 'other'
    return {'credential': credential, **{
        name.lower(): headers[name] for name in ('Content-Type', 'Accept', 'Anthropic-Version', 'Anthropic-Beta')
        if name in headers
    }}


async def _exercise(tmp_path, adapter, source, client_protocol, seen, *, trace=None, failure_trace=None):
    def note(stage):
        if trace is not None:
            trace.append(stage)

    config = _vibey_service(tmp_path, [source]).store.config
    service = service_for(tmp_path, MemoryModelHubStore(config), adapter)
    if failure_trace is not None:
        original_upstream_failure = service._upstream_failure
        original_wait = service.recovery.wait

        def observe_failure(label, outcome, **kwargs):
            detail = (outcome.upstream_detail or '').lower()
            failure_trace.append({
                'kind': outcome.kind.value, 'http_status': outcome.http_status, 'code': outcome.error_code,
                'detail_markers': [mark for mark in ('connection reset', 'unexpected eof', 'context canceled',
                                                     'invalid', 'json', 'sse', 'timeout', 'gzip', 'tool', 'tls')
                                   if mark in detail],
            })
            return original_upstream_failure(label, outcome, **kwargs)

        async def observe_recovery_wait(delay, changed):
            reason = next(iter(service.recovery.annotations(service.store.load()).values()), None)
            failure_trace.append({'recovery_reason': reason.reason if reason is not None else None,
                                  'delay_seconds': round(delay)})
            return await original_wait(delay, changed)

        service._upstream_failure = observe_failure
        service.recovery.wait = observe_recovery_wait
    await service.runtime_start()
    gateway = ModelHubTurnGateway(service)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    turns = []
    try:
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=15)) as client:
            for ordinal in (1, 2, 3):
                turn_id = f'ordinary-{ordinal}'
                hop = await router.resolve_hop('menu-alias', process_scope='vibey:ordinary-fixture', turn_id=turn_id)
                base = hop['base_url'].rsplit('/', 1)[0]
                endpoint = urlsplit(base)
                assert endpoint.scheme == 'http' and endpoint.hostname == '127.0.0.1'
                path, body = wire_request(client_protocol, hop['runtime_model'], ordinal)
                count = len(seen)
                note(f'{ordinal}:post')
                async with client.post(base + path, json=body, headers={
                        'Authorization': f'Bearer {hop["token"]}', **hop['request_headers'],
                }) as r:
                    note(f'{ordinal}:headers:{r.status}')
                    mime = r.headers.get('Content-Type', '').split(';', 1)[0]
                    path_origin = r.headers.get(SERVED_HOP_HEADER)
                    response_raw = await r.read()
                    response_text = await r.text()
                    note(f'{ordinal}:body')
                    turns.append({'status': r.status, 'content_type': mime,
                                  'origin': json.loads(path_origin) if path_origin else None,
                                  'body': _parse(response_text, mime), 'requests': seen[count:],
                                  'downstream_body_bytes': body_bytes(response_raw),
                                  'retry_after': list(r.headers.getall('Retry-After', ())),
                                  'retry_after_ms': list(r.headers.getall('Retry-After-Ms', ()))})
                completion = router.settle_turn(turn_id, settled_by=SETTLED_BY_TERMINAL_RESULT,
                                                ts='2026-10-11T09:00:00Z')
                if completion:
                    await completion
                record = service.provenance.get(turn_id) or {}
                note(f'{ordinal}:settled')
                turns[-1]['outcome'] = record.get('outcome')
                turns[-1]['attempts'] = [
                    {k: a[k] for k in ('source_id', 'reason', 'http_status', 'stream_started') if k in a}
                    for a in record.get('failed_attempts', [])
                ]
    finally:
        await gateway.close()
    return turns


def _check(turns, source, upstream_model, client_protocol, expected_text=None):
    first, second, error = turns
    assert [turn['status'] for turn in turns[:2]] == [200, 200]
    assert 400 <= error['status'] < 500
    assert [len(turn['requests']) for turn in turns] == [1, 1, 1], 'missing or duplicate request'
    for turn in turns[:2]:
        assert turn['origin'] == {'source': source.id, 'provider': source.vendor, 'api': source.protocol,
                                  'model': source.models[0].id}
        assert turn['outcome'] == 'served'
    for turn in turns:
        req, = turn['requests']
        assert req['method'] == 'POST'
        assert 'selected' in req['headers']['credential'].values(), 'bound account never reached peer'
        assert 'other' not in req['headers']['credential'].values(), 'unexpected second credential'
        assert req['body'].get('model') == upstream_model or f'/models/{upstream_model}:' in req['path']
    assert TOOL['name'] in list(_walk(first['body']))
    assert ARGS in list(_walk(first['body']))
    if client_protocol != 'google':
        assert CALL in list(_walk(first['body'])), 'peer tool call identity was not returned'
    assert second['content_type'] == 'text/event-stream' and _terminal(client_protocol, second['body'])
    if expected_text is None:
        expected_text = 'Answer: 上海' if client_protocol == 'google' else 'mock response'
    assert expected_text in list(_walk(second['body'])), 'text was dropped'
    sent = list(_walk(second['requests'][0]['body']))
    assert all(part in sent for part in (FIRST, SECOND, SEEN, ARGS, TOOL['name'])), 'history or tool result changed'
    # The gateway may identify the attempted origin on a 4xx, but the turn must not settle as served.
    assert error['origin'] in (None, first['origin']) and error['outcome'] == 'failed_terminal'


def _write_row(route, turns):
    root = Path(os.environ['MATRIX_ROWS'])
    (root / f'{route}.json').write_text(json.dumps({'schema': FIXTURE_VERSION, 'route': route, 'turns': turns},
                                                   ensure_ascii=False, sort_keys=True) + '\n', encoding='utf-8')


def test_api_key_inventory_matches_installed_wheel():
    import core
    import vibe

    prefix = Path(sys.prefix).resolve()
    assert all(Path(module.__file__).resolve().is_relative_to(prefix) for module in (core, vibe))
    catalog = json.loads((Path(vibe.__file__).parent / 'data' / 'api_key_vendors.json').read_bytes())
    assert {(row['id'], row['protocol']) for row in catalog if row['protocol'] != 'search'} == {
        (vendor, protocol) for protocol, vendors in PRESETS.items() for vendor in vendors
    }


@pytest.mark.parametrize(('vendor', 'protocol'), [
    (vendor, protocol) for protocol, vendors in PRESETS.items() for vendor in (*vendors, 'custom')
], ids=[f'{vendor}-{protocol}' for protocol, vendors in PRESETS.items() for vendor in (*vendors, 'custom')])
async def test_api_key_ordinary_turn(tmp_path, monkeypatch, vendor, protocol):
    seen = []
    key = 'sk-synthetic-ordinary-selected'

    async def upstream(request):
        req = {'method': request.method, 'path': request.path, 'query': dict(request.query),
               'headers': _safe_headers(request.headers, key), 'body': await request.json(),
               'peer_body_bytes': body_bytes(await request.read())}
        seen.append(req)
        if len(seen) > 3:
            return web.json_response({'error': 'duplicate fixture call'}, status=409)
        return _response(protocol, MODEL, len(seen), stream=req['body'].get('stream') is True)

    with _isolated_engine_adapter(tmp_path, monkeypatch) as adapter:
        async with _server(upstream) as root:
            model = f'models/{MODEL}' if protocol == 'google' else MODEL
            source = _source('src_wire0000', 'Ordinary fixture', vendor=vendor, protocol=protocol, model_id=model)
            source.base_url = root if protocol == 'google' else root + '/v1'
            source.credential_ref = adapter.state_store.store_api_key(key, vendor=vendor, protocol=protocol,
                                                                       base_url=source.base_url)
            turns = await _exercise(tmp_path, adapter, source, protocol, seen)
    _write_row(f'api-{vendor}-{protocol}', turns)
    _check(turns, source, MODEL, protocol)
