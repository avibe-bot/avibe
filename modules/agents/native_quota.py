"""Private evidence for a single native subscription refusal and its one retry."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from datetime import datetime, timezone
from pathlib import Path

from core.handlers.model_hub.retry import provider_quota_reset
from core.native_dispatch_phase import backend_dispatch_attempted, mark_prewrite_input_retired, set_dispatch_phase
from modules.agents.catalog import display_name_for_backend
from modules.agents.model_hub import launch_for_context
from modules.agents.native_failure import native_failure_for_context


def codex_identity(home: Path, env, args) -> tuple[str, bool]:
    """Use the very same snapshots as app-server generation selection."""
    from vibe import codex_config as cli

    auth, config = cli._load_auth(home / "auth.json"), cli._load_toml(home / "config.toml")
    identity = cli.codex_credential_identity(home, auth=auth, config=config)
    tokens = auth.get("tokens")
    eligible = (auth.get("auth_mode") == "chatgpt" and cli._tokens_bag_is_usable(tokens)
                and isinstance(tokens.get("account_id"), str) and tokens["account_id"].strip()
                and not auth.get("OPENAI_API_KEY") and not args and not config.get("profile")
                and not config.get("chatgpt_base_url") and not config.get("openai_base_url")
                and config.get(cli.CREDENTIALS_STORE_KEY, cli.CREDENTIALS_STORE_FILE) == cli.CREDENTIALS_STORE_FILE
                and config.get("model_provider", "openai") == "openai"
                and isinstance(config.get("model_providers", {}), dict) and not config.get("model_providers", {}).get("openai")
                and not any(env.get(k) for k in ("CODEX_API_KEY", "OPENAI_API_KEY", "CODEX_ACCESS_TOKEN",
                                                 "CODEX_PROFILE", "OPENAI_BASE_URL", "OPENAI_API_BASE", "CHATGPT_BASE_URL")))
    return identity, bool(eligible)


def _digest(identity, salt: str) -> str:
    return salt + ":" + hashlib.sha256(json.dumps([salt, identity]).encode()).hexdigest()


async def claude_account(client):
    from core.handlers.direct_inventory_identity import claude_auth_overridden, claude_picker_environment

    try:
        account = ((await client.get_server_info()) or {}).get("account") or {}
        email, org, plan = (account.get(k) for k in ("email", "organization", "subscriptionType"))
        if (account.get("apiProvider") == "firstParty" and all(isinstance(v, str) and v.strip() for v in (email, org, plan))
                and plan.strip() != "Claude API" and "tokenSource" not in account and "apiKeySource" not in account):
            launch = getattr(getattr(client, "options", None), "env", None) or {}
            file, env = await asyncio.to_thread(claude_picker_environment, None, launch_env=launch)
            if not claude_auth_overridden(file, env) and not env.get("ANTHROPIC_API_KEY"):
                return email, org
    except Exception:
        return UNAVAILABLE
    return None


UNAVAILABLE = object()


def admit(context, identity=None, *, codex_inputs=None) -> bool:
    """Optional evidence may prevent an automatic retry, never a person's input."""
    wait = getattr(context, "_native_quota_trial", None)
    spec = getattr(context, "platform_specific", None) or {}
    ordinary = wait is None and (not isinstance(spec, dict) or spec.get("task_trigger_kind") != "quota_continuation")
    try:
        if wait == {} and not launch_for_context(context):
            return _admit_trial(context, wait, None)
        if codex_inputs is not None:
            launch = codex_inputs.identity
            if launch.get("subscription", False) is None:
                raise ValueError
            identity = launch.get("credential") if launch.get("subscription") else None
        if identity is UNAVAILABLE:
            raise ValueError
        subject = hashlib.sha256(json.dumps(identity).encode()).hexdigest() if identity else None
        if spec.get("turn_token"):
            context._native_quota_account = (spec["turn_token"], subject)
        return ordinary or _admit_trial(context, wait, subject)
    except Exception:
        logging.getLogger(__name__).warning("Native quota identity unavailable")
        if getattr(context, "_native_quota_account", None):
            context._native_quota_account = (None, None)
        if not ordinary:
            mark_prewrite_input_retired(context, "native_binding_changed")
        return ordinary


def _admit_trial(context, wait, subject) -> bool:
    launch = launch_for_context(context)
    if wait == {} and not launch:
        # No route yet: requeue without charging the prewrite failure budget.
        if backend_dispatch_attempted(context) is False:
            set_dispatch_phase(context, "prewrite")["failure"] = {"reason": "quota_route_unavailable"}
        return False
    if launch and isinstance(wait, dict):
        channel, expected = wait.get("native_channel"), wait.get("native_sign_in")
        if not wait and launch.channel in ("hub", "native_cli"):
            return True
        route = wait.get("original_route")
        if (isinstance(expected, str) and ":" in expected and isinstance(route, list) and len(route) == 2
                and route[0] == launch.backend and isinstance(route[1], str) and route[1]):
            if channel == "native_cli" and launch.channel == "hub":
                return True
            same_route = channel == "native_cli" or (channel == "direct" and route[1] == launch.requested_model)
            if (same_route and channel == launch.channel and subject
                    and _digest(subject, expected.partition(":")[0]) == expected):
                return True
    mark_prewrite_input_retired(context, "native_binding_changed")
    return False


def sign_in_for_cut(engine, turn_id, context):
    from storage import message_deliveries as store, quota_continuations as quota

    with engine.connect() as conn:
        turn = store.get_turn(conn, turn_id)
        owner = quota.pending(conn, turn["session_id"]) if turn else None
    old = quota.native_wait(owner or {}).get("native_sign_in")
    token, subject = getattr(context, "_native_quota_account", (None, None))
    if token == turn_id and subject:
        return _digest(subject, old.partition(":")[0] if isinstance(old, str) and old else secrets.token_hex(16))
    return None


def quota_cut(context, registry, turn_id: str, backend: str) -> dict | None:
    from dataclasses import asdict

    if (launch := launch_for_context(context)) and launch.channel in ("direct", "native_cli") and backend in ("codex", "claude"):
        return cut_facts(context, backend) if (context.platform_specific or {}).get("turn_token") == turn_id else None
    cut = registry.quota_cut_facts(turn_id, backend=backend) if registry else None
    if cut is not None and cut.cause == "quota_exhausted":
        return {**asdict(cut), "reset_at": cut.reset_at and cut.reset_at.isoformat()}
    return None


def cut_facts(context, backend: str) -> dict | None:
    failure = native_failure_for_context(context)
    launch = launch_for_context(context)
    token, identity = getattr(context, "_native_quota_account", (None, None))
    if (not failure or not identity or token != failure.turn_id or failure.reason != "quota_exhausted"
            or failure.backend != backend or not launch or launch.backend != backend or not launch.requested_model
            or launch.channel not in ("native_cli", "direct") or (launch.channel == "native_cli" and not launch.source_id)):
        return None
    reset = getattr(context, "_codex_window_reset", None) if backend == "codex" else failure.reset_at
    if not reset or not provider_quota_reset(reset, None, datetime.now(timezone.utc)):
        return None
    return dict(cause=failure.reason, backend=backend, requested_model=launch.requested_model,
                source_id=launch.source_id, source_label=display_name_for_backend(backend),
                reset_at=reset.isoformat(), stream_started=False, model_output_possible=True,
                native_channel=launch.channel)
