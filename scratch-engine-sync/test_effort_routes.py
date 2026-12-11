"""Exact-engine effort routing, with a peer that only observes the model sent to it."""
import asyncio
import json
import os
import re
from pathlib import Path
from urllib.parse import unquote

import aiohttp
import pytest
from aiohttp import web
from independent_wire import body_bytes

from tests.e2e.test_model_hub_runtime import _isolated_engine_adapter
from tests.test_model_hub_google import _server, _sse

pytestmark = pytest.mark.e2e_model_hub
LEVELS = ('low', 'medium', 'high', 'xhigh')
FAMILY = 'gemini-effort-fixture'
MEMBERS = {tier: f'{FAMILY}-{tier}' for tier in LEVELS}
OTHER = 'gemini-independent-fixture'
MISSING_CANARY = 'gemini-snapshotless-canary'
SOURCE = 'fixture-alpha'
SECOND_SOURCE = 'fixture-bravo'


def cases(phase):
    if phase == 'first':
        return [(MEMBERS['low'], 'high')]
    if phase == 'missing':
        return [(MEMBERS['low'], 'high')]
    rows = [(member, effort) for member in MEMBERS.values() for effort in (*LEVELS, None)]
    if os.environ['REGRESSION_SIDE'] == 'rc' and os.environ.get('EFFORT_FULL_MATRIX') != '1':
        rows.remove((MEMBERS['low'], 'high'))
    return [*rows, (OTHER, 'high')]


def emit(record):
    path = Path(os.environ['EFFORT_RESULTS'])
    with path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(record, sort_keys=True) + '\n')
        f.flush()
        os.fsync(f.fileno())


@pytest.mark.parametrize('phase', ('first', 'matrix', 'missing'))
async def test_effort_routes_exact_binary(phase, tmp_path, monkeypatch):
    side = os.environ['REGRESSION_SIDE']
    missing = phase == 'missing'
    state = 'unavailable' if missing else 'complete'
    account = {f'Bearer ya29.effort-{source}': source for source in (SOURCE, SECOND_SOURCE)}
    private = (MISSING_CANARY if missing else OTHER)
    other_private = 'gemini-other-account-only'
    discovery = []
    events = []
    unknown = []
    accounts = (SOURCE, SECOND_SOURCE)
    registered = {SOURCE: {*MEMBERS.values(), OTHER, private}, SECOND_SOURCE: {*MEMBERS.values(), other_private}}

    async def peer(req):
        owner = account.get(req.headers.get('Authorization'), 'unrecognized')
        operation = req.path.rsplit(':', 1)[-1]
        if operation in {'fetchAvailableModels', 'loadCodeAssist', 'fetchQuotaStatus'}:
            discovery.append({'op': operation, 'source': owner})
            if owner not in accounts:
                return web.json_response({'error': 'unexpected synthetic source'}, status=403)
            if operation != 'fetchAvailableModels':
                return web.json_response({'cloudaicompanionProject': owner})
            options = sorted(registered[owner])
            payload = {'models': {name: {'model': f'fixture_{i}', 'maxOutputTokens': 2048 + i}
                                  for i, name in enumerate(options)},
                       'agentModelSorts': [{'groups': [{'modelIds': options}]}]}
            if not missing:
                payload['groupedModels'] = {FAMILY: {'supportedThinkingLevels': [
                    {'thinkingSuffix': tier} for tier in LEVELS]}}
            return web.json_response(payload)
        if operation not in {'generateContent', 'streamGenerateContent'}:
            unknown.append({'op': 'unexpected', 'source': owner})
            return web.json_response({'error': 'unexpected operation'}, status=418)
        # Read and record the peer-visible IDs before responding. Never substitute
        # an expected model, alter an ID, or adjust an effort based on a test row.
        path_match = re.search(r'/models/([^:]+):', req.path)
        path_model = unquote(path_match.group(1)) if path_match else None
        attempt = {'source': owner, 'op': operation, 'path': req.path, 'path_model': path_model,
                   'body_model': None, 'nested_model': None, 'json_object': False}
        events.append(attempt)
        try:
            raw = await req.read()
            attempt['peer_body_bytes'] = body_bytes(raw)
            body = await req.json()
        except (ValueError, UnicodeError):
            return web.json_response({'error': 'invalid fixture request JSON'}, status=400)
        if not isinstance(body, dict):
            return web.json_response({'error': 'expected a JSON object'}, status=400)
        nested = body.get('request')
        attempt.update(json_object=True, body_model=body.get('model'),
                       nested_model=nested.get('model') if isinstance(nested, dict) else None)
        if owner not in accounts:
            return web.json_response({'error': 'unexpected synthetic source'}, status=403)
        payload = {'response': {'candidates': [{'index': 0, 'content': {'role': 'model', 'parts': [
            {'text': 'neutral effort fixture reply'}]}, 'finishReason': 'STOP'}],
            'usageMetadata': {'promptTokenCount': 3, 'candidatesTokenCount': 3, 'totalTokenCount': 6}}}
        if operation == 'streamGenerateContent':
            return web.Response(body=_sse(payload), content_type='text/event-stream')
        return web.json_response(payload)

    rows = cases(phase)
    stage = 'provisioning'
    try:
        async with _server(peer) as endpoint:
            with _isolated_engine_adapter(tmp_path, monkeypatch) as adapter:
                original = adapter.supervisor._process_factory

                def spawn(args, **kwargs):
                    return original(args, **{**kwargs, 'env': {**kwargs['env'],
                                    'ANTIGRAVITY_MODEL_ENDPOINT_URL': endpoint}})

                adapter.supervisor._process_factory = spawn
                for source in accounts:
                    adapter.state_store.write_oauth_auth_file(f'{source}.json', {
                        'type': 'antigravity', 'email': f'{source}@example.invalid', 'access_token': f'ya29.effort-{source}',
                        'expired': '2099-01-01T00:00:00Z', 'project_id': source, 'prefix': source, 'base_url': endpoint,
                    })
                conn = await asyncio.to_thread(adapter.supervisor.ensure_running)
                stage = 'readiness'
                async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=6)) as client:
                    async def listing(version, source):
                        path = {'v0': '/v0/management/auth-files/models', 'v8': '/v8/management/credentials/models'}[version]
                        async with client.get(conn.base_url + path, params={'name': f'{source}.json'},
                                              headers={'X-Management-Key': conn.management_key}) as result:
                            return result.status, await result.json() if result.status == 200 else {}

                    observed = {}
                    for _ in range(95):
                        observed = {source: {version: await listing(version, source) for version in ('v0', 'v8')}
                                    for source in accounts}
                        expect_metadata = side == 'rc' or os.environ.get('PICKER_BOTH_GROUPED') == '1'
                        if all(
                            all(f'{source}/{m}' in {model['id'] for model in observed[source]['v0'][1].get('models', [])}
                                for m in registered[source])
                            and any(d == {'op': 'fetchAvailableModels', 'source': source} for d in discovery)
                            for source in accounts
                        ):
                            snapshots = [observed[s]['v8'][1].get('model_family_status') for s in accounts]
                            if not expect_metadata or snapshots == [state, state]:
                                break
                        await asyncio.sleep(.10)
                    else:
                        emit({'type': 'readiness-observation', 'side': side, 'phase': phase,
                              'discovery': discovery, 'observed': observed})
                        raise RuntimeError('registration_or_snapshot_not_ready')
                    for source in accounts:
                        old_stat, old = observed[source]['v0']
                        v8_stat, v8 = observed[source]['v8']
                        assert old_stat == 200
                        other = SECOND_SOURCE if source == SOURCE else SOURCE
                        assert not any(m['id'].endswith('/' + p) for m in old['models'] for p in
                                       (registered[other] - registered[source]))
                        if expect_metadata:
                            assert v8_stat == 200 and v8['model_family_status'] == state
                            if missing:
                                assert 'model_families' not in v8 and all(
                                    'family_id' not in row for row in v8['models'])
                            else:
                                family, = [f for f in v8['model_families'] if f['id'] == f'{source}/{FAMILY}']
                                assert sorted((v['level'], v['id']) for v in family['members']) == sorted(
                                    (effort, f'{source}/{model}') for effort, model in MEMBERS.items())
                                family_rows = {row['id']: row for row in v8['models'] if row.get('family_id') == family['id']}
                                assert {row_id: row.get('thinking_level') for row_id, row in family_rows.items()} == {
                                    f'{source}/{model}': effort for effort, model in MEMBERS.items()}
                    assert not events and not unknown
                    emit({'type': 'readiness', 'side': side, 'phase': phase, 'snapshot_fixture': state,
                          'observed': observed, 'discovery': discovery, 'unexpected_count': len(unknown)})
                    stage = 'inference'
                    observed_status = observed[SOURCE]['v8'][1].get('model_family_status')
                    for saved, effort in rows:
                        model_id = f'{SOURCE}/{saved}'
                        # Match the master Chat serializer for a plain streamed Gemini turn.
                        payload = {'model': model_id, 'messages': [{'role': 'user', 'content': 'Neutral fixture prompt'}],
                                   'stream': True, 'stream_options': {'include_usage': True}, 'max_tokens': 64}
                        if effort is not None:
                            payload['reasoning_effort'] = effort
                        wire = json.dumps(payload, separators=(',', ':')).encode()
                        restored = json.loads(wire)
                        assert restored['model'] == model_id and ('reasoning_effort' in restored) == (effort is not None)
                        start, controls, unknown_start = len(events), len(discovery), len(unknown)
                        outcome, status, complete, response_bytes = None, None, False, None
                        try:
                            async with client.post(conn.base_url + '/v1/chat/completions', data=wire,
                                                   headers={'Authorization': f'Bearer {conn.gateway_token}',
                                                            'Content-Type': 'application/json'}) as resp:
                                status = resp.status
                                response_bytes = body_bytes(await resp.read())
                                reply = await resp.text()
                                complete = 'neutral effort fixture reply' in reply and '[DONE]' in reply
                        except (TimeoutError, aiohttp.ClientError) as error:
                            outcome = type(error).__name__
                        attempts = events[start:]
                        expected = MEMBERS[effort] if not missing and saved in MEMBERS.values() and effort else saved
                        models = {v for attempt in attempts for k in ('path_model', 'body_model', 'nested_model')
                                  if isinstance(v := attempt.get(k), str) and v}
                        if not attempts:
                            result = 'no_peer_attempt'
                        elif len(attempts) != 1 or attempts[0]['source'] != SOURCE:
                            result = 'unexpected_attempts_or_source'
                        elif not models:
                            result = 'missing_peer_model'
                        elif models != {expected}:
                            result = 'wrong_model'
                        elif status != 200 or not complete:
                            result = 'reply_failed'
                        else:
                            result = 'as_expected'
                        emit({'type': 'inference', 'side': side, 'phase': phase, 'snapshot_fixture': state,
                              'snapshot_observed': observed_status, 'saved_id': model_id,
                              'serialized_chat': restored,
                              'effort_on_wire': restored.get('reasoning_effort'),
                              'effort_key_present': 'reasoning_effort' in restored, 'expected_egress_id': expected,
                              'source_expected': SOURCE, 'attempts': attempts, 'attempt_count': len(attempts),
                              'extra_attempt_count': max(0, len(attempts) - 1),
                              'other_source_seen': any(a['source'] != SOURCE for a in attempts),
                              'discovery_delta': len(discovery) - controls, 'unexpected_calls': unknown[unknown_start:],
                              'status': status, 'completed': complete, 'downstream_body_bytes': response_bytes,
                              'transport_failure': outcome, 'result': result})
    except Exception as error:
        emit({'type': 'fixture_blocker', 'phase': phase, 'side': side, 'stage': stage,
              'failure_class': type(error).__name__, 'discovery': discovery, 'observed_attempts': len(events),
              'last_listing': locals().get('observed', {}), 'unexpected_calls': unknown})
        raise
