"""Controller-owned notifications for Computer Use scripts."""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from dataclasses import dataclass
from io import BytesIO
import logging
from pathlib import Path
import tempfile
from typing import Any
from weakref import ReferenceType, ref

from core.computer_cli import DIALOG_CROP_PREFIX, MAX_DIALOG_CROP_ENCODED_BYTES, dialog_identity
from core.computer_script_handles import WindowHandleDescriptor, parse_handle_descriptor
from core.computer_script_sessions import (
    ComputerScriptSessionError,
    ComputerScriptSessionManager,
)
from core.delivery_target import routed_delivery_context
from core.message_output import MessageOutput, plain_untrusted_text
from modules.im import MessageContext
from vibe.i18n import t

logger = logging.getLogger(__name__)

MAX_MESSAGE_BYTES = 64 * 1024
# A request carries the message JSON-escaped (a control character becomes a
# six-byte ``\uXXXX`` escape) plus the connection token and keys, so the transport cap
# leaves room for the worst-case envelope around a message the limit admits.
MAX_INTERACTION_REQUEST_BYTES = 6 * MAX_MESSAGE_BYTES + 4 * 1024
# ``notify`` row event naming a script's own words to the owner. The message-type
# catalog lists it under ``agentRenderWhenEvents``, so the Web draws it as the
# Agent's message instead of a runtime status pill; IM delivery reads no metadata.
NOTIFY_EVENT = "computer_script_notify"
_DIALOG_WAIT_SECONDS = 90
_DIALOG_PROBE_SECONDS = 1
_DIALOG_KINDS = frozenset({"app_dialog", "system_privacy", "credential", "unknown"})
_sleep_before_probe = asyncio.sleep


def _dialog_evidence(result: dict[str, Any]) -> dict[str, Any] | None:
    content = result.get("structuredContent")
    if not isinstance(content, dict):
        return None
    if result.get("isError"):
        content = content.get("params")
        if not isinstance(content, dict):
            return None
    evidence = content.get("blocked_by_dialog")
    if (
        isinstance(evidence, dict)
        and isinstance(evidence.get("kind"), str)
        and evidence["kind"] in _DIALOG_KINDS
        and evidence.get("next_action") == "human_action_required"
    ):
        return evidence
    return None


def _materialize_dialog_crop(value: Any) -> Path | None:
    """Save only a bounded driver crop, without retaining its embedded metadata."""

    from PIL import Image
    from vibe.computer_script_runner import _prune_retained_artifact_runs

    if (
        not isinstance(value, str)
        or not value.startswith(DIALOG_CROP_PREFIX)
        or len(value) > MAX_DIALOG_CROP_ENCODED_BYTES
    ):
        return None
    try:
        with Image.open(BytesIO(base64.b64decode(value[len(DIALOG_CROP_PREFIX):], validate=True))) as image:
            if image.format != "PNG" or max(image.size) > 1024 or image.n_frames != 1:
                return None
            output = BytesIO()
            crop = Image.new("RGB", image.size)
            crop.paste(image)
            crop.save(output, format="PNG")
        directory = Path(tempfile.mkdtemp(prefix="avibe-computer-dialog-")).resolve()
        path = directory / "dialog.png"
        path.write_bytes(output.getvalue())
        _prune_retained_artifact_runs(directory.parent, prefix="avibe-computer-dialog-")
        return path
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


@dataclass
class _Dialog:
    turn: ReferenceType
    generation: int | None
    identity: tuple[int, int, int | None] | None
    notice_key: tuple[Any, ...]
    waiting: bool = False


class ComputerScriptInteractionError(RuntimeError):
    """A script-facing notification interaction failed."""

    def __init__(
        self,
        code: str,
        *,
        status_code: int = 409,
        params: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        self.params = dict(params or {})
        super().__init__(code)


class ComputerScriptInteractionManager:
    """Own script notifications on the launching Turn's surface."""

    def __init__(
        self,
        controller: Any,
        script_sessions: ComputerScriptSessionManager,
    ) -> None:
        self._controller = controller
        self._script_sessions = script_sessions
        self._dialogs: OrderedDict[tuple[str, int, int], _Dialog] = OrderedDict()
        self._noticed: OrderedDict[tuple[Any, ...], asyncio.Future[bool]] = OrderedDict()
        self._waiting: dict[str, asyncio.Task[Any]] = {}

    async def notify(self, token: str, message: str) -> dict[str, Any]:
        binding = self._admit_message(token, message)
        context = routed_delivery_context(binding.turn.context)
        message_id = await self._deliver(
            context,
            message,
            event=NOTIFY_EVENT,
            failure_code="computer_script_notify_failed",
        )
        return {
            "status": "confirmed",
            "effect": "confirmed",
            "route": "message_dispatcher",
            "delivery": {
                "mode": "foreground",
                "delivered_count": 1,
            },
            "message_id": message_id,
        }

    def on_token_invalidated(self, token: str, code: str) -> None:
        if (task := self._waiting.get(token)) is not None:
            task.cancel(code)

    async def notice_dialog(
        self,
        token: str,
        server: Any,
        result: dict[str, Any],
        descriptor: Any,
    ) -> None:
        evidence = _dialog_evidence(result)
        if evidence is None:
            return
        binding = self._script_sessions.admit(token)
        target = parse_handle_descriptor(descriptor)
        if target is None:
            return
        identity = dialog_identity(evidence)
        generation = server.dialog_generation(binding.session_id) if identity else None
        window_id = target.window_id if isinstance(target, WindowHandleDescriptor) else 0
        key = (binding.session_id, target.pid, window_id)
        kind = evidence["kind"]
        notice_key = (binding.session_id, *identity[:2]) if identity else (*key, kind)
        current = self._dialogs.get(key)
        if current is not None and current.waiting:
            return
        receipt = self._noticed.get(notice_key)
        if receipt is None:
            receipt = asyncio.get_running_loop().create_future()
            self._remember(self._noticed, notice_key, receipt)
            delivered = False
            try:
                async with asyncio.timeout(5):
                    await self._send_dialog_notice(token, binding.turn.context, target, evidence)
                delivered = True
            except TimeoutError as exc:
                raise ComputerScriptInteractionError("computer_script_notify_failed") from exc
            finally:
                # A failed receipt may follow an uncertain send. Avoid a second
                # notice and never continue a wait the owner did not see.
                receipt.set_result(delivered)
        if window_id > 0 and await asyncio.shield(receipt):
            self._script_sessions.admit(token)
            self._remember(self._dialogs, key, _Dialog(ref(binding.turn), generation, identity, notice_key))

    async def _send_dialog_notice(self, token: str, context: MessageContext, target: Any, evidence: dict) -> None:
        kind = evidence["kind"]
        app = target.app if isinstance(target, WindowHandleDescriptor) else target
        name = getattr(app, "name", None) or getattr(app, "bundle_id", None)
        owner = evidence.get("owner")
        if kind == "app_dialog" and isinstance(owner, str) and owner.strip():
            name = owner
        subject = plain_untrusted_text(" ".join((name or "Mac").split())[:160])
        message = self._t(f"computer.dialog.{kind}", app=subject)
        crop = None
        if kind == "app_dialog" and evidence.get("screenshot"):
            crop = await asyncio.to_thread(_materialize_dialog_crop, evidence["screenshot"])
        self._script_sessions.admit(token)
        await self._deliver(
            routed_delivery_context(context),
            message,
            event=NOTIFY_EVENT,
            failure_code="computer_script_notify_failed",
            crop=crop,
        )

    async def wait_for_dialog(
        self, token: str, server: Any, arguments: dict[str, Any], descriptor: Any
    ) -> dict[str, Any]:
        binding = self._script_sessions.admit(token)
        target = parse_handle_descriptor(descriptor)
        if not isinstance(target, WindowHandleDescriptor) or arguments != {
            "session": binding.session_id,
            "pid": target.pid,
            "window_id": target.window_id,
        }:
            raise ComputerScriptInteractionError("dialog_target_required", status_code=400)
        key = (binding.session_id, target.pid, target.window_id)
        dialog = self._dialogs.get(key)
        if (
            dialog is None
            or dialog.turn() is not binding.turn
            or dialog.identity is None
            or dialog.identity[2] is None
            or dialog.generation is None
        ):
            raise ComputerScriptInteractionError("dialog_probe_unavailable")
        if dialog.waiting or token in self._waiting:
            raise ComputerScriptInteractionError("dialog_wait_active")
        # A later wait needs newly observed evidence. This wait keeps the original
        # blocker even if a different prompt appears on this window.
        dialog.waiting = True
        self._waiting[token] = asyncio.current_task()
        context = routed_delivery_context(binding.turn.context)
        try:
            async with asyncio.timeout(_DIALOG_WAIT_SECONDS):
                observation = await self._poll_dialog(token, server, arguments, descriptor, dialog)
                self._script_sessions.admit(token)
                await self._deliver(
                    context, self._t("computer.dialog.cleared"),
                    event=NOTIFY_EVENT, failure_code="computer_script_notify_failed",
                )
                self._script_sessions.admit(token)
                if server.dialog_generation(binding.session_id) != dialog.generation:
                    raise ComputerScriptInteractionError("dialog_runtime_changed")
            self._noticed.pop(dialog.notice_key, None)
            return observation
        except TimeoutError as exc:
            raise ComputerScriptInteractionError("dialog_wait_timeout") from exc
        except asyncio.CancelledError:
            self._script_sessions.admit(token)
            raise
        finally:
            if self._dialogs.get(key) is dialog:
                self._dialogs.pop(key)
            self._waiting.pop(token, None)

    async def _poll_dialog(
        self, token: str, server: Any, arguments: dict[str, Any], descriptor: Any, dialog: _Dialog
    ) -> dict[str, Any]:
        pid, window_id, space_id = dialog.identity
        probe = {
            **arguments,
            "include_screenshot": False,
            "dialog_probe": {"pid": pid, "window_id": window_id, "space_id": space_id},
        }
        consistent = 0
        while consistent < 2:
            await _sleep_before_probe(_DIALOG_PROBE_SECONDS)
            self._script_sessions.admit(token)
            result = await server.call_tool(
                "get_window_state", probe, handle_descriptor=descriptor,
                dialog_generation=dialog.generation,
            )
            if result.get("isError"):
                raise ComputerScriptInteractionError(
                    result["structuredContent"].get("code", "dialog_probe_unavailable")
                )
            check = result.get("structuredContent", {}).get("dialog_check")
            if check not in ("clear", "blocked", "inconclusive"):
                raise ComputerScriptInteractionError("dialog_probe_unavailable")
            consistent = consistent + 1 if check == "clear" else 0

        self._script_sessions.admit(token)
        observation = await server.call_tool(
            "get_window_state", {**arguments, "include_screenshot": False},
            handle_descriptor=descriptor, dialog_generation=dialog.generation,
        )
        content = observation.get("structuredContent") or {}
        if (
            observation.get("isError")
            or _dialog_evidence(observation) is not None
            or content.get("observation_only")
            or content.get("pid") != arguments["pid"]
            or content.get("window_id") != arguments["window_id"]
            or not isinstance(content.get("elements"), list)
            or not content["elements"]
        ):
            raise ComputerScriptInteractionError("dialog_readback_unavailable")
        return observation

    def _t(self, key: str, **kwargs: Any) -> str:
        language = getattr(getattr(self._controller, "config", None), "language", "en")
        return t(key, language, **kwargs)

    @staticmethod
    def _remember(records: OrderedDict, key: tuple, value: Any) -> None:
        records[key] = value
        records.move_to_end(key)
        if len(records) > 256:
            records.popitem(last=False)

    def _admit_message(self, token: str, message: str) -> Any:
        if not isinstance(message, str) or not message.strip():
            raise ComputerScriptInteractionError(
                "invalid_computer_script_message",
                status_code=400,
            )
        if len(message.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise ComputerScriptInteractionError(
                "computer_script_message_too_large",
                status_code=413,
                params={"limit_bytes": MAX_MESSAGE_BYTES},
            )
        try:
            return self._script_sessions.admit(token)
        except ComputerScriptSessionError:
            raise

    async def _deliver(
        self,
        context: MessageContext,
        message: str,
        *,
        event: str,
        failure_code: str,
        crop: Path | None = None,
    ) -> str:
        """Send one notify and return its id; a missing id means not delivered."""

        try:
            if crop is not None:
                message += f"\n\n![{self._t('computer.dialog.crop')}]({crop.as_uri()})"
            message_id = await self._controller.emit_agent_message(
                context,
                "output" if crop is not None else "notify",
                message,
                output=MessageOutput(metadata={"event": event}),
            )
        except Exception as exc:
            logger.exception("Computer script message delivery failed")
            raise ComputerScriptInteractionError(
                failure_code,
                status_code=503,
            ) from exc
        if message_id is None:
            # The dispatcher reports a failed IM send by returning no id.
            raise ComputerScriptInteractionError(failure_code, status_code=503)
        return message_id
