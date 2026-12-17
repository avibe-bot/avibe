"""Wire envelopes at the browser connection's application channel boundary."""

import base64
from dataclasses import dataclass, field
import hashlib
import json
import re

from core.mobile_health_contract import MobileError, object_fields
CHANNEL_PROTOCOL = "avibe-browser-v1"
TICKET_PREFIX = "ticket."
TICKET_TTL = 30
MAX_FRAME_BYTES = 4096
MAX_PROTECTED_FRAME_BYTES = 4 * 1024 * 1024

_REQUEST_ID = re.compile(r"bhreq_[a-f0-9]{32}")
_HOLD_ID = re.compile(r"bhold_[a-f0-9]{32}")
_NONCE = re.compile(r"[A-Za-z0-9_-]{43}")
_TARGET = re.compile(r"[a-f0-9]{32}")
_SNAPSHOT_CODES = ("ok", "hold_inactive", "target_changed", "user_turn", "unsupported_operation", "result_too_large")


@dataclass(frozen=True)
class Click:
    request_id: str
    target: str
    decision: str
    consent_nonce: str | None = field(default=None, repr=False)

    @classmethod
    def from_frame(cls, frame: str) -> "Click":
        if len(frame) > MAX_FRAME_BYTES or len(frame.encode("utf-8")) > MAX_FRAME_BYTES:
            raise MobileError("invalid_frame")
        try:
            data = json.loads(frame, object_pairs_hook=_unique_object)
            object_fields(data, {"type", "request_id", "target", "decision"}, {"consent_nonce"})
            if (data["type"] != "handover.click" or data["decision"] not in ("accept", "decline")
                    or not _REQUEST_ID.fullmatch(data["request_id"]) or not _TARGET.fullmatch(data["target"])):
                raise ValueError
            if "consent_nonce" in data:
                if data["decision"] != "accept":
                    raise ValueError
                consent_digest(data["consent_nonce"])
        except (MobileError, ValueError, TypeError, RecursionError):
            raise MobileError("invalid_frame") from None
        return cls(data["request_id"], data["target"], data["decision"], data.get("consent_nonce"))


def consent_digest(value: str) -> str:
    try:
        if not isinstance(value, str) or not _NONCE.fullmatch(value):
            raise ValueError
        raw = base64.urlsafe_b64decode(value + "=")
        if len(raw) != 32 or base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != value:
            raise ValueError
    except ValueError:
        raise MobileError("invalid_frame") from None
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class HoldProof:
    hold_id: str | None = None
    request_id: str | None = None
    digest: str | None = field(default=None, repr=False)

    @classmethod
    def from_fields(cls, data: dict, base: set[str], *, allow_hold_without_nonce: bool = False) -> "HoldProof":
        identifier = "hold_id" if "hold_id" in data else "request_id"
        fields = base | {identifier}
        nonce_optional = allow_hold_without_nonce and identifier == "hold_id"
        if not nonce_optional:
            fields.add("consent_nonce")
        try:
            object_fields(data, fields, {"consent_nonce"} if nonce_optional else set())
            value = data[identifier]
            rule = _HOLD_ID if identifier == "hold_id" else _REQUEST_ID
            if not isinstance(value, str) or not rule.fullmatch(value):
                raise ValueError
            digest = consent_digest(data["consent_nonce"]) if "consent_nonce" in data else None
        except (ValueError, TypeError, MobileError):
            raise MobileError("invalid_frame") from None
        return cls(value if identifier == "hold_id" else None, value if identifier == "request_id" else None, digest)


@dataclass(frozen=True)
class SnapshotResult:
    hold_id: str
    operation_id: str
    code: str
    snapshot: str | None = field(default=None, repr=False)

    @classmethod
    def from_frame(cls, frame: dict) -> "SnapshotResult":
        try:
            code = frame.get("code")
            fields = {"type", "hold_id", "operation_id", "code"}
            if code == "ok":
                fields.add("snapshot")
            object_fields(frame, fields)
            if (frame["type"] != "browser.result" or code not in _SNAPSHOT_CODES
                    or any(not isinstance(frame[key], str) or not 0 < len(frame[key]) <= 256
                           for key in ("hold_id", "operation_id"))
                    or (code == "ok" and not isinstance(frame["snapshot"], str))
                    or len(json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    > MAX_PROTECTED_FRAME_BYTES):
                raise ValueError
        except (MobileError, ValueError, TypeError, RecursionError):
            raise MobileError("invalid_frame") from None
        return cls(frame["hold_id"], frame["operation_id"], code, frame.get("snapshot"))


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result
