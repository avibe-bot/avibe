"""Canonical, engine-independent Model Hub error classification."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final, Literal, Mapping, Optional

from core.anthropic_thread_errors import THREAD_UNSUPPORTED

from .adapter import RawCallOutcome, RawOutcomeKind
from .claude_rate_limits import claude_subscription_reset

ResolutionAction = Literal["return", "surface", "refresh", "fallback"]
MachineErrorFamily = Literal["auth", "request", "server", "transient", "terminal"]
TerminalOutcomeCategory = Literal[
    "served",
    "request_nonfallback",
    "fallback_source",
    "upstream_protocol",
    "engine_down",
]
ResolutionReason = Literal[
    "quota_exhausted",
    "rate_limited",
    "server_error",
    "network",
    "credential_expired",
    "request_refused",
    "model_unavailable",
    "credential_revoked",
    "balance_exhausted",
    "account_banned",
    "plan_excludes_product",
    "spend_limit_reached",
    "unclassified_error",
]


@dataclass(frozen=True)
class SourceSettlementRule:
    """Authoritative source-state policy for one settled fallback reason."""

    status: Literal["cooldown", "needs_action", "error"]
    priority: int
    may_write_health: bool = True


# One strict authority order prevents late weaker verdicts from changing history.
SOURCE_SETTLEMENT_AUTHORITY: Mapping[str, SourceSettlementRule] = {
    "quota_exhausted": SourceSettlementRule("cooldown", 10),
    "rate_limited": SourceSettlementRule("cooldown", 10),
    "server_error": SourceSettlementRule("cooldown", 10),
    "network": SourceSettlementRule("cooldown", 10, may_write_health=False),
    "unclassified_error": SourceSettlementRule("error", 20),
    "credential_expired": SourceSettlementRule("needs_action", 30),
    "credential_revoked": SourceSettlementRule("needs_action", 30),
    "balance_exhausted": SourceSettlementRule("needs_action", 30),
    "account_banned": SourceSettlementRule("needs_action", 30),
    "plan_excludes_product": SourceSettlementRule("needs_action", 30),
    "spend_limit_reached": SourceSettlementRule("needs_action", 30),
}
_SOURCE_STATE_PRIORITY = {
    "active": 0,
    "standby": 0,
    **{rule.status: rule.priority for rule in SOURCE_SETTLEMENT_AUTHORITY.values()},
}


def source_settlement_rule(reason: str) -> SourceSettlementRule:
    try:
        return SOURCE_SETTLEMENT_AUTHORITY[reason]
    except KeyError as exc:
        raise ValueError(f"unknown source settlement reason: {reason}") from exc


def source_settlement_allowed(existing_status: str, reason: str) -> bool:
    """Return whether a settled reason may replace the persisted source state."""

    incoming = source_settlement_rule(reason)
    return incoming.priority >= _SOURCE_STATE_PRIORITY.get(existing_status, 0)


_SURFACE_PATTERNS = re.compile(
    r"(?:invalid[_ -]?(?:request|parameter)|validation[_ -]?error|context[_ -]?length|"
    r"unsupported[_ -]?(?:protocol|tool)|protocol[_ -]?(?:error|mismatch)|"
    r"tool[_ -]?(?:compat|choice|schema|use)|malformed[_ -]?(?:request|schema))",
    re.IGNORECASE,
)
_MODEL_SURFACE_PATTERNS = re.compile(
    r"(?:model[_ -]?(?:(?:is[_ -]?)?not[_ -]?(?:found|available|accessible)|"
    r"does[_ -]?not[_ -]?exist)|"
    r"unknown[_ -]?model|no[_ -]?such[_ -]?model|^invalid[_ -]?model(?:[_ -]?(?:id|name))?$)",
    re.IGNORECASE,
)
MODEL_UNAVAILABLE_CODES = frozenset({"model_not_found", "unknown_model"})
# The kind of a 404, as providers and relays spell it. It does not say what was not found.
_NOT_FOUND_KIND = re.compile(r"(?:resource[_ -]?)?not[_ -]?found(?:[_ -]?error)?")

# Providers and gateways that call a model they do not serve a bad request say so only in words. These are statements
# about the requested model (``\0``, its quotes taken off) that open the answer: neither a word such as "unsupported"
# near its name nor the person's own text, which a provider may quote further on.
_MODEL_MISSING_WORDS = re.compile(
    r"(?:(?:the )?(?:requested )?model:? |the )?\0(?: model)? (?:is |was )?(?:(?:not found|not exist|does not exist|cannot be resolved|"
    r"not supported (?:by any configured account|when using codex with a chatgpt account))\b|not a valid model(?: id)?\W*$)"
    r"|(?:no such|unknown|invalid|not found the|no available (?:channel|account)s? for) model:? \0(?:\W*$|[.,;(]| (?:or|under) )"
    r"|no endpoints found for \0\W*$"  # Not "... that support tool use": there the model is served.
)
# The whole answer of DeepSeek and Alibaba, SiliconFlow and Zhipu, which do not repeat the name.
_MODEL_MISSING_ANSWER = re.compile(
    r"model not exist\.?|model does not exist\. please check it carefully\.?|"
    r"(?:\[1211\]\[)?模型不存在，请检查模型代码。?(?:\](?:\[\w+\])?)?"
)

# Google's whole answer when its own server loses a request for a moment: it names nothing, and the same request is
# served seconds later. What is really missing there is named: "models/... is not found for API version ...".
_PASSING_NOT_FOUND = "requested entity was not found."


@dataclass(frozen=True)
class _MachineErrorRule:
    """One machine-code row, including the downstream status projection."""

    family: MachineErrorFamily
    upstream_visible: bool
    specificity: int
    action: ResolutionAction | None
    reason: ResolutionReason | None
    error_code: str | None
    cooldown_seconds: int
    downstream_status: int | None


# This table is the sole owner of machine-code specificity and projection.
_MACHINE_ERROR_TAXONOMY: Final[Mapping[str, _MachineErrorRule]] = {
    "permission_error": _MachineErrorRule("terminal", True, 100, "surface", None, "request_incompatible", 0, 403),
    "engine_down": _MachineErrorRule("terminal", False, 100, "surface", None, "engine_down", 0, 502),
    "engine_withdrawn": _MachineErrorRule("terminal", False, 100, "surface", None, "engine_withdrawn", 0, 503),
    "authentication_error": _MachineErrorRule("auth", True, 90, "refresh", None, None, 0, None),
    "invalid_api_key": _MachineErrorRule("auth", True, 90, "refresh", None, None, 0, None),
    "account_banned": _MachineErrorRule("auth", True, 90, "fallback", "account_banned", None, 0, None),
    **dict.fromkeys(
        ("api_key_revoked", "token_revoked", "access_token_revoked", "refresh_token_revoked", "credential_revoked"),
        _MachineErrorRule("auth", True, 95, "fallback", "credential_revoked", None, 0, None),
    ),
    "account_disabled": _MachineErrorRule("auth", True, 90, "fallback", "account_banned", None, 0, None),
    "account_suspended": _MachineErrorRule("auth", True, 90, "fallback", "account_banned", None, 0, None),
    "request_too_large": _MachineErrorRule("request", True, 80, "surface", None, "upstream_request_invalid", 0, 400),
    "invalid_parameter": _MachineErrorRule("request", True, 80, "surface", None, "upstream_request_invalid", 0, 400),
    "invalid_request_error": _MachineErrorRule(
        "request", True, 80, "surface", None, "upstream_request_invalid", 0, 400
    ),
    "validation_error": _MachineErrorRule("request", True, 80, "surface", None, "upstream_request_invalid", 0, 400),
    "context_length_exceeded": _MachineErrorRule(
        "request", True, 80, "surface", None, "upstream_request_invalid", 0, 400
    ),
    **dict.fromkeys(
        MODEL_UNAVAILABLE_CODES,
        _MachineErrorRule("request", True, 81, "surface", None, "upstream_request_invalid", 0, 400),
    ),
    "not_found_error": _MachineErrorRule("request", True, 80, "surface", None, "upstream_request_invalid", 0, 400),
    "rate_limit_error": _MachineErrorRule("transient", True, 80, "fallback", "rate_limited", None, 60, None),
    "rate_limit_exceeded": _MachineErrorRule("transient", True, 80, "fallback", "rate_limited", None, 60, None),
    "quota_exhausted": _MachineErrorRule("transient", True, 80, "fallback", "quota_exhausted", None, 300, None),
    "quota_exceeded": _MachineErrorRule("transient", True, 80, "fallback", "quota_exhausted", None, 300, None),
    "insufficient_quota": _MachineErrorRule("transient", True, 80, "fallback", "quota_exhausted", None, 300, None),
    # A ChatGPT subscription past its usage cap: a 429 whose envelope also names
    # the reset, which the engine client carries as retry advice.
    "usage_limit_reached": _MachineErrorRule("transient", True, 80, "fallback", "quota_exhausted", None, 300, None),
    "billing_error": _MachineErrorRule("transient", True, 80, "fallback", "balance_exhausted", None, 0, None),
    # A plan that does not include the product: Codex's 429 for a ChatGPT plan
    # without it, which only an upgrade ends (openai/codex api_bridge.rs).
    "usage_not_included": _MachineErrorRule("transient", True, 85, "fallback", "plan_excludes_product", None, 0, None),
    # OpenAI's billing 429s name their cause in the code, beside a type that may
    # be the generic insufficient_quota, so they outrank it. Its error-code guide
    # says retrying restores none of them: only credit, or a raised spend or
    # usage limit, does, so none is a cooldown.
    "credit_balance_exhausted": _MachineErrorRule("transient", True, 85, "fallback", "balance_exhausted", None, 0, None),
    "organization_spend_limit_exceeded": _MachineErrorRule(
        "transient", True, 85, "fallback", "spend_limit_reached", None, 0, None
    ),
    "project_spend_limit_exceeded": _MachineErrorRule(
        "transient", True, 85, "fallback", "spend_limit_reached", None, 0, None
    ),
    "organization_usage_limit_exceeded": _MachineErrorRule(
        "transient", True, 85, "fallback", "spend_limit_reached", None, 0, None
    ),
    "overloaded": _MachineErrorRule("transient", True, 80, "fallback", "server_error", None, 30, None),
    "overloaded_error": _MachineErrorRule("transient", True, 80, "fallback", "server_error", None, 30, None),
    "server_error": _MachineErrorRule("server", True, 70, "fallback", "server_error", None, 30, None),
    # CLIProxyAPI's Claude-shaped type for an upstream 504, and since v8 for a 408;
    # its OpenAI shape is type server_error with code request_timeout.
    "timeout_error": _MachineErrorRule("server", True, 70, "fallback", "server_error", None, 30, None),
    "internal_error": _MachineErrorRule("server", True, 70, "fallback", "server_error", None, 30, None),
    "api_error": _MachineErrorRule("server", True, 10, "fallback", "server_error", None, 30, None),
    "service_unavailable_error": _MachineErrorRule(
        "server", True, 70, "fallback", "server_error", None, 30, None
    ),
    "upstream_error": _MachineErrorRule("server", True, 70, "fallback", "server_error", None, 30, None),
}
MACHINE_ERROR_CODES: Final = frozenset(_MACHINE_ERROR_TAXONOMY)
UPSTREAM_MACHINE_ERROR_CODES: Final = frozenset(
    code for code, rule in _MACHINE_ERROR_TAXONOMY.items() if rule.upstream_visible
)
# Display-only facts are not routing rules (in particular, not 408 retry evidence).
UPSTREAM_POLICY_CODES: Final = frozenset({"misalignment_policy_violation"})
UPSTREAM_DIAGNOSTIC_CODES: Final = UPSTREAM_MACHINE_ERROR_CODES | UPSTREAM_POLICY_CODES
_QUOTA_PATTERNS = re.compile(
    r"(?:quota[_ -]?(?:exhausted|exceeded)|insufficient[_ -]?(?:quota|credits)|"
    r"billing[_ -]?(?:limit|exhausted)|usage[_ -]?limit|credit[_ -]?balance)",
    re.IGNORECASE,
)
_IN_FLIGHT_CREDIT_402_PATTERNS = re.compile(
    r"(?:in[- ]?flight\s+requests?[^.\n]{0,80}(?:settle|retry)|"
    r"(?:exceed|insufficient)[^.\n]{0,80}(?:credits?|balance)[^.\n]{0,80}in[- ]?flight|"
    r"openrouter_in_flight_budget)",
    re.IGNORECASE,
)
_REQUEST_CREDIT_CAP_402_PATTERNS = re.compile(
    r"(?:requires?\s+more\s+credits?,\s*or\s+fewer\s+max_tokens|"
    r"can\s+only\s+afford\s+\d+\s+tokens?)",
    re.IGNORECASE,
)
_CREDIT_EXHAUSTED_402_PATTERNS = re.compile(
    r"(?:insufficient[_ -]?(?:credits?|balance|funds)|"
    r"(?:out\s+of|no\s+(?:remaining\s+)?|not\s+enough|exceed(?:s|ed|ing)?\s+(?:your\s+)?(?:available\s+)?)\s*credits?|"
    r"credit[_ -]?balance\s+is\s+(?:too\s+low|exhausted|empty))",
    re.IGNORECASE,
)
_IN_FLIGHT_CREDIT_RETRY_DELAYS: Final[tuple[int, ...]] = (2, 4, 8, 16, 30)
_DROPPED_STREAM_RETRY_DELAYS: Final[tuple[int, ...]] = (1, 2, 4, 8, 16, 30)


@dataclass(frozen=True)
class ResolutionDecision:
    action: ResolutionAction
    reason: Optional[ResolutionReason] = None
    error_code: Optional[str] = None
    cooldown_seconds: int = 0
    downstream_status: int | None = None
    # Derived upstream advice only; no header values cross classification.
    retry_at: datetime | None = None
    # Optional shorter backoff sequence for transient in-flight credit limits.
    retry_delays: tuple[int, ...] | None = None
    # False keeps transient recovery in memory without persisting Source cooldown state.
    write_health: bool = True


_TERMINAL_OUTCOME_CATEGORIES: Mapping[
    tuple[ResolutionAction, RawOutcomeKind, bool],
    TerminalOutcomeCategory,
] = {
    ("return", RawOutcomeKind.SUCCESS, False): "served",
    ("surface", RawOutcomeKind.HTTP_ERROR, False): "request_nonfallback",
    ("surface", RawOutcomeKind.PROTOCOL_ERROR, False): "upstream_protocol",
    ("surface", RawOutcomeKind.NETWORK_ERROR, False): "engine_down",
    ("surface", RawOutcomeKind.HTTP_ERROR, True): "fallback_source",
    ("surface", RawOutcomeKind.NETWORK_ERROR, True): "fallback_source",
    ("surface", RawOutcomeKind.TIMEOUT, True): "fallback_source",
}


def terminal_outcome_category(
    outcome: RawCallOutcome,
    decision: ResolutionDecision,
) -> TerminalOutcomeCategory:
    """Select a terminal row from positive classification facts only."""

    key = (decision.action, outcome.kind, decision.reason is not None)
    try:
        return _TERMINAL_OUTCOME_CATEGORIES[key]
    except KeyError as exc:
        raise AssertionError("unclassified terminal outcome") from exc


def _error_text(outcome: RawCallOutcome) -> str:
    # Machine codes only. ``redacted_message`` is the engine client's own account
    # of how the call ended, not upstream text, so its wording must not decide a
    # class: "upstream returned a protocol error event" once read as a rejected
    # request.
    return " ".join(machine_error_codes(outcome))


def machine_error_codes(outcome: RawCallOutcome) -> tuple[str, ...]:
    """Collect and rank every raw machine-code candidate by the authority table."""

    def specificity(value: str) -> int:
        row = _MACHINE_ERROR_TAXONOMY.get(value)
        return row.specificity if row is not None else -1

    raw_values = (*outcome.error_candidates, outcome.error_type, outcome.error_code)
    candidates = {value.strip().lower() for value in raw_values if isinstance(value, str) and value.strip()}
    return tuple(
        sorted(
            candidates,
            key=lambda value: (-specificity(value), value),
        )
    )


def names_model_refusal(outcome: RawCallOutcome) -> bool:
    """Whether the upstream says it does not serve the requested model: a code naming it, or a 404 not_found_error."""

    return machine_codes_name_model(outcome) or (
        outcome.http_status == 404
        and any(_NOT_FOUND_KIND.fullmatch(code) for code in machine_error_codes(outcome))
    )


def _words_say_the_model_is_missing(outcome: RawCallOutcome) -> bool:
    """Whether a request error states in words that this very model is not served, and no code of it says otherwise."""

    if outcome.http_status not in (400, 404, 422) or not all(
        code in ("invalid_request_error", "invalidparameter") or code.isdigit() or _NOT_FOUND_KIND.fullmatch(code)
        for code in machine_error_codes(outcome)
    ):
        return False
    said = " ".join(re.sub("[\"'`“”‘’\0]", "", outcome.upstream_detail or "").casefold().split())
    if _MODEL_MISSING_ANSWER.fullmatch(said):
        return True
    model = re.escape((outcome.model_id or "").casefold())
    # The name as a whole: not the "gpt-5" in "gpt-5.2", nor the free variant "...:free" of it.
    return bool(model) and bool(_MODEL_MISSING_WORDS.match(re.sub(rf"(?<![\w./:-]){model}(?![\w/:-]|\.\w)", "\0", said)))


def _model_is_what_was_not_found(outcome: RawCallOutcome) -> bool:
    """A 404 can also mean a file, a container, a thread or an earlier response, and says so in a code of its own or
    only in its text. It means the model when nothing but "not found" is coded and the text names this very model."""

    codes = machine_error_codes(outcome)
    return (
        outcome.http_status == 404 and bool(codes) and all(_NOT_FOUND_KIND.fullmatch(code) for code in codes)
        and bool(outcome.model_id) and outcome.model_id.casefold() in (outcome.upstream_detail or "").casefold()
    )


def _is_passing_not_found(outcome: RawCallOutcome) -> bool:
    return (
        outcome.kind is RawOutcomeKind.HTTP_ERROR and outcome.http_status == 404 and not outcome.stream_started
        and all(
            code in ("404", "invalid_request_error") or _NOT_FOUND_KIND.fullmatch(code)
            for code in machine_error_codes(outcome)
        )
        and (outcome.upstream_detail or "").strip().casefold() == _PASSING_NOT_FOUND
    )


def machine_codes_name_model(outcome: RawCallOutcome) -> bool:
    """Whether a machine code itself names the model as not served (``model_not_found``, ``unknown_model``)."""

    return any(_MODEL_SURFACE_PATTERNS.search(code) for code in machine_error_codes(outcome))


def _status_clears_request(http_status: int | None) -> bool:
    """Whether the status itself says the call failed for a reason other than the request.

    A timeout (408), a rate or quota limit (429) and a server or gateway failure
    (5xx) are the server's own account of why it did not serve the call. A
    request-family code beside one contradicts it rather than refining it:
    relays wrap their own timeouts and stalls in ``invalid_request_error``
    (#2260), so that code cannot show that no Source could serve the request.
    """

    return http_status in (408, 429) or (http_status is not None and 500 <= http_status <= 599)


def _classify_credit_402(outcome: RawCallOutcome) -> ResolutionDecision | None:
    """Classify an explicit credit/payment HTTP 402 from bounded upstream text.

    Opaque 402 bodies (HTML, empty envelopes, unrecognized proxy text) return
    None so they keep the MH-ROUTING-016 request-scoped surface path without
    poisoning Source health.
    """

    if outcome.kind != RawOutcomeKind.HTTP_ERROR or outcome.http_status != 402:
        return None
    detail = (outcome.upstream_detail or "").strip()
    if not detail:
        return None
    if _IN_FLIGHT_CREDIT_402_PATTERNS.search(detail):
        return ResolutionDecision(
            "fallback",
            reason="rate_limited",
            cooldown_seconds=_IN_FLIGHT_CREDIT_RETRY_DELAYS[0],
            retry_delays=_IN_FLIGHT_CREDIT_RETRY_DELAYS,
            write_health=False,
        )
    if _REQUEST_CREDIT_CAP_402_PATTERNS.search(detail):
        return ResolutionDecision("fallback", reason="request_refused", downstream_status=400)
    if _CREDIT_EXHAUSTED_402_PATTERNS.search(detail):
        return ResolutionDecision("fallback", reason="balance_exhausted")
    return None


def _classify_unstreamed(
    outcome: RawCallOutcome,
    *,
    refresh_attempted: bool = False,
) -> ResolutionDecision:
    if (
        outcome.kind is RawOutcomeKind.HTTP_ERROR
        and not outcome.stream_started
        and dict(outcome.thread_error_fields).get("error_code") == THREAD_UNSUPPORTED
    ):
        return ResolutionDecision("surface", error_code="upstream_request_invalid", downstream_status=400)
    if outcome.local_model_unregistered and outcome.engine_still_starting:
        return ResolutionDecision("fallback", reason="network", cooldown_seconds=30)  # Out of reach for now, not missing.
    if outcome.local_model_unregistered:
        return ResolutionDecision("fallback", reason="model_unavailable", downstream_status=400)
    credit_402 = _classify_credit_402(outcome)
    clears_request = _status_clears_request(outcome.http_status) or credit_402 is not None
    # Signed machine-code rows precede every transport and status heuristic,
    # except that a status clearing the request outranks the request family.
    before_output = outcome.kind is RawOutcomeKind.HTTP_ERROR and not outcome.stream_started
    unoffered = before_output and (
        machine_codes_name_model(outcome) or _model_is_what_was_not_found(outcome) or _words_say_the_model_is_missing(outcome)
    )
    for code in machine_error_codes(outcome):
        machine_row = _MACHINE_ERROR_TAXONOMY.get(code)
        if machine_row is None:
            continue
        # A typed refusal names this model on this hop even behind a relay's
        # generic status/type. Prose and a generic not_found_error do not.
        if (before_output and code in MODEL_UNAVAILABLE_CODES) or (unoffered and machine_row.family == "request"):
            return ResolutionDecision("fallback", reason="model_unavailable", downstream_status=400)
        if code == "unknown_model" and outcome.stream_started:
            # This spelling previously used the model-pattern terminal path.
            continue
        if clears_request and machine_row.family == "request":
            continue
        if machine_row.action is not None:
            if machine_row.action == "refresh" and refresh_attempted:
                return ResolutionDecision(
                    "fallback",
                    reason="credential_expired",
                )
            return ResolutionDecision(
                machine_row.action,
                reason=machine_row.reason,
                error_code=machine_row.error_code,
                cooldown_seconds=machine_row.cooldown_seconds,
                downstream_status=machine_row.downstream_status,
            )

    if outcome.kind in {RawOutcomeKind.NETWORK_ERROR, RawOutcomeKind.TIMEOUT}:
        return ResolutionDecision("fallback", reason="network", cooldown_seconds=30)
    if outcome.kind == RawOutcomeKind.PROTOCOL_ERROR:
        return ResolutionDecision("surface", error_code="upstream_protocol_error")

    if outcome.http_status == 401:
        if refresh_attempted:
            return ResolutionDecision(
                "fallback",
                reason="credential_expired",
            )
        return ResolutionDecision("refresh")

    # A forbidden request says nothing about the grant. Only the closed rows
    # above can establish a Source-wide cause from a provider 403.
    if outcome.http_status == 403:
        return ResolutionDecision("fallback", reason="request_refused", downstream_status=400)

    if unoffered:
        return ResolutionDecision("fallback", reason="model_unavailable", downstream_status=400)

    error_text = _error_text(outcome)
    if not clears_request and (_SURFACE_PATTERNS.search(error_text) or names_model_refusal(outcome)):
        return ResolutionDecision("surface", error_code="upstream_request_invalid")

    if _QUOTA_PATTERNS.search(error_text):
        return ResolutionDecision(
            "fallback",
            reason="quota_exhausted",
            cooldown_seconds=300,
        )
    if outcome.http_status == 429:
        return ResolutionDecision(
            "fallback",
            reason="rate_limited",
            cooldown_seconds=60,
        )
    if credit_402 is not None:
        return credit_402
    if (
        outcome.kind == RawOutcomeKind.HTTP_ERROR
        and outcome.http_status is not None and 400 <= outcome.http_status < 500
        and not (
            outcome.http_status == 408
            and any(code in MACHINE_ERROR_CODES for code in machine_error_codes(outcome))
        )
    ):
        # An opaque 4xx rejects this request, not every model on the Source.
        # Auth/limit statuses and recognized machine codes were handled above.
        # Keep the established 408 + recognized request-code timeout policy;
        # an unreadable 408 (or 402) alone does not justify Source-wide state.
        return ResolutionDecision("surface", error_code="upstream_request_invalid", downstream_status=400)
    if outcome.http_status == 408 or (outcome.http_status is not None and 500 <= outcome.http_status < 600):
        return ResolutionDecision(
            "fallback",
            reason="server_error",
            cooldown_seconds=30,
        )
    return ResolutionDecision("fallback", reason="unclassified_error")


def classify_outcome(
    outcome: RawCallOutcome,
    *,
    refresh_attempted: bool = False,
    inventory_member: bool = True,
) -> ResolutionDecision:
    """Apply the signed taxonomy using the hop's admission-time inventory fact."""

    if outcome.kind == RawOutcomeKind.SUCCESS:
        return ResolutionDecision("return")

    decision = _classify_unstreamed(
        outcome,
        refresh_attempted=refresh_attempted,
    )
    if (
        not inventory_member
        and outcome.kind is RawOutcomeKind.HTTP_ERROR
        and outcome.http_status is not None and 500 <= outcome.http_status <= 599
        and decision.reason == "server_error"
    ):
        # An explicit unknown target has no supply evidence to retry against.
        # Its refusal cannot establish a provider-wide outage, even when a
        # relay encodes a model refusal as a server error. Named auth/quota
        # failures retain their taxonomy; actual transport failures do too.
        return ResolutionDecision("surface", error_code="upstream_request_invalid", downstream_status=400)
    if inventory_member and decision.action == "surface" and _is_passing_not_found(outcome):
        # The Source lists the model, so this is a fault of the moment and says nothing about the Source.
        return ResolutionDecision(
            "fallback",
            reason="server_error",
            cooldown_seconds=_DROPPED_STREAM_RETRY_DELAYS[0],
            retry_delays=_DROPPED_STREAM_RETRY_DELAYS,
            write_health=False,
        )
    if decision.reason == "server_error" and outcome.dropped_stream:
        # A dropped connection is not a provider outage: rest the Source only as after any other lost
        # connection, briefly before output and not at all after it (``_settle_fallback_source``).
        decision = replace(
            decision,
            cooldown_seconds=_DROPPED_STREAM_RETRY_DELAYS[0],
            retry_delays=_DROPPED_STREAM_RETRY_DELAYS,
            write_health=False,
        )
    if decision.reason == "rate_limited":
        retry_at = claude_subscription_reset(outcome)
        if retry_at is not None:
            decision = replace(decision, reason="quota_exhausted", cooldown_seconds=300, retry_at=retry_at)
    if not outcome.stream_started:
        return decision
    if decision.error_code == "engine_withdrawn":
        # Another engine can serve in a moment. To the caller this is a connection that broke, and Vibey asks again.
        return replace(decision, error_code="stream_interrupted")
    # Output already reached the caller, so replay is terminal. Retain a
    # fallback-class Source reason for settlement before the terminal response.
    if decision.action == "fallback":
        return replace(
            decision,
            action="surface",
            error_code="stream_interrupted",
        )
    if decision.action == "refresh":
        # Credential capability belongs to the service boundary. Preserve the
        # refresh fact until that boundary can inspect the exact credential.
        return decision
    return decision
