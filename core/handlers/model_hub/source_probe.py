"""The public, display-only result of one saved Source probe (never a routing input)."""

from core.handlers.model_hub.adapter import RawCallOutcome, RawOutcomeKind
from core.os_errors import format_os_errno
from vibe.i18n import t


def provider_response(outcome: RawCallOutcome, elapsed_ms: int, language: str, source_label: str) -> dict:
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
    if text and text.credential_error:
        stage, status = "credential", None
        local = text.error_message or text.credential_error
    elif outcome.local_model_unregistered:
        stage, status = "engine", None
        local = t("modelHub.launch.model_unavailable", language, model=outcome.model_id, source=source_label)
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
        "body": text.body if text and status is not None else None,
        "body_format": text.body_format if text and status is not None else None,
        "truncated": bool(text and status is not None and text.truncated),
        "stage": stage,
        "error_type": text.error_type if text and stage == "provider" else None,
        "error_message": text.error_message if text and stage == "provider" else None,
        "reply_excerpt": text.reply_excerpt if text and stage == "success" else None,
        "local_error": local,
        "elapsed_ms": elapsed_ms,
    }
