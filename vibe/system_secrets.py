"""Immutable per-generation custody of Avibe runtime credentials. No User Vault or DB access."""

from __future__ import annotations

import copy
import hmac
import json
import logging
import os
import secrets
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from config import paths
from config.atomic_io import read_snapshot, write_atomic
from config.credential_fields import BY_KEY, FIELDS, CredentialField, mask_secret_value, valid_generation
from config.v2_config import AntigravityConfig, V2Config, config_file_lock, config_recovery_refusal
from vibe.avault_agent import AvaultAgentAuthorizationRequiredError, AvaultAgentError

logger = logging.getLogger(__name__)
ACTIVE_FIELDS = tuple(item for item in FIELDS if item.group != "remote.vibe_cloud")


@dataclass(frozen=True)
class Prepared:
    key: str
    generation: str
    envelope: dict[str, Any] = field(repr=False)
    masked: str


@dataclass
class Resolution:
    values: dict[str, str] = field(default_factory=dict, repr=False)
    generations: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    elapsed_ms: float = 0


def _error_code(exc: Exception) -> str:
    from vibe import api

    if isinstance(exc, api.AvaultOutsideGuiSessionError):
        return "outside_gui_session"
    if isinstance(exc, (api.AvaultAuthorizationRequiredError, AvaultAgentAuthorizationRequiredError)):
        return "keychain_authorization_required"
    if isinstance(exc, api.AvaultPreHandoffError):
        return "avault_unavailable"
    return "corrupt_envelope"


def _unseal(items: list[dict]) -> list[dict]:
    from vibe import api

    if not items:
        return []
    if not api.avault_supports_system_secrets():
        return [{"key": item["key"], "ok": False, "code": "avault_unavailable"} for item in items]
    if os.name != "nt":
        manager = api._avault_agent_manager()
        try:
            manager.ensure_running()
            # Never entrust values to an old executable or different master store.
            # Leave resident grants intact; do not kill a mismatched agent.
            if manager.serves_current_binary():
                return manager.client().system_unseal(items=items)
        except AvaultAgentAuthorizationRequiredError as exc:
            api._raise_if_agent_authorization_required(exc)
            raise
        except (AvaultAgentError, OSError):
            pass  # The read-only operation may safely fall back to the same CLI store.
    results = []
    for item in items:
        key = item["key"]
        try:
            value = api.avault_system_unseal(key, item["envelope"])
            results.append({"key": key, "ok": True, "plaintext_bytes": value})
        except api.AvaultError as exc:
            results.append({"key": key, "ok": False, "code": _error_code(exc)})
    return results


def _verify(key: str, value: bytes) -> dict:
    from vibe import api

    envelope = api.avault_system_seal(key, value)
    if not hmac.compare_digest(value, api.avault_system_unseal(key, envelope)):
        raise ValueError("system credential verification failed")
    return envelope


def _section(doc: dict, item: CredentialField) -> dict:
    node = doc
    for part in item.section.split("."):
        if not isinstance(node, dict):
            return {}
        node = node.get(part)
    return node if isinstance(node, dict) else {}


class SystemSecretStore:
    def __init__(self, config_path: Path | None = None, *, allow_remote_access_sealing: bool = False):
        self.config_path = config_path or paths.get_config_path()
        self.root = paths.get_state_dir() / "vault" / "system"
        self.allow_remote_access_sealing = allow_remote_access_sealing

    def path(self, key: str, generation: str) -> Path:
        item = BY_KEY[key]
        if not valid_generation(generation):
            raise ValueError("invalid system credential generation")
        return self.root / item.group / f"default.{item.field}.{generation}.envelope.json"

    def prepare(self, updates: Mapping[str, str | None]) -> dict[str, Prepared | None]:
        """No lock and no published envelope until every replacement verifies."""
        from config.platform_registry import get_platform_descriptor

        result = {}
        for key, value in updates.items():
            item = BY_KEY[key]
            if value is None or value == "":
                result[key] = None
                continue
            if item.group == "remote.vibe_cloud" and not self.allow_remote_access_sealing:
                raise ValueError("remote access credential cutover is not enabled")
            if not isinstance(value, str) or not value.strip():
                raise ValueError("invalid system credential value")
            if item.group.startswith("im."):
                get_platform_descriptor(item.section).create_config({item.field: value})
            generation = secrets.token_hex(16)
            result[key] = Prepared(key, generation, _verify(key, value.encode()), mask_secret_value(value))
        return result

    def prepare_live(self, updates: Mapping[str, str | None]) -> dict[str, Prepared | None]:
        """Only new explicit edits are eligible; never migrate a settings snapshot."""
        replacements = {
            key: value for key, value in updates.items() if value and BY_KEY[key].group != "remote.vibe_cloud"
        }
        prepared = {key: None for key, value in updates.items() if value is None or value == ""}
        if replacements and live_sealing_enabled():
            # Verify access before replacing any credential, and fail closed if
            # this compatible installation can't access its custody backing.
            _verify("sys.internal.preflight.default.probe", secrets.token_bytes(32))
            prepared.update(self.prepare(replacements))
        return prepared

    @contextmanager
    def publishing(
        self, base: V2Config | None, config: V2Config, prepared: Mapping[str, Prepared | None]
    ) -> Iterator[None]:
        """Caller holds config_file_lock, passes a lock-fresh base, and commits inside this scope."""
        published, deleted = [], []
        try:
            for key, update in prepared.items():
                item = BY_KEY[key]
                target = item.owner(config)
                if target is None:
                    if update is None:
                        continue
                    raise ValueError("missing credential config section")
                if base is not None and (refusal := config_recovery_refusal(base, item.section.split(".")[0])):
                    raise ValueError(refusal)
                old = item.owner(base)
                old_gen = getattr(old, item.field + "_generation", None)
                previous = (
                    self.path(key, old_gen)
                    if getattr(old, item.field + "_ref", None) == key and valid_generation(old_gen)
                    else None
                )
                if update:
                    # Start the reader grace period at retirement, not at the
                    # (possibly years-earlier) publication of the old envelope.
                    if previous is not None:
                        try:
                            os.utime(previous, follow_symlinks=False)
                        except FileNotFoundError:
                            pass
                    path = self.path(key, update.generation)
                    self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
                    path.parent.mkdir(mode=0o700, exist_ok=True)
                    if path.exists():
                        raise FileExistsError("system credential generation collision")
                    doc = {
                        "schema_version": 1,
                        "key": key,
                        "generation": update.generation,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "envelope": update.envelope,
                    }
                    write_atomic(path, json.dumps(doc))
                    published.append(path)
                elif previous is not None:
                    deleted.append(previous)
                if isinstance(target, AntigravityConfig):
                    # Only a stale-checked migration can carry the old authority.
                    target.api_key_inventory_binding = None
                setattr(target, item.field, None if item.field == "api_key" else "")
                setattr(target, item.field + "_ref", key if update else None)
                setattr(target, item.field + "_generation", update.generation if update else None)
                setattr(target, item.field + "_masked", update.masked if update else None)
            yield
        except BaseException:
            for path in published:
                path.unlink(missing_ok=True)
            raise
        for path in deleted:
            path.unlink(missing_ok=True)

    def put_and_commit(
        self, updates: Mapping[str, str | None], *, expected_plaintext: Mapping[str, str] | None = None
    ) -> set[str]:
        prepared = self.prepare(updates)
        with config_file_lock(self.config_path):
            config = V2Config.load(self.config_path, recover=expected_plaintext is None)
            for key, expected in (expected_plaintext or {}).items():
                item = BY_KEY[key]
                owner = item.owner(config)
                if getattr(owner, item.field, None) != expected or getattr(owner, item.field + "_ref", None):
                    prepared.pop(key, None)
            if prepared:
                gemini = "sys.agent.antigravity.default.api_key"
                binding = None
                if (expected_plaintext and gemini in expected_plaintext
                        and updates.get(gemini) == expected_plaintext[gemini] and (replacement := prepared.get(gemini))):
                    from modules.agents.antigravity.models import migrated_inventory_binding

                    binding = migrated_inventory_binding(config.agents.antigravity, replacement.generation)
                with self.publishing(config, config, prepared):
                    if binding:
                        config.agents.antigravity.api_key_inventory_binding = binding
                    config.save(self.config_path)
            return set(prepared)

    def update_backend(self, backend: str, value: str | None, mutate) -> V2Config:
        """Commit an explicit credential edit and companion auth settings together."""
        from config.v2_config import update_config_fields

        key = f"sys.agent.{backend}.default.api_key"
        prepared = self.prepare_live({key: value})
        with config_file_lock(self.config_path):
            try:
                base = V2Config.load(self.config_path)
            except FileNotFoundError:
                base = V2Config.default()
            if not prepared and getattr(BY_KEY[key].owner(base), "api_key_ref", None):
                raise ValueError("Cannot replace a stored credential without a compatible custody provider")
            if not prepared or (value is None and not getattr(BY_KEY[key].owner(base), "api_key_ref", None)):
                return update_config_fields(mutate, config_path=self.config_path)
            config = copy.deepcopy(base)
            mutate(config)
            with self.publishing(base, config, prepared):
                config.save(self.config_path)
            return config

    def delete_and_commit(self, keys) -> None:
        self.put_and_commit({key: None for key in keys})

    def reference_path(self, item: CredentialField, ref: str, generation: str | None) -> Path | None:
        """Resolve a field-bound reference without opening the envelope or starting avault."""
        if ref != item.key or not valid_generation(generation):
            return None
        return self.path(ref, generation)

    def _read(self, item: CredentialField, owner: Any, ref: str, generation: str) -> tuple[tuple[str, dict] | None, str | None]:
        for attempt in range(3):
            path = self.reference_path(item, ref, generation)
            if path is None:
                return None, "corrupt_envelope"
            try:
                doc = json.loads(read_snapshot(path))
                if (
                    not isinstance(doc, dict)
                    or doc.get("schema_version") != 1
                    or doc.get("key") != ref
                    or doc.get("generation") != generation
                    or not isinstance(doc.get("envelope"), dict)
                ):
                    return None, "corrupt_envelope"
                return (generation, doc["envelope"]), None
            except FileNotFoundError:
                try:
                    live_owner = item.owner(V2Config.load(self.config_path))
                except FileNotFoundError:
                    return None, None
                if not (new_ref := getattr(live_owner, item.field + "_ref", None)):
                    return None, None
                # A token and its recipient are one binding. Do not inject a
                # newly paired token into an old adapter's URL, proxy or tenant.
                # Only a rotation of this credential in the same context may
                # substitute a generation in a detached snapshot.
                allowed = {item.field + suffix for suffix in ("", "_ref", "_generation", "_masked")}
                if isinstance(live_owner, AntigravityConfig) and not live_owner.api_key_inventory_binding:
                    allowed.add("api_key_inventory_binding")
                if any(
                    value != getattr(live_owner, name, None)
                    for name, value in vars(owner).items()
                    if name not in allowed
                ):
                    return None, "credential_changed"
                new_generation = getattr(live_owner, item.field + "_generation", None)
                if (new_ref, new_generation) == (ref, generation):
                    return None, "envelope_missing"
                ref, generation = new_ref, new_generation
                if attempt == 2:
                    return None, "credential_changed"
        raise AssertionError("unreachable")

    def resolve(self, config: V2Config, *, fields=ACTIVE_FIELDS) -> Resolution:
        started = time.monotonic()
        result = Resolution()
        items = []
        for item in fields:
            owner = item.owner(config)
            ref = getattr(owner, item.field + "_ref", None)
            if not ref:
                continue
            try:
                request, error = self._read(item, owner, ref, getattr(owner, item.field + "_generation", None))
            except (ValueError, OSError, RecursionError, TypeError):
                error, request = "corrupt_envelope", None
            if error:
                result.errors[item.key] = error
            if request:
                generation, envelope = request
                result.generations[item.key] = generation
                items.append({"key": item.key, "envelope": envelope})
        try:
            for opened in _unseal(items):
                key = opened["key"]
                if opened["ok"]:
                    try:
                        result.values[key] = opened["plaintext_bytes"].decode("utf-8")
                    except UnicodeError:
                        result.errors[key] = "corrupt_envelope"
                else:
                    result.errors[key] = opened["code"]
        except Exception as exc:
            # A transport failure pauses only the requested ref-backed fields.
            result.errors.update((item["key"], _error_code(exc)) for item in items)
        result.elapsed_ms = (time.monotonic() - started) * 1000
        return result

    def gc_unreferenced_envelopes(self, grace_seconds: float = 600) -> int:
        managed = FIELDS if self.allow_remote_access_sealing else ACTIVE_FIELDS
        with config_file_lock(self.config_path):
            # A partially unreadable config can have its own recoverable refs.
            # Validate under the writer lock without making recovery backups,
            # then index the raw bytes (not normalized/defaulted sections).
            V2Config.load(self.config_path, recover=False)
            live = json.loads(read_snapshot(self.config_path))
            if not isinstance(live, dict):
                raise ValueError("invalid live config for garbage collection")
            retained = set()
            for item in managed:
                data = _section(live, item)
                generation = data.get(item.field + "_generation")
                if valid_generation(generation):
                    retained.add(self.path(item.key, generation))
            count = 0
            cutoff = time.time() - grace_seconds
            # Do not collect another domain (e.g. a future Model Hub store)
            # using a reference index that only understands V2 config fields.
            for item in managed:
                for path in (self.root / item.group).glob(f"default.{item.field}.*.envelope.json"):
                    generation = path.name.removeprefix(f"default.{item.field}.").removesuffix(".envelope.json")
                    if valid_generation(generation) and path not in retained and path.stat().st_mtime < cutoff:
                        path.unlink()
                        count += 1
            return count


def resolve_config_secrets(config: V2Config) -> Resolution:
    return SystemSecretStore().resolve(config)


def _referenced_fields(config: V2Config, fields) -> tuple[CredentialField, ...]:
    return tuple(item for item in fields if getattr(item.owner(config), item.field + "_ref", None))


def _resolved_runtime(config: V2Config, selected) -> tuple[V2Config, dict[str, str]]:
    if not selected:
        return config, {}
    resolved = SystemSecretStore().resolve(config, fields=selected)
    logger.info(
        "Resolved %d runtime credentials in %.1f ms; failures: %s",
        len(resolved.values),
        resolved.elapsed_ms,
        resolved.errors,
    )
    runtime = copy.deepcopy(config)
    runtime._runtime_only = True
    for item in selected:
        owner = item.owner(runtime)
        setattr(owner, item.field, resolved.values.get(item.key, ""))
        if item.group == "agent.antigravity" and item.key in resolved.values:
            # Detached readers can follow a rotation. Attribute ACP observations
            # to the generation actually opened, not the originally requested one.
            owner.api_key_generation = resolved.generations[item.key]
        else:
            setattr(owner, item.field + "_ref", None)
            setattr(owner, item.field + "_generation", None)
    return runtime, resolved.errors


def runtime_config(config: V2Config, *, fields=ACTIVE_FIELDS) -> V2Config:
    return _resolved_runtime(config, _referenced_fields(config, fields))[0]


def controller_secret_fields(config: V2Config) -> tuple[CredentialField, ...]:
    """Select runtime references without reading envelopes or opening credentials."""
    from config.platform_registry import get_platform_descriptor

    # Don't decrypt (or pause on) stored settings with no active transport
    # consumer. Telegram's adapter currently long-polls; it does not use a
    # webhook secret. Slack's socket adapter uses both tokens, not a signature.
    enabled = set(getattr(getattr(config, "platforms", None), "enabled", ()))
    fields = tuple(item for item in ACTIVE_FIELDS if not item.group.startswith("im.") or (
        item.section in enabled
        and item.field in get_platform_descriptor(item.section).runtime_reconcile_field_names()
    ))
    return _referenced_fields(config, fields)


def controller_config(config: V2Config):
    """Build the runtime transport roster; never edit the configured roster on disk."""
    from config.credential_fields import PlatformCredentialHealth
    from config.v2_compat import to_app_config

    runtime, errors = _resolved_runtime(config, controller_secret_fields(config))
    if not errors:
        return to_app_config(runtime)
    approval, reentry = set(), set()
    for key, code in errors.items():
        platform = BY_KEY[key].section
        if platform in runtime.platforms.enabled:
            (approval if code == "keychain_authorization_required" else reentry).add(platform)
    paused = approval | reentry
    runtime.platforms.enabled = [p for p in runtime.platforms.enabled if p not in paused]
    runtime.platforms.validate()
    runtime.platform = runtime.platforms.primary
    app = to_app_config(runtime)
    app.system_credentials = PlatformCredentialHealth(tuple(sorted(approval)), tuple(sorted(reentry)))
    return app


def antigravity_probe_config(config: V2Config) -> AntigravityConfig:
    """Materialize only the Gemini key, bound to this probe's endpoint and mode."""
    cfg = config.agents.antigravity
    if cfg.auth_mode != "gemini-api-key" or not cfg.api_key_ref:
        return cfg
    item = BY_KEY["sys.agent.antigravity.default.api_key"]
    return runtime_config(config, fields=(item,)).agents.antigravity


def consumer_value(config: V2Config, key: str) -> str:
    """Read one active consumer's credential, never other integrations' values."""
    item = BY_KEY[key]
    owner = item.owner(config)
    if getattr(owner, item.field + "_ref", None):
        return SystemSecretStore().resolve(config, fields=(item,)).values.get(key, "")
    return getattr(owner, item.field, "") or ""


def _automatic_sealing_allowed() -> bool:
    if sys.platform != "darwin":
        return True
    # Phase 0 signed macOS guest proof: Keychain-backed custody is prompt-free
    # inside a healthy Aqua GUI session (default LaunchAgent / Desktop App)
    # across fresh installs, signed avault upgrades, auto-update restarts, and
    # default locked screens, but unreachable outside a GUI session (SSH /
    # LaunchDaemon / pre-login boot). Never auto-seal outside a healthy Aqua
    # session; Remote Access fields remain excluded from ACTIVE_FIELDS.
    from vibe import api

    return api.macos_login_session_state() == "healthy"


def live_sealing_enabled() -> bool:
    from vibe import api

    return _automatic_sealing_allowed() and api.avault_supports_system_secrets()


def _migration_preflight() -> bool:
    from vibe import api

    if not api.avault_supports_system_secrets():
        # Don't install a managed pin known to be too old. force is required
        # when the old binary already satisfies ordinary User Vault readiness.
        if not api._version_at_least(api.AVAULT_VERSION, api.AVAULT_SYSTEM_SECRETS_MIN_VERSION):
            return False
        api.ensure_avault_installed(force=True)
        if not api.avault_supports_system_secrets():
            return False
    _verify("sys.internal.preflight.default.probe", secrets.token_bytes(32))
    return True


def maintain_config_credentials(cancel_event=None) -> bool:
    """Service-owned worker pass. False means readiness needs another check."""
    from vibe.runtime import service_credential_migration_ready

    if not service_credential_migration_ready() or (cancel_event and cancel_event.is_set()):
        return False
    store = SystemSecretStore()
    try:
        if _automatic_sealing_allowed():
            # Recovery normally secures a copy of the original config. A
            # migrator must not make plaintext backups, even on a bad read.
            config = V2Config.load(store.config_path, recover=False)
            plaintext = {
                item.key: value for item in ACTIVE_FIELDS
                if (value := getattr(item.owner(config), item.field, None))
                and not getattr(item.owner(config), item.field + "_ref", None)
            }
            if plaintext:
                if not _migration_preflight():
                    logger.info("plaintext_deferred reason=dependency_unavailable")
                else:
                    for key, value in plaintext.items():
                        if (cancel_event and cancel_event.is_set()) or not service_credential_migration_ready():
                            return False
                        try:
                            store.put_and_commit({key: value}, expected_plaintext={key: value})
                        except Exception:
                            logger.info("plaintext_deferred key=%s reason=field_not_committed", key)
    except Exception:
        logger.info("plaintext_deferred reason=preflight_unavailable")
    if _automatic_sealing_allowed() and not (cancel_event and cancel_event.is_set()):
        model_hub_root = paths.get_runtime_dir() / "model-hub" / "state"
        if model_hub_root.is_dir() and service_credential_migration_ready():
            from vibe.model_hub_runtime.state import EngineStateStore

            try:
                deferred = EngineStateStore(model_hub_root).migrate_plaintext_api_keys()
                if deferred:
                    logger.info("model_hub_plaintext_deferred count=%d", deferred)
            except Exception:
                logger.info("model_hub_plaintext_deferred reason=unavailable")
    if store.root.is_dir() and not (cancel_event and cancel_event.is_set()):
        try:
            store.gc_unreferenced_envelopes(grace_seconds=600)
        except Exception:
            logger.info("System credential cleanup deferred")
    return True
