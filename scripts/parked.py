"""Scratch-only, ordinary synthetic call/result rows, no persistence or external input."""

from dataclasses import fields
from operator import attrgetter
import sys

from core.agent_core import messages as m
from core.agent_core.harness.store import ContextEntry


arm = sys.argv[3]
assert arm in ('both', 'short', 'park') and sys.platform == 'linux' and sys.flags.isolated
classes = (ContextEntry, m.AssistantMessage, m.ToolResultMessage, m.UserMessage, m.TextBlock,
           m.ToolCallBlock, m.Origin, m.Usage, m.ThinkingBlock)
getters = {cls: (i, attrgetter(*(f.name for f in fields(cls)))) for i, cls in enumerate(classes)}


def park(x):
    kind = type(x)
    if x is None or kind is str or kind is int or kind is float or kind is bool:
        return x
    if kind is tuple:
        return (-1, tuple(map(park, x)))
    if kind is list:
        return (-2, tuple(map(park, x)))
    if kind is dict:
        return (-3, tuple((k, park(v)) for k, v in x.items()))
    i, get = getters[kind]
    values = get(x)
    if kind is m.UserMessage:  # one-field dataclass
        values = (values,)
    return (i, tuple(map(park, values)))


def unpark(x):
    if type(x) is not tuple:
        return x
    i, values = x
    if i == -1:
        return tuple(map(unpark, values))
    if i == -2:
        return list(map(unpark, values))
    if i == -3:
        return {k: unpark(v) for k, v in values}
    return classes[i](*map(unpark, values))


def pack(rows, messages):
    assert messages == tuple(r.message for r in rows)
    return tuple(map(park, rows))


def restore(frozen):
    rows = list(map(unpark, frozen))
    return rows, tuple(r.message for r in rows)
