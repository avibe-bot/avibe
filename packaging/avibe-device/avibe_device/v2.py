"""Code pairing (protocol v2): instance key, device key, Owner-redeemed six-digit code.

Trust model (docs/plans/voicebox-pairing-v2.md):

* The instance's TLS service key is pinned by the device from a descriptor the Owner copies
  out of Settings. Every device exchange runs over that pinned TLS.
* The device generates its own P-256 key before its first request. A binding is the device's
  public key; no long-lived bearer is ever issued or stored.
* Every device request is signed over a purpose, this instance's key fingerprint and a counter
  that must strictly increase per device key, so a signature never replays or crosses instances.
* A six-digit code only links "the screen the Owner is looking at" to a pending device key. It is
  shown by the device, typed by the authenticated Owner, single-use, rotating and attempt-limited.
  Plaintext codes live only in the listener's memory; this store keeps a keyed hash.

The state file is owner-private and every mutation runs under one process-safe lock.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path

from . import continuity

PROTOCOL = "avibe-device-v2"
CODE_SECONDS = 300
REQUEST_SECONDS = 1800
MAX_REQUESTS = 8
FAILURE_LIMIT = 5
LOCKOUT_SECONDS = 60
DEFAULT_PORT = 8766

_HEX32 = re.compile(r"[0-9a-f]{32}")
_CODE = re.compile(r"[0-9]{6}")
_B64URL = re.compile(r"[A-Za-z0-9_-]+")
_DEVICE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,96}")
_BOT = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MAX_COUNTER = 2**53


class PairingError(ValueError):
    """A typed, payload-free refusal. ``code`` is safe to show and log."""

    def __init__(self, code: str, **detail):
        super().__init__(code)
        self.code = code
        self.detail = detail


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(value: str, *, limit: int) -> bytes:
    if not isinstance(value, str) or not 0 < len(value) <= limit or not _B64URL.fullmatch(value):
        raise PairingError("invalid_request")
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except ValueError:
        raise PairingError("invalid_request") from None
    # One encoding per value: unused trailing bits must be zero, so a key or signature never
    # has a second spelling that slips past identity, revocation or replay checks.
    if b64url(raw) != value:
        raise PairingError("invalid_request")
    return raw


def message(purpose: str, fingerprint: str, *fields: str) -> bytes:
    """The exact bytes a device signs. Fields never contain a newline (validated formats)."""
    return "\n".join((PROTOCOL, purpose, fingerprint, *fields)).encode("ascii")


def load_public_key(encoded: str):
    from cryptography.hazmat.primitives.asymmetric import ec

    raw = unb64url(encoded, limit=88)
    if len(raw) != 65 or raw[0] != 4:
        raise PairingError("invalid_request")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError:
        raise PairingError("invalid_request") from None


def verify(encoded_key: str, signature: str, data: bytes) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    key = load_public_key(encoded_key)
    raw = unb64url(signature, limit=86)
    if len(raw) != 64:  # IEEE P1363 r||s, what PSA produces on the device.
        raise PairingError("unauthorized")
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    try:
        key.verify(der, data, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise PairingError("unauthorized") from None


def parse_counter(value) -> int:
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,15}", value):
        value = int(value)
    if type(value) is not int or not 0 < value < MAX_COUNTER:
        raise PairingError("invalid_request")
    return value


def validate_bot(bot) -> str:
    if not isinstance(bot, str) or not _BOT.fullmatch(bot):
        raise PairingError("invalid_bot")
    return bot


# --- instance identity -------------------------------------------------------------------------

class Identity:
    """This instance's TLS service key. The fingerprint is SHA-256 over its SubjectPublicKeyInfo."""

    def __init__(self, root: Path):
        self.key_path = root / "service-key.pem"
        self.cert_path = root / "service-cert.pem"

    def exists(self) -> bool:
        return self.key_path.is_file() and self.cert_path.is_file()

    def ensure(self) -> None:
        """Create the identity once; resume after a crash between writing the key and the cert."""
        if self.exists():
            return
        import datetime as dt
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        key = None
        if self.key_path.exists():
            try:
                key = serialization.load_pem_private_key(self.key_path.read_bytes(), password=None)
                if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
                    key = None
            except (ValueError, TypeError):
                key = None
            if key is None:
                # An incomplete key was never published (no certificate exists), so no device can
                # have pinned it: replacing it changes nothing anyone relies on.
                self.key_path.unlink()
        if key is None:
            key = self._create_key()
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Avibe voice hardware")])
        now = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(days=1))
                .not_valid_after(now + dt.timedelta(days=36500))
                .sign(key, hashes.SHA256()))
        # The certificate is published last, so a certificate never exists without its key.
        _atomic_write(self.cert_path, cert.public_bytes(serialization.Encoding.PEM), 0o644)

    def _create_key(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        key = ec.generate_private_key(ec.SECP256R1())
        self.key_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Private from the first byte and published atomically: no partially written key.
        _atomic_write(self.key_path, key.private_bytes(serialization.Encoding.PEM,
                                                       serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()), 0o600)
        return key

    def fingerprint(self) -> str:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        cert = x509.load_pem_x509_certificate(self.cert_path.read_bytes())
        spki = cert.public_key().public_bytes(serialization.Encoding.DER,
                                              serialization.PublicFormat.SubjectPublicKeyInfo)
        return b64url(hashlib.sha256(spki).digest())

    def verified_fingerprint(self) -> str:
        """Fingerprint of a usable identity: the private key must match the certificate.

        Raises FileNotFoundError or ValueError for a missing or damaged identity (persistent) and
        any other OSError for a transient read failure.
        """
        from cryptography.hazmat.primitives import serialization

        key = serialization.load_pem_private_key(self.key_path.read_bytes(), password=None)
        fingerprint = self.fingerprint()
        spki = key.public_key().public_bytes(serialization.Encoding.DER,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)
        if b64url(hashlib.sha256(spki).digest()) != fingerprint:
            raise ValueError("identity_key_mismatch")
        return fingerprint

    def ssl_context(self):
        import ssl

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.cert_path, self.key_path)
        return context


def descriptor(host: str, port: int, fingerprint: str) -> str:
    """What the Owner pastes into the device's setup page (its Custom OTA URL field)."""
    return f"https://{host}:{port}/device/v2#{fingerprint}"


def _atomic_write(path: Path, data: bytes, mode: int, *, witness: bool = False, cancelled=None) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            slot = continuity.stage(path, name, dirfd) if witness else None
            if cancelled is not None and cancelled.is_set():
                if slot is not None:
                    slot.unlink(missing_ok=True)
                raise PairingError("listener_cancelled")
            os.replace(name, path)
            os.fsync(dirfd)
            if witness:
                continuity.prune(path, slot)
        finally:
            os.close(dirfd)
    finally:
        Path(name).unlink(missing_ok=True)


# --- pairing store -----------------------------------------------------------------------------

class Store:
    """One instance-private pairing directory. At most one binding, never overwritten."""

    def __init__(self, root: Path):
        self.root = root
        self.path = root / "v2.json"

    @contextmanager
    def _locked(self, *, deadline: float | None = None, cancelled: threading.Event | None = None):
        """Optional bounded acquisition for Controller workers; legacy callers block."""
        import fcntl

        def checkpoint():
            if cancelled is not None and cancelled.is_set():
                raise PairingError("listener_cancelled")
            if deadline is not None and time.monotonic() >= deadline:
                raise PairingError("listener_failed")

        checkpoint()

        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.stat().st_uid != os.getuid():
            raise PairingError("invalid_state_owner")
        os.chmod(self.root, 0o700)
        fd = os.open(self.root / "v2.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if deadline is None and cancelled is None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                while True:
                    checkpoint()
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(.02)
            checkpoint()
            yield
        finally:
            os.close(fd)

    @staticmethod
    def _fresh() -> dict:
        return {"version": 1, "identity_fingerprint": None, "generation": 0, "requests": {}, "binding": None,
                "failures": 0, "locked_until": 0, "pepper": secrets.token_hex(32)}

    def _raw(self) -> dict | None:
        """The state file as stored, None if absent. A transient error is not a lost state."""
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            raise PairingError("state_io") from None
        try:
            row = json.loads(data.decode("utf-8"))  # Undecodable bytes are damage, like bad JSON.
        except ValueError:
            raise PairingError("state_unavailable") from None
        if not isinstance(row, dict) or not isinstance(row.get("pepper"), str):
            raise PairingError("state_unavailable")
        return {**self._fresh(), **row}

    def _read(self) -> dict:
        """The checked state: the state file is the authority over the identity it names.

        Classified afresh on every call (voicebox-pairing-v2-binding-invariant.md): nothing ever
        starts from an empty state or rebuilds an identity that was published.
        """
        identity = Identity(self.root)
        row = self._raw()
        if row is None:
            if identity.key_path.exists() or identity.cert_path.exists():
                raise PairingError("state_unavailable")  # State lost, identity kept.
            return self._fresh()  # Fresh: nothing created yet, nothing written by a read.
        recorded = row.get("identity_fingerprint")
        if recorded is None:
            # Creation interrupted before publication: only a state that never held anything may
            # adopt the identity the listener is about to finish; anything else is damage.
            if row["binding"] is not None or row["requests"] or row["generation"] != 0:
                raise PairingError("state_unavailable")
            return row
        try:
            current = identity.verified_fingerprint()
        except (FileNotFoundError, ValueError, TypeError):
            current = None  # Missing or damaged (including a key that no longer fits the cert).
        except OSError:
            raise PairingError("state_io") from None  # Transient: never suggest a reset.
        if current is None or not hmac.compare_digest(current, recorded):
            raise PairingError("state_unavailable")  # Identity lost or replaced.
        return row

    def _write(self, row: dict, *, cancelled=None) -> None:
        witness = continuity.prepare(self.path, row)
        _atomic_write(self.path, json.dumps(row, sort_keys=True).encode(), 0o600, witness=witness,
                      **({"cancelled": cancelled} if cancelled is not None else {}))
        if not witness:
            continuity.prune(self.path, None)

    def initialize(self, identity: "Identity") -> str:
        """Listener start, under its lease: create or verify state and identity, crash-consistently.

        Order: state with a null fingerprint, then the identity, then the fingerprint. A crash
        anywhere leaves either a fresh pair or one this method can finish; never a published
        identity without a state that names it.
        """
        with self._locked():
            row = self._raw()
            if row is None:
                if identity.key_path.exists() or identity.cert_path.exists():
                    raise PairingError("state_unavailable")
                row = self._fresh()
                self._write(row)
            if row.get("identity_fingerprint") is None:
                self._read()  # Only a state that never held anything may adopt the new identity.
                identity.ensure()
                row["identity_fingerprint"] = identity.fingerprint()
                self._write(row)
            return self._read()["identity_fingerprint"]

    def reset_unavailable(self, identity: "Identity") -> None:
        """Owner reset; the caller holds the listener lease. Only for an unavailable pair."""
        with self._locked():
            try:
                self._read()
            except PairingError as error:
                if error.code != "state_unavailable":
                    raise
            else:
                raise PairingError("state_available")
            # Identity first, then state: an interrupted reset is still unavailable and repeatable.
            identity.key_path.unlink(missing_ok=True)
            identity.cert_path.unlink(missing_ok=True)
            self.path.unlink(missing_ok=True)
            continuity.prune(self.path, None)

    def _code_hash(self, row: dict, request_id: str, code: str) -> str:
        return hmac.new(bytes.fromhex(row["pepper"]), f"{request_id}:{code}".encode(), "sha256").hexdigest()

    @staticmethod
    def _prune(row: dict, now: float) -> None:
        row["requests"] = {rid: req for rid, req in row["requests"].items()
                           if req.get("seen_at", 0) + REQUEST_SECONDS > now}

    # Listener side ---------------------------------------------------------------------------

    def reset_requests(self) -> None:
        """Listener lifecycle boundary: pending requests and their codes live only as long as the
        listener that answered them.

        Redemption can never match a code whose plaintext the running listener no longer holds,
        and an Owner can always clear squatted request slots by turning the connection point off
        and on. Dropping a request loses nothing secret: its claims were only ever readable inside
        pinned TLS, so no captured claim exists to replay. Bindings and revoked keys are kept.
        """
        with self._locked():
            row = self._read()
            row["requests"] = {}
            self._write(row)

    def claim(self, *, fingerprint: str, request_id: str, public_key: str, device_id: str,
              counter, signature: str, codes: dict, now: float | None = None, peer: str = "") -> dict:
        """Answer one signed device poll. ``codes`` is the listener's in-memory plaintext map."""
        if not isinstance(request_id, str) or not _HEX32.fullmatch(request_id):
            raise PairingError("invalid_request")
        if not isinstance(device_id, str) or not _DEVICE_ID.fullmatch(device_id):
            raise PairingError("invalid_request")
        counter = parse_counter(counter)
        verify(public_key, signature, message("claim", fingerprint, request_id, public_key, str(counter)))
        now = time.time() if now is None else now
        with self._locked():
            row = self._read()
            binding = row["binding"]
            if binding is not None:
                if not hmac.compare_digest(binding["public_key"], public_key):
                    raise PairingError("occupied")
                if counter <= binding["counter"]:
                    raise PairingError("unauthorized")
                binding["counter"] = counter
                self._write(row)
                return {"state": "bound"}
            self._prune(row, now)
            request = row["requests"].get(request_id)
            if request is None:
                # One pending request per network peer: a new request from the same address
                # replaces its earlier one, so one host cannot squat several slots.
                for rid in [rid for rid, req in row["requests"].items() if peer and req.get("peer") == peer]:
                    del row["requests"][rid]
                    codes.pop(rid, None)
                if len(row["requests"]) >= MAX_REQUESTS:
                    raise PairingError("busy")
                request = {"public_key": public_key, "device_id": device_id, "counter": 0, "peer": peer,
                           "created_at": now, "seen_at": now, "code_hash": None, "code_expires": 0}
                row["requests"][request_id] = request
            elif not hmac.compare_digest(request["public_key"], public_key):
                raise PairingError("unauthorized")
            if counter <= request["counter"]:
                raise PairingError("unauthorized")
            request.update(counter=counter, seen_at=now)
            code = codes.get(request_id)
            if (code is None or request["code_hash"] is None or request["code_expires"] <= now
                    or not hmac.compare_digest(request["code_hash"], self._code_hash(row, request_id, code))):
                live = {(rid, codes.get(rid)) for rid, req in row["requests"].items()
                        if rid != request_id and req["code_expires"] > now}
                while True:
                    code = f"{secrets.randbelow(10**6):06d}"
                    if all(other != code for _, other in live):
                        break
                codes[request_id] = code
                request.update(code_hash=self._code_hash(row, request_id, code), code_expires=now + CODE_SECONDS)
            self._write(row)
            return {"state": "code", "code": code, "expires_in": max(1, int(request["code_expires"] - now))}

    def admit(self, *, fingerprint: str, public_key: str, counter, signature: str,
              now: float | None = None) -> dict:
        """Authenticate a voice connection; the first success records confirmation."""
        counter = parse_counter(counter)
        verify(public_key, signature, message("ws", fingerprint, public_key, str(counter)))
        now = time.time() if now is None else now
        with self._locked():
            row = self._read()
            binding = row["binding"]
            if binding is None or not hmac.compare_digest(binding["public_key"], public_key):
                raise PairingError("unauthorized")
            if counter <= binding["counter"]:
                raise PairingError("unauthorized")
            binding["counter"] = counter
            if binding.get("confirmed_at") is None:
                binding["confirmed_at"] = now
            self._write(row)
            return {"binding_id": binding["binding_id"], "generation": row["generation"], "bot": binding["bot"],
                    "counter": counter}

    def activate(self, admitted: dict, epoch: str) -> None:
        """Only a validated handshake acquires publication rights."""
        with self._locked():
            self._activate_locked(admitted, epoch)

    def _activate_locked(self, admitted: dict, epoch: str, *, cancelled=None) -> None:
        """Also used by the managed owner, under the same flock as its drain."""
        row = self._read()
        binding = row["binding"]
        counter = admitted["counter"]
        if (not binding or binding["binding_id"] != admitted["binding_id"]
                or row["generation"] != admitted["generation"] or binding["bot"] != admitted["bot"]
                or type(counter) is not int or not 0 < counter <= binding["counter"]
                or not isinstance(epoch, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", epoch)):
            raise PairingError("binding_changed")
        owner = binding.get("connection", {})
        prior = owner.get("counter", 0) if isinstance(owner, dict) else None
        if type(prior) is not int or not 0 <= prior <= binding["counter"]:
            # A damaged optional owner can only be replaced by the newest
            # signed admission. Older, delayed candidates cannot acquire it.
            if counter != binding["counter"]:
                raise PairingError("unauthorized")
        elif counter <= prior:
            raise PairingError("unauthorized")
        binding["connection"] = {"counter": counter, "epoch": epoch}
        self._write(row, cancelled=cancelled)

    def active(self, binding_id: str, generation: int, epoch: str | None = None, *, bot: str | None = None) -> bool:
        with self._locked():
            row = self._read()
            binding = row["binding"]
            owner = binding.get("connection") if binding else None
            return bool(binding and binding["binding_id"] == binding_id and row["generation"] == generation
                        and (bot is None or binding["bot"] == bot)
                        and (epoch is None or isinstance(owner, dict) and owner.get("epoch") == epoch))

    # Owner side (called only after the host verified instance-Owner admission) ---------------

    def redeem(self, code, bot, now: float | None = None) -> dict:
        bot = validate_bot(bot)
        if not isinstance(code, str) or not _CODE.fullmatch(code):
            raise PairingError("wrong_or_expired")
        now = time.time() if now is None else now
        with self._locked():
            row = self._read()
            if row["binding"] is not None:
                raise PairingError("occupied")
            if row["locked_until"] > now:
                raise PairingError("too_many_attempts", retry_after=int(row["locked_until"] - now) + 1)
            self._prune(row, now)
            candidate = None
            matches = 0
            for rid, request in row["requests"].items():
                expected = request["code_hash"] if request["code_expires"] > now else None
                if expected is not None and hmac.compare_digest(expected, self._code_hash(row, rid, code)):
                    matches += 1
                    candidate = rid
            if matches != 1:
                row["failures"] += 1
                if row["failures"] >= FAILURE_LIMIT:
                    # Every live code dies with the lockout; devices fetch fresh ones.
                    for request in row["requests"].values():
                        request.update(code_hash=None, code_expires=0)
                    row.update(failures=0, locked_until=now + LOCKOUT_SECONDS)
                self._write(row)
                raise PairingError("wrong_or_expired")
            request = row["requests"][candidate]
            row["binding"] = {"binding_id": secrets.token_hex(16), "request_id": candidate,
                              "public_key": request["public_key"], "device_id": request["device_id"],
                              "bot": bot, "created_at": now, "confirmed_at": None,
                              "counter": request["counter"]}
            row.update(requests={}, failures=0, locked_until=0)
            self._write(row)
            return self._project(row)

    def unpair(self, binding_id) -> None:
        if not isinstance(binding_id, str) or not _HEX32.fullmatch(binding_id):
            raise PairingError("binding_changed")
        with self._locked():
            row = self._read()
            binding = row["binding"]
            if binding is None or not hmac.compare_digest(binding["binding_id"], binding_id):
                raise PairingError("binding_changed")
            # Nothing is remembered about the old key: like any key, it may only ask for a code,
            # and only the Owner typing that code can bind it again.
            row.update(binding=None, generation=row["generation"] + 1)
            self._write(row)

    def set_bot(self, bot, *, running: bool) -> dict:
        bot = validate_bot(bot)
        if running:
            raise PairingError("stop_device_before_target_change")
        with self._locked():
            row = self._read()
            if row["binding"] is None:
                raise PairingError("pair_device_first")
            binding = row["binding"]
            if binding["bot"] != bot:
                # Retarget invalidates the active epoch and every previously
                # authenticated candidate, even for an A -> B -> A sequence.
                binding["connection"] = {"counter": binding["counter"], "epoch": None}
                binding["bot"] = bot
            self._write(row)
            return self._project(row)

    def status(self) -> dict:
        with self._locked():
            return self._project(self._read())

    @staticmethod
    def _project(row: dict) -> dict:
        """The only shape that leaves the plugin: no key, counter, hash, request or code."""
        binding = row["binding"]
        if binding is None:
            return {"paired": False, "binding": None}
        return {"paired": True, "binding": {
            "binding_id": binding["binding_id"], "device_id": binding["device_id"], "bot": binding["bot"],
            "created_at": binding["created_at"], "confirmed_at": binding["confirmed_at"]}}


class BindingGate:
    """Adapts one admitted binding to the existing voice ``ConnectionScope`` contract."""

    def __init__(self, store: Store, admitted: dict):
        self.store = store
        self.binding_id = admitted["binding_id"]
        self.generation = admitted["generation"]
        self.bot = admitted["bot"]
        self.admitted = admitted
        self.epoch = None

    def read(self) -> dict:
        return {"bot": self.bot, "binding_id": self.binding_id, "generation": self.generation}

    def activate(self, epoch: str) -> None:
        self.store.activate(self.admitted, epoch)
        self.epoch = epoch

    def adopt(self, epoch: str) -> None:
        """The managed Controller already acquired this epoch in its owner step."""
        if not self.store.active(self.binding_id, self.generation, epoch, bot=self.bot):
            raise PairingError("binding_changed")
        self.epoch = epoch

    def active(self, generation: int) -> bool:
        return generation == self.generation and self.store.active(self.binding_id, generation, self.epoch, bot=self.bot)

    def accepts(self, device_id: str, authorization: str, *, generation: int | None = None) -> bool:
        return device_id == self.binding_id and self.active(self.generation if generation is None else generation)
