"""Closed Anthropic thread error fields, shared by the engine and the adapter."""

import json
import re

THREAD_UNSUPPORTED = "thread_unsupported_request"
THREAD_FIELDS_DIFFER = "thread_fields_differ"
THREAD_RECOVERY_HEADER = "x-avibe-plain-thread-recovery"
_RESEND_PLAIN = re.compile(
    r"(?:thread:\s*)?no account in this group can serve message threads\.\s*"
    r"send the full conversation without thread\.?",
    re.IGNORECASE,
)
_FIELDS_DIFFER = re.compile(
    r"(?:thread:\s*)?these fields differ from the request that created the thread(?:[:\s]|$)",
    re.IGNORECASE,
)

_CODES = frozenset(
    {
        "thread_not_found",
        "thread_fingerprint_mismatch",
        "thread_already_continued",
        "thread_continue_in_flight",
        THREAD_UNSUPPORTED,
        THREAD_FIELDS_DIFFER,
    }
)
_TYPES = frozenset(
    {
        "invalid_request_error",
        "api_error",
        "not_found_error",
        "authentication_error",
        "permission_error",
        "rate_limit_error",
        "overloaded_error",
        "request_too_large",
    }
)


def thread_error_fields(
    status: int | None, body: str | bytes, *, hub: bool = False, message: str | None = None
) -> dict[str, str]:
    if status not in (400, 404):
        return {}
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        error = {}
    details = error.get("details")
    details = details if isinstance(details, dict) else {}
    code = details.get("error_code")
    kind = details.get("upstream_error_type", error.get("type")) if hub else error.get("type")
    fields = {}
    if isinstance(code, str):
        fields["error_code"] = code if code in _CODES else "other"
    if isinstance(kind, str):
        fields["error_type"] = kind if kind in _TYPES else "other"
    # Only the local gateway's closed receipt is authoritative on that hop.
    # On a direct/upstream response, admit the known code or the exact refusal
    # and resend instruction, not an arbitrary occurrence of the word "thread".
    if not hub:
        text = error.get("message") or message
        if not isinstance(text, str):
            text = body.decode(errors="replace") if isinstance(body, bytes) else body
        if error.get("code") == THREAD_UNSUPPORTED or _RESEND_PLAIN.fullmatch(text.strip()):
            fields["error_code"] = THREAD_UNSUPPORTED
        elif _FIELDS_DIFFER.search(text):
            fields["error_code"] = THREAD_FIELDS_DIFFER
    return fields
