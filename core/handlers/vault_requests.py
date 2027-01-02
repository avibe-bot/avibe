"""Warm Vault fetch transport; avault remains the only custody/egress boundary.

Fetch never waits or retries after an external handoff. Approval waiting is a
separate, effect-free request so input/output files stay owned by the caller.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import math
import threading
import time
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from core.control_requests import ControlRequest, failure, result

HELP = "vibe vault fetch --help"


def _arguments(request: ControlRequest) -> Namespace:
    defaults = {
        "auth": "", "url": "", "method": "GET", "header": None,
        "body_b64": None, "input_error": None, "session_id": None,
        "caller_pid": None, "approval_wait": None, "no_approval_wait": False,
        "provision_request_id": None, "prior_approval_request_id": None, "reason": None,
        "grant_id": None, "topic": None,
    }
    if request.operation == "vault.fetch.await":
        defaults = {"request_id": "", "timeout": 0.0, "session_id": None}
    if request.arguments.keys() - defaults.keys():
        raise ValueError("Unknown Vault fetch arguments")
    if request.operation == "vault.fetch" and "grant_id" in request.arguments and request.arguments["grant_id"] is None:
        raise ValueError("Invalid Vault fetch arguments")
    values = {**defaults, **request.arguments}
    for key in (
        "auth", "url", "method", "body_b64", "session_id",
        "request_id", "provision_request_id", "prior_approval_request_id", "reason", "grant_id", "topic",
    ):
        if key in values and values[key] is not None and not isinstance(values[key], str):
            raise ValueError("Invalid Vault fetch arguments")
    for key in ("approval_wait", "timeout"):
        value = values.get(key)
        if value is not None and (type(value) not in {int, float} or not math.isfinite(value) or value < 0):
            raise ValueError("Invalid Vault approval wait")
    if request.operation == "vault.fetch":
        headers = values["header"]
        error = values["input_error"]
        if (
            (headers is not None and (not isinstance(headers, list) or any(not isinstance(h, str) for h in headers)))
            or type(values["no_approval_wait"]) is not bool
            or type(values["caller_pid"]) is not int or values["caller_pid"] <= 0
            or (error is not None and (
                not isinstance(error, dict) or error.get("ok") is not False or error.get("kind") != "error"
                or any(not isinstance(error.get(k), str) for k in ("code", "error"))
            ))
        ):
            raise ValueError("Invalid Vault fetch arguments")
        try:
            values["body"] = base64.b64decode(values["body_b64"], validate=True) if values["body_b64"] is not None else None
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Invalid Vault fetch body") from exc
    return Namespace(**values)


def _request_pinned_record_name(request_payload: dict[str, Any]) -> str | None:
    delivery = request_payload.get("delivery") or {}
    card = request_payload.get("card") or {}
    selector = delivery.get("source_selector") or card.get("source_selector")
    if isinstance(selector, dict):
        env_items = selector.get("env")
        if isinstance(env_items, list) and len(env_items) == 1 and isinstance(env_items[0], str) and env_items[0]:
            return env_items[0]
    secret_name = request_payload.get("secret_name")
    return str(secret_name) if isinstance(secret_name, str) and secret_name else None


def _request_has_cache_reset_grant(conn, request_payload: dict[str, Any]) -> bool:
    """Whether the exact grant approving ``request_payload`` was expired by a cache reset."""
    from sqlalchemy import select
    from storage import vault_service

    request_id = str(request_payload.get("id") or "")
    if not request_id:
        return False
    secret_name = request_payload.get("secret_name")
    decided_at = str(request_payload.get("decided_at") or "")
    reset_events = ("grant-expired-agent-cache-reset", "grant-expired-agent-cache-missing")

    # 1) Grants directly owned by this request (uses ix_vault_grants_request).
    owned_rows = list(
        conn.execute(
            select(vault_service.vault_grants.c.id, vault_service.vault_grants.c.revoked_at).where(
                vault_service.vault_grants.c.request_id == request_id,
                vault_service.vault_grants.c.status == "expired",
            )
        ).mappings()
    )
    candidate_ids = {str(row["id"]) for row in owned_rows}
    revoked_timestamps = [str(row["revoked_at"]) for row in owned_rows if row.get("revoked_at")]

    # 2) Exact granting row recorded when a sibling non-one-shot grant approved this request
    #    (uses ix_vault_audit_secret_event_ts_id when secret_name is present, or ix_vault_audit_ts).
    if not candidate_ids:
        sibling_query = select(vault_service.vault_audit.c.grant_id).where(
            vault_service.vault_audit.c.event == "request-approved-by-grant",
            vault_service.vault_audit.c.request_id == request_id,
            vault_service.vault_audit.c.grant_id.is_not(None),
        )
        if isinstance(secret_name, str) and secret_name:
            sibling_query = sibling_query.where(vault_service.vault_audit.c.secret_name == secret_name)
        if decided_at:
            sibling_query = sibling_query.where(vault_service.vault_audit.c.ts >= decided_at)
        sibling_grant_ids = {str(row["grant_id"]) for row in conn.execute(sibling_query).mappings()}
        if sibling_grant_ids:
            expired_sibling_rows = list(
                conn.execute(
                    select(vault_service.vault_grants.c.id, vault_service.vault_grants.c.revoked_at).where(
                        vault_service.vault_grants.c.id.in_(sibling_grant_ids),
                        vault_service.vault_grants.c.status == "expired",
                    )
                ).mappings()
            )
            candidate_ids.update(str(row["id"]) for row in expired_sibling_rows)
            revoked_timestamps.extend(str(row["revoked_at"]) for row in expired_sibling_rows if row.get("revoked_at"))

    if not candidate_ids:
        return False

    # 3) Check reset audit event bounded by revoked_at / decided_at (uses ix_vault_audit_ts).
    audit_query = select(vault_service.vault_audit.c.id).where(
        vault_service.vault_audit.c.grant_id.in_(candidate_ids),
        vault_service.vault_audit.c.event.in_(reset_events),
    )
    lower_ts = min(revoked_timestamps) if revoked_timestamps else decided_at
    if lower_ts:
        audit_query = audit_query.where(vault_service.vault_audit.c.ts >= lower_ts)
    return conn.execute(audit_query.limit(1)).first() is not None


def _is_cache_reset_successor(
    engine,
    prior_request_id: str | None,
    *,
    record_name: str,
    session_id: str | None,
    provision_request_id: str | None,
    replacement_id: str | None,
) -> bool:
    """Whether ``replacement_id`` succeeds an approved fetch whose grant was reset in cache."""
    from storage import vault_service

    if not prior_request_id or not replacement_id or prior_request_id == replacement_id:
        return False
    try:
        with engine.connect() as conn:
            prior = vault_service.get_request(conn, prior_request_id, audience=vault_service.REQUEST_AUDIENCE_AGENT)
            prior_delivery = prior.get("delivery") or {}
            if (
                prior.get("request_type") != "access"
                or prior.get("status") != "approved"
                or prior_delivery.get("mode") != "fetch"
                or _request_pinned_record_name(prior) != record_name
            ):
                return False
            prior_session = prior_delivery.get("session_id") or (prior.get("requester") or {}).get("session_id")
            if prior_session != session_id:
                return False
            prior_provisions = prior_delivery.get("temporary_provision_request_ids") or []
            expected_provisions = [provision_request_id] if provision_request_id is not None else []
            if list(prior_provisions) != expected_provisions:
                return False
            return _request_has_cache_reset_grant(conn, prior)
    except Exception:
        return False


def _fetch(args: Namespace, engine) -> dict[str, Any]:
    """The former CLI policy/grant/egress path, without process-owned I/O."""
    from storage import vault_service
    from vibe import api, cli

    if args.input_error is not None:
        return result(args.input_error, execution="not_executed")
    name = args.auth
    provision_request_id = getattr(args, "provision_request_id", None)
    requested_grant_id: str | None = None
    protected_grant = one_shot_grant = None
    handoff_started = False
    requester = {"source": "cli", "pid": args.caller_pid}
    delivery = {}
    if args.session_id:
        requester["session_id"] = args.session_id
    try:
        requested_grant_id = cli._normalize_vault_grant_id(getattr(args, "grant_id", None), help_command=HELP)
        headers = cli._parse_headers(args.header)
        method = cli._vault_fetch_method(args.method)
        host = cli._vault_fetch_host(args.url)
        from vibe import vault_sources
        vault_sources.prepare(engine, [name])
        with engine.connect() as conn, conn.begin_nested():
            requester.update(cli._card_topic(
                conn, args.session_id, (getattr(args, "topic", None) or "").strip(), getattr(args, "caller", None) or {}))
            if provision_request_id is not None:
                vault_service.require_temporary_provision_deliveries(conn, [provision_request_id], [name], mode="fetch")
            record_meta = vault_service.get_secret_record_meta(
                conn, name, delivery_mode="fetch", include_temporary_binding=True,
            )
        provision_request_id = record_meta.get("temporary_request_id")
        name = str(record_meta["record_name"])
        request = cli._build_vault_fetch_request(
            engine, name=name, url=args.url, host=host, method=method,
            headers=headers, body=args.body, help_command=HELP, record_meta=record_meta,
        )
        reason = str(getattr(args, "reason", None) or "").strip() or None
        delivery = {"mode": "fetch", "host": host, "method": method}
        egress = vault_service.format_fetch_egress(method, args.url)
        if egress:
            delivery["egress"] = egress
        if reason:
            delivery["reason"] = reason
            requester["reason"] = reason
        if provision_request_id is not None:
            delivery["temporary_provision_request_ids"] = [provision_request_id]
        if args.session_id:
            delivery["session_id"] = args.session_id
        approval_wait = cli._vault_approval_wait_seconds(args, help_command=HELP)
        protected_grant, one_shot_grant, captured = cli._resolve_single_vault_delivery(
            engine, name, requester=requester, delivery=delivery, purpose="fetch",
            provision_request_id=provision_request_id,
            grant_id=requested_grant_id,
            help_command=HELP,
        )
        request = cli._build_vault_fetch_request(
            engine, name=name, url=args.url, host=host, method=method,
            headers=headers, body=args.body, help_command=HELP, record_meta=captured.metadata,
        )
        sealed = captured.envelope
        cli._check_vault_temporary_handoff(engine, [captured.identity], mode="fetch")
        handoff_started = True
        # Only Protected grants live in the resident cache. An approved
        # Standard source keeps its local one-shot reservation, not a DEK id.
        if protected_grant is not None:
            response = api.avault_agent_deliver_fetch(
                grant_id=protected_grant["id"], name=name, sealed=sealed, request=request,
                context={"session_id": protected_grant.get("session_id"), "purpose": "fetch"},
            )
        else:
            response = api.avault_deliver_fetch(name, sealed, request)
        cli._consume_after_possible_use([one_shot_grant] if one_shot_grant else [], reason="vault-fetch-one-shot", engine=engine)
        status = int(response.get("status") or 0)
        body = response.get("body") or ""
        try:
            with engine.begin() as conn:
                vault_service.record_proxy_use(
                    conn, captured.identity, requester={"source": "cli", "pid": args.caller_pid},
                    delivery={"host": host, "method": method, "status": status},
                )
        except Exception:
            # Egress already happened; bookkeeping is never grounds for replay.
            pass
        return result({"schema_version": 1, "ok": 200 <= status <= 299,
                       "kind": "vault_fetch", "status": status,
                       "headers": response.get("headers") or {}, "body": body})
    except Exception as exc:
        grants = [one_shot_grant] if one_shot_grant else []
        execution = "execution_unknown" if handoff_started else "not_executed"
        if isinstance(exc, api.AvaultError):
            if isinstance(exc, api.AvaultPreHandoffError):
                execution = "not_executed"
                if isinstance(protected_grant, dict) and cli._agent_missing_grant(exc) and protected_grant.get("id"):
                    # Proven pre-handoff cache miss: expire directly from reserved
                    # without first reopening to active.
                    cli._release_one_shot_reservations(
                        engine,
                        [g for g in grants if g.get("id") != protected_grant.get("id")],
                    )
                    if requested_grant_id is not None:
                        cli._expire_agent_grant_after_missing(
                            engine, protected_grant["id"], [name], requester=requester, delivery=delivery, purpose="fetch",
                            create_replacement=False,
                        )
                        error = cli._grant_unavailable_error(requested_grant_id, purpose="fetch", help_command=HELP)
                    else:
                        replacement = cli._expire_agent_grant_after_missing(
                            engine, protected_grant["id"], [name], requester=requester, delivery=delivery, purpose="fetch",
                        )
                        replacement_id = (
                            replacement.get("id")
                            if isinstance(replacement, dict) and isinstance(replacement.get("id"), str) and replacement.get("id")
                            else None
                        )
                        error = cli.TaskCliError(
                            "protected grant expired; approve the request again",
                            code="approval_required",
                            details={"request_id": replacement_id, "replacement": True} if replacement_id else None,
                            help_command=HELP,
                        )
                else:
                    cli._finish_one_shot_after_avault_error(engine, grants, exc, reason="vault-fetch-one-shot")
                    error = cli._avault_cli_error(exc, f"request failed: {exc}", code="request_failed", help_command=HELP)
            else:
                # Uncertain AvaultError (handoff/egress may have occurred): always consume
                # and purge resident-agent scopes; never create a replacement card when bound.
                cli._finish_one_shot_after_avault_error(engine, grants, exc, reason="vault-fetch-one-shot")
                if requested_grant_id is None and isinstance(protected_grant, dict) and cli._agent_missing_grant(exc) and protected_grant.get("id"):
                    replacement = cli._expire_agent_grant_after_missing(
                        engine, protected_grant["id"], [name], requester=requester, delivery=delivery, purpose="fetch",
                    )
                    replacement_id = (
                        replacement.get("id")
                        if isinstance(replacement, dict) and isinstance(replacement.get("id"), str) and replacement.get("id")
                        else None
                    )
                    error = cli.TaskCliError(
                        "protected grant expired; approve the request again",
                        code="approval_required",
                        details={"request_id": replacement_id, "replacement": True} if replacement_id else None,
                        help_command=HELP,
                    )
                else:
                    error = cli._avault_cli_error(exc, f"request failed: {exc}", code="request_failed", help_command=HELP)
        else:
            if handoff_started:
                cli._consume_after_possible_use(grants, reason="vault-fetch-one-shot", engine=engine)
            else:
                cli._release_one_shot_reservations(engine, grants)
            codes = (
                (vault_service.SecretNotFoundError, "secret_not_found"),
                (vault_service.KeypairNotValueDeliverableError, "keypair_not_value_deliverable"),
                (vault_service.InvalidFieldNameError, "invalid_field_name"),
                (vault_service.FieldsCorruptError, "fields_corrupt"),
                (vault_service.FieldNotFoundError, "field_not_found"),
                (vault_service.FieldsNotSupportedError, "fields_not_supported"),
                (vault_service.UnsupportedProtectionError, "protected_tier_unavailable"),
            )
            error = cli._vault_expired_error(engine, exc, help_command=HELP) if isinstance(exc, vault_service.SecretExpiredError) else exc
            for error_type, code in codes:
                if isinstance(exc, error_type):
                    text = f"secret '{args.auth}' not found" if code == "secret_not_found" else str(exc)
                    error = cli.TaskCliError(text, code=code, help_command=HELP)
                    break
        if (
            not handoff_started
            and isinstance(error, cli.TaskCliError)
            and error.code == "approval_required"
            and isinstance(error.details, dict)
            and error.details.get("request_id")
            and _is_cache_reset_successor(
                engine,
                getattr(args, "prior_approval_request_id", None),
                record_name=name,
                session_id=args.session_id,
                provision_request_id=provision_request_id,
                replacement_id=error.details.get("request_id"),
            )
        ):
            error = cli.TaskCliError(
                str(error),
                code=error.code,
                hint=error.hint,
                help_command=error.help_command,
                example=error.example,
                details={**error.details, "replacement": True},
            )
        payload = cli._task_error_payload(error, help_command=HELP)
        asks = (execution == "not_executed" and isinstance(error, cli.TaskCliError)
                and error.code == "approval_required" and (error.details or {}).get("request_id"))
        if asks and (stands_in := _stands_in(engine, asks)):
            payload["details"] = {**payload["details"], "stands_in": stands_in}
            payload.setdefault("hint", cli._stands_in(stands_in))
        response = result(payload, execution=execution)
        # Only an explicit pre-handoff approval result (nothing executed) permits continuation.
        if asks and approval_wait > 0:
            response["approval"] = {
                "auth": name,
                "request_id": error.details["request_id"],
                "timeout": approval_wait,
                "supports_prior_approval_request_id": True,
            }
            if provision_request_id is not None:
                response["approval"]["provision_request_id"] = provision_request_id
        if execution == "execution_unknown":
            payload["execution"] = execution
            payload.setdefault("hint", "The request may have executed. Do not retry blindly.")
        return response


def _stands_in(engine, request_id: str) -> str | None:
    """Where the card stands, looked up here: the waiting client runs without the authority of its caller."""
    from storage import vault_service

    try:
        with engine.connect() as conn:
            return vault_service.request_stands_in(conn, request_id)
    except Exception:
        logging.getLogger(__name__).warning("Could not look up where a Vault card stands", exc_info=True)
        return None


async def _wait_for_approval(args: Namespace, engine, step, *, request: ControlRequest, cancelled) -> dict[str, Any]:
    """Existing waiter state/OS lock; cancellation never strands an owned lock."""
    from storage import vault_service
    from vibe import api, cli

    caller_env = request.caller_env
    request_id = args.request_id
    waiter_id = vault_service.new_request_waiter_id()
    lock = None
    terminal = True

    def arm():
        nonlocal lock, terminal
        from storage.lock import MigrationFileLock, _acquire_file_lock

        if cancelled.is_set():
            raise asyncio.CancelledError
        if request.expired:
            raise cli.TaskCliError("Control request expired before execution", code="deadline_expired", help_command=HELP)
        # This new RPC accepts a request ID rather than receiving one directly
        # from this call's resolver. Apply the existing request read checks first.
        with engine.connect() as conn:
            approval_request = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_AGENT)
            if approval_request.get("request_type") != "access" or approval_request.get("delivery", {}).get("mode") != "fetch":
                raise cli.TaskCliError("Not a Vault fetch approval request", code="invalid_request", help_command=HELP)
        # Ordinary MigrationFileLock.acquire is thread-reentrant and MUST be
        # released on its acquiring thread. A descriptor-adopted lock has no
        # RLock affinity and keeps exactly the same OS lock/probe/path contract.
        lock = MigrationFileLock(vault_service.request_waiter_lock_path(engine.url.database, waiter_id), timeout_seconds=0)
        lock.adopt_locked_handle(_acquire_file_lock(lock.lock_path, time.monotonic()))
        with engine.begin() as conn:
            vault_service.arm_request_waiter(
                conn, request_id, waiter_id=waiter_id,
                deadline_at=(datetime.now(timezone.utc) + timedelta(seconds=args.timeout)).isoformat(),
                liveness=vault_service.WAITER_LIVENESS_LOCK,
            )
        terminal = False

    def poll():
        with engine.begin() as conn:
            request = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_AGENT)
            value = api._vault_request_result(conn, request) if request.get("status") == "approved" else None
            if request.get("status") in {"approved", "denied", "expired", "failed", "fulfilled"}:
                if cli._vault_access_delivery_ready(request, value):
                    return request
                # If a concurrent resident-agent rotation expired the exact grant approving
                # this request before the waiter observed delivery_ready, stop polling so the
                # caller can enter its bounded replacement-card flow instead of timing out.
                if request.get("status") == "approved" and _request_has_cache_reset_grant(conn, request):
                    return request
        return None

    def finish(*, timeout=False):
        nonlocal terminal
        from storage.agent_session_rows import reserve_write_lock

        with engine.begin() as conn:
            if not timeout:
                # A disconnect observed while queued or waiting for SQLite wins
                # before ownership completion, not after its already-landed commit.
                reserve_write_lock(conn)
                if cancelled.is_set():
                    raise asyncio.CancelledError
            operation = vault_service.timeout_request_waiter if timeout else vault_service.complete_request_waiter
            operation(conn, request_id, waiter_id=waiter_id)
        terminal = True

    try:
        await step(arm)
        deadline = time.monotonic() + args.timeout
        while True:
            approval_request = await step(poll)
            if approval_request is not None:
                await step(finish)
                error = cli._vault_terminal_request_error(approval_request, help_command=HELP)
                if error:
                    raise error
                return result({"schema_version": 1, "ok": True, "kind": "vault_fetch_approved"}, execution="not_executed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                try:
                    await step(lambda: finish(timeout=True))
                except vault_service.ContinuationClaimedError:
                    terminal = True
                except Exception:
                    cli.logger.debug("failed to mark vault request waiter timed out", exc_info=True)
                raise cli.TaskCliError(
                    f"Vault approval request '{request_id}' is still waiting for the user",
                    code="approval_wait_timeout", hint=cli._approval_wait_timeout_hint(args, request_id, caller_env=caller_env),
                    help_command=HELP, details={"request_id": request_id, "timeout_seconds": args.timeout,
                                              "callback_expected": cli._approval_wait_callback_expected(args, caller_env=caller_env)},
                )
            await asyncio.sleep(min(2.0, remaining))
    except vault_service.ContinuationClaimedError:
        terminal = True
        raise cli._vault_approval_handed_off_error(args, request_id, help_command=HELP, caller_env=caller_env)
    finally:
        if lock is not None:
            # Cancellation leaves the row active and the lock free. The existing
            # callback sweeper recognizes the dead waiter; no fetch follows it.
            await step(lambda: vault_service.release_request_waiter_lock(lock, discard=terminal))


async def handle_vault_control_request(
    request: ControlRequest, *, run_sync: Callable[[Callable[[], Any]], Awaitable[Any]],
) -> dict[str, Any]:
    from core.caller_context import caller_context_from_env
    from core.runtime_work import land_step
    from storage.db import get_cached_sqlite_engine
    from vibe import cli
    from vibe.authorization import invocation_authority

    try:
        args = await asyncio.to_thread(_arguments, request)
    except ValueError as exc:
        return failure("invalid_control_request", str(exc))
    authority = None
    cancellation = threading.Event()

    async def step(operation):
        def invoke():
            with invocation_authority(authority):
                return operation()
        landed, cancelled = await land_step(run_sync(invoke), on_cancel=cancellation.set)
        value = landed.result()
        if cancelled:
            raise asyncio.CancelledError
        return value

    def admit():
        nonlocal authority
        if request.expired:
            return failure("deadline_expired", "Control request expired before execution")
        authority = cli._cli_invocation_authority(request.caller_env)
        with invocation_authority(authority):
            cli._require_command_path_admission(("vault", "fetch"))
        context = caller_context_from_env(request.caller_env)
        args.session_id = (args.session_id or "").strip() or cli._default_session_id_from_caller(context)
        args.caller = context.to_metadata() if context else {}
        if request.expired:
            return failure("deadline_expired", "Control request expired before execution")
        return None

    dispatched = False

    def fetch():
        nonlocal dispatched
        if request.expired:
            return failure("deadline_expired", "Control request expired before execution")
        engine = get_cached_sqlite_engine(synchronous_full=True)
        dispatched = True
        return _fetch(args, engine)

    try:
        denied = await step(admit)
        if denied is not None:
            return denied
        if request.operation == "vault.fetch":
            # One worker owns all reservation/egress/finalization steps even if
            # the requesting socket disappears. No cancellation can replay it.
            return await step(fetch)
        engine = await step(lambda: get_cached_sqlite_engine(synchronous_full=True))
        return await _wait_for_approval(args, engine, step, request=request, cancelled=cancellation)
    except Exception as exc:
        if dispatched:
            return failure("execution_unknown", "Vault fetch failed without a confirmed result; do not replay it", execution="execution_unknown")
        return result(cli._task_error_payload(exc, help_command=HELP), execution="not_executed")
