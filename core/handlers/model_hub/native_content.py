"""Narrow, shared wire grammar for native Responses. A Source pin constrains a route; it never selects it."""

from __future__ import annotations

from dataclasses import dataclass

from .hosted_admission import PIN_SOURCE_HEADER

#: How long a connection that answered is kept between two requests. Who asks later opens a new one.
PARENT_KEPT_SECONDS = 60.0


@dataclass(frozen=True)
class NativeContent:
    search: bool
    searched: bool  # A finished search stands in the conversation.
    refusals: tuple[str, ...]


def pin_headers(headers):
    # Do not collapse differently cased or repeated fields into a dict. Never return these values as diagnostics.
    return tuple((name.lower(), value) for name, value in headers.items() if name.lower().startswith('x-avibe-pin'))


def _wire_kind(item):
    """Responses discriminant. This grammar never interprets an error envelope."""
    match item:
        case {"type": kind}:
            return kind
    return None


def classify(body, pins, source):
    tools = body.get('tools', [])
    declarations = [t for t in tools if not isinstance(t, dict) or _wire_kind(t) != 'function'] if isinstance(tools, list) else [None]
    search = any(t == {'type': 'web_search'} for t in declarations)
    reasons = []
    if declarations != ([{'type': 'web_search'}] if search else []):
        reasons.append('unsupported_declaration')
    if any(k != PIN_SOURCE_HEADER for k, _ in pins) or len(pins) > 1:
        reasons.append('unsupported_pin')
    if search and not any(k == PIN_SOURCE_HEADER for k, _ in pins):
        reasons.append('missing_source_pin')
    if any(k == PIN_SOURCE_HEADER and (not search or not source or v != source) for k, v in pins):
        reasons.append('source_pin_mismatch')
    # The adapter renders only these local conversation item forms, and a finished search beside its own declaration,
    # as over HTTP. Never pass unknown opaque items, even beside a safe declaration or when the declaration was
    # removed. Raw text inputs have no hosted item.
    def finished_search(item):
        return search and _wire_kind(item) == 'web_search_call' and item.get('status') == 'completed'

    items = body.get('input')
    searched = isinstance(items, list) and any(map(finished_search, items))
    if not isinstance(items, list) or any(not (isinstance(i, str) or isinstance(i, dict) and (
        finished_search(i) or _wire_kind(i) in ('reasoning', 'function_call', 'function_call_output') or
        _wire_kind(i) in (None, 'message') and i.get('role') in ('user', 'assistant', 'developer', 'system')
    )) for i in items):
        reasons.append('unproven_input')
    if 'service_tier' in body:
        reasons.append('tier_override')
    return NativeContent(search, searched, tuple(reasons))


def replayable_search_event(event):
    """A matched commit records delivery, not whether its result can be a parent. Fail closed on new item types."""
    kind = _wire_kind(event)
    def local_part(part):
        # Citations or unfamiliar parts may carry a hosted result not represented by a separate call row.
        return isinstance(part, dict) and _wire_kind(part) in ('output_text', 'refusal') and not part.get('annotations')

    def local(item):
        if not isinstance(item, dict):
            return False
        if _wire_kind(item) == 'message':
            parts = item.get('content', [])
            return isinstance(parts, list) and all(map(local_part, parts))
        return _wire_kind(item) in ('reasoning', 'function_call')
    if kind in ('response.output_item.added', 'response.output_item.done'):
        return local(event.get('item'))
    if kind in ('response.completed', 'response.created', 'response.in_progress'):
        response = event.get('response')
        if not isinstance(response, dict):
            return False
        usage = response.get('usage') or {}
        if not isinstance(usage, dict) or usage.get('server_side_tool_usage_details') or usage.get('server_tool_use'):
            return False
        output = response.get('output')
        return (kind != 'response.completed' and output is None) or isinstance(output, list) and all(map(local, output))
    if kind in ('response.content_part.added', 'response.content_part.done'):
        return local_part(event.get('part'))
    return kind in ('response.output_text.delta',
                    'response.output_text.done', 'response.refusal.delta', 'response.refusal.done',
                    'response.function_call_arguments.delta', 'response.function_call_arguments.done',
                    'response.reasoning_summary_part.added', 'response.reasoning_summary_part.done',
                    'response.reasoning_summary_text.delta', 'response.reasoning_summary_text.done')
