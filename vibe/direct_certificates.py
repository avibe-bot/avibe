"""Optional paired-instance certificate client; nothing starts it here.

All entry points are synchronous (filesystem, crypto and bounded device HTTP).
Call from a worker thread, never a controller/ASGI event loop. I3 owns opt-in,
policy freshness, scheduling and ingress reload. Cloudflare is never touched.

The versioned manifest atomically selects immutable key/chain files under
``state/direct``. A pending rotation cannot overwrite the active pair. The
config transaction fences local publication against unpair/re-pair; no network
call holds that lock. Only a CSR, never a private key, crosses the device API.
See docs/plans/remote-direct-cert-client.md for the persistence/caller contract.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import re
import shutil
import stat
import time
import uuid
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from config import paths
from config.atomic_io import write_atomic
from config.v2_config import V2Config
from vibe.system_secrets import remote_config_lock as config_file_lock
from vibe import remote_access
from vibe.connection_settings import suspend_elapsed
from vibe.direct_ingress import _load_certificate_context, normalize_ingress_hostname

logger = logging.getLogger(__name__)
_MIN_POLL = 30.0
_SERVER_POLL_FLOOR = 5.0
_MAX_BACKOFF = 3600.0
_OPAQUE_FAILURE_GAP = 6 * 3600.0
_ORDER_WINDOW = 7 * 86400.0
_ORDER_LIMIT = 3
_CURRENT_INTERVAL = 6 * 3600.0
_MAX_DOCUMENT = 256 * 1024
_FINGERPRINT = re.compile(r"[A-Za-z0-9_-]{43}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_ORDER_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_PEM_CERT = re.compile(rb"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----")
_ORDER_STATES = frozenset({
    "new", "queued", "pending", "order_created", "challenge_ready", "dns_presented",
    "dns_visible", "validating", "finalizing", "certificate_ready", "issued",
    "issued_cleanup_pending", "failed", "failed_cleanup_pending", "expired", "cancelled",
})
_TERMINAL_FAILURE = frozenset({"failed", "failed_cleanup_pending", "expired", "cancelled"})
_ISSUED = frozenset({"issued", "issued_cleanup_pending"})
_ERROR_CODES = frozenset({
    "invalid_device_secret", "instance_credential_mismatch", "instance_not_found",
    "instance_inactive", "cloud_policy_unavailable", "direct_access_not_allowed",
    "csr_malformed", "csr_bad_signature", "csr_wrong_key_type", "csr_san_required",
    "csr_san_count", "csr_san_wrong_hostname", "certificate_order_in_progress",
    "certificate_budget_queued", "certificate_key_rotation_rate_limited",
    "dns_challenge_delegated", "dns_challenge_delegation_check_failed",
    "dns_challenge_visibility_timeout", "acme_rate_limited", "acme_authorization_invalid",
    "acme_order_invalid", "certificate_leaf_mismatch", "certificate_public_key_mismatch",
    "certificate_order_expired", "certificate_cleanup_pending", "unavailable",
    "backend_unavailable", "backend_rejected", "invalid_response", "invalid_certificate",
    "local_state_unavailable", "order_failed",
})
_STOP_ERRORS = frozenset({
    "acme_authorization_invalid", "acme_order_invalid", "certificate_order_expired",
    "dns_challenge_delegated", "dns_challenge_delegation_check_failed",
})


@dataclass(frozen=True)
class CertificateResult:
    """Safe local handoff, not a Web payload. Paths contain no credential bytes.

    ``ready`` only means a currently valid local pair exists; I3 must also hold
    fresh permission. ``reload_required`` signals a newly selected leaf/pair.
    After restart the caller starts its ingress from the returned file paths.
    """

    status: str
    ready: bool = False
    reload_required: bool = False
    certificate_file: str | None = None
    key_file: str | None = None
    public_key_fingerprint: str | None = None
    certificate_not_after: str | None = None
    next_poll_at: float | None = None
    last_error_code: str | None = None
    order_id: str | None = None

    pending_key_fingerprint: str | None = None

    def failure_fields(self) -> dict[str, str]:
        code = self.last_error_code
        fields = {"direct_error_code": code if code in _ERROR_CODES else "unknown"}
        if isinstance(self.order_id, str) and re.fullmatch(r"certord_[0-9a-f]{32}", self.order_id):
            fields["direct_order_id"] = self.order_id
        return fields


@dataclass
class _State:
    schema_version: int
    instance_id: str
    hostname: str
    pairing_fingerprint: str
    public_key_fingerprint: str
    csr_pem: str
    purpose: str = "first_issuance"
    order_id: str | None = None
    # Reporting only. A replacement can wait across restarts without a live order.
    failed_order_id: str | None = None
    status: str = "new"
    next_poll_at: float = 0.0
    order_not_before: float = 0.0
    next_current_at: float = 0.0
    current_not_before: float = 0.0
    request_not_before: float = 0.0
    certificate_not_after: str | None = None
    last_error_code: str | None = None
    active_fingerprint: str | None = None
    active_certificate: str | None = None
    blocked: bool = False
    failures: int = 0
    request_id: str = ""
    active_csr_pem: str | None = None
    conflict_order_id: str | None = None
    cancelled_order_id: str | None = None
    # Only carried forward by a validated start reply (never an adopted order).
    # A bounded pre-charge snapshot also restores the oldest displaced slot.
    start_charge: list[float] | None = None  # Previous starts followed by this admission's timestamp.
    server_failures: int = 0
    # If hostname accounting could not commit, retirement must transfer this
    # floor before discarding the manifest. It carries no pairing authority.
    uncommitted_floor: float = 0.0


@dataclass
class _HostOrders:
    """Conservative start reservations, separate from replaceable pairing/key state."""
    starts: list[float]
    failure_at: float | None

    @classmethod
    def load(cls, hostname: str) -> _HostOrders:
        try:
            data = json.loads(_read_private(cls.path(hostname), 1024))
        except FileNotFoundError:
            return cls([], None)
        record = cls(**data)
        times = record.starts
        if (not isinstance(times, list) or len(times) > _ORDER_LIMIT
                or any(type(t) not in (int, float) or not math.isfinite(t) or t < 0
                       for t in [*times, *([] if record.failure_at is None else [record.failure_at])])
                or times != sorted(times)):
            raise ValueError('invalid certificate retry budget')
        return record

    @staticmethod
    def path(hostname: str) -> Path:
        digest = hashlib.sha256(hostname.encode('ascii')).hexdigest()
        return paths.get_state_dir() / 'direct-order-budgets' / f'{digest}.json'

    def save(self, hostname: str) -> None:
        write_atomic(self.path(hostname), json.dumps(asdict(self)))

    def deadline(self) -> float:
        if self.failure_at is None:
            return 0.0
        return max(self.failure_at + _OPAQUE_FAILURE_GAP,
                   self.starts[-1] + _OPAQUE_FAILURE_GAP if self.starts else 0,
                   self.starts[0] + _ORDER_WINDOW if len(self.starts) == _ORDER_LIMIT else 0)

    @staticmethod
    def _read_floor(path: Path) -> float:
        try:
            value = json.loads(_read_private(path, 128))
        except FileNotFoundError:
            return 0.0
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError('invalid certificate replacement floor')
        return value

    @classmethod
    def replacement_floor(cls, hostname: str) -> float:
        return cls._read_floor(cls.path(hostname).with_suffix('.floor'))

    @classmethod
    def defer_replacement(cls, hostname: str, floor: float) -> None:
        if floor > cls.replacement_floor(hostname):
            write_atomic(cls.path(hostname).with_suffix('.floor'), json.dumps(floor))

    def start_deadline(self, hostname: str) -> float:
        return max(self.deadline(), self.replacement_floor(hostname))

    def record_failure(self, hostname: str, now: float) -> None:
        if not self.starts:  # Existing order from a version without a reservation.
            self.starts.append(now)
        self.failure_at = max(now, self.failure_at or 0)
        self.save(hostname)


def _directory() -> Path:
    return paths.get_state_dir() / "direct"


def _key_path(fingerprint: str) -> Path:
    if not _FINGERPRINT.fullmatch(fingerprint):
        raise ValueError("invalid fingerprint")
    return _directory() / f"key-{fingerprint}.pem"


def _chain_path(digest: str) -> Path:
    if not _DIGEST.fullmatch(digest):
        raise ValueError("invalid certificate identifier")
    return _directory() / f"chain-{digest}.pem"


def _private_directory() -> None:
    directory = _directory()
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or (os.name == "posix" and info.st_uid != os.getuid()):
        raise ValueError("unsafe certificate directory")
    # Never widen existing permissions. New files are 0600 before publication.
    if os.name == "posix" and info.st_mode & 0o077:
        directory.chmod(stat.S_IMODE(info.st_mode) & 0o700)


def _read_private(path: Path, limit: int = _MAX_DOCUMENT) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and (info.st_mode & 0o077 or info.st_uid != os.getuid())):
        raise ValueError("unsafe certificate file")
    if info.st_size > limit:
        raise ValueError("oversized certificate file")
    with path.open("rb") as handle:
        value = handle.read(limit + 1)
    if len(value) > limit:
        raise ValueError("oversized certificate file")
    return value


def _discard() -> None:
    directory = _directory()
    if directory.is_symlink():
        directory.unlink()
    elif directory.exists():
        manifest = directory / 'state.json'
        # Retire key/chain material even if the independent hostname ledger is
        # still unwritable. Only the manifest can contain a pending deadline.
        for entry in directory.iterdir():
            if entry != manifest:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
        try:
            payload = json.loads(_read_private(manifest))
        except (FileNotFoundError, ValueError):
            payload = None
        if isinstance(payload, dict):
            floor, host = payload.get('uncommitted_floor'), payload.get('hostname')
            if type(floor) in (int, float) and math.isfinite(floor) and floor > 0 and isinstance(host, str):
                # The hostname ledger and manifest can fail independently. Never
                # leave old keys in service just to remember a retry deadline.
                try:
                    _HostOrders.defer_replacement(host, floor)
                except (OSError, ValueError, TypeError):
                    retired = {'hostname': host, 'uncommitted_floor': floor}
                    if retired != payload:
                        write_atomic(manifest, json.dumps(retired))
                    raise  # Do not replace the sole remaining floor with a new manifest.
        shutil.rmtree(directory)


def discard_direct_certificates() -> None:
    """Best-effort retirement under the pairing/config lock; absent is a no-op.

    Called by the pairing mutation hook. Failures never break pairing/tunnel
    startup, and carry no path, raw exception, credential, or certificate bytes.
    """
    if not _directory().exists() and not _directory().is_symlink():
        return
    try:
        with config_file_lock():
            _discard()
    except Exception:
        logger.warning("Direct certificate retirement failed; direct access must remain unavailable")


def _binding(config: V2Config) -> tuple[str, str, str] | None:
    cloud = config.remote_access.vibe_cloud
    if not cloud.is_runtime_paired() or not cloud.backend_url:
        return None
    url = urlsplit(cloud.public_url)
    if url.scheme != "https" or url.username or url.password or url.port not in (None, 443):
        raise ValueError("invalid paired hostname")
    hostname = normalize_ingress_hostname(url.hostname or "")
    # A credential change is a new pairing even if hostname and ID are reused.
    identity = remote_access._pairing_identity_from_cloud(cloud)
    return str(cloud.instance_id), hostname, remote_access._pairing_identity_fingerprint(identity)


def _public_fingerprint(key: ec.EllipticCurvePublicKey) -> str:
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.urlsafe_b64encode(hashlib.sha256(der).digest()).decode("ascii").rstrip("=")


def _local_key(fingerprint: str) -> ec.EllipticCurvePrivateKey:
    key = serialization.load_pem_private_key(_read_private(_key_path(fingerprint)), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("invalid certificate key")
    if _public_fingerprint(key.public_key()) != fingerprint:
        raise ValueError("certificate key changed")
    return key


def _make_csr(key: ec.EllipticCurvePrivateKey, hostname: str) -> str:
    csr = (x509.CertificateSigningRequestBuilder().subject_name(x509.Name([]))
           .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
           .sign(key, hashes.SHA256()))
    return csr.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _new_key(state: _State) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    state.public_key_fingerprint = _public_fingerprint(key.public_key())
    state.csr_pem = _make_csr(key, state.hostname)
    write_atomic(_key_path(state.public_key_fingerprint), key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))


def _save(state: _State) -> None:
    write_atomic(_directory() / "state.json", json.dumps(asdict(state), sort_keys=True) + "\n")


def _timestamp(value: object) -> float:
    if not isinstance(value, str):
        raise ValueError("invalid timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp missing timezone")
    return parsed.timestamp()


def _load() -> _State | None:
    directory = _directory()
    if not directory.exists() and not directory.is_symlink():
        return None
    try:
        _private_directory()
        payload = json.loads(_read_private(directory / "state.json"))
        if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
            raise ValueError("unsupported state")
        state = _State(**{field.name: payload[field.name] for field in fields(_State) if field.name in payload})
        if (not isinstance(state.instance_id, str) or not state.instance_id
                or normalize_ingress_hostname(state.hostname) != state.hostname
                or not _DIGEST.fullmatch(state.pairing_fingerprint)
                or state.status not in _ORDER_STATES or state.purpose not in {"first_issuance", "key_rotation"}
                or type(state.blocked) is not bool or type(state.failures) is not int or not 0 <= state.failures <= 8
                or any(not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0
                       for value in (state.next_poll_at, state.order_not_before, state.next_current_at, state.current_not_before,
                                     state.request_not_before, state.uncommitted_floor))
                or type(state.server_failures) is not int or not 0 <= state.server_failures <= 8
                or (state.start_charge is not None and (
                    not isinstance(state.start_charge, list) or not 1 <= len(state.start_charge) <= _ORDER_LIMIT + 1
                    or any(type(t) not in (int, float) or not math.isfinite(t) or t < 0 for t in state.start_charge)
                    or state.start_charge[:-1] != sorted(state.start_charge[:-1])))
                or not isinstance(state.request_id, str)
                or (state.order_id is not None and not _ORDER_ID.fullmatch(state.order_id))
                or (state.last_error_code is not None and state.last_error_code not in _ERROR_CODES)
                or any(value is not None and (not isinstance(value, str) or not _ORDER_ID.fullmatch(value))
                       for value in (state.conflict_order_id, state.cancelled_order_id))):
            raise ValueError("invalid state")
        key = _local_key(state.public_key_fingerprint)
        csr = x509.load_pem_x509_csr(state.csr_pem.encode("ascii"))
        if (not csr.is_signature_valid or csr.public_key() != key.public_key()
                or list(csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value) != [x509.DNSName(state.hostname)]):
            raise ValueError("invalid persisted CSR")
        if (state.active_fingerprint is None) != (state.active_certificate is None):
            raise ValueError("incomplete active pair")
        if state.active_fingerprint is not None:
            _local_key(state.active_fingerprint)
            _read_private(_chain_path(state.active_certificate))
            _timestamp(state.certificate_not_after)
            active_csr = x509.load_pem_x509_csr(state.active_csr_pem.encode("ascii"))
            if (not active_csr.is_signature_valid
                    or _public_fingerprint(active_csr.public_key()) != state.active_fingerprint
                    or list(active_csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value) != [x509.DNSName(state.hostname)]):
                raise ValueError("invalid active CSR")
        return state
    except Exception:
        # Neither unknown versions nor corruption may break service startup or
        # resurrect a key whose pairing/CSR cannot be established.
        logger.warning("Discarding invalid or unsupported direct certificate state")
        _discard()
        return None


def _validate_chain(pem: object, state: _State, fingerprint: str, now: float) -> tuple[bytes, str, str]:
    if not isinstance(pem, str) or len(pem) > _MAX_DOCUMENT:
        raise ValueError("invalid certificate")
    data = pem.encode("ascii")
    blocks = _PEM_CERT.findall(data)
    # The parser can ignore surrounding text; explicitly refuse trailing PEM
    # fragments, private keys, and garbage rather than silently truncate a chain.
    if not blocks or _PEM_CERT.sub(b"", data).strip():
        raise ValueError("invalid certificate")
    chain = [x509.load_pem_x509_certificate(block) for block in blocks]
    leaf = chain[0]
    if (leaf.public_key() != _local_key(fingerprint).public_key()
            or list(leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value) != [x509.DNSName(state.hostname)]
            or not leaf.not_valid_before_utc.timestamp() <= now < leaf.not_valid_after_utc.timestamp()):
        raise ValueError("invalid certificate")
    canonical = b"".join(cert.public_bytes(serialization.Encoding.PEM) for cert in chain)
    digest = hashlib.sha256(leaf.public_bytes(serialization.Encoding.DER)).hexdigest()
    return canonical, digest, leaf.not_valid_after_utc.isoformat()


def _active_usable(state: _State, now: float) -> bool:
    if state.active_fingerprint is None:
        return False
    try:
        path = _chain_path(state.active_certificate)
        _, digest, _ = _validate_chain(_read_private(path).decode("ascii"), state, state.active_fingerprint, now)
        if digest != state.active_certificate:
            return False
        _load_certificate_context(str(path), str(_key_path(state.active_fingerprint)))
        return True
    except Exception:
        return False


def _next_work(state: _State) -> tuple[bool | None, float]:
    """Independent order and current-leaf deadlines, with one shared HTTP lease."""
    # Cleanup is not a settled order. Advance the same id until the backend
    # reports settlement; do not replace an order that can still own a TXT record.
    order_live = state.status == 'failed_cleanup_pending' or state.status not in _TERMINAL_FAILURE | _ISSUED
    order_due = max(state.next_poll_at, state.order_not_before) if order_live else math.inf
    current_due = max(state.next_current_at, state.current_not_before) if state.active_fingerprint or state.status in _ISSUED else math.inf
    if math.isinf(min(order_due, current_due)):
        return None, max(state.next_poll_at, state.order_not_before, state.request_not_before)
    return current_due < order_due, max(min(order_due, current_due), state.request_not_before)


def _current_deadline(state: _State, now: float) -> float:
    if state.certificate_not_after is None:
        return now + 300
    return min(now + _CURRENT_INTERVAL, max(now + _MIN_POLL, _timestamp(state.certificate_not_after) - 300))


def _preflight_chain(canonical: bytes, fingerprint: str) -> None:
    """Use ingress's actual SSL loader before replacing any selected file."""
    staged = _directory() / f".chain-check-{uuid.uuid4().hex}.pem"
    try:
        write_atomic(staged, canonical)
        _load_certificate_context(str(staged), str(_key_path(fingerprint)))
    finally:
        staged.unlink(missing_ok=True)


def _result(state: _State, now: float, *, changed: bool = False) -> CertificateResult:
    ready = _active_usable(state, now)
    return CertificateResult(
        status="blocked" if state.blocked else state.status,
        ready=ready and not state.blocked, reload_required=changed and ready and not state.blocked,
        certificate_file=str(_chain_path(state.active_certificate)) if ready and not state.blocked else None,
        key_file=str(_key_path(state.active_fingerprint)) if ready and not state.blocked else None,
        public_key_fingerprint=state.active_fingerprint or state.public_key_fingerprint,
        pending_key_fingerprint=(state.public_key_fingerprint if ready and state.status not in _TERMINAL_FAILURE
                                 and state.active_fingerprint != state.public_key_fingerprint else None),
        certificate_not_after=state.certificate_not_after,
        next_poll_at=_next_work(state)[1], last_error_code=state.last_error_code,
        order_id=state.order_id or state.conflict_order_id or state.failed_order_id,
    )


def _clean_unreferenced(state: _State) -> None:
    keep = {"state.json", _key_path(state.public_key_fingerprint).name}
    if state.active_fingerprint:
        keep.add(_key_path(state.active_fingerprint).name)
        keep.add(_chain_path(state.active_certificate).name)
    for entry in _directory().iterdir():
        if entry.name not in keep and entry.is_file():
            entry.unlink()


def _caller_authorization_error(
    config: V2Config,
    expected_pairing_fingerprint: str | None,
    permission_deadline: float | None,
) -> CertificateResult | None:
    """Worker preflight; invoked only under the caller's config file lock.

    The deadline is process-local monotonic authority, never persisted. Legacy
    callers omit both parameters; I3 supplies both on every invocation.
    """
    if expected_pairing_fingerprint is None and permission_deadline is None:
        return None
    cloud = config.remote_access.vibe_cloud
    if expected_pairing_fingerprint is not None:
        fingerprint = remote_access._pairing_identity_fingerprint(remote_access._pairing_identity_from_cloud(cloud))
        if fingerprint != expected_pairing_fingerprint:
            return CertificateResult("pairing_changed", last_error_code="pairing_changed")
    if not cloud.direct:
        return CertificateResult("disabled", last_error_code="direct_paths_disabled")
    if permission_deadline is not None and (
        type(permission_deadline) not in (int, float)
        or not math.isfinite(permission_deadline)
        or suspend_elapsed() >= permission_deadline
    ):
        return CertificateResult("disabled", last_error_code="permission_expired")
    return None


class DirectCertificateClient:
    """One bounded request per poll; construction has no side effects.

    ``allowed`` must combine owner opt-in and fresh backend policy. After a
    server denial, ordinary ``allowed=True`` polls stay silent; ``resume=True``
    is the caller's explicit fresh-policy notification. ``retry=True`` retries
    a terminal failed order, and ``rotate_key=True`` requests a new key while
    retaining the active pair. These are commands, not recurring settings.

    Optional ``expected_pairing_fingerprint`` and ``permission_deadline`` fence
    the caller's authorization under the initial config lock, before request
    dispatch, and before response publication. I3 always supplies both; deadline
    is an ephemeral monotonic timestamp. Persisted owner opt-in is checked too.
    Already-admitted HTTP is not atomic with a later config write.
    """

    def __init__(self) -> None:
        self._local_retry_at = 0.0

    def poll(
        self,
        *,
        allowed: bool,
        resume: bool = False,
        retry: bool = False,
        rotate_key: bool = False,
        expected_pairing_fingerprint: str | None = None,
        permission_deadline: float | None = None,
    ) -> CertificateResult:
        now = time.time()
        if now < self._local_retry_at:
            return CertificateResult("unavailable", next_poll_at=self._local_retry_at, last_error_code="local_state_unavailable")
        try:
            return self._poll(
                now,
                allowed=allowed,
                resume=resume,
                retry=retry,
                rotate_key=rotate_key,
                expected_pairing_fingerprint=expected_pairing_fingerprint,
                permission_deadline=permission_deadline,
            )
        except Exception:
            # Do not stringify exceptions: HTTP/crypto/filesystem errors can
            # contain credentials or attacker-controlled response material.
            self._local_retry_at = time.time() + 60
            return CertificateResult("unavailable", next_poll_at=self._local_retry_at, last_error_code="local_state_unavailable")

    def _poll(
        self,
        now: float,
        *,
        allowed: bool,
        resume: bool,
        retry: bool,
        rotate_key: bool,
        expected_pairing_fingerprint: str | None,
        permission_deadline: float | None,
    ) -> CertificateResult:
        with config_file_lock():
            config = V2Config.load()
            refusal = _caller_authorization_error(config, expected_pairing_fingerprint, permission_deadline)
            if refusal is not None:
                return refusal
            state = _load()
            identity = remote_access._pairing_identity_from_cloud(config.remote_access.vibe_cloud)
            if state and state.pairing_fingerprint != remote_access._pairing_identity_fingerprint(identity):
                _discard()
                state = None
            binding = _binding(config)
            if binding is None:
                _discard()
                return CertificateResult("unpaired")
            if state and (state.instance_id, state.hostname, state.pairing_fingerprint) != binding:
                _discard()
                state = None
            if not allowed:
                return CertificateResult("disabled")
            if state is None:
                _private_directory()
                state = _State(1, *binding, public_key_fingerprint="", csr_pem="")
                _new_key(state)
                _save(state)
            # Remove unpublished files from an interrupted install/rotation
            # before allocating another key; retain at most active + pending.
            _clean_unreferenced(state)
            command = False
            if state.blocked:
                if not resume:
                    return _result(state, now)
                state.blocked = False
                state.last_error_code = None
                # Fresh permission clears only the denial latch. It cannot
                # bypass either endpoint's deadline or an outstanding backoff.
                command = True
            if retry and state.status == 'failed' and state.last_error_code == 'order_failed' and not state.server_failures:
                # Upgrade from an already-settled legacy order. Arm the budget
                # once, not on every read of the same failure.
                budget = _HostOrders.load(state.hostname)
                if budget.failure_at is None:
                    budget.record_failure(state.hostname, now)
                state.order_not_before = max(state.order_not_before, budget.deadline())
            if retry and state.status in _TERMINAL_FAILURE - {'failed_cleanup_pending'}:
                state.failed_order_id = state.order_id
                state.status, state.order_id = "new", None
                state.start_charge = None
                command = True
            if rotate_key and state.active_fingerprint == state.public_key_fingerprint and state.status in _ISSUED:
                _new_key(state)
                state.failed_order_id = state.order_id if state.last_error_code else None
                state.purpose, state.status, state.order_id = "key_rotation", "new", None
                if state.last_error_code is None:
                    state.next_poll_at = now
                command = True
            if command:
                _save(state)
            # Readiness is not a scheduling event: repeatedly observing an
            # expired/corrupt leaf must not erase a prior recovery deadline.
            fetch_current, due_at = _next_work(state)
            if fetch_current is None or now < due_at:
                return _result(state, now)
            if fetch_current:
                method, suffix, payload = "GET", "certificates/current", None
            elif state.conflict_order_id:
                method, suffix, payload = "POST", f"certificates/orders/{quote(state.conflict_order_id, safe='')}/cancel", None
            elif state.order_id:
                method, suffix, payload = "POST", f"certificates/orders/{quote(state.order_id, safe='')}/advance", None
            else:
                # A known budget wait is not an HTTP attempt. Don't increment
                # failures or push its request lease past the effective deadline.
                deadline = _HostOrders.load(state.hostname).start_deadline(state.hostname)
                if now < deadline:
                    state.order_not_before = max(state.order_not_before, deadline)
                    _save(state)
                    return _result(state, now)
                method, suffix = "POST", "certificates/orders"
                # A conflict may adopt a different order, and a lost start must
                # remain charged. Associate a receipt only on a validated reply.
                state.start_charge = None
                payload = {"csr_pem": state.csr_pem, "purpose": state.purpose}
            # Persist intent and a bounded lease before HTTP: lost replies and
            # simultaneous clients cannot cause an immediate retry after restart.
            state.request_id = uuid.uuid4().hex
            state.failures = min(8, state.failures + 1)
            state.request_not_before = now + min(_MAX_BACKOFF, 60 * 2 ** (state.failures - 1))
            if fetch_current:
                state.next_current_at = state.request_not_before
            else:
                state.next_poll_at = state.request_not_before
            _save(state)
            request_id = state.request_id

        # Crypto/preparation can outlive opt-in or the grant. Re-read immediately
        # before admitting HTTP, then RELEASE the lock for the request. A later
        # setting change may race already-admitted work; the post-HTTP fence
        # refuses publication and the lifecycle independently stops serving.
        with config_file_lock():
            refusal = _caller_authorization_error(V2Config.load(), expected_pairing_fingerprint, permission_deadline)
            if refusal is not None:
                return refusal
            reservation = None
            if suffix == 'certificates/orders':
                # Charge only fresh starts, at final HTTP admission. A lost
                # response consumes its slot; a concurrent or obsolete worker
                # cannot clear a reservation by restoring its older state.
                live = _load()
                if live is None or live.request_id != request_id:
                    return CertificateResult('superseded')
                admitted_at = time.time()
                budget = _HostOrders.load(live.hostname)
                deadline = max(due_at, live.order_not_before, budget.start_deadline(live.hostname))
                if admitted_at < deadline:
                    live.order_not_before = max(live.order_not_before, deadline)
                    _save(live)
                    return _result(live, admitted_at)
                reservation = [*budget.starts, admitted_at]
                budget.starts = sorted(reservation)[-_ORDER_LIMIT:]
                budget.save(live.hostname)

        response, error, http_status = None, None, 0
        try:
            response = remote_access._device_json_request(config, method, suffix, payload, timeout=8.0)
        except remote_access.BackendRequestError as exc:
            error, http_status = exc.payload, exc.status
        except Exception:
            error = {"error": "backend_unavailable"}

        # Sleep or clock changes can occur during HTTP; validate at publication,
        # not against a timestamp captured before the request.
        now = time.time()
        with config_file_lock():
            live_config = V2Config.load()
            if _binding(live_config) != binding:
                # Pairing's hook retires the old generation. Never remove a new
                # pairing's files or recreate an unpaired directory on late HTTP.
                return CertificateResult("pairing_changed", last_error_code="pairing_changed")
            # Expiry limits what an HTTP reply may authorize; it cannot erase
            # an explicit refusal for the still-matching binding. Neither of
            # these negative paths can install or return a usable certificate.
            denied = ((http_status == 403 and isinstance(error, dict) and error.get('error') == 'direct_access_not_allowed')
                      or (fetch_current and error is None and isinstance(response, dict)
                          and response.get('direct_access_allowed') is False))
            refusal = _caller_authorization_error(live_config, expected_pairing_fingerprint,
                                                  None if denied else permission_deadline)
            if refusal is not None:
                return refusal
            current = _load()
            if current is None or current.request_id != request_id:
                # Convey a binding-level refusal without modifying another worker's state.
                if denied:
                    return CertificateResult('blocked', last_error_code='direct_access_not_allowed')
                return CertificateResult("superseded")
            state = current
            # Rebase fallback backoff after a long sleep/slow request, too.
            state.request_not_before = max(state.request_not_before, now + min(_MAX_BACKOFF, 60 * 2 ** (state.failures - 1)))
            if fetch_current:
                state.next_current_at = max(state.next_current_at, state.request_not_before)
            else:
                state.next_poll_at = max(state.next_poll_at, state.request_not_before)
            changed = False
            # A new outcome replaces the previous failure, even on a lost start.
            state.failed_order_id = None
            if error is not None:
                self._error(state, error, http_status, now, current=fetch_current)
            else:
                try:
                    if suffix.endswith("/cancel"):
                        # Cancellation is idempotent; a lost response retries the
                        # same cancellation. Start-order remains the admission
                        # gate while backend cleanup/settling still owns the name.
                        state.cancelled_order_id = state.conflict_order_id
                        state.conflict_order_id = None
                        state.next_poll_at = now + _MIN_POLL
                        if response.get("next_poll_at") is not None:
                            state.next_poll_at = max(state.next_poll_at, _timestamp(response["next_poll_at"]))
                        state.last_error_code = None
                        state.failures = 0
                        state.request_not_before = 0.0
                    else:
                        changed = self._accept(state, response, fetch_current, now, reservation=reservation)
                except Exception:
                    state.last_error_code = "invalid_response"
            _save(state)
            # Cleanup follows the manifest commit; failure does not unpublish
            # the usable pair. A later successful poll retries it.
            try:
                _clean_unreferenced(state)
            except OSError:
                pass
            return _result(state, now, changed=changed)

    @staticmethod
    def _error(state: _State, payload: object, http_status: int, now: float, *, current: bool) -> None:
        payload = payload if isinstance(payload, dict) else {}
        code = payload.get("error")
        code = code if isinstance(code, str) and code in _ERROR_CODES else "backend_rejected"
        if http_status == 404 and code not in {"instance_not_found"}:
            code = "unavailable"  # Older backends: quiet, hourly capability retry.
            state.request_not_before = max(state.request_not_before, now + _MAX_BACKOFF)
        if code == "direct_access_not_allowed":
            state.blocked = True
        if not current and code in _STOP_ERRORS:
            state.status = "failed"
        state.last_error_code = code
        if not current and code.startswith("csr_"):
            # A definitive early profile refusal admits no order. Unlike a lost
            # response, it permits rebuilding the CSR, retaining the local key.
            state.csr_pem = _make_csr(_local_key(state.public_key_fingerprint), state.hostname)
            state.order_id, state.status = None, "new"
        if not current and code == "certificate_order_in_progress":
            order_id, fingerprint = payload.get("order_id"), payload.get("public_key_fingerprint")
            if (isinstance(order_id, str) and _ORDER_ID.fullmatch(order_id)
                    and isinstance(fingerprint, str) and _FINGERPRINT.fullmatch(fingerprint)):
                if fingerprint in {state.public_key_fingerprint, state.active_fingerprint}:
                    if fingerprint != state.public_key_fingerprint and state.active_csr_pem:
                        state.public_key_fingerprint = fingerprint
                        state.csr_pem = state.active_csr_pem
                    if state.order_id != order_id:
                        state.start_charge = None  # Adopting another order cannot transfer a receipt.
                    state.order_id, state.status = order_id, "pending"
                    state.conflict_order_id = None
                elif order_id != state.cancelled_order_id:
                    state.conflict_order_id = order_id
            else:
                state.last_error_code = "invalid_response"
            if payload.get("next_poll_at") is not None:
                try:
                    state.next_poll_at = max(state.next_poll_at, _timestamp(payload["next_poll_at"]))
                except (ValueError, TypeError, OverflowError):
                    pass
        if payload.get("retry_at") is not None:
            try:
                retry_at = _timestamp(payload["retry_at"])
                if code.startswith(("csr_", "certificate_", "dns_", "acme_")):
                    # These are operation-specific refusals, not a credential
                    # or transport outage. A terminal/queued order must not
                    # prevent reading a renewal for the active key (or vice versa).
                    if current:
                        state.current_not_before = max(state.current_not_before, retry_at)
                    else:
                        state.order_not_before = max(state.order_not_before, retry_at)
                else:
                    state.request_not_before = max(state.request_not_before, retry_at)
            except (ValueError, TypeError, OverflowError):
                pass

    @staticmethod
    def _accept(state: _State, response: object, current: bool, now: float, *,
                reservation: list[float] | None = None) -> bool:
        if not isinstance(response, dict):
            raise ValueError("invalid response")
        if current:
            if response.get("direct_access_allowed") is False:
                state.blocked, state.last_error_code = True, "direct_access_not_allowed"
                return False
            if response.get("direct_access_allowed") is not True:
                raise ValueError("missing permission")
            status, order_id = state.status, state.order_id
            next_poll = state.next_poll_at
        else:
            status, order_id = response.get("status"), response.get("order_id")
            if (status not in _ORDER_STATES - {"new"} or not isinstance(order_id, str)
                    or not _ORDER_ID.fullmatch(order_id) or (state.order_id and state.order_id != order_id)
                    or response.get("hostname") != state.hostname):
                raise ValueError("invalid order")
            next_poll = now + _MIN_POLL
            if response.get("next_poll_at") is not None:
                next_poll = max(now + _SERVER_POLL_FLOOR, _timestamp(response["next_poll_at"]))
        pem = response.get("certificate_pem")
        fingerprint = response.get("public_key_fingerprint")
        accepted_keys = {state.public_key_fingerprint}
        if current and state.active_fingerprint:
            accepted_keys.add(state.active_fingerprint)
        if fingerprint not in accepted_keys and not (current and pem is None and fingerprint is None):
            raise ValueError("wrong public key metadata")
        # A recognizable completed order must not become another start-order
        # attempt merely because its leaf was invalid. Retry via current instead.
        server_fault = (not current and status == 'failed' and pem is None
                        and response.get('failure_origin') == 'server')
        retry_at = 0.0
        if not current and status == 'failed' and response.get('retry_at') is not None:
            try:
                retry_at = _timestamp(response['retry_at'])
            except (TypeError, ValueError, OverflowError):
                # Still a settled order. An unusable floor must not turn it
                # into an immediate start or advance; keep opaque accounting.
                server_fault = False
        if reservation is not None:
            state.start_charge = reservation
        state.status, state.order_id = status, order_id
        changed = False
        if pem is not None:
            try:
                canonical, digest, expiry = _validate_chain(pem, state, fingerprint, now)
                _preflight_chain(canonical, fingerprint)
            except Exception:
                state.last_error_code = "invalid_certificate"
                return False
            changed = digest != state.active_certificate or not _active_usable(state, now)
            if changed:
                write_atomic(_chain_path(digest), canonical)
            if current and fingerprint == state.public_key_fingerprint and fingerprint != state.active_fingerprint:
                # The backend may finish the pending rotation while we fetch
                # current; this is not a client-initiated renewal.
                state.status = "issued"
            state.active_fingerprint, state.active_certificate = fingerprint, digest
            state.certificate_not_after = expiry
            if fingerprint == state.public_key_fingerprint:
                state.active_csr_pem = state.csr_pem
        if current:
            state.next_current_at = _current_deadline(state, now)
            if pem is None:
                state.next_current_at = min(state.next_current_at, now + 300)
        else:
            state.next_poll_at = next_poll
            if changed or state.status in _ISSUED:
                state.next_current_at = _current_deadline(state, now)
            if status == 'failed_cleanup_pending':
                # Preserve the backed-off request lease across repeated cleanup
                # replies (and process restart), even if next_poll_at is stale.
                state.next_poll_at = max(state.next_poll_at, state.request_not_before)
                state.last_error_code = 'order_failed'
                return changed
        if not current and status == 'failed':
            failures = min(8, state.server_failures + 1) if server_fault else 0
            floor = max(retry_at, state.uncommitted_floor,
                        now + min(_MAX_BACKOFF, 60 * 2 ** (failures - 1)) if failures else 0.0)
            # The hostname floor must be durable before releasing any charge.
            # On storage failure retain the validated order ID and advance that
            # same order again (even if this was an immediate start response).
            try:
                if floor:
                    _HostOrders.defer_replacement(state.hostname, floor)
                budget = _HostOrders.load(state.hostname)
                if server_fault:
                    charge = state.start_charge
                    if charge and budget.starts == sorted(charge)[-_ORDER_LIMIT:]:
                        budget.starts = charge[:-1]
                        budget.save(state.hostname)
                else:
                    budget.record_failure(state.hostname, now)
            except (OSError, ValueError, TypeError):
                state.status, state.last_error_code = 'pending', 'local_state_unavailable'
                state.uncommitted_floor = floor
                state.order_not_before = max(state.order_not_before, floor)
                state.next_poll_at = max(next_poll, state.request_not_before)
                return changed
            state.uncommitted_floor = 0.0
            state.server_failures = failures
            state.start_charge = None
            state.order_not_before = max(state.order_not_before, floor, budget.deadline())
        elif changed and pem is not None:
            state.server_failures = 0
            # Recovery succeeded. Ordinary renewal/rotation isn't a failed-order
            # retry. Retain the recent reservations for any subsequent failure.
            budget = _HostOrders.load(state.hostname)
            if budget.failure_at is not None:
                budget.failure_at = None
                budget.save(state.hostname)
        state.failures, state.request_not_before = 0, 0.0
        if not current or state.status not in _TERMINAL_FAILURE:
            state.last_error_code = "order_failed" if state.status in _TERMINAL_FAILURE else None
        return changed
