"""Shared representation for authoritative backend terminal failures."""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import replace
from inspect import Parameter, signature
from typing import Any

from core.agent_output import AgentError, TurnEnd, TurnOutcome, emit_output
from core.delivery_evidence import (
    ACK_EVIDENCE_DELIVERY_ONLY,
    ACK_EVIDENCE_RECEIPT,
    DeliveryEvidence,
)
from core.delivery_target import routed_delivery_context
from core.folder_health import FolderTimeout
from core.message_output import MessageOutput, terminal_output_for, terminal_turn_output
from core.native_dispatch_phase import (
    backend_dispatch_attempted,
    mark_prewrite_input_retired,
    mark_prewrite_recovery_required,
    prewrite_failure_evidence,
)
from storage.agent_session_rows import is_bot_session, is_bot_session_id
from vibe.i18n import t as i18n_t
from vibe.message_types import spec_for

logger = logging.getLogger(__name__)
BACKEND_FAILURE_EVENT = "backend_failure"
#: ``failure_next_step`` of a notice whose Agent cannot run (disabled, deleted, or its
#: backend unavailable): the Workbench offers to move the session to Vibey and run the
#: failed input there (``continue_on_backend`` on the notice's Retry).
CONTINUE_ON_VIBEY_NEXT_STEP = "continue_on_vibey"


def output_with_next_step(request: Any, next_step: str) -> MessageOutput:
    """The terminal output of a failure notice that names ``next_step`` as data."""

    terminal = terminal_output_for(request) if request is not None else terminal_turn_output()
    return replace(terminal, metadata={**terminal.metadata, "failure_next_step": next_step})


def is_backend_failure_notification(message_type: str | None, metadata: Any) -> bool:
    """Whether a persisted message is the visible half of a terminal failure."""

    normalized_type = str(message_type or "").strip()
    event = metadata.get("event") if isinstance(metadata, dict) else None
    return (
        event == BACKEND_FAILURE_EVENT
        and event in spec_for(normalized_type)["terminalWhenEvents"]
    )


def private_diagnostic(context: Any, turn_id: str | None = None) -> bool:
    """Auth recovery and ordinary errors can both quote a private input, even before a steer receipt."""
    from storage import message_deliveries as store
    from storage.db import get_cached_sqlite_engine

    spec = getattr(context, 'platform_specific', None) or {}
    if str(spec.get('delivery_id') or '').startswith(store.TOPIC_INPUT):
        return True
    tid = turn_id or spec.get('turn_token')
    target = spec.get('agent_session_target')
    sid = spec.get('agent_session_id') or (target.get('id') if isinstance(target, dict) else None)
    candidate = sid or spec.get('workbench_session_id') or getattr(context, 'channel_id', None)
    if not tid or not candidate:
        return False
    with get_cached_sqlite_engine().connect() as conn:
        if not is_bot_session(conn, candidate):
            return False
        return any(row.get('room_id') for row in store.deliveries_for_turn(conn, tid))


def _terminal_output(request: Any, output: MessageOutput | None) -> MessageOutput:
    if output is not None:
        return output
    if request is not None:
        return terminal_output_for(request)
    return terminal_turn_output()


def harness_run_identity(context: Any, request: Any) -> str:
    """The Run id proving that this Turn was entered through Harness, if any."""

    for source in (getattr(request, "context", None), context):
        payload = getattr(source, "platform_specific", None) or {}
        identity = str(payload.get("task_execution_id") or "").strip()
        if identity:
            return identity
        accepted = payload.get("accepted_agent_run_ids")
        if isinstance(accepted, list):
            for value in accepted:
                identity = str(value or "").strip()
                if identity:
                    return identity
    return ""


def harness_failure_origin_run_id(context: Any, request: Any = None) -> str | None:
    """The Run whose failure Harness routes instead of this Turn's conversation reporting it.

    A Run attached to an interactive Turn does not make it a Task/Watch Turn.
    Use the dispatch that started the Turn, not merely its accepted Run ids.
    """

    source = getattr(request, "context", None) or context
    payload = getattr(source, "platform_specific", None) or {}
    trigger = payload.get("task_trigger_kind")
    if (
        trigger in {"scheduled", "watch"}
        or payload.get("source_kind") == "harness_failure_report"
        # A legacy command Task's on-failure Agent was dispatched as a hook;
        # an ordinary hook send has no owning definition.
        or (trigger == "hook" and bool(payload.get("task_definition_id")))
    ):
        return str(payload.get("task_execution_id") or "").strip() or None
    return None


async def dispatcher_owns_failure(context: Any, request: Any = None) -> bool:
    """Only silence a live dialog on positive evidence of its initiating dispatch."""
    from storage.session_delegations import dispatch_failure_origin

    source = getattr(request, "context", None) or context
    spec = getattr(source, "platform_specific", None) or {}
    run_id = spec.get("task_execution_id")
    turn_id = spec.get("turn_token")
    target = spec.get("agent_session_id")
    if not (spec.get("task_trigger_kind") == "agent_run" and run_id and target and turn_id):
        return False
    try:
        return await asyncio.to_thread(
            dispatch_failure_origin, turn_id, target, prewrite=backend_dispatch_attempted(source) is False,
        ) == run_id
    except Exception:
        logger.warning("Cannot prove failure ownership for Turn=%s", turn_id, exc_info=True)
        return False


def _dispatcher_owns_failed_start(context: Any, request: Any) -> bool:
    """Use the initiating Run's reserved sender, never a Run attached to another Turn.

    Capture positive pre-write evidence here: the durable Turn may still be
    starting when the Run settles. Sync reserves the same route as async but
    only arms a callback on detach.
    """
    source = getattr(request, "context", None) or context
    spec = getattr(source, "platform_specific", None) or {}
    sender = str(spec.get("source_actor") or "").strip()
    target = str(spec.get("agent_session_id") or "").strip()
    return bool(
        spec.get("task_trigger_kind") == "agent_run"
        and spec.get("task_execution_id")
        and spec.get("source_kind") == "agent"
        and sender and sender == spec.get("callback_session_id")
        and target and target != sender
        and not is_bot_session_id(target)
        and backend_dispatch_attempted(source) is False
    )


def _turn_failure_identity(context: Any, request: Any) -> str:
    """Stable user-visible failure identity shared by every Run in one Turn."""

    for source in (getattr(request, "context", None), context):
        payload = getattr(source, "platform_specific", None) or {}
        identity = str(payload.get("turn_token") or "").strip()
        if identity:
            return f"turn:{identity}"
    return ""


def _failure_identity(
    context: Any,
    request: Any,
    explicit_id: str | None,
    *,
    authoritative: bool = False,
) -> str:
    identity = str(explicit_id or "").strip()
    # An AUTHORITATIVE id is one the caller derived from the durable run row — the
    # owed-notice drain's. It wins outright, which is what keeps a D1 interruption
    # notice (``interrupt:{run}:{reason}``) from collapsing into the ordinary
    # notice for the same execution.
    if identity and authoritative:
        return identity

    # A Harness failure is user-visible once per TURN, whichever backend reported
    # it and however many Runs that Turn accepted. Codex and OpenCode pass their
    # own turn/message/session ids at five call sites, so the durable turn token is
    # the shared identity both the live notification and every linked Run can carry.
    # Legacy callers without a turn token still fall back to the Harness Run id.
    #
    # Outside Harness, keep a backend's own id unless it is the bare Turn
    # token. Shutdown and restart must name that same Turn alike.
    turn_identity = _turn_failure_identity(context, request)
    harness_identity = harness_run_identity(context, request)
    if harness_identity:
        return turn_identity or harness_identity

    if identity:
        return turn_identity if turn_identity == f"turn:{identity}" else identity

    for source in (getattr(request, "context", None), context):
        payload = getattr(source, "platform_specific", None) or {}
        for key in (
            "task_execution_id",
            "turn_token",
            "agent_runtime_turn_token",
        ):
            identity = str(payload.get(key) or "").strip()
            if identity:
                return turn_identity if key == "turn_token" else identity

    if request is not None:
        identity = str(getattr(request, "_backend_failure_id", "") or "").strip()
        if not identity:
            identity = uuid.uuid4().hex
            setattr(request, "_backend_failure_id", identity)
        return identity
    return uuid.uuid4().hex


def _failure_texts(backend_name: str, diagnostic: Any, display_text: Any) -> tuple[str, str]:
    """The diagnostic and the user-visible body, for the live path and the replay.

    Shared so a replayed notice cannot drift from the notice the live path would
    have shown for the same failure: same fallback when a backend supplies no
    display text, same fallback when it supplies no diagnostic either.
    """

    error = str(diagnostic or "").strip() or f"{backend_name} backend failed"
    visible = str(display_text or "").strip() or error
    return error, visible


def _controller_language(controller: Any) -> str:
    return str(getattr(getattr(controller, "config", None), "language", "en") or "en")


def _model_hub_failure(
    controller: Any, context: Any, request: Any, backend: str
) -> tuple[str | None, str | None, Any] | None:
    """Render exact live Hub evidence, never parse a native exception wrapper.

    The registry owns ambiguity, pending-request, and Stop guards. Without that
    evidence the original backend error remains authoritative; an earlier source
    outage must not disguise an unrelated native/tool failure.
    """

    from core.handlers.model_hub.provenance import (
        TurnOutcomeProjectionInput,
        render_turn_outcome_copy,
    )

    gateway = getattr(controller, "model_hub_turn_gateway", None)
    registry = getattr(gateway, "correlation", None)
    project = getattr(registry, "terminal_projection", None)
    if not callable(project):
        return None
    for source in (getattr(request, "context", None), context):
        payload = getattr(source, "platform_specific", None) or {}
        turn_id = payload.get("turn_token")
        if not isinstance(turn_id, str) or not turn_id.strip():
            continue
        projection = project(turn_id.strip(), backend=backend)
        if not isinstance(projection, TurnOutcomeProjectionInput):
            continue
        return (
            render_turn_outcome_copy(projection, _controller_language(controller), include_reset_time=False),
            projection.local_error_detail,
            projection,
        )
    return None


def refused_by_model_hub(controller: Any, context: Any, backend: str) -> bool:
    """Whether the Hub itself refused this Turn for want of a usable provider, by its own record of the Turn."""

    from modules.agents.model_hub import refusal_fixed_in_models

    hub_failure = _model_hub_failure(controller, context, None, backend)
    return hub_failure is not None and refusal_fixed_in_models(outcome=hub_failure[2])


def backend_failure_notification_output(
    context: Any,
    backend: str,
    *,
    request: Any = None,
    output: MessageOutput | None = None,
    failure_id: str | None = None,
    failure_id_authoritative: bool = False,
) -> MessageOutput:
    """Build the durable, non-settling visible half of a backend failure."""

    backend_name = str(backend or "backend").strip() or "backend"
    terminal = _terminal_output(request, output)
    identity = _failure_identity(
        context, request, failure_id, authoritative=failure_id_authoritative
    )
    metadata = dict(terminal.metadata)
    metadata.update(
        {
            "backend": backend_name,
            "event": BACKEND_FAILURE_EVENT,
            "failure_id": identity,
        }
    )
    notice = MessageOutput(
        completes_turn=False,
        completes_run=False,
        detached=terminal.detached,
        idempotency_key=f"backend-failure:{identity}",
        activity_id=terminal.activity_id,
        causation_id=terminal.causation_id,
        run_id=terminal.run_id,
        metadata=metadata,
    )
    # On update the old service may have sent the notice under its bare id.
    # Check that receipt on the same route; never write a second form.
    turn_id = metadata.get("turn_id")
    if turn_id and identity == f"turn:{turn_id}":
        old = replace(notice, idempotency_key=f"backend-failure:{turn_id}")
        if alias := old.native_message_id(context):
            return replace(notice, native_message_id_aliases=(alias,))
    return notice


def _acknowledges_target(
    context: Any,
    evidence: str | None,
) -> bool:
    if evidence == ACK_EVIDENCE_RECEIPT:
        return True
    target_platform = getattr(routed_delivery_context(context), "platform", None)
    return (
        evidence == ACK_EVIDENCE_DELIVERY_ONLY
        and bool(target_platform)
        and target_platform != "avibe"
    )


def terminal_backend_failure_output(
    context: Any,
    *,
    request: Any = None,
    output: MessageOutput | None = None,
    failure_id: str | None = None,
    delivery: DeliveryEvidence | None = None,
    dispatcher_owned_start_failure: bool = False,
) -> MessageOutput:
    """Attach one monotonic Turn failure-delivery contract to a terminal output.

    Some failures use the ordinary ``notify`` dispatcher while others need a
    specialized visible path, such as an OAuth recovery button. Both must settle
    with the same evidence contract or a later Harness Run cannot distinguish an
    error the user already saw from an error that still needs a fallback notice.
    """

    terminal = _terminal_output(request, output)
    if not (_turn_failure_identity(context, request) or harness_run_identity(context, request)):
        return terminal

    metadata = dict(terminal.metadata)
    existing = metadata.get("turn_failure_notification")
    existing_notification = dict(existing) if isinstance(existing, dict) else {}
    local_detail = metadata.pop("local_error_detail", None)
    if local_detail:
        # The failure-delivery contract is already carried through immediate,
        # deferred, and late-attached Run settlement. Keep its snapshot there.
        existing_notification["local_error_detail"] = local_detail
        if metadata.get('error_kind') in ('database_busy', 'internal'):
            existing_notification['error_kind'] = metadata['error_kind']
    identity = str(existing_notification.get("failure_id") or "").strip()
    if not identity:
        identity = _failure_identity(context, request, failure_id)

    incoming_ack = delivery.ack_evidence if delivery is not None else None
    existing_ack = str(existing_notification.get("ack_evidence") or "").strip() or None
    ack_priority = {None: 0, ACK_EVIDENCE_DELIVERY_ONLY: 1, ACK_EVIDENCE_RECEIPT: 2}
    ack_evidence = (
        incoming_ack
        if ack_priority.get(incoming_ack, 1 if incoming_ack else 0)
        > ack_priority.get(existing_ack, 1 if existing_ack else 0)
        else existing_ack
    )
    existing_notification.update(
        {
            "failure_id": identity,
            "ack_evidence": ack_evidence,
            "delivered": bool(existing_notification.get("delivered"))
            or _acknowledges_target(context, ack_evidence),
        }
    )
    if dispatcher_owned_start_failure:
        existing_notification["dispatcher_owned_start_failure"] = True
    if origin := harness_failure_origin_run_id(context, request):
        # The elected fallback can be a different Run attached to this Turn;
        # it owes delivery but must not choose where this failure belongs.
        existing_notification["harness_failure_origin_run_id"] = origin
    metadata["turn_failure_notification"] = existing_notification
    return replace(terminal, metadata=metadata)


async def emit_replayed_backend_failure(
    controller: Any,
    context: Any,
    backend: str,
    diagnostic: str,
    *,
    failure_id: str,
    turn_id: str | None = None,
    workspace_creator_session_id: str | None = None,
    local_error_detail: str | None = None,
    error_kind: str | None = None,
    display_text: str | None = None,
    delivery: DeliveryEvidence | None = None,
) -> None:
    """Deliver the visible half of a failure that ALREADY ended. Settles nothing.

    The owed-failure-notice drain replays a failure it read back from a durable
    run row, hours after the run itself ended. That is a different act from
    reporting a failure as it happens, and it used to be expressed as the live
    ``emit_backend_failure`` with its live behaviour switched off piece by piece:
    a non-settling ``output``, an auth-recovery bypass, an explicit identity. Four
    review rounds found settlement, auth and identity defects in the gaps between
    those switches, because the replay still entered the live lifecycle and every
    new live behaviour had to be neutralized again by hand.

    So the replay is its own emitter, and the neutralizations become facts of its
    construction rather than arguments:

    * ONE ``notify``. No ``result``, therefore no turn settlement, no status-bubble
      teardown, no runtime-turn release. A replayed context describes a run that
      ended long ago and carries no runtime-turn token, and
      ``emit_matches_runtime_turn`` fails OPEN for a tokenless context —
      deliberately, so a scheduled or watch run can settle its own turn — so a
      settling replay was adopted by whatever turn happened to be live on the
      target channel and finalized it. The run this notice is about is terminal by
      construction: a notice is owed only once the row is settled.
    * NO auth recovery. This is a report about a possibly hours-old 401, not an
      interactive "reset OAuth" affordance about the backend's state right now, and
      ``maybe_emit_auth_recovery_message`` cannot report into ``DeliveryEvidence``
      anyway, so a notice delivered through it would read as unacknowledged and walk
      on to the next delivery rung.
    * The identity is AUTHORITATIVE, with no way to say otherwise. It comes from the
      durable notice row, so two drain passes over that row produce one identity —
      and an interruption's ``interrupt:{run}:{reason}`` survives instead of
      collapsing into the ordinary notice for the same execution, which is what
      happens when a context-derived run id is allowed to win.

    ``delivery`` is filled in with what the notify attempt actually proved; the
    drain acks its durable notice on that evidence, never on a clean return.

    ``turn_id`` is the durable notice's failed Turn, supplied only when the
    delivery target is that Run's own Session. It is message provenance, never a
    live context token. Unlinked and cross-Session reports remain informational;
    all replays stay outside foreground Activity even when Retry is available.
    """

    backend_name = str(backend or "backend").strip() or "backend"
    _error, visible = _failure_texts(backend_name, diagnostic, display_text)
    # Non-settling by construction: ``backend_failure_notification_output`` hardcodes
    # ``completes_turn=False`` / ``completes_run=False``, and it is the only output
    # this function emits.
    notification = backend_failure_notification_output(
        context,
        backend_name,
        failure_id=failure_id,
        failure_id_authoritative=True,
        output=MessageOutput(
            metadata={
                "turn_id": str(turn_id or "").strip() or None,
                "replayed": True,
                **({"workspace_creator_session_id": workspace_creator_session_id} if workspace_creator_session_id is not None else {}),
                **({"local_error_detail": local_error_detail} if local_error_detail else {}),
                **({'error_kind': error_kind} if error_kind else {}),
            },
        ),
    )
    # ``delivery`` is passed ONLY when a caller asked for it: controller-like objects
    # that implement ``emit_agent_message`` without the keyword must keep working.
    await emit_output(controller, context, AgentError(visible, output=notification, delivery=delivery))


def _his_own_words(controller: Any, context: Any) -> str | None:
    """"first" or "again" when a person sent the input of this Turn, by the judgement that lets it go by itself later."""
    from storage.message_deliveries import get_delivery, model_had_arrived, sent_by_person

    delivery_id = (getattr(context, "platform_specific", None) or {}).get("delivery_id")
    turns = getattr(controller, "session_turns", None)
    if not delivery_id or turns is None:
        return None
    try:
        with turns._sqlite_engine().connect() as conn:
            row = get_delivery(conn, str(delivery_id))
            return None if row is None or not sent_by_person(conn, row) else "again" if model_had_arrived(row) else "first"
    except Exception:  # The notice itself must not be lost for a sentence in it.
        logger.warning("Could not read whose input a notice is about", exc_info=True)
        return None


async def emit_backend_failure(
    controller: Any,
    context: Any,
    backend: str,
    diagnostic: str,
    *,
    display_text: str | None = None,
    request: Any = None,
    output: MessageOutput | None = None,
    failure_id: str | None = None,
    delivery: DeliveryEvidence | None = None,
    cause: BaseException | None = None,
    notify_conversation: bool = False,
) -> bool:
    """Notify and settle one terminal backend failure.

    Backend adapters own structured failure recognition. This helper owns the
    shared representation and keeps visible delivery separate from lifecycle
    settlement. An interactive or ordinary Agent Turn delivers its own error, with
    linked Runs retaining a fallback if that notice was not acknowledged. Task and
    Watch Turns, including their failure-report Turns, settle without notifying: their
    durable Run notices are for Harness to route. Non-Harness callers retain immediate
    auth recovery. ``notify_conversation`` is for a Turn that started from
    Harness but took a direct human message and owes the person its notice.
    The return value is true when auth recovery supplied the notification.

    ``cause`` is the exception the failure reports, when the adapter has one. A
    Model Hub refusal names its own cause, so it never reaches the text auth
    heuristic, which would misread a model id that says ``oauth``; when its fix
    is in Models, the notice ends with where to make it.

    ``delivery``, when supplied, is filled in with what the notify attempt actually
    proved. A durable Turn or legacy Harness Run supplies an evidence object
    automatically so Runs attached after settlement inherit the same proof. A clean
    return alone is not enough to distinguish a delivered message from a lost one.
    """

    from core.handlers.model_hub.provenance import turn_outcome_failing_source_id
    from core.message_context import resolve_context_platform
    from modules.agents.model_hub import (
        MODELS_NEXT_STEP,
        SUPPLY_REFUSAL_RETRY_REASON,
        is_model_hub_refusal,
        models_next_step_text,
        refusal_fixed_in_models,
        said_in_a_topic,
        turn_refusal,
    )

    backend_name = str(backend or "backend").strip() or "backend"
    from storage.message_deliveries import NATIVE_RESTART_BACKENDS

    if backend_name in NATIVE_RESTART_BACKENDS and getattr(controller, "shutdown_requested", False) is True:
        # The gateway and native transport are shutting down. Neither can settle
        # an already accepted Turn on the strength of a teardown error.
        owns_cut = getattr(getattr(controller, "session_turns", None), "preserve_native_cut", None)
        if callable(owns_cut) and owns_cut((getattr(context, "platform_specific", None) or {}).get("turn_token")) is True:
            return False
    folder_timeout = isinstance(cause, FolderTimeout)
    folder_spec = (getattr(context, "platform_specific", None) or {}) if folder_timeout else {}
    primary_platform = getattr(controller, "primary_platform", None) if folder_timeout else None
    primary_fallback = primary_platform if isinstance(primary_platform, str) else None
    folder_background = bool(folder_spec.get("suppress_delivery")) if folder_timeout else False
    if folder_timeout:
        folder_platform = resolve_context_platform(
            routed_delivery_context(context), fallback_platform=primary_fallback,
        )
        if (folder_platform == "avibe" or folder_background) and getattr(controller, "shutdown_requested", False) is not True:
            mark_prewrite_recovery_required(context, "folder_silent")
        display_text = cause.message(controller)
    reopening = bool((getattr(context, "platform_specific", None) or {}).get("native_restart"))
    if reopening:
        started = getattr(getattr(controller, "agent_service", None), "runtime_turn_started", None)
        reopening = not (callable(started) and started(context) is True)
    error, visible = _failure_texts(backend_name, diagnostic, display_text)
    if reopening:
        logger.warning("%s could not reopen its interrupted Turn", backend_name)
        error = i18n_t("harness.run.interrupted.restarted", _controller_language(controller))
        visible = i18n_t("turn.interrupted.serviceRestart", _controller_language(controller))
    hub_failure = None if folder_timeout or reopening else _model_hub_failure(controller, context, request, backend_name)
    terminal = _terminal_output(request, output)
    if reopening:
        # A failed reopen did not reject the original input. It was already accepted.
        terminal = replace(terminal, metadata={k: v for k, v in terminal.metadata.items()
                                               if k not in ("input_unsent", "failure_next_step")})
    elif prewrite_failure_evidence(context).get("unsent"):
        # The message goes back as not sent and is sent again from there. A Retry would find nothing to take.
        terminal = replace(terminal, metadata={**terminal.metadata, "input_unsent": True})
    if (hub_failure is not None and terminal.metadata.get("error_kind") == "stalled"
            and hub_failure[2].source_transition_persisted is False and hub_failure[2].last_upstream_failure is None):
        # The backend measured the silence; the Hub only knows that its answer ended.
        hub_failure = (None, *hub_failure[1:])
    if hub_failure is not None and hub_failure[0] is not None:
        visible = hub_failure[0]
    if hub_failure is not None and hub_failure[1] and not getattr(controller, "shutdown_requested", False):
        terminal = replace(
            terminal, metadata={**terminal.metadata, "local_error_detail": hub_failure[1]},
        )
    if (
        hub_failure is not None
        and hub_failure[0] is not None
        and hub_failure[2].quota_notice is not None
        and not getattr(controller, "shutdown_requested", False)
    ):
        quota_notice = hub_failure[2].quota_notice
        quota_meta: dict[str, Any] = {
            "source": quota_notice.source,
            "language": _controller_language(controller),
        }
        if quota_notice.reset_at is not None:
            quota_meta["reset_at"] = quota_notice.reset_at.isoformat()
        terminal = replace(terminal, metadata={**terminal.metadata, "quota_notice": quota_meta})

    dispatcher_start = not notify_conversation and _dispatcher_owns_failed_start(context, request)
    dispatcher_owned = dispatcher_start or (not notify_conversation and await dispatcher_owns_failure(context, request))

    async def settle_terminal_failure(identity: str | None, evidence: DeliveryEvidence | None = None) -> None:
        terminal_output = terminal_backend_failure_output(
            context, request=request, output=terminal, failure_id=identity, delivery=evidence,
            dispatcher_owned_start_failure=dispatcher_start,
        )
        await emit_output(
            controller,
            context,
            TurnEnd(outcome=TurnOutcome.FAILED, silent=True, terminal_error=error, output=terminal_output),
        )

    if not notify_conversation and (
        harness_failure_origin_run_id(context, request)
        or (dispatcher_owned and not (context.platform_specific or {}).get("suppress_delivery"))
    ):
        # Even a delivery-suppressed notify in a foreground Session becomes
        # an Inbox preview on refresh. Keep the diagnostic on the Run there;
        # background Sessions retain their ordinary local transcript as well.
        # A quota wait is not a terminal Run failure. The terminal writer can
        # supply its Bot ending only if the reservation actually succeeds.
        if getattr(context, "platform", None) == "avibe":
            terminal = replace(terminal, metadata={**terminal.metadata, "held_bot_ending": True})
        await settle_terminal_failure(failure_id)
        return False

    notice_context = context
    if notify_conversation:
        # Answer the person in this conversation, not a Watch's optional
        # output destination. Keep the original Turn lineage.
        payload = dict(context.platform_specific or {})
        payload.pop("delivery_override", None)
        notice_context = replace(context, platform_specific=payload)

    held = prewrite_failure_evidence(context)
    if (held.get("until_a_model") and held.get("reason") == SUPPLY_REFUSAL_RETRY_REASON and not said_in_a_topic(context)
            and (told := await asyncio.to_thread(_his_own_words, controller, context))):
        # In a topic it is given back as not sent instead: nobody would see it wait there.
        if told == "again":  # Nothing has changed for him since the first notice, and the strip goes on saying it.
            await settle_terminal_failure(failure_id)
            return False
        visible = i18n_t("errors.sentOnceThereIsAModel", _controller_language(controller), refusal=visible)

    # A Model Hub refusal whose fix is in Models ends with where to make it. The Workbench
    # draws notices as plain text, so it gets the step as data and renders its own link;
    # IM gets the line itself. The form follows where the notice goes, after a scheduled or
    # Harness override; a restart's copy below replaces the refusal, and its step with it.
    if not reopening and getattr(controller, "shutdown_requested", False) is not True and refusal_fixed_in_models(
        cause=cause,
        outcome=hub_failure[2] if hub_failure is not None and hub_failure[0] is not None else None,
    ):
        platform = resolve_context_platform(
            routed_delivery_context(context), fallback_platform=getattr(controller, "primary_platform", None),
        )
        if platform == "avibe":
            step: dict[str, Any] = {"failure_next_step": MODELS_NEXT_STEP}
            # The Source the copy names, so the step opens it rather than all of Models.
            refused = (
                hub_failure[2]
                if hub_failure is not None and hub_failure[0] is not None
                else turn_refusal(cause)
            )
            source_id = turn_outcome_failing_source_id(refused) if refused is not None else None
            if source_id:
                step["failure_source_id"] = source_id
            terminal = replace(terminal, metadata={**terminal.metadata, **step})
        else:
            visible = f"{visible}\n{models_next_step_text(controller)}"
    harness_run_id = harness_run_identity(context, request)
    owns_failure_contract = bool(
        _turn_failure_identity(context, request) or harness_run_id
    )
    notification = backend_failure_notification_output(
        context,
        backend_name,
        request=request,
        output=terminal,
        failure_id=failure_id,
    )
    notification_identity = str(notification.metadata.get("failure_id") or "").strip()
    live_delivery = delivery
    if owns_failure_contract and live_delivery is None:
        live_delivery = DeliveryEvidence()

    # Auth recovery writes directly, so exclude private diagnostics before it runs.
    # A real interactive 401 should offer its reset-OAuth
    # affordance immediately; a Harness Turn uses the ordinary backend failure
    # notification so the Run fallback remains backend-neutral.
    #
    # The one caller that must not do that — the owed-notice drain, replaying a
    # possibly hours-old failure it read back from a durable row — does not call this
    # function at all; see ``emit_replayed_backend_failure``. A bypass argument here
    # was the previous shape, and it left the replay inside this lifecycle with its
    # live behaviours switched off one at a time.
    auth_service = getattr(controller, "agent_auth_service", None)
    maybe_recover = getattr(auth_service, "maybe_emit_auth_recovery_message", None)
    if (not reopening and not harness_run_id and callable(maybe_recover) and not isinstance(cause, FolderTimeout)
            and not is_model_hub_refusal(cause)
            # Given back as not sent, the adapter knows the cause. Its text may quote any word.
            and not terminal.metadata.get("input_unsent")
            and not private_diagnostic(context)):
        try:
            handled_auth = await maybe_recover(
                context,
                backend_name,
                visible,
                output=terminal,
                terminal_error=error,
            )
        except Exception:
            await settle_terminal_failure(notification_identity, live_delivery)
            raise
        if handled_auth:
            return True

    # Shutdown stops the Model Hub engine and backend processes before in-flight
    # Turns end, so a failure reported after it began names a symptom (gateway
    # down, process exited) instead of the cause. Say the restart interrupted it.
    shutdown = getattr(controller, "shutdown_requested", False) is True
    folder_chat_resend = False
    if folder_timeout and not shutdown and not reopening:
        notice_platform = resolve_context_platform(
            routed_delivery_context(notice_context), fallback_platform=primary_fallback,
        )
        folder_chat_resend = (
            backend_dispatch_attempted(context) is False
            and bool(notice_platform)
            and notice_platform != "avibe"
            and not folder_background
            and not harness_run_id
            and not harness_failure_origin_run_id(context, request)
            and not str(folder_spec.get("source_kind") or "").strip()
            and getattr(context, "message_kind", None) != "system"
            and folder_spec.get("message_kind") != "system"
        )
    if shutdown:
        visible = i18n_t("turn.interrupted.serviceRestart", _controller_language(controller))
    elif folder_chat_resend:
        # A chat app has no Retry: tell the person to send the message again,
        # and retire the input below only after proof this notice was delivered.
        visible = f"{visible}\n{i18n_t('error.folderResend', _controller_language(controller))}"
        if live_delivery is None:
            live_delivery = DeliveryEvidence()

    # ``delivery`` is passed only when the emitter supports it. Durable Turn and
    # Harness contexts create the object automatically, but controller-like test
    # and integration doubles with the legacy signature must keep working.
    accepts_delivery = False
    if live_delivery is not None:
        emit = controller.emit_agent_message
        try:
            parameters = signature(emit).parameters.values()
            accepts_delivery = any(
                parameter.name == "delivery" or parameter.kind is Parameter.VAR_KEYWORD
                for parameter in parameters
            )
        except (TypeError, ValueError):
            accepts_delivery = False
    try:
        receipt = await emit_output(
            controller,
            notice_context,
            AgentError(visible, output=notification, delivery=live_delivery if accepts_delivery else None),
        )
        if (
            live_delivery is not None
            and live_delivery.delivered_id is None
            and receipt.delivered
            and not bool((context.platform_specific or {}).get("suppress_delivery"))
        ):
            live_delivery.delivered_id = str(receipt.message_id)
            live_delivery.send_returned = True
    finally:
        # A chat app's input is retired only once the user was told to send it
        # again, even if settling the turn then raises; an undelivered notice
        # leaves it to the ordinary startup retries.
        if folder_chat_resend and live_delivery is not None and live_delivery.delivered:
            mark_prewrite_input_retired(context, "folder_silent")
        await settle_terminal_failure(notification_identity, live_delivery)
    return False
