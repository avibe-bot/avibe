"""Bounded display projection of a buffered provider response; never a call verdict."""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import replace

from core.handlers.model_hub.adapter import ProbeText
from vibe.model_hub_runtime.probe_privacy import REDACTED, decoded, header_record, http_header, private_field, private_text

BODY_BYTES = 256 * 1024
# Input escape expansion is not a call limit. Larger spools are read by the bounded
# projection reader; the protocol and usage observers always receive the whole body.
PROBE_READ_BYTES = 6 * BODY_BYTES
_USAGE_CONTAINERS = {
    'input_tokens_details', 'output_tokens_details', 'prompt_tokens_details', 'completion_tokens_details',
    'cache_creation', 'cache_write_tokens_details',
}
_USAGE_NUMBERS = {
    'input_tokens', 'output_tokens', 'total_tokens', 'prompt_tokens', 'completion_tokens', 'cached_tokens',
    'cache_read_input_tokens', 'cache_creation_input_tokens', 'cache_write_tokens', 'reasoning_tokens',
    'audio_tokens', 'prediction_tokens', 'accepted_prediction_tokens', 'rejected_prediction_tokens',
    'ttl_30m_tokens', 'ttl_12h_tokens', 'ephemeral_1h_input_tokens', 'ephemeral_5m_input_tokens',
    'promptTokenCount', 'cachedContentTokenCount', 'candidatesTokenCount', 'thoughtsTokenCount',
    'totalTokenCount', 'toolUsePromptTokenCount',
}


# Only the field label may survive, never a credential disguised as a map key.
_PUBLIC_LABELS = _USAGE_CONTAINERS | _USAGE_NUMBERS | {
    'authorization', 'cookie', 'set-cookie', 'api-key', 'x-api-key', 'api_key', 'apikey',
    'access_token', 'refresh_token', 'session_id', 'account_id', 'user_id', 'organization_id',
}


def _scrub(value, secrets: tuple[str, ...], *, model: str, depth: int = 0, usage: bool = False):
    if depth > 64:
        return REDACTED
    if isinstance(value, dict):
        if header_record(value) or value.get('role') in ('user', 'system', 'developer') or (
            'messages' in value or 'contents' in value or ('model' in value and 'input' in value and 'output' not in value)
        ):
            return REDACTED
        result = {}
        for key, item in value.items():
            # Keep field names (including the name of the withheld value), unless
            # a map actually uses private data as its key.
            label = key
            plain = decoded(key)
            if plain is None or any(s and (s in plain or s in key) for s in secrets):
                label = REDACTED
            elif key not in _PUBLIC_LABELS and key.lower() not in _PUBLIC_LABELS and private_text(key, secrets):
                label = REDACTED
            if label == REDACTED:
                result[label] = REDACTED
            elif usage and key in _USAGE_NUMBERS and type(item) is int and str(item) not in secrets:
                result[key] = item
            elif usage and key in _USAGE_CONTAINERS and isinstance(item, dict):
                result[key] = _scrub(item, secrets, model=model, depth=depth+1, usage=True)
            elif private_field(key):
                result[key] = REDACTED
            elif depth == 0 and key in ('model', 'modelVersion') and item == model:
                result[key] = REDACTED if private_text(model, secrets, allow_model_spelling=True) else item
            else:
                result[key] = _scrub(item, secrets, model=model, depth=depth+1, usage=key in ('usage', 'usageMetadata'))
        return result
    if isinstance(value, list):
        if value and (private_field(value[0]) or http_header(value[0])):
            return REDACTED
        return [_scrub(item, secrets, model=model, depth=depth+1) for item in value]
    if isinstance(value, str):
        return REDACTED if private_text(value, secrets) else value
    return REDACTED if str(value) in secrets else value


def _clip(parts: Iterable[str]) -> tuple[str, bool]:
    out = bytearray()
    for part in parts:
        encoded = part.encode('utf-8')
        room = BODY_BYTES - len(out)
        out.extend(encoded[:room])
        if len(encoded) > room:
            return out.decode('utf-8', errors='ignore'), True
    return out.decode('utf-8'), False


def display_body(payload: bytes, secrets: tuple[str, ...], *, model: str = '', shortened: bool = False, status: int | None = None) -> tuple[ProbeText, dict]:
    base = ProbeText(truncated=shortened)
    try:
        value = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError):
        if not secrets or not payload:
            return base, {}
        try:
            text = payload.decode('utf-8')
        except UnicodeError:
            return base, {}
        if text.lstrip().startswith(('{', '[', 'event:', 'data:')) or private_text(text, secrets):
            text = REDACTED
        text, cut = _clip((text,))
        return replace(base, body=text, body_format='text', truncated=cut or shortened), {}
    obj = value if isinstance(value, dict) else {}
    # Even if custody is missing, a closed code proves this was a local admission
    # refusal. Never authorize display of its free text based on the code.
    if status == 503 and isinstance(obj.get('error'), dict):
        error = obj['error']
        message = error.get('message')
        wrapped = isinstance(message, str) and obj in (
            {'type': 'error', 'error': {'type': 'api_error', 'message': message}},
            {'error': {'type': 'server_error', 'code': 'internal_server_error', 'message': message}},
        )
        for code in ('auth_not_found', 'auth_unavailable', 'session_auth_unavailable'):
            if obj == {'error': {'type': code, 'message': 'no auth available'}} or (wrapped and (
                message == f'{code}: no auth available' or
                message.startswith(f'{code}: no auth available (providers=') and ', model=' in message
            )):
                # CPA v8.1.7 appends routing context and sometimes a previous failure.
                # No part of that local diagnostic belongs in the provider block.
                return ProbeText(credential_error=code), {}
    if not secrets:
        return base, {}
    try:
        clean = _scrub(value, secrets, model=model)
        rendered, cut = _clip(json.JSONEncoder(ensure_ascii=False, indent=2, allow_nan=False).iterencode(clean))
    except (ValueError, RecursionError):
        return base, {}
    return replace(base, body=rendered, body_format='json', truncated=shortened or cut), clean if isinstance(clean, dict) else {}
