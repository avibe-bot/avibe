"""Synthetic data and inert tool results, no route, controller, filesystem or shell."""
from hashlib import sha256
import json

from core.agent_core.harness import context as HC
from core.agent_core.messages import AssistantMessage, ToolCallBlock, ToolResultMessage, UserMessage, text
from core.agent_core.tools.base import ToolResult
import history as H
from bounds import Halt


CASES = {
    'gpt': ('gpt-6.3-astra', 'openai_responses', (16, 151, 266, 0), .80, 244800),
    'claude': ('claude-opus-5-6', 'anthropic', (44, 189, 266, 10), .76, 811000),
    'gemini': ('gemini-4-neon-high', 'google', (19, 142, 355, 18), .93, 853504),
}


def digest(part):
    return sha256(json.dumps(part, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()).hexdigest()


def weigh(part, origin, extra):
    # Synthetic history sizing only, never used by the dispatch guard.
    n = 0
    for t in part:
        messages = [UserMessage((text(t.his + 'x' * 330),))]
        steps = [[(args, result) for _, args, result in step] for step in t.steps]
        steps.append([({'command': 'x' * 60 + t.hers}, 'Sent as xiaohe/9999.')])
        for step in steps:
            calls = tuple(ToolCallBlock(f'call_10_10_{i}', 'read', args) for i, (args, _) in enumerate(step))
            messages.append(AssistantMessage(calls, origin, 'tool_use'))
            for i, (_, result) in enumerate(step):
                if isinstance(result, tuple):
                    n += HC.IMAGE_TOKENS
                    result = 'x' * 40
                messages.append(ToolResultMessage(f'call_10_10_{i}', 'read', (text(result),)))
        n += sum(HC.message_tokens(m, extra=extra) for m in messages)
    return n


def size_part(counts, index, room, origin, extra, ratio):
    if room <= 0:
        raise Halt('no refill')
    chars = 900.
    for _ in range(6):
        part = H.parts(counts, (chars, chars))[index]
        chars = max(60., chars * room / (ratio * weigh(part, origin, extra)))
        if not 60 <= chars <= 20_000:
            raise Halt('sizing out of range')
    part = H.parts(counts, (chars, chars))[index]
    if H.count(part) != counts:
        raise Halt('mix drift')
    return part


class Script:
    def __init__(self):
        self.expected = {}
        self.final = False
        self.looked = False

    def expect(self, call, result):
        if call.id in self.expected:
            raise Halt('duplicate script id')
        self.expected[call.id] = (call.name, call.arguments, result)

    def play(self, name, arguments, call_id):
        if not self.final:
            expected = self.expected.pop(call_id, None)
            if expected is not None and (name, arguments) == expected[:2]:
                return ToolResult(expected[2])
            raise Halt('script mismatch')
        # A no-lookup question accepts only a plain final. Do not even parse a
        # model-written command. A tool request ends the Turn without a follow-up.
        self.looked = True
        return ToolResult((text('Unavailable.'),), is_error=True, terminate=True)


class FakeTool:
    checkpoint_read = True

    def __init__(self, spec, script):
        self.spec = spec
        self.script = script

    async def execute(self, arguments, ctx):
        # A private or ordinary side read has no committed instance. No access
        # to history tools by the model, even if it copies a synthetic call id.
        if ctx.call is None:
            return ToolResult((text('Unavailable.'),), is_error=True)
        return self.script.play(self.spec.name, arguments, ctx.tool_call_id)
