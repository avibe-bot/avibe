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


@dataclass(frozen=True)
class Prepared:
    key: str
    generation: str
    envelope: dict[str, Any] = field(repr=False)
    masked: str


@dataclass
class Resolution:
    values: dict[str, str] = field(default_factory=dict, repr=False)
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
        except AvaultAgentAuthorizationRequiredError:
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
            config = V2Config.load(self.config_path)
            for key, expected in (expected_plaintext or {}).items():
                item = BY_KEY[key]
                owner = item.owner(config)
                if getattr(owner, item.field, None) != expected or getattr(owner, item.field + "_ref", None):
                    prepared.pop(key, None)
            if prepared:
                with self.publishing(config, config, prepared):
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

    def _read(self, item: CredentialField, owner: Any, ref: str, generation: str) -> tuple[dict | None, str | None]:
        for attempt in range(3):
            if ref != item.key or not valid_generation(generation):
                return None, "corrupt_envelope"
            try:
                doc = json.loads(read_snapshot(self.path(ref, generation)))
                if (
                    not isinstance(doc, dict)
                    or doc.get("schema_version") != 1
                    or doc.get("key") != ref
                    or doc.get("generation") != generation
                    or not isinstance(doc.get("envelope"), dict)
                ):
                    return None, "corrupt_envelope"
                return {"key": ref, "envelope": doc["envelope"]}, None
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

    def resolve(self, config: V2Config, *, fields=FIELDS) -> Resolution:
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
                items.append(request)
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
        with config_file_lock(self.config_path):
            # Never collect using a recovered config's defaults.
            live = json.loads(read_snapshot(self.config_path))
            if not isinstance(live, dict):
                raise ValueError("invalid live config for garbage collection")
            retained = set()
            for item in FIELDS:
                data = _section(live, item)
                generation = data.get(item.field + "_generation")
                if data.get(item.field + "_ref") == item.key and valid_generation(generation):
                    retained.add(self.path(item.key, generation))
            count = 0
            cutoff = time.time() - grace_seconds
            # Do not collect another domain (e.g. a future Model Hub store)
            # using a reference index that only understands V2 config fields.
            for item in FIELDS:
                for path in (self.root / item.group).glob(f"default.{item.field}.*.envelope.json"):
                    generation = path.name.removeprefix(f"default.{item.field}.").removesuffix(".envelope.json")
                    if valid_generation(generation) and path not in retained and path.stat().st_mtime < cutoff:
                        path.unlink()
                        count += 1
            return count


def resolve_config_secrets(config: V2Config) -> Resolution:
    return SystemSecretStore().resolve(config)


ACTIVE_FIELDS = tuple(item for item in FIELDS if item.group != "remote.vibe_cloud")


def runtime_config(config: V2Config, *, fields=ACTIVE_FIELDS) -> V2Config:
    selected = [item for item in fields if getattr(item.owner(config), item.field + "_ref", None)]
    if not selected:
        return config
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
        setattr(owner, item.field + "_ref", None)
        setattr(owner, item.field + "_generation", None)
    return runtime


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


def live_sealing_enabled() -> bool:
    from vibe import api

    return sys.platform != "darwin" and api.avault_supports_system_secrets()
