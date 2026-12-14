"""Wire envelopes at the browser connection's application channel boundary."""

from dataclasses import dataclass
import json
import re

from core.mobile_health_contract import MobileError, object_fields

CHANNEL_PROTOCOL = "avibe-browser-v1"
TICKET_PREFIX = "ticket."
TICKET_TTL = 30
MAX_FRAME_BYTES = 4096

_REQUEST_ID = re.compile(r"bhreq_[a-f0-9]{32}")
_TARGET = re.compile(r"[a-f0-9]{32}")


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


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result
