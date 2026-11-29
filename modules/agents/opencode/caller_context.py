"""OpenCode runtime bridge.

OpenCode runs a shared ``opencode serve`` process, so per-Agent Avibe context
cannot live in the server process environment. Instead Avibe installs a tiny
OpenCode plugin that resolves each shell call's OpenCode session id through an
Avibe-managed binding file and injects the AVIBE_* env vars for that call. The
same process-scoped plugin removes OpenCode's native Skill Catalog after its
system prompt is assembled and restores exact Hub provider definitions after
native configuration merging; Avibe owns both projections.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
from typing import Any, Mapping

from config import paths
from core.caller_context import caller_context_from_platform_payload
from core.delivery_authority import LOCAL, REFUSED, DeliveryAuthority, stored_object

PLUGIN_FILENAME = "avibe-caller-context.js"
BINDINGS_FILENAME = "opencode_caller_context.json"
BINDING_TTL_HOURS = 24


PLUGIN_SOURCE = r"""
import { readFileSync } from "node:fs"

const bindingPath = process.env.AVIBE_OPENCODE_CALLER_CONTEXT_PATH
const nativeSkillIntro = "Skills provide specialized instructions and workflows for specific tasks."
const nativeSkillPrefix = "<available_skills>"
const nativeSkillSuffix = "</available_skills>"

function readBindings() {
  if (!bindingPath) return {}
  try {
    const parsed = JSON.parse(readFileSync(bindingPath, "utf8"))
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) && parsed.sessions &&
      typeof parsed.sessions === "object" && !Array.isArray(parsed.sessions)
      ? parsed.sessions
      : {}
  } catch {
    return {}
  }
}

function applyEnv(output, env) {
  if (!env || typeof env !== "object") return
  output.env = output.env || {}
  for (const [key, value] of Object.entries(env)) {
    if (typeof value !== "string") continue
    if (value.length > 0 || key === "AVIBE_BUILTIN_SKILLS_ROOT") output.env[key] = value
  }
}

function stripNativeSkillCatalog(text) {
  let current = text
  while (true) {
    const catalog = current.indexOf(nativeSkillPrefix)
    if (catalog < 0) return current
    const intro = current.lastIndexOf(nativeSkillIntro, catalog)
    const start = intro >= 0 && catalog - intro < 500 ? intro : catalog
    const close = current.indexOf(nativeSkillSuffix, catalog + nativeSkillPrefix.length)
    if (close < 0) return current
    let before = current.slice(0, start)
    let after = current.slice(close + nativeSkillSuffix.length)
    if (before.endsWith("\n") && after.startsWith("\n")) after = after.slice(1)
    current = before + after
  }
}

export const AvibeCallerContextPlugin = async () => ({
  "config": async (config) => {
    if (process.env.AVIBE_OPENCODE_MODEL_HUB !== "1") return
    const overlay = JSON.parse(process.env.OPENCODE_CONFIG_CONTENT || "null")
    if (!overlay || !overlay.provider || !Array.isArray(overlay.enabled_providers)) {
      throw new Error("Avibe Model Hub launch config is unavailable")
    }
    // OpenCode deep-merges native config, retaining unowned headers and model
    // transport fields. Replace each Hub provider after that merge instead.
    config.provider = { ...config.provider, ...structuredClone(overlay.provider) }
  },
  "shell.env": async (input, output) => {
    const sessionID = input && typeof input.sessionID === "string" ? input.sessionID : ""
    if (!bindingPath) return // An independently launched OpenCode is not managed by Avibe.
    // Missing, malformed, expired, or superseded authority must not become local.
    output.env = output.env || {}
    output.env.AVIBE_CALLER_REMOTE = "1"
    output.env.AVIBE_CALLER_RESOURCE_CONTEXT = "{}"
    if (!sessionID) return
    const sessions = readBindings()
    if (!Object.hasOwn(sessions, sessionID)) return
    const binding = sessions[sessionID]
    if (!binding || Array.isArray(binding) || typeof binding !== "object") return
    const stamp = binding.expires_at
    // The released writer uses UTC ISO 8601 with optional fractional seconds.
    if (typeof stamp !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)$/.test(stamp)) return
    const expiresAt = Date.parse(stamp)
    if (!Number.isFinite(expiresAt) || new Date(expiresAt).toISOString().slice(0, 19) !== stamp.slice(0, 19) ||
        Date.now() >= expiresAt) return
    if (!Object.hasOwn(binding, "env") || !binding.env || Array.isArray(binding.env) ||
        typeof binding.env !== "object" || !Object.values(binding.env).every(v => typeof v === "string")) return
    const { AVIBE_CALLER_REMOTE: flag, AVIBE_CALLER_RESOURCE_CONTEXT: raw } = binding.env
    if (flag === "0") {
      if (Object.hasOwn(binding.env, "AVIBE_CALLER_RESOURCE_CONTEXT")) return
      delete output.env.AVIBE_CALLER_RESOURCE_CONTEXT
    } else if (flag === "1") {
      try {
        const claims = JSON.parse(raw)
        if (!claims || Array.isArray(claims) || typeof claims !== "object" ||
            typeof claims.sub !== "string" || !claims.sub.trim()) return
      } catch { return }
    } else return
    applyEnv(output, binding.env)
  },
  "experimental.chat.system.transform": async (_input, output) => {
    // The plugin is installed in the user's global OpenCode directory, but this
    // policy belongs only to the Avibe-managed server process.
    if (!bindingPath || !output || !Array.isArray(output.system)) return
    const transformed = output.system
      .map((text) => typeof text === "string" ? stripNativeSkillCatalog(text) : text)
      .filter((text) => typeof text !== "string" || text.length > 0)
    output.system.splice(0, output.system.length, ...transformed)
  },
})
""".lstrip()


@dataclass(frozen=True)
class PluginInstallResult:
    path: Path
    changed: bool


def binding_path() -> Path:
    return paths.get_runtime_dir() / BINDINGS_FILENAME


def _opencode_config_dir() -> Path:
    xdg_config_home = os.environ.get("XDG_CONFIG_HOME")
    root = Path(xdg_config_home).expanduser() if xdg_config_home else Path.home() / ".config"
    return root / "opencode"


def plugin_path() -> Path:
    return _opencode_config_dir() / "plugins" / PLUGIN_FILENAME


def ensure_plugin_installed() -> PluginInstallResult:
    path = plugin_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    changed = not path.exists() or path.read_text(encoding="utf-8") != PLUGIN_SOURCE
    if changed:
        path.write_text(PLUGIN_SOURCE, encoding="utf-8")
    return PluginInstallResult(path=path, changed=changed)


def server_environment() -> dict[str, str]:
    return {"AVIBE_OPENCODE_CALLER_CONTEXT_PATH": str(binding_path()),
            "AVIBE_CALLER_REMOTE": "1", "AVIBE_CALLER_RESOURCE_CONTEXT": "{}"}


def env_authority(env: object, *, implicit_local: bool = False) -> DeliveryAuthority:
    """Read the declaration and claims together, before filtering any bad fields."""
    if not isinstance(env, Mapping) or not all(isinstance(v, str) for v in env.values()):
        return REFUSED
    remote = env.get("AVIBE_CALLER_REMOTE")
    if remote == "0" or (implicit_local and "AVIBE_CALLER_REMOTE" not in env):
        return REFUSED if "AVIBE_CALLER_RESOURCE_CONTEXT" in env else LOCAL
    if remote == "1":
        return DeliveryAuthority.from_claims(stored_object(env.get("AVIBE_CALLER_RESOURCE_CONTEXT")))
    return REFUSED


def apply_authority(env: dict[str, str], actor: DeliveryAuthority, *, explicit_local: bool = False) -> None:
    env.pop("AVIBE_CALLER_REMOTE", None)
    env.pop("AVIBE_CALLER_RESOURCE_CONTEXT", None)
    if actor.represented:
        env["AVIBE_CALLER_REMOTE"] = "1"
        env["AVIBE_CALLER_RESOURCE_CONTEXT"] = json.dumps(actor.snapshot, sort_keys=True, separators=(",", ":"))
    elif explicit_local:
        env["AVIBE_CALLER_REMOTE"] = "0"


def reconcile_poll_authority(env: dict[str, str], *, target_session_id: str | None,
                             logical_turn_id: str, attempt_id: str, native_session_id: str,
                             native_attempt_observed: bool = False) -> dict[str, str]:
    """Rebuild only the tool authority, from this native owner's exact durable initial batch."""
    from core.caller_context import (
        AVIBE_CALLER_REMOTE_ENV, AVIBE_CALLER_RESOURCE_CONTEXT_ENV, AVIBE_SESSION_ID_ENV,
    )
    from storage import message_deliveries as deliveries
    from storage.db import get_cached_sqlite_engine

    refused = {**env, AVIBE_CALLER_REMOTE_ENV: "1", AVIBE_CALLER_RESOURCE_CONTEXT_ENV: "{}"}
    if not logical_turn_id or not target_session_id or env.get(AVIBE_SESSION_ID_ENV, target_session_id) != target_session_id:
        return refused
    try:
        with get_cached_sqlite_engine().connect() as conn:
            turn = deliveries.get_turn(conn, logical_turn_id)
            if (not turn or turn["session_id"] != target_session_id or turn["backend"] != "opencode"
                    or turn["state"] not in ("starting", "active")
                    or (attempt_id and turn["start_attempt_id"] != attempt_id)):
                return refused
            native = turn.get("native_turn_id")
            if native and str(native).rpartition(":")[0] != f"opencode:{native_session_id}":
                return refused
            if not native and not (attempt_id and native_attempt_observed):
                return refused
            admitted = deliveries.turn_authority(conn, turn)
    except Exception:
        # A linked-but-unreadable record is not an unlinked legacy poll.
        return refused
    if AVIBE_CALLER_REMOTE_ENV in env or AVIBE_CALLER_RESOURCE_CONTEXT_ENV in env:
        admitted = admitted.agree(env_authority(env))
    result = {**env, AVIBE_SESSION_ID_ENV: target_session_id}
    apply_authority(result, admitted)
    return result


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _load_bindings(path: Path) -> dict[str, Any]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "sessions": {}}
    if not isinstance(loaded, dict) or not isinstance(loaded.get("sessions"), dict):
        # Never rewrite a damaged shared registry as if no other turn existed.
        raise ValueError("invalid OpenCode binding registry")
    return loaded


def stale_binding_token(session_id: str, desired: Mapping[str, str], *, path: str | Path | None) -> str | None:
    """Read the authority the native hook can still use. None means no excess grant.

    An empty token means the grant is live but cannot be attributed to a turn;
    the caller must not issue a Session-wide abort on this evidence.
    """
    entry = _load_bindings(Path(path) if path else binding_path())["sessions"].get(session_id)
    if not isinstance(entry, dict):
        return None
    expires = _binding_expiry(entry)
    if expires is None or expires <= _utc_now():
        return None
    current = env_authority(entry.get("env"))
    expected = env_authority(desired, implicit_local=True)
    if current == REFUSED or expected == LOCAL or current == expected:
        return None
    token = entry.get("binding_token")
    return token if isinstance(token, str) else ""


def owns_active_native_turn(target: str, logical: str, attempt: str, native: str) -> bool:
    """Prove the current owner, not merely that this Session once ran the Turn."""
    from storage import message_deliveries as deliveries
    from storage.db import get_cached_sqlite_engine

    if not all((target, logical, attempt, native)):
        return False
    with get_cached_sqlite_engine().connect() as conn:
        turn = deliveries.active_turn(conn, target)
        return bool(turn and turn["id"] == logical and turn["backend"] == "opencode"
                    and turn["state"] == "active" and turn["start_attempt_id"] == attempt
                    and str(turn.get("native_turn_id") or "").rpartition(":")[0] == f"opencode:{native}")


def _binding_expiry(entry: dict[str, Any]) -> datetime | None:
    # Exactly the UTC wire format accepted by shell.env. A refresh must never
    # repair an invalid lease into an effective grant.
    stamp = entry.get("expires_at")
    if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", stamp):
        return None
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return None


def _prune_sessions(sessions: dict[str, Any], now: datetime) -> dict[str, Any]:
    # Only collect entries known to have expired; leave opaque or legacy
    # entries belonging to other native Sessions untouched.
    return {key: entry for key, entry in sessions.items()
            if not isinstance(entry, dict) or (expiry := _binding_expiry(entry)) is None or expiry > now}


def _write_bindings(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        fchmod = getattr(os, "fchmod", None)
        if callable(fchmod):
            fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(path)
    finally:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)


def _binding_lock(path: Path):
    from storage.lock import MigrationFileLock

    return MigrationFileLock(path.with_suffix(path.suffix + ".lock"))


def bind_session(
    opencode_session_id: str,
    platform_payload: Mapping[str, object] | None,
    *,
    base_env: Mapping[str, str],
    working_dir: Path | str | None,
    ttl_hours: int = BINDING_TTL_HOURS,
    extra_env: Mapping[str, str] | None = None,
    binding_token: str | None = None,
    replace_existing: bool = True,
    path: str | Path | None = None,
    message: object | None = None,
    fallback_platform: object | None = None,
) -> bool:
    """Persist the caller env an OpenCode shell command will source.

    *message* is the turn's typed ``MessageContext``. Without it the binding carries
    caller IDENTITY only; with it the binding also carries the CREATION ORIGIN, which is
    what lets a Harness definition created by ``vibe task add`` inside this OpenCode
    session record the conversation it came from.
    """

    from core.agent_path import prepend_managed_tools_to_path

    session_id = str(opencode_session_id or "").strip()
    if not session_id:
        return False
    caller = caller_context_from_platform_payload(
        platform_payload,
        message=message,
        fallback_platform=fallback_platform,
    )
    env = caller.to_env() if caller is not None else {}
    actor = env_authority(env, implicit_local=True)
    typed = getattr(message, "delivery_authority", None)
    if isinstance(typed, DeliveryAuthority):
        actor = typed.agree(actor)
    if extra_env:
        env.update(
            (str(key), str(value))
            for key, value in extra_env.items()
            if str(key) and (str(value) or str(key) == "AVIBE_BUILTIN_SKILLS_ROOT")
        )
        supplied = env_authority(extra_env, implicit_local=True)
        if caller is None and not isinstance(typed, DeliveryAuthority):
            actor = supplied  # The restored env is the only producer on this path.
        elif any(key in extra_env for key in ("AVIBE_CALLER_REMOTE", "AVIBE_CALLER_RESOURCE_CONTEXT")):
            actor = actor.agree(supplied)
    prepend_managed_tools_to_path(
        env,
        base_env=base_env,
        working_dir=working_dir,
    )
    path = Path(path) if path is not None else binding_path()
    now = _utc_now()
    token = binding_token or secrets.token_hex(16)
    with _binding_lock(path):
        if not env:
            if not path.is_file():
                return False
            data = _load_bindings(path)
            existing_sessions = data.get("sessions", {})
            sessions = _prune_sessions(existing_sessions, now)
            existing = sessions.get(session_id)
            if replace_existing or (isinstance(existing, dict) and existing.get("binding_token") == token):
                sessions.pop(session_id, None)
            if sessions != existing_sessions:
                data["sessions"] = sessions
                _write_bindings(path, data)
            return False

        data = _load_bindings(path)
        sessions = _prune_sessions(data.get("sessions", {}), now)
        existing = sessions.get(session_id)
        if not replace_existing and session_id in sessions:
            if not isinstance(existing, dict) or existing.get("binding_token") != token:
                return False
            # Conditional publication is not admission. A damaged lease or
            # missing declaration cannot be rehabilitated from a second copy.
            prior = env_authority(existing.get("env")) if _binding_expiry(existing) else REFUSED
            if prior.represented:
                actor = prior if actor == LOCAL else prior.agree(actor)
        expires_at = now + timedelta(hours=max(1, int(ttl_hours)))
        # Only a live, explicit local binding can leave the server's anonymous-remote floor.
        apply_authority(env, actor, explicit_local=True)
        entry = {
            "env": env,
            "updated_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
            "binding_token": token,
        }
        if caller is not None:
            entry["caller_context"] = caller.to_metadata()
        sessions[session_id] = entry
        data["sessions"] = sessions
        _write_bindings(path, data)
    return True


def unbind_session(
    opencode_session_id: str,
    *,
    binding_token: str,
    path: str | Path | None = None,
) -> bool:
    """Remove exactly the active-Turn binding created by one caller."""

    session_id = str(opencode_session_id or "").strip()
    token = str(binding_token or "").strip()
    if not session_id or not token:
        return False
    path = Path(path) if path is not None else binding_path()
    with _binding_lock(path):
        if not path.is_file():
            return False
        data = _load_bindings(path)
        sessions = data.get("sessions", {})
        entry = sessions.get(session_id)
        if not isinstance(entry, dict) or entry.get("binding_token") != token:
            return False
        sessions.pop(session_id, None)
        data["sessions"] = sessions
        _write_bindings(path, data)
    return True


def refresh_session(
    opencode_session_id: str,
    *,
    binding_token: str,
    ttl_hours: int = BINDING_TTL_HOURS,
    path: str | Path | None = None,
) -> bool:
    """Extend exactly one live binding without changing its environment."""

    session_id = str(opencode_session_id or "").strip()
    token = str(binding_token or "").strip()
    if not session_id or not token:
        return False
    path = Path(path) if path is not None else binding_path()
    now = _utc_now()
    with _binding_lock(path):
        if not path.is_file():
            return False
        data = _load_bindings(path)
        sessions = _prune_sessions(data.get("sessions", {}), now)
        entry = sessions.get(session_id)
        if not isinstance(entry, dict) or entry.get("binding_token") != token:
            if sessions != data.get("sessions", {}):
                data["sessions"] = sessions
                _write_bindings(path, data)
            return False
        if _binding_expiry(entry) is None:
            return False
        entry["updated_at"] = now.isoformat()
        entry["expires_at"] = (now + timedelta(hours=max(1, int(ttl_hours)))).isoformat()
        sessions[session_id] = entry
        data["sessions"] = sessions
        _write_bindings(path, data)
    return True
