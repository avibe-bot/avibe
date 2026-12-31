"""Instance identity for the browser account channel."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import os
import secrets
import stat
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit
from uuid import UUID

from jwt.exceptions import PyJWKClientConnectionError
from sqlalchemy.exc import SQLAlchemyError
from sqlite3 import Error as SQLiteError

from config.atomic_io import open_snapshot, write_atomic
from config.paths import get_state_dir
from config.v2_config import V2Config
from vibe.system_secrets import remote_config_lock as config_file_lock
from core import device_channel_release
from core.mobile_health_contract import MobileError
from storage import browser_publication, device_channel_registry
from storage.db import get_cached_sqlite_engine
from storage.lock import MigrationLockTimeout
from vibe import browser_channel_custody as custody
from vibe import browser_publication_recovery
from vibe.account_assertion import verify_rs256_assertion
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_in_progress
from vibe.browser_lan_addresses import LanCandidate, private_ipv4
from vibe.show_identity import ASSERTION_CLOCK_LEEWAY_SECONDS

_A2_HEADER = b"avibe.browser.a2.1\n"
_MAX_STATE_BYTES = 64 * 1024
_KEY_VERSION = 1
_MAX_ASSERTION_BYTES = 16 * 1024
_ASSERTION_LIFETIME = 60
_LINK_CLAIMS = (
    "v", "iss", "aud", "sub", "instance_id", "binding_id", "key_version",
    "challenge", "credential_digest", "account_session_id", "jti", "iat", "exp",
)


def credential_digest(credential: str) -> str:
    """Hash the raw 32-byte credential, as specified by the account-link protocol."""
    try:
        return custody.encode_field(hashlib.sha256(custody.decode_field(credential, 32)).digest())
    except ValueError:
        raise MobileError("invalid_frame", 400) from None


def _state_unavailable() -> MobileError:
    return MobileError("instance_eligibility_unavailable", 503)


@dataclass(frozen=True)
class RegisteredBrowserIdentity:
    config: V2Config = field(repr=False)
    static_key: custody.BrowserStaticKey = field(repr=False)
    binding_id: str
    key_version: int
    receipt_id: str

    @property
    def public_key(self) -> str:
        return self.static_key.public_key

    @property
    def key_fingerprint(self) -> str:
        return hashlib.sha256(custody.decode_field(self.public_key, 32)).hexdigest()

    async def respond(self, flight1: bytes) -> custody.BrowserHandshake:
        return await asyncio.to_thread(self._respond, flight1)

    def _respond(self, flight1: bytes) -> custody.BrowserHandshake:
        require_current_registration(self)
        result = custody.respond(_helper(self.config), _scope(self.config)[0], self.static_key, flight1)
        require_current_registration(self)
        return result


def _helper(config: V2Config) -> str:
    return str(config.agents.avault.cli_path or "avault")


def _scope(config: V2Config, *, db=None) -> tuple[str, str, str, str, str]:
    cloud = config.remote_access.vibe_cloud
    credentials = cloud.runtime_credentials()
    epoch = pairing_epoch(config)
    if reset_in_progress() or not credentials or not epoch:
        raise _state_unavailable()
    try:
        origin = urlsplit(credentials[0])
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username is not None
            or origin.password is not None
            or origin.query
            or origin.fragment
            or credentials[1] in {".", ".."}
        ):
            raise ValueError
    except ValueError:
        raise _state_unavailable() from None
    from vibe.remote_access import device_binding

    if _pairing_retired(binding=device_binding(config), epoch=epoch, db=db):
        raise _state_unavailable()
    return epoch, cloud.public_url, cloud.issuer, cloud.jwks_uri, cloud.instance_kind


def _pairing_retired(*, epoch, binding=None, db=None):
    from storage.device_registry import pairing_retired

    try:
        if db is not None:
            return pairing_retired(db, binding=binding, epoch=epoch)
        with get_cached_sqlite_engine(read_only=True, binding_read=True).connect() as conn:
            return pairing_retired(conn, binding=binding, epoch=epoch)
    except (SQLAlchemyError, SQLiteError, OSError, RuntimeError):
        raise _state_unavailable() from None


def require_current_registration(registration: RegisteredBrowserIdentity, *, db=None) -> None:
    try:
        active = _registered_slot(V2Config.load(), db=db)
        if (active["scope"] == list(_scope(registration.config, db=db))
                and (active["binding_id"], active["receipt_id"]) == (registration.binding_id, registration.receipt_id)):
            return
    except (OSError, ValueError, RecursionError):
        pass
    raise _state_unavailable() from None


def _key_path():
    return get_state_dir() / "browser-channel-key.json"


def _binding_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ValueError("Invalid browser binding")
    return value


def _read_key() -> dict | None:
    path = _key_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError("Invalid browser key file")
    with open_snapshot(path) as handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise ValueError("Invalid browser key file")
        # Do not prefetch beyond the prefix of a legacy development slot.
        if handle.read1(len(_A2_HEADER)) != _A2_HEADER:
            raise ValueError("Invalid browser key file")
        encoded = handle.read(_MAX_STATE_BYTES + 1)
    if len(encoded) > _MAX_STATE_BYTES:
        raise ValueError("Invalid browser key file")
    saved = custody.parse_document(encoded)
    if not isinstance(saved, dict) or saved.keys() != {"active"}:
        raise ValueError("Invalid browser key file")
    active = saved["active"]
    if active is not None:
        fields = {"pairing_epoch", "public_key", "sealed_key"}
        if not isinstance(active, dict) or active.keys() not in (fields, fields | {"scope", "binding_id", "receipt_id"}):
            raise ValueError("Invalid browser key file")
        epoch = custody.validate_epoch(active["pairing_epoch"])
        custody.static_key(active["public_key"], active["sealed_key"])
        if "scope" in active:
            scope = active["scope"]
            if (not isinstance(scope, list) or len(scope) != 5 or scope[0] != epoch
                    or not all(isinstance(item, str) for item in scope)):
                raise ValueError("Invalid browser registration scope")
            _binding_id(active["binding_id"])
            custody.decode_field(active["receipt_id"], 16)
    return saved


def _write_key(active: dict | None, *, durable: bool = False) -> None:
    encoded = json.dumps({"active": active}, separators=(",", ":")).encode("ascii")
    if len(encoded) > _MAX_STATE_BYTES:
        raise ValueError("Browser key state exceeds limit")
    write_atomic(_key_path(), _A2_HEADER + encoded, require_directory_sync=durable)


def _custody_digest(active):
    return hashlib.sha256(active["sealed_key"].encode("ascii")).hexdigest()


def _custody_matches(checkpoint, active, epoch):
    if active is None:
        return checkpoint.custody_digest is None
    if active["pairing_epoch"] != epoch:
        return False
    if checkpoint.custody_digest is None:
        return "binding_id" not in active
    if checkpoint.custody_digest != _custody_digest(active):
        return False
    if "binding_id" in active and (checkpoint.ack is None or active["binding_id"] != checkpoint.ack.binding_id):
        return False
    return all(item is None or (item.public_key, item.key_version) == (active["public_key"], _KEY_VERSION)
               for item in (checkpoint.ack, checkpoint.put))


def registered_epoch() -> str | None:
    """The pairing that this computer's browser key was made under, as its file says; ``None`` where it says nothing."""
    try:
        state = _read_key()
        return state["active"]["pairing_epoch"] if state and state["active"] else None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


def custody_intact(db, checkpoint, epoch):
    """Inspect local evidence only; never invoke the custody helper during readback."""
    state = _read_key()
    active = state["active"] if state else None
    if active and active["pairing_epoch"] != epoch and _pairing_retired(epoch=active["pairing_epoch"], db=db):
        active = None
    return _custody_matches(checkpoint, active, epoch)


def _registered_slot(config: V2Config, *, db=None, active=None) -> dict:
    scope = _scope(config, db=db)
    if active is None:
        saved = _read_key()
        active = saved["active"] if saved else None
    if not active or active.get("scope") != list(scope) or reset_in_progress():
        raise _state_unavailable()
    return active


def read_registration_evidence():
    """Return comparable facts without consulting current pairing availability."""
    try:
        saved = _read_key()
        active = saved["active"] if saved else None
        if active and "receipt_id" in active:
            fingerprint = hashlib.sha256(custody.decode_field(active["public_key"], 32)).hexdigest()
            return active, _KEY_VERSION, fingerprint
    except (OSError, ValueError, RecursionError):
        pass
    raise _state_unavailable() from None


def registration_allows(config: V2Config, binding_id: str, receipt_id: str, *, db=None) -> bool:
    """Check an exact local browser grant against closely held current state."""
    try:
        active = _registered_slot(config, db=db)
        return (active["binding_id"], active["receipt_id"]) == (binding_id, receipt_id)
    except (MobileError, OSError, ValueError, RecursionError):
        return False


def load_registered_browser_identity() -> RegisteredBrowserIdentity:
    """Read a previously published receipt and its opaque static-key record."""
    try:
        config = V2Config.load()
        active = _registered_slot(config)
        key = custody.static_key(active["public_key"], active["sealed_key"])
        return RegisteredBrowserIdentity(config, key, active["binding_id"], _KEY_VERSION, active["receipt_id"])
    except (ValueError, OSError, RecursionError):
        raise _state_unavailable() from None


def register_browser_identity(
    *, generation, publish_sequence: int | None = None, loopback_port: int | None = None,
    lan_candidates: list[LanCandidate] | None = None, endpoints_current=None,
) -> RegisteredBrowserIdentity:
    """Publish one Controller snapshot without holding the config lock over the PUT."""
    if not generation:
        raise MobileError("not_found", 404)
    controller_generation = device_channel_release.controller_number(generation)
    if controller_generation is not None:
        if type(publish_sequence) is not int or not 1 <= publish_sequence < 1 << 53:
            raise _state_unavailable()
    elif generation is not True or publish_sequence is not None:
        raise _state_unavailable()
    decision = device_channel_release.capture_browser_decision(generation=generation)
    lock = browser_publication.registration_lock()
    try:
        if lan_candidates is not None:
            _validate_lan_candidates(lan_candidates)
            lan_candidates = [candidate.copy() for candidate in lan_candidates]
        with lock:
            return _register_browser_identity(
                loopback_port, lan_candidates, decision=decision, generation=generation,
                controller_generation=controller_generation, publish_sequence=publish_sequence, endpoints_current=endpoints_current,
            )
    except (OSError, ValueError, RuntimeError, SQLAlchemyError, SQLiteError, MigrationLockTimeout):
        raise _state_unavailable() from None


def _validate_lan_candidates(candidates: list[LanCandidate]) -> None:
    if len(candidates) > 2:
        raise ValueError("Too many LAN candidates")
    seen = set()
    for candidate in candidates:
        if not isinstance(candidate, dict) or set(candidate) != {"host", "port"}:
            raise ValueError("Invalid LAN candidate")
        host, port = candidate["host"], candidate["port"]
        if not isinstance(host, str) or type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("Invalid LAN candidate")
        address = private_ipv4(host)
        if address in seen:
            raise ValueError("Duplicate LAN candidate")
        seen.add(address)


def _register_browser_identity(
    loopback_port: int | None, lan_candidates: list[LanCandidate] | None, *, decision, generation,
    controller_generation: int | None, publish_sequence: int | None, endpoints_current,
) -> RegisteredBrowserIdentity:
    from vibe.remote_access import BackendRequestError, _device_json_request, device_binding

    scope = decision.scope if decision is not None else None

    def require_current_scope(*, db=None):
        if db is not None:
            device_channel_release.check_browser_writer(db, decision, scope=scope)
        if controller_generation is not None:
            browser_publication.require(generation, db=db)
        try:
            current = _scope(V2Config.load(recover=False), db=db)
        except (OSError, ValueError, RuntimeError):
            raise _state_unavailable() from None
        if current != expected:
            raise _state_unavailable()
        if db is None:
            # Configuration I/O must precede the final incarnation check.
            device_channel_release.require_browser_account_channel(generation=generation)

    def require_current_endpoints(*, winner_proven=False):
        # This check is last inside each writer. An exact winner can settle
        # the frozen intent as history even when this publication is stale.
        if endpoints_current is not None and not endpoints_current() and not winner_proven:
            raise MobileError(browser_publication.VERIFICATION_PENDING, 503)

    def compare_and_clear(db):
        # A definitive registrar conflict still invalidates the exact receipt
        # during a temporary pause, but cannot clear a different generation or
        # a retired pairing. The current file and the decision must both match.
        from storage import browser_channel_lifecycle as lifecycle

        device_channel_release.check_browser_writer(db, decision, scope=scope, live=False)
        current = V2Config.load(recover=False)
        cloud = current.remote_access.vibe_cloud
        pinned = (pairing_epoch(current), cloud.public_url, cloud.issuer, cloud.jwks_uri, cloud.instance_kind)
        if ((controller_generation is not None and reset_in_progress())
                or current.load_warnings or pinned != expected or device_binding(current) != expected_binding
                or lifecycle.read(db) != getattr(decision, "decision", decision)
                or _pairing_retired(binding=expected_binding, epoch=pinned[0], db=db)):
            return
        if _read_key() == snapshot and "receipt_id" in active:
            require_current_endpoints()
            _write_key({name: active[name] for name in ("pairing_epoch", "public_key", "sealed_key")})

    with config_file_lock(), device_channel_registry.settings_writer() as db:
        device_channel_release.check_browser_writer(db, decision, scope=scope)
        if controller_generation is not None:
            checkpoint = browser_publication.require(generation, db=db)

        config = V2Config.load(recover=False)
        expected = _scope(config, db=db)
        # A session rotation during the PUT can leave only the new generation pinned.
        expected_binding = device_binding(config)
        epoch = expected[0]
        state = _read_key()
        active = state["active"] if state else None
        if active is not None and active["pairing_epoch"] != epoch:
            if not _pairing_retired(epoch=active["pairing_epoch"], db=db):
                raise _state_unavailable()
            active = None
    if active is None:
        if controller_generation is not None and checkpoint.custody_digest is not None:
            raise MobileError(browser_publication.PAIRING_REQUIRED, 503)
        key = custody.provision(_helper(config), epoch)
        with config_file_lock(), device_channel_registry.settings_writer() as db:
            require_current_scope(db=db)
            if _read_key() != state:
                raise _state_unavailable()
            active = {"pairing_epoch": epoch, "public_key": key.public_key, "sealed_key": key.sealed_key}
            _write_key(active, durable=controller_generation is not None)
    else:
        key = custody.static_key(active["public_key"], active["sealed_key"])
    snapshot = {"active": active}
    fields = {"public_key": key.public_key, "key_version": _KEY_VERSION}
    if loopback_port is not None:
        fields["loopback_port"] = loopback_port
    if lan_candidates is not None:
        fields["lan_candidates"] = lan_candidates
    if controller_generation is None:
        require_current_scope()
        require_current_endpoints()
        try:
            receipt = _device_json_request(config, "PUT", "browser-channel-key", fields, timeout=5.0)
        except BackendRequestError as error:
            if error.status == 409 and error.payload.get("error") in {"pairing_changed", "key_version_conflict"}:
                with config_file_lock(), device_channel_registry.settings_writer() as db:
                    compare_and_clear(db)
            raise _state_unavailable() from None
        binding_id = _binding_id(receipt.get("binding_id"))
        if type(receipt.get("key_version")) is not int or receipt["key_version"] != _KEY_VERSION:
            raise _state_unavailable()
    else:
        def send(method, payload):
            require_current_scope()
            if method in {"PUT", "POST"}:
                require_current_endpoints()
            try:
                return browser_publication_recovery.request(config, method, payload)
            except BackendRequestError as error:
                # GET/claim and ordering errors say nothing definitive about a
                # receipt. Only an exact registrar refusal of this PUT does.
                if (method == "PUT" and error.status == 409 and error.payload in (
                        {"error": "pairing_changed"}, {"error": "key_version_conflict"})):
                    with config_file_lock(), device_channel_registry.settings_writer() as db:
                        compare_and_clear(db)
                raise
            except (OSError, ValueError, RecursionError, http.client.HTTPException):
                raise MobileError(browser_publication.VERIFICATION_PENDING, 503) from None

        def commit(previous, updated, *, winner_proven=False):
            with config_file_lock(), device_channel_registry.settings_writer() as db:
                require_current_scope(db=db)
                if browser_publication.require(generation, db=db) != previous or _read_key() != snapshot:
                    raise _state_unavailable()
                require_current_endpoints(winner_proven=winner_proven)
                browser_publication.store(updated)

        if not _custody_matches(checkpoint, active, epoch):
            raise MobileError(browser_publication.PAIRING_REQUIRED, 503)
        if checkpoint.custody_digest is None:
            pinned = replace(checkpoint, custody_digest=_custody_digest(active))
            commit(checkpoint, pinned)
            checkpoint = pinned

        try:
            confirmed = browser_publication_recovery.verify(
                checkpoint, key=key.public_key, version=_KEY_VERSION,
                endpoints={name: fields[name] for name in ("loopback_port", "lan_candidates") if name in fields},
                next_sequence=publish_sequence, send=send, commit=commit,
                reissue=active.get("scope") != list(expected),
            )
        except ValueError:
            raise MobileError(browser_publication.VERIFICATION_PENDING, 503) from None
        binding_id = confirmed.binding_id
    with config_file_lock(), device_channel_registry.settings_writer() as db:
        try:
            require_current_scope(db=db)
        except MobileError:
            if controller_generation is None and active.get("binding_id") != binding_id:
                compare_and_clear(db)
            raise
        if _read_key() != snapshot:
            raise _state_unavailable()
        require_current_endpoints()
        if active.get("binding_id") == binding_id and active.get("scope") == list(expected):
            receipt_id = active["receipt_id"]
        else:
            receipt_id = secrets.token_urlsafe(16)
            _write_key({**active, "scope": list(expected), "binding_id": binding_id, "receipt_id": receipt_id},
                       durable=controller_generation is not None)
    return RegisteredBrowserIdentity(config, key, binding_id, _KEY_VERSION, receipt_id)


@dataclass(frozen=True)
class VerifiedBrowserLink:
    subject: str
    instance_id: str
    binding_id: str
    account_session_id: str
    credential_digest: str
    expires_at: int


def verify_browser_link_assertion(
    registration: RegisteredBrowserIdentity,
    token: str,
    *,
    challenge: str,
    digest: str,
) -> VerifiedBrowserLink:
    """Verify a browser-link proof for one challenge and one current registration."""
    cloud = registration.config.remote_access.vibe_cloud
    if not cloud.enabled or not cloud.instance_id or not cloud.issuer or not cloud.jwks_uri:
        raise _state_unavailable()
    try:
        if not isinstance(token, str) or not token or len(token.encode("utf-8")) > _MAX_ASSERTION_BYTES:
            raise ValueError
        custody.decode_field(challenge, 32)
        custody.decode_field(digest, 32)
        claims = verify_rs256_assertion(
            token,
            issuer=cloud.issuer,
            jwks_uri=cloud.jwks_uri,
            token_type="avibe-browser-link+jwt",
            audience=f"avibe-browser-link:{cloud.instance_id}",
            required_claims=_LINK_CLAIMS,
            leeway=ASSERTION_CLOCK_LEEWAY_SECONDS,
            strict_audience=True,
        )
        if (
            type(claims["v"]) is not int
            or claims["v"] != 1
            or type(claims["key_version"]) is not int
            or claims["key_version"] != registration.key_version
            or type(claims["iat"]) is not int
            or type(claims["exp"]) is not int
            or not 0 < claims["exp"] - claims["iat"] <= _ASSERTION_LIFETIME
            or any(not isinstance(claims[name], str) or not claims[name].strip() for name in ("sub", "jti"))
            or not isinstance(claims["account_session_id"], str)
            or str(UUID(claims["account_session_id"])) != claims["account_session_id"]
            or claims["instance_id"] != cloud.instance_id
            or claims["binding_id"] != registration.binding_id
            or claims["challenge"] != challenge
            or claims["credential_digest"] != digest
        ):
            raise ValueError
    except PyJWKClientConnectionError:
        raise _state_unavailable() from None
    except Exception:
        raise MobileError("invalid_assertion", 401) from None
    return VerifiedBrowserLink(
        claims["sub"], cloud.instance_id, registration.binding_id, claims["account_session_id"], digest, claims["exp"],
    )
