"""Narrow verified avault handoff for the instance browser channel."""

import base64
import binascii
import json
import re
import subprocess
import threading
from dataclasses import dataclass, field

from core.process_isolation import isolated_subprocess_kwargs

from core.avault_verification import (
    AvaultVerificationError,
    build_avault_subprocess_env,
    prepare_verified_avault_launch,
)

_EPOCH = re.compile(r"[a-f0-9]{64}")
_ENCODED = re.compile(r"[A-Za-z0-9_-]+")
_FLIGHT_BYTES = 48
_SEALED_KEY_BYTES = 60
_MAX_REPLY_BYTES = 512
_HELPER_TIMEOUT = 3
_HELPERS = threading.BoundedSemaphore(4)
# Release avault with these operations before enabling the browser account channel.
_MIN_AVAULT_VERSION = "0.1.20"


class BrowserCustodyError(ValueError):
    """The instance browser identity or fixed Noise responder is unavailable."""


@dataclass(frozen=True)
class BrowserStaticKey:
    public_key: str
    sealed_key: str = field(repr=False)


@dataclass(frozen=True, repr=False)
class BrowserHandshake:
    flight2: bytes
    receive_key: bytes
    send_key: bytes


def encode_field(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode_field(value: object, size: int) -> bytes:
    if not isinstance(value, str) or len(value) != (size * 8 + 5) // 6 or not _ENCODED.fullmatch(value):
        raise BrowserCustodyError("Invalid browser custody field")
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except binascii.Error:
        raise BrowserCustodyError("Invalid browser custody field") from None
    if encode_field(raw) != value:
        raise BrowserCustodyError("Invalid browser custody field")
    return raw


def validate_epoch(value: object) -> str:
    if not isinstance(value, str) or not _EPOCH.fullmatch(value):
        raise BrowserCustodyError("Invalid browser pairing epoch")
    return value


def static_key(public_key: str, sealed_key: str) -> BrowserStaticKey:
    decode_field(public_key, 32)
    decode_field(sealed_key, _SEALED_KEY_BYTES)
    return BrowserStaticKey(public_key, sealed_key)


def parse_document(encoded: bytes):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise BrowserCustodyError("Duplicate browser field")
        return result

    return json.loads(encoded, object_pairs_hook=unique)


def _pipe(command: list[str], directory: str, payload: bytes) -> bytes:
    with subprocess.Popen(
        command,
        cwd=directory,
        env=build_avault_subprocess_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        **isolated_subprocess_kwargs(console=False),
    ) as process:
        timed_out = threading.Event()

        def expire():
            timed_out.set()
            process.kill()

        timer = threading.Timer(_HELPER_TIMEOUT, expire)
        timer.start()
        try:
            process.stdin.write(payload)
            process.stdin.close()
            output = process.stdout.read(_MAX_REPLY_BYTES + 1)
            if len(output) > _MAX_REPLY_BYTES or process.wait() != 0 or timed_out.is_set():
                raise BrowserCustodyError("Browser custody unavailable")
            return output
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()


def _call(configured_path: str, operation: str, payload: dict, fields: set[str]) -> dict:
    from vibe.api import _avault_store_args

    if not _HELPERS.acquire(blocking=False):
        raise BrowserCustodyError("Browser custody busy")
    try:
        launch = prepare_verified_avault_launch(configured_path=configured_path, min_version=_MIN_AVAULT_VERSION)
        result = parse_document(_pipe(
            [launch.exec_path, *_avault_store_args(), "browser-channel", operation], launch.exec_dir,
            json.dumps(payload, separators=(",", ":")).encode("ascii"),
        ))
    except (AvaultVerificationError, OSError, ValueError, RecursionError, subprocess.SubprocessError):
        raise BrowserCustodyError("Browser custody unavailable") from None
    finally:
        _HELPERS.release()
    if not isinstance(result, dict) or result.keys() != fields:
        raise BrowserCustodyError("Invalid browser custody reply")
    return result


def provision(configured_path: str, epoch: str) -> BrowserStaticKey:
    result = _call(configured_path, "provision", {"pairing_epoch": validate_epoch(epoch)}, {"public_key", "sealed_key"})
    return static_key(**result)


def respond(configured_path: str, epoch: str, key: BrowserStaticKey, flight1: bytes) -> BrowserHandshake:
    if len(flight1) != _FLIGHT_BYTES:
        raise BrowserCustodyError("Invalid browser handshake")
    result = _call(
        configured_path, "respond",
        {"pairing_epoch": validate_epoch(epoch), "public_key": key.public_key, "sealed_key": key.sealed_key,
         "flight1": encode_field(flight1)},
        {"flight2", "receive_key", "send_key"},
    )
    return BrowserHandshake(
        decode_field(result["flight2"], _FLIGHT_BYTES),
        decode_field(result["receive_key"], 32),
        decode_field(result["send_key"], 32),
    )
