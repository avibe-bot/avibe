"""One-shot avault mail pipes, exclusively for the local mail service.

Synchronous: use asyncio.to_thread on the controller loop. No key operations,
sender trust decisions or fallback cryptography belong in this adapter.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Literal

import idna

from core.avault_verification import AvaultVerificationError, build_avault_subprocess_env, prepare_verified_avault_launch
from core.process_isolation import isolated_subprocess_kwargs

_MIN_AVAULT_VERSION = "0.1.21"
_HELPERS = threading.BoundedSemaphore(4)
_HELPER_TIMEOUT = 5.0
_CAPS = {"provision": 4096, "attest": 4096, "seal": 98_304, "open": 1_572_864}
_STORES = ("auto", "file", "keychain", "tpm", "tpm2")
_ENCODED = re.compile(r"[A-Za-z0-9_-]+")
_LETTER_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_ORIGIN = re.compile(r"https://(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::([1-9][0-9]{0,4}))?/?", re.ASCII | re.I)
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_INSTANCE_CONTENT_MAX = 49_152
_GATEWAY_CONTENT_MAX = 1_048_576
_UNSET = object()
_GATEWAY = "smtp.avibe.email"


class MailCustodyError(ValueError):
    """No trusted custody result. Never include request or reply data in diagnostics."""

    def __init__(self, *, authorization_required: bool = False):
        super().__init__("Mail custody unavailable")
        self.authorization_required = authorization_required


class SlotUnavailable(MailCustodyError):
    """Complete, unsuccessful helper operation; not a timeout or a broken pipe.

    This alone is never evidence of key loss. In particular the helper can
    also exit 70 for local resource and internal errors.
    """


class MailAddressingMismatchError(ValueError):
    """Stop and reconcile the pull; do not open, acknowledge or refuse this row."""


def canonicalize_backend_origin(url: object) -> str:
    """Derive the binding from a validated pairing URL, not relay-supplied data."""
    if type(url) is not str or len(url) > 512 or not (match := _ORIGIN.fullmatch(url)):
        raise MailCustodyError()
    host, port = match.groups()
    host = host.lower()
    try:
        if host.startswith("["):
            address = ipaddress.IPv6Address(host[1:-1])
            if address.ipv4_mapped is not None:
                raise ValueError
            host = f"[{address}]"
        elif re.fullmatch(r"[0-9]+|0x[0-9a-f]*", host.rsplit(".", 1)[-1]):
            # URL parsers may treat numeric final labels as abbreviated/octal/hex IPv4.
            if str(ipaddress.IPv4Address(host)) != host:
                raise ValueError
        else:
            if len(host) > 253:
                raise ValueError
            for label in host.split("."):
                if not _DNS_LABEL.fullmatch(label):
                    raise ValueError
                if label.startswith("xn--") and idna.alabel(idna.ulabel(label)).decode("ascii") != label:
                    raise ValueError
        if port and int(port) > 65535:
            raise ValueError
    except (ValueError, idna.IDNAError):
        raise MailCustodyError() from None
    return f"https://{host}" + (f":{port}" if port and port != "443" else "")


def validate_backend_origin(origin: object) -> str:
    canonical = canonicalize_backend_origin(origin)
    if canonical != origin:
        raise MailCustodyError()
    return canonical


def validate_instance_id(value: object) -> str:
    if type(value) is not str or len(value) > 128 or not _ENCODED.fullmatch(value):
        raise MailCustodyError()
    return value


def validate_letter_id(value: object) -> str:
    if type(value) is not str or not _LETTER_ID.fullmatch(value):
        raise MailCustodyError()
    return value


def encode_field(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode(value: object, maximum: int) -> bytes:
    if type(value) is not str or len(value) > (maximum * 8 + 5) // 6 or not _ENCODED.fullmatch(value):
        raise MailCustodyError()
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except binascii.Error:
        raise MailCustodyError() from None
    if encode_field(raw) != value:
        raise MailCustodyError()
    return raw


def decode_field(value: object, size: int) -> bytes:
    raw = _decode(value, size)
    if len(raw) != size:
        raise MailCustodyError()
    return raw


def parse_document(encoded: str | bytes) -> object:
    """Decode one UTF-8 JSON value, retaining duplicate detection at every level."""
    def unique(pairs):
        result = dict(pairs)
        if len(pairs) != len(result):
            raise MailCustodyError()
        return result

    def invalid(_):
        raise MailCustodyError()

    try:
        text = encoded.decode("utf-8") if isinstance(encoded, bytes) else encoded
        return json.loads(text, object_pairs_hook=unique, parse_constant=invalid)
    except (ValueError, TypeError, RecursionError):
        raise MailCustodyError() from None


def _fields(value: object, names: set[str]) -> dict:
    if not isinstance(value, dict) or value.keys() != names:
        raise MailCustodyError()
    return value


@dataclass(frozen=True)
class MailSlot:
    backend_origin: str
    instance_id: str
    seal_key: str
    sign_key: str
    key_id: str
    sealed_slot: str = field(repr=False)

    def __post_init__(self):
        validate_backend_origin(self.backend_origin)
        validate_instance_id(self.instance_id)
        for key in (self.seal_key, self.sign_key, self.key_id):
            decode_field(key, 32)
        decode_field(self.sealed_slot, 93)

    def to_wire(self) -> dict[str, str]:
        return asdict(self)

    @classmethod
    def from_wire(cls, value: object) -> MailSlot:
        return cls(**_fields(value, {"backend_origin", "instance_id", "seal_key", "sign_key", "key_id", "sealed_slot"}))


@dataclass(frozen=True)
class MailRecipient:
    instance_id: str
    seal_key: str
    sign_key: str
    key_id: str

    def __post_init__(self):
        validate_instance_id(self.instance_id)
        for key in (self.seal_key, self.sign_key, self.key_id):
            decode_field(key, 32)

    def to_wire(self) -> dict[str, str]:
        return asdict(self)


@dataclass(frozen=True)
class MailOpenOpened:
    kind: Literal[1, 2]
    sender_id: str
    sender_seal_key: str | None
    sender_sign_key: str
    sender_key_id: str
    content: bytes = field(repr=False)


@dataclass(frozen=True)
class MailOpenRejected:
    """A verified helper authenticated the slot and rejected the letter."""


@dataclass(frozen=True)
class MailOpenUnavailable:
    authorization_required: bool = False
    # Not a disposition; only used by the local recovery worker after a
    # successful new-slot attestation. Pull must always keep this letter.
    failed_slot: bool = field(default=False, repr=False, compare=False)


MailOpenResult = MailOpenOpened | MailOpenRejected | MailOpenUnavailable


def _pipe(command: list[str], directory: str, payload: bytes, cap: int) -> bytes:
    """Bound both pipes independently. A broken input pipe is not the child's exit status."""
    if len(payload) > cap:
        raise MailCustodyError()
    env = build_avault_subprocess_env(base_env=os.environ, deliver_run=False)
    if env.get("AVAULT_STORE", "auto") not in _STORES:
        raise MailCustodyError()
    with subprocess.Popen(
        command, cwd=directory, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, **isolated_subprocess_kwargs(console=False),
    ) as process:
        deadline = time.monotonic() + _HELPER_TIMEOUT
        sent = False
        output = None

        def write():
            nonlocal sent
            try:
                with process.stdin as stream:
                    count = stream.write(payload)
                sent = count == len(payload)  # close/flush must have succeeded too
            except OSError:
                pass

        def read():
            nonlocal output
            try:
                with process.stdout as stream:
                    data = stream.read(cap + 1)
                if len(data) <= cap:
                    output = data
            except OSError:
                pass

        # Either side can exceed an OS pipe buffer. Wait independently of both,
        # keeping stderr writable through exit (including early Keychain denial).
        pumps = [threading.Thread(target=write), threading.Thread(target=read)]
        timed_out = False
        try:
            for pump in pumps:
                pump.start()
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if process.poll() is None:
                process.kill()
            rc = process.wait()
            for pump in pumps:
                if pump.ident is not None:
                    pump.join()
        if rc == 70 and sent and not timed_out and output == b"":
            raise SlotUnavailable()
        if rc or timed_out or not sent or output is None:
            raise MailCustodyError(authorization_required=rc == 77)
        return output


def _call(configured_path: str, operation: str, request: dict) -> dict:
    from vibe.api import _avault_store_args

    if not _HELPERS.acquire(blocking=False):
        raise MailCustodyError()
    try:
        args = _avault_store_args()
        if args != [] and not (isinstance(args, list) and len(args) == 2 and args[0] == "--store" and args[1] in _STORES):
            raise MailCustodyError()
        launch = prepare_verified_avault_launch(configured_path=configured_path, min_version=_MIN_AVAULT_VERSION)
        encoded = json.dumps(request, separators=(",", ":"), allow_nan=False).encode("ascii")
        command = [launch.exec_path, *args, "mail", operation]
        output = _pipe(command, launch.exec_dir, encoded, _CAPS[operation])
        if not output.startswith(b"{") or not output.endswith(b"}"):
            raise MailCustodyError()
        reply = parse_document(output)
        if not isinstance(reply, dict):
            raise MailCustodyError()
        return reply
    except MailCustodyError:
        raise
    except (AvaultVerificationError, OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
        raise MailCustodyError() from None
    finally:
        _HELPERS.release()


def provision(configured_path: str, *, backend_origin: str, instance_id: str) -> MailSlot:
    binding = {"backend_origin": validate_backend_origin(backend_origin), "instance_id": validate_instance_id(instance_id)}
    slot = MailSlot.from_wire(_call(configured_path, "provision", binding))
    if (slot.backend_origin, slot.instance_id) != (backend_origin, instance_id):
        raise MailCustodyError()
    return slot


def attest(configured_path: str, slot: MailSlot) -> str:
    result = _call(configured_path, "attest", {"slot": slot.to_wire()})
    proof = _fields(result, {"proof"})["proof"]
    decode_field(proof, 64)
    return proof


def seal(
    configured_path: str, *, slot: MailSlot, recipient: MailRecipient, letter_id: str, content: bytes,
) -> str:
    if type(content) is not bytes or not 1 <= len(content) <= _INSTANCE_CONTENT_MAX or slot.instance_id == recipient.instance_id:
        raise MailCustodyError()
    result = _call(configured_path, "seal", {
        "slot": slot.to_wire(), "recipient": recipient.to_wire(),
        "letter_id": validate_letter_id(letter_id), "content": encode_field(content),
    })
    sealed = _fields(result, {"sealed"})["sealed"]
    if len(_decode(sealed, 65_536 + 48)) - 48 not in (4096, 16_384, 65_536):
        raise MailCustodyError()
    return sealed


def filter_untrusted_letter(letter: object) -> dict[str, str] | None:
    """A3.2, only after matching the row. Mappings must already be duplicate-checked."""
    try:
        if isinstance(letter, (str, bytes)):
            if len(letter) > _CAPS["open"]:
                return None
            letter = parse_document(letter)
        if not isinstance(letter, Mapping) or len(letter) != 2 or set(letter) != {"letter_id", "sealed"}:
            return None
        letter_id = validate_letter_id(letter["letter_id"])
        sealed = letter["sealed"]
        if type(sealed) is str and len(sealed) <= 1_485_547 and _ENCODED.fullmatch(sealed):
            return {"letter_id": letter_id, "sealed": sealed}
    except (MailCustodyError, KeyError, TypeError):
        pass
    return None


def _open_result(result: dict, slot: MailSlot) -> MailOpenResult:
    if result == {"status": "rejected"}:
        return MailOpenRejected()
    _fields(result, {"status", "kind", "sender_id", "sender_seal_key", "sender_sign_key", "sender_key_id", "content"})
    kind, sender, seal_key = result["kind"], result["sender_id"], result["sender_seal_key"]
    if result["status"] != "opened" or type(kind) is not int or kind not in (1, 2):
        raise MailCustodyError()
    if kind == 1:
        if validate_instance_id(sender) == slot.instance_id:
            raise MailCustodyError()
        decode_field(seal_key, 32)
    elif sender != _GATEWAY or seal_key is not None:
        raise MailCustodyError()
    decode_field(result["sender_sign_key"], 32)
    decode_field(result["sender_key_id"], 32)
    content = _decode(result["content"], _INSTANCE_CONTENT_MAX if kind == 1 else _GATEWAY_CONTENT_MAX)
    if not content:
        raise MailCustodyError()
    return MailOpenOpened(kind, sender, seal_key, result["sender_sign_key"], result["sender_key_id"], content)


def _validate_letter_args(letter: object, raw_letter_json: str | bytes | None) -> None:
    # Caller mistakes are never evidence against a letter. Explicit letter=None is A3.2 null.
    if (letter is _UNSET) == (raw_letter_json is None):
        raise TypeError("Supply exactly one of letter and raw_letter_json")
    if raw_letter_json is not None and type(raw_letter_json) not in (str, bytes):
        raise TypeError("raw_letter_json must be str or bytes")


def open_letter(
    configured_path: str, *, slot: MailSlot, addressed_key_id: object,
    letter: object = _UNSET, raw_letter_json: str | bytes | None = None,
) -> MailOpenResult:
    """Only for a complete, attributable pull. Never try another key on failure."""
    _validate_letter_args(letter, raw_letter_json)
    if type(addressed_key_id) is not str or addressed_key_id != slot.key_id:
        raise MailAddressingMismatchError()
    filtered = filter_untrusted_letter(raw_letter_json if raw_letter_json is not None else letter)
    try:
        result = _call(configured_path, "open", {"slot": slot.to_wire(), "letter": filtered})
        return _open_result(result, slot)
    except MailCustodyError as exc:
        return MailOpenUnavailable(authorization_required=exc.authorization_required, failed_slot=isinstance(exc, SlotUnavailable))
