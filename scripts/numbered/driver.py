"""One installed-wheel arm. QA supplies the loopback Hub binding, deadline and sinks.

Only the cut is forced. A normal checkpoint sees the full projected history;
the last assistant unit stays verbatim, so every new user input is memo-eligible.
The transcript and work journal are in memory, not the guest's SQLite store.
No foreground run, controller, source discovery, transport, logging or CLI here.
"""

import asyncio
import re
from collections import Counter
from contextlib import aclosing
from pathlib import Path
from time import perf_counter_ns
from urllib.parse import urlsplit
from uuid import uuid4

from core.agent_core.agent.checkpoint_work import Step
from core.agent_core.agent.events import CompactionFinished
from core.agent_core.agent.loop import Agent
from core.agent_core.ai.provider import Done, TextDelta, ToolCallDelta, ToolCallStart
from core.agent_core.harness.context import ContextConfig, MIND_TEMPLATE, render_summary, with_placeholders
from core.agent_core.harness.projection import context_view
from core.agent_core.harness.store import ContextEntry
from core.agent_core.messages import AssistantMessage, Origin, UserMessage, text, usage_to_dict
from core.agent_core.tools.coding import create_coding_tools
from core.agent_core.tools.edit import prepare_edit_arguments
from modules.agents.vibey.models import HubModelRouter
from modules.agents.vibey.prompt import coding_prompt
from modules.agents.vibey.prompt_snapshot import FrozenTool


class ArmStopped(RuntimeError):
    """Only fixed, noncontent reasons may cross the launcher boundary."""


def require(ok, reason):
    if not ok:
        raise ArmStopped(reason)


def elapsed(start):
    return round((perf_counter_ns()-start)/1_000_000, 3)


class History:
    """Minimal ContextHost, CheckpointStore and transcript publication sink."""

    def __init__(self, mind):
        self.sid = uuid4().hex
        self.rows, self.typed, self.audits = [], {}, []
        self.work = self.committed = None
        summary = render_summary(checkpoint='', mind=mind, files_read=[], files_modified=[],
                                 files_read_omitted=False, files_modified_omitted=False, shown=0, earlier_record=None)
        self.add('compaction', payload=dict(version=1, mode='normal', reason='threshold', summary=summary,
                 mind=mind, memo=[], checkpoint='', state=[], first_kept_seq=1, summarized_to_seq=0,
                 kept_inputs=[], files_read=[], files_read_omitted=False, files_modified=[], files_modified_omitted=False,
                 skills=[], skills_omitted=False, tokens_before=0, tokens_after_estimate=0, threshold=0))

    def add(self, kind, message=None, payload=None):
        n = len(self.rows)+1
        row = ContextEntry(self.sid, n, kind, f'row{n}', message, payload or {})
        self.rows.append(row)
        return row

    def append_pairs(self, pairs, origin):
        self.audits.clear()
        self.committed = None
        for user, answer in pairs:
            row = self.add('input', UserMessage((text(user),)))
            self.typed[row.row_id] = user
            self.add('response', AssistantMessage((text(answer),), origin, 'stop'))

    def user_messages(self, ids):
        return {key: self.typed[key] for key in ids}

    async def render_state(self, request):
        return ()

    def earlier_record(self, session_id, through_seq):
        return None

    def skill_contents(self, session_id, names):
        return {}

    async def checkpoint_work(self, session_id):
        return self.work

    async def save_checkpoint_work(self, session_id, data):
        require(session_id == self.sid, 'work-session')
        self.work = data

    async def append_payloads(self, session_id, entries):
        (kind, payload), = entries
        require(session_id == self.sid and kind == 'compaction' and self.work, 'publication')
        step = Step.decode(self.work, self.sid)
        require(step.complete and step.files is not None and step.base.point == len(self.rows), 'incomplete-step')
        row = self.add(kind, payload=payload)
        self.committed, self.work = step, None
        return (row,)

    async def append_audit(self, session_id, kind, payload):
        require(session_id == self.sid, 'audit-session')
        self.audits.append((kind, payload))
        return f'audit{len(self.audits)}'


# Never export provider envelopes, internal identifiers, raw paths or free-form errors.
# Screen only the selected committed fields and edit strings, not model reasoning.
_UNSAFE = re.compile(r'(?i)\b(?:authorization|x-api-key|api[_-]?key|bearer|password|access[_-]?token)\s*[:= ]'
                     r'|(?:sk-|ghp_|AIza)[\w-]{12,}|-----BEGIN |https?://|<\s*/?(?:thinking|silent|analysis)\b'
                     r'|(?:^|[\s\x22\x27(])/(?:[^\s/]+/)+|[\x00-\x08\x0b\x0c\x0e-\x1f]')


def screen(value, scratch):
    if not isinstance(value, str):
        return None
    if str(scratch) in value or _UNSAFE.search(value) or len(value) > 100_000:
        return None
    return value


def classify(old):
    if not isinstance(old, str):
        return 'malformed'
    # Count copied labels WITH text before the exact-alone bucket, including
    # multiline copies and rejected batches. Never infer uptake from file diffs.
    rest = re.sub(r'(?m)^[ \t]*@[0-9]+', '', old)
    if rest != old and rest.strip():
        return 'label_plus_text'
    if re.fullmatch(r'@[0-9]+', old):
        return 'label_only'
    return 'other_label' if rest != old else 'literal'


def edit_entries(arguments, scratch):
    prepared = prepare_edit_arguments(arguments)
    edits = prepared.get('edits')
    if not isinstance(edits, list):
        edits = [edits if isinstance(edits, dict) else arguments]
    for entry in edits:
        entry = entry if isinstance(entry, dict) else {}
        old, new = entry.get('oldText'), entry.get('newText')
        yield dict(kind=classify(old), oldText=screen(old, scratch), newText=screen(new, scratch),
                   replaceAll=entry.get('replaceAll') is True)


class ObservedAgent(Agent):
    async def _side_tool(self, original, tools, gate, *, limit, extra):
        # DREAMING's descriptor-relative scratch path is the only live executor.
        # No local tool implementation survives in the Agent's tool table.
        args = original.arguments
        name = original.name if original.name in self._tools else 'other'
        target = Path(str(args.get('path', ''))).name
        record = dict(request=len(self.requests), tool=name, target=target if target in ('mind.md', 'memo.md') else 'other',
                      edits=list(edit_entries(args, self.cwd)) if name == 'edit' else [], rejected=None)
        self.calls.append(record)
        result = await super()._side_tool(original, tools, gate, limit=limit, extra=extra)
        record['rejected'] = result.is_error
        return result


def identity(ep):
    return Origin(ep.provider, ep.protocol, ep.model_id)


def check_route(ep, expected):
    address = urlsplit(ep.base_url)
    require(ep.via_hub and address.scheme == 'http' and address.hostname in ('127.0.0.1', '::1')
            and address.port and not address.username and not address.password
            and not set(ep.hosted_tools).intersection(('read', 'write', 'edit', 'bash', 'powershell'))
            and identity(ep) == expected, 'route')


class ObservedAdapter:
    """One installed provider, no transport of our own. QA guards lower-level replays."""

    def __init__(self, inner, trace):
        self.inner, self.trace = inner, trace

    async def aclose(self):
        await self.inner.aclose()

    async def stream(self, request, cancel):
        t = self.trace
        number = len(t.requests)+1
        check_route(request.endpoint, t.origin)
        require(t.resolutions == number and request.reasoning_effort == t.effort, 'attempt-binding')
        require(request.messages[:len(t.prefix)] == t.prefix and request.tools == t.specs, 'not-checkpoint')
        require(t.guard(t.fold, number) is True, 'deadline')
        sample = dict(request=number, first_byte_ms=None, first_output_ms=None,
                      first_event_ms=None, first_content_ms=None, writing_ms=None,
                      total_ms=None, tokens=None, successful_upload_bytes=[], gateway=[])
        t.requests.append(sample)
        start = perf_counter_ns()
        try:
            async with aclosing(self.inner.stream(request, cancel)) as stream:
                async for event in stream:
                    if sample['first_event_ms'] is None:
                        sample['first_event_ms'] = elapsed(start)
                    if isinstance(event, (TextDelta, ToolCallStart, ToolCallDelta)) and sample['first_content_ms'] is None:
                        sample['first_content_ms'] = elapsed(start)
                    if isinstance(event, Done):
                        require(event.message.origin == t.origin, 'served-model')
                        if event.message.usage is not None:
                            sample['tokens'] = usage_to_dict(event.message.usage)
                    yield event
        finally:
            sample['total_ms'] = elapsed(start)
            if sample['first_content_ms'] is not None:
                sample['writing_ms'] = round(sample['total_ms']-sample['first_content_ms'], 3)
            sample['successful_upload_bytes'] = [w['body_bytes'] for w in request.successful_wires or ()]
            for post in request.stream_requests or ():
                hops = [dict(first_byte_ms=h.get('first_byte_ms'), first_output_ms=h.get('first_output_ms'),
                             cut_ms=h.get('cut_ms')) for h in post['hops']]
                sample['gateway'].append(dict(total_ms=post.get('total_ms'), answered=post.get('answered'), hops=hops))
            # Multi-hop values have different time origins. Never sum them or
            # pass off an adapter event timestamp as first upstream byte.
            if len(sample['gateway']) == 1 and len(sample['gateway'][0]['hops']) == 1:
                hop = sample['gateway'][0]['hops'][0]
                sample.update(first_byte_ms=hop['first_byte_ms'], first_output_ms=hop['first_output_ms'])


class Trace:
    def __init__(self, fold, origin, guard):
        self.fold, self.origin, self.guard = fold, origin, guard
        self.effort = 'xhigh' if 'opus' in origin.model.lower() else 'high'
        self.requests, self.calls = [], []
        self.resolutions = 0
        self.prefix = self.specs = ()
        self.started = self.wall_ms = None

    def metrics(self, audit, completed):
        edits = [e for call in self.calls for e in call['edits']]
        counts = Counter(e['kind'] for e in edits)
        rejected = [e for c in self.calls if c['rejected'] for e in c['edits']]
        return dict(fold=self.fold, completed=completed, effort=self.effort, forced_cut=True,
                    requests=len(self.requests), attempts=self.requests, wall_ms=self.wall_ms,
                    successful_uploads=sum(len(r['successful_upload_bytes']) for r in self.requests),
                    tools=len(self.calls), tool_counts=dict(Counter(c['tool'] for c in self.calls)),
                    rejected_tools=sum(c['rejected'] is True for c in self.calls),
                    edit_calls=sum(c['tool'] == 'edit' for c in self.calls), edits=len(edits),
                    label_plus_text=counts['label_plus_text'], label_only=counts['label_only'],
                    rejected_edits=len(rejected),
                    rejected_label_plus_text=sum(e['kind'] == 'label_plus_text' for e in rejected),
                    rejected_label_only=sum(e['kind'] == 'label_only' for e in rejected),
                    rounds=audit.get('rounds'), repairs=int(bool(audit.get('repair'))), tokens=audit.get('usage'))


async def checkpoint(history, trace, scratch, preview, resolve, providers):
    async def fresh():
        selection = await resolve()
        check_route(selection.endpoint, trace.origin)
        trace.resolutions += 1
        return selection

    router = HubModelRouter(fresh, lambda protocol: ObservedAdapter(providers(protocol), trace))
    try:
        specs = tuple(tool.spec for tool in create_coding_tools(object()))
        trace.specs = specs
        system = coding_prompt([s.name for s in specs], builtin_agent=True, rg=True)
        agent = ObservedAgent(session_id=history.sid, models=router, hooks=(), store=history,
                              jobs=object(), tools=[FrozenTool(s, None) for s in specs], cwd=str(scratch),
                              system=system, reasoning_effort=trace.effort,
                              context=ContextConfig(host=history, scratch_dir=str(scratch), checkpoint_store=history))
        agent.calls, agent.requests = trace.calls, trace.requests
        agent._rows = list(history.rows)
        finished = []

        async def event(kind, **fields):
            if kind is CompactionFinished:
                finished.append(fields['event_id'])

        try:
            prepared = await agent._prepare_conversation(system, preview)  # compose only, never send
            view, plan = prepared.view, prepared.budget
            await agent._prefetch_typed(view)
            previous = view.compaction
            cut = len(view.units)-1
            require(cut > 0 and view.units[cut].lead.kind == 'response', 'no-cut')
            turn = agent._checkpoint_turn(prepared.request, preview, view, plan, cut, mode='normal', reason='threshold')
            prior = with_placeholders(previous.payload['mind']) or MIND_TEMPLATE
            require(not turn.refused and turn.files['mind.md'] == prior+'\n' and turn.freeze is not None,
                    'not-seeded')
            require(view.messages[0].content[0].text == previous.payload['summary'], 'not-carried')
            current = tuple(unit.lead.message for unit in view.units)
            require(current == trace.batch or (trace.fold > 1 and current[1:] == trace.batch), 'batch-not-projected')
            trace.prefix = (*view.messages, turn.prompt)
            trace.started = perf_counter_ns()
            # The first selection is supplied to _checkpoint explicitly; Agent resolves
            # every later request through the same router, never from the preview.
            result = await agent._checkpoint(system, await router.resolve(), turn, event, plan=plan)
            trace.wall_ms = elapsed(trace.started)
            row = history.rows[-1]
            require(result.ok and row.kind == 'compaction' and finished == [row.row_id] and history.work is None
                    and row.payload['previous_compaction_id'] == previous.row_id, 'not-published')
            require(context_view(history.rows).compaction == row, 'not-projected')
            for name in ('mind.md', 'memo.md'):
                require(history.committed.files[name] == (scratch/name).read_text(encoding='utf-8'), 'scratch-publication')
            return row
        finally:
            if trace.started is not None and trace.wall_ms is None:
                trace.wall_ms = elapsed(trace.started)
            await agent._scope.close()
    finally:
        await router.aclose()


def blind(row, scratch):
    p = row.payload
    memo = [dict(seq=m['seq'], text=screen(m['text'], scratch), truncated=m['truncated']) for m in p['memo']]
    return dict(mind=screen(p['mind'], scratch), memo=memo, now=screen(p['checkpoint'], scratch))


async def run_arm(*, case_name, case, route, scratch, emit, guard):
    """Run once in an isolated installed environment. Both callbacks are synchronous.

    route(fold) is QA's async CM yielding (preview, resolve, providers). The
    launcher owns transport-level admission, in-flight cancellation and cleanup.
    guard(fold, request) must return True before every adapter invocation.
    """
    scratch = Path(scratch)
    require(scratch.is_absolute() and scratch.resolve(strict=True) == scratch and scratch.is_dir()
            and not any(scratch.iterdir()), 'scratch')
    require(case_name in ('en', 'zh'), 'case')
    mind, steps = case(case_name)
    require(mind.strip() and len(steps) == 3 and all(steps), 'history')
    history = History(mind.rstrip('\n'))
    origin = None
    for fold, pairs in enumerate(steps, 1):
        trace = row = None
        history.audits.clear()
        try:
            async with route(fold) as (preview, resolve, providers):
                origin = origin or identity(preview.endpoint)
                require(identity(preview.endpoint) == origin, 'model-changed')
                trace = Trace(fold, origin, guard)
                history.append_pairs(pairs, origin)
                trace.batch = tuple(r.message for r in history.rows[-2*len(pairs):])
                row = await checkpoint(history, trace, scratch, preview, resolve, providers)
                require(trace.requests and trace.prefix[-len(trace.batch)-1:-1] == trace.batch, 'batch-not-sent')
            audit, = [p for kind, p in history.audits if kind == 'fork_turn']
            require(audit['outcome'] == 'completed' and audit['folded_event_id'] == row.row_id, 'audit')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if trace is not None:
                audit = next((p for k, p in history.audits if k == 'fork_turn'), {})
                emit('metrics', trace.metrics(audit, False))
                emit('edits', dict(fold=fold, calls=trace.calls))
            raise ArmStopped(str(exc) if isinstance(exc, ArmStopped) else 'fold-failed') from None
        emit('metrics', trace.metrics(audit, True))
        emit('edits', dict(fold=fold, calls=trace.calls))
        emit('blind', dict(fold=fold, **blind(row, scratch)))
