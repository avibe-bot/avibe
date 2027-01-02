"""CLI contract and rendering helpers for Controller-owned Computer Use."""

from __future__ import annotations

import base64
import binascii
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Mapping


COMPUTER_SHARED_TOOLS: dict[tuple[str, ...], str] = {
    ("observe", "apps"): "list_apps",
    ("observe", "windows"): "list_windows",
    ("observe", "window"): "get_window_state",
    ("observe", "desktop"): "get_avibe_desktop_state",
    ("desktop-input",): "avibe_desktop_input",
    ("zoom",): "zoom",
    ("activate",): "bring_to_front",
    ("click",): "click",
    ("type",): "type_text",
    ("key",): "press_key",
    ("hotkey",): "hotkey",
    ("scroll",): "scroll",
    ("drag",): "drag",
    ("set-value",): "set_value",
    ("select-file",): "select_file",
    ("clipboard", "read"): "clipboard_read",
    ("clipboard", "write"): "clipboard_write",
    ("launch",): "launch_app",
    ("force-quit",): "kill_app",
}

# CLI-only operations have an explicit public argument surface. The controller
# supplies session identity; metadata and legacy cursor aliases are not settings.
_SESSION_COMMANDS = {
    ("observe", "session"): ("get_session_state", ()),
    ("cursor", "theme"): ("set_agent_cursor_theme", ("theme_id", "reduced_motion")),
}
COMPUTER_CLI_TOOLS = {
    **COMPUTER_SHARED_TOOLS,
    **{path: name for path, (name, _) in _SESSION_COMMANDS.items()},
}
_SESSION_CLI_FIELDS = dict(_SESSION_COMMANDS.values())
FILE_SELECTION_SETTLEMENT_QUERY = "avibe:file-picker-settlement:v1"


def session_cli_arguments_allowed(tool: str, arguments: Mapping[str, Any]) -> bool:
    """Whether every caller-supplied field is a public setting of this tool.

    Both callers run this before admission, when no session identity exists,
    and the server runs it again on the bound request, where the Controller
    has already attached the trusted ``session``. That key is identity, not a
    setting, so it is never counted against the public field list.
    """

    if tool == "get_window_state" and arguments.get("query") == FILE_SELECTION_SETTLEMENT_QUERY:
        return False
    if tool == "select_file":
        return (
            set(arguments) - {"session"} == {"pid", "window_id", "path"}
            and type(arguments["pid"]) is int and 0 < arguments["pid"] < 2**31
            and type(arguments["window_id"]) is int and 0 < arguments["window_id"] < 2**32
            and isinstance(arguments["path"], str)
        )
    fields = _SESSION_CLI_FIELDS.get(tool)
    if fields is None:
        return True
    return all(key in fields for key in arguments if key != "session")


OBSERVATION_TOOLS = frozenset(
    {
        "list_apps",
        "list_windows",
        "get_window_state",
        "zoom",
        "get_avibe_desktop_state",
    }
)
SCREENSHOT_TOOLS = frozenset({"get_window_state", "zoom", "get_avibe_desktop_state", "avibe_desktop_input"})


# Upper bound on how long one ``vibe computer js`` call can stay admitted: the
# Controller leases its exact-Turn connection for this long, and every path
# (queue cap, per-call timeout, cancel grace, kernel start) settles inside it.
# The CLI waits at least this long so it never gives up before the Controller.
COMPUTER_JS_CONNECTION_LEASE_SECONDS = 3600.0
COMPUTER_JS_CLIENT_MARGIN_SECONDS = 60.0
DIALOG_WAIT_TOOL = "wait_for_dialog"
FILE_SELECTION_READBACK_TOOL = "select_file_readback"


def dialog_identity(evidence: Mapping[str, Any]) -> tuple[int, int, int | None] | None:
    """Validate correlation fields without treating them as action authority."""

    identity = evidence.get("identity")
    if not isinstance(identity, dict):
        return None
    pid, window_id, space_id = (identity.get(key) for key in ("pid", "window_id", "space_id"))
    if not all(
        type(value) is int and 0 < value <= maximum
        for value, maximum in ((pid, 2**31 - 1), (window_id, 2**32 - 1))
    ):
        return None
    if type(space_id) is not int or not 0 < space_id < 2**64:
        return pid, window_id, None
    return pid, window_id, space_id


class ComputerCliError(ValueError):
    """The CLI request cannot be translated into a driver call."""

    def __init__(self, key: str, **params: Any) -> None:
        self.key = key
        self.params = params
        super().__init__(key)


def parse_arguments_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    from_file = raw.startswith("@")
    source = raw
    if from_file:
        try:
            source = Path(raw[1:]).read_text(encoding="utf-8")
        except OSError as exc:
            raise ComputerCliError(
                "computer.cli.error.cannotReadArgsJson",
                error=str(exc),
            ) from exc
    try:
        payload = json.loads(source)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        key = (
            "computer.cli.error.argsJsonObjectWindows"
            if sys.platform == "win32" and not from_file
            else "computer.cli.error.argsJsonObject"
        )
        raise ComputerCliError(key) from exc
    if not isinstance(payload, dict):
        raise ComputerCliError("computer.cli.error.argsJsonObject")
    return dict(payload)


def parse_argument_overrides(values: list[str] | None) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    for raw in values or []:
        name, separator, value = raw.partition("=")
        if not separator or not name.strip():
            raise ComputerCliError("computer.cli.error.argNameValue")
        name = name.strip()
        try:
            parsed: Any = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = value
        overrides[name] = parsed
    return overrides


def build_driver_arguments(
    args_json: str | None,
    overrides: list[str] | None,
) -> dict[str, Any]:
    arguments = parse_arguments_json(args_json)
    for key, value in parse_argument_overrides(overrides).items():
        arguments[key] = value
    if "session" in arguments:
        raise ComputerCliError("computer.cli.error.sessionArgumentForbidden")
    return arguments


def prepare_arguments_for_output(
    tool: str,
    arguments: dict[str, Any],
    output_path: str | None,
) -> dict[str, Any]:
    if not output_path:
        return arguments
    if tool not in SCREENSHOT_TOOLS:
        return arguments
    if tool in {"zoom", "get_avibe_desktop_state", "avibe_desktop_input"}:
        return arguments
    if "screenshot_out_file" in arguments:
        raise ComputerCliError("computer.cli.error.outputArgumentConflict")
    prepared = dict(arguments)
    prepared["screenshot_out_file"] = str(Path(output_path).expanduser().resolve())
    return prepared


def tool_for_command(path: tuple[str, ...]) -> str:
    try:
        return COMPUTER_CLI_TOOLS[path]
    except KeyError as exc:
        raise ComputerCliError(
            "computer.cli.error.unsupportedCommand",
            command=" ".join(path),
        ) from exc


def _structured_payloads(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return [structured]

    payloads: list[dict[str, Any]] = []
    content = result.get("content")
    if not isinstance(content, list):
        return payloads
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        text = item.get("text")
        if not isinstance(text, str):
            continue
        if text.startswith("Structured content:\n"):
            text = text.split("\n", 1)[1]
        try:
            payload = json.loads(text)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            payloads.append(payload)
    return payloads


def _error_payload(result: Mapping[str, Any]) -> dict[str, Any]:
    for payload in _structured_payloads(result):
        if "code" in payload:
            return payload
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                return {"code": "computer_use_error", "params": {}}
    return {"code": "computer_use_error", "params": {}}


_COMPUTER_ERROR_I18N_KEYS = {
    "active_turn_required": "computer.cli.error.activeTurnRequired",
    "ambiguous": "computer.cli.error.scriptAmbiguous",
    "application_not_found": "computer.cli.error.scriptTargetNotFound",
    "app_dialog_unresolved": "computer.cli.error.appDialogUnresolved",
    "dock_unsupported": "computer.cli.error.dockUnsupported",
    "system_menu_unsupported": "computer.cli.error.systemMenuUnsupported",
    "menu_source_unproven": "computer.cli.error.menuSourceUnproven",
    "menu_context_changed": "computer.cli.error.menuContextChanged",
    "computer_script_request_failed": "computer.cli.error.scriptControllerRejected",
    "computer_script_request_too_large": "computer.cli.error.scriptRequestTooLarge",
    "computer_script_message_too_large": "computer.cli.error.scriptMessageTooLarge",
    "computer_script_notify_failed": "computer.cli.error.scriptNotifyFailed",
    "invalid_computer_script_message": "computer.cli.error.scriptInvalidMessage",
    "computer_script_descriptor_required": "computer.cli.error.scriptInvalidDescriptor",
    "computer_script_protocol_error": "computer.cli.error.scriptRuntimeInvalid",
    "computer_use_unavailable": "computer.cli.error.computerUseUnavailable",
    "computer_use_error": "computer.cli.error.genericDriverError",
    "controller_timeout": "computer.cli.error.scriptOperationTimedOut",
    "controller_unavailable": "computer.cli.error.scriptControllerUnavailable",
    "file_selection_unavailable": "computer.cli.error.fileSelectionUnavailable",
    "file_picker_unavailable": "computer.cli.error.filePickerUnavailable",
    "file_policy_unavailable": "computer.cli.error.filePolicyUnavailable",
    "file_path_denied": "computer.cli.error.filePathDenied",
    "file_path_permission_denied": "computer.cli.error.filePathPermissionDenied",
    "file_selection_admission_busy": "computer.cli.error.fileSelectionAdmissionBusy",
    "file_selection_admission_timeout": "computer.cli.error.fileSelectionAdmissionTimeout",
    "file_selection_interrupted": "computer.cli.error.fileSelectionInterrupted",
    "file_selection_audit_unavailable": "computer.cli.error.fileSelectionAuditUnavailable",
    "file_selection_outcome_unknown": "computer.cli.error.fileSelectionOutcomeUnknown",
    "file_selection_settlement_pending": "computer.cli.error.fileSelectionSettlementPending",
    "select_file_busy": "computer.cli.error.fileSelectionBusy",
    "select_file_worker_failed": "computer.cli.error.fileSelectionOutcomeUnknown",
    "select_file_lease_invalid": "computer.cli.error.fileSelectionInterrupted",
    "select_file_lease_used": "computer.cli.error.fileSelectionOutcomeUnknown",
    "select_file_path_refused": "computer.cli.error.fileSelectionPathChanged",
    "select_file_permissions_required": "computer.cli.error.fileSelectionPermissionsRequired",
    "select_file_keyboard_layout_unsupported": "computer.cli.error.fileSelectionKeyboardLayout",
    "select_file_picker_unverified": "computer.cli.error.filePickerUnavailable",
    "select_file_picker_changed": "computer.cli.error.fileSelectionPickerChanged",
    "select_file_not_committed": "computer.cli.error.fileSelectionNotCommitted",
    "select_file_cleanup_unverified": "computer.cli.error.fileSelectionCleanupUnknown",
    "select_file_commit_unknown": "computer.cli.error.fileSelectionOutcomeUnknown",
    "desktop_audit_unavailable": "computer.cli.error.desktopAuditUnavailable",
    # Keep the released wire alias aligned with the JavaScript SDK.
    "desktop_busy": "computer.cli.error.targetBusy",
    "desktop_drag_unsupported": "computer.cli.error.desktopDragUnsupported",
    "desktop_input_failed": "computer.cli.error.desktopInputFailed",
    "desktop_mode_disabled": "computer.cli.error.desktopModeDisabled",
    "desktop_target_changed": "computer.cli.error.desktopTargetChanged",
    "desktop_target_unverified": "computer.cli.error.desktopTargetUnverified",
    "desktop_unavailable": "computer.cli.error.desktopUnavailable",
    "desktop_scene_unavailable": "computer.cli.error.desktopSceneUnavailable",
    "protected_window": "computer.cli.error.protectedWindow",
    "unverified_window": "computer.cli.error.unverifiedWindow",
    "administrator_runtime_refused": "computer.cli.error.administratorRuntimeRefused",
    "dialog_probe_unavailable": "computer.dialog.probeUnavailable",
    "dialog_readback_denied": "computer.dialog.readbackDenied",
    "dialog_readback_unavailable": "computer.dialog.readbackUnavailable",
    "dialog_runtime_changed": "computer.dialog.runtimeChanged",
    "dialog_wait_timeout": "computer.dialog.waitTimeout",
    "element_not_actionable": "computer.cli.error.scriptElementNotActionable",
    "element_not_found": "computer.cli.error.scriptTargetNotFound",
    "invalid_arguments": "computer.cli.error.invalidDriverArguments",
    "invalid_computer_use_request": "computer.cli.error.requestRejected",
    "invalid_computer_script_interaction": "computer.cli.error.requestRejected",
    "invalid_computer_use_response": "computer.cli.error.scriptInvalidControllerResponse",
    "invalid_computer_script_descriptor": "computer.cli.error.scriptInvalidDescriptor",
    "invalid_selector": "computer.cli.error.scriptInvalidSelector",
    "invalid_timeout": "computer.cli.error.scriptInvalidTimeout",
    "invalid_computer_js_code": "computer.cli.error.jsCodeInvalid",
    "invalid_computer_js_request": "computer.cli.error.requestRejected",
    "computer_js_code_too_large": "computer.cli.error.jsCodeTooLarge",
    "js_call_inactive": "computer.cli.error.jsCallInactive",
    "js_kernel_error": "computer.cli.error.jsKernelError",
    "js_kernel_busy": "computer.cli.error.jsKernelBusy",
    "js_kernel_reset": "computer.cli.error.jsKernelReset",
    "js_kernel_unavailable": "computer.cli.error.jsKernelUnavailable",
    "js_timeout": "computer.cli.error.jsTimeout",
    "not_found": "computer.cli.error.scriptTargetNotFound",
    "observe_first": "computer.cli.error.observeFirst",
    "platform_unsupported": "computer.cli.error.platformUnsupported",
    "script_connection_invalid": "computer.cli.error.scriptConnectionInvalid",
    "script_timeout": "computer.cli.error.scriptDeadlineExpired",
    "script_turn_ended": "computer.cli.error.scriptTurnEnded",
    "session_archived": "computer.cli.error.sessionArchived",
    "session_argument_forbidden": "computer.cli.error.sessionArgumentForbidden",
    "session_required": "computer.cli.error.missingCallerSession",
    "session_unavailable": "computer.cli.error.sessionUnavailable",
    "snapshot_not_found": "computer.cli.error.scriptTargetNotFound",
    "stale_app_handle": "computer.cli.error.scriptStaleAppHandle",
    "stale_window_handle": "computer.cli.error.scriptStaleWindowHandle",
    "timeout": "computer.cli.error.scriptOperationTimedOut",
    "target_busy": "computer.cli.error.targetBusy",
    "desktop_older_than_service": "computer.cli.error.desktopOlderThanService",
    "unknown_tool": "computer.cli.error.unknownTool",
    "upstream_error": "computer.cli.error.upstreamError",
    "upstream_protocol_error": "computer.cli.error.upstreamProtocolError",
    "upstream_tool_error": "computer.cli.error.upstreamToolError",
    "upstream_unavailable": "computer.cli.error.upstreamUnavailable",
    "window_id_not_found": "computer.cli.error.scriptTargetNotFound",
    "window_not_found": "computer.cli.error.scriptTargetNotFound",
    "window_order_unavailable": "computer.cli.error.scriptWindowOrderUnavailable",
    "window_target_required": "computer.cli.error.windowTargetRequired",
}

_COMPUTER_STATUS_I18N_KEYS = {
    "off": "computer.cli.status.off",
    "needs_permission": "computer.cli.status.needsPermission",
    "needs_runtime": "computer.cli.status.needsRuntime",
    "starting": "computer.cli.status.starting",
    "error": "computer.cli.status.error",
    "stopped": "computer.cli.status.stopped",
    "unavailable": "computer.cli.status.unavailable",
}

_COMPUTER_REASON_I18N_KEYS = {
    "never_enabled": "computer.cli.reason.neverEnabled",
    "toggle_off": "computer.cli.reason.toggleOff",
    "accessibility": "computer.cli.reason.accessibility",
    "screen_recording": "computer.cli.reason.screenRecording",
    "runtime_unavailable": "computer.cli.reason.runtimeUnavailable",
    "desktop_runtime_unavailable": "computer.cli.reason.desktopRuntimeUnavailable",
    "runtime_too_old": "computer.cli.reason.runtimeTooOld",
    "state_unwritable": "computer.cli.reason.stateUnwritable",
    "assets_invalid": "computer.cli.reason.assetsInvalid",
    "spawn_failed": "computer.cli.reason.spawnFailed",
    "daemon_exited": "computer.cli.reason.daemonExited",
    "health_timeout": "computer.cli.reason.healthTimeout",
    "bundle_identity": "computer.cli.reason.bundleIdentity",
    "ax_capability": "computer.cli.reason.axCapability",
    "capture_failed": "computer.cli.reason.captureFailed",
    "driver_health_failed": "computer.cli.reason.driverHealthFailed",
    "endpoint_busy": "computer.cli.reason.endpointBusy",
    "endpoint_unremovable": "computer.cli.reason.endpointUnremovable",
    "socket_unreachable": "computer.cli.reason.socketUnreachable",
    "socket_path_too_long": "computer.cli.reason.socketPathTooLong",
    "invalid_state_file": "computer.cli.reason.invalidStateFile",
    "snapshot_invalid": "computer.cli.reason.snapshotInvalid",
    "shell_not_running": "computer.cli.reason.shellNotRunning",
    "daemon_unreachable": "computer.cli.reason.daemonUnreachable",
    "daemon_generation_changed": "computer.cli.reason.daemonGenerationChanged",
}


def translate_computer_error(
    error: Mapping[str, Any],
    *,
    translate: Callable[..., str],
    fallback: str | None = None,
) -> str:
    """Render a Controller or driver error without trusting prose from it."""

    code = str(error.get("code") or "computer_use_error")
    key = _COMPUTER_ERROR_I18N_KEYS.get(code)
    if key is None:
        if fallback is not None:
            return fallback
        key = "computer.cli.error.genericDriverError"
    params = error.get("params")
    if code == "unknown_tool" and isinstance(params, Mapping):
        return translate(key, tool=str(params.get("tool") or ""))
    if code == "computer_use_unavailable" and isinstance(params, Mapping):
        status_code = str(params.get("status") or "unknown")
        reason_value = params.get("reason")
        reason_code = (
            str(reason_value)
            if isinstance(reason_value, str) and reason_value
            else "none"
        )
        status_key = _COMPUTER_STATUS_I18N_KEYS.get(
            status_code,
            "computer.cli.status.unknown",
        )
        reason_key = _COMPUTER_REASON_I18N_KEYS.get(
            reason_code,
            (
                "computer.cli.reason.none"
                if reason_code == "none"
                else "computer.cli.reason.unknown"
            ),
        )
        if reason_code == "desktop_runtime_unavailable":
            return translate(reason_key)
        return translate(
            key,
            statusCode=status_code,
            status=translate(status_key, code=status_code),
            reasonCode=reason_code,
            reason=translate(reason_key, code=reason_code),
        )
    return translate(key)


def _decode_image_content(result: Mapping[str, Any]) -> bytes | None:
    content = result.get("content")
    if not isinstance(content, list):
        return None
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "image":
            continue
        data = item.get("data")
        if not isinstance(data, str):
            continue
        try:
            return base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            return None
    return None


def write_screenshot(
    tool: str,
    result: Mapping[str, Any],
    output_path: str | None,
) -> str | None:
    if not output_path:
        return None
    target = Path(output_path).expanduser()
    if tool == "get_window_state":
        payloads = _structured_payloads(result)
        for payload in payloads:
            path = payload.get("screenshot_file_path")
            if isinstance(path, str) and path:
                return str(Path(path).expanduser().resolve())
    image = _decode_image_content(result)
    if image is None:
        raise ComputerCliError("computer.cli.error.screenshotMissing", tool=tool)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(image)
    return str(target.resolve())


def desktop_refusal(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """A fresh desktop frame can accompany a refusal without losing images."""
    structured = result.get("structuredContent")
    refusal = structured.get("refusal") if isinstance(structured, dict) else None
    return refusal if isinstance(refusal, dict) and isinstance(refusal.get("code"), str) else None


def write_desktop_screenshots(
    result: Mapping[str, Any],
    output_directory: str | None,
) -> dict[str, str]:
    if not output_directory:
        return {}
    structured = result.get("structuredContent")
    displays = structured.get("displays") if isinstance(structured, dict) else None
    if not isinstance(displays, list):
        return {}
    content = result.get("content")
    images = [
        item for item in (content if isinstance(content, list) else [])
        if isinstance(item, dict) and item.get("type") == "image"
    ]
    if not displays:
        raise ComputerCliError("computer.cli.error.screenshotMissing", tool="observe desktop")
    # An all-blanked scene returns zero images while still listing its displays.
    if len(images) not in (0, len(displays)):
        raise ComputerCliError("computer.cli.error.screenshotMissing", tool="observe desktop")
    decoded: dict[int, bytes] = {}
    for display, image in zip(displays, images):
        display_id = display.get("id") if isinstance(display, dict) else None
        if type(display_id) is not int or display_id <= 0 or display_id in decoded:
            raise ComputerCliError("computer.cli.error.screenshotMissing", tool="observe desktop")
        try:
            decoded[display_id] = base64.b64decode(image["data"], validate=True)
        except (KeyError, TypeError, ValueError, binascii.Error) as exc:
            raise ComputerCliError("computer.cli.error.screenshotMissing", tool="observe desktop") from exc
    directory = Path(output_directory).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    paths: dict[str, str] = {}
    for display_id, image_bytes in decoded.items():
        target = directory / f"display-{display_id}.png"
        try:
            descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(image_bytes)
        except OSError as exc:
            raise ComputerCliError("computer.cli.error.cannotWriteScreenshot", error=str(exc)) from exc
        paths[str(display_id)] = str(target)
    return paths


def redact_desktop_image_data(
    result: dict[str, Any],
    screenshot_paths: Mapping[str, str],
) -> None:
    """Keep CLI JSON useful without echoing full desktop PNGs as base64."""

    structured = result.get("structuredContent")
    displays = structured.get("displays") if isinstance(structured, dict) else None
    content = result.get("content")
    if not isinstance(displays, list) or not isinstance(content, list):
        return

    redacted: list[Any] = []
    image_index = 0
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "image":
            redacted.append(item)
            continue
        display = displays[image_index] if image_index < len(displays) else None
        display_id = display.get("id") if isinstance(display, dict) else None
        replacement = {
            key: value for key, value in item.items() if key != "data"
        }
        if type(display_id) is int:
            replacement["display_id"] = display_id
            if (path := screenshot_paths.get(str(display_id))) is not None:
                replacement["path"] = path
        redacted.append(replacement)
        image_index += 1
    result["content"] = redacted


def _render_accessibility(
    payload: Mapping[str, Any],
    translate: Callable[..., str],
) -> list[str]:
    lines: list[str] = []
    if "elements" not in payload and "tree_markdown" not in payload:
        return lines
    degraded = payload.get("degraded_reason")
    complete = payload.get("elements_complete")
    state_key = "available"
    if degraded:
        state_key = "degraded"
    elif complete is False or payload.get("truncated") is True:
        state_key = "partial"
    lines.append(
        translate(
            "computer.cli.result.accessibility",
            state=translate(
                f"computer.cli.result.accessibilityState.{state_key}",
                reason=degraded,
            ),
        )
    )
    elements = payload.get("elements")
    if isinstance(elements, list):
        lines.append(translate("computer.cli.result.elementTokens"))
        for element in elements:
            if not isinstance(element, dict):
                continue
            token = str(element.get("element_token") or "").strip()
            if not token:
                continue
            role = str(element.get("role") or "element")
            label = str(element.get("label") or element.get("value") or "").strip()
            suffix = f" {label}" if label else ""
            lines.append(f"  {token} [{role}]{suffix}")
    tree = payload.get("tree_markdown")
    if isinstance(tree, str) and tree.strip():
        lines.append(tree.rstrip())
    return lines


def _render_dialog_evidence(
    payload: Mapping[str, Any], translate: Callable[..., str],
) -> str | None:
    blocker = payload.get("blocked_by_dialog")
    if not isinstance(blocker, Mapping):
        return None
    owner, kind = blocker.get("owner"), blocker.get("kind")
    if not isinstance(kind, str):
        return None
    if kind == "app_dialog" and isinstance(owner, str) and owner.strip():
        message = translate("computer.cli.result.blockingDialog.app", owner=owner)
    else:
        key = {
            "system_privacy": "computer.cli.result.blockingDialog.privacy",
            "credential": "computer.cli.result.blockingDialog.credential",
        }.get(kind, "computer.cli.result.blockingDialog.unknown")
        message = translate(key)
    return f"{message} {translate('computer.cli.result.blockingDialog.manual')}"


def format_human_result(
    tool: str,
    result: Mapping[str, Any],
    *,
    output_path: str | None = None,
    translate: Callable[..., str],
) -> str:
    if result.get("isError") is True:
        error = _error_payload(result)
        code = str(error.get("code") or "computer_use_error")
        message = translate_computer_error(error, translate=translate)
        lines = [translate("computer.cli.result.error", code=code, message=message)]
        params = error.get("params")
        if isinstance(params, Mapping):
            diagnostic = _render_dialog_evidence(params, translate)
            if diagnostic:
                lines.append(diagnostic)
        return "\n".join(lines)

    if (refusal := desktop_refusal(result)) is not None:
        code = refusal["code"]
        error = refusal if refusal.get("dispatched") is False else {"code": "desktop_input_failed"}
        message = translate_computer_error(error, translate=translate)
        lines = [translate("computer.cli.result.error", code=code, message=message)]
    else:
        lines = [translate("computer.cli.result.succeeded", tool=tool)]
    rendered = False
    if tool == "get_session_state":
        content = result.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    text = item.get("text")
                    if isinstance(text, str) and text and not text.startswith("Structured content:"):
                        lines.append(text)
    for payload in _structured_payloads(result):
        diagnostic = _render_dialog_evidence(payload, translate)
        if diagnostic:
            lines.append(diagnostic)
            rendered = True
        if isinstance(payload.get("frame_id"), str):
            lines.append(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
            rendered = True
            continue
        accessibility = _render_accessibility(payload, translate)
        if accessibility:
            lines.extend(accessibility)
            rendered = True
            continue
        for key in ("apps", "windows"):
            value = payload.get(key)
            if isinstance(value, list):
                lines.append(translate(f"computer.cli.result.{key}"))
                lines.extend(f"  {json.dumps(item, ensure_ascii=False, sort_keys=True)}" for item in value)
                rendered = True
        if not rendered:
            lines.append(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
            rendered = True
    if output_path:
        lines.append(translate("computer.cli.result.screenshot", path=output_path))
    if not rendered:
        content = result.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    text = item.get("text")
                    if isinstance(text, str) and not text.startswith("Structured content:"):
                        lines.append(text)
    return "\n".join(lines)
