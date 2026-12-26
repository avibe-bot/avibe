"""A speculative failure must leave the same Source available for immediate plain replay."""

from __future__ import annotations

import aiohttp
import pytest

from core.agent_core.ai.anthropic import AnthropicAdapter
from core.agent_core.ai.provider import Done, ThreadObservation
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import TextBlock, UserMessage
from core.agent_core.tools.base import ToolSpec
from modules.agents.vibey.models import selection_from_hop
from tests.agent_core.ai.test_anthropic_prompt_cache import SUCCESS, _request
from tests.agent_core.ai.test_anthropic_message_threads import UNSUPPORTED
from dataclasses import replace
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.test_model_hub_l3 import InvokeHandle, LiveInvokeHandle, _outcome, _source
from tests.test_model_hub_vibey_consumer import _vibey_service


@pytest.mark.parametrize("refusal_form,plain_status", [
    ("http_text", 200), ("stream_message", 200), ("stream_code", 200), ("http_text", 400), ("http_text", 503),
])
async def test_explicit_thread_rejection_round_trips_through_hub(tmp_path, refusal_form, plain_status):
    from types import SimpleNamespace

    from core.agent_core.ai.provider import ProviderError
    from core.anthropic_thread_errors import THREAD_RECOVERY_HEADER, THREAD_UNSUPPORTED
    from core.handlers.model_hub.stream_wire import ProtocolObservation, ProtocolSSEState
    from vibe.model_hub_runtime.client import _reduce_protocol_observation

    primary = _source("src_primary01", "Claude", vendor="anthropic", protocol="anthropic", model_id="claude-test")
    success = SUCCESS.replace('"usage":{"input_tokens":1}', '"id":"msg_parent","usage":{"input_tokens":23000}')
    if refusal_form == "http_text":
        first_status = 400
        observation = ProtocolObservation(outcome="failed_terminal", error_payload=UNSUPPORTED.encode())
    else:
        import json

        first_status = 200
        error = {"type": "invalid_request_error"}
        if refusal_form == "stream_code":
            error.update(code=THREAD_UNSUPPORTED, message="private stream detail")
        else:
            error["message"] = UNSUPPORTED
        tracker = ProtocolSSEState("anthropic")
        tracker.observe(f'event: error\ndata: {json.dumps({"type": "error", "error": error})}\n\n'.encode())
        observation = tracker.terminal_observation()
    refusal = _reduce_protocol_observation(
        observation,
        source=SimpleNamespace(source_id=primary.id, protocol="anthropic"),
        model_id="claude-test", http_status=first_status, stream_started=False,
    )
    assert dict(refusal.thread_error_fields)["error_code"] == THREAD_UNSUPPORTED
    assert THREAD_UNSUPPORTED not in refusal.error_candidates
    assert refusal.upstream_detail is None

    def served():
        return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS), (success.encode(),))

    replacement = (
        served() if plain_status == 200 else InvokeHandle(replace(
            _outcome(RawOutcomeKind.HTTP_ERROR, status=plain_status, code="invalid_request_error"),
            upstream_detail="private replacement detail",
        ))
    )
    svc = _vibey_service(tmp_path, [primary], handles=[served(), InvokeHandle(refusal), replacement])
    gateway = ModelHubTurnGateway(svc)
    router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
    adapter = AnthropicAdapter(gateway=True)
    try:
        first = UserMessage((TextBlock("authorized history " * 4000),))
        hop = await router.resolve_hop("menu-alias", process_scope="vibey:recovery", turn_id="creation")
        req = replace(
            _request(messages=(first,)),
            endpoint=selection_from_hop(hop).endpoint,
            thread_observation=ThreadObservation(f"hub-recovery-{refusal_form}-{plain_status}"),
        )
        events = [e async for e in adapter.stream(req, CancelToken())]
        assert isinstance(events[-1], Done)
        from core.run_settlement import SETTLED_BY_TERMINAL_RESULT

        completion = router.settle_turn("creation", settled_by=SETTLED_BY_TERMINAL_RESULT, ts="2026-12-09T00:00:00Z")
        if completion:
            await completion
        hop = await router.resolve_hop("menu-alias", process_scope="vibey:recovery", turn_id="continuation")
        follow = replace(req, endpoint=selection_from_hop(hop).endpoint,
                         messages=(first, events[-1].message, UserMessage((TextBlock("next"),))))
        events = [e async for e in adapter.stream(follow, CancelToken())]
        create, continuation, plain = svc.adapter.requests
        assert create["thread"]["type"] == "create"
        assert continuation["thread"]["type"] == "continue"
        assert "thread" not in plain and len(plain["messages"]) == 3
        assert THREAD_RECOVERY_HEADER not in plain.headers
        assert isinstance(events[-1], Done if plain_status == 200 else ProviderError)
        if plain_status != 200:
            assert events[-1].pending_input_retry is (plain_status == 400)
            assert events[-1].message.startswith("thread recovery failed:")
            assert "private replacement detail" not in repr(events)
    finally:
        await adapter.aclose()
        await gateway.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('replacement', ['answer', 'continue', 'silent', 'refused', 'write_failed', 'after_byte',
                                         'multiple_pinned_hops', 'pause'])
async def test_silent_thread_gets_at_most_one_plain_send_in_the_turn(tmp_path, monkeypatch, replacement):
    from types import SimpleNamespace
    from core.agent_core.ai import _common
    from core.agent_core.tools.hosted import hosted_tool_spec
    from modules.agents.vibey.tools import HostedTool
    from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
    from tests.agent_core.agent.test_compaction import make_agent, run
    from tests.agent_core.fakes import InMemoryTranscriptStore

    primary = _source('src_primary01', 'Claude', vendor='anthropic', protocol='anthropic', model_id='claude-test')
    prior = int(replacement == 'continue')
    parent = SUCCESS.replace('"usage":{"input_tokens":1}', '"id":"msg_parent","usage":{"input_tokens":23000}')
    handles = [LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS), (parent.encode(),))] if prior else []
    handles.append(InvokeHandle(_outcome(RawOutcomeKind.TIMEOUT)))
    if replacement in ('answer', 'continue', 'write_failed'):
        handles.append(LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS), (SUCCESS.encode(),)))
    elif replacement == 'pause':
        # MH-HOSTED-VIBEY-006: completing a hosted answer is not a retry.
        from tests.agent_core.ai import test_hosted_pause_turn as pause
        paused = pause._response(pause._use(), stop_reason='pause_turn', input_tokens=10, output_tokens=2, searches=1)
        answer = pause._response([{'type': 'content_block_start', 'content_block': pause.RESULT}], pause._text('done'),
                                 stop_reason='end_turn', input_tokens=20, output_tokens=3)
        handles.extend(LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS), (part.encode(),)) for part in (paused, answer))
    elif replacement == 'silent':
        handles.append(InvokeHandle(_outcome(RawOutcomeKind.TIMEOUT)))
    elif replacement == 'refused':
        handles.append(InvokeHandle(_outcome(RawOutcomeKind.HTTP_ERROR, status=400)))
    svc = _vibey_service(tmp_path, [primary], handles=handles)
    now = [100.0]
    monkeypatch.setattr(_common, 'time', SimpleNamespace(monotonic=lambda: now[0], time_ns=_common.time.time_ns))
    invoke = svc.adapter.invoke

    async def engine(source_id, model_id, request, *args, **kwargs):
        if len(svc.adapter.requests) == prior or replacement == 'silent':
            assert request.vibey_stream.patient
            received = replacement == 'after_byte'
            if replacement == 'multiple_pinned_hops':
                request.vibey_stream.hops.append(dict(source_id=source_id, policy='full', limit_ms=600000,
                                                     cut_ms=None, first_byte_ms=0, first_output_ms=None))
            request.vibey_stream.hops.append(dict(source_id=source_id, policy='full', limit_ms=600000,
                                                 cut_ms=None if received else 600000,
                                                 first_byte_ms=1 if received else None, first_output_ms=None))
            now[0] += 601
        return await invoke(source_id, model_id, request, *args, **kwargs)

    monkeypatch.setattr(svc.adapter, 'invoke', engine)
    gateway = ModelHubTurnGateway(svc)
    router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
    adapter = AnthropicAdapter(gateway=True)
    store = InMemoryTranscriptStore()
    if replacement == 'write_failed':
        async def unavailable(*args, **kwargs):
            raise OSError('attempt not committed')
        monkeypatch.setattr(store, 'append_audit', unavailable)
    try:
        if prior:
            hop = await router.resolve_hop('menu-alias', process_scope='vibey:silent', turn_id='parent')
            initial = make_agent(adapter, store=store, selection=selection_from_hop(hop))
            assert (await run(initial, 'history ' * 8000, row='parent'))[-1].cause is None
            completion = router.settle_turn('parent', settled_by=SETTLED_BY_TERMINAL_RESULT, ts='2026-12-09T00:00:00Z')
            if completion:
                await completion
        hop = await router.resolve_hop('menu-alias', process_scope='vibey:silent', turn_id='input')
        selection = selection_from_hop(hop)
        tools = (HostedTool(hosted_tool_spec('web_search'), lambda: selection.endpoint),) if replacement == 'pause' else ()
        agent = make_agent(adapter, store=store, selection=selection, tools=tools)
        events = await run(agent)
        sends = svc.adapter.requests[prior:]
        assert sends[0]['thread']['type'] == ('continue' if prior else 'create')
        assert len(sends) == {'after_byte': 1, 'multiple_pinned_hops': 1, 'pause': 3}.get(replacement, 2)
        assert {event.turn_id for event in events} == {'input'}
        if len(sends) >= 2:
            assert 'thread' not in sends[1] and len(sends[1]['messages']) == (3 if prior else 1)
            assert sends[1].plain_thread_recovery
        if len(sends) >= 2 and replacement != 'write_failed':
            audit = store.attempts[0][2]
            assert audit['error'] == 'thread_first_byte_cut'
            assert 'usage' not in audit and audit['cache']['thread_attempts'][0]['body_bytes'] > 0
        responses = [r for r in store.rows['session'] if r.kind == 'response'][prior:]
        if replacement == 'pause':
            assert 'thread' not in sends[2] and not sends[2].plain_thread_recovery
            assert [m['role'] for m in sends[2]['messages']] == ['user', 'assistant']
            assert sends[2]['messages'][-1]['content'][0]['id'] == 'srvtoolu_1'
            assert len(responses) == 1 and events[-1].cause is None
            assert [b.text for b in responses[0].message.content if isinstance(b, TextBlock)] == ['done']
        elif replacement in ('answer', 'continue', 'write_failed'):
            assert len(responses) == 1 and events[-1].cause is None
            assert responses[0].message.usage.input_tokens == 1
            [full] = responses[0].payload['cache']['thread_attempts']
            assert full['mode'] == 'full' and full['body_bytes'] > 0 and full['ordinary_baseline_bytes'] == 0
            assert len(store.attempts) == (0 if replacement == 'write_failed' else 1)
        else:
            assert not responses
            cause = events[-1].cause
            assert not (cause.retryable or cause.continuable or cause.pending_input_retry)
            if replacement == 'silent':
                assert cause.kind == 'stalled'
            elif replacement in ('after_byte', 'multiple_pinned_hops'):
                assert cause.kind == 'server'
    finally:
        await adapter.aclose()
        await gateway.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['answer', 'two_resets', 'both_silent', 'stop', 'in_flight', 'completed_search',
                                  'removed', 'hint_failed', 'reset_then_silence'])
async def test_thread_recovers_on_the_next_source_in_the_same_turn(tmp_path, monkeypatch, case):
    """MH-RUNTIME-013: only a full silence changes the order of the final send."""
    import asyncio
    from types import SimpleNamespace
    from core.agent_core.ai import _common
    from core.agent_core.messages import ToolCallBlock, ToolResultMessage
    from modules.agents.vibey.tools import HostedTool
    from tests.agent_core.agent.test_compaction import make_agent, run
    from tests.agent_core.ai.test_hosted_replay import _searched, WEB
    from tests.agent_core.fakes import InMemoryTranscriptStore, user
    from tests.test_model_hub_l3 import BlockingLiveInvokeHandle
    from tests.test_model_hub_retry_policy import Clock

    primary, backup = [_source(sid, sid, vendor='anthropic', protocol='anthropic', model_id='claude-test')
                       for sid in ('src_primary01', 'src_backup001')]
    early = case in ('two_resets', 'reset_then_silence')
    failures = 2 if case == 'two_resets' else 1
    failure = RawOutcomeKind.NETWORK_ERROR if early else RawOutcomeKind.TIMEOUT
    target = primary if case in ('in_flight', 'removed', 'hint_failed', 'two_resets') else backup
    success = _outcome(RawOutcomeKind.SUCCESS, source_id=target.id)
    final = LiveInvokeHandle(success, (SUCCESS.encode(),))
    if case in ('both_silent', 'reset_then_silence'):
        final = InvokeHandle(_outcome(RawOutcomeKind.TIMEOUT, source_id=primary.id if early else backup.id))
    if case == 'stop':
        final = BlockingLiveInvokeHandle(success)
    svc = _vibey_service(tmp_path, [primary, backup], handles=[
        *(InvokeHandle(_outcome(failure)) for _ in range(failures)), final,
    ])
    clock = Clock()
    svc.now, svc.recovery = clock.now, clock.policy()
    monkeypatch.setattr(_common, 'time', SimpleNamespace(monotonic=lambda: 100 + clock.elapsed, time_ns=_common.time.time_ns))
    invoke = svc.adapter.invoke

    async def engine(source_id, model_id, request, *args, **kwargs):
        assert request.vibey_stream.patient == (case != 'two_resets' or len(svc.adapter.requests) < failures)
        if len(svc.adapter.requests) < failures or case in ('both_silent', 'reset_then_silence'):
            reset = early and len(svc.adapter.requests) < failures
            request.vibey_stream.hops.append(dict(source_id=source_id, policy='full', limit_ms=600000,
                                                 cut_ms=None if reset else 600000, first_byte_ms=None, first_output_ms=None))
            clock.advance(3 if reset else 600)
            if case == 'hint_failed':
                load = svc.store.load

                def fail_once():
                    monkeypatch.setattr(svc.store, 'load', load)
                    raise OSError('config read unavailable')

                monkeypatch.setattr(svc.store, 'load', fail_once)
            if case == 'removed':
                routes = svc.store.config.agents['vibey'].routes
                routes['menu-alias'] = replace(routes['menu-alias'], hops=routes['menu-alias'].hops[:1])
        return await invoke(source_id, model_id, request, *args, **kwargs)

    monkeypatch.setattr(svc.adapter, 'invoke', engine)
    gateway = ModelHubTurnGateway(svc)
    router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
    adapter = AnthropicAdapter(gateway=True)
    store = InMemoryTranscriptStore()
    try:
        hop = await router.resolve_hop('menu-alias', process_scope='vibey:chain', turn_id='input')
        selection = selection_from_hop(hop)
        ep = selection.endpoint
        tools = (HostedTool(WEB, lambda: ep),)
        agent = make_agent(adapter, store=store, selection=selection, tools=tools)
        if case in ('in_flight', 'completed_search'):
            live = case == 'in_flight'
            history = replace(_searched('anthropic', served_by=primary.id, identity=ep.source_identity,
                                        stop_reason='tool_use' if live else 'stop',
                                        extra=(ToolCallBlock('call', 'read', {}),) if live else ()),
                              origin=_common.endpoint_origin(ep))
            if live:
                # The same Turn must already own the identity which issued the native call.
                assert gateway.correlation.claim_pinned_identity('input', primary.id, ep.source_identity, False)
                result = ToolResultMessage('call', 'read', (TextBlock('read result'),))
                request = _request(messages=(user('search'), history, result))
                request = replace(request, endpoint=ep, tools=(WEB,), thread_observation=ThreadObservation('live'))
                events = [event async for event in adapter.stream(request, CancelToken())]
                assert isinstance(events[-1], Done), events[-1]
            else:
                await store.consume_input('session', 'old', user('search'))
                await store.append_response('session', history, final=True)
        if case == 'stop':
            task = asyncio.create_task(run(agent))
            try:
                await asyncio.wait_for(final.started.wait(), 5)
            finally:
                agent.abort('stop')
                events = await asyncio.wait_for(task, 5)
            assert events[-1].reason == 'aborted'
        elif case != 'in_flight':
            events = await run(agent)
        sends = svc.adapter.requests
        if case == 'reset_then_silence':
            # The recovery create has already spent the extra wait. Never grant a third deadline.
            assert [s['thread']['type'] for s in sends] == ['create', 'create']
            assert [item[0] for item in svc.adapter.invocations] == [primary.id, primary.id]
            assert events[-1].cause.kind == 'stalled' and not events[-1].cause.retryable
            assert clock.elapsed == 603 and not clock.delays
            return
        assert [s.get('thread', {}).get('type') for s in sends] == ['create'] * failures + [None]
        assert [item[0] for item in svc.adapter.invocations] == [primary.id] * failures + [target.id]
        assert svc.store.config.sources[0].state.status == 'standby'
        assert not clock.delays
        if case == 'two_resets':
            assert sends[-1].pinned_hop is None and not sends[-1].plain_thread_recovery
            assert events[-1].cause is None and clock.elapsed == 6
            return
        assert sends[-1].plain_thread_recovery
        if case in ('in_flight', 'removed', 'hint_failed'):
            assert sends[-1].pinned_hop == (primary.id, ep.model_id)
            assert sends[0]['messages'] == sends[-1]['messages']
            if case == 'in_flight':
                assert 'opaque' in str(sends[-1]['messages'])
            else:
                assert events[-1].cause is None
            return
        assert sends[-1].pinned_hop is None and 'type' not in sends[-1]['tools'][0]
        assert 'x-avibe-plain-thread-recovery' not in sends[-1].headers
        assert 'message-threads' not in sends[-1].headers.get('anthropic-beta', '')
        if case == 'completed_search':
            assert 'opaque' in str(sends[0]['messages']) and 'opaque' not in str(sends[-1]['messages'])
            assert 'avibe release' in str(sends[-1]['messages'])
        assert {event.turn_id for event in events} == {'input'}
        if case == 'both_silent':
            assert events[-1].cause.kind == 'stalled' and not events[-1].cause.retryable
        elif case != 'stop':
            assert events[-1].cause is None
        records = [a[2]['cache'] for a in store.attempts]
        records += [r.payload['cache'] for r in store.rows['session'] if r.kind == 'response' and 'cache' in r.payload]
        uploads = [item for record in records for item in record['thread_attempts']]
        if case == 'stop':
            # Stop keeps the discarded upload, not a receipt for an unfinished POST.
            assert [item['mode'] for item in uploads] == ['create'] and uploads[0]['body_bytes'] > 0
            assert not any(row.kind == 'response' for row in store.rows['session'])
            return
        assert [item['mode'] for item in uploads] == ['create'] * failures + ['full']
        assert all(item['body_bytes'] > 0 for item in uploads) and not uploads[-1]['ordinary_baseline_bytes']
    finally:
        await adapter.aclose()
        await gateway.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('two', [False, True], ids=['one_source', 'two_sources'])
@pytest.mark.parametrize('primary, backup, single, pair', [
    # Failure until the given second, then success. Expected: cause, elapsed seconds, Sources tried.
    ('silent', 429, ('stalled', 1200, 'PP'), ('stalled', 1200, 'PBP')),
    ('silent', 'silent', ('stalled', 1200, 'PP'), ('stalled', 1200, 'PB')),
    ('silent', 'ok', ('stalled', 1200, 'PP'), (None, 600, 'PB')),
    (('silent', 600), 400, (None, 600, 'PP'), ('thread_recovery_failed', 600, 'PB')),
    (('silent', 600), 401, (None, 600, 'PP'), (None, 600, 'PBP')),
    (('silent', 600), 429, (None, 600, 'PP'), (None, 600, 'PBP')),
    (('silent', 600), ('reset', 603), (None, 600, 'PP'), (None, 603, 'PBP')),
    (('silent', 600, 400), 429, ('thread_recovery_failed', 600, 'PP'), ('thread_recovery_failed', 600, 'PBP')),
    (('silent', 600, 'reset'), 429, ('thread_recovery_failed', 603, 'PP'), ('thread_recovery_failed', 603, 'PBP')),
    (('reset', 6), 429, (None, 6, 'PPP'), (None, 6, 'PPP')),
    (('reset', 6), 529, (None, 6, 'PPP'), (None, 6, 'PPP')),
    ('reset', 'ok', ('network', 121, 'P' * 10), (None, 9, 'PPPB')),
    (('reset', 20), ('reset', 20), (None, 22, 'P' * 6), (None, 21, 'PP' + 'PB' * 3)),
    (('reset', 120), ('reset', 120), ('network', 121, 'P' * 10), (None, 121, 'PP' + 'PB' * 7 + 'P')),
])
async def test_thread_outages_by_elapsed_time(tmp_path, monkeypatch, two, primary, backup, single, pair):
    """MH-RUNTIME-013: preserve short outage recovery and recognize only a final full cut after fallback."""
    import asyncio
    from types import SimpleNamespace
    from core.agent_core.ai import _common
    from tests.agent_core.agent.test_compaction import make_agent, run
    from tests.agent_core.fakes import InMemoryTranscriptStore
    from tests.test_model_hub_retry_policy import Clock

    sources = [_source(sid, sid, vendor='anthropic', protocol='anthropic', model_id='claude-test')
               for sid in ('src_primary01', 'src_backup001')]
    svc = _vibey_service(tmp_path, sources if two else sources[:1], handles=[])
    clock = Clock()
    svc.now, svc.recovery = clock.now, clock.policy()
    monkeypatch.setattr(_common, 'time', SimpleNamespace(monotonic=lambda: 100 + clock.elapsed, time_ns=_common.time.time_ns))
    invoke = svc.adapter.invoke
    route = []

    async def engine(source_id, model_id, request, *args, **kwargs):
        first = source_id == sources[0].id
        route.append('P' if first else 'B')
        result = primary if first else backup
        if isinstance(result, tuple):
            failure, until, *after = result
            result = failure if clock.elapsed < until else (after[0] if after else 'ok')
        # Like the engine, record every attempt, not just the ones that reached their deadline.
        wait = request.vibey_stream
        wait.hops.append(dict(source_id=source_id, policy='full' if wait.patient else 'short',
                              limit_ms=600000 if wait.patient else 300000, cut_ms=600000 if result == 'silent' else None,
                              first_byte_ms=None if result in ('silent', 'reset') else 0,
                              first_output_ms=0 if result == 'ok' else None))
        if result == 'ok':
            handle = LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, source_id=source_id), (SUCCESS.encode(),))
        elif result in ('silent', 'reset'):
            clock.advance(600 if result == 'silent' else 3)
            kind = RawOutcomeKind.TIMEOUT if result == 'silent' else RawOutcomeKind.NETWORK_ERROR
            handle = InvokeHandle(_outcome(kind, source_id=source_id))
        else:
            handle = InvokeHandle(_outcome(RawOutcomeKind.HTTP_ERROR, status=result, source_id=source_id))
        svc.adapter.live_handles.appendleft(handle)
        return await invoke(source_id, model_id, request, *args, **kwargs)

    monkeypatch.setattr(svc.adapter, 'invoke', engine)
    gateway = ModelHubTurnGateway(svc)
    router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
    adapter = AnthropicAdapter(gateway=True)
    try:
        hop = await router.resolve_hop('menu-alias', process_scope='vibey:chain', turn_id='input')
        agent = make_agent(adapter, store=InMemoryTranscriptStore(), selection=selection_from_hop(hop))
        events = await asyncio.wait_for(run(agent), 20)
        cause = events[-1].cause
        assert (cause.kind if cause else None, clock.elapsed, ''.join(route)) == (pair if two else single)
        if cause is None:
            assert events[-1].reason == 'completed'
        else:
            assert not cause.retryable
    finally:
        await adapter.aclose()
        await gateway.close()


@pytest.mark.asyncio
async def test_pinned_thread_rejection_keeps_provider_code_through_real_hub(tmp_path):
    import json
    from core.agent_core.ai.message_threads import record_http_error
    from core.handlers.model_hub.stream_wire import ProtocolObservation
    from vibe.model_hub_runtime.client import _reduce_protocol_observation

    primary = _source("src_primary01", "Claude", vendor="anthropic", protocol="anthropic", model_id="claude-test")
    envelope = {
        "error": {
            "type": "invalid_request_error",
            "message": "private fixture",
            "details": {"error_code": "thread_fingerprint_mismatch"},
        }
    }
    from types import SimpleNamespace

    outcome = _reduce_protocol_observation(
        ProtocolObservation(
            outcome="failed_terminal", error_payload=json.dumps(envelope).encode(), error_envelope_paths=(("error",),)
        ),
        source=SimpleNamespace(source_id=primary.id, protocol="anthropic"),
        model_id="claude-test",
        http_status=400,
        stream_started=False,
    )
    svc = _vibey_service(tmp_path, [primary], handles=[InvokeHandle(outcome)])
    gateway = ModelHubTurnGateway(svc)
    router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
    try:
        hop = await router.resolve_hop("menu-alias", process_scope="vibey:thread", turn_id="turn-rejection")
        body = {
            "model": hop["runtime_model"],
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 8,
            "thread": {"type": "continue", "previous_message_id": "msg_fixture"},
        }
        headers = {
            "x-api-key": hop["token"],
            **hop["request_headers"],
            "x-avibe-pin-source": primary.id,
            "anthropic-beta": "message-threads-2026-08-12",
            "x-avibe-thread-declarations": "[]",
        }
        async with (
            aiohttp.ClientSession() as client,
            client.post(hop["base_url"] + "/messages", json=body, headers=headers) as response,
        ):
            assert response.status == 400
            receipt = {}
            record_http_error(receipt, response.status, await response.text(), hub=True)
        assert receipt == {"error_type": "invalid_request_error", "error_code": "thread_fingerprint_mismatch"}
    finally:
        await gateway.close()


@pytest.mark.asyncio
async def test_pinned_thread_failure_does_not_cool_the_replay_source(tmp_path):
    primary = _source("src_primary01", "Claude", vendor="anthropic", protocol="anthropic", model_id="claude-test")
    svc = _vibey_service(
        tmp_path,
        [primary],
        handles=[
            InvokeHandle(_outcome(RawOutcomeKind.HTTP_ERROR, status=429, code="rate_limit_error")),
            LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, source_id=primary.id), (b"{}",)),
        ],
    )
    gateway = ModelHubTurnGateway(svc)
    router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
    try:
        hop = await router.resolve_hop("menu-alias", process_scope="vibey:thread", turn_id="turn-thread")
        body = {"model": hop["runtime_model"], "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}
        headers = {"x-api-key": hop["token"], **hop["request_headers"]}
        async with aiohttp.ClientSession() as client:
            async with client.post(
                hop["base_url"] + "/messages",
                json={**body, "thread": {"type": "create"}},
                headers={**headers, "x-avibe-pin-source": primary.id, "anthropic-beta": "message-threads-2026-08-12"},
            ) as r:
                assert r.status == 409
            assert svc.store.config.sources[0].state.status == "standby"
            async with client.post(hop["base_url"] + "/messages", json=body, headers=headers) as r:
                assert r.status == 200
        assert [hop[0] for hop in svc.adapter.invocations] == [primary.id, primary.id]
    finally:
        await gateway.close()


@pytest.mark.asyncio
async def test_omitted_hosted_declaration_uses_normal_admission_and_stays_local(tmp_path):
    from tests.test_model_hub_hosted_pinning import _refuse

    primary = _source("src_primary01", "Claude", vendor="anthropic", protocol="anthropic", model_id="claude-test")
    svc = _vibey_service(tmp_path, [primary], handles=[LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS), (b"{}",))])
    gateway = ModelHubTurnGateway(svc)
    router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
    try:
        hop = await router.resolve_hop("menu-alias", process_scope="vibey:tools", turn_id="turn-tools")
        headers = {"x-api-key": hop["token"], **hop["request_headers"], "x-avibe-pin-source": primary.id}
        body = {"model": hop["runtime_model"], "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}
        delta = {**body, "thread": {"type": "continue", "previous_message_id": "msg_test"}}
        declaration = {"name": "web_search", "type": "web_search_20250305"}
        local = {"x-avibe-thread-declarations": '[["web_search","web_search_20250305"]]'}
        async with aiohttp.ClientSession() as client:

            async def send(body, extra):
                async with client.post(
                    hop["base_url"] + "/messages", json=body, headers={**headers, **extra}
                ) as response:
                    return response.status

            assert await send(delta, local) == 200
            forwarded = svc.adapter.requests[0]
            assert "tools" not in forwarded and not (forwarded.headers.keys() & local.keys())
            _refuse(svc, primary, "claude-test", "web_search", "call")
            assert await send({**body, "tools": [declaration]}, {}) == 409
            assert await send(delta, local) == 409
            assert len(svc.adapter.invocations) == 1
    finally:
        await gateway.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", ["claude-test", "claude-模型"])
async def test_two_vibey_turns_use_same_parent_through_real_hub(tmp_path, model_id):
    primary = _source("src_primary01", "Claude", vendor="anthropic", protocol="anthropic", model_id=model_id)
    stream = SUCCESS.replace(
        '"usage":{"input_tokens":1}', '"id":"msg_wire","usage":{"input_tokens":3,"cache_read_input_tokens":23000}'
    )
    svc = _vibey_service(
        tmp_path,
        [primary],
        handles=[LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS), (stream.encode(),)) for _ in range(2)],
    )
    gateway = ModelHubTurnGateway(svc)
    router = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
    adapter = AnthropicAdapter(gateway=True)
    try:
        messages = (UserMessage((TextBlock("old " * 20000),)),)
        for i in range(2):
            hop = await router.resolve_hop("menu-alias", process_scope="vibey:closed-loop", turn_id=f"turn-{i}")
            ep = selection_from_hop(hop).endpoint
            req = replace(
                _request(messages=messages),
                endpoint=ep,
                thread_observation=ThreadObservation("closed-loop"),
                tools=(ToolSpec("web_search", "Search", {"type": "object"}),),
            )
            if i == 1:
                from core.agent_core.ai.preview import preview_wire_request

                inert = await router.describe_vibey_request("menu-alias")
                preview_ep = selection_from_hop(inert.to_hop_resolution()).endpoint
                assert preview_ep.base_url != ep.base_url
                preview = await preview_wire_request(
                    replace(req, endpoint=preview_ep), gateway=True, session_id="closed-loop"
                )
                assert preview.wire.body["thread"] == {"type": "continue", "previous_message_id": "msg_wire"}
                assert len(svc.adapter.requests) == 1
            events = [e async for e in adapter.stream(req, CancelToken())]
            assert isinstance(events[-1], Done), (
                i,
                ep.model_id,
                ep.source_id,
                req.thread_observation.attempts,
                len(svc.adapter.requests),
                events[-1],
            )
            messages = (*messages, events[-1].message, UserMessage((TextBlock("next"),)))
            from core.run_settlement import SETTLED_BY_TERMINAL_RESULT

            completion = router.settle_turn(
                f"turn-{i}", settled_by=SETTLED_BY_TERMINAL_RESULT, ts="2026-10-02T08:00:00Z"
            )
            if completion:
                await completion
        create, cont = svc.adapter.requests
        assert create["thread"]["type"] == "create" and create["tools"][0]["type"] == "web_search_20250305"
        assert cont["thread"] == {"type": "continue", "previous_message_id": "msg_wire"} and len(cont["messages"]) == 1
        assert "tools" not in cont and cont.thread_calls == {("web_search", "web_search_20250305")}
        assert "x-avibe-thread-declarations" not in cont.headers
    finally:
        await adapter.aclose()
        await gateway.close()
