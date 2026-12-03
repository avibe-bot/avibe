"""Closed, display-safe facts of a correlated post-write engine error. Never replay it."""

from __future__ import annotations

from dataclasses import dataclass


_MESSAGES = {
    "unauthorized": "Upstream authentication failed.",
    "forbidden": "Upstream denied the request.",
    "rate_limited": "Upstream rate limit exceeded.",
    "server_error": "Upstream service error.",
    "incomplete": "Upstream response incomplete.",
    "upstream_error": "Upstream request failed.",
}


@dataclass(frozen=True)
class ReceivedUpstreamError:
    status: int
    code: str
    message: str

    @property
    def classification_code(self) -> str | None:
        # Only these closed labels are positive machine evidence for Source health.
        # Don't feed the generic "upstream_error" label to the HTTP classifier.
        return {
            "unauthorized": "authentication_error",
            "rate_limited": "rate_limit_error",
            "server_error": "server_error",
        }.get(self.code)

    def disposition(self) -> dict:
        return {"disposition": "upstream_error", "status": self.status, "code": self.code, "message": self.message}

    @classmethod
    def read(cls, frame: dict) -> ReceivedUpstreamError:
        # The two transports validate their own outer envelope before calling here.
        status, code, message = frame["status"], frame["code"], frame["message"]
        if (
            type(status) is not int
            or (status != 0 and not 400 <= status <= 599)
            or not isinstance(code, str)
            or code not in _MESSAGES
            or message != _MESSAGES[code]
        ):
            raise ValueError("invalid native error control")
        return cls(status, code, message)
