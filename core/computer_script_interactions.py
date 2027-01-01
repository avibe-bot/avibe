"""Controller-owned notifications for Computer Use scripts."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import logging
import secrets
from typing import Any, Callable
from weakref import ReferenceType, ref

from core import async_timeouts
from core.computer_cli import dialog_identity
from core.computer_file_selection import FileSelection
from core.computer_script_handles import AppHandleDescriptor, WindowHandleDescriptor, parse_handle_descriptor
from core.computer_script_sessions import (
    ComputerScriptSessionError,
    ComputerScriptSessionManager,
)
from core.delivery_target import routed_delivery_context
from core.message_output import MessageOutput, plain_untrusted_text
from core.session_turns import ComputerUseAdmission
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
_DIALOG_READBACK_SECONDS = 10
_FILE_READBACK_OBSERVE_SECONDS = 6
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


def _without_element_tokens(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_element_tokens(item) for key, item in value.items() if key != "element_token"}
    if isinstance(value, list):
        return [_without_element_tokens(item) for item in value]
    return value


@dataclass
class _Dialog:
    turn: ReferenceType
    generation: int | None
    identity: tuple[int, int, int | None] | None
    notice_key: tuple[Any, ...]
    notice_deferred: bool = False
    waiting: bool = False


@dataclass
class _DialogReadback:
    target: WindowHandleDescriptor
    generation: int
    observation: dict[str, Any]
    notice_key: tuple[Any, ...]
    expires_at: float


@dataclass
class _FileSelectionReadback:
    target: WindowHandleDescriptor
    generation: int
    expires_at: float
    observation_id: str | None = None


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
        self._readbacks: dict[str, _DialogReadback] = {}
        self._file_readbacks: dict[str, _FileSelectionReadback] = {}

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
        self._readbacks.pop(token, None)
        self._file_readbacks.pop(token, None)
        server = getattr(self._controller, "computer_use_server", None)
        interrupt = getattr(server, "interrupt_file_selection_for_script", None)
        if callable(interrupt):
            interrupt(token)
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
            payload = result.get("structuredContent") or {}
            if payload.get("selectable_file_picker") is not True:
                return
            # The readable observation has no public sheet identity. Resolve it
            # privately if and when the script asks to wait for a person.
            evidence = {"kind": "app_dialog", "selectable_file_picker": True}
        binding = self._script_sessions.admit(token)
        target = parse_handle_descriptor(descriptor)
        if target is None:
            return
        app = target.app if isinstance(target, WindowHandleDescriptor) else target
        if not isinstance(app, AppHandleDescriptor):
            return
        window_id = target.window_id if isinstance(target, WindowHandleDescriptor) else 0
        await self._notice_dialog(
            binding.session_id, binding.turn, server, evidence,
            pid=target.pid or 0, window_id=window_id, app_name=app.name or app.bundle_id,
            ensure_live=lambda: self._script_sessions.admit(token), can_wait=window_id > 0,
            defer_notice=evidence.get("selectable_file_picker") is True,
        )

    async def notice_cli_dialog(
        self, admission: ComputerUseAdmission, server: Any, result: dict[str, Any], arguments: dict[str, Any]
    ) -> None:
        evidence = _dialog_evidence(result)
        if evidence is None or evidence.get("selectable_file_picker") is True:
            return

        def ensure_live() -> None:
            current, _ = self._controller.session_turns.begin_computer_use_request(admission.session_id)
            if (
                current is None
                or current.turn is not admission.turn
                or current.logical_turn_id != admission.logical_turn_id
            ):
                raise ComputerScriptSessionError("script_turn_ended")

        ensure_live()
        pid, window_id = arguments.get("pid"), arguments.get("window_id")
        await self._notice_dialog(
            admission.session_id, admission.turn, server, evidence,
            pid=pid if type(pid) is int else 0,
            window_id=window_id if type(window_id) is int else 0,
            app_name=None, ensure_live=ensure_live, can_wait=False,
        )

    async def _notice_dialog(
        self,
        session: str,
        turn: Any,
        server: Any,
        evidence: dict[str, Any],
        *,
        pid: int,
        window_id: int,
        app_name: str | None,
        ensure_live: Callable[[], Any],
        can_wait: bool,
        defer_notice: bool = False,
    ) -> None:
        identity = dialog_identity(evidence)
        generation = server.dialog_generation(session) if can_wait and (identity or defer_notice) else None
        key = (session, pid, window_id)
        kind = evidence["kind"]
        notice_key = (session, *identity[:2]) if identity else (*key, kind)
        current = self._dialogs.get(key)
        if current is not None and current.waiting:
            return
        if defer_notice:
            if can_wait and notice_key not in self._noticed:
                self._remember(self._dialogs, key, _Dialog(ref(turn), generation, identity, notice_key, notice_deferred=True))
            return
        receipt = self._noticed.get(notice_key)
        if receipt is None:
            receipt = asyncio.get_running_loop().create_future()
            self._remember(self._noticed, notice_key, receipt)
            delivered = False
            try:
                async with async_timeouts.timeout(5):
                    owner = evidence.get("owner")
                    if kind == "app_dialog" and isinstance(owner, str) and owner.strip():
                        app_name = owner
                    app_name = app_name or self._t("computer.dialog.targetApp")
                    subject = plain_untrusted_text(" ".join(app_name.split())[:160])
                    ensure_live()
                    await self._deliver(
                        routed_delivery_context(turn.context),
                        self._t(f"computer.dialog.{kind}", app=subject),
                        event=NOTIFY_EVENT,
                        failure_code="computer_script_notify_failed",
                    )
                delivered = True
            except (asyncio.TimeoutError, TimeoutError) as exc:
                raise ComputerScriptInteractionError("computer_script_notify_failed") from exc
            finally:
                # A failed receipt may follow an uncertain send. Avoid a second
                # notice and never continue a wait the conversation did not see.
                receipt.set_result(delivered)
        if can_wait and await asyncio.shield(receipt):
            ensure_live()
            current = self._dialogs.get(key)
            if current is None or not current.waiting:
                self._remember(self._dialogs, key, _Dialog(ref(turn), generation, identity, notice_key))

    async def select_file(
        self, token: str, server: Any, arguments: dict[str, Any], descriptor: Any,
    ) -> dict[str, Any]:
        binding = self._script_sessions.admit(token)
        self._file_readbacks.pop(token, None)
        pid, window_id = arguments.get("pid"), arguments.get("window_id")
        if type(pid) is int and type(window_id) is int:
            key = (binding.session_id, pid, window_id)
            prior = self._dialogs.get(key)
            if prior is not None and prior.notice_deferred:
                self._dialogs.pop(key)

        def connection_is_live() -> bool:
            try:
                return self._script_sessions.admit(token) is binding
            except ComputerScriptSessionError:
                return False

        operation = FileSelection(binding.session_id, binding.logical_turn_id, connection_is_live, token)
        result = await server.select_file(arguments, operation, handle_descriptor=descriptor)
        if (
            not result.get("isError")
            and result.get("structuredContent", {}).get("status") == "handoff_unverified"
            and operation.generation is not None
            and connection_is_live()
        ):
            target = parse_handle_descriptor(descriptor)
            if isinstance(target, WindowHandleDescriptor):
                self._file_readbacks[token] = _FileSelectionReadback(
                    target, operation.generation,
                    asyncio.get_running_loop().time() + _DIALOG_READBACK_SECONDS,
                )
        return result

    async def file_selection_readback(
        self, token: str, server: Any, arguments: dict[str, Any], descriptor: Any,
    ) -> dict[str, Any]:
        binding = self._script_sessions.admit(token)
        target = parse_handle_descriptor(descriptor)
        fields = {"session", "pid", "window_id"}
        target_arguments = {key: value for key, value in arguments.items() if key in fields}
        if not isinstance(target, WindowHandleDescriptor) or target_arguments != {
            "session": binding.session_id, "pid": target.pid, "window_id": target.window_id,
        }:
            raise ComputerScriptInteractionError("dialog_target_required", status_code=400)
        readback = self._file_readbacks.get(token)
        loop = asyncio.get_running_loop()
        if readback is None or readback.target != target or loop.time() >= readback.expires_at:
            raise ComputerScriptInteractionError("dialog_readback_unavailable")
        if set(arguments) == fields | {"observation_id"}:
            if not readback.observation_id or arguments["observation_id"] != readback.observation_id:
                raise ComputerScriptInteractionError("dialog_readback_unavailable")
            del self._file_readbacks[token]
            if not await server.dialog_generation_is_current(binding.session_id, readback.generation):
                raise ComputerScriptInteractionError("dialog_runtime_changed")
            self._script_sessions.admit(token)
            if loop.time() >= readback.expires_at:
                raise ComputerScriptInteractionError("dialog_readback_unavailable")
            return {"structuredContent": {"status": "confirmed", "effect": "confirmed"}}
        if set(arguments) != fields or readback.observation_id is not None:
            raise ComputerScriptInteractionError("invalid_arguments", status_code=400)
        if token in self._waiting:
            raise ComputerScriptInteractionError("dialog_wait_active")
        self._waiting[token] = asyncio.current_task()
        try:
            async with async_timeouts.timeout(_FILE_READBACK_OBSERVE_SECONDS):
                observation = await self._read_original_window(
                    token, server, target_arguments, descriptor, readback.generation,
                )
                self._script_sessions.admit(token)
                if (
                    self._file_readbacks.get(token) is not readback
                    or server.dialog_generation(binding.session_id) != readback.generation
                ):
                    raise ComputerScriptInteractionError("dialog_runtime_changed")
                readback.observation_id = secrets.token_urlsafe(18)
                readback.expires_at = loop.time() + _DIALOG_READBACK_SECONDS
                return {"structuredContent": {
                    "observation_id": readback.observation_id,
                    "observation": _without_element_tokens(observation["structuredContent"]),
                }}
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise ComputerScriptInteractionError("dialog_readback_unavailable") from exc
        except asyncio.CancelledError:
            self._script_sessions.admit(token)
            raise
        finally:
            self._waiting.pop(token, None)

    async def wait_for_dialog(
        self, token: str, server: Any, arguments: dict[str, Any], descriptor: Any
    ) -> dict[str, Any]:
        binding = self._script_sessions.admit(token)
        target = parse_handle_descriptor(descriptor)
        target_arguments = {key: value for key, value in arguments.items() if key != "outcome"}
        if not isinstance(target, WindowHandleDescriptor) or target_arguments != {
            "session": binding.session_id,
            "pid": target.pid,
            "window_id": target.window_id,
        }:
            raise ComputerScriptInteractionError("dialog_target_required", status_code=400)
        if "outcome" in arguments:
            return await self._finish_dialog_readback(token, server, target, target_arguments, arguments["outcome"])
        if (pending := self._readbacks.get(token)) is not None:
            if asyncio.get_running_loop().time() >= pending.expires_at:
                del self._readbacks[token]
            else:
                raise ComputerScriptInteractionError("dialog_wait_active")
        if token in self._waiting:
            raise ComputerScriptInteractionError("dialog_wait_active")
        key = (binding.session_id, target.pid, target.window_id)
        dialog = self._dialogs.get(key)
        if (
            dialog is None
            or dialog.turn() is not binding.turn
            or dialog.generation is None
        ):
            raise ComputerScriptInteractionError("dialog_probe_unavailable")
        if dialog.notice_deferred:
            observation = await server.call_tool(
                "get_window_state", {**target_arguments, "include_screenshot": False}, handle_descriptor=descriptor,
                dialog_generation=dialog.generation, picker_dialog_only=True,
            )
            evidence = _dialog_evidence(observation)
            if observation.get("isError") or evidence is None:
                code = observation.get("structuredContent", {}).get("code", "dialog_probe_unavailable")
                raise ComputerScriptInteractionError(code)
            current = self._dialogs.get(key)
            if current is None or current.turn() is not binding.turn or current.generation != dialog.generation:
                raise ComputerScriptInteractionError("dialog_probe_unavailable")
            await self._notice_dialog(
                binding.session_id, binding.turn, server, evidence,
                pid=target.pid, window_id=target.window_id, app_name=target.app.name or target.app.bundle_id,
                ensure_live=lambda: self._script_sessions.admit(token), can_wait=True,
            )
            dialog = self._dialogs.get(key)
            if dialog is None or dialog.notice_deferred:
                raise ComputerScriptInteractionError("computer_script_notify_failed")
        if dialog.identity is None or dialog.identity[2] is None or dialog.generation is None:
            raise ComputerScriptInteractionError("dialog_probe_unavailable")
        if dialog.waiting or token in self._waiting:
            raise ComputerScriptInteractionError("dialog_wait_active")
        # A later wait needs newly observed evidence. This wait keeps the original
        # blocker even if a different prompt appears on this window.
        dialog.waiting = True
        self._waiting[token] = asyncio.current_task()
        try:
            async with async_timeouts.timeout(_DIALOG_WAIT_SECONDS):
                observation = await self._poll_dialog(token, server, arguments, descriptor, dialog)
                self._script_sessions.admit(token)
                if server.dialog_generation(binding.session_id) != dialog.generation:
                    raise ComputerScriptInteractionError("dialog_runtime_changed")
            self._readbacks[token] = _DialogReadback(
                target, dialog.generation, observation, dialog.notice_key,
                asyncio.get_running_loop().time() + _DIALOG_READBACK_SECONDS,
            )
            return {"structuredContent": _without_element_tokens(observation["structuredContent"])}
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise ComputerScriptInteractionError("dialog_wait_timeout") from exc
        except asyncio.CancelledError:
            self._script_sessions.admit(token)
            raise
        finally:
            if self._dialogs.get(key) is dialog:
                self._dialogs.pop(key)
            self._waiting.pop(token, None)

    async def _finish_dialog_readback(
        self, token: str, server: Any, target: WindowHandleDescriptor, arguments: dict[str, Any], outcome: Any
    ) -> dict[str, Any]:
        binding = self._script_sessions.admit(token)
        readback = self._readbacks.get(token)
        if readback is None or readback.target != target:
            raise ComputerScriptInteractionError("dialog_readback_unavailable")
        if outcome not in ("ready", "denied", "unknown"):
            raise ComputerScriptInteractionError("invalid_arguments", status_code=400)
        del self._readbacks[token]
        if outcome != "ready" or asyncio.get_running_loop().time() >= readback.expires_at:
            raise ComputerScriptInteractionError(
                "dialog_readback_denied" if outcome == "denied" else "dialog_readback_unavailable",
            )
        self._waiting[token] = asyncio.current_task()
        try:
            async with async_timeouts.timeout_at(readback.expires_at):
                if not await server.admit_dialog_observation(
                    arguments, readback.observation, readback.generation,
                    lambda: self._script_sessions.admit(token),
                ):
                    raise ComputerScriptInteractionError("dialog_runtime_changed")
                await self._deliver(
                    routed_delivery_context(binding.turn.context), self._t("computer.dialog.cleared"),
                    event=NOTIFY_EVENT, failure_code="computer_script_notify_failed",
                )
                self._script_sessions.admit(token)
                if server.dialog_generation(binding.session_id) != readback.generation:
                    raise ComputerScriptInteractionError("dialog_runtime_changed")
            self._noticed.pop(readback.notice_key, None)
            return readback.observation
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise ComputerScriptInteractionError("dialog_readback_unavailable") from exc
        except asyncio.CancelledError:
            self._script_sessions.admit(token)
            raise
        finally:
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

        return await self._read_original_window(token, server, arguments, descriptor, dialog.generation)

    async def _read_original_window(
        self, token: str, server: Any, arguments: dict[str, Any], descriptor: Any, generation: int,
    ) -> dict[str, Any]:
        self._script_sessions.admit(token)
        observation = await server.call_tool(
            "get_window_state", {**arguments, "include_screenshot": False},
            handle_descriptor=descriptor, dialog_generation=generation,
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
    ) -> str:
        """Send one notify and return its id; a missing id means not delivered."""

        try:
            message_id = await self._controller.emit_agent_message(
                context,
                "notify",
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
