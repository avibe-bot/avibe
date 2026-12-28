"""The Surface v1 wire contract, shared by the runtime's two listeners."""

from __future__ import annotations

import json
import re
from typing import Any

PROTOCOL = "avibe-surface-v1"
CREDENTIAL_POLICY = "owner_process_v1"
CONTEXT_POLICY = "full_partner_context_v1"
PUBLIC_PREFIX = "/api/surfaces"
IPC_PREFIX = "/internal/surfaces"
VERSION = "/v1"
CONVERSATIONS = VERSION + "/conversations"
LOOPBACK_CONVERSATIONS = PUBLIC_PREFIX + CONVERSATIONS
IPC_CONVERSATIONS = IPC_PREFIX + CONVERSATIONS
IPC_SURFACE_AUTH = "X-Avibe-Surface-Authorization"
MAX_FRAME_BYTES = 4096
OPEN_TIMEOUT = 5
HEARTBEAT_TIMEOUT = 45
HEARTBEAT_MIN_INTERVAL_MS = 250
MAX_CONNECTIONS = 32
INVITATION_TTL = 120
MAX_INVITATIONS = 32
KINDS = frozenset({"phone", "voice_box", "mobile", "headset", "web"})
SURFACE_ID = re.compile(r"sf_[0-9a-f]{32}\Z")
REQUEST_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
HEX_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
# The last base64url character has two zero padding bits for a 32-byte value.
TOKEN = re.compile(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]\Z")


class SurfaceError(Exception):
    """Only fixed, value-free codes cross the connection boundary."""

    def __init__(self, code: str, status: int = 422):
        super().__init__(code)
        self.code = code
        self.status = status


def request_error_policy(error: SurfaceError) -> str:
    """Classify fixed server errors; receipts carry the client's retry decision."""
    if error.code == "output_context_changed":
        return "refresh"
    if error.status == 401:
        return "close"
    return "retry" if error.status >= 500 or error.status == 429 else "permanent"


def request_retry_delay(attempt: int) -> float:
    """Shared capped exponential delay, starting with attempt zero."""
    return min(5.0, 0.25 * 2 ** min(max(0, attempt), 5))


def manifest() -> dict[str, Any]:
    return {"protocol": PROTOCOL, "capabilities": ["heartbeat", "close"]}


def target(bot: str) -> dict[str, Any]:
    return {"bot": bot, "conversation": {"kind": "main"}}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError


def parse_object(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_FRAME_BYTES:
        raise SurfaceError("frame_too_large", 413)
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_reject_constant)
        if type(value) is not dict:
            raise ValueError
        json.dumps(value, ensure_ascii=False).encode("utf-8")  # Reject escaped unpaired surrogates.
    except (ValueError, RecursionError):
        raise SurfaceError("invalid_payload") from None
    return value


def fields(data: dict, required: set[str], optional: set[str] = frozenset()) -> None:
    if not required <= data.keys() or data.keys() - required - optional:
        raise SurfaceError("invalid_payload")


def canonical(scope: dict, path: str) -> bool:
    return path.isascii() and scope.get("raw_path") == path.encode("ascii") and not scope.get("query_string")


def bearer(values: list[str]) -> str:
    if len(values) == 1 and values[0].startswith("Bearer ") and TOKEN.fullmatch(values[0][7:]):
        return values[0][7:]
    raise SurfaceError("surface_unauthorized", 401)
