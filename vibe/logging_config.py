from __future__ import annotations

import logging
import re
from pathlib import Path


_APPLICATION_LOG_PREFIX = "%(asctime)s - %(name)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(funcName)s()"
APPLICATION_LOG_FORMAT = _APPLICATION_LOG_PREFIX + " - %(message)s"
APPLICATION_LOG_MAX_BYTES = 20 * 1024 * 1024
APPLICATION_LOG_BACKUP_COUNT = 5


def login_error_summary(exc: Exception) -> str:
    """Keep the failure kind and HTTP status, never a pasted code or provider response."""
    kind = type(exc).__name__
    for source in (exc, getattr(exc, "response", None)):
        for field in ("status", "status_code"):
            status = getattr(source, field, None)
            if isinstance(status, int) and 100 <= status <= 599:
                return f"{kind} HTTP {int(status)}"
    # WeChat and OpenCode also report HTTP failures as plain RuntimeErrors.
    if type(exc) is RuntimeError and exc.args and isinstance(exc.args[0], str):
        match = re.match(
            r"(?:Failed to (?:fetch QR code|poll QR status): HTTP |OpenCode V2 [^\n]+? failed: HTTP "
            r"|OpenCode (?:authorize|callback) failed for [^:\n]+: )([1-5][0-9]{2})\b", exc.args[0],
        )
        if match:
            return f"{kind} HTTP {match[1]}"
    return kind


class _WebSocketWireLogs(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        from core.surface_v1 import IPC_PREFIX, PUBLIC_PREFIX

        # Uvicorn passes its logger to websockets, bypassing the library level below.
        if record.levelno <= logging.DEBUG and "/websockets/" in record.pathname.replace("\\", "/"):
            if str(record.msg).startswith(("< ", "> ", "! invalid ")):
                return False
        if (record.levelno == logging.INFO and ' - "WebSocket %s"' in str(record.msg)
                and isinstance(record.args, tuple) and len(record.args) >= 2):
            # Uvicorn includes the caller's query in the accepted/denied path.
            return not str(record.args[1]).startswith((PUBLIC_PREFIX + "/", IPC_PREFIX + "/"))
        return True


_websocket_wire_logs = _WebSocketWireLogs()


def configure_library_logging() -> None:
    """HTTP request lines and WebSocket handshakes/frames can contain credentials and bodies."""
    for name in ("httpx", "httpx2", "httpcore", "httpcore2", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").addFilter(_websocket_wire_logs)


class RedactingFormatter(logging.Formatter):
    """Redact the final rendered record, including cached/chained exceptions.

    Keep this at the output boundary: logger filters do not see child records,
    and filtering only msg/args misses exception text prepared by QueueHandler.
    Payload-producing call sites must still omit bodies and command previews;
    pattern matching cannot recognize arbitrary secrets in unstructured text.
    """

    def format(self, record: logging.LogRecord) -> str:
        from core.agent_core.ai.errors import redact_provider_text

        rendered = super().format(record)
        if self._fmt == APPLICATION_LOG_FORMAT:
            # A location like auth.py:80 looks like a credential assignment.
            # Keep the separator so a JSON message still follows the free-text path.
            prefix = _APPLICATION_LOG_PREFIX % record.__dict__
            if rendered.startswith(prefix):
                return prefix + redact_provider_text(rendered[len(prefix):])
        return redact_provider_text(rendered)


def application_log_paths(current_path: Path) -> list[Path]:
    """Return application log generations from oldest to current."""

    return [
        *(current_path.with_name(f"{current_path.name}.{index}") for index in range(APPLICATION_LOG_BACKUP_COUNT, 0, -1)),
        current_path,
    ]
