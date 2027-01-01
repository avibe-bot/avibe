"""Shared evidence for whether a turn crossed the native dispatch boundary."""

from __future__ import annotations

from typing import Any, Optional


DISPATCH_PHASE_KEY = "agent_dispatch_phase"
DISPATCH_EVIDENCE_KEY = "agent_dispatch_evidence"
DISPATCH_PHASE_PREWRITE = "prewrite"
DISPATCH_PHASE_ATTEMPTING = "attempting"
DISPATCH_PREWRITE_USER_STOP_KEY = "prewrite_user_stop"
DISPATCH_PREWRITE_PERSON_STOP_KEY = "prewrite_person_stop"


def set_dispatch_phase(
    context: Any,
    phase: str,
    *,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = dict(getattr(context, "platform_specific", None) or {})
    current = payload.get(DISPATCH_EVIDENCE_KEY)
    if evidence is None:
        evidence = current if isinstance(current, dict) else {}
    evidence["phase"] = phase
    payload[DISPATCH_EVIDENCE_KEY] = evidence
    payload[DISPATCH_PHASE_KEY] = phase
    context.platform_specific = payload
    return evidence


def backend_dispatch_attempted(context: Any) -> Optional[bool]:
    payload = getattr(context, "platform_specific", None) or {}
    evidence = payload.get(DISPATCH_EVIDENCE_KEY)
    phase = str(
        (evidence.get("phase") if isinstance(evidence, dict) else None)
        or payload.get(DISPATCH_PHASE_KEY)
        or ""
    )
    if phase == DISPATCH_PHASE_PREWRITE:
        return False
    if phase == DISPATCH_PHASE_ATTEMPTING:
        return True
    return None


def mark_prewrite_user_stop(context: Any, *, person: bool = False) -> None:
    """Publish user-Stop intent to the adapter before canceling its task."""

    payload = dict(getattr(context, "platform_specific", None) or {})
    evidence = payload.get(DISPATCH_EVIDENCE_KEY)
    if not isinstance(evidence, dict):
        evidence = {}
        payload[DISPATCH_EVIDENCE_KEY] = evidence
    context.platform_specific = payload
    evidence[DISPATCH_PREWRITE_USER_STOP_KEY] = True
    evidence[DISPATCH_PREWRITE_PERSON_STOP_KEY] = person


def claim_prewrite_stop_receipt(context: Any) -> bool | None:
    """None outside prewrite Stop; only the first cleanup of a person's Stop owes a receipt."""
    evidence = (getattr(context, "platform_specific", None) or {}).get(DISPATCH_EVIDENCE_KEY)
    if not isinstance(evidence, dict) or evidence.get(DISPATCH_PREWRITE_USER_STOP_KEY) is not True:
        return None
    return evidence.pop(DISPATCH_PREWRITE_PERSON_STOP_KEY, False) is True


def prewrite_user_stop_requested(context: Any) -> bool:
    """Return whether the shared Turn owner canceled this prewrite task for Stop."""

    payload = getattr(context, "platform_specific", None) or {}
    evidence = payload.get(DISPATCH_EVIDENCE_KEY)
    return bool(
        isinstance(evidence, dict)
        and evidence.get(DISPATCH_PREWRITE_USER_STOP_KEY) is True
    )


def mark_backend_dispatch_attempted(context: Any) -> None:
    """Record the boundary immediately before an adapter's native write."""

    set_dispatch_phase(context, DISPATCH_PHASE_ATTEMPTING)


def mark_prewrite_recovery_required(context: Any, reason: str, *, until_a_model: bool = False) -> None:
    """Retain a definitive startup failure for an explicit user retry.

    ``until_a_model``: nothing is wrong but that its chat has no model. It goes by itself once there is one.
    """

    if backend_dispatch_attempted(context) is not False:
        return
    evidence = set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
    evidence["failure"] = {
        "reason": reason, "requires_explicit_retry": True, **({"until_a_model": True} if until_a_model else {}),
    }


def mark_prewrite_input_retired(context: Any, reason: str, *, unsent: bool = False) -> None:
    """Retire a definitive startup failure's input where nothing can retry it.

    A chat app has no Retry: a held input would wait at the head of the session's
    queue, and every later message behind it, until someone retried it elsewhere.
    ``unsent`` leaves a message written in the Workbench standing there as not sent, to be sent again.
    """

    if backend_dispatch_attempted(context) is not False:
        return
    evidence = set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
    evidence["failure"] = {"reason": reason, "retire_input": True, **({"unsent": True} if unsent else {})}


def prewrite_failure_evidence(context: Any) -> dict[str, Any]:
    """Copy adapter-owned failure evidence into the durable start receipt."""

    if backend_dispatch_attempted(context) is not False:
        return {}
    payload = getattr(context, "platform_specific", None) or {}
    evidence = payload.get(DISPATCH_EVIDENCE_KEY)
    failure = evidence.get("failure") if isinstance(evidence, dict) else None
    return dict(failure) if isinstance(failure, dict) else {}
