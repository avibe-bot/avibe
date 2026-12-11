"""HTTP-only observations on a verified local binary, never a provider host."""
import asyncio
import json
import os
from pathlib import Path

import aiohttp
from aiohttp import web
from independent_wire import body_bytes
import pytest

from tests.e2e.test_model_hub_runtime import _isolated_engine_adapter
from tests.test_model_hub_google import _server

pytestmark = pytest.mark.e2e_model_hub
V0 = '/v0/management/auth-files/models'
V8 = '/v8/management/credentials/models'
ROOT_NEW = {'model_family_status', 'model_families'}
MODEL_NEW = {'selectable', 'family_id', 'thinking_level', 'tier_roles'}
COMMON = ('gemini-fixture-high', 'gemini-fixture-low')


def note(key, value):
    p = Path(os.environ['REGRESSION_NOTES'])
    old = json.loads(p.read_text()) if p.exists() else {}
    p.write_text(json.dumps({**old, key: value}, sort_keys=True), encoding='utf-8')


async def test_binary_picker_isolated_reads(tmp_path, monkeypatch):
    seen = []
    gate = asyncio.Event()
    entered = asyncio.Event()
    accounts = ('alpha', 'bravo')
    grants = {f'Bearer ya29.fixture-{s}': s for s in accounts}
    ids = {s: (*COMMON, f'gemini-fixture-only-{s}') for s in accounts}

    async def peer(req):
        label = grants.get(req.headers.get('Authorization'), 'unexpected')
        seen.append((req.method, req.path, label))
        if label not in accounts:
            return web.json_response({'error': 'wrong local owner'}, status=403)
        if req.path.endswith(':fetchAvailableModels'):
            entered.set()
            await asyncio.wait_for(gate.wait(), timeout=16)
            base = ids[label]
            selected = base[accounts.index(label)]
            return web.json_response({
                'models': {x: {'model': f'fixture_{i}', 'maxOutputTokens': 512 + i}
                           for i, x in enumerate(base)},
                'groupedModels': {'gemini-fixture': {'supportedThinkingLevels': [
                    {'thinkingSuffix': 'high'}, {'thinkingSuffix': 'low'}]}},
                'agentModelSorts': [{'groups': [{'modelIds': [selected, base[2]]}]}],
            })
        if req.path.endswith((':loadCodeAssist', ':fetchQuotaStatus')):
            return web.json_response({'cloudaicompanionProject': f'fixture-{label}'})
        return web.json_response({'error': 'unexpected operation'}, status=418)

    async with _server(peer) as endpoint:
        with _isolated_engine_adapter(tmp_path, monkeypatch) as adapter:
            orig = adapter.supervisor._process_factory

            def spawn(args, **kwargs):
                return orig(args, **{**kwargs, 'env': {**kwargs['env'], 'ANTIGRAVITY_MODEL_ENDPOINT_URL': endpoint}})

            adapter.supervisor._process_factory = spawn
            names = {}
            prefixes = {}
            for label in accounts:
                name = names[label] = f'fixture-{label}.json'
                ref = adapter.state_store.bind_oauth_credential(f'src_fixture{label}', 'gemini', name)
                bound = adapter.state_store.credential_metadata(ref)
                prefixes[label] = bound['prefix']
                adapter.state_store.write_oauth_auth_file(name, {
                    'type': 'antigravity', 'email': f'{label}@example.invalid', 'access_token': f'ya29.fixture-{label}',
                    'expired': '2099-01-01T00:00:00Z', 'project_id': f'fixture-{label}',
                    'prefix': bound['prefix'], 'base_url': endpoint,
                })
            # Start with the discovery latch closed, then verify publication of per-account private canaries.
            conn = await asyncio.to_thread(adapter.supervisor.ensure_running)
            try:
                async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=4)) as client:
                    raw_listings = {}

                    async def get(path, name):
                        async with client.get(conn.base_url + path, params={'name': name},
                                              headers={'X-Management-Key': conn.management_key}) as resp:
                            if resp.status != 200:
                                return resp.status, None
                            raw_listings[(path, name)] = body_bytes(await resp.read())
                            return resp.status, await resp.json()

                    await asyncio.wait_for(entered.wait(), 8)
                    pre = await get(V8, names['alpha'])
                    gate.set()
                    stable = {}
                    rc = os.environ.get('PICKER_BOTH_GROUPED') == '1' or os.environ['REGRESSION_SIDE'] == 'rc'
                    try:
                        for _ in range(70):
                            stable = {s: await get(V0, names[s]) for s in accounts}
                            if all(status == 200 and any(
                                row['id'].split('/')[-1] == ids[s][2] for row in body['models'])
                                for s, (status, body) in stable.items()):
                                break
                            await asyncio.sleep(.10)
                        else:
                            pytest.fail('private discovery canaries not registered')
                        before = list(seen)
                        v8 = {}
                        for _ in range(2):
                            for s in accounts:
                                assert await get(V0, names[s]) == stable[s]
                                observed = await get(V8, names[s])
                                assert s not in v8 or observed == v8[s]
                                v8[s] = observed
                        await asyncio.sleep(.15)
                        assert seen == before, 'read sample coincided with additional discovery/peer traffic'
                        for s in accounts:
                            other = next(label for label in accounts if label != s)
                            status, legacy = stable[s]
                            assert status == 200
                            literals = [row['id'].split('/')[-1] for row in legacy['models']]
                            assert ids[other][2] not in literals
                            stat, body = v8[s]
                            if not rc:
                                assert stat == 200 and body == legacy
                                continue
                            assert stat == pre[0] == 200
                            assert not any(row.get('selectable') in {'yes', 'no'} for row in pre[1]['models'])
                            projected = {k: v for k, v in body.items() if k not in ROOT_NEW}
                            projected['models'] = [{k: v for k, v in row.items() if k not in MODEL_NEW}
                                                   for row in body['models']]
                            assert projected == legacy
                            expected = {COMMON[0]: 'yes' if s == 'alpha' else 'no',
                                        COMMON[1]: 'yes' if s == 'bravo' else 'no', ids[s][2]: 'yes'}
                            found = {row['id'].split('/')[-1]: row['selectable'] for row in body['models']}
                            assert all(found.get(k) == v for k, v in expected.items())
                            family = next((x for x in body.get('model_families', [])
                                           if x['id'].split('/')[-1] == 'gemini-fixture'), None)
                            assert body['model_family_status'] == 'complete' and family is not None
                            assert [(m['id'].split('/')[-1], m['level']) for m in family['members']] == [
                                (COMMON[0], 'high'), (COMMON[1], 'low')]
                    finally:
                        note('picker', {'before_v8_status': pre[0], 'peer_count': len(seen),
                                        'peer_discovery_by_synthetic_account': {
                                            s: sum(p.endswith(':fetchAvailableModels') and who == s
                                                   for _, p, who in seen) for s in accounts},
                                        'unclassified_peer_attempt_count': sum(who not in accounts for _, _, who in seen),
                                        'v0_statuses': {s: status for s, (status, _) in stable.items()},
                                        'v0_order_without_synthetic_address': {
                                            s: [row['id'].removeprefix(prefixes[s] + '/') for row in body['models']]
                                            for s, (status, body) in stable.items() if status == 200},
                                        'v8_statuses': {s: status for s, (status, _) in locals().get('v8', {}).items()},
                                        'list_body_bytes': {s: {'v0': raw_listings.get((V0, names[s])),
                                                                 'v8': raw_listings.get((V8, names[s]))} for s in accounts}})
            finally:
                gate.set()
