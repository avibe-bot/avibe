"""The public, display-only result of one saved Source probe (never a routing input)."""

from core.handlers.model_hub.adapter import RawCallOutcome, RawOutcomeKind
from core.os_errors import format_os_errno
from vibe.i18n import t


_LOCAL_CREDENTIAL_ERRORS = {"auth_not_found", "auth_unavailable", "session_auth_unavailable"}


def provider_response(outcome: RawCallOutcome, elapsed_ms: int, language: str) -> dict:
    text = outcome.probe_text
    status = outcome.http_status
    stage = {
        RawOutcomeKind.SUCCESS: "success",
        RawOutcomeKind.HTTP_ERROR: "provider",
        RawOutcomeKind.PROTOCOL_ERROR: "parse",
        RawOutcomeKind.TIMEOUT: "timeout",
        RawOutcomeKind.NETWORK_ERROR: "network",
    }[outcome.kind]
    local = None
    if outcome.http_status == 503 and (
        outcome.error_code in _LOCAL_CREDENTIAL_ERRORS or outcome.error_type in _LOCAL_CREDENTIAL_ERRORS
        or (text and (
            text.error_type in _LOCAL_CREDENTIAL_ERRORS or
            text.error_message in {f"{code}: no auth available" for code in _LOCAL_CREDENTIAL_ERRORS}
        ))
    ):
        stage, status = "credential", None
        # A machine code or a sanitized engine message is evidence, not Avibe copy.
        local = (text.error_message if text else None) or next(
            code for code in (outcome.error_code, outcome.error_type, text.error_type if text else None)
            if code in _LOCAL_CREDENTIAL_ERRORS
        )
    elif outcome.kind is RawOutcomeKind.NETWORK_ERROR:
        if outcome.error_code == "engine_withdrawn" or (outcome.error_code == "engine_down" and status in {None, 400, 401}):
            stage, status = "engine", None
        local = format_os_errno(outcome.os_errno) or (text.error_message if text else None)
        if not local:
            local = t("modelHub.errors.engine_down" if stage == "engine" else "modelHub.errors.source_unreachable", language)
    elif outcome.kind is RawOutcomeKind.TIMEOUT:
        local = t("modelHub.errors.source_timeout", language)
    elif stage == "parse":
        local = t("modelHub.errors.upstream_protocol_error", language)
    return {
        "reached": status is not None,
        "http_status": status,
        "stage": stage,
        "error_type": text.error_type if text and stage == "provider" else None,
        "error_message": text.error_message if text and stage == "provider" else None,
        "reply_excerpt": text.reply_excerpt if text and stage == "success" else None,
        "local_error": local,
        "elapsed_ms": elapsed_ms,
    }
