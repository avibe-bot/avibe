"""Privacy checks shared by provider-body fields, reply excerpts and error messages."""
from __future__ import annotations

import html
import re
from urllib.parse import unquote

from core.handlers.model_hub.events import redact_untrusted_text

REDACTED = '[redacted]'
_FIELD = re.compile('[^a-z0-9]')
_PRIVATE_FIELD = re.compile(
    'auth|bearer|cookie|password|passwd|pwd|secret|credential|email|account|key|signature|token|header|request|'
    'session|billing|organization|customer|tenant|identity|(?:user|org|project|workspace|client)ids?$|'
    '^(?:sub|subject|org|project|workspace|user|users|username|login|id|ids|input|messages|contents|prompt|body|payload|arguments|data)$'
)
_TEXT = re.compile(
    r'@|[{}<>]|://|\b(?:authorization|cookie|bearer|basic\s+\S+|api[-_ ]?key|access[-_ ]?token|refresh[-_ ]?token|'
    r'session[-_ ]?id|account[-_ ]?id|user[-_ ]?id|organization[-_ ]?id)\b|'
    r'\b(?:acct|org|user|proj|sk|rk|pk|ghp|cred|sess|token)[-_]\S+|\b\d{6,}\b|'
    r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]', re.I,
)
_OPAQUE = re.compile(r'[A-Za-z0-9_+/=.-]{24,}')


def decoded(value: str) -> str | None:
    # Repeatedly encoded identifiers are no less private. Never publish a value
    # whose encodings we couldn't resolve in the bounded normalization budget.
    for _ in range(4):
        plain = html.unescape(unquote(value)) if '%' in value or '&' in value else value
        if plain == value:
            return plain
        value = plain
    return None


def private_field(name: object) -> bool:
    if not isinstance(name, str):
        return False
    plain = decoded(name)
    return plain is None or bool(_PRIVATE_FIELD.search(_FIELD.sub('', plain.lower())))


def private_text(value: str, secrets: tuple[str, ...]) -> bool:
    plain = decoded(value)
    return plain is None or any(s and (s in plain or s in value) for s in secrets) or bool(
        _TEXT.search(plain) or _OPAQUE.search(plain) or redact_untrusted_text(plain) != plain
    )


def header_record(value: dict) -> bool:
    return any(
        isinstance(k, str) and k.lower() in {'name', 'key', 'field', 'header', 'headername', 'header_name'}
        and private_field(v) for k, v in value.items()
    )
