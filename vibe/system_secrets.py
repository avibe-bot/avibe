"""Immutable per-generation custody of Avibe runtime credentials. No User Vault or DB access."""

from __future__ import annotations

import copy
import hmac
import json
import logging
import os
import secrets
import stat
import sys
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
from typing import Any, Iterator, Mapping

from config import paths
from config.atomic_io import read_snapshot, write_atomic
from config.credential_fields import BY_KEY, FIELDS, HOME_SIGNING_KEY, CredentialField, mask_secret_value, valid_generation
from config.v2_config import (
    AntigravityConfig, V2Config, VibeCloudRemoteAccessConfig, config_file_lock, config_file_locked,
    config_recovery_refusal, own_config_copies, try_config_file_lock,
)
from vibe.avault_agent import AvaultAgentAuthorizationRequiredError, AvaultAgentError

logger = logging.getLogger(__name__)


REMOTE_ACCESS_SEALING_ENABLED = True
# A version older than this form starts on a moved binding and keeps it, but remote access stays closed there. So
# whoever may still go back to one is moved later.
REMOTE_ACCESS_MOVE_WAIT_SECONDS = 7 * 24 * 3600
REMOTE_FIELDS = tuple(item for item in FIELDS if item.group == 'remote.vibe_cloud')
ACTIVE_FIELDS = tuple(item for item in FIELDS if item.group != "remote.vibe_cloud")
# The optional signer shares custody but never joins the mandatory pairing triple.
REMOTE_CUSTODY = (*REMOTE_FIELDS, HOME_SIGNING_KEY)
_STORED = {**BY_KEY, HOME_SIGNING_KEY.key: HOME_SIGNING_KEY}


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

    if isinstance(exc, api.AvaultStaleLoginSessionError):
        return 'stale_login_session'
    if isinstance(exc, api.AvaultOutsideGuiSessionError):
        return "outside_gui_session"
    if isinstance(exc, (api.AvaultAuthorizationRequiredError, AvaultAgentAuthorizationRequiredError)):
        return "keychain_authorization_required"
    if isinstance(exc, api.AvaultSystemEnvelopeError):
        return exc.code
    if isinstance(exc, api.AvaultError) and str(exc) in ('invalid system credential envelope', 'invalid envelope'):
        return 'corrupt_envelope'
    return 'avault_unavailable'


def remote_key_home() -> Path:
    """avault store of the Remote Access credentials: a key file of their own.

    They never ask the Keychain or a TPM, so a locked or ended login session,
    or a computer nobody has signed in to, cannot stop Remote Access.
    """
    return paths.get_remote_access_key_dir()


def _drop_unusable_key() -> None:
    """A key file cut short opens nothing, and avault neither uses nor replaces it."""
    key = remote_key_home() / "machine.key"
    try:
        found = key.lstat()
        if stat.S_ISREG(found.st_mode) and found.st_size != 32:
            key.unlink()
            logger.warning("Removed the damaged Remote Access key file: all its credentials are sealed anew")
    except FileNotFoundError:
        pass


def _store_of(key: str) -> dict[str, Path]:
    return {"home": remote_key_home()} if _STORED.get(key) in REMOTE_CUSTODY else {}


def _unseal(items: list[dict], *, bypass_agent: bool = False) -> list[dict]:
    from vibe import api

    if not items:
        return []
    if config_file_locked():
        raise RuntimeError('unseal under config lock')
    if not api.avault_supports_system_secrets():
        return [{"key": item["key"], "ok": False, "code": "avault_unavailable"} for item in items]
    # The resident agent holds this host's default key only.
    if not bypass_agent and os.name != 'nt' and not any(_store_of(item["key"]) for item in items):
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
            value = api.avault_system_unseal(key, item["envelope"], **_store_of(key))
            results.append({"key": key, "ok": True, "plaintext_bytes": value})
        except api.AvaultError as exc:
            results.append({"key": key, "ok": False, "code": _error_code(exc)})
    return results


def _verify(key: str, value: bytes) -> dict:
    from vibe import api

    if config_file_locked():
        raise RuntimeError('seal under config lock')
    store = _store_of(key)
    envelope = api.avault_system_seal(key, value, **store)
    if not hmac.compare_digest(value, api.avault_system_unseal(key, envelope, **store)):
        raise ValueError("system credential verification failed")
    return envelope


def _section(doc: dict, item: CredentialField) -> dict:
    node = doc
    for part in item.section.split("."):
        if not isinstance(node, dict):
            return {}
        node = node.get(part)
    return node if isinstance(node, dict) else {}


def _move_from() -> int | None:
    """From when on a plaintext binding of this home may move; None while no valid note says it."""
    try:
        start = json.loads(read_snapshot(paths.get_remote_access_move_path(), encoding="utf-8"))["from"]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    return start if type(start) is int and start <= time.time() + REMOTE_ACCESS_MOVE_WAIT_SECONDS else None


def _write_move_note(start: int, **more: bool) -> None:
    write_atomic(paths.get_remote_access_move_path(), json.dumps({"from": start, **more}))


def note_new_home() -> None:
    """This version has just made the home's database: no earlier one has run here, so nobody goes back to one."""
    from vibe.runtime import read_service_instance_lock_record

    try:
        # A command may do it before any service has run: the installer with a pairing key does.
        _write_move_note(0, **({} if read_service_instance_lock_record() else {"before_first_start": True}))
    except OSError:
        logger.info("The note of a new home was not written; its remote access moves after the usual wait")


def begin_move_wait_anew() -> None:
    """The version that ran last cannot open the moved form, and somebody who went back to it may do it again.

    A home that a command of this version has made, and in which no service has run yet, looks the same and does not wait.
    """
    note = paths.get_remote_access_move_path()
    try:
        made_here = json.loads(read_snapshot(note, encoding="utf-8")).get("before_first_start") is True
    except (OSError, ValueError, AttributeError, RecursionError):
        made_here = False
    try:
        if made_here:
            _write_move_note(0)
        else:
            note.unlink(missing_ok=True)
    except OSError:  # Never in the way of a start. A folder that refuses this refuses the move as well.
        logger.warning("The date of the remote access move could not be taken back", exc_info=True)


def _move_is_due() -> bool:
    start = _move_from()
    return start is not None and start <= time.time()


class SystemSecretStore:
    def __init__(self, config_path: Path | None = None, *, allow_remote_access_sealing: bool | None = None):
        self.config_path = config_path or paths.get_config_path()
        self.root = paths.get_state_dir() / "vault" / "system"
        self._allowed = allow_remote_access_sealing

    @cached_property
    def allow_remote_access_sealing(self) -> bool:
        return REMOTE_ACCESS_SEALING_ENABLED and _move_is_due() if self._allowed is None else self._allowed

    def path(self, key: str, generation: str) -> Path:
        item = _STORED[key]
        if not valid_generation(generation):
            raise ValueError("invalid system credential generation")
        return self.root / item.group / f"default.{item.field}.{generation}.envelope.json"

    @property
    def signer_record(self) -> Path:
        return remote_key_home() / 'home-signing.json'

    def signer_envelopes(self) -> Iterator[Path]:
        item = HOME_SIGNING_KEY
        return (self.root / item.group).glob(f'default.{item.field}.*.envelope.json')

    def retire_signers(self, keep: str | None = None) -> None:
        """Under the config writer lock, keep only the committed generation, if any."""
        current = self.path(HOME_SIGNING_KEY.key, keep) if keep else None
        for path in self.signer_envelopes():
            if path != current:
                path.unlink(missing_ok=True)
        if current is None:
            self.signer_record.unlink(missing_ok=True)

    def prepare(self, updates: Mapping[str, str | None]) -> dict[str, Prepared | None]:
        """No lock and no published envelope until every replacement verifies."""
        from config.platform_registry import get_platform_descriptor

        if all(updates.get(item.key) for item in REMOTE_FIELDS) and self.allow_remote_access_sealing:
            _drop_unusable_key()
        result = {}
        for key, value in updates.items():
            item = _STORED[key]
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
            masked = '****' if item == HOME_SIGNING_KEY or (key == _INSTANCE_KEY and _is_document(value)) else mask_secret_value(value)
            result[key] = Prepared(key, generation, _verify(key, value.encode()), masked)
        return result

    def prepare_live(self, updates: Mapping[str, str | None]) -> dict[str, Prepared | None]:
        """Only new explicit edits are eligible; never migrate a settings snapshot."""
        from vibe import api

        remote = {item.key for item in REMOTE_FIELDS}
        prepared = {key: None for key, value in updates.items() if value is None or value == ""}
        own = {key: value for key, value in updates.items() if value and key in remote}
        if own and self.allow_remote_access_sealing and api.avault_supports_system_secrets():
            prepared.update(self.prepare(own))
        replacements = {key: value for key, value in updates.items() if value and key not in remote}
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
                item = _STORED[key]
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
                    if previous is not None and item != HOME_SIGNING_KEY:
                        try:
                            # Windows refuses the call outright when asked not to follow links.
                            os.utime(previous, follow_symlinks=os.utime not in os.supports_follow_symlinks)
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
                if item == HOME_SIGNING_KEY:
                    target.home_signing_key_ref = key if update else None
                    target.home_signing_key_generation = update.generation if update else None
                    continue
                if not update and previous is not None:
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
            # The settings file is the commit point. An interruption after it was
            # replaced must not take back what it names; unsure, garbage
            # collection decides later.
            if published and not self._names_any(prepared):
                for path in published:
                    path.unlink(missing_ok=True)
            raise
        if HOME_SIGNING_KEY.key in prepared:
            signer = prepared[HOME_SIGNING_KEY.key]
            # A failed optional cleanup must not fail a committed pairing.
            # The next refresh retries; reset also sweeps in its replayable phase.
            with suppress(OSError):
                self.retire_signers(signer.generation if signer else None)
        for path in deleted:
            path.unlink(missing_ok=True)

    def _names_any(self, prepared: Mapping[str, Prepared | None]) -> bool:
        """Whether the settings file on disk names one of these generations, or cannot say."""
        try:
            live = json.loads(read_snapshot(self.config_path))
        except FileNotFoundError:
            return False
        except (OSError, ValueError, RecursionError):
            return True
        return any(update and _section(live, _STORED[key]).get(_STORED[key].field + "_generation") == update.generation
                   for key, update in prepared.items())

    def put_and_commit(
        self, updates: Mapping[str, str | None], *, expected_plaintext: Mapping[str, str] | None = None
    ) -> set[str]:
        if expected_plaintext is not None and any(item.key in updates for item in REMOTE_FIELDS):
            raise ValueError('Remote Access migration requires the complete binding')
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
                if item in REMOTE_CUSTODY:
                    return None, 'envelope_missing'  # Never substitute a different pairing generation.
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

    def resolve(self, config: V2Config, *, fields=ACTIVE_FIELDS, bypass_agent=False) -> Resolution:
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
            except OSError:
                error, request = 'avault_unavailable', None
            except (ValueError, RecursionError, TypeError):
                error, request = "corrupt_envelope", None
            if error:
                result.errors[item.key] = error
            if request:
                generation, envelope = request
                result.generations[item.key] = generation
                items.append({"key": item.key, "envelope": envelope})
        try:
            opened_items = _unseal(items, bypass_agent=True) if bypass_agent else _unseal(items)
            for opened in opened_items:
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
        # The signer also has a rollback record, not visible in an older
        # config. Only its own publication, replacement or reset collects it.
        managed = FIELDS if self.allow_remote_access_sealing else ACTIVE_FIELDS
        with config_file_lock(self.config_path):
            # A partially unreadable config can have its own recoverable refs.
            # Validate under the writer lock without making recovery backups,
            # then index the raw bytes (not normalized/defaulted sections).
            config = V2Config.load(self.config_path, recover=False)
            if config.has_saved_binding:
                return 0  # The file does not name what is in force.
            config.refresh_saved_binding(self.config_path)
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


CREDENTIAL_PRIORITY = ('ok', 'needs_reentry', 'outside_gui_session', 'needs_mac_approval')


def _state(reason):
    if reason == 'keychain_authorization_required':
        return 'needs_mac_approval'
    if reason in ('corrupt_envelope', 'envelope_missing', 'key_mismatch', 'invalid_domain', 'master_key_damaged'):
        return 'needs_reentry'
    return 'outside_gui_session'  # Unknown/transport failures are not proof of damage.


@dataclass(frozen=True)
class RemoteAccessCredentialStatus:
    state: str = 'ok'
    reason: str | None = None
    since: str | None = None

    @property
    def error(self) -> str | None:
        return {'needs_mac_approval': 'remote_access_credentials_locked',
                'outside_gui_session': 'remote_access_outside_gui_session',
                'needs_reentry': 'remote_access_credentials_corrupt'}.get(self.state)


class RemoteCredentialUnavailable(RuntimeError):
    pass


# Writers only take the short metadata lock. Never wait on an in-flight
# Keychain operation from a config transaction, even during invalidation.
_metadata = threading.Lock()
_opening = threading.Lock()
_local = threading.local()
_cache = {}
_incidents = {}
_revision = 0


def invalidate_remote_access_cache() -> None:
    global _revision
    with _metadata:
        _revision += 1
        _cache.clear()


def _remote_key(cloud, config_path=None):
    refs = tuple((getattr(cloud, f.field + '_ref', None), getattr(cloud, f.field + '_generation', None))
                 for f in REMOTE_FIELDS)
    if not any(r is not None or g is not None for r, g in refs):
        return None
    path = config_path or getattr(_local, 'config_path', None) or paths.get_config_path()
    return os.getpid(), Path(path).absolute(), refs


_INSTANCE_KEY = 'sys.remote.vibe_cloud.default.instance_secret'
_PROOF = 'instance_proof'


@dataclass(frozen=True)
class _InstanceProof:
    value: str = field(repr=False)
    generation: str


def _is_document(value: str) -> bool:
    return value.lstrip().startswith(('{', '[', '"', '\ufeff'))


def _split_instance_secret(values: dict, generation: str | None) -> None:
    """Keep only the filing name in the ordinary field. A document is never itself a credential."""
    if not _is_document(value := values.get(_INSTANCE_KEY, '')):
        return

    def unique(pairs):
        doc = dict(pairs)
        if len(doc) != len(pairs):
            raise ValueError('ambiguous instance credential')
        return doc

    def valid(part):
        # The mail transport also rejects joined header values and values over 512 bytes.
        return (isinstance(part, str) and 0 < len(part) <= 512 and part.isascii() and part.isprintable()
                and ' ' not in part and ',' not in part)

    doc = json.loads(value, object_pairs_hook=unique)
    if (not generation or not isinstance(doc, dict) or doc.keys() != {'v', 'name', 'proof'}
            or type(doc['v']) is not int or doc['v'] != 1 or doc['name'] == doc['proof']
            or not valid(doc['name']) or not valid(doc['proof'])):
        raise ValueError('unsupported instance credential')
    values[_INSTANCE_KEY] = doc['name']
    values[_PROOF] = _InstanceProof(doc['proof'], generation)


_SESSION_KEY = 'sys.remote.vibe_cloud.default.session_secret'
_SIGNING = 'session_signing'


def _split_session_keys(values: dict) -> None:
    """A session credential is one secret, or a document with a signing key of its own.

    The document keeps the first secret as the name this pairing's devices are
    filed under. What this version cannot read is never called damage: that
    would offer to bind the computer again.
    """
    if not (value := values.get(_SESSION_KEY, '')).startswith('{'):
        return
    doc = json.loads(value)
    signing, filing, until = doc['signing_key'], doc['filing_key'], doc['filing_key_verifies_until']
    if (type(doc['v']) is not int or doc['v'] != 1 or type(until) is not int
            or not all(isinstance(secret, str) and secret.strip() for secret in (signing, filing))):
        raise ValueError('unsupported session credential')
    values[_SESSION_KEY] = filing
    values[_SIGNING] = signing, until


def _open_remote(cloud, key, *, bypass_agent=False):
    from types import SimpleNamespace

    config = SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=cloud))
    result = SystemSecretStore(key[1]).resolve(config, fields=REMOTE_FIELDS, bypass_agent=bypass_agent)
    for item, (ref, generation) in zip(REMOTE_FIELDS, key[-1]):
        if ref is None and generation is None:
            continue
        if ref != item.key or not valid_generation(generation):
            result.errors[item.key] = 'corrupt_envelope'
        elif not result.values.get(item.key, '').strip():
            result.errors.setdefault(item.key, 'corrupt_envelope' if item.key in result.values else 'avault_unavailable')
    try:
        _split_instance_secret(result.values, result.generations.get(_INSTANCE_KEY))
    except (ValueError, KeyError, TypeError, RecursionError):
        result.errors.setdefault(_INSTANCE_KEY, 'unsupported_credential')
    try:
        _split_session_keys(result.values)
    except (ValueError, KeyError, TypeError, RecursionError):
        result.errors.setdefault(_SESSION_KEY, 'unsupported_credential')
    if not result.errors:
        return result.values, RemoteAccessCredentialStatus()
    reason = max(result.errors.values(), key=lambda r: CREDENTIAL_PRIORITY.index(_state(r)))
    state = _state(reason)
    with _metadata:
        old = _incidents.get(key)
    since = old.since if old and old.state == state else datetime.now(timezone.utc).isoformat()
    return {}, RemoteAccessCredentialStatus(state, reason, since)


def _lookup_remote(cloud, key, fresh=False):
    if key is None:
        return {}, RemoteAccessCredentialStatus()
    pinned = getattr(_local, 'pinned', {})
    if key in pinned and not fresh:
        return pinned[key]

    def cached():
        with _metadata:
            entry = _cache.get(key)
        if entry and not fresh and (not entry[1].error or time.monotonic() - entry[2] < 5):
            return entry[:2]

    if hit := cached():
        return hit
    if config_file_locked() or getattr(_local, 'admitted', False):
        return {}, RemoteAccessCredentialStatus('outside_gui_session', 'credential_changed')
    with _opening:
        if hit := cached():
            return hit
        with _metadata:
            revision = _revision
        values, status = _open_remote(cloud, key)
        with _metadata:
            if revision == _revision:
                if len(_cache) >= 4:
                    _cache.pop(next(iter(_cache)))
                _cache[key] = values, status, time.monotonic()
                if status.error:
                    if len(_incidents) >= 8:
                        _incidents.pop(next(iter(_incidents)))
                    _incidents[key] = status
                else:
                    _incidents.pop(key, None)
        return values, status


def resolve_remote_access(config, *, fresh=False, bypass_agent=False) -> tuple[VibeCloudRemoteAccessConfig, RemoteAccessCredentialStatus]:
    """Resolve only this snapshot's immutable generations. Never mutate a settings object."""
    cloud = config.remote_access.vibe_cloud if hasattr(config, 'remote_access') else config
    key = _remote_key(cloud)
    if key and bypass_agent:
        # Successor proof is independent of both the resident key and all
        # service caches. A timed-out probe must never hold _opening.
        values, status = _open_remote(cloud, key, bypass_agent=True)
    else:
        values, status = _lookup_remote(cloud, key, fresh)
    if hasattr(cloud, '_asdict'):
        runtime = VibeCloudRemoteAccessConfig(**{k: v for k, v in cloud._asdict().items() if k != 'credentials'})
    else:
        runtime = copy.copy(cloud)
    if key:
        runtime._runtime_only = True
        for item, (ref, generation) in zip(REMOTE_FIELDS, key[-1]):
            if ref is not None or generation is not None or status.error:
                setattr(runtime, item.field, values.get(item.key, ''))
                setattr(runtime, item.field + '_ref', None)
                setattr(runtime, item.field + '_generation', None)
        runtime._session_signing = values.get(_SIGNING)
        runtime._instance_proof = values.get(_PROOF)
    return runtime, status


def pin_pairing_publication(config, prepared, pairing):
    """Only reuse verified input for the exact generation committed by this writer."""
    cloud = config.remote_access.vibe_cloud
    values = {}
    for item in REMOTE_FIELDS:
        update = prepared.get(item.key)
        if (not update or getattr(cloud, item.field) or getattr(cloud, item.field + '_ref') != item.key
                or getattr(cloud, item.field + '_generation') != update.generation):
            raise ValueError('pairing_reconciliation_failed')
        values[item.key] = pairing[item.field]
    key = _remote_key(cloud)
    with _metadata:
        if key not in _cache and len(_cache) >= 4:
            _cache.pop(next(iter(_cache)))
        _cache[key] = values, RemoteAccessCredentialStatus(), time.monotonic()
        _incidents.pop(key, None)


def instance_proof(cloud: VibeCloudRemoteAccessConfig) -> str:
    """What a resolved snapshot sends to the issuer, never the source of a local name."""
    if _remote_key(cloud) is not None or not cloud.instance_secret:
        raise RemoteCredentialUnavailable('remote_access_outside_gui_session')
    proof = getattr(cloud, '_instance_proof', None)
    return proof.value if proof else cloud.instance_secret


def request_credentials(cloud: VibeCloudRemoteAccessConfig) -> tuple[str, str, str] | None:
    """The runtime tuple for transport only. Keep the same admission and normalization."""
    if _remote_key(cloud) is not None:
        if not cloud.enabled:
            return None
        cloud, status = resolve_remote_access(cloud)
        if status.error:
            return None
    if not (identity := cloud.runtime_credentials()):
        return None
    return identity[0], identity[1], instance_proof(cloud).strip()


def require_remote_access(config):
    cloud, status = resolve_remote_access(config)
    if status.error:
        raise RemoteCredentialUnavailable(status.error)
    return cloud


@contextmanager
def remote_config_lock(config_path=None, *, nonblocking=False, before_lock=None, expected=None,
                       fresh=False, release_config=False):
    """Pin before outer locks; optionally retain just admission across several transactions."""
    from contextlib import ExitStack, nullcontext

    lock = try_config_file_lock if nonblocking else config_file_lock
    path = config_path or getattr(_local, 'config_path', None) or paths.get_config_path()
    if config_file_locked():
        if before_lock is not None or fresh or release_config:
            raise RuntimeError('cannot acquire outer locks or refresh custody inside config lock')
        expected_cloud = getattr(getattr(expected, 'remote_access', None), 'vibe_cloud', None)
        if expected_cloud is not None and (key := _remote_key(expected_cloud, path)):
            if key not in getattr(_local, 'pinned', {}):
                raise RuntimeError('cannot pin unpinned expected remote credentials inside config lock')
        with lock(config_path):
            yield
        return

    def read():
        try:
            return V2Config.read_network(path, recover=False).remote_access.vibe_cloud
        except (FileNotFoundError, ValueError, OSError):
            return None  # Let the owner apply its normal missing/recovered-file policy.

    for _ in range(4):
        pins = {}
        for cloud in (getattr(getattr(expected, 'remote_access', None), 'vibe_cloud', None), read()):
            if cloud is not None and (key := _remote_key(cloud, path)):
                pins[key] = _lookup_remote(cloud, key, fresh)
        with before_lock() if before_lock else nullcontext(), ExitStack() as transaction:
            transaction.enter_context(lock(path))
            current = read()
            if current is not None and (key := _remote_key(current, path)) and key not in pins:
                continue
            previous = vars(_local).copy()
            _local.pinned = pins
            _local.config_path = path
            _local.admitted = True
            try:
                if release_config:
                    transaction.close()
                yield
            finally:
                vars(_local).clear()
                vars(_local).update(previous)
            return
    raise TimeoutError('remote credential generation changed')


def try_remote_config_lock(config_path=None):
    return remote_config_lock(config_path, nonblocking=True)


def controller_health(health) -> dict:
    """Reflect later controller observations, not just its startup snapshot."""
    from dataclasses import replace

    with _metadata:
        if not _incidents and health.remote_access == 'ok':
            return health.summary()
    try:
        cloud = V2Config.read_network(recover=False).remote_access.vibe_cloud
    except (OSError, ValueError):
        return health.summary()
    # What failed at the start, or since, is kept with the credentials it failed for. Binding again puts others in their
    # place, in the page's process: about those this one knows nothing bad.
    with _metadata:
        status = _incidents.get(_remote_key(cloud))
    return replace(health, remote_access=status.state if status else 'ok',
                   remote_access_since=status.since if status else None).summary()


def _legacy_state(state: str, *, for_platform: bool = False) -> str:
    if state == 'outside_gui_session':
        return 'needs_reentry' if for_platform else 'ok'
    return state


def remote_health(controller: dict) -> dict:
    from vibe.upgrade import is_desktop_managed_runtime

    try:
        cloud = V2Config.read_network(recover=False).remote_access.vibe_cloud
    except (OSError, ValueError):
        cloud = VibeCloudRemoteAccessConfig()
    _, observed = resolve_remote_access(cloud)
    states = [controller.get('remote_access', 'ok'), observed.state]
    worst = max(states, key=CREDENTIAL_PRIORITY.index)
    since = min((s for state, s in zip(states, (controller.get('remote_access_since'), observed.since))
                 if state == worst and s), default=None)
    storage = 'sealed' if cloud.has_sealed_credentials() else 'plain'
    controller_state = _legacy_state(controller.get('state', 'ok'), for_platform=bool(controller.get('affected_platforms')))
    overall = max(controller_state, _legacy_state(worst), key=CREDENTIAL_PRIORITY.index)
    platform_state = controller.get('platform_state', controller.get('state', 'ok') if controller.get('affected_platforms') else 'ok')
    affected = controller.get('platform_affected', controller.get('affected_platforms', []))
    legacy_platform_state = _legacy_state(platform_state, for_platform=bool(affected))
    legacy_affected = controller.get('affected_platforms', []) if controller.get('state') == legacy_platform_state else affected
    return {**controller, 'remote_access': worst, 'remote_access_since': since,
            'platform_state': platform_state, 'platform_affected': affected,
            'affected_platforms': legacy_affected if overall == legacy_platform_state else [],
            'remote_access_storage': storage, 'desktop_managed': bool(is_desktop_managed_runtime()),
            'outside_gui_session': controller.get('outside_gui_session', []),
            'state': overall}


def wake_after_authorization() -> None:
    """Called on the authorization worker, not the ASGI event loop."""
    from vibe import internal_client, remote_access
    import asyncio

    invalidate_remote_access_cache()

    def poke():
        try:
            asyncio.run(internal_client.reconcile_platforms())
        except Exception:
            logger.info('Controller credential refresh deferred')

    threading.Thread(target=poke, daemon=True, name='credential-recovery').start()
    try:
        _, status = resolve_remote_access(V2Config.read_network(recover=False))
        if not status.error and remote_access._connector_requested_path().is_file():
            remote_access.restore_connector()
    except Exception:
        logger.info('Remote credential refresh deferred')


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
        len(resolved.errors),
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
    return _referenced_fields(config, (*fields, *REMOTE_FIELDS))


def controller_config(config: V2Config):
    """Build the runtime transport roster; never edit the configured roster on disk."""
    from config.credential_fields import PlatformCredentialHealth
    from config.v2_compat import to_app_config

    # Startup preloads the same custody dependencies for both domains. Keep
    # the remote batch in its generation cache, not the long-lived AppConfig.
    selected = tuple(item for item in controller_secret_fields(config) if item not in REMOTE_FIELDS)
    runtime, errors = _resolved_runtime(config, selected)
    _, remote = resolve_remote_access(config)
    if not errors and not remote.error:
        return to_app_config(runtime)
    if runtime is config:
        runtime = copy.deepcopy(config)
    approval, outside, reentry = set(), set(), set()
    for key, code in errors.items():
        platform = BY_KEY[key].section
        if platform in runtime.platforms.enabled:
            {'needs_mac_approval': approval, 'outside_gui_session': outside, 'needs_reentry': reentry}[_state(code)].add(platform)
    paused = approval | outside | reentry
    runtime.platforms.enabled = [p for p in runtime.platforms.enabled if p not in paused]
    runtime.platforms.validate()
    runtime.platform = runtime.platforms.primary
    app = to_app_config(runtime)
    app.system_credentials = PlatformCredentialHealth(tuple(sorted(approval)), tuple(sorted(reentry)),
                                                       tuple(sorted(outside)), remote.state, remote.since)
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


def _custody_installed() -> bool:
    from vibe import api

    if not api.avault_supports_system_secrets():
        # Don't install a managed pin known to be too old. force is required
        # when the old binary already satisfies ordinary User Vault readiness.
        if not api._version_at_least(api.AVAULT_VERSION, api.AVAULT_SYSTEM_SECRETS_MIN_VERSION):
            return False
        api.ensure_avault_installed(force=True)
        if not api.avault_supports_system_secrets():
            return False
    return True


def _migration_preflight() -> bool:
    if not _custody_installed():
        return False
    _verify("sys.internal.preflight.default.probe", secrets.token_bytes(32))
    return True


def _session_document(cloud: VibeCloudRemoteAccessConfig) -> str:
    """Copies of a settings file hold ``session_secret``, so another key signs from here on.

    A device that has not come back yet stays signed in for as long as an unused
    sign-in lasts anyway; its next ordinary renewal is signed with the new key.
    """
    from vibe.remote_access import PERSONAL_SESSION_TTL_SECONDS

    signing, until = cloud._session_signing or (
        secrets.token_urlsafe(32), int(time.time()) + PERSONAL_SESSION_TTL_SECONDS)
    return json.dumps({"v": 1, "signing_key": signing, "filing_key": cloud.session_secret,
                       "filing_key_verifies_until": until})


def _migrate_remote(store: SystemSecretStore, cloud: VibeCloudRemoteAccessConfig, cancel_event) -> str | None:
    """Move the binding, or say in one fixed word what was in the way."""
    from vibe import binding_admission, remote_access
    from vibe.runtime import service_credential_migration_ready

    def blocked():
        return (os.path.lexists(remote_access._pending_pairing_path())
                or binding_admission.reset_in_progress() or (cancel_event and cancel_event.is_set())
                or not service_credential_migration_ready())

    # Don't contact custody for a binding that is already changing. Drop
    # admission over IPC and take it again for the actual publication.
    with binding_admission.admitted('credential_migration'):
        if blocked():
            return 'binding_changing'
    if not _custody_installed():
        return 'avault_missing'
    if blocked():
        return 'binding_changing'
    # Release N can rotate just the session back to plaintext. Reverify the
    # other generations directly; never replace a missing or locked reference.
    resolved = cloud
    if cloud.has_sealed_credentials():
        resolved, status = resolve_remote_access(cloud, bypass_agent=True)
        if status.error:
            return 'not_opened'
    # A partial migration must not overwrite a sealed pair with its filing name.
    updates = {item.key: getattr(resolved, item.field) for item in REMOTE_FIELDS}
    if getattr(resolved, '_instance_proof', None):
        del updates[_INSTANCE_KEY]
    updates[_SESSION_KEY] = _session_document(resolved)
    try:
        prepared = store.prepare(updates)
    except Exception:
        return 'not_sealed'
    if not all(prepared.get(key) for key in updates):
        return 'not_sealed'
    # Recheck the full snapshot with exclusive binding admission held.
    with binding_admission.admitted('credential_migration'), config_file_lock(store.config_path):
        config = V2Config.load(store.config_path, recover=False)
        if config.remote_access.vibe_cloud != cloud:
            return 'settings_changed'
        if blocked():
            return 'binding_changing'
        with store.publishing(config, config, prepared):
            config.save(store.config_path)
    return None


_QUICK_MOVE_TRIES = 12
_move_tries = 0  # In a row, by this run of the service.
# Gone by itself, mostly within seconds of a start. Custody or a disk that refuses keeps the ordinary pace.
_PASSING = frozenset({'binding_busy', 'binding_changing', 'avault_missing', 'settings_changed'})


def _move_remote(store: SystemSecretStore, cloud: VibeCloudRemoteAccessConfig, cancel_event) -> bool:
    """Whether to look again soon."""
    global _move_tries
    from vibe import api, binding_admission

    _move_tries += 1
    quick = _move_tries <= _QUICK_MOVE_TRIES
    try:
        # A quick look finds the avault another process has installed by then; it does not fetch one again itself.
        if quick and _move_tries > 1 and not api.avault_supports_system_secrets():
            reason = 'avault_missing'
        else:
            reason = _migrate_remote(store, cloud, cancel_event)
    except binding_admission.OperationBusy:
        reason = 'binding_busy'
    except Exception:
        reason = 'group_not_committed'
    if reason is None:
        _move_tries = 0
        return False
    logger.info('plaintext_deferred reason=remote_%s try=%d', reason, _move_tries)
    return quick and reason in _PASSING


_old_copies_blanked = False


def _blank_old_copies(config: V2Config, path: Path) -> None:
    """Take the moved values out of the older copies of ``config.json`` that Avibe itself wrote; the rest of a copy stays.

    Only once a later start has opened them: on the day of the move a copy may still be the way back.
    """
    global _old_copies_blanked
    from vibe.runtime import process_create_time

    started, sealed = process_create_time(os.getpid()), config.remote_access.vibe_cloud
    if _old_copies_blanked or not started or not sealed.has_sealed_credentials():
        return
    store = SystemSecretStore(path)
    if any(store.path(item.key, getattr(sealed, item.field + "_generation")).stat().st_mtime >= started for item in REMOTE_FIELDS):
        return  # Sealed by this very run of the service, whatever the age of the key.
    cloud, status = resolve_remote_access(config, bypass_agent=True)
    if status.error:
        return
    # From the opening quote on: a damaged file may end before the closing one.
    values = [json.dumps(value, ensure_ascii=ascii)[:-1].encode()
              for item in REMOTE_FIELDS if (value := getattr(cloud, item.field)) for ascii in (True, False)]
    blanked = kept = 0
    for copy_path in own_config_copies(path):
        try:
            info = copy_path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                continue
            old = new = copy_path.read_bytes()  # As bytes: a copy of a damaged file is not JSON, and holds them all the same.
            for value in values:
                new = new.replace(value, b'"')
            if new != old:
                write_atomic(copy_path, new, mode=stat.S_IMODE(info.st_mode))
                os.utime(copy_path, ns=(info.st_atime_ns, info.st_mtime_ns))
                blanked += 1
        except OSError:  # One that refuses keeps its own values only; the next start tries it again.
            kept += 1
    _old_copies_blanked = True
    if blanked or kept:
        logger.info("Remote access credentials blanked in older copies of the settings: %d, not possible in %d", blanked, kept)


def maintain_config_credentials(cancel_event=None) -> bool:
    """Service-owned worker pass. False means it needs another look soon."""
    from vibe.runtime import service_credential_migration_ready

    if not service_credential_migration_ready() or (cancel_event and cancel_event.is_set()):
        return False
    store, again = SystemSecretStore(), False
    try:
        # Recovery normally secures a copy of the original config. A
        # migrator must not make plaintext backups, even on a bad read.
        config = V2Config.load(store.config_path, recover=False)
        if config.has_saved_binding:  # An older copy was put back whose credentials had been blanked.
            with config_file_lock(store.config_path):
                config = V2Config.load(store.config_path, recover=False)
                config.save(store.config_path)
        cloud = config.remote_access.vibe_cloud
        if REMOTE_ACCESS_SEALING_ENABLED:
            start = _move_from()
            if cloud.has_sealed_credentials():
                if start != 0:  # It has moved: no clock set back makes it wait again.
                    _write_move_note(0)
            elif start is None:  # The first confirmed start of a version that moves.
                _write_move_note(int(time.time()) + REMOTE_ACCESS_MOVE_WAIT_SECONDS)
        if (store.allow_remote_access_sealing and any(getattr(cloud, item.field) for item in REMOTE_FIELDS)
                and all(cloud.has_credential(item.field) for item in REMOTE_FIELDS)):
            again = _move_remote(store, cloud, cancel_event)
            if again and _move_tries > 1:
                return False  # A quick look is for the move alone; the rest of the pass keeps its own pace.
        if _automatic_sealing_allowed():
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
        try:
            _blank_old_copies(V2Config.load(store.config_path, recover=False), store.config_path)
        except Exception:
            logger.info("Older copies of the settings keep their remote access credentials for now")
    return not again
