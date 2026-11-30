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
    r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|'
    r'@|[{}<>]|://|\b(?:authorization|cookie|bearer|basic\s+\S+|api[-_ ]?key|access[-_ ]?token|refresh[-_ ]?token|'
    r'session[-_ ]?id|account[-_ ]?id|user[-_ ]?id|organization[-_ ]?id)\b|'
    r'\b(?:acct|org|user|proj|sk|rk|pk|ghp|cred|sess|token)[-_]\S+|\b\d{6,}\b|'
    r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]', re.I,
)
_OPAQUE = re.compile(r'[A-Za-z\d/+]{24,}={0,2}|\beyJ[\w-]+\.[\w-]+\.[\w-]+')
_LABEL = re.compile(r'(?<!\w)([a-z][a-z0-9_-]*(?:\s+ids?)?)\s*[:=]', re.I)


def opaque(value: str) -> bool:
    return any(
        token.startswith('eyJ') or re.fullmatch('[a-fA-F0-9]{24,}', token)
        or (any(c.isdigit() for c in token) and any(c.isalpha() for c in token))
        or (any(c.isupper() for c in token) and any(c.islower() for c in token))
        for token in _OPAQUE.findall(value)
    )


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
    return plain is None or http_header(plain) or bool(_PRIVATE_FIELD.search(_FIELD.sub('', plain.lower())))


def private_text(value: str, secrets: tuple[str, ...], *, allow_model_spelling: bool = False) -> bool:
    plain = decoded(value)
    if plain is None or any(s and (s in plain or s in value) for s in secrets):
        return True
    if any(private_field(label) for label in _LABEL.findall(plain)) or redact_untrusted_text(plain) != plain:
        return True
    # Only a selected public-model spelling can exclude its numeric date from
    # the generic identifier check; it cannot exempt a private prefix or identity.
    inspected = re.sub(r'(?<=-)\d{8}$', '', plain) if allow_model_spelling else plain
    return bool(_TEXT.search(inspected) or opaque(inspected))


def header_member(key: object, value: object) -> bool:
    if not isinstance(key, str) or not isinstance(value, str):
        return False
    field = _FIELD.sub('', key.lower())
    return field in {'name', 'key', 'field', 'header', 'headername'} and (
        field in {'header', 'headername'} or private_field(value) or http_header(value)
    )


def http_header(value: object) -> bool:
    return isinstance(value, str) and (value.lower() in {'location', 'host', 'forwarded', 'referer', 'origin'}
                                      or value.lower().startswith(('x-', 'sec-', 'proxy-', 'set-cookie', 'www-authenticate')))


def header_record(value: dict) -> bool:
    return any(header_member(k, v) for k, v in value.items())
