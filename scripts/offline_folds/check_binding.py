"""Offline-only client proof: dummy gateway bookkeeping, stock Vibey route/lane/adapters.
No controller launch, real credentials, networking, tool use or request inspection.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS

import httpx
from core.agent_core.agent.events import CompactionStarted, CompactionFinished
from core.agent_core.ai.provider import ModelRequest, Done
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import Origin, UserMessage, text
from core.handlers.model_hub.stream_wire import ProtocolSSEState
from core.handlers.model_hub.usage import BoundedUsageLedger
from admission import Admission
from binding import Binding, Phase
from bounds import Budget, Clock, T0, Halt
from standin import sse


class Offline:
    def __init__(self, folder):
        self.usage = BoundedUsageLedger(Path(folder) / 'test.json')
        self._usage_writer = NS(ledger=self.usage, unpersisted=0, drain=self.drain)
        self._turn_requests = {}
        self._checkpoint_scopes = {}
        self._turn_completions = {}
        self.checkpoint_lane = None
        self.service = object()
        self.correlation = self.turn_gateway = self
        self.model_hub_service = self.service
        self.model_hub_turn_gateway = self.model_hub_runtime = self
        self.opened = self.closed = self.sent = self.retired = self.completed = 0

    async def drain(self, *, timeout):
        return 0

    session = 'pair'
    window = 100000
    output = 8192
    model = 'test'
    proto = 'openai_responses'
    fault = None
    row = 'src_offline01'
    identity = 'sha256:' + 'a' * 64
    resolutions = previews = 0

    def reply(self):
        return 'answer', 101

    async def transport(self, _):
        self.sent += 1
        wire = ProtocolSSEState(self.proto)
        data = bytearray()
        reply, tokens = self.reply()
        frames = list(sse(self.proto, reply, tokens, self.model))
        if self.proto == 'google':
            # The finish frame can precede billing at our boundary.
            frames.append((None, dict(usageMetadata=frames[0][1].pop('usageMetadata'))))
        for name, item in frames:
            packet = (('event: ' + name + '\n' if name else '') + 'data: ' + json.dumps(item) + '\n\n').encode()
            wire.observe(packet)
            data.extend(packet)
        self.usage.record(source_id='src_offline02' if self.fault == 'ledger' else self.row, model_id=self.model, usage=wire.usage, at=datetime.now(timezone.utc))
        served = dict(provider='custom', api=self.proto, model=self.model, source=self.row)
        if self.fault == 'source':
            served['source'] = 'src_offline02'
        if self.fault == 'origin':
            served['provider'] = 'other'
        headers = {'content-type': 'text/event-stream'}
        if self.fault != 'omitted':
            headers['x-avibe-served-hop'] = json.dumps(served)
        return httpx.Response(200, headers=headers, content=bytes(data))

    async def describe_vibey_request(self, model, *, reasoning_effort):
        assert model == self.model and reasoning_effort is None
        self.previews += 1
        return NS(to_hop_resolution=self.hop)

    async def resolve_hop(self, model, *, process_scope, turn_id):
        assert process_scope == 'vibey:' + self.session and turn_id and model == self.model
        self.resolutions += 1
        selected = self.hop()
        if self.fault == 'row':
            selected['source_id'] = 'src_offline02'
        if self.fault == 'identity':
            selected['source_identity'] = 'sha256:' + 'b' * 64
        if self.fault == 'malformed':
            selected['source_identity'] = 'sha256:' + 'F' * 64
        if self.fault == 'provider':
            selected['provider'] = 'other'
        if self.fault == 'model':
            selected['runtime_model'] = 'other'
        if self.fault == 'protocol':
            selected['protocol'] = 'google'
        if self.fault == 'price':
            selected['capabilities']['context_price_steps'] = [200000]
        if self.fault == 'tools':
            selected['capabilities']['supports_tools'] = False
        if self.fault == 'images':
            selected['capabilities']['supports_images'] = None
        if self.fault == 'input':
            selected['capabilities']['input_limit'] = 99999
        if self.fault == 'output':
            selected['capabilities']['max_output_tokens'] = None
        return selected

    def hop(self):
        model = self.model
        return dict(backend='vibey', requested_model=model, runtime_model=model, protocol=self.proto,
                    provider='custom', source_id=self.row, source_identity=self.identity,
                    base_url='http://offline.invalid/v1', token='unbound', request_headers={}, hosted_tools={},
                    capabilities=dict(context_window=self.window, max_output_tokens=self.output, supports_tools=True, supports_images=True))

    def prepared_gateway_route(self, **kwargs):
        return NS(primary_origin=True, primary_identity=self.identity, source_id=self.row)

    def credential_scope(self, *_):
        return 'vibey:' + self.session

    @asynccontextmanager
    async def checkpoint_endpoint(self, route):
        self.opened += 1
        try:
            yield 'http://offline.invalid', 'unbound', {}
        finally:
            self.closed += 1

    async def settle_turn(self, *_args, **_kwargs):
        await asyncio.sleep(0)
        self.completed += 1

    def retire_process_scope(self, *args, **kwargs):
        self.retired += 1
        assert self.retired == self.completed
