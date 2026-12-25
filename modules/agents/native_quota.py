"""Private evidence for a single native subscription refusal and its one retry."""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path

from core.handlers.model_hub.retry import provider_quota_reset
from modules.agents.catalog import display_name_for_backend
from modules.agents.model_hub import launch_for_context
from modules.agents.native_failure import native_failure_for_context


def codex_identity(home: Path, env, args) -> tuple[str, bool]:
    """Use the very same snapshots as app-server generation selection."""
    from vibe.codex_config import _load_auth, _load_toml, _tokens_bag_is_usable, codex_credential_identity

    auth, config = _load_auth(home / "auth.json"), _load_toml(home / "config.toml")
    identity = codex_credential_identity(home, auth=auth, config=config)
    tokens = auth.get("tokens")
    eligible = (auth.get("auth_mode") == "chatgpt" and _tokens_bag_is_usable(tokens)
                and isinstance(tokens.get("account_id"), str) and tokens["account_id"].strip()
                and not auth.get("OPENAI_API_KEY") and not args and not config.get("profile")
                and not config.get("chatgpt_base_url") and not config.get("openai_base_url")
                and config.get("model_provider", "openai") == "openai"
                and isinstance(config.get("model_providers", {}), dict) and not config.get("model_providers", {}).get("openai")
                and not any(env.get(k) for k in ("CODEX_API_KEY", "OPENAI_API_KEY", "CODEX_ACCESS_TOKEN",
                                                 "CODEX_PROFILE", "OPENAI_BASE_URL", "OPENAI_API_BASE", "CHATGPT_BASE_URL")))
    return identity, bool(eligible)


def _digest(identity, salt: str) -> str:
    return salt + ":" + hashlib.sha256(json.dumps([salt, identity]).encode()).hexdigest()


async def claude_account(client):
    # Already obtained at SDK initialization. No control request or credential read.
    try:
        env = getattr(getattr(client, "options", None), "env", None) or {}
        if any(env.get(k) for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")):
            return None
        account = (await client.get_server_info())["account"]
        email, org, plan = (account[k] for k in ("email", "organization", "subscriptionType"))
        if (account.get("apiProvider") == "firstParty" and all(isinstance(v, str) and v.strip() for v in (email, org, plan))
                and plan.strip() != "Claude API" and "tokenSource" not in account and "apiKeySource" not in account):
            return email, org
    except Exception:
        pass
    return None


def admit(context, identity) -> bool:
    """Bind sign-in to the actual launch; keep only a per-wait salted comparison."""
    wait = getattr(context, "_native_quota_trial", None) or {}
    if not isinstance(wait, dict):
        wait = {}
    expected = wait.get("native_sign_in")
    # Only an opaque, in-memory comparison input. The terminal writer uses
    # the standing wait's salt on a join, otherwise a fresh random one.
    subject = hashlib.sha256(json.dumps(identity).encode()).hexdigest() if identity else None
    context._native_quota_account = ((context.platform_specific or {}).get("turn_token"), subject)
    if not wait.get("native_channel"):
        # Never let a context copy which lost its private guard authorize a
        # Direct retry. A managed wait may still choose a managed fallback.
        launch = launch_for_context(context)
        return ((context.platform_specific or {}).get("task_trigger_kind") != "quota_continuation"
                or bool(launch and launch.channel != "direct"))
    launch = launch_for_context(context)
    if wait["native_channel"] == "native_cli":
        return bool(launch and launch.channel in ("native_cli", "hub"))
    return bool(launch and launch.channel == "direct" and [launch.backend, launch.requested_model] == wait["original_route"]
                and subject and expected and _digest(subject, expected.partition(":")[0]) == expected)


def sign_in_for_cut(engine, turn_id, context):
    from storage import message_deliveries as store, quota_continuations as quota

    with engine.connect() as conn:
        turn = store.get_turn(conn, turn_id)
        owner = quota.pending(conn, turn["session_id"]) if turn else None
    old = quota.native_wait(owner or {}).get("native_sign_in")
    token, subject = context._native_quota_account
    if token == turn_id and subject:
        return _digest(subject, old.partition(":")[0] if old else secrets.token_hex(16))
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
    reset = failure.reset_at
    if backend == "codex":
        reset = getattr(context, "_codex_window_reset", None)
    if not reset or not provider_quota_reset(reset, None, datetime.now(timezone.utc)):
        return None
    return dict(cause=failure.reason, backend=backend, requested_model=launch.requested_model,
                source_id=launch.source_id, source_label=display_name_for_backend(backend),
                reset_at=reset.isoformat(), stream_started=False, model_output_possible=True,
                native_channel=launch.channel)
