"""Wire envelopes at the browser connection's application channel boundary."""

from dataclasses import dataclass, field
import json
import re

from core.mobile_health_contract import MobileError, object_fields
from vibe.browser_noise import MAX_PLAINTEXT_BYTES

CHANNEL_PROTOCOL = "avibe-browser-v1"
TICKET_PREFIX = "ticket."
TICKET_TTL = 30
MAX_FRAME_BYTES = 4096

_REQUEST_ID = re.compile(r"bhreq_[a-f0-9]{32}")
_TARGET = re.compile(r"[a-f0-9]{32}")
_SNAPSHOT_CODES = ("ok", "hold_inactive", "target_changed", "user_turn", "unsupported_operation", "result_too_large")


@dataclass(frozen=True)
class Click:
    request_id: str
    target: str
    decision: str

    @classmethod
    def from_frame(cls, frame: str) -> "Click":
        if len(frame) > MAX_FRAME_BYTES or len(frame.encode("utf-8")) > MAX_FRAME_BYTES:
            raise MobileError("invalid_frame")
        try:
            data = json.loads(frame, object_pairs_hook=_unique_object)
            object_fields(data, {"type", "request_id", "target", "decision"})
            if (data["type"] != "handover.click" or data["decision"] not in ("accept", "decline")
                    or not _REQUEST_ID.fullmatch(data["request_id"]) or not _TARGET.fullmatch(data["target"])):
                raise ValueError
        except (MobileError, ValueError, TypeError, RecursionError):
            raise MobileError("invalid_frame") from None
        return cls(data["request_id"], data["target"], data["decision"])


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
                    > MAX_PLAINTEXT_BYTES):
                raise ValueError
        except (MobileError, ValueError, TypeError, RecursionError):
            raise MobileError("invalid_frame") from None
        return cls(frame["hold_id"], frame["operation_id"], code, frame.get("snapshot"))


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result
