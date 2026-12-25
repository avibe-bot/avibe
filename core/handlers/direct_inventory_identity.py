"""Current native picker authority. Local reads only; call off the event loop."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path

from vibe.native_inventory_files import read_native_file


def _key(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# The scope of a Hub ``native_cli`` Source. It names the Source, not an account: the Source holds no credential and
# its turns run on whatever sign-in its CLI has, so the same CLI's answer is that account's.
SOURCE_SIGN_IN = "source-sign-in"


@dataclass(frozen=True)
class NativeScope:
    identity: str  # Stable across a token refresh of a named account.
    revision: str  # Reject in-flight replies after a credential change.
    mode: str


def _read_object(path: Path) -> dict:
    raw = read_native_file(path, 1024 * 1024)
    if raw is None:
        return {}
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid profile")
    return value


def _codex_scope() -> NativeScope:
    """Name the local CLI setup, not a verified provider account or entitlement."""
    from vibe.codex_config import codex_credential_identity, get_codex_home

    try:
        import tomllib
    except ImportError:
        import tomli as tomllib

    home = get_codex_home()
    raw = read_native_file(home / "config.toml", 1024 * 1024) or b""
    native = tomllib.loads(raw.decode())
    auth = _read_object(home / "auth.json")
    profile = os.getenv("CODEX_PROFILE") or native.get("profile")
    selected = native.get("profiles", {}).get(profile, {})
    provider_id = selected.get("model_provider", native.get("model_provider", "openai"))
    provider = native.get("model_providers", {}).get(provider_id, {})
    env_key = provider.get("env_key")
    names = (
        "CODEX_PROFILE", "CODEX_ACCESS_TOKEN", "CODEX_API_KEY", "OPENAI_API_KEY",
        "OPENAI_BASE_URL", "OPENAI_API_BASE", "CHATGPT_BASE_URL",
        "OPENAI_ORGANIZATION", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID",
        env_key, *provider.get("env_http_headers", {}).values(),
    )
    env = {name: os.getenv(name) for name in names if isinstance(name, str) and name}
    # A relay may authenticate with its own key or headers, independent of an
    # unrelated first-party login on disk. Only key auth narrows the CLI list.
    api_key = env.get(env_key) or provider.get("experimental_bearer_token")
    if provider_id == "openai" or provider.get("requires_openai_auth"):
        api_key = api_key or env["CODEX_API_KEY"] or env["OPENAI_API_KEY"]
        if auth.get("auth_mode") in (None, "apikey"):
            api_key = api_key or auth.get("OPENAI_API_KEY")
    identity = _key(
        "codex-direct-v1", str(home), hashlib.sha256(raw).hexdigest(),
        codex_credential_identity(home, auth=auth, config=native), env,
    )
    return NativeScope(identity, _key(auth), "api" if api_key else "native")


def claude_picker_environment(settings, *, launch_env=None):
    """Read settings once with the inventory file bound, including at launch."""
    from vibe.claude_config import build_claude_subprocess_env, get_claude_settings_path

    file = _read_object(get_claude_settings_path())
    file_env = file.get("env", {})
    if not isinstance(file_env, dict) or any(not isinstance(v, str) for v in file_env.values()):
        raise ValueError("invalid Claude settings environment")
    if launch_env is None:
        launch_env = build_claude_subprocess_env(settings, settings_env=file_env)
    return file, {**file_env, **launch_env}


def claude_auth_overridden(file, env, *, include_masked=False) -> bool:
    file_env = file.get("env", {}) if include_masked else {}
    if any(
        env.get(name) or file_env.get(name)
        for name in (
            "ANTHROPIC_CUSTOM_HEADERS",
            "ANTHROPIC_BASE_URL",
            "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
        )
    ):
        return True
    if file.get("apiKeyHelper") or any(
        v for k, v in env.items() if k.startswith("CLAUDE_CODE_USE_") and v not in ("0", "false")
    ):
        return True
    return bool(env.get("CLAUDE_CODE_OAUTH_TOKEN") or env.get("ANTHROPIC_AUTH_TOKEN"))


def _claude_scope(settings):
    file, env = claude_picker_environment(settings)
    if claude_auth_overridden(file, env, include_masked=True):
        return None  # Cannot verify the subject of an injected bearer.
    key = env.get("ANTHROPIC_API_KEY")
    if key:
        identity = _key("api", env.get("ANTHROPIC_BASE_URL"), key)
        return NativeScope(identity, identity, "api")
    return None  # An email or org name cannot prove a stable organization ID.


def claude_subscription(account: dict) -> tuple[str, str] | None:
    """The email and organization of the CLI's own subscription sign-in, or None when a key, token or provider answers."""
    email, org, plan = (account.get(k) for k in ("email", "organization", "subscriptionType"))
    if (account.get("apiProvider") == "firstParty" and all(isinstance(v, str) and v.strip() for v in (email, org, plan))
            and plan.strip() != "Claude API" and "tokenSource" not in account and "apiKeySource" not in account):
        return email, org
    return None


def claude_account_matches(scope: NativeScope, info: dict) -> bool:
    account = info.get("account") or {}
    if scope.mode == SOURCE_SIGN_IN:
        return claude_subscription(account) is not None
    if account.get("apiProvider") != "firstParty" or scope.mode != "api":
        # The SDK does not attest an OAuth organization's stable identity.
        return False
    return (
        account.get("apiKeySource") == "ANTHROPIC_API_KEY"
        and not account.get("email")
        and not account.get("organization")
        and not account.get("subscriptionType")
        and account.get("tokenSource") in (None, "none")
    )


def inventory_scope(backend: str, config, *, cwd: str | None = None) -> NativeScope | None:
    settings = getattr(config.agents, backend)
    if not settings.enabled:
        return None
    try:
        if backend == "codex":
            return _codex_scope()
        if backend == "claude":
            return _claude_scope(settings)
        if backend == "antigravity":
            from modules.agents.antigravity.models import account_cache_identity

            value = account_cache_identity(settings)
        elif backend == "opencode":
            from modules.agents.opencode.picker_inventory import binding

            bound = binding(config, cwd)
            return NativeScope(*bound, backend) if bound else None
        else:
            return None
        return NativeScope(value, value, backend) if value else None
    except (AttributeError, KeyError, OSError, RecursionError, TypeError, ValueError):
        return None


def inventory_identity(backend: str, config, *, cwd: str | None = None) -> str | None:
    """Return the current native setup's cache key, never a cached identity or a 'default'."""
    scope = inventory_scope(backend, config, cwd=cwd)
    return scope.identity if scope else None
