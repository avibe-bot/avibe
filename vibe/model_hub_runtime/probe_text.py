"""Display-only projection for the saved Source test. Never used for routing or health."""

from __future__ import annotations

from dataclasses import replace

from core.handlers.model_hub.adapter import ProbeText, RawCallOutcome, RawOutcomeKind
from core.handlers.model_hub.events import bounded_diagnostic_detail

from vibe.model_hub_runtime.probe_body import display_body, private_text


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _items(value: object):
    return (_object(item) for item in value) if isinstance(value, list) else ()


def _reply(body: dict, protocol: str):
    if protocol == 'anthropic':
        yield from (p.get('text') for p in _items(body.get('content')) if p.get('type') == 'text')
    elif protocol == 'openai_responses':
        for item in _items(body.get('output')):
            if item.get('type') == 'message' and item.get('role', 'assistant') == 'assistant':
                for part in _items(item.get('content')):
                    if part.get('type') == 'output_text':
                        yield part.get('text')
                    elif part.get('type') == 'refusal':
                        yield part.get('refusal')
    elif protocol == 'google':
        for candidate in _items(body.get('candidates')):
            yield from (p.get('text') for p in _items(_object(candidate.get('content')).get('parts')) if not p.get('thought'))
    elif protocol == 'openai_chat':
        for choice in _items(body.get('choices')):
            message = _object(choice.get('message'))
            yield message.get('content')
            yield message.get('refusal')


def project_probe_text(
    payload: bytes, protocol: str, outcome: RawCallOutcome, secrets: tuple[str, ...],
) -> ProbeText:
    base, body = display_body(payload, secrets)

    def safe(value: object, limit: int, *, first_line: bool = False) -> str | None:
        if not secrets or not isinstance(value, str) or not value.strip():
            return None
        # Compare decoded, uncut text, including arbitrary non-prefixed credentials.
        if private_text(value, secrets):
            return '[redacted]'
        if first_line:
            value = value.splitlines()[0]
        return (bounded_diagnostic_detail(value) or '')[:limit] or None

    if outcome.kind is RawOutcomeKind.SUCCESS:
        text = next((v for v in _reply(body, protocol) if isinstance(v, str) and v.strip()), None)
        return replace(base, reply_excerpt=safe(text, 120, first_line=True))
    error = _object(body.get('error')) or _object(_object(body.get('response')).get('error'))
    # Even if custody is missing, a closed code proves this was a local admission
    # refusal. Never authorize display of its free text based on the code.
    credential_error = None
    if outcome.http_status == 503:
        for code in ('auth_not_found', 'auth_unavailable', 'session_auth_unavailable'):
            if code in (error.get('code'), error.get('type')) or error.get('message') == f'{code}: no auth available':
                credential_error = code
                break
    return replace(
        base, credential_error=credential_error,
        error_type=safe(error.get('type') or error.get('status') or error.get('code'), 80),
        error_message=safe(error.get('message'), 400),
    )
