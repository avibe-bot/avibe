"""Serialize only the redacted provider body, never a request/headers or raw bytes."""

from __future__ import annotations

import io
import json
import re
from collections.abc import Iterable
from dataclasses import replace

import ijson

from core.handlers.model_hub.adapter import ProbeText
from core.handlers.model_hub.events import redact_untrusted_text

BODY_BYTES = 256 * 1024
# Allow JSON escape expansion on the wire. Beyond this parse window retain complete
# fields only; a cut token must never be released as supposedly sanitized text.
PROBE_READ_BYTES = 6 * BODY_BYTES
REDACTED = '[redacted]'
_FIELD = re.compile(r'[^a-z0-9]')
_PRIVATE_FIELD = re.compile(
    r'auth|bearer|cookie|password|passwd|secret|credential|email|account|key|'
    r'signature|token|header|request|session|billing|organization|customer|tenant|'
    r'id$|^(?:user|username|login|identity|input|messages|contents|prompt|body|payload|metadata|arguments|data)$'
)
# Usage and limit counters are not credentials. Don't treat arbitrary token-labelled
# fields as counters: an object nested under one may hold an entire grant.
_COUNTER = re.compile(r'(?:input|output|total|completion|prompt|cached|cachecreationinput|cachereadinput|reasoning|candidates|thoughts|tooluseprompt)tokens?(?:count)?$')
_UNSAFE_TEXT = re.compile(
    r'@|[{}]|://|\b(?:authorization|cookie|bearer|basic\s+\S+|api[-_ ]?key|access[-_ ]?token|refresh[-_ ]?token|'
    r'session[-_ ]?id|account[-_ ]?id|user[-_ ]?id|organization[-_ ]?id)\b|'
    r'\b(?:acct|org|user|proj|sk|rk|pk|ghp|cred|sess|token)[-_]\S+|[A-Za-z0-9_+/=.-]{24,}|\b\d{6,}\b|'
    r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]', re.I,
)


def private_text(value: str, secrets: tuple[str, ...]) -> bool:
    return any(secret and secret in value for secret in secrets) or bool(_UNSAFE_TEXT.search(value))


def _scrub(value, secrets: tuple[str, ...], depth: int = 0):
    if depth > 64:
        return REDACTED
    if isinstance(value, dict):
        if value.get('role') in ('user', 'system', 'developer') or (
            'messages' in value or 'contents' in value or ('model' in value and 'input' in value and 'output' not in value)
        ):
            return REDACTED
        result = {}
        for key, item in value.items():
            field = _FIELD.sub('', key.lower())
            sensitive = bool(_PRIVATE_FIELD.search(field))
            # Keys can themselves be identities or credentials. Preserve only known
            # private labels verbatim, not arbitrary private-looking map keys.
            canonical = field in {'accountid', 'userid', 'sessionid', 'organizationid', 'authorization', 'cookie',
                                  'setcookie', 'apikey', 'accesstoken', 'refreshtoken'} or _COUNTER.fullmatch(field)
            if private_text(key, secrets) and not (canonical and re.fullmatch(r'[A-Za-z_-]+', key)
                                                   and not any(s and s in key for s in secrets)):
                result[REDACTED] = REDACTED
            elif sensitive:
                result[key] = item if type(item) is int and _COUNTER.fullmatch(field) and str(item) not in secrets else REDACTED
            else:
                result[key] = _scrub(item, secrets, depth + 1)
        return result
    if isinstance(value, list):
        return [_scrub(item, secrets, depth + 1) for item in value]
    if isinstance(value, str):
        return REDACTED if private_text(value, secrets) else redact_untrusted_text(value)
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


def _complete_prefix(payload: bytes):
    """An incomplete last key/value is not a string we can check for secrets."""
    builder = ijson.ObjectBuilder()
    depth = 0
    try:
        for event, val in ijson.basic_parse(io.BytesIO(payload), use_float=True):
            if event in ('start_map', 'start_array'):
                depth += 1
            if depth > 64:
                break
            builder.event(event, val)
            if event in ('end_map', 'end_array'):
                depth -= 1
    except (ijson.JSONError, OverflowError, ValueError):
        pass
    return getattr(builder, 'value', None)


def display_body(payload: bytes, secrets: tuple[str, ...]) -> tuple[ProbeText, dict]:
    oversized = len(payload) > PROBE_READ_BYTES
    base = ProbeText(truncated=oversized)
    try:
        value = _complete_prefix(payload[:PROBE_READ_BYTES]) if oversized else json.loads(payload)
    except (ValueError, UnicodeError, RecursionError):
        if not secrets or not payload:
            return base, {}
        try:
            text = payload.decode('utf-8')
        except UnicodeError:
            return base, {}
        # Never render a partial/invalid JSON document or unsolicited event stream as prose.
        if text.lstrip().startswith(('{', '[', 'event:', 'data:')) or private_text(text, secrets):
            text = REDACTED
        text, cut = _clip((redact_untrusted_text(text),))
        return replace(base, body=text, body_format='text', truncated=cut), {}
    obj = value if isinstance(value, dict) else {}
    if not secrets or (oversized and value is None):
        return base, obj
    try:
        rendered, cut = _clip(json.JSONEncoder(ensure_ascii=False, indent=2, allow_nan=False).iterencode(_scrub(value, secrets)))
    except (ValueError, RecursionError):
        return base, obj
    return replace(base, body=rendered, body_format='json', truncated=oversized or cut), obj
