"""User-facing copy for the built-in agent's failures, named by the catalog.

``AgentError.kind`` is the engine's stable discriminator (loop-control.md section 6);
``AgentError.message`` is diagnostic detail and is never shown as display copy.
Every kind maps to one ``vibe/i18n`` key under ``vibeyAgent.error``.
"""

from __future__ import annotations

from typing import Any, Optional

from core.agent_core.agent.events import NAMED_ERROR_KINDS
from core.agent_core.ai._common import PROVIDER_SILENCE_TIMEOUT_S
from modules.agents.catalog import display_name_for_backend
from vibe.i18n import t as i18n_t

# Every named engine and provider kind (``NAMED_ERROR_KINDS``: C-2 error classification, C-3 run outcomes) has copy
# of its own; a contract test holds the two sets equal.
_KIND_KEYS: dict[str, str] = {
    "refusal": "refusal",
    "safety": "safety",
    "empty_response": "emptyResponse",
    "dependency_cancelled": "interrupted",
    "aborted": "interrupted",
    "overflow": "contextExhausted",
    "context_exhausted": "contextExhausted",
    # The newest unit alone cannot fit (C-9 section 8 d): starting over would not help, so the copy says what to do.
    "tool_output_too_large": "toolOutputTooLarge",
    "input_too_large": "inputTooLarge",
    "step_too_large": "stepTooLarge",
    "rate_limit": "rateLimit",
    "overloaded": "overloaded",
    "network": "network",
    "stalled": "stalled",
    "server": "server",
    # The provider's stream broke off before its terminal (Model Hub's own frame), not a run the user stopped.
    "interrupted": "streamInterrupted",
    "auth": "auth",
    "invalid_request": "invalidRequest",
    "thread_recovery_failed": "threadRecoveryFailed",
    # A provider failure C-2 could not classify: an unknown code, or an error frame no rule names.
    "unknown": "unclassified",
    "error": "modelError",
    # An explicit output-limit stop with no answer, or repeatedly truncated tools.
    "length": "outputLimit",
    # Tool calls under a stop reason that cannot carry them.
    "stop": "providerProtocol",
    "stream_cleanup": "internal",
    # A context row this build cannot read (a shape it no longer accepts): the session cannot continue.
    "TranscriptError": "historyUnreadable",
    # Model Hub could not route a later model call of the Turn. A refusal that explains itself (no Source, all cooling
    # down) shows its own copy first (``_preflight``); this names the rest instead of calling it an internal error.
    "ModelHubError": "modelHubRoute",
    # The loop refuses a route that declares no tool support before any request.
    "UnsupportedModelRoute": "toolsUnsupported",
    # A provider answer the canonical transcript cannot hold.
    "ProviderProtocolViolation": "providerProtocol",
}
# Run reasons that carry their own copy when no error event names a kind.
_REASON_KEYS: dict[str, str] = {
    "context_exhausted": "contextExhausted",
    "aborted": "interrupted",
}
# Whose copy says to start a new chat. A partner has one chat for good, so its own copy (``<key>Partner``) offers the
# reset, and its row the button (``RESET_ERROR_KINDS`` in ui/src/lib/botReset.ts).
RESET_HELPS = frozenset({"vibeyAgent.error.historyUnreadable"})


def error_key(
    kind: Optional[str], *, reason: Optional[str] = None, overflow_relieved: bool = False
) -> str:
    """The i18n key for an error kind, falling back to the run reason, then to generic copy.

    A kind outside ``NAMED_ERROR_KINDS`` names an exception the loop did not expect: an internal error.
    """
    if kind == "overflow" and overflow_relieved:
        return "vibeyAgent.error.streamInterrupted"
    name = _KIND_KEYS.get(kind or "")
    if name is None and kind and kind not in NAMED_ERROR_KINDS:
        name = "internal"
    name = name or _REASON_KEYS.get(reason or "") or "generic"
    return f"vibeyAgent.error.{name}"


_PROVIDER_ALIASES: dict[str, str] = {
    "claude": "Anthropic",
    "codex": "OpenAI",
    "google": "Google",
}
_PLATFORM_KEYS: dict[str, str] = {
    "slack": "harness.notice.platform.slack",
    "discord": "harness.notice.platform.discord",
    "telegram": "harness.notice.platform.telegram",
    "lark": "harness.notice.platform.lark",
    "feishu": "harness.notice.platform.lark",
    "wechat": "harness.notice.platform.wechat",
    "avibe": "harness.notice.platform.avibe",
}


def error_text(
    kind: Optional[str],
    lang: str,
    *,
    reason: Optional[str] = None,
    partner: bool = False,
    overflow_relieved: bool = False,
) -> str:
    key = error_key(kind, reason=reason, overflow_relieved=overflow_relieved)
    return i18n_t(
        f"{key}Partner" if partner and key in RESET_HELPS else key,
        lang,
        backend=display_name_for_backend("vibey"),
        minutes=f"{PROVIDER_SILENCE_TIMEOUT_S / 60:g}",
    )


def sender_text(kind: Optional[str], copy: str, lang: str) -> str:
    """The reason as whoever sent the work reads it: an Agent or, of a Task or a Watch, the user. For safety it also says what to
    do next, which the ``copy`` in the chat does not."""
    return i18n_t("vibeyAgent.error.safetyForSender", lang) if kind == "safety" else copy


def refusal_provider_label(provider: Optional[str], lang: str, *, source_name: Optional[str] = None) -> str:
    """Human-readable provider name using existing vendor labels and catalog fallback."""
    raw = (provider or "").strip()
    lower = raw.lower()
    if not raw or lower == "custom" or lower.startswith("endpoint:"):
        if isinstance(source_name, str) and source_name.strip():
            return source_name.strip()
        fallback = i18n_t("modelHub.events.sourceFallback", lang)
        return fallback[:1].upper() + fallback[1:] if fallback else fallback
    from vibe.model_hub_runtime.api_key_vendors import catalog_api_key_vendor_label

    return catalog_api_key_vendor_label(raw) or _PROVIDER_ALIASES.get(lower) or raw


def refusal_source_label(who: str, lang: str) -> str:
    """Display label for an external source identifier (platform only, never a sender name)."""
    raw = who.strip()
    key = _PLATFORM_KEYS.get(raw.lower())
    return i18n_t(key, lang) if key is not None else raw


def refusal_notice_text(notice: Any, lang: str, *, source_name: Optional[str] = None) -> str:
    """Localized copy for a core ``RefusalNotice`` (external source, own, or mixed further refusal)."""
    provider = refusal_provider_label(getattr(notice, "provider", None), lang, source_name=source_name)
    who = getattr(notice, "who", None)
    if isinstance(who, str) and who.strip():
        return i18n_t(
            "vibeyAgent.refusalNotice.other",
            lang,
            provider=provider,
            who=refusal_source_label(who, lang),
        )
    if getattr(notice, "plural", False):
        return i18n_t("vibeyAgent.refusalNotice.mixed", lang, provider=provider)
    return i18n_t("vibeyAgent.refusalNotice.own", lang, provider=provider)
