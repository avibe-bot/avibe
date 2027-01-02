"""Default search declaration: the Hub applies its own pin/identity, not a client route."""

import json

import aiohttp
import pytest

from tests import test_native_responses_gateway as gw
from tests.test_vibey_agent import engine  # noqa: F401


@pytest.fixture
def overlay(monkeypatch):
    # Same catalog and default hosted settings as a normal resolution; only configure a synthetic Source.
    model = 'gpt-6-astra'
    source = gw._source
    monkeypatch.setattr(gw, '_source', lambda *a, **kw: source(*a, model_id=model, **kw))
    monkeypatch.setattr(gw, 'MODEL', model)
    # Its own search, pinned to its Source: what a provider gets that keeps what it found (or has nothing else to search).
    monkeypatch.setattr('core.handlers.model_hub.hosted_tools._forgets_its_search', lambda *_a, **_kw: False)


@pytest.mark.asyncio
async def test_exact_pin_reaches_only_its_engine_route(engine, tmp_path, monkeypatch, overlay):
    async with gw.fixture_hub(tmp_path, monkeypatch, mode='consumer', with_alternate=True) as hub:
        tid = 'turn_pinned'
        hop = await gw.launch(hub, gw.claim(engine, 'ses_pinned', tid))
        gw.accept(engine, tid)
        source, other = hub.service.store.config.sources
        headers = {'Authorization': 'Bearer ' + hop['token'], **hop['request_headers'],
                   'x-avibe-responses-grant': hop['native_responses_grant']}
        body = dict(model=gw.MODEL, stream=True, store=False, tools=[{'type': 'web_search'}],
                    input=[{'role': 'user', 'content': [{'type': 'input_text', 'text': 'hello'}]}])
        async with aiohttp.ClientSession() as client:
            async def exchange(pins, b, parent=None):
                async with client.post(hop['base_url'] + '/responses/native', headers=[*headers.items(), *pins],
                                       json={'request': b, 'parent': parent}) as r:
                    return [json.loads(line) for line in (await r.read()).splitlines()][-1]

            exact = [('x-avibe-pin-source', source.id)]
            for pins, request in [([], body), ([('x-avibe-pin-source', other.id)], body), (exact + exact, body),
                                  (exact + [('x-avibe-pin-model', gw.MODEL)], body),
                                  (exact, {**body, 'tools': [{'type': 'unknown_tool'}]}),
                                  (exact, {**body, 'tools': [{'type': 'web_search', 'search_context_size': 'high'}]}),
                                  (exact, {**body, 'tools': [{'type': 'web_search'}, {'type': 'web_search'}]}),
                                  (exact, {**body, 'input': [{'type': 'web_search_call'}]})]:
                assert (await exchange(pins, request))['disposition'] == 'not_sent'
                assert not hub.frames
            result = await exchange(exact, body)
            assert result['disposition'] == 'committed'
            # The same Turn cannot change the declaration/pin contract of an existing parent.
            mismatch = await exchange([], {**body, 'tools': []}, result['parent'])
            gw.assert_http_handback(mismatch)
        assert len(hub.frames) == 1 and hub.frames[0]['tools'] == body['tools']
        # EngineClient.invoke routes ordinary HTTP by the same registered Source prefix, not a provider header.
        record = hub.supervisor.state_store.get_source(source.id)
        assert hub.frames[0]['model'] == f'{record.prefix}/{gw.MODEL}'
        assert hub.sockets[0].request.headers['X-Responses-Prefix'] == record.prefix
        assert 'x-avibe-pin-source' not in hub.sockets[0].request.headers


@pytest.mark.parametrize('evidence', ['call_item', 'gateway_usage_only'])
@pytest.mark.asyncio
async def test_search_output_is_delivered_once_then_one_full_http_then_fresh_seed(engine, tmp_path, monkeypatch, overlay, evidence):
    from dataclasses import replace

    from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
    from core.agent_core.ai.provider import Done, ThreadObservation
    from core.agent_core.cancel import CancelToken
    from core.agent_core.messages import HostedToolBlock, TextBlock, UserMessage
    from core.agent_core.tools.base import ToolSpec
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from modules.agents.vibey.models import selection_from_hop
    from tests.agent_core.ai.test_provider_adapters import _request
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome

    item = {'type': 'web_search_call', 'id': 'ws_fixture', 'status': 'completed',
            'action': {'type': 'search', 'query': 'fixture'}}
    serve = gw.serve
    first = True

    def search_peer(handler, *args, **kwargs):
        async def peer(sock):
            class WithSearch:
                def __getattr__(self, key):
                    return getattr(sock, key)

                def __aiter__(self):
                    return sock.__aiter__()

                async def send(self, raw):
                    nonlocal first
                    packet = json.loads(raw)
                    event = packet.get('event', {})
                    if first and event.get('type') == 'response.completed':
                        first = False
                        if evidence == 'call_item':
                            event['response']['output'].append(item)
                        else:
                            # The gateway sees evidence of use, but there is no item or retained-call flag
                            # for the adapter to infer it from. Only the gateway receipt can require HTTP.
                            event['response']['usage']['server_tool_use'] = {'web_search_requests': 1}
                        raw = json.dumps(packet)
                    await sock.send(raw)
            await handler(WithSearch())
        return serve(peer, *args, **kwargs)

    monkeypatch.setattr(gw, 'serve', search_peer)
    history = ()
    calls = []
    sid = 'ses_search_replay'
    async with gw.fixture_hub(tmp_path, monkeypatch, mode='consumer') as hub:
        async def ordinary(source_id, model_id, request, stream, origin, *, on_admitted=None):
            if on_admitted:
                on_admitted()
            calls.append((source_id, dict(request)))
            return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id), (
                b'data: {"type":"response.completed","response":{"id":"resp_http","status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"ordinary"}]}]}}\n\n',
            ))
        monkeypatch.setattr(hub.service.adapter, 'invoke', ordinary)
        for i in range(4):
            tid = f'turn_search_replay{i}'
            hop = await gw.launch(hub, gw.claim(engine, sid, tid))
            gw.accept(engine, tid)
            history += (UserMessage((TextBlock(f'question {i}'),)),)
            obs = ThreadObservation(sid)
            ep = selection_from_hop(hop).endpoint
            req = replace(_request('openai_responses'), messages=history, endpoint=ep, thread_observation=obs,
                          tools=(ToolSpec('web_search', 'search', {}),))
            adapter = OpenAIResponsesAdapter(gateway=True)
            try:
                result = [ev async for ev in adapter.stream(req, CancelToken())][-1]
            finally:
                await adapter.aclose()
            assert isinstance(result, Done), (i, type(result).__name__)
            assert [a['mode'] for a in obs.attempts] == [['create'], ['direct_full'], ['create'], ['continue']][i]
            if i == 0:
                blocks = [b for b in result.message.content if isinstance(b, HostedToolBlock)]
                if evidence == 'call_item':
                    assert len(blocks) == 1 and list(blocks[0].native.payload) == [item]
                else:
                    assert not blocks and result.message.hosted_summary is None and not result.message.hosted_call_unretained
                assert sid not in hub.gateway._native.pool._entries
            elif i == 1:
                assert obs.attempts[0]['eligibility_refusals'] == ['unreusable_parent']
                assert len(calls) == 1 and calls[0][0] == ep.source_id
                assert [x for x in calls[0][1]['input'] if x.get('type') == 'web_search_call'] == (
                    [item] if evidence == 'call_item' else []
                )
                assert 'previous_response_id' not in calls[0][1]
            history += (result.message,)
            await gw.settle(engine, hub.controller.model_hub_runtime, tid)
        assert len(calls) == 1
        assert [f.get('previous_response_id') for f in hub.frames] == [None, None, 'resp_2']
        # The search goes along once, as it was, and then only what is new.
        searches = [[x for x in f['input'] if x.get('type') == 'web_search_call'] for f in hub.frames]
        assert searches == ([[], [item], []] if evidence == 'call_item' else [[], [], []])


@pytest.mark.parametrize('stage', ['before_write', 'before_commit', 'prior_identity'])
@pytest.mark.asyncio
async def test_search_rechecks_authority_and_preserves_handback_pin(engine, tmp_path, monkeypatch, overlay, stage):
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from tests.test_model_hub_hosted_pinning import _refuse
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome
    from vibe.model_hub_runtime import native_responses_wire as wire

    async with gw.fixture_hub(tmp_path, monkeypatch, mode='consumer', with_alternate=True) as hub, aiohttp.ClientSession() as client:
        source, other = hub.service.store.config.sources
        tid = 'turn_recheck'
        hop = await gw.launch(hub, gw.claim(engine, 'ses_recheck', tid))
        gw.accept(engine, tid)
        negotiate, observe = wire.negotiate, wire.observe
        def withdraw():
            _refuse(hub.service, source, gw.MODEL, 'web_search', 'call', engine=hub.service.adapter.engine_release())
        if stage == 'prior_identity':
            # Same Source and exact declaration, but an earlier call in this Turn already bound another identity.
            assert hub.gateway.correlation.claim_pinned_identity(tid, source.id, 'prior-fixture-identity', False)
        elif stage == 'before_write':
            async def changed(*args):
                ready = await negotiate(*args)
                withdraw()
                return ready
            monkeypatch.setattr(wire, 'negotiate', changed)
        else:
            async def changed(work, event_id, ready, parent, emit, check, **more):
                async def after_receipt():
                    withdraw()
                    await check()
                return await observe(work, event_id, ready, parent, emit, after_receipt, **more)
            monkeypatch.setattr(wire, 'observe', changed)
        headers = {'Authorization': 'Bearer ' + hop['token'], **hop['request_headers'], 'x-avibe-pin-source': source.id}
        body = dict(model=gw.MODEL, stream=True, store=False, tools=[{'type': 'web_search'}],
                    input=[{'role': 'user', 'content': [{'type': 'input_text', 'text': 'hello'}]}])
        async with client.post(hop['base_url'] + '/responses/native', json={'request': body, 'parent': None},
                               headers={**headers, 'x-avibe-responses-grant': hop['native_responses_grant']}) as r:
            last = json.loads((await r.read()).splitlines()[-1])
        assert 'ses_recheck' not in hub.gateway._native.pool._entries
        if stage == 'before_commit':
            assert len(hub.frames) == 1 and last['disposition'] == 'committed' and last['reusable'] is False
            return
        assert not hub.frames
        marker = gw.assert_http_handback(last)
        calls = []
        async def ordinary(source_id, model_id, request, stream, origin, *, on_admitted=None):
            if on_admitted:
                on_admitted()
            calls.append(source_id)
            return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id), ())
        monkeypatch.setattr(hub.service.adapter, 'invoke', ordinary)
        for pin, known in [(None, False), (other.id, False), (source.id, True), (source.id, False)]:
            h = {k: v for k, v in headers.items() if k != 'x-avibe-pin-source'}
            if pin:
                h['x-avibe-pin-source'] = pin
            async with client.post(hop['base_url'] + '/responses', json=body,
                                   headers={**h, 'x-avibe-responses-handback': marker}) as r:
                assert r.status == 409 and ((await r.json())['error']['code'] != 'resend_not_admitted') is known
        assert not calls  # Ordinary pinned admission also saw the refusal. It must not try the alternate.


@pytest.mark.asyncio
async def test_a_source_that_refuses_a_search_here_rests_only_for_chats_with_one(engine, tmp_path, monkeypatch, overlay):
    """A relay may know the road and not this item. Everybody else's chat must not go back to sending the whole."""
    searched = {'type': 'web_search_call', 'id': 'ws_1', 'status': 'completed', 'action': {'type': 'search', 'query': 'q'}}
    asks = {'role': 'user', 'content': [{'type': 'input_text', 'text': 'hello'}]}

    async def peer(sock, event):
        if not any(item.get('type') == 'web_search_call' for item in hub.frames[-1]['input']):
            return False
        await sock.send(json.dumps({'type': 'native.rejected', 'disposition': 'not_begun', 'event_id': event}))
        return True

    async with gw.fixture_hub(tmp_path, monkeypatch, mode=peer) as hub, aiohttp.ClientSession() as client:
        now, source = [1000.0], hub.service.store.config.sources[0]
        monkeypatch.setattr(hub.service.recovery, 'monotonic', lambda: now[0])

        async def ask(n, *items):
            hop = await gw.launch(hub, gw.claim(engine, f'ses_{n}', f'turn_{n}'))
            gw.accept(engine, f'turn_{n}')
            headers = {'Authorization': 'Bearer ' + hop['token'], **hop['request_headers'],
                       'x-avibe-pin-source': source.id, 'x-avibe-responses-grant': hop['native_responses_grant']}
            body = dict(model=gw.MODEL, stream=True, store=False, tools=[{'type': 'web_search'}], input=list(items))
            async with client.post(hop['base_url'] + '/responses/native', json={'request': body, 'parent': None}, headers=headers) as r:
                last = json.loads((await r.read()).splitlines()[-1])
            await gw.settle(engine, hub.controller.model_hub_runtime, f'turn_{n}')
            return last

        gw.assert_http_handback(await ask(0, asks, searched, asks), 'not_begun')
        assert (await ask(1, asks))['disposition'] == 'committed'  # Another chat, in the same minute.
        gw.assert_http_handback(await ask(2, asks, searched, asks))
        assert len(hub.frames) == 2  # Not asked again before its time, and its answer comes over HTTP.
        now[0] += 60
        gw.assert_http_handback(await ask(3, asks, searched, asks), 'not_begun')
        assert list(hub.gateway._native.resting.values()) == [(2, now[0] + 600)]
        # A search that did not finish, or one whose tool is gone, stays on the long way.
        assert (await ask(4, asks, {**searched, 'status': 'in_progress'}, asks))['disposition'] == 'not_sent'
        assert len(hub.frames) == 3
