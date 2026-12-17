"""Instance identity for the browser account channel."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import stat
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import UUID

from jwt.exceptions import PyJWKClientConnectionError

from config.atomic_io import open_snapshot, write_atomic
from config.paths import get_state_dir
from config.v2_config import V2Config, config_file_lock
from core import device_channel_release
from core.mobile_health_contract import MobileError
from storage.lock import MigrationFileLock, MigrationLockTimeout
from vibe import browser_channel_custody as custody
from vibe.account_assertion import verify_rs256_assertion
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_in_progress
from vibe.show_identity import ASSERTION_CLOCK_LEEWAY_SECONDS

_A2_HEADER = b"avibe.browser.a2.1\n"
_A1_HEADER = b'{"pairing_epoch": "'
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

    async def respond(self, flight1: bytes) -> custody.BrowserHandshake:
        return await asyncio.to_thread(self._respond, flight1)

    def _respond(self, flight1: bytes) -> custody.BrowserHandshake:
        require_current_registration(self)
        result = custody.respond(_helper(self.config), _scope(self.config)[0], self.static_key, flight1)
        require_current_registration(self)
        return result


def _helper(config: V2Config) -> str:
    return str(config.agents.avault.cli_path or "avault")


def _scope(config: V2Config) -> tuple[str, str, str, str, str]:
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
    return epoch, cloud.public_url, cloud.issuer, cloud.jwks_uri, cloud.instance_kind


def require_current_registration(registration: RegisteredBrowserIdentity) -> None:
    try:
        config = V2Config.load()
        if _scope(config) == _scope(registration.config):
            if registration_allows(config, registration.binding_id, registration.receipt_id):
                return
    except (OSError, ValueError, RecursionError):
        pass
    raise _state_unavailable() from None


def _key_path():
    return get_state_dir() / "browser-channel-key.json"


def _retired_path(kind: str, identity: str):
    return get_state_dir() / "browser-channel-retired" / f"{kind}-{custody.validate_epoch(identity)}"


def _exists(path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _mark_retired(kind: str, identity: str) -> None:
    path = _retired_path(kind, identity)
    if not _exists(path):
        write_atomic(path, b"retired\n")


def _epoch_retired(config: V2Config, epoch: str) -> bool:
    if _exists(_retired_path("epoch", epoch)):
        return True
    # Older reset journals retain the exact source stamp after clearing config.
    # Also check its Off variant because pausing access preserves a pairing.
    from vibe.remote_access import _pairing_identity_fingerprint, _pairing_identity_from_cloud

    identity = _pairing_identity_from_cloud(config.remote_access.vibe_cloud)
    return any(
        _exists(_retired_path("reset", _pairing_identity_fingerprint({**identity, "enabled": enabled})))
        for enabled in (True, False)
    )


def retire_pairing_cutover(source: V2Config | None, target: V2Config) -> None:
    """Fence the predecessor while the paired config writer holds its lock."""
    previous, current = pairing_epoch(source), pairing_epoch(target)
    if previous != current:
        if current is not None and _epoch_retired(target, current):
            raise _state_unavailable()
        if previous is not None:
            _mark_retired("epoch", previous)


def _binding_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ValueError("Invalid browser binding")
    return value


def _read_key(*, retire_legacy: bool = False) -> dict | None:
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
        # read1 does not prefetch beyond the prefix. A confirmed reset may
        # read the legacy public epoch without loading the old private key.
        prefix = handle.read1(len(_A2_HEADER))
        if prefix == _A1_HEADER and retire_legacy:
            epoch_and_quote = handle.read1(65)
            if not epoch_and_quote.endswith(b'"'):
                raise ValueError("Invalid legacy browser key file")
            return {"legacy_epoch": custody.validate_epoch(epoch_and_quote[:-1].decode("ascii"))}
        if prefix != _A2_HEADER:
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


def _write_key(active: dict | None) -> None:
    encoded = json.dumps({"active": active}, separators=(",", ":")).encode("ascii")
    if len(encoded) > _MAX_STATE_BYTES:
        raise ValueError("Browser key state exceeds limit")
    write_atomic(_key_path(), _A2_HEADER + encoded)


def retire_browser_reset(config: V2Config, *, source_stamp: str, still_source: bool) -> None:
    """Fence a confirmed reset, including journals written before A2."""
    if still_source and (epoch := pairing_epoch(config)) is not None:
        _mark_retired("epoch", epoch)
    if not still_source:
        _mark_retired("reset", source_stamp)
    try:
        state = _read_key(retire_legacy=True)
    except (ValueError, RecursionError):
        # The independent fence protects reset. Keep damaged key state closed
        # for an explicit local repair instead of guessing which key it held.
        return
    if state is None:
        return
    active = state.get("active")
    if epoch := state.get("legacy_epoch") or (active and active["pairing_epoch"]):
        _mark_retired("epoch", epoch)
        _write_key(None)


def _registered_slot(config: V2Config) -> dict:
    scope = _scope(config)
    saved = _read_key()
    active = saved["active"] if saved else None
    if not active or active.get("scope") != list(scope) or _epoch_retired(config, scope[0]) or reset_in_progress():
        raise _state_unavailable()
    return active


def registration_allows(config: V2Config, binding_id: str, receipt_id: str) -> bool:
    """Check an exact local browser grant against closely held current state."""
    try:
        active = _registered_slot(config)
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


def register_browser_identity(*, loopback_port: int | None = None) -> RegisteredBrowserIdentity:
    """Serialize both publisher entry points without holding the config lock over the PUT."""
    if not device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL:
        raise MobileError("not_found", 404)
    lock = MigrationFileLock(get_state_dir() / "browser-channel-registration.lock", timeout_seconds=10)
    try:
        with lock:
            return _register_browser_identity(loopback_port)
    except (OSError, ValueError, RuntimeError, MigrationLockTimeout):
        raise _state_unavailable() from None


def _register_browser_identity(loopback_port: int | None) -> RegisteredBrowserIdentity:
    from vibe.remote_access import BackendRequestError, _device_json_request

    def require_unchanged_slot(snapshot):
        current_config = V2Config.load()
        if (_scope(current_config) != expected or _epoch_retired(current_config, epoch)
                or _read_key() != snapshot):
            raise _state_unavailable()

    with config_file_lock():
        config = V2Config.load()
        expected = _scope(config)
        epoch = expected[0]
        if _epoch_retired(config, epoch):
            raise _state_unavailable()
        state = _read_key()
        active = state["active"] if state else None
        if active is not None and active["pairing_epoch"] != epoch:
            _mark_retired("epoch", active["pairing_epoch"])
            active = None
    if active is None:
        key = custody.provision(_helper(config), epoch)
        with config_file_lock():
            require_unchanged_slot(state)
            active = {"pairing_epoch": epoch, "public_key": key.public_key, "sealed_key": key.sealed_key}
            _write_key(active)
    else:
        key = custody.static_key(active["public_key"], active["sealed_key"])
    snapshot = {"active": active}
    fields = {"public_key": key.public_key, "key_version": _KEY_VERSION}
    if loopback_port is not None:
        fields["loopback_port"] = loopback_port
    try:
        receipt = _device_json_request(config, "PUT", "browser-channel-key", fields, timeout=5.0)
    except BackendRequestError as error:
        if error.status == 409 and error.payload.get("error") in ("pairing_changed", "key_version_conflict"):
            with config_file_lock():
                require_unchanged_slot(snapshot)
                _write_key({name: active[name] for name in ("pairing_epoch", "public_key", "sealed_key")})
        raise _state_unavailable() from None
    binding_id = _binding_id(receipt.get("binding_id"))
    if type(receipt.get("key_version")) is not int or receipt["key_version"] != _KEY_VERSION:
        raise _state_unavailable()
    with config_file_lock():
        require_unchanged_slot(snapshot)
        if active.get("binding_id") == binding_id and active.get("scope") == list(expected):
            receipt_id = active["receipt_id"]
        else:
            receipt_id = secrets.token_urlsafe(16)
            _write_key({**active, "scope": list(expected), "binding_id": binding_id, "receipt_id": receipt_id})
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
