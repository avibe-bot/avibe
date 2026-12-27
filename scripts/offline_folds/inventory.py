"""Compare scripted occurrences to committed rows and their first post-fold projection.

Only compare synthetic input and tool bodies in memory. No request, origin,
model answer, provider metadata, fingerprint or text goes into a receipt.
"""
from collections import Counter

from bounds import Halt
from core.agent_core.agent.events import MessageCommitted, ToolFinished
from core.agent_core.harness.projection import context_view
from core.agent_core.messages import ToolCallBlock, ToolResultMessage, UserMessage


class Inventory:
    def __init__(self):
        self.expected = {}
        self.responses = []
        self.results = {}
        self.inputs = {}
        self.points = []
        self.script = []

    def plan(self, mid, head, script, replies):
        if mid in self.inputs or self.script or self.expected.keys() & script.expected.keys():
            raise Halt('reused synthetic id')
        self.inputs[mid] = head
        self.script = list(replies)
        self.expected.update(script.expected)

    def observe(self, event, job):
        if job is not None:
            point = job.base.point
            if not self.points or self.points[-1] != point:
                self.points.append(point)
        if isinstance(event, MessageCommitted):
            if not self.script:
                raise Halt('unplanned response')
            self.responses.append((event.message_id, event.context_seq, self.script.pop(0)))
        if isinstance(event, ToolFinished):
            if event.is_error or event.tool_call_id not in self.expected or event.tool_call_id in self.results:
                raise Halt('unexpected outcome')
            self.results[event.tool_call_id] = event.event_id

    def verify(self, rows, early):
        # All scripted inputs, assistant turns and tool outcomes through the
        # last non-quiz Turn. Include each publication separately; judging
        # only the final projection would hide the first fold's omissions.
        ordered = [r for r in rows if r.kind in ('input', 'response', 'tool_result')]
        keys = [(r.kind, r.row_id) for r in ordered]
        if len(set(keys)) != len(keys) or self.script or self.expected.keys() != self.results.keys():
            raise Halt('duplicate or missing outcome')
        if [(r.row_id, r.message) for r in ordered if r.kind == 'input'] != list(self.inputs.items()):
            raise Halt('input mismatch')
        actual = [(r.row_id, r.context_seq, (r.message.content, r.message.stop_reason))
                  for r in ordered if r.kind == 'response']
        if actual != self.responses:
            raise Halt('reply mismatch')
        calls = [c.id for r in ordered if r.kind == 'response' for c in r.message.content if isinstance(c, ToolCallBlock)]
        results = [r for r in ordered if r.kind == 'tool_result']
        if calls != list(self.expected) or [r.message.tool_call_id for r in results] != calls:
            raise Halt('call or result order')
        for r in results:
            cid = r.message.tool_call_id
            name, _, content = self.expected[cid]
            if self.results[cid] != r.row_id or r.message != ToolResultMessage(cid, name, content):
                raise Halt('outcome mismatch')
        folds = [r.context_seq for r in rows if r.kind == 'compaction']
        if len(folds) != 2 or len(self.points) != (2 if early else 0):
            raise Halt('unobserved boundary')
        counts = Counter(inputs=0, replies=0, sent=0, acts=0, results=0, lost=0, duplicates=0, reordered=0, cleared=0)
        for point, end in zip(self.points, folds):
            if point >= end:
                raise Halt('wrong boundary')
            want = [r for r in ordered if point < r.context_seq < end]
            view = context_view([r for r in rows if r.context_seq <= end])
            seen = [(r, msg) for unit in view.units for r, msg in unit.entries if r and point < r.context_seq < end]
            expected = [(r.kind, r.row_id, r.context_seq) for r in want]
            got = [(r.kind, r.row_id, r.context_seq) for r, _ in seen]
            counts['lost'] += len(set(expected)-set(got))
            counts['duplicates'] += len(got)-len(set(got))
            counts['reordered'] += int(got != expected and Counter(got) == Counter(expected))
            if got != expected:
                raise Halt('concurrent history mismatch')
            for original, (row, shown) in zip(want, seen, strict=True):
                if isinstance(shown, UserMessage):
                    counts['inputs'] += 1
                elif isinstance(shown, ToolResultMessage):
                    counts['results'] += 1
                    if row.row_id in view.edited:
                        counts['cleared'] += 1
                        continue  # whole outcome independently verified in durable history
                else:
                    counts['replies'] += 1
                    for c in shown.content:
                        if isinstance(c, ToolCallBlock):
                            counts['sent' if c.id.endswith('_say') else 'acts'] += 1
                if shown.content != original.message.content:
                    raise Halt('concurrent body changed')
        return dict(counts)
