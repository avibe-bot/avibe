"""Instance identity for the browser account channel."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from jwt.exceptions import PyJWKClientConnectionError

from config.atomic_io import open_snapshot, write_atomic
from config.paths import get_state_dir
from config.v2_config import V2Config, config_file_lock
from core import device_channel_release
from core.mobile_health_contract import MobileError
from vibe.account_assertion import verify_rs256_assertion
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_in_progress
from vibe.show_identity import ASSERTION_CLOCK_LEEWAY_SECONDS

_ENCODED_32_BYTES = re.compile(r"[A-Za-z0-9_-]{43}")
_PAIRING_EPOCH = re.compile(r"[a-f0-9]{64}")
_MAX_ASSERTION_BYTES = 16 * 1024
_ASSERTION_LIFETIME = 60
_MAX_KEY_VERSION = (1 << 53) - 1
_LINK_CLAIMS = (
    "v", "iss", "aud", "sub", "instance_id", "binding_id", "key_version",
    "challenge", "credential_digest", "account_session_id", "jti", "iat", "exp",
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode_32_bytes(value: str) -> bytes:
    if not isinstance(value, str) or not _ENCODED_32_BYTES.fullmatch(value):
        raise ValueError("Invalid binary field")
    raw = base64.urlsafe_b64decode(value + "=")
    if _b64url(raw) != value:
        raise ValueError("Invalid binary field")
    return raw


def credential_digest(credential: str) -> str:
    """Hash the raw 32-byte credential, as specified by the account-link protocol."""
    try:
        return _b64url(hashlib.sha256(_decode_32_bytes(credential)).digest())
    except ValueError:
        raise MobileError("invalid_frame", 400) from None


def _state_unavailable() -> MobileError:
    return MobileError("instance_eligibility_unavailable", 503)


@dataclass(frozen=True)
class RegisteredBrowserIdentity:
    config: V2Config = field(repr=False)
    private_key: X25519PrivateKey = field(repr=False)
    binding_id: str
    key_version: int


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
    if _scope(V2Config.load()) != _scope(registration.config):
        raise _state_unavailable()


def _key_path():
    return get_state_dir() / "browser-channel-key.json"


def _read_key() -> dict | None:
    path = _key_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError("Invalid browser key file")
    with open_snapshot(path) as handle:
        encoded = handle.read(4097)
    if len(encoded) > 4096:
        raise ValueError("Invalid browser key file")
    saved = json.loads(encoded)
    if (
        not isinstance(saved, dict)
        or not isinstance(saved.get("pairing_epoch"), str)
        or not _PAIRING_EPOCH.fullmatch(saved["pairing_epoch"])
        or type(saved.get("key_version")) is not int
        or not 1 <= saved["key_version"] <= _MAX_KEY_VERSION
    ):
        raise ValueError("Invalid browser key file")
    _decode_32_bytes(saved.get("private_key"))
    return saved


def load_registered_browser_identity() -> RegisteredBrowserIdentity:
    """Read a previously published registration without calling the account service."""
    try:
        config = V2Config.load()
        scope = _scope(config)
        saved = _read_key()
        if not saved or saved.get("scope") != list(scope) or not saved.get("binding_id"):
            raise _state_unavailable()
        private_key = X25519PrivateKey.from_private_bytes(_decode_32_bytes(saved["private_key"]))
        return RegisteredBrowserIdentity(config, private_key, saved["binding_id"], saved["key_version"])
    except (ValueError, OSError):
        raise _state_unavailable() from None


def register_browser_identity(*, loopback_port: int | None = None) -> RegisteredBrowserIdentity:
    """Register or refresh the public key for the current runtime binding."""
    from vibe.remote_access import BackendRequestError, _device_json_request

    if not device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL:
        raise MobileError("not_found", 404)
    try:
        with config_file_lock():
            config = V2Config.load()
            expected = _scope(config)
            saved = _read_key()
            if not saved or saved["pairing_epoch"] != expected[0]:
                saved = {
                    "pairing_epoch": expected[0],
                    "private_key": _b64url(X25519PrivateKey.generate().private_bytes_raw()),
                    "key_version": 1,
                }
                write_atomic(_key_path(), json.dumps(saved))
            private_key = X25519PrivateKey.from_private_bytes(_decode_32_bytes(saved["private_key"]))
            version = saved["key_version"]
        fields = {"public_key": _b64url(private_key.public_key().public_bytes_raw()), "key_version": version}
        if loopback_port is not None:
            fields["loopback_port"] = loopback_port
        receipt = _device_json_request(config, "PUT", "browser-channel-key", fields, timeout=5.0)
        binding_id = receipt.get("binding_id")
        if (
            not isinstance(binding_id, str)
            or not binding_id
            or len(binding_id) > 256
            or type(receipt.get("key_version")) is not int
            or receipt["key_version"] != version
        ):
            raise _state_unavailable()
        # A successful reply from a superseded pairing or hostname is stale.
        with config_file_lock():
            if _scope(V2Config.load()) != expected:
                raise _state_unavailable()
            current = _read_key()
            if not current or current["private_key"] != saved["private_key"] or current["key_version"] != version:
                raise _state_unavailable()
            registration = {**saved, "scope": list(expected), "binding_id": binding_id}
            if current != registration:
                write_atomic(_key_path(), json.dumps(registration))
    except (OSError, ValueError, RuntimeError, BackendRequestError):
        raise _state_unavailable() from None
    return RegisteredBrowserIdentity(config, private_key, binding_id, version)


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
        _decode_32_bytes(challenge)
        _decode_32_bytes(digest)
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
