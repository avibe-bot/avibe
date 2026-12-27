"""Controller-local, serial fold binding. The driver owns the router, not the client."""
import asyncio
import re
from contextlib import aclosing, asynccontextmanager
from datetime import datetime, timezone
from uuid import uuid4

import httpx

from core.agent_core.ai._common import PIN_MODEL_HEADER, PIN_SOURCE_HEADER, endpoint_origin
from core.agent_core.ai.provider import Done
from core.handlers.model_hub.identifiers import usage_ledger_key
from core.handlers.model_hub.turn_gateway import VIBEY_TURN_HEADER
from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
from modules.agents.vibey.context import budgeted
from modules.agents.vibey.models import registry_providers, selection_from_hop


def _require(ok):
    if not ok:
        raise RuntimeError('hub binding refused')


def _totals(ledger, approved):
    # Isolated controller: a call on any other row, or an unreported call, is not a match.
    read = ledger._read_projected()
    _require(not read.degraded)
    fields = ('requests', 'token_reports', 'input_tokens', 'cached_input_tokens', 'output_tokens',
              'cache_write_input_tokens')
    counts = dict.fromkeys(fields, 0)
    counts['other_requests'] = 0
    for item in read.rows:
        if (item['source_id'], item.get('model_id')) == approved:
            for key in fields:
                counts[key] += item[key]
        else:
            counts['other_requests'] += item['requests']
    return counts


def binding(controller, *, model, protocol, effort, row, guard, emit):
    runtime = controller.model_hub_runtime
    gateway = controller.model_hub_turn_gateway
    service = controller.model_hub_service
    _require(gateway is runtime.turn_gateway and runtime.service is gateway.service is service
             and gateway.usage is service.usage and gateway._usage_writer is service.usage_writer)
    _require(all(type(v) is str and v and v.strip() == v for v in (model, protocol, effort, row)))
    approved = usage_ledger_key(row), usage_ledger_key(model)
    _require(all(approved))
    identity = None
    next_fold = 1

    async def drained():
        writer = gateway._usage_writer
        _require(await writer.drain(timeout=gateway._transport_timeout) == 0)
        totals = await asyncio.to_thread(_totals, gateway.usage, approved)
        _require(not gateway._turn_requests and not gateway._turn_completions and not writer.unpersisted)
        return totals

    @asynccontextmanager
    async def route(fold):
        nonlocal identity, next_fold
        _require(type(fold) is int and fold == next_fold)
        next_fold = None  # No overlap, retry of a failed fold, or reuse after an uncertain shutdown.
        before = await drained()
        turn = uuid4().hex
        scope = 'vibey:' + uuid4().hex
        sends = resolutions = streams = terminals = 0
        active = failed = finished = False
        selected = None

        def check(ok):
            nonlocal failed
            failed = failed or not ok
            _require(not failed)

        def selection(launch):
            nonlocal identity
            value = budgeted(selection_from_hop(launch.to_hop_resolution()))
            ep, cap = value.endpoint, value.capabilities
            check(launch.requested_model == model == launch.target_model == ep.model_id
                  and ep.via_hub and ep.protocol == protocol and ep.source_id == row
                  and re.fullmatch('sha256:[0-9a-f]{64}', ep.source_identity or '')
                  and cap.supports_reasoning is not False
                  and (not cap.reasoning_efforts or effort in cap.reasoning_efforts))
            if identity is None:
                identity = ep.source_identity
            check(ep.source_identity == identity)
            return value

        preview = selection(await runtime.describe_vibey_request(model, reasoning_effort=effort))
        origin = endpoint_origin(preview.endpoint)

        async def resolve():
            nonlocal selected, resolutions
            check(active)
            current = selection(await runtime.resolve('vibey', model, reasoning_effort=effort,
                                                      turn_id=turn, process_scope=scope))
            ep = current.endpoint
            prepared = gateway.correlation.prepared_gateway_route(backend='vibey', token=ep.token)
            check(active and prepared is not None and prepared.routing_effort == effort
                  and prepared.source_id == row and prepared.primary_identity == identity
                  and prepared.requested_model_id == prepared.resolved_model_id == model
                  and gateway.correlation.credential_scope('vibey', ep.token) == scope
                  and endpoint_origin(ep) == origin and ep.request_headers.get(VIBEY_TURN_HEADER) == turn)
            selected = current
            resolutions += 1
            return current

        async def before_send(request):
            # Runs for each physical HTTPX request, including internal adapter continuations.
            nonlocal sends, failed
            check(active and selected is not None and streams == terminals + 1)
            ep = selected.endpoint
            headers = request.headers
            expected = httpx.URL(ep.base_url)
            check(request.method == 'POST' and request.url.host == '127.0.0.1'
                  and request.url.scheme == expected.scheme == 'http' and request.url.port == expected.port
                  and request.url.path.startswith(expected.path + '/') and not request.url.userinfo
                  and ep.base_url.startswith(gateway._base_url + '/vibey/')
                  and headers.get(VIBEY_TURN_HEADER) == turn
                  and headers.get('authorization') == 'Bearer ' + ep.token
                  and headers.get(PIN_SOURCE_HEADER, row) == row and headers.get(PIN_MODEL_HEADER, model) == model)
            # Restrict the gateway's own fallback, not just the route we resolved before sending.
            headers[PIN_SOURCE_HEADER] = row
            failed = True
            _require(guard(fold, sends + 1) is True)
            sends += 1
            failed = False

        class Provider:
            def __init__(self, name):
                check(active and name == protocol)
                self.adapter = factory(name)

            async def aclose(self):
                await self.adapter.aclose()

            async def stream(self, request, cancel):
                nonlocal streams, terminals
                check(active and selected is not None and streams == terminals and streams < resolutions
                      and request.endpoint == selected.endpoint and request.reasoning_effort == effort)
                streams += 1
                async with aclosing(self.adapter.stream(request, cancel)) as events:
                    async for event in events:
                        if isinstance(event, Done):
                            message = event.message
                            check(message.origin == origin and message.source_identity == identity
                                  and message.error_message is None and message.error_kind is None
                                  and message.stop_reason in ('stop', 'tool_use'))
                            terminals += 1
                        yield event

        client = httpx.AsyncClient(trust_env=False, timeout=None, follow_redirects=False,
                                   event_hooks={'request': [before_send]})
        try:
            async with client:
                factory = registry_providers(media_loader=None, client=client)
                active = True
                try:
                    yield preview, resolve, Provider
                    finished = True
                finally:
                    active = False
        finally:
            try:
                pending = runtime.settle_turn(turn, settled_by=SETTLED_BY_TERMINAL_RESULT if finished else None,
                                              ts=datetime.now(timezone.utc).isoformat())
                if pending is not None:
                    await pending
                after = await drained()
            finally:
                runtime.retire_process_scope('vibey', scope, terminal_turn_id=turn)
                if selected is not None:
                    _require(gateway.correlation.credential_scope('vibey', selected.endpoint.token) is None)
                    selected = None
        delta = {k: after[k] - v for k, v in before.items()}
        check(client.is_closed and 0 < streams == terminals <= sends and all(n >= 0 for n in delta.values())
              and delta['requests'] == delta['token_reports'] == sends and not delta['other_requests']
              and delta['input_tokens'] > 0 and delta['output_tokens'] > 0)
        emit('hub', dict(fold=fold, sends=sends, resolutions=resolutions, terminals=terminals,
                         drained=True, retired=True, closed=True, **delta))
        next_fold = fold + 1

    return route
