"""Private controller-side trial binding. Not a fixture import or an entry point.

The factory registered on the real gateway is immutable for this process. Its
private provider never sees a script. The foreground consumes a prepared script
only during normal conversation. Selection uses typed product events, not text.
"""
import asyncio
import re
from contextlib import aclosing, asynccontextmanager
from datetime import datetime, timezone

from core.agent_core.agent.events import CompactionFailed, CompactionFinished, CompactionStarted
from core.agent_core.ai._common import endpoint_origin
from core.agent_core.ai.provider import Done, ModelEndpoint, ModelRequest
from core.agent_core.harness.context import budget, output_tokens, sent_tokens
from core.agent_core.messages import AssistantMessage, Usage
from modules.agents.vibey.agent import _NO_OUTPUT_CAP
from modules.agents.vibey.context import budgeted
from modules.agents.vibey.models import HubModelRouter, checkpoint_lane, registry_providers, selection_from_hop

from admission import Admission
from bounds import Halt
from receipts import source_ok


def canonical(value):
    return type(value) is str and re.fullmatch('sha256:[0-9a-f]{64}', value) is not None


class _Pin:
    """In-memory comparison inside the controller. No launch, endpoint or selection retained."""
    def __init__(self, model, protocol, threshold, sample, approved):
        if not source_ok(approved):
            raise Halt('missing approved row')
        self.row = approved
        self.model, self.protocol, self.threshold = model, protocol, threshold
        self.sample = sample  # only invented messages and sizes of invented images
        self.origin = self._identity = self._limits = None
        self.checked = self.matched = 0

    def check(self, selected, *, preview=False):
        if (selected.endpoint.via_hub is not True or not canonical(selected.endpoint.source_identity)
                or not source_ok(selected.endpoint.source_id) or selected.endpoint.source_id != self.row):
            raise Halt('unbound route')
        # selection_from_hop requires a nonempty provider; no URL-based fallback.
        origin = endpoint_origin(selected.endpoint)
        if origin.model != self.model or origin.api != self.protocol or not origin.provider:
            raise Halt('wrong route')
        raw_output = selected.capabilities.max_output_tokens
        selected = budgeted(selected)
        cap = selected.capabilities
        transcript, sizes = self.sample
        if (not cap.context_window or cap.supports_tools is not True or (sizes and cap.supports_images is not True)
                or (cap.input_limit is not None and cap.input_limit <= 0)):
            raise Halt('missing capability')
        # The same inert input on both sides. Never copy a live endpoint into a probe.
        output = output_tokens(cap, _NO_OUTPUT_CAP)
        probe = ModelRequest(ModelEndpoint(origin.api, 'http://budget.invalid', origin.model, '', provider=origin.provider),
                             '', transcript, (), output, reasoning_effort='high', supports_images=cap.supports_images is True)
        plan = budget(probe, cap, transcript=transcript, image_sizes=sizes)
        if (output <= 0 or plan.threshold != self.threshold or plan.image_count != len(sizes)
                or plan.image_bytes != sum(sizes.values())):
            raise Halt('budget mismatch')
        limits = (raw_output, cap.context_window, cap.input_limit, cap.max_output_tokens, cap.supports_tools,
                  cap.supports_images, cap.supports_reasoning, cap.reasoning_efforts, cap.context_price_steps, plan)
        if preview and self.origin is None:
            self.origin, self._identity, self._limits = origin, selected.endpoint.source_identity, limits
        elif (origin != self.origin or selected.endpoint.source_identity != self._identity or limits != self._limits):
            raise Halt('selection changed')
        if not preview:
            self.checked += 1
            return selected

    def terminal(self, message):
        if (not self.checked or message.origin != self.origin or not canonical(message.source_identity)
                or message.source_identity != self._identity or message.stop_reason not in ('stop', 'tool_use')
                or message.error_kind is not None or message.error_message is not None):
            raise Halt('terminal not attributable or incomplete')
        self.matched += 1


class Phase:
    def __init__(self, origin, extra, ratio, early):
        self.origin, self.extra, self.ratio, self.early = origin, extra, ratio, early
        self.script = []
        self.folding = self.final = self.answered = False
        self.last = self.first_fold_size = None
        self.published = 0
        self.steps = [0, 0]
        self.finished = [False, False]

    def observe(self, event):
        if isinstance(event, CompactionFailed):
            raise Halt('fold failed')
        if isinstance(event, CompactionStarted):
            if self.final or self.folding or self.early or self.published >= 2 or event.reason != 'threshold':
                raise Halt('unexpected foreground fold')
            self.folding = True
        if isinstance(event, CompactionFinished):
            if (self.final or self.published >= 2 or not self.folding or self.early
                    or event.mode != 'normal' or event.reason != 'threshold'):
                raise Halt('unexpected publication')
            self.folding = False
            self.published += 1

    def committed(self, count):
        # Completed private work publishes silently. Count actual compaction rows,
        # not events, after each Turn. A private start is never a publication.
        if self.folding or not self.published <= count <= 2 or (not self.early and self.published != count):
            raise Halt('publication mismatch')
        self.published = count


class _Bound:
    def __init__(self, owner, adapter, private):
        self.owner, self.adapter, self.private = owner, adapter, private

    async def aclose(self):
        await self.adapter.aclose()

    async def stream(self, request, cancel):
        owner = self.owner
        gate = owner.gate
        state = owner.phase
        try:
            # The sole consumer drains typed events without awaiting any other work.
            # CompactionStarted is enqueued before a foreground side turn. Yield
            # to the consumer before selecting; private providers are distinct.
            await asyncio.sleep(0)
            gate.check()
            if owner.pin is None or owner.pin.origin != state.origin or not owner.pin.checked:
                raise Halt('no checked route')
            size = sent_tokens(request, extra=state.extra)
            if self.private:
                if not state.early or state.final or state.published >= 2:
                    raise Halt('unexpected private work')
                kind = 'private'
            elif state.folding:
                if state.early or state.final:
                    raise Halt('ambiguous fold')
                kind = 'ordinary'
            else:
                if state.final:
                    if state.published != 2 or state.answered or state.script:
                        raise Halt('unmatched question')
                    state.answered = True
                    kind = 'answer'
                else:
                    if not state.script:
                        raise Halt('unexpected conversation step')
                    content, stop = state.script.pop(0)
                    state.last = round(size * state.ratio)
                    reply = Done(AssistantMessage(content, state.origin, stop,
                                                   usage=Usage(input_tokens=state.last, output_tokens=40)))
                    kind = 'script'
            if kind in ('ordinary', 'private'):
                if state.first_fold_size is None:
                    state.first_fold_size = size
        except BaseException:
            gate.latch()
            raise
        if kind == 'script':
            del request
            yield reply
            return
        events = self.adapter.stream(request, cancel)
        del request
        async with aclosing(gate.stream(events, model=state.origin.model, source=owner.pin.row,
                                       protocol=state.origin.api, kind=kind, cancel=cancel)) as guarded:
            async for item in guarded:
                if isinstance(item, Done):
                    try:
                        owner.pin.terminal(item.message)
                        if kind in ('ordinary', 'private'):
                            state.steps[state.published] += 1
                            state.finished[state.published] = item.message.stop_reason == 'stop'
                    except BaseException:
                        gate.latch()
                        raise
                yield item


class Binding:
    def __init__(self, controller, gate, client, media, approved):
        self._approved = approved
        self.runtime = controller.model_hub_runtime
        self.gateway = controller.model_hub_turn_gateway
        self.gate = gate
        self.phase = self.pin = None
        self.foreground_pending = False
        self._pins = {}
        if (self.gateway is not self.runtime.turn_gateway or gate.gateway is not self.gateway
                or self.runtime.service is not self.gateway.service
                or controller.model_hub_service is not self.gateway.service
                or self.gateway.checkpoint_lane is not None):
            gate.budget.stop('foreign controller or lane')
        self.factory = registry_providers(media_loader=media, client=client)
        self.lane = checkpoint_lane(self.gateway, self.private)
        if self.lane is None or self.lane is not self.gateway.checkpoint_lane:
            gate.budget.stop('missing private lane')

    async def preview(self, model, protocol, threshold, sample):
        self.gate.check()
        try:
            pin = self._pins.setdefault(model, _Pin(model, protocol, threshold, sample, self._approved.get(model)))
            if (pin.protocol, pin.threshold, pin.sample) != (protocol, threshold, sample):
                raise Halt('probe changed')
            pin.check(selection_from_hop((await self.runtime.describe_vibey_request(
                model, reasoning_effort=None)).to_hop_resolution()), preview=True)
            self.gate.check()
            self.pin = pin
        except BaseException:
            self.gate.latch()
            raise

    def _make(self, protocol, private):
        if (self.phase is None or protocol != self.phase.origin.api or self.lane is not self.gateway.checkpoint_lane):
            self.gate.budget.stop('unexpected provider')
        return _Bound(self, self.factory(protocol), private)

    def private(self, protocol):
        return self._make(protocol, True)

    def foreground(self, protocol):
        return self._make(protocol, False)

    @asynccontextmanager
    async def turn(self, session, turn_id):
        scope = 'vibey:' + session
        pin = self.pin
        async def resolve():
            self.gate.check()
            try:
                if pin is None or self.pin is not pin or pin.origin != self.phase.origin:
                    raise Halt('missing preview')
                selected = pin.check(selection_from_hop(await self.runtime.resolve_hop(
                    pin.model, process_scope=scope, turn_id=turn_id)))
                self.gate.check()
                return selected
            except BaseException:
                self.gate.latch()
                raise
        self.gate.check()
        if self.foreground_pending:
            self.gate.budget.stop('foreground not retired')
        router = HubModelRouter(resolve, self.foreground)
        # Only one foreground scope. Gateway request maps can empty before
        # settlement or retirement; none of those observations substitutes for
        # the successful return of this entire sequence.
        self.foreground_pending = True
        try:
            yield router
        finally:
            try:
                await router.aclose()
                pending = self.runtime.settle_turn(turn_id, settled_by=None, ts=datetime.now(timezone.utc).isoformat())
                if pending is not None:
                    await pending
                self.runtime.retire_process_scope('vibey', scope, terminal_turn_id=turn_id)
            except BaseException:
                self.gate.latch()
                raise
            self.foreground_pending = False

    async def join(self, session):
        await self.lane.join(session)
        self.gate.check()
        if (self.foreground_pending or self.gateway._checkpoint_scopes or self.gateway._turn_completions or self.lane._jobs
                or self.lane._paused or self.gate.current is not None or self.gate.budget.active
                or sum(p.matched for p in self._pins.values()) != len(self.gate.calls)
                or await self.gate.drained() != self.gate.counts):
            self.gate.budget.stop('unfinished work')


@asynccontextmanager
async def controlled(controller, budget, allowed, media, approved, drain):
    gate = Admission(budget, allowed, controller.model_hub_turn_gateway)
    await gate.start()
    bound = client = None
    try:
        async with gate.client() as client:
            bound = Binding(controller, gate, client, media, approved)
            try:
                yield bound
            except BaseException:
                gate.latch()
                raise
            finally:
                await bound.lane.close()
                if (await gate.drained() != gate.counts or bound.gateway._checkpoint_scopes
                        or bound.gateway._turn_completions or gate.current is not None or budget.active
                        or bound.lane._jobs or bound.foreground_pending):
                    gate.budget.stop('drain not proven')
                drain.joined = True
    finally:
        drain.closed = drain.joined and client is not None and client.is_closed
        if bound is not None:
            bound._pins.clear()
            bound.phase = bound.pin = None
        gate.counts = None
