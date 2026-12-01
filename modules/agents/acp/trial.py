"""An explicit ACP trial. No registry, login, installation, or persistent Avibe session."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from .client import ACP_AUTH_REQUIRED, DEFAULT_PROTOCOL_VERSION, AcpClient, AcpRpcError, AcpTransportError
from .events import AcpMessageChunkUpdate, parse_session_update
from .permissions import permission_response


TrialError = Literal[
    "command_not_found", "unsupported_protocol", "session_failed", "incomplete_response", "empty_response",
    "reply_too_large", "timed_out", "needs_sign_in", "connection_failed",
]


@dataclass(frozen=True)
class TrialProgress:
    can_resume: bool
    offers_models: bool | None
    sign_in: Literal["unknown"] = "unknown"


@dataclass(frozen=True)
class TrialResult:
    can_converse: bool
    can_resume: bool | None
    offers_models: bool | None
    sign_in: Literal["usable", "needs_sign_in", "unknown"]
    duration_ms: int
    reply: str | None = None
    error: TrialError | None = None
    command_name: str | None = None


def _offers_models(session: dict[str, Any]) -> bool:
    def choices(options: Any) -> bool:
        return isinstance(options, list) and any(
            isinstance(item, dict) and (
                isinstance(item.get("value"), str) and bool(item["value"].strip()) or
                isinstance(item.get("options"), list) and any(
                    isinstance(child, dict) and isinstance(child.get("value"), str) and child["value"].strip()
                    for child in item["options"]
                )
            ) for item in options
        )

    options = session.get("configOptions")
    if isinstance(options, list) and any(
        isinstance(option, dict) and option.get("category") == "model" and option.get("type") == "select"
        and isinstance(option.get("id"), str) and option["id"].strip() and choices(option.get("options"))
        for option in options
    ):
        return True
    models = session.get("models")
    legacy = models.get("availableModels") if isinstance(models, dict) else None
    return isinstance(legacy, list) and any(
        isinstance(row, dict) and isinstance(row.get("modelId"), str) and row["modelId"].strip() for row in legacy
    )


async def try_command(
    argv: Sequence[str], *, cwd: str, env: Mapping[str, str], message: str, timeout: float = 30.0,
    progress: Callable[[TrialProgress], None] | None = None,
) -> TrialResult:
    """Try one caller-supplied message in a fresh process, even for a capability-only card.

    The settings authority supplies a trusted existing cwd and the launch environment.
    A probe is never an automatic effect of reading or saving settings. The peer's
    errors and argv tail can contain secrets, so return only typed evidence.
    """
    start = time.monotonic()
    resume: bool | None = None
    models: bool | None = None
    reply: str | None = None
    error: TrialError | None = None
    missing: str | None = None
    client = AcpClient(argv, cwd=cwd, env=env, request_timeout=timeout)

    async def probe() -> None:
        nonlocal resume, models, reply, error
        await client.start()
        handshake = await client.initialize()
        version = handshake.get("protocolVersion")
        if type(version) is not int or version != DEFAULT_PROTOCOL_VERSION:
            error = "unsupported_protocol"
            return
        resume = client.supports_resume or client.supports_load
        if progress:
            progress(TrialProgress(resume, None))
        session = await client.session_new(cwd)
        sid = session.get("sessionId")
        if not isinstance(sid, str) or not sid.strip():
            error = "session_failed"
            return
        models = _offers_models(session)
        if progress:
            progress(TrialProgress(resume, models))
        chunks: list[str] = []
        size = 0
        active = True

        async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
            return permission_response(method, params, session_id=sid, active=active)

        async def collect(method: str, params: dict[str, Any]) -> None:
            nonlocal size
            if method != "session/update" or params.get("sessionId") != sid:
                return
            update = parse_session_update(params)
            if isinstance(update, AcpMessageChunkUpdate) and update.text:
                size += len(update.text)
                if size <= 65536:
                    chunks.append(update.text)

        def finished() -> None:
            nonlocal active
            active = False

        client.on_notification(collect)
        client.on_server_request(request)
        try:
            result = await client.session_prompt(sid, [{"type": "text", "text": message}], on_response=finished)
        finally:
            finished()
        text = "".join(chunks).strip()
        if result.get("stopReason") != "end_turn":
            error = "incomplete_response"
        elif size > 65536:
            error = "reply_too_large"
        elif not text:
            error = "empty_response"
        else:
            reply = text
        if client.supports_close:
            try:
                await asyncio.wait_for(client.session_close(sid), timeout=1)
            except (asyncio.TimeoutError, AcpTransportError, AcpRpcError):
                pass

    try:
        await asyncio.wait_for(probe(), timeout=timeout)
    except asyncio.TimeoutError:
        if reply is None and error is None:
            error = "timed_out"
    except AcpRpcError as exc:
        error = "needs_sign_in" if exc.code == ACP_AUTH_REQUIRED else "connection_failed"
    except AcpTransportError as exc:
        cause = exc.__cause__
        if isinstance(cause, FileNotFoundError) and (cause.filename == argv[0] or os.name == "nt" and cause.filename is None):
            error, missing = "command_not_found", argv[0]
        elif isinstance(cause, asyncio.TimeoutError):
            error = "timed_out"
        else:
            error = "connection_failed"
    finally:
        await client.close()
    return TrialResult(
        can_converse=reply is not None, can_resume=resume, offers_models=models,
        sign_in="usable" if reply is not None else "needs_sign_in" if error == "needs_sign_in" else "unknown",
        reply=reply, error=error, command_name=missing, duration_ms=int((time.monotonic() - start) * 1000),
    )
