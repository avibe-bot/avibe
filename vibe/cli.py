from __future__ import annotations

import argparse
import asyncio
import contextlib
from contextvars import ContextVar
import errno
import getpass
import io
import json
import logging
import math
import os
import platform
import select as select_module
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Mapping, NamedTuple, Optional
from uuid import uuid4
from zoneinfo import ZoneInfo

from config import paths
from config.atomic_io import read_snapshot
from modules.agents.catalog import (
    AGENT_BACKENDS,
    NATIVE_CLI_BACKENDS,
    display_name_for_backend,
    is_builtin_backend,
    is_native_cli_backend,
)
from core.caller_context import (
    caller_context_from_env,
    caller_resource_user_context,
    caller_resource_user_context_from_env,
)
from core.watch_protocol import DEFAULT_RETRY_EXIT_CODE, NO_EVENT_EXIT_CODE, NO_EVENT_MARKER
from vibe import __version__
from vibe.i18n import t as i18n_t
from vibe.logging_config import RedactingFormatter, configure_library_logging
from vibe.restart_state import RestartState
from vibe.launcher_path import CURRENT_VIBE_EXECUTABLE_ENV, cache_running_vibe_path
from vibe.package_shape import CORE_PACKAGE_NAME as PACKAGE_NAME, LEGACY_CORE_PACKAGE_NAME as LEGACY_PACKAGE_NAME
from storage.pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    PageRequest,
    make_page_request,
    page_sequence,
    pagination_payload,
)
from storage.query_policy import SCHEMA_PRAGMAS

if TYPE_CHECKING:
    from config.v2_config import V2Config
    from core.scheduled_tasks import ScheduledTaskStore, TaskExecutionStore, UnresolvableSessionTarget
    from core.vibe_agents import (
        AgentAlwaysEnabledError, AgentArchivedEditError, AgentBotLockedError, AgentReferenceRewriteError,
        VibeAgent, VibeAgentStore,
    )
    from core.watches import ManagedWatchStore, WatchRuntimeStateStore
    from storage.background import DefinitionWriteConflict, SQLiteBackgroundTaskStore
    from storage.vault_service import CapturedDelivery, DeliveryIdentity
    from vibe import runtime

logger = logging.getLogger(__name__)
UV_TOOL_PACKAGE_NAMES = (PACKAGE_NAME, LEGACY_PACKAGE_NAME)
_TRUTHY_ENV_VALUES = {"1", "true", "yes", "on"}
_FALSY_ENV_VALUES = {"0", "false", "no", "off"}
DOCTOR_RESTART_RESULT_RETENTION_SECONDS = 10 * 60
DOCTOR_RESTART_SEED_GRACE_SECONDS = 60.0
DOCTOR_LAUNCHER_REPAIR_LOCK_TIMEOUT_SECONDS = 10.0
STABLE_LAUNCHER_REPAIR_ARGS = ("doctor", "repair", "stable-launchers")
DOCTOR_REPAIR_TARGETS = (
    "home-migration",
    "stale-install-runtime",
    "stable-launchers",
    "duplicate-service-processes",
    "stale-restart-state",
    "askill",
    "avault",
    "model-hub-engine",
    "git-runtime",
    "show-runtime",
    "tmux",
)
DOCTOR_DEFAULT_REPAIR_TARGETS = DOCTOR_REPAIR_TARGETS[:5]
DOCTOR_DEPENDENCY_REPAIR_TARGETS = frozenset(DOCTOR_REPAIR_TARGETS[5:])


def _doctor_repair_target(value: str) -> str:
    """Validate one repair target without argparse's empty-list choices bug."""

    if value not in DOCTOR_REPAIR_TARGETS:
        choices = ", ".join(repr(target) for target in DOCTOR_REPAIR_TARGETS)
        raise argparse.ArgumentTypeError(f"invalid choice: {value!r} (choose from {choices})")
    return value


DOCTOR_REPAIR_DRY_RUN_I18N_KEYS = {
    "home-migration": "doctor.repair.dryHomeMigration",
    "stale-install-runtime": "doctor.repair.dryStaleInstall",
    "stable-launchers": "doctor.repair.dryStableLaunchers",
    "duplicate-service-processes": "doctor.repair.dryDuplicateProcesses",
    "stale-restart-state": "doctor.repair.dryStaleRestart",
    "askill": "doctor.repair.dryAskill",
    "avault": "doctor.repair.dryAvault",
    "model-hub-engine": "doctor.repair.dryModelHubEngine",
    "git-runtime": "doctor.repair.dryGitRuntime",
    "show-runtime": "doctor.repair.dryShowRuntime",
    "tmux": "doctor.repair.dryTmux",
}

DOCTOR_DISPLAY_PROJECTIONS = {
    "tunnel_state": {
        "healthy": "doctor.value.tunnelStateHealthy",
        "degraded": "doctor.value.tunnelStateDegraded",
        "recovering": "doctor.value.tunnelStateRecovering",
        "unknown": "doctor.value.tunnelStateUnknown",
    },
    "tunnel_grade": {
        "good": "doctor.value.tunnelGradeGood",
        "fair": "doctor.value.tunnelGradeFair",
        "poor": "doctor.value.tunnelGradePoor",
        "critical": "doctor.value.tunnelGradeCritical",
        "unknown": "doctor.value.tunnelGradeUnknown",
    },
    "tunnel_protocol": {
        "quic": "doctor.value.tunnelProtocolQuic",
        "http2": "doctor.value.tunnelProtocolHttp2",
        "unknown": "doctor.value.tunnelProtocolUnknown",
    },
    "download_kind": {
        "http": "doctor.repair.dependencyDownloadHttp",
        "dns": "doctor.repair.dependencyDownloadDns",
        "tls": "doctor.repair.dependencyDownloadTls",
        "timeout": "doctor.repair.dependencyDownloadTimeout",
        "network": "doctor.repair.dependencyDownloadNetwork",
        "permission": "doctor.repair.dependencyDownloadPermission",
        "disk": "doctor.repair.dependencyDownloadDisk",
        "io": "doctor.repair.dependencyDownloadIo",
    },
    "repair_reason": {
        "askill_install_path_missing": "doctor.repair.askillInstallPathMissing",
        "avault_platform_unsupported": "doctor.repair.avaultPlatformUnsupported",
        "avault_checksum_mismatch": "doctor.repair.avaultChecksumMismatch",
        "avault_install_path_missing": "doctor.repair.avaultInstallPathMissing",
        "avault_install_failed": "doctor.repair.avaultInstallFailed",
        "avault_download_failed": "doctor.repair.dependencyArchiveDownloadFailed",
        "avault_p2_release_unavailable": "doctor.repair.avaultReleaseUnavailable",
        "git_runtime_unpublished": "doctor.repair.dependencyManifestUnavailable",
    },
    "repair_suffix": {
        "install_already_running": "doctor.repair.dependencyAlreadyRunning",
        "platform_unsupported": "doctor.repair.dependencyPlatformUnsupported",
        "manifest_missing": "doctor.repair.dependencyManifestMissing",
        "manifest_invalid": "doctor.repair.dependencyManifestInvalid",
        "manifest_unavailable": "doctor.repair.dependencyManifestUnavailable",
        "manifest_unavailable_offline": "doctor.repair.dependencyManifestUnavailable",
        "manifest_download_failed": "doctor.repair.dependencyManifestDownloadFailed",
        "manifest_url_unsupported": "doctor.repair.dependencyManifestUnavailable",
        "archive_unavailable": "doctor.repair.dependencyArchiveUnavailable",
        "archive_unavailable_offline": "doctor.repair.dependencyArchiveUnavailable",
        "archive_url_unsupported": "doctor.repair.dependencyArchiveUnavailable",
        "archive_download_failed": "doctor.repair.dependencyArchiveDownloadFailed",
        "archive_checksum_mismatch": "doctor.repair.dependencyArchiveVerificationFailed",
        "archive_size_mismatch": "doctor.repair.dependencyArchiveVerificationFailed",
        "binary_checksum_mismatch": "doctor.repair.dependencyBinaryVerificationFailed",
        "binary_not_runnable": "doctor.repair.dependencyBinaryNotRunnable",
        "binary_prepare_failed": "doctor.repair.dependencyBinaryPrepareFailed",
        "candidate_validation_failed": "doctor.repair.dependencyCandidateValidationFailed",
        "install_missing_binary": "doctor.repair.dependencyInstallMissingBinary",
        "install_failed": "doctor.repair.installError",
        "install_inspection_failed": "doctor.repair.dependencyInstallInspectionFailed",
        "install_lock_failed": "doctor.repair.dependencyInstallLockFailed",
        "install_claim_failed": "doctor.repair.dependencyInstallClaimFailed",
        "install_target_changed": "doctor.repair.dependencyInstallTargetChanged",
        "pointer_write_failed": "doctor.repair.dependencyPointerWriteFailed",
        "codesign_missing": "doctor.repair.dependencyCodeSignMissing",
        "codesign_failed": "doctor.repair.dependencyCodeSignFailed",
        "codesign_verify_failed": "doctor.repair.dependencyCodeSignFailed",
        "xattr_failed": "doctor.repair.dependencyMetadataFailed",
    },
    "restart_state": {
        state.value: f"doctor.value.restartState{state.name.title()}" for state in RestartState
    },
    "show_runtime_provider": {
        "manifest-cache": "doctor.value.showRuntimeProviderManifest",
        "archive": "doctor.value.showRuntimeProviderArchive",
        "npm": "doctor.value.showRuntimeProviderNpm",
        "unknown": "doctor.value.showRuntimeProviderUnknown",
    },
}

DEFAULT_VAULT_APPROVAL_WAIT_SECONDS = 9 * 60
WATCH_STARTUP_STABLE_RUNNING_SECONDS = 1.5
WATCH_STARTUP_JITTER_BUFFER_SECONDS = 1.0


#: Commands whose trailing ``-- <command ...>`` tail is lifted out of argv BEFORE argparse
#: runs, mapped to ``(namespace attribute, first index searched for the separator)``.
#:
#: ``argparse.REMAINDER`` alone cannot carry these: it swallows everything after the first
#: non-flag token, so a legitimate option VALUE typed after the command (``-- ./sync.sh
#: --flag value``) would be eaten as part of the remainder for some orderings and dropped
#: for others. Lifting the tail here leaves the positional as a pure landing slot that
#: exists for the usage text, and keeps every flag on the command line parseable.
#:
#: The search index skips the fixed leading tokens (subcommand words plus any positional
#: id) so a definition id that happens to be ``--`` cannot be mistaken for the separator.
_POST_SEPARATOR_COMMAND_SPECS: dict[tuple[str, str], tuple[str, int]] = {
    ("watch", "update"): ("waiter_command", 3),
    ("task", "add"): ("command_argv", 2),
    ("task", "update"): ("command_argv", 3),
}


class _ParserCapture(NamedTuple):
    stdout: io.StringIO
    stderr: io.StringIO
    stderr_encoding: str
    terminal_columns: int | None


_PARSER_CAPTURE: ContextVar[_ParserCapture | None] = ContextVar("avibe_cli_parser_capture", default=None)


@contextlib.contextmanager
def _capture_parser_io(
    *,
    stderr_encoding: str = "utf-8",
    terminal_columns: int | None = None,
):
    """Capture argparse help/usage/error output for one request without touching process stdio."""
    capture = _ParserCapture(
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        stderr_encoding=stderr_encoding,
        terminal_columns=terminal_columns,
    )
    token = _PARSER_CAPTURE.set(capture)
    try:
        yield capture.stdout, capture.stderr
    finally:
        _PARSER_CAPTURE.reset(token)


class VibeArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        self.error_help_command = kwargs.pop("error_help_command", None)
        self.error_hint = kwargs.pop("error_hint", None)
        super().__init__(*args, **kwargs)

    def _get_formatter(self, *args, **kwargs):
        capture = _PARSER_CAPTURE.get()
        if capture is not None and capture.terminal_columns is not None:
            width = capture.terminal_columns - 2 if capture.terminal_columns > 2 else capture.terminal_columns
            formatter = self.formatter_class(prog=self.prog, width=width)
            if hasattr(formatter, "_set_color"):
                formatter._set_color(False)
            return formatter
        return super()._get_formatter(*args, **kwargs)

    def _print_message(self, message, file=None):
        capture = _PARSER_CAPTURE.get()
        if capture is not None:
            if message:
                target = capture.stdout if file is sys.stdout else capture.stderr
                target.write(message)
            return
        super()._print_message(message, file=file)

    def parse_args(self, args=None, namespace=None):
        parsed_args = list(sys.argv[1:] if args is None else args)
        lifted_attribute: str | None = None
        lifted_command: list[str] | None = None
        if self.prog == "vibe" and len(parsed_args) >= 2:
            spec = _POST_SEPARATOR_COMMAND_SPECS.get((parsed_args[0], parsed_args[1]))
            if spec is not None:
                attribute, search_from = spec
                separator_index = -1
                if len(parsed_args) > search_from:
                    try:
                        separator_index = parsed_args.index("--", search_from)
                    except ValueError:
                        separator_index = -1
                if separator_index >= 0:
                    lifted_attribute = attribute
                    lifted_command = ["--", *parsed_args[separator_index + 1 :]]
                    parsed_args = [*parsed_args[:separator_index]]

        # argparse reports leftover unknown flags on the root parser rather
        # than this leaf; generation promises a stable, actionable help hint.
        previous_help = self.error_help_command
        if self.prog == "vibe" and parsed_args[:2] == ["vault", "generate"]:
            self.error_help_command = "vibe vault generate --help"
        try:
            parsed = super().parse_args(parsed_args, namespace)
        finally:
            self.error_help_command = previous_help
        if lifted_attribute is not None:
            setattr(parsed, lifted_attribute, lifted_command)
        return parsed

    def error(self, message):
        payload = {
            "schema_version": 1,
            "ok": False,
            "kind": "error",
            "code": "invalid_arguments",
            "error": message,
            "usage": self.format_usage().strip(),
        }
        if self.error_hint:
            payload["hint"] = self.error_hint
        if self.error_help_command:
            payload["help_command"] = self.error_help_command
        capture = _PARSER_CAPTURE.get()
        stream = SimpleNamespace(encoding=capture.stderr_encoding) if capture is not None else sys.stderr
        self.exit(2, _json_text(payload, stream=stream) + "\n")


class TaskCliError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str,
        hint: str | None = None,
        example: str | None = None,
        help_command: str | None = None,
        details: dict | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.hint = hint
        self.example = example
        self.help_command = help_command
        self.details = details or {}


class _LocalShowEventsTarget(NamedTuple):
    url: str
    verify_ui_pid: int | None = None


#: The reserved workspace-notifications session, refused at a CLI admission door.
#:
#: ONE CODE ACROSS TWO SURFACES. ``reserved_session`` is not new vocabulary invented for
#: the CLI: ``storage.workbench_sessions_service`` already raises it as
#: ``ReservedSessionError.code``, ``vibe/ui_server.py`` answers ``403 reserved_session``
#: for the DELETE, the PATCH and the messages POST, and ``ui/src/i18n`` renders one
#: ``errors.reserved_session`` entry for it. A coding agent driving ``vibe`` and a browser
#: driving the API now branch on the SAME token, which is the whole point of coding it:
#: the round-16 hole was reachable from the CLI precisely because the two surfaces did not
#: share a contract.
#:
#: ONLY ``reserved`` IS TYPED HERE, and the other three ``UnresolvableSessionTarget``
#: reasons deliberately stay on the generic path. The breadth was checked against the
#: vocabulary that actually exists rather than assumed:
#:
#: * ``session_archived`` does not exist in this CLI at all — it lives only on the Show
#:   and HTTP surfaces (``core/show_pages.py``, ``vibe/api.py``, ``vibe/ui_server.py``).
#:   Adding it here would be new vocabulary, not mirroring.
#: * ``session_not_found`` DOES exist here (``vibe session get`` / ``vibe session
#:   update``) but means something narrower: a ``LookupError`` from
#:   ``sessions_service.get_active_session``, which by its own comment folds ARCHIVED into
#:   not-found. Reusing it for ``reason == "missing"`` would give one token two
#:   incompatible meanings depending on which command emitted it — worse than a generic
#:   code, because a client cannot tell which one it got.
#: * this exception class already HAS a typed CLI code, ``invalid_session_id``, on the
#:   paths that route through ``_validate_session_id_target`` /
#:   ``_validate_callback_session_id``. Re-coding ``missing`` / ``archived`` / ``unusable``
#:   here would make a THIRD vocabulary for one class. Unifying those three is a real
#:   cleanup with its own blast radius; it is not this finding, and doing it silently
#:   inside a review round would be the larger change.
RESERVED_SESSION_CLI_CODE = "reserved_session"


def _reserved_session_cli_error(exc: "UnresolvableSessionTarget") -> TaskCliError:
    """Re-type the resolver refusal and localize its user-facing guidance."""

    return TaskCliError(
        str(exc),
        code=RESERVED_SESSION_CLI_CODE,
        hint=i18n_t("harness.notice.workspaceSessionReadOnly"),
        details={"session_id": exc.session_id, "reason": exc.reason},
    )


def _retyped_placement_refusal(
    exc: Exception, *, help_command: str | None
) -> Exception:
    """Give a refused Session placement the same first-class code the preflight gives it.

    A command that names an EXISTING target is admitted by
    ``_require_cli_turn_authority``, which already reports each refusal under its
    own code. A command that CREATES its target is admitted by the reservation
    writer instead, one layer below the CLI, and its refusals arrived here as bare
    ``PermissionError``s -- so the same user, refused for the same reason, got
    ``task_command_failed`` and a prose string with nothing to branch on. Re-typed
    at the printer for the same reason the reserved-target case above is: every
    creating command inherits it, including ones added later.
    """

    from core.vibe_agents import VibeAgentAccessError
    from storage.workbench_sessions_service import ProjectAccessDeniedError
    from vibe.authorization import InstanceAuthorizationError

    if isinstance(exc, TaskCliError):
        return exc
    if isinstance(exc, InstanceAuthorizationError):
        return TaskCliError(
            str(exc),
            code=exc.code,
            help_command=help_command,
            details={"minimum_role": exc.minimum_role},
        )
    if isinstance(exc, ProjectAccessDeniedError):
        # Covers both shapes the placement check refuses: a Project the caller
        # cannot chat in, and a destination that is no Project at all -- work with
        # no Scope creates unplaced Sessions, which is runtime management.
        return TaskCliError(
            "You cannot place new work here",
            code=exc.code,
            hint="Pass --scope-id for a Project you can chat in, or ask for access to this one.",
            help_command=help_command,
        )
    if isinstance(exc, VibeAgentAccessError):
        return TaskCliError(
            str(exc),
            code="agent_access_forbidden",
            hint="The Agent this work would run on is not one you can use.",
            help_command=help_command,
        )
    return exc


STALE_LOGIN_SESSION_CODE = "stale_login_session"
OUTSIDE_GUI_SESSION_CODE = "outside_gui_session"
AVAULT_AUTHORIZATION_REQUIRED_CODE = "avault_authorization_required"

# (message, hint) for a failure whose cause is the macOS session Avibe runs in.
# A restart from inside Avibe keeps that session, so the step goes to the user.
_LOGIN_SESSION_CLI_ERRORS = {
    STALE_LOGIN_SESSION_CODE: (
        "Avibe is still running in a macOS login session that has ended",
        "Do not retry. Ask the user to open Terminal on the Mac's current desktop, run `vibe restart`, "
        "then try again from Avibe.",
    ),
    OUTSIDE_GUI_SESSION_CODE: (
        "Avibe is running outside the user's desktop session, so credentials kept in the macOS Keychain "
        "are unavailable",
        "Do not retry, and do not ask for an avault authorization. Ask the user to open Terminal on the "
        "Mac's desktop, run `vibe restart`, then try again from Avibe.",
    ),
}


def _login_session_code(exc: Exception) -> str | None:
    code = getattr(exc, "code", None)
    return code if code in _LOGIN_SESSION_CLI_ERRORS else None


def _login_session_cli_error(code: str, help_command: str | None) -> TaskCliError:
    message, hint = _LOGIN_SESSION_CLI_ERRORS[code]
    return TaskCliError(message, code=code, hint=hint, help_command=help_command)


def _is_avault_authorization_required(exc: Exception) -> bool:
    return getattr(exc, "code", None) == AVAULT_AUTHORIZATION_REQUIRED_CODE


def _avault_authorization_required_cli_error(help_command: str | None) -> TaskCliError:
    """The one Agent-facing report of avault's one-time Keychain authorization.

    Typed at the printer so every Vault command that reaches avault reports it
    the same way. avault's own text tells a person to run ``avault key
    authorize``; an Agent must instead hand the step to the user and stop.
    """
    return TaskCliError(
        "avault needs a one-time macOS Keychain authorization on the Mac running Avibe",
        code=AVAULT_AUTHORIZATION_REQUIRED_CODE,
        hint=(
            "Do not retry and do not run avault yourself. Ask the user to choose Authorize avault on "
            "the Vault page in Avibe (or to run `vibe vault key authorize` themselves on the Mac running "
            "Avibe), then answer the macOS dialog on that Mac with its login password and Always Allow. "
            "Run this command once after they confirm."
        ),
        help_command=help_command,
    )


def _avault_cli_error(exc: Exception, message: str, *, code: str = "avault_failed", help_command: str | None = None) -> TaskCliError:
    session_code = _login_session_code(exc)
    if session_code:
        code = session_code
    elif _is_avault_authorization_required(exc):
        code = AVAULT_AUTHORIZATION_REQUIRED_CODE
    return TaskCliError(message, code=code, help_command=help_command)


def _print_task_error(exc: Exception, *, help_command: str | None = None) -> None:
    print(_json_text(_task_error_payload(exc, help_command=help_command), stream=sys.stderr), file=sys.stderr)


def _task_error_payload(exc: Exception, *, help_command: str | None = None) -> dict:
    # Re-typed BEFORE the ``TaskCliError`` branch, and here rather than in each command's
    # own ``except``, because this is the one printer every CLI admission door funnels its
    # broad handler through. ``cmd_agent_run``, ``cmd_task_add`` and ``cmd_watch_add`` all
    # reached ``resolve_session_id_target`` via ``_resolve_agent_for_target``, which does
    # not wrap — so all three reported ``task_command_failed`` and a client had nothing but
    # a prose string to branch on. Fixing it at the printer means a command added later
    # inherits the code instead of having to remember it, and adds no third copy of the
    # payload builder below.
    from core.scheduled_tasks import UnresolvableSessionTarget
    from storage.migrations import ServiceUpdatePending

    if isinstance(exc, ServiceUpdatePending):
        return {"schema_version": 1, "ok": False, "kind": "error", "code": exc.code,
                "error": str(exc), "execution": "not_executed"}

    if isinstance(exc, UnresolvableSessionTarget) and exc.reason == "reserved":
        exc = _reserved_session_cli_error(exc)
    session_code = _login_session_code(exc)
    if session_code:
        exc = _login_session_cli_error(session_code, getattr(exc, "help_command", None) or help_command)
    elif _is_avault_authorization_required(exc):
        exc = _avault_authorization_required_cli_error(getattr(exc, "help_command", None) or help_command)
    from storage.resource_access_service import (
        HARNESS_ACCESS_FORBIDDEN_CODE,
        ResourceAccessError,
    )

    exc = _retyped_placement_refusal(exc, help_command=help_command)
    if (
        isinstance(exc, ResourceAccessError)
        and exc.code == HARNESS_ACCESS_FORBIDDEN_CODE
    ):
        exc = TaskCliError(
            str(exc),
            code=exc.code,
            hint="Harness work needs the Member role on this Avibe instance.",
            help_command=help_command,
        )
    if isinstance(exc, TaskCliError):
        payload = {
            "schema_version": 1,
            "ok": False,
            "kind": "error",
            "code": exc.code,
            "error": str(exc),
        }
        if exc.hint:
            payload["hint"] = exc.hint
        if exc.example:
            payload["example"] = exc.example
        if exc.help_command or help_command:
            payload["help_command"] = exc.help_command or help_command
        if exc.details:
            payload["details"] = exc.details
    else:
        payload = {
            "schema_version": 1,
            "ok": False,
            "kind": "error",
            "code": "task_command_failed",
            "error": str(exc),
        }
        if help_command:
            payload["help_command"] = help_command
    return payload


def _definition_conflict_cli_error(
    exc: DefinitionWriteConflict,
    *,
    help_command: str,
    details: dict | None = None,
) -> TaskCliError:
    """A refused full-row write, told to the user as a first-class command failure.

    The store writes EVERY column of a definition, so an update built from a read
    that a teardown has since invalidated is refused rather than applied (HFR-261).
    That refusal has to reach the user with its own code: without it the command
    would print the definition it *meant* to write and exit 0, while the stored row
    still holds whatever ``/new`` or the archive dialog put there.
    """

    return TaskCliError(
        str(exc),
        code="definition_write_conflict",
        hint=(
            "A /new clear or a Session archive reclaimed this definition while the "
            "update was being prepared. Re-read it and re-apply the change."
        ),
        help_command=help_command,
        details=details or {"definition_id": exc.definition_id},
    )


def _cli_payload(kind: str, **fields) -> dict:
    return {"schema_version": 1, "ok": True, "kind": kind, **fields}


def _json_text(payload: Mapping[str, Any], *, stream: Any) -> str:
    """Indented JSON for the CLI: non-ASCII text as itself, escaped only where ``stream`` cannot carry it.

    Agents read this output, and a ``\\uXXXX`` escape costs six characters per
    character. A stream whose encoding cannot hold the text (a Windows pipe on a
    legacy code page) still gets valid JSON rather than an encoding error.
    """

    text = json.dumps(payload, ensure_ascii=False, indent=2)
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return json.dumps(payload, indent=2)
    return text


def _print_cli_payload(kind: str, **fields) -> None:
    print(_json_text(_cli_payload(kind, **fields), stream=sys.stdout))


def _configured_trace_retention_days() -> int:
    """Read the persisted window for help text without loading/migrating config."""
    from vibe.trace_retention_policy import DEFAULT_RETENTION_DAYS, validate_retention_days

    try:
        config_path = paths.get_config_path()
        payload = json.loads(read_snapshot(config_path, encoding="utf-8"))
        runtime = payload.get("runtime") if isinstance(payload, dict) else None
        value = runtime.get("agent_events_trace_retention_days") if isinstance(runtime, dict) else None

        try:
            return validate_retention_days(value)
        except ValueError:
            pass
    except Exception:
        pass
    return DEFAULT_RETENTION_DAYS


def _redirect_broken_diagnostic_stream(stream: Any) -> None:
    """Keep interpreter shutdown from flushing a broken advisory stream."""

    try:
        stream_fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return
    try:
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull_fd, stream_fd)
        finally:
            os.close(devnull_fd)
    except OSError:
        return


def _emit_upgrade_advisory(message: str | None, *, stream: Any = None) -> bool:
    """Best-effort emission for diagnostics after activation has committed."""

    if not message:
        return True
    target = sys.stdout if stream is None else stream
    text = str(message)
    try:
        target.write(text)
        if not text.endswith("\n"):
            target.write("\n")
        target.flush()
        return True
    except UnicodeEncodeError:
        try:
            encoding = getattr(target, "encoding", None) or "utf-8"
            escaped = text.encode(encoding, errors="backslashreplace").decode(encoding)
            target.write(escaped)
            if not escaped.endswith("\n"):
                target.write("\n")
            target.flush()
            return True
        except Exception:
            _redirect_broken_diagnostic_stream(target)
            return False
    except Exception:
        _redirect_broken_diagnostic_stream(target)
        return False


def _emit_activation_notice(outcome: Any) -> None:
    """Format and emit a peer activation notice without affecting the result."""
    from vibe.upgrade import format_activation_failures

    try:
        notice = format_activation_failures(outcome)
    except Exception as exc:  # noqa: BLE001
        notice = f"Stable launcher activation notice unavailable: {exc}"
    _emit_upgrade_advisory(notice)


def _emit_deferred_activation_notice(log_path: Path | None) -> None:
    """Format and emit the deferred helper log location best-effort."""
    from vibe.upgrade import format_deferred_activation_log

    try:
        notice = format_deferred_activation_log(log_path)
    except Exception as exc:  # noqa: BLE001
        notice = f"Deferred activation diagnostics unavailable: {exc}"
    _emit_upgrade_advisory(notice)


def cmd_skill(args) -> int:
    """List or load Skills through Avibe's live resolver."""

    from core.managed_skills import (
        catalog_page,
        load_skill,
        render_skill_content,
        resolve_skills,
    )
    from core.skill_observability import finish_cli_catalog, finish_cli_load

    if args.skill_command == "list":
        resolved = []
        observation_error = "internal_error"
        try:
            resolved = resolve_skills()
            entries, next_page = catalog_page(resolved, args.page)
            pagination = {
                "page": args.page,
                "returned": len(entries),
                "has_more": next_page is not None,
                "next_page": next_page,
            }
            if next_page is not None:
                pagination["next_command"] = f"vibe skill list --page {next_page}"
            _print_cli_payload(
                "skills",
                skills=[{"name": skill.name, "description": skill.description} for skill in entries],
                pagination=pagination,
            )
            observation_error = None
            return 0
        except ValueError:
            observation_error = "invalid_page"
            _print_task_error(
                TaskCliError("--page must be a positive integer", code="invalid_pagination"),
                help_command="vibe skill list --help",
            )
            return 1
        except BrokenPipeError:
            observation_error = "output_interrupted"
            raise
        finally:
            finish_cli_catalog(resolved, args.page, observation_error)

    if args.skill_command == "load":
        # Each name is loaded, printed, and observed on its own, in the order given:
        # an unknown name fails the command without hiding the Skills that did load.
        names = list(dict.fromkeys(args.names))
        started_at = time.monotonic()
        try:
            allowed = resolve_skills()
        except BaseException:
            for name in names:
                finish_cli_load(name, None, started_at, "internal_error")
            raise
        missing: list[str] = []
        for name in names:
            started_at = time.monotonic()
            skill = None
            observation_error = "internal_error"
            try:
                skill = next((entry for entry in allowed if entry.name == name), None)
                if skill is None:
                    observation_error = "not_found"
                    missing.append(name)
                    continue
                loaded = load_skill(name, resolved_skills=allowed)
                if loaded is None:
                    observation_error = "unreadable_or_invalid"
                    missing.append(name)
                    continue
                skill = loaded
                print(render_skill_content(skill), flush=True)
                observation_error = None
            except BrokenPipeError:
                observation_error = "output_interrupted"
                raise
            finally:
                finish_cli_load(name, skill, started_at, observation_error)
        if missing:
            _print_task_error(
                TaskCliError(
                    f"Skill not found: {', '.join(missing)}",
                    code="skill_not_found",
                    hint="Load only names listed in the prompt or returned by `vibe skill list`.",
                    details={"missing": missing, "loaded": [name for name in names if name not in missing]},
                ),
                help_command="vibe skill list",
            )
            return 1
        return 0

    return 1


def _cmd_computer_js(args, caller_session_id: str, translate) -> int:
    """Evaluate in, or reset, the caller Session's persistent JavaScript kernel."""

    from core.computer_cli import translate_computer_error
    from vibe.internal_client import (
        InternalServerTimeout,
        InternalServerUnavailable,
        computer_js_eval_sync,
        computer_js_reset_sync,
    )

    help_command = f"vibe computer {args.computer_command} --help"
    try:
        if args.computer_command == "js-reset":
            response = computer_js_reset_sync(caller_session_id=caller_session_id)
        else:
            code = args.code
            if code.startswith("@"):
                source = Path(code[1:]).expanduser()
                try:
                    code = source.read_text(encoding="utf-8")
                except (OSError, UnicodeError) as exc:
                    raise TaskCliError(
                        translate("computer.cli.error.jsCodeFile", path=str(source), error=str(exc)),
                        code="computer_js_code_unreadable",
                        help_command=help_command,
                    ) from exc
            if not 1 <= args.timeout_ms <= 300000:
                raise TaskCliError(
                    translate("computer.cli.error.jsTimeoutRange"),
                    code="invalid_timeout",
                    help_command=help_command,
                )
            response = computer_js_eval_sync(
                caller_session_id=caller_session_id,
                code=code,
                timeout_ms=args.timeout_ms,
            )
    except InternalServerUnavailable as exc:
        raise TaskCliError(
            translate("computer.cli.error.serviceUnavailable", error=str(exc)),
            code="controller_unavailable",
            hint=translate("computer.cli.hint.serviceUnavailable"),
        ) from exc
    except InternalServerTimeout as exc:
        raise TaskCliError(
            translate("computer.cli.error.requestTimedOut", error=str(exc)),
            code="computer_use_timeout",
            hint=translate("computer.cli.hint.requestTimedOut"),
        ) from exc

    body = response.get("body")
    if not isinstance(body, dict) or not isinstance(body.get("ok"), bool):
        raise TaskCliError(
            translate("computer.cli.error.invalidResponse"),
            code="invalid_computer_use_response",
        )
    report = {key: value for key, value in body.items() if key not in {"ok", "error"}}
    if body["ok"]:
        kind = "computer_js_reset" if args.computer_command == "js-reset" else "computer_js"
        print(json.dumps(_cli_payload(kind, **report), ensure_ascii=False, indent=2))
        return 0
    error = body.get("error")
    if not isinstance(error, dict):
        error = {"code": "invalid_computer_use_response", "params": {}}
    code = str(error.get("code") or "computer_use_error")
    message = translate_computer_error(
        error,
        translate=translate,
        fallback=f"{error.get('name') or 'Error'}: {error.get('message') or code}",
    )
    raise TaskCliError(
        translate("computer.cli.error.jsFailed", error=message),
        code=code,
        details={"error": error, **report},
        help_command=help_command,
    )


def cmd_computer(args) -> int:
    """Run one Controller-owned Computer Use operation for the active Turn."""

    from core.computer_cli import (
        ComputerCliError,
        build_driver_arguments,
        format_human_result,
        prepare_arguments_for_output,
        translate_computer_error,
        tool_for_command,
        write_screenshot,
    )
    from vibe.internal_client import (
        InternalServerTimeout,
        InternalServerUnavailable,
        computer_use_sync,
    )

    # Computer Use reports keyed errors; the CLI renders each key's English entry.
    translate = i18n_t

    caller_context = caller_context_from_env()
    caller_session_id = _default_session_id_from_caller(caller_context)
    if not caller_session_id:
        raise TaskCliError(
            translate("computer.cli.error.missingCallerSession"),
            code="missing_caller_session",
            hint=translate("computer.cli.hint.missingCallerSession"),
            help_command="vibe computer --help",
        )
    if args.computer_command == "run":
        from vibe.computer_script_runner import (
            ComputerScriptRunnerError,
            run_computer_script,
        )

        try:
            result = run_computer_script(
                caller_session_id=caller_session_id,
                script_file=args.file,
                arg_values=args.arg,
            )
        except ComputerScriptRunnerError as exc:
            params = dict(exc.params)
            if exc.structured_error is not None:
                params["error"] = translate_computer_error(
                    exc.structured_error,
                    translate=translate,
                    fallback=str(params.get("error") or ""),
                )
            raise TaskCliError(
                translate(exc.key, **params),
                code=exc.code,
                details=exc.details,
                help_command="vibe computer run --help",
            ) from exc
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    if args.computer_command in {"js", "js-reset"}:
        return _cmd_computer_js(args, caller_session_id, translate)
    if args.computer_command == "observe":
        command_path = ("observe", args.computer_observe_command)
    elif args.computer_command == "clipboard":
        command_path = ("clipboard", args.computer_clipboard_command)
    else:
        command_path = (args.computer_command,)

    try:
        tool = tool_for_command(command_path)
        if args.output and tool not in {"get_window_state", "zoom"}:
            raise ComputerCliError("computer.cli.error.outputUnsupported")
        arguments = build_driver_arguments(args.args_json, args.arg)
        arguments = prepare_arguments_for_output(tool, arguments, args.output)
        response = computer_use_sync(
            caller_session_id=caller_session_id,
            tool=tool,
            arguments=arguments,
        )
    except ComputerCliError as exc:
        raise TaskCliError(
            i18n_t(exc.key, **exc.params),
            code="invalid_computer_use_arguments",
            hint=translate("computer.cli.hint.invalidArguments"),
            help_command="vibe computer --help",
        ) from exc
    except InternalServerUnavailable as exc:
        raise TaskCliError(
            translate("computer.cli.error.serviceUnavailable", error=str(exc)),
            code="controller_unavailable",
            hint=translate("computer.cli.hint.serviceUnavailable"),
        ) from exc
    except InternalServerTimeout as exc:
        raise TaskCliError(
            translate("computer.cli.error.requestTimedOut", error=str(exc)),
            code="computer_use_timeout",
            hint=translate("computer.cli.hint.requestTimedOut"),
        ) from exc

    body = response.get("body")
    if not isinstance(body, dict):
        raise TaskCliError(
            translate("computer.cli.error.invalidResponse"),
            code="invalid_computer_use_response",
        )
    result = body.get("result")
    if not isinstance(result, dict):
        code = str(body.get("error") or "computer_use_error")
        error = {
            "code": code,
            "params": body.get("params")
            if isinstance(body.get("params"), dict)
            else {},
        }
        message = translate_computer_error(
            error,
            translate=translate,
        )
        if args.json:
            print(json.dumps(body, ensure_ascii=False, sort_keys=True))
        else:
            print(translate("computer.cli.result.error", code=code, message=message))
        return 1

    if result.get("isError") is True:
        if args.json:
            print(json.dumps(body, ensure_ascii=False, sort_keys=True))
        else:
            print(format_human_result(tool, result, translate=translate))
        return 1

    try:
        screenshot_path = write_screenshot(tool, result, args.output)
    except ComputerCliError as exc:
        raise TaskCliError(
            i18n_t(exc.key, **exc.params),
            code="computer_use_screenshot_missing",
            help_command="vibe computer --help",
        ) from exc
    if screenshot_path:
        body["screenshot_path"] = screenshot_path
    if args.json:
        print(json.dumps(body, ensure_ascii=False, sort_keys=True))
    else:
        print(
            format_human_result(
                tool,
                result,
                output_path=screenshot_path,
                translate=translate,
            )
        )
    return 1 if result.get("isError") is True else 0


_PROMPT_RENDER_INPUT_ERRORS = {
    "invalidContext": "The context must be a JSON object containing only backend, agent_instructions and options.",
    "invalidBackend": "backend must be claude, codex or opencode.",
    "invalidField": "Invalid field type or missing required field: {field}",
    "unknownField": "Unknown field: {field}",
    "unreadableContext": "Cannot read the context file. Check its path and permissions.",
    "invalidJson": "The context file must contain valid UTF-8 JSON.",
}


def cmd_debug_request_preview(args) -> int:
    """Print only structural metadata and private artifact paths, never the prepared request."""
    from vibe.authorization import require_instance_role
    from vibe.internal_client import request_preview

    try:
        require_instance_role(None, "owner")
        response = asyncio.run(request_preview(args.session_id, context_seq=args.context_seq))
        if response["status_code"] != 200:
            print("Request preview failed; check Owner access, the Vibey Session and current model configuration.", file=sys.stderr)
            return 1
        payload = response["body"]
        # An allowlist makes future IPC payload growth unable to leak diagnostic contents to stdout.
        keys = (
            "kind", "status", "reason", "mode", "auth", "session_id", "context_seq", "requested_context_seq",
            "transition_required", "transition", "missing_tool_results", "wire_prepared", "body_bytes", "body_sha256",
            "artifact_dir", "manifest_path", "request_body_path",
        )
        print(json.dumps({key: payload[key] for key in keys if key in payload}, ensure_ascii=False, indent=2))
        return 0
    except Exception:
        print("Request preview unavailable; no model request was sent.", file=sys.stderr)
        return 1


def cmd_debug_prompt(args) -> int:
    """Export all authored sources, optionally with the production rendering."""

    if args.debug_command != "prompt" or args.prompt_debug_command != "export":
        return 1
    from core.prompt_studio_catalog import PromptRenderInputError, export_prompt_studio_catalog

    context_file = getattr(args, "context_file", None)
    context = None
    try:
        if context_file:
            try:
                raw = Path(context_file).read_text(encoding="utf-8")
            except OSError as exc:
                raise PromptRenderInputError("unreadableContext") from exc
            except UnicodeError as exc:
                raise PromptRenderInputError("invalidJson") from exc
            try:
                context = json.loads(raw)
            except ValueError as exc:
                raise PromptRenderInputError("invalidJson") from exc
            if not isinstance(context, dict):
                raise PromptRenderInputError("invalidContext")
        payload = export_prompt_studio_catalog(render_context=context)
    except PromptRenderInputError as exc:
        error = _PROMPT_RENDER_INPUT_ERRORS.get(exc.key, "Invalid prompt rendering input.").format(field=exc.field)
        print(f"Prompt export failed: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError):
        logger.debug("Prompt export failed", exc_info=True)
        error = "Cannot render the prompt sources. Check the sources and rendering inputs."
        print(f"Prompt export failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


#: ``--speed`` values: a Session's stored ``speed`` is ``"fast"`` or absent, which the CLI names ``standard``.
SESSION_SPEED_CHOICES = ("fast", "standard")


def _add_pagination_args(parser, *, help_command: str) -> None:
    parser.add_argument("--page", type=int, help="Page number to return. Defaults to 1.")
    parser.add_argument(
        "--limit",
        type=int,
        help=f"Rows per page. Defaults to {DEFAULT_PAGE_LIMIT}; values above {MAX_PAGE_LIMIT} read {MAX_PAGE_LIMIT}.",
    )
    parser.error_help_command = help_command


def _add_brief_arg(parser, *, list_command: str) -> None:
    parser.add_argument(
        "--brief",
        action="store_true",
        help=f"Print only the compact row that '{list_command}' prints for this record",
    )


def _add_vault_approval_wait_args(parser, *, default_seconds: int = DEFAULT_VAULT_APPROVAL_WAIT_SECONDS) -> None:
    parser.add_argument(
        "--approval-wait",
        type=_non_negative_float,
        metavar="SECONDS",
        help=(
            "Wait this many seconds for a protected approval before returning approval_wait_timeout "
            f"(default {default_seconds})."
        ),
    )
    parser.add_argument(
        "--no-approval-wait",
        action="store_true",
        help="Return approval_required immediately instead of waiting for browser approval.",
    )


def _page_request_from_args(args, *, help_command: str) -> PageRequest:
    """One page of a CLI list. A ``--limit`` above the maximum reads the maximum.

    Asking for more rows than one page holds is not a different decision, so it is
    served rather than refused; the response's ``pagination.limit`` reports the
    limit actually used, and ``next_command`` continues from there.
    """

    limit = getattr(args, "limit", None)
    if limit is not None:
        limit = min(limit, MAX_PAGE_LIMIT)
    try:
        return make_page_request(page=getattr(args, "page", None), limit=limit)
    except ValueError as exc:
        raise TaskCliError(str(exc), code="invalid_pagination", help_command=help_command) from exc


def _add_optional_arg(parts: list[str], flag: str, value: object) -> None:
    if value is not None and value != "":
        parts.extend([flag, str(value)])


def _next_command(parts: list[str], page_result) -> str | None:
    if page_result.next_page is None:
        return None
    command = [*parts, "--page", str(page_result.next_page), "--limit", str(page_result.limit)]
    return shlex.join(command)


def _paginated_fields(page_result, *, command: list[str], include_next_command: bool = True) -> dict:
    page_payload = pagination_payload(
        page_result,
        next_command=_next_command(command, page_result) if include_next_command else None,
    )
    fields = {"pagination": page_payload}
    # ``next_command`` is the continuation whenever the command can be replayed;
    # only a page it cannot name (SQL piped on stdin) needs telling how to go on.
    if page_payload["has_more"] and "next_command" not in page_payload:
        fields["message"] = "More records are available. Add --page to continue."
    return fields


def _definition_list_payload(
    page_result,
    *,
    payload_for_item,
    command: list[str],
    scope: "SessionListScope",
) -> dict:
    item_payloads = [payload_for_item(item) for item in page_result.items]
    return _cli_payload(
        "run_definitions",
        **scope.payload(),
        definitions=item_payloads,
        **_paginated_fields(page_result, command=command),
    )


def _print_definition_list_payload(
    page_result,
    *,
    payload_for_item,
    command: list[str],
    scope: "SessionListScope",
) -> None:
    print(
        _json_text(
            _definition_list_payload(
                page_result,
                payload_for_item=payload_for_item,
                command=command,
                scope=scope,
            ),
            stream=sys.stdout,
        )
    )


def _definition_payload(definition, *, warnings: Optional[list[dict]] = None) -> dict:
    return _cli_payload("run_definition", definition=definition, **({"warnings": warnings} if warnings else {}))


def _print_definition_payload(definition, *, warnings: Optional[list[dict]] = None) -> None:
    print(_json_text(_definition_payload(definition, warnings=warnings), stream=sys.stdout))


class _ServiceInvocation(NamedTuple):
    """One service-owned command's own inputs, and the warm stores lent to it.

    Passed explicitly because the controller serves concurrent invocations: its
    process environment, working directory and store factories describe the
    service, never the caller. ``cwd`` is empty when the invoking shell's
    directory no longer exists.
    """

    caller_env: Mapping[str, str]
    cwd: str
    stores: Any
    #: The invoking user's home, present only when a ``--cwd`` starts with ``~``.
    home: Optional[str] = None


def _control_arguments(operation: str, args) -> dict[str, Any]:
    """Parsed arguments plus the inputs only this process can read."""

    arguments = {
        key: (repr(value) if isinstance(value, float) and not math.isfinite(value) else value)
        for key, value in vars(args).items()
    }
    if "message_file" in arguments:
        materialized = _materialize_message_file(args)
        if materialized is not None:
            arguments["message_file_input"] = materialized
    if operation == "task.add" and not arguments.get("timezone"):
        arguments["invocation_timezone"] = _default_timezone_name()
    home = _invocation_home(args)
    if home is not None:
        arguments["invocation_home"] = home
    return arguments


def _invocation_home(args) -> Optional[str]:
    """This user's home, for a ``--cwd`` that starts with ``~``; the service's is not it."""

    raw = getattr(args, "cwd", None)
    if not isinstance(raw, str) or Path(raw.strip()).parts[:1] != ("~",):
        return None
    home = os.path.expanduser("~")
    return None if home == "~" else home


def _control_command(operation: str, args) -> int:
    """Submit one named mutation to the running service; this process opens no SQLite."""
    from core.control_requests import (
        ADMISSION_SECONDS,
        EXECUTION_SECONDS,
        OPERATION_WAIT_SECONDS,
        failure,
        new_request,
    )
    from vibe import internal_client

    request = new_request(operation, _control_arguments(operation, args))
    wait = OPERATION_WAIT_SECONDS.get(operation, 0.0)
    # No response read bound where only the service knows how long its answer
    # may take; connecting stays bounded either way.
    timeout = None if wait is None else ADMISSION_SECONDS + wait + EXECUTION_SECONDS
    command = "vibe " + operation.replace(".", " ")
    try:
        response = internal_client.control_request_sync(request.to_payload(), timeout=timeout)
    except internal_client.InternalServerUnavailable:
        response = failure("service_unavailable", f"Avibe service unavailable; `{command}` not executed")
    except internal_client.InternalServerTimeout:
        response = failure(
            "execution_unknown", f"`{command}` may have been applied; its result could not be confirmed",
            execution="execution_unknown",
        )
    stream = sys.stdout if response["exit_code"] == 0 else sys.stderr
    print(_json_text(response["payload"], stream=stream), file=stream)
    return response["exit_code"]


def _parse_cli_time_filter(value: str | None, *, field_name: str, help_command: str) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    suffix = raw[-1].lower()
    amount = raw[:-1]
    units = {
        "s": "seconds",
        "m": "minutes",
        "h": "hours",
        "d": "days",
    }
    if suffix in units and amount.isdigit():
        delta = timedelta(**{units[suffix]: int(amount)})
        return (datetime.now(timezone.utc) - delta).isoformat()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TaskCliError(
            f"{field_name} must be an ISO timestamp or a relative value like 30m, 6h, or 7d",
            code="invalid_time_filter",
            help_command=help_command,
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _non_negative_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise argparse.ArgumentTypeError("must be finite")
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return parsed


def _notification_limit(value: str) -> int:
    parsed = _positive_int(value)
    if parsed > 100:
        raise argparse.ArgumentTypeError("must be <= 100")
    return parsed


def _task_examples_text() -> str:
    return dedent(
        """\
        Examples:
          vibe task add --cron '0 * * * *' --message 'Share the hourly summary.'
          vibe task update 12ab34cd56ef --cron '*/30 * * * *' --name 'Half-hour summary'
          vibe task run 12ab34cd56ef
          vibe task add --create-session --scope-id slack::channel::C123 --at '2026-03-31T09:00:00+08:00' --message-file briefing.md
        """
    )


def _task_add_examples_text() -> str:
    return dedent(
        """\
        A message task stores --message and sends it to the target Session on each run.
        A command task (--shell, or a command after '--') runs with no Agent turn.
        By default, a recurring command reports the second matching failure once; a one-shot
          reports its first failure. Reports go to --session-id or the creating Session.
          Only if that Session is absent or cannot accept the report does the user get a notice.
          Use --on-failure none to record failures without sending anything.
        Write cron weekdays as names (mon ... sun): numbers are rejected, because Avibe reads
          0 as Monday and crontab(5) reads it as Sunday.

        Examples:
          vibe task add --cron '0 9 * * mon-fri' --message 'Share the morning summary.'
          vibe task add --cron '0 3 * * *' --shell './scripts/sync.sh' --on-failure agent --message 'The sync failed. Diagnose it.'
        """
    )


def _task_update_examples_text() -> str:
    return dedent(
        """\
        Unspecified fields keep their values. A message task cannot become a command task, or
          the reverse, and --on-failure cannot change: remove the task and add a new one.
        A new future --at or --cron re-arms a consumed one-shot. Paused tasks stay paused.
        Write cron weekdays as names (mon ... sun); numbers are rejected.

        Examples:
          vibe task update 12ab34cd56ef --cron '0 9 * * mon-fri'
          vibe task update 12ab34cd56ef --name 'Morning summary' --message 'Send a shorter summary.'
          vibe task update 12ab34cd56ef --shell './scripts/sync.sh --verbose' --timeout 900
        """
    )


def _watch_examples_text() -> str:
    return dedent(
        """\
        Examples:
          vibe watch add --name 'Wait for export' --message 'The export finished. Inspect it and continue.' --shell 'python3 scripts/wait_for_export.py'
          vibe watch add --create-session --scope-id slack::channel::C123 --message 'The CI job finished. Inspect the result.' -- python3 scripts/wait_for_ci.py --build 42
          vibe watch list
          vibe watch show 12ab34cd56ef
          vibe watch pause 12ab34cd56ef
        """
    )


def _is_apple_silicon_host() -> bool:
    if platform.system().lower() != "darwin":
        return False
    try:
        result = subprocess.run(
            ["sysctl", "-n", "hw.optional.arm64"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        return platform.machine().lower() in {"arm64", "aarch64"}
    return (result.stdout or "").strip() == "1"


def _binary_architecture(path: str | None) -> str | None:
    if not path:
        return None
    resolved_path = str(Path(path).resolve())
    try:
        result = subprocess.run(
            ["file", "-b", resolved_path],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        return None
    output = (result.stdout or result.stderr or "").strip()
    return output or None


def _architecture_token(text: str | None) -> str | None:
    normalized = (text or "").lower()
    if "arm64" in normalized or "arm64e" in normalized or "aarch64" in normalized:
        return "arm64"
    if "x86_64" in normalized or "x86-64" in normalized or "amd64" in normalized:
        return "x86_64"
    return None


def _runtime_architecture_items(*, language: str = "en") -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    unknown_value = i18n_t("doctor.value.unknown", language)
    is_apple_silicon = _is_apple_silicon_host()
    host_arch = "Apple Silicon" if is_apple_silicon else platform.machine() or unknown_value
    python_arch = platform.machine() or unknown_value
    python_status = "warn" if is_apple_silicon and _architecture_token(python_arch) == "x86_64" else "pass"

    _add_doctor_item(
        items,
        python_status,
        i18n_t("doctor.item.pythonArchitecture", language, architecture=python_arch, executable=sys.executable),
    )
    if python_status == "warn":
        items[-1]["action"] = i18n_t("doctor.action.nativeArmPython", language)

    uv_path = shutil.which("uv")
    if uv_path:
        uv_arch_output = _binary_architecture(uv_path)
        uv_arch = _architecture_token(uv_arch_output) or "unknown"
        uv_display_arch = unknown_value if uv_arch == "unknown" else uv_arch
        uv_status = "warn" if is_apple_silicon and uv_arch in {"x86_64", "unknown"} else "pass"
        _add_doctor_item(
            items,
            uv_status,
            i18n_t("doctor.item.uvArchitecture", language, architecture=uv_display_arch, path=uv_path),
        )
        if is_apple_silicon and uv_arch == "x86_64":
            items[-1]["action"] = i18n_t("doctor.action.nativeArmUv", language)
        elif is_apple_silicon and uv_arch == "unknown":
            items[-1]["action"] = i18n_t("doctor.action.nativeUvWrapper", language)
    else:
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.uvMissing", language),
            i18n_t("doctor.action.uvMissing", language),
        )

    _add_doctor_item(
        items,
        "pass",
        i18n_t("doctor.item.hostArchitecture", language, architecture=host_arch),
    )
    return items


def _safe_resolve(path: Path) -> Path | None:
    try:
        return path.expanduser().resolve()
    except OSError:
        return None


def _path_points_to(path: Path, target: Path) -> bool:
    resolved_path = _safe_resolve(path)
    resolved_target = _safe_resolve(target)
    return resolved_path is not None and resolved_target is not None and resolved_path == resolved_target


def _home_migration_items(*, language: str = "en") -> list[dict]:
    items: list[dict] = []
    explicit_home = os.environ.get(paths.AVIBE_HOME_ENV)
    if explicit_home:
        _add_doctor_item(
            items,
            "pass",
            i18n_t(
                "doctor.item.explicitHome",
                language,
                path=Path(explicit_home).expanduser(),
            ),
            code="runtime.explicit_home",
        )
        return items

    avibe_home = Path.home() / paths.AVIBE_HOME_DIRNAME
    legacy_home = Path.home() / paths.LEGACY_HOME_DIRNAME
    avibe_present = avibe_home.exists() or avibe_home.is_symlink()
    legacy_present = legacy_home.exists() or legacy_home.is_symlink()

    if not avibe_present and not legacy_present:
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.homeReady", language, path=avibe_home),
            code="runtime.home_ready",
        )
        return items

    if avibe_present:
        if legacy_home.is_symlink() and _path_points_to(legacy_home, avibe_home):
            _add_doctor_item(
                items,
                "pass",
                i18n_t(
                    "doctor.item.legacyHomeLinkHealthy",
                    language,
                    legacy_path=legacy_home,
                    active_path=avibe_home,
                ),
                code="runtime.legacy_home_link_ok",
            )
        elif not legacy_present:
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.legacyHomeLinkMissing", language, path=legacy_home),
                i18n_t("doctor.action.homeMigrationCreateLink", language),
                code="runtime.legacy_home_link_missing",
                repair_target="home-migration",
                repair_risk="low",
            )
        elif legacy_home.is_symlink():
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.legacyHomeLinkWrong", language, path=legacy_home),
                i18n_t("doctor.action.homeMigrationRecreateLink", language),
                code="runtime.legacy_home_link_wrong",
                repair_target="home-migration",
                repair_risk="low",
            )
        else:
            _add_doctor_item(
                items,
                "fail",
                i18n_t(
                    "doctor.item.homeConflict",
                    language,
                    active_path=avibe_home,
                    legacy_path=legacy_home,
                ),
                i18n_t("doctor.action.homeConflict", language),
                code="runtime.home_conflict",
            )
        return items

    if legacy_home.is_symlink():
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.legacyHomeWithoutCanonical", language, active_path=avibe_home),
            i18n_t("doctor.action.legacyHomeWithoutCanonical", language),
            code="runtime.legacy_home_symlink_without_canonical",
        )
        return items

    _add_doctor_item(
        items,
        "warn",
        i18n_t("doctor.item.legacyHomeUnmigrated", language, path=legacy_home),
        i18n_t("doctor.action.homeMigration", language),
        code="runtime.legacy_home_unmigrated",
        repair_target="home-migration",
        repair_risk="low",
    )
    return items


def _tool_family_from_text(text: str | None) -> str | None:
    candidates = [text] if text else []
    try:
        candidates.extend(shlex.split(text or "", posix=(os.name != "nt")))
    except ValueError:
        pass

    for candidate in candidates:
        normalized = (candidate or "").replace("\\", "/").lower()
        for package_name in (PACKAGE_NAME, LEGACY_PACKAGE_NAME):
            if f"/tools/{package_name}/" in normalized:
                return package_name
        if not candidate or not any(separator in candidate for separator in ("/", "\\")):
            continue
        resolved = _safe_resolve(Path(candidate))
        normalized_resolved = str(resolved or "").replace("\\", "/").lower()
        for package_name in (PACKAGE_NAME, LEGACY_PACKAGE_NAME):
            if f"/tools/{package_name}/" in normalized_resolved:
                return package_name
    return None


def _current_cli_install_family() -> str | None:
    candidates = [
        sys.executable,
        os.environ.get(CURRENT_VIBE_EXECUTABLE_ENV),
        *(str(path) for path in _path_entries_for_executable("vibe")[:1]),
    ]
    for candidate in candidates:
        family = _tool_family_from_text(candidate)
        if family:
            return family
    return None


def _launcher_command(launcher: Path | str, *args: str) -> str:
    """A pasteable command that runs ``launcher``, even from a path with spaces."""

    return shlex.join([str(launcher), *args])


def _service_generation_items(*, language: str = "en") -> list[dict]:
    """Warn when the running service is older than the last activated install."""
    from vibe import runtime
    from vibe.upgrade import generation_downgrade, process_generation

    items: list[dict] = []
    owner_pid = runtime.resolve_service_owner_pid(include_starting=False)
    downgrade = generation_downgrade(process_generation(owner_pid)) if owner_pid else None
    if downgrade is None:
        return items
    _add_doctor_item(
        items,
        "warn",
        i18n_t(
            "doctor.item.serviceGenerationBehind",
            language,
            version=downgrade.version,
            generation=downgrade.generation,
            activatedVersion=downgrade.activated.version,
            activatedGeneration=downgrade.activated.generation,
        ),
        i18n_t(
            "doctor.action.serviceGenerationBehind",
            language,
            restartCommand=_launcher_command(downgrade.activated.launcher, "restart"),
        ),
        code="runtime.service_generation_behind",
        generation_downgrade=downgrade.as_dict(),
    )
    return items


def _service_install_family_items(*, language: str = "en", detect_extra_processes: bool = True) -> list[dict]:
    from vibe import runtime

    items: list[dict] = []
    current_family = _current_cli_install_family()
    owner_pid = runtime.resolve_service_owner_pid(include_starting=False)
    service_pids = [pid for pid in [owner_pid] if pid]
    if detect_extra_processes:
        service_pids.extend(runtime.extra_service_process_pids(owner_pid=owner_pid))

    stale_pids: list[int] = []
    for pid in sorted(set(service_pids)):
        command = runtime.get_process_command(pid)
        service_family = _tool_family_from_text(command)
        if current_family == PACKAGE_NAME and service_family == LEGACY_PACKAGE_NAME:
            stale_pids.append(pid)

    if stale_pids:
        _add_doctor_item(
            items,
            "warn",
            i18n_t(
                "doctor.item.staleInstallProcess",
                language,
                pids=",".join(map(str, stale_pids)),
            ),
            i18n_t("doctor.action.staleInstallRuntime", language),
            code="runtime.stale_install_process",
            repair_target="stale-install-runtime",
            repair_risk="medium",
        )
    elif owner_pid and current_family:
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.installMismatchNone", language, pid=owner_pid),
        )
    elif owner_pid:
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.installMismatchSkipped", language, pid=owner_pid),
        )
    else:
        _add_doctor_item(items, "pass", i18n_t("doctor.item.installMismatchAbsent", language))
    return items


def _restart_status_is_stale(payload: dict, path: Path) -> bool:
    from vibe.upgrade import restart_record_is_pending

    try:
        state = RestartState(payload.get("state"))
    except (TypeError, ValueError):
        return False

    if state.retention == "seed":
        return not restart_record_is_pending(payload, path, grace_seconds=DOCTOR_RESTART_SEED_GRACE_SECONDS)

    if state.retention == "result":
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            return False
        return age > DOCTOR_RESTART_RESULT_RETENTION_SECONDS
    return False


def _restart_failure_summary(payload: dict, language: str) -> str:
    """Describe a recorded restart failure on the single line doctor prints.

    Why it failed is the entire value of the item, so the recorded error is
    carried through rather than summarized away, with its whitespace collapsed
    because the report prints one line per item.
    """

    raw_state = payload.get("state") or RestartState.UNKNOWN.value
    pairs = (
        (
            "doctor.value.restartSummaryState",
            _doctor_display_value(raw_state, "restart_state", language),
        ),
        (
            "doctor.value.restartSummaryError",
            " ".join(str(payload.get("error") or "").split()),
        ),
        ("doctor.value.restartSummaryTrigger", payload.get("trigger")),
        ("doctor.value.restartSummaryJobId", payload.get("job_id")),
        ("doctor.value.restartSummaryLog", payload.get("log_path")),
    )
    return " ".join(i18n_t(key, language, value=value) for key, value in pairs if value)


def _restart_state_items(*, language: str = "en") -> list[dict]:
    from vibe import runtime

    items: list[dict] = []
    restart_path = runtime.get_restart_status_path()
    payload = runtime.read_json(restart_path) or {}
    if not payload:
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.restartStateAbsent", language),
            code="runtime.restart_state_absent",
        )
        return items

    # Both clauses are read now, from what is on disk and what is running now.
    # Nothing here asks what was true at some earlier moment, which is the whole
    # design: an earlier version of this decided downtime from a liveness snapshot
    # the supervisor had stamped into the record, and every interleaving between
    # taking that snapshot and acting on it was a way to get the answer wrong. A
    # rule with no remembered observation in it has no such window.
    #
    # The cost is bounded and in the safe direction. A restart that failed without
    # stopping the old service -- the spawn path never stops anything -- leaves a
    # record that outlives its relevance, so after that service is later stopped on
    # purpose this reports a failure that is history. Both halves of the sentence
    # are still true, and `vibe start` ends it. Suppressing it instead would mean
    # trusting a remembered snapshot to stay true, and for a diagnostic the
    # asymmetry decides it: a stale `fail` is a true statement with a self-clearing
    # next step, while a wrong `pass` is the eight-day silent outage in #1567
    # sitting behind a green health check.
    #
    # Note what the action must not say, which is the original defect: never offer
    # the marker-deleting repair here. The reader may be genuinely down, and that
    # command both destroys the only record of why and makes doctor pass again --
    # an operator following it would silence their own health check.
    #
    # This has to be read before the staleness branch below, because terminal
    # metadata goes stale after DOCTOR_RESTART_RESULT_RETENTION_SECONDS, and that
    # branch offers a repair that deletes the marker -- on a still-down instance,
    # the reason it is down.
    #
    # Liveness asks `verified_service_running`, never the broader
    # `service_process_running`. The broad one reports whatever occupies this data
    # dir, which is the right question for refusing a second start and the wrong
    # one here: a pid reserved by a process that never acquired the lock is the
    # wreckage of a failed start, not a recovery, and reading it as one would
    # suppress the very failure it came from. Nor does holding the lock make a
    # process a service, because the lock is taken before the database is
    # migrated -- the generation that hung mid-migration in #1567 held it for
    # eight days -- so the owner also requires the holder's own published start.
    #
    # What that leaves the reader is a process `start_service` refuses to start
    # past, because it asks the broad question -- so the action has to cover it,
    # and `_service_lifecycle_items` cannot be the one to do that here: its
    # extra-process item is behind `--deep` and the default run is exactly where a
    # reader of this lands.
    #
    # Which is the whole discipline for the text below. Every sentence of procedure
    # is a claim about control flow this item does not own, and each one is
    # separately falsifiable: earlier revisions deferred to an item that is not
    # rendered by default, and then told the reader to start again after a repair
    # that starts the service itself. So it names each command once, in order, and
    # says the one thing the reader cannot see -- that the repair brings the
    # service up -- because that is what stops them from running start twice and
    # reading `ServiceAlreadyRunningError` as a failed recovery.
    #
    # The occupier decides which command, and only one of them can be prescribed
    # blind: `duplicate-service-processes` stops what the scan sees beside the lock
    # owner, so it reaches a holder whose record answers no pid and skips one that
    # answers its own -- and a holder stuck mid-startup is exactly the second kind.
    # `vibe stop` is what covers that one. Anything beyond naming both is a
    # prediction, and the commands report their own outcomes.
    if payload.get("ok") is False and not runtime.verified_service_running():
        _add_doctor_item(
            items,
            "fail",
            i18n_t(
                "doctor.item.restartFailed",
                language,
                summary=_restart_failure_summary(payload, language),
            ),
            i18n_t("doctor.action.restartFailed", language),
            code="runtime.restart_failed",
        )
        return items

    if _restart_status_is_stale(payload, restart_path):
        state = payload.get("state") or "unknown"
        _add_doctor_item(
            items,
            "warn",
            i18n_t(
                "doctor.item.staleRestartState",
                language,
                state=_doctor_display_value(state, "restart_state", language),
            ),
            i18n_t("doctor.action.staleRestartState", language),
            code="runtime.stale_restart_state",
            repair_target="stale-restart-state",
            repair_risk="low",
            restart_state=state,
        )
    else:
        state = payload.get("state") or "unknown"
        _add_doctor_item(
            items,
            "pass",
            i18n_t(
                "doctor.item.restartStateCurrent",
                language,
                state=_doctor_display_value(state, "restart_state", language),
            ),
            restart_state=state,
        )
    return items


def _service_lifecycle_items(*, language: str = "en", detect_extra_processes: bool = True) -> list[dict]:
    from vibe import runtime

    items: list[dict] = []
    missing_value = i18n_t("doctor.value.missing", language)
    pid_path = paths.get_runtime_pid_path()
    recorded_pid: int | None = None
    try:
        recorded_pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        recorded_pid = None

    owner_pid = runtime.resolve_service_owner_pid(include_starting=False)
    lock_holder_pid = runtime.service_lock_holder_pid()
    status = runtime.read_status()
    status_pid = status.get("service_pid")

    if owner_pid:
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.serviceLockOwner", language, pid=owner_pid),
            code="runtime.service_lock_owner",
        )
    elif lock_holder_pid:
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.serviceLockUnverified", language, pid=lock_holder_pid),
            i18n_t("doctor.action.serviceLockUnverified", language),
            code="runtime.unverified_service_lock",
        )
    else:
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.serviceLockFree", language),
            code="runtime.service_lock_free",
        )

    if owner_pid and recorded_pid != owner_pid:
        _add_doctor_item(
            items,
            "warn",
            i18n_t(
                "doctor.item.servicePidfileMismatch",
                language,
                pidfile=recorded_pid or missing_value,
                owner=owner_pid,
            ),
            i18n_t("doctor.action.servicePidfileMismatch", language),
            code="runtime.service_pidfile_mismatch",
        )
    elif recorded_pid:
        _add_doctor_item(items, "pass", i18n_t("doctor.item.servicePidfile", language, pid=recorded_pid))
    else:
        _add_doctor_item(items, "pass", i18n_t("doctor.item.servicePidfileAbsent", language))

    if owner_pid and status_pid != owner_pid:
        _add_doctor_item(
            items,
            "warn",
            i18n_t(
                "doctor.item.statusPidMismatch",
                language,
                status=status_pid or missing_value,
                owner=owner_pid,
            ),
            i18n_t("doctor.action.statusPidMismatch", language),
            code="runtime.status_pid_mismatch",
        )
    elif status_pid:
        _add_doctor_item(items, "pass", i18n_t("doctor.item.statusPid", language, pid=status_pid))
    else:
        _add_doctor_item(items, "pass", i18n_t("doctor.item.statusPidAbsent", language))

    if detect_extra_processes:
        extra_service_pids = runtime.extra_service_process_pids(owner_pid=owner_pid)
        unverified_service_pids = runtime.extra_service_process_pids(
            owner_pid=owner_pid,
            include_unverified=True,
        )
        unverified_service_pids = [pid for pid in unverified_service_pids if pid not in set(extra_service_pids)]
        if extra_service_pids:
            _add_doctor_item(
                items,
                "warn",
                i18n_t(
                    "doctor.item.extraServiceProcess",
                    language,
                    pids=",".join(map(str, extra_service_pids)),
                ),
                i18n_t("doctor.action.duplicateServiceProcesses", language),
                code="runtime.extra_service_process",
                repair_target="duplicate-service-processes",
                repair_risk="medium",
            )
        elif unverified_service_pids:
            _add_doctor_item(
                items,
                "warn",
                i18n_t(
                    "doctor.item.unverifiedServiceProcess",
                    language,
                    pids=",".join(map(str, unverified_service_pids)),
                ),
                i18n_t("doctor.action.unverifiedServiceProcess", language),
                code="runtime.unverified_service_process",
            )
        else:
            _add_doctor_item(items, "pass", i18n_t("doctor.item.noExtraServiceProcess", language))
    else:
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.deepScanSkipped", language),
            i18n_t("doctor.action.deepScanSkipped", language),
            code="runtime.deep_service_process_scan_skipped",
        )

    return items


def _show_git_checkpoint_items(*, language: str = "en") -> list[dict]:
    from vibe import runtime

    try:
        if runtime.resolve_service_owner_pid(include_starting=False):
            from core.show_git import show_git_checkpointing_active

            available = show_git_checkpointing_active()
        else:
            from core.git_binary import resolve_git

            available = resolve_git() is not None
    except Exception:
        available = False
    if available:
        return []
    return [
        {
            "status": "warn",
            "message": i18n_t("doctor.item.showGitUnavailable", language),
            "code": "runtime.show_git_unavailable",
        }
    ]


def _scheduled_task_weekday_items(*, language: str = "en") -> list[dict]:
    """Warn about stored cron tasks whose numeric weekday may fire a day off intent."""
    from core.cron_weekday import ambiguous_weekday_field

    if not paths.get_sqlite_state_path().exists():
        return []
    try:
        with _definition_read_store() as store:
            rows = store.list_scheduled_tasks()
    except Exception:
        logger.debug("Skipping cron weekday doctor check", exc_info=True)
        return []
    affected = [
        {"id": row["id"], "name": row.get("name"), "cron": row["cron"]}
        for row in rows
        if row.get("schedule_type") == "cron"
        and row.get("cron")
        and not row.get("retired_at")
        and ambiguous_weekday_field(row["cron"]) is not None
    ]
    if not affected:
        return []
    return [
        {
            "status": "warn",
            "message": i18n_t(
                "doctor.item.cronNumericWeekday",
                language,
                count=len(affected),
                tasks=", ".join(f"{item['id']} ({item['cron']})" for item in affected),
            ),
            "action": i18n_t("doctor.action.cronNumericWeekday", language),
            "code": "runtime.cron_numeric_weekday",
            "tasks": affected,
        }
    ]


def _remote_examples_text() -> str:
    return dedent(
        """\
        Examples:
          vibe remote
          vibe remote status
          vibe remote start
          vibe remote stop
          vibe remote pair vrp_abc123
          vibe remote rebind
        """
    )


def _remote_pair_examples_text() -> str:
    return dedent(
        """\
        Guidance:
          Use this when avibe.bot has given you a pairing key.
          To bind a computer again, or to bind it to another account, use
          `vibe remote rebind`; it needs no key.
          For the guided setup flow, run `vibe remote`.
          Without a key, the CLI resumes a recoverable local pairing, or prompts if none is pending.
          To replace an uncertain pending attempt, explicitly supply a fresh key and the same backend URL.
          Pairing saves the binding and starts the tunnel. On a computer that was already
          bound it replaces that binding. If the address stays the same, devices that are
          signed in reconnect by themselves; if it changes, open the new address on them.
          If remote access was off there, it stays off.
          A pairing key works once. If it fails, a new one is needed.

        Examples:
          vibe remote
          vibe remote pair vrp_abc123
          vibe remote pair --device-name "Mac Studio"
          vibe remote pair --backend-url https://avibe.bot
        """
    )


def _remote_rebind_help_text() -> str:
    return dedent(
        """\
        What it does depends on the state of this computer:
          bound         Explains "Bind remote access again", which is done in a browser,
                        and offers "Bind as a new computer" here.
          refused       The same. avibe.bot refusing the binding does not say whether the
                        Avibe was deleted or bound from another computer.
          not bound     Binds this computer: prints a link, waits for it to be approved
                        on avibe.bot, then shows the account and the domain and asks
                        you to accept them.
          unfinished    Continues the earlier attempt or reset. It never starts a
                        second one.

        Bind remote access again (browser)
          For the Avibe this computer is bound to now. Open Avibe at this computer's own
          address and go to Devices. On a server with no browser, forward the port from
          your own computer and open it there (5123 unless you changed the port):
              ssh -L 5123:127.0.0.1:5123 <user>@<this-server>
              http://127.0.0.1:5123
          After binding again, devices that are signed in reconnect by themselves.
          Pages open on this computer are not affected. It does not change the
          tunnel credential.
          If someone may have copied this computer's Avibe data as a whole, delete this
          Avibe at avibe.bot, bind it again, then take your name back.

        Bind as a new computer (this command)
          Deletes this computer's Avibe on avibe.bot first; its name stays with the
          account that owns it for 30 days. Then binds this computer as a new one, to
          the account you sign in with next. Everything on this computer is kept. If
          avibe.bot no longer accepts this computer's key, nothing is deleted there,
          and the command asks separately whether to clear this computer only. It
          lists what is lost and asks first.

        Taking the old name back
          A name given up is kept for the account that had it for 30 days. An Avibe
          gives it up when it is deleted on avibe.bot (by Unbind, by Bind as a new
          computer, or on avibe.bot itself) or when its domain is changed, not when
          only this computer is cleared.
          To use it again, choose it at the naming step on avibe.bot, signed in with
          that account, or later in Devices, under "Change the domain". avibe.bot
          decides whether the name can be taken.

        Examples:
          vibe remote rebind
        """
    )


def _show_examples_text() -> str:
    return dedent(
        """\
        Each Agent Session has one Show Page, served through the Web UI or the Avibe Cloud tunnel.
        Visibility: private is the signed-in /show/<session-id>/ URL; public is an unauthenticated
          /p/<share-id>/ URL; offline revokes URL access and keeps the local files.
        Public Show Page links automatically return agent-readable Markdown to Agents and
          command-line clients. For an authorized private read, send Accept: text/markdown.

        Examples:
          vibe show path
          vibe show update --visibility public
          vibe show annotate --on --mode screenshot
        """
    )


def _show_path_examples_text() -> str:
    return dedent(
        """\
        Returns the directory where the agent should write a React/Vite Show Page.
        The directory is created if needed. On first creation, Avibe writes src/App.tsx,
        src/styles.css, index.html, and a sample api/health.ts handler.

        First-run workflow:
          1. Run: vibe show path --session-id sesk8m4q2p7x
          2. Write or update src/App.tsx in the returned path.
          3. Share the active URL if the command output includes one.
          4. Run `vibe show update --session-id sesk8m4q2p7x --visibility public` only when the user asks for a shareable public link.
        """
    )


def _show_status_examples_text() -> str:
    return dedent(
        """\
        Shows the current Show Page state without creating a new page.

        Fields include:
          path, visibility, active_url, private_url, public_url, share_id, offline, created_at, updated_at.
          JSON includes history.mode (managed or self-managed), history.checkpointing_active,
          and history.git_dir (Avibe's history directory, not the user's repository).
        """
    )


def _show_update_examples_text() -> str:
    return dedent(
        """\
        Change the current Show Page state.

        Examples:
          vibe show update --session-id sesk8m4q2p7x --visibility public
          vibe show update --session-id sesk8m4q2p7x --share-id q3-roadmap
          vibe show update --session-id sesk8m4q2p7x --visibility private
          vibe show update --session-id sesk8m4q2p7x --visibility offline
          vibe show update --session-id sesk8m4q2p7x --rotate-share

        Notes:
          private uses the authenticated /show/<session-id>/ URL.
          public uses a short /p/<share-id>/ URL and disables the private path.
          offline takes the page down without deleting local files.
          --share-id sets a custom /p/<share-id>/ suffix (3-64 chars, unique);
            allowed only while public, and it replaces the previous public URL.
          --rotate-share is allowed only while the page is public.
        """
    )


def _show_mark_examples_text() -> str:
    return dedent(
        """\
        Add an assistant-authored mark event to the session's Show Page event stream.
        The mark is also projected into the session transcript as an assistant message.

        Target should be a short mark id or selector understood by the Show Page, usually
        a value produced by @avibe/show-sdk's mark helpers.

        Examples:
          vibe show mark mark-default-summary --session-id sesk8m4q2p7x --message 'Review this summary.'
          vibe show mark summary --session-id sesk8m4q2p7x --scope default --message-file ./comment.txt
        """
    )


def _show_event_examples_text() -> str:
    return dedent(
        """\
        Record any Show Page event supported by the annotation layer.

        Examples:
          vibe show event --session-id sesk8m4q2p7x --type assistant.page.updated --event-json '{"summary":"Updated the plan."}'
          vibe show event --session-id sesk8m4q2p7x --event-json @./show-event.json
        """
    )


def _show_annotate_examples_text() -> str:
    return dedent(
        """\
        Control the annotation overlay through the Show Page event stream.
        Control events do not create transcript messages or dispatch Agent turns.

        Examples:
          vibe show annotate --session-id sesk8m4q2p7x --on
          vibe show annotate --session-id sesk8m4q2p7x --on --mode screenshot
          vibe show annotate --session-id sesk8m4q2p7x --mode smart
          vibe show annotate --session-id sesk8m4q2p7x --off
        """
    )


def _print_json(payload: dict) -> None:
    print(_json_text(payload, stream=sys.stdout))


def _watch_add_examples_text() -> str:
    return dedent(
        f"""\
        Waiter exit codes:
          0      one new event: start the follow-up Run
          {DEFAULT_RETRY_EXIT_CODE}     still waiting (any --retry-exit-code): rerun after --retry-delay
          {NO_EVENT_EXIT_CODE}     plus the stderr line '{NO_EVENT_MARKER}': quiet cycle, no Agent turn
          other  failure (124 = timed out): a follow-up Run, then the Watch stops
        A once Watch stops at its first event or quiet cycle; --forever re-arms after each.
        Exit 0 only for a new event: rapid repeats pause the Watch. A bare {NO_EVENT_EXIT_CODE} is a failure.

        Examples:
          vibe watch add --name export --message 'The export finished. Check it.' -- python3 wait_export.py
          vibe watch add --forever --timeout 0 --message 'The deploy changed.' --shell './wait_deploy.sh'
          vibe watch add --create-session --scope-id slack::channel::C123 --message 'Build done.' -- make build
        """
    )


def _agent_run_examples_text() -> str:
    return dedent(
        """\
        Failed, canceled, or interrupted runs still notify the sender.
        --no-reply rejects --sync and new/forked Sessions.
        --model, --reasoning-effort, --speed, --visible, --same-scope, --scope-id, and
          --close-after apply only to a new or forked Session.

        Examples:
          vibe agent run --session-id sesk8m4q2p7x --queue --message 'Update docs next.'
          vibe agent run --bot reviewer --no-reply --message 'Record this fact.'
        """
    )


def _hide_subcommands(subparsers, *names: str) -> None:
    """Keep internal subcommands runnable while leaving them out of help and usage.

    ``help=argparse.SUPPRESS`` on a subcommand is not honored by the help listing,
    which prints a literal ``==SUPPRESS==`` row and still names it in the choices.
    """

    subparsers._choices_actions = [  # type: ignore[attr-defined]
        action for action in subparsers._choices_actions if action.dest not in names  # type: ignore[attr-defined]
    ]
    subparsers.metavar = "{" + ",".join(action.dest for action in subparsers._choices_actions) + "}"  # type: ignore[attr-defined]


def _write_json(path, payload):
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _read_json(path):
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _pid_alive(pid):
    from vibe import runtime

    return runtime.pid_alive(pid)


def _in_ssh_session() -> bool:
    """Best-effort detection for SSH sessions."""
    return any(os.environ.get(key) for key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))


def _open_browser(url: str) -> bool:
    """Open a URL in the default browser (best effort).

    Returns True if a launch attempt was made successfully.
    """
    try:
        import webbrowser

        if webbrowser.open(url):
            return True
    except Exception:
        pass

    # Fallbacks for environments where webbrowser isn't configured.
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", url])
            return True
        if os.name == "nt":
            subprocess.Popen(["cmd", "/c", "start", "", url])
            return True
        if sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", url])
            return True
    except Exception:
        pass

    return False


def _default_config():
    # Single source of truth lives in ``core.services.settings`` so the CLI's
    # seed-on-first-run default and the UI's read-side default (GET /api/config
    # on a fresh install) can never drift apart.
    from core.services import settings as settings_service

    return settings_service.default_config()


def _ensure_config():
    # Routed through ``core.services.settings`` so the UI server, CLI, and
    # future internal RPC pick up the same config-file lifecycle. The
    # default-factory keeps the CLI-only "seed on first run" behavior.
    from core.services import settings as settings_service

    return settings_service.load_config(default_factory=_default_config)


def _write_status(state, detail=None):
    payload = {
        "state": state,
        "detail": detail,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _write_json(paths.get_runtime_status_path(), payload)


def _spawn_background(
    args,
    pid_path,
    stdout_name: str = "service_stdout.log",
    stderr_name: str = "service_stderr.log",
):
    from vibe import runtime

    return runtime.spawn_background(args, pid_path, stdout_name, stderr_name)


def _stop_process(pid_path):
    from vibe import runtime

    return runtime.stop_process(pid_path)


def _render_status():
    from vibe import runtime
    from core import device_channel_release
    from vibe.device_storage_state import current_state

    payload = json.loads(runtime.render_status())
    if device_channel_release.SHIPS_V1:
        payload['device_storage'] = current_state().localized('en')
    return json.dumps(payload)


def _default_timezone_name() -> str:
    from tzlocal import get_localzone_name

    try:
        return get_localzone_name()
    except Exception:
        tz = datetime.now().astimezone().tzinfo
        key = getattr(tz, "key", None)
        if key:
            return str(key)
    return "UTC"


def _resolve_message_input(args, *, help_command: str, example_command: str) -> str:
    message = (getattr(args, "message", None) or "").strip()
    message_file = getattr(args, "message_file", None)
    if message and message_file:
        raise TaskCliError(
            "use either --message or --message-file",
            code="conflicting_message_inputs",
            hint="Pass inline text with --message or load it from disk with --message-file, but not both.",
            help_command=help_command,
        )
    if message:
        return message
    if getattr(args, "message", None) is not None:
        raise TaskCliError(
            "message text cannot be empty",
            code="empty_message",
            hint="Provide non-empty text after --message, or use --message-file with a readable text file.",
            help_command=help_command,
        )
    if message_file:
        try:
            content = _read_message_file(args, message_file).strip()
        except OSError as exc:
            raise TaskCliError(
                f"failed to read message file: {exc}",
                code="message_file_read_failed",
                hint="Use --message-file with a readable UTF-8 text file.",
                example=f"{example_command} --message-file briefing.md",
                help_command=help_command,
                details={"message_file": message_file},
            ) from exc
        if not content:
            raise TaskCliError(
                "message file is empty",
                code="empty_message",
                hint="Put the message text in the file, or pass it directly with --message.",
                example=f"{example_command} --message 'Share the hourly summary.'",
                help_command=help_command,
                details={"message_file": message_file},
            )
        return content
    raise TaskCliError(
        "one of --message or --message-file is required",
        code="missing_message",
        hint="Pass inline text with --message or load it from disk with --message-file.",
        help_command=help_command,
    )


class _MaterializedInputError(Exception):
    """A non-OS read failure the invoking client met, re-raised where the command read."""


def _materialize_message_file(args) -> Optional[dict[str, str]]:
    """Prepare a nonempty file flag when no inline message was supplied.

    ``/dev/stdin``, ``/dev/fd/N`` and relative paths name this process's inputs,
    so preparation precedes service admission and mode checks. The service
    consumes the text or read failure only at the command's original read point.
    """

    path = getattr(args, "message_file", None)
    if getattr(args, "message", None) is not None or not path:
        return None
    try:
        return {"text": Path(path).read_text(encoding="utf-8")}
    except OSError as exc:
        return {"os_error": str(exc)}
    except Exception as exc:
        return {"error": str(exc)}


def _read_message_file(args, path: str) -> str:
    materialized = getattr(args, "message_file_input", None)
    if materialized is None:
        return Path(path).read_text(encoding="utf-8")
    if "os_error" in materialized:
        raise OSError(materialized["os_error"])
    if "error" in materialized:
        raise _MaterializedInputError(materialized["error"])
    return materialized["text"]


def _resolve_optional_message_input(
    args,
    *,
    help_command: str,
    example_command: str,
) -> Optional[str]:
    has_message = getattr(args, "message", None) is not None or getattr(args, "message_file", None) is not None
    if has_message:
        return _resolve_message_input(args, help_command=help_command, example_command=example_command)
    return None


def _normalize_run_at(value: str, timezone_name: str) -> str:
    dt = datetime.fromisoformat(value)
    tz = ZoneInfo(timezone_name)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    else:
        dt = dt.astimezone(tz)
    return dt.isoformat()


def _normalize_task_name(value: Optional[str], *, allow_none: bool = True) -> Optional[str]:
    if value is None:
        return None if allow_none else ""
    normalized = value.strip()
    if not normalized:
        raise TaskCliError(
            "task name cannot be empty",
            code="empty_task_name",
            hint="Pass a short non-empty name, or omit --name.",
        )
    return normalized


def _normalize_watch_name(value: Optional[str], *, help_command: str = "vibe watch add --help") -> Optional[str]:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        raise TaskCliError(
            "watch name cannot be empty",
            code="empty_watch_name",
            hint="Pass a short non-empty name, or omit --name.",
            help_command=help_command,
        )
    return normalized


def _invocation_directory(invocation_cwd: Optional[str], *, help_command: str) -> str:
    """The invoking shell's directory: the request's own, or this process's."""

    if invocation_cwd is None:
        return os.getcwd()
    if not invocation_cwd:
        raise TaskCliError("The invocation working directory is unavailable", code="cwd_not_found", help_command=help_command)
    return invocation_cwd


def _caller_home_path(value: str, invocation_home: Optional[str]) -> Optional[Path]:
    """``value`` with its leading ``~`` as the invoking user's home, else ``None``.

    Only the bare ``~`` is the caller's; ``~user`` keeps this host's expansion.
    """

    path = Path(value)
    if invocation_home is None or path.parts[:1] != ("~",):
        return None
    return Path(invocation_home, *path.parts[1:])


def _resolve_existing_cwd(
    value: str,
    *,
    help_command: str,
    code: str,
    label: str,
    invocation_cwd: Optional[str] = None,
    invocation_home: Optional[str] = None,
) -> str:
    path = _caller_home_path(value, invocation_home) or Path(value).expanduser()
    if not path.is_absolute():
        path = Path(_invocation_directory(invocation_cwd, help_command=help_command)) / path
    resolved = path.resolve()
    if not resolved.exists() or not resolved.is_dir():
        raise TaskCliError(
            f"{label} cwd does not exist: {value}",
            code=code,
            hint="Point --cwd to an existing directory, or omit it to use the invocation directory.",
            help_command=help_command,
            details={"cwd": value},
        )
    return str(resolved)


def _resolve_watch_cwd(
    value: Optional[str],
    *,
    help_command: str,
    default_to_invocation: bool = False,
    invocation_cwd: Optional[str] = None,
    invocation_home: Optional[str] = None,
) -> Optional[str]:
    if not value:
        return _invocation_directory(invocation_cwd, help_command=help_command) if default_to_invocation else None
    return _resolve_existing_cwd(
        value,
        help_command=help_command,
        code="invalid_watch_cwd",
        label="watch",
        invocation_cwd=invocation_cwd,
        invocation_home=invocation_home,
    )


def _validate_watch_timing(
    *,
    timeout_seconds: float,
    retry_delay_seconds: float,
    lifetime_timeout_seconds: float,
    help_command: str,
) -> None:
    if timeout_seconds < 0:
        raise TaskCliError(
            "--timeout must be >= 0",
            code="invalid_watch_timeout",
            hint="Use 0 for no per-cycle timeout, or a positive number of seconds.",
            help_command=help_command,
            details={"timeout": timeout_seconds},
        )
    if retry_delay_seconds < 0:
        raise TaskCliError(
            "--retry-delay must be >= 0",
            code="invalid_watch_retry_delay",
            hint="Use 0 to retry immediately, or a positive number of seconds.",
            help_command=help_command,
            details={"retry_delay": retry_delay_seconds},
        )
    if lifetime_timeout_seconds < 0:
        raise TaskCliError(
            "--lifetime-timeout must be >= 0",
            code="invalid_watch_lifetime_timeout",
            hint="Use 0 for no overall lifetime limit, or a positive number of seconds.",
            help_command=help_command,
            details={"lifetime_timeout": lifetime_timeout_seconds},
        )


def _task_message_preview(message: str, *, max_chars: int = 72) -> str:
    compact = " ".join((message or "").split())
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 1].rstrip() + "…"


def _task_command_fields(task) -> tuple[Optional[str], list[str], dict]:
    """``(shell_command, command, metadata)`` from a stored row or a read projection."""

    if isinstance(task, Mapping):
        shell_command = task.get("shell_command")
        command = task.get("command") or []
        metadata = task.get("metadata")
    else:
        shell_command = task.shell_command
        command = task.command or []
        metadata = task.metadata
    return (
        str(shell_command) if shell_command else None,
        [str(item) for item in command] if isinstance(command, list) else [],
        metadata if isinstance(metadata, dict) else {},
    )


def _task_kind(task) -> str:
    """``"command"`` when this definition runs a subprocess, else ``"message"``."""

    shell_command, command, _metadata = _task_command_fields(task)
    return "command" if (shell_command or command) else "message"


def _task_on_failure(task) -> str:
    _shell_command, _command, metadata = _task_command_fields(task)
    value = str(metadata.get("on_failure") or "none").strip().lower()
    return value or "none"


def _task_command_preview(task) -> str:
    from core.command_runner import command_line_preview

    shell_command, command, _metadata = _task_command_fields(task)
    return command_line_preview(shell_command, command)


def _task_next_run_at(task) -> Optional[str]:
    from storage.background import compute_next_run_at

    return compute_next_run_at(
        enabled=task.enabled,
        schedule_type=task.schedule_type,
        cron=task.cron,
        run_at=task.run_at,
        timezone_name=task.timezone,
    )


def _task_schedule_summary(task) -> str:
    if isinstance(task, Mapping):
        schedule_type = str(task.get("schedule_type") or "")
        cron = task.get("cron")
        run_at = task.get("run_at")
    else:
        schedule_type = task.schedule_type
        cron = task.cron
        run_at = task.run_at
    if schedule_type == "cron":
        return f"cron:{cron}" if cron else "cron"
    if schedule_type == "at":
        return f"at:{run_at}" if run_at else "at"
    return schedule_type


def _present_fields(payload: Mapping[str, object]) -> dict:
    """``payload`` without the keys that say nothing: null, empty text, empty collections."""

    return {
        key: value
        for key, value in payload.items()
        if value is not None and value != "" and value != [] and value != {}
    }


#: Legacy spellings no CLI payload prints: ``prompt`` repeats ``message``, and the
#: three delivery columns name the target Session the way ``session_id`` replaced.
_CLI_LEGACY_FIELDS = frozenset({"prompt", "session_key", "post_to", "deliver_key"})
#: How the Workbench renders a record's target Session; ``vibe session get``
#: reports the Session itself.
_WORKBENCH_SESSION_LABEL_FIELDS = frozenset(
    {
        "session_title",
        "session_platform",
        "session_scope_kind",
        "session_label",
        "session_project_name",
        "session_is_workbench",
        "session_openable",
    }
)
#: ``prefix`` is the legacy spelling of a watch's ``message``.
_CLI_OMITTED_DEFINITION_FIELDS = _CLI_LEGACY_FIELDS | _WORKBENCH_SESSION_LABEL_FIELDS | {"prefix"}
#: ``request_type`` repeats ``run_type`` and ``task_id`` repeats ``definition_id``;
#: ``callback_session`` and ``source_session`` are Workbench labels of two more Sessions.
#: ``result_payload`` is the reply's delivery ledger (``result_text`` and
#: ``other_outputs`` carry its text); ``message_ids``, ``delivery_id``, and
#: ``callback_terminal_turn_id`` are delivery bookkeeping; ``ok`` repeats
#: ``status``; ``agent_id`` is not the Agent's key (``agent_name`` is); and
#: ``updated_at`` is the record's write stamp, which ``last_activity_at`` and
#: ``completed_at`` already report.
_CLI_OMITTED_RUN_FIELDS = (
    _CLI_LEGACY_FIELDS
    | _WORKBENCH_SESSION_LABEL_FIELDS
    | {"request_type", "task_id", "callback_session", "source_session"}
    | {"result_payload", "message_ids", "delivery_id", "callback_terminal_turn_id"}
    | {"pid", "ok", "agent_id", "updated_at"}
)
#: Run metadata the CLI never prints: delivery and scheduler bookkeeping, the
#: caller's raw routing identity (``source_*`` fields carry the lineage), turn
#: ids, and copies of fields the Run prints at the top level.
_CLI_INTERNAL_RUN_METADATA_KEYS = frozenset(
    {
        "delivery_intent",
        "delivery_outcome",
        "delivered_reports",
        "owed_failure_notice",
        "turn_failure_notification",
        "watch_recent_event_timestamps",
        "watch_lifetime_started_at",
        "task_schedule_consumed",
        "job_watch_authorization",
        "caller_context",
        "created_by",
        "turn_id",
        "callback_terminal_turn_id",
        "callback_parent_run_id",
        "last_activity_at",
        "session_fork",
        "source_session_id",
    }
)


#: Each health verdict with its failure counters. Health and lifecycle are
#: orthogonal axes -- a nightly cron that fails every run is ``waiting`` between
#: fires and ``failing`` the whole time -- so the verdict rides beside
#: ``lifecycle_state`` rather than inside it. A watch keeps its waiter verdict in
#: ``health`` and the verdict on the Agent Runs its events started in
#: ``processing_health``; a task has only the first.
_DEFINITION_HEALTH_VERDICTS = (
    ("health", ("consecutive_failures", "recent_failures")),
    ("processing_health", ("processing_consecutive_failures", "processing_recent_failures")),
)
_DEFINITION_HEALTH_FIELDS = frozenset(
    field for verdict, counters in _DEFINITION_HEALTH_VERDICTS for field in (verdict, *counters)
)


def _definition_health_fields(row: Mapping[str, object]) -> dict:
    """Health on the CLI: a verdict only when it is not ``healthy``, counters only when set."""
    from storage.background import HEALTH_HEALTHY

    fields: dict[str, object] = {}
    for verdict, counters in _DEFINITION_HEALTH_VERDICTS:
        value = row.get(verdict)
        if value is None or value == HEALTH_HEALTHY:
            continue
        fields[verdict] = value
        fields.update({counter: row.get(counter) or None for counter in counters})
    return fields


#: What a removed definition no longer has: it is not armed, has no next fire or
#: waiter, and its health describes nothing that can still run.
_REMOVED_DEFINITION_LIVE_FIELDS = frozenset(
    {"enabled", "next_run_at", "waiting_since", "running_since", "process_alive"}
)


def _definition_detail_payload(row: Mapping[str, object], **derived: object) -> dict:
    """``vibe task show`` / ``vibe watch show``: every fact the projection holds, once.

    ``runtime`` is the waiter's heartbeat record (pid and process identity);
    ``process_alive``, ``waiting_since``, and ``running_since`` already state what
    it means.
    """

    removed = row.get("lifecycle_state") == "removed"
    payload = {
        key: value
        for key, value in row.items()
        if key not in _CLI_OMITTED_DEFINITION_FIELDS
        and key not in _DEFINITION_HEALTH_FIELDS
        and key != "runtime"
        and not (removed and key in _REMOVED_DEFINITION_LIVE_FIELDS)
    }
    if not removed:
        payload.update(_definition_health_fields(row))
    payload.update(derived)
    return _present_fields(payload)


def _task_projection_payload(task: Mapping[str, object], *, brief: bool = False) -> dict:
    """One scheduled task for the CLI: the list row when ``brief``, else full detail.

    The row carries what an Agent decides its next step from; ``vibe task show``
    carries the rest. Both read the Harness projection the Workbench reads, so
    ``lifecycle_state`` stays the one lifecycle answer.
    """

    kind = _task_kind(task)
    disarmed = (
        {"enabled": False, "next_run_at": None}
        if task.get("enabled") is False and task.get("lifecycle_state") != "removed" else {}
    )
    if not brief:
        return _definition_detail_payload(task, kind=kind, on_failure=_task_on_failure(task)) | disarmed
    name = task.get("name")
    # An unnamed task is labelled by what it does.
    preview = {}
    if not name:
        preview = (
            {"command_preview": _task_command_preview(task)}
            if kind == "command"
            else {"message_preview": _task_message_preview(str(task.get("message") or task.get("prompt") or ""))}
        )
    return _present_fields(
        {
            "id": task.get("id"),
            "name": name,
            **preview,
            "kind": kind,
            "schedule_summary": _task_schedule_summary(task),
            "session_id": task.get("session_id"),
            "agent_name": task.get("agent_name"),
            "lifecycle_state": task.get("lifecycle_state"),
            "lifecycle_detail": task.get("lifecycle_detail"),
            "lifecycle_finished_at": task.get("lifecycle_finished_at"),
            # Only ``show --brief`` of a removed definition has one; lists never do.
            "removed_at": task.get("removed_at"),
            "next_run_at": task.get("next_run_at"),
            "waiting_since": task.get("waiting_since"),
            "running_since": task.get("running_since"),
            "last_run_at": task.get("last_run_at"),
            "last_exit_code": task.get("last_exit_code") or None,
            "last_error": task.get("last_error"),
            **({} if task.get("lifecycle_state") == "removed" else _definition_health_fields(task)),
            "resume_blocked": task.get("resume_blocked"),
        }
    ) | disarmed


def _task_fallback_projection(task) -> dict:
    """The stored row in projection form, for the one case that has no projection to read.

    Carries no health: derived health is a fact about ``agent_runs`` that only
    ``_enrich_definitions`` computes, and a payload builder that answered it from a
    second query of its own is how the CLI came to disagree with every other
    surface. Callers reach this only when the read-back finds nothing -- the
    file-backed store has no run history at all -- where degrading to the stored
    fields beats inventing a badge.
    """

    from storage.message_deliveries import public_message_metadata

    payload = task.to_dict()
    payload["message"] = task.prompt
    payload["metadata"] = public_message_metadata(payload.get("metadata") or {})
    payload["next_run_at"] = _task_next_run_at(task)
    return payload


def _definition_reader() -> SQLiteBackgroundTaskStore:
    from storage.background import SQLiteBackgroundTaskStore

    _ensure_cli_sqlite_state()
    return SQLiteBackgroundTaskStore(include_private_metadata=False, read_only=True)


@contextlib.contextmanager
def _definition_read_store(reader: SQLiteBackgroundTaskStore | None = None):
    """Own the canonical read projection store used by CLI read commands.

    A service-owned command lends its warm ``reader`` instead, which stays open.
    """
    if reader is not None:
        yield reader
        return
    store = _definition_reader()
    try:
        yield store
    finally:
        store.close()


def _missing_definition_error(
    definition_type: str,
    definition_id: str,
    *,
    action: str,
    reader: SQLiteBackgroundTaskStore | None = None,
) -> TaskCliError:
    """Why a command found no live task or watch: it was removed, or never existed.

    Watches are routinely removed at close-out and checked again later, so a bare
    ``not_found`` would leave a caller unable to tell that from a mistyped id.
    """

    noun = "task" if definition_type == "scheduled" else "watch"
    with _definition_read_store(reader) as store:
        read = store.get_scheduled_task if definition_type == "scheduled" else store.get_watch
        definition = read(definition_id, include_removed=True)
    removed_at = (definition or {}).get("removed_at")
    if removed_at:
        return TaskCliError(
            f"{noun} '{definition_id}' was removed at {removed_at}",
            code=f"{noun}_removed",
            hint=(
                f"The {noun} is already removed; nothing to do."
                if action == "remove"
                else f"A removed {noun} cannot be changed. Use 'vibe {noun} show {definition_id}' "
                f"to read it, or 'vibe {noun} add' to create a new one."
            ),
            help_command=f"vibe {noun} show {definition_id}",
            details={f"{noun}_id": definition_id, "removed_at": removed_at},
        )
    return TaskCliError(
        f"{noun} '{definition_id}' not found",
        code=f"{noun}_not_found",
        hint=f"Use 'vibe {noun} list' to find a valid {noun} ID before calling {action}.",
        help_command=f"vibe {noun} list",
        details={f"{noun}_id": definition_id},
    )


def _read_definition_projection(
    read: Callable[[SQLiteBackgroundTaskStore], Optional[dict[str, Any]]],
    reader: SQLiteBackgroundTaskStore | None = None,
) -> Optional[dict[str, Any]]:
    """Read one definition back through ``_enrich_definitions``, or ``None``.

    Never raises: a mutation that succeeded must still report the row it wrote
    even if the projection cannot be read, so callers degrade to the stored
    fields instead of turning a completed write into a failed command.
    """

    try:
        with _definition_read_store(reader) as store:
            return read(store)
    except Exception:
        logger.debug("definition projection read-back failed", exc_info=True)
        return None


def _task_mutation_payload(task, reader: SQLiteBackgroundTaskStore | None = None) -> dict:
    """The projected row a task mutation just wrote.

    Create / pause / resume / update answer with exactly what ``vibe task show``
    prints next, because they read the same enriched row rather than deriving
    anything themselves. That is the whole contract: the mutation response is the
    first — and for an agent, often the only — thing anyone sees, so a definition
    that is already failing has to say so there in the same words.

    ``None`` means there is no projection to read (the file-backed store keeps no
    ``agent_runs`` history), which degrades to the stored row.
    """

    projected = _read_definition_projection(lambda store: store.get_scheduled_task(task.id), reader)
    if projected is None:
        projected = _task_fallback_projection(task)
    return _task_projection_payload(projected)


def _task_update_payload(task, reader) -> dict:
    payload = _task_mutation_payload(task, reader)
    payload.setdefault("next_run_at", None)
    if not payload["enabled"] and not payload.get("resume_blocked") and not payload.get("retired_at"):
        payload["hint"] = f"paused; run `vibe task resume {task.id}` to arm it"
    return payload


def _task_request_store(*, read_only: bool = False) -> TaskExecutionStore:
    from core.scheduled_tasks import TaskExecutionStore

    if read_only:
        _ensure_cli_sqlite_state()
        return TaskExecutionStore(read_only=True)
    return TaskExecutionStore()


def _agent_store(*, read_only: bool = False) -> VibeAgentStore:
    from core.vibe_agents import VibeAgentStore

    if read_only:
        _ensure_cli_sqlite_state()
        return VibeAgentStore(read_only=True)
    return VibeAgentStore()


def _ensure_cli_sqlite_state() -> None:
    from storage.importer import ensure_sqlite_state, resolve_primary_platform_from_config

    ensure_sqlite_state(primary_platform=resolve_primary_platform_from_config(paths.get_state_dir()))


def _guard_cli_default_state_migration() -> None:
    from storage.migrations import guard_source_checkout_default_state_bootstrap

    guard_source_checkout_default_state_bootstrap()


def _primary_platform() -> str:
    try:
        return _ensure_config().platform
    except Exception:
        return "slack"


def _supported_task_platforms() -> set[str]:
    # ``avibe`` (the web workbench) is ALWAYS available as an in-process platform,
    # even though it's not in the configured IM platform list — so scheduled
    # tasks / watches can target a workbench session. Include it unconditionally.
    platforms = {"avibe"}
    try:
        config = _ensure_config()
    except Exception:
        return platforms
    enabled = getattr(config, "enabled_platforms", None)
    if callable(enabled):
        return platforms | set(enabled())
    platforms.add(getattr(config, "platform", "slack"))
    return platforms


def _parse_validated_session_key(
    session_key: str,
    *,
    help_command: str,
) -> object:
    from core.scheduled_tasks import parse_session_key

    try:
        parsed = parse_session_key(session_key)
    except ValueError as exc:
        raise TaskCliError(
            str(exc),
            code="invalid_session_key",
            hint="Use <platform>::<channel|user>::<id>[::thread::<thread_id>]. Prefer a threadless key unless the command must reply in one specific thread.",
            example="slack::channel::C123",
            help_command=help_command,
            details={"session_key": session_key},
        ) from exc

    supported_platforms = _supported_task_platforms()
    if parsed.platform not in supported_platforms:
        supported_text = ", ".join(sorted(supported_platforms)) or "none"
        raise TaskCliError(
            f"unsupported task platform: {parsed.platform}",
            code="unsupported_platform",
            hint="Choose a platform that is enabled in Avibe before sending the request.",
            example="slack::channel::C123",
            help_command=help_command,
            details={
                "requested_platform": parsed.platform,
                "configured_platforms": sorted(supported_platforms),
                "configured_platforms_text": supported_text,
            },
        )
    if parsed.platform == "avibe":
        # A bare avibe session KEY carries no agent_session_id, so a dispatched
        # reply can't attach to a workbench session (persist_agent_message can't
        # resolve a project scope) — target workbench sessions by --session-id.
        raise TaskCliError(
            "avibe workbench sessions must be targeted by Agent Session ID",
            code="avibe_requires_session_id",
            hint="A workbench session key has no agent session id, so the reply wouldn't attach to the Chat. Pass the session id via --session-id.",
            example="--session-id ses3chKBjP5hy",
            help_command=help_command,
            details={"session_key": session_key},
        )
    return parsed


def _validate_session_id_target(
    session_id: str,
    *,
    help_command: str,
) -> object:
    from core.scheduled_tasks import resolve_session_id_target

    try:
        resolved = resolve_session_id_target(session_id)
    except ValueError as exc:
        raise TaskCliError(
            str(exc),
            code="invalid_session_id",
            hint="Use a valid Agent Session ID. Inside an Avibe Agent shell, commands that continue this conversation can use the default target.",
            example="sesk8m4q2p7x",
            help_command=help_command,
            details={"session_id": session_id},
        ) from exc

    supported_platforms = _supported_task_platforms()
    if resolved.session_key.platform not in supported_platforms:
        supported_text = ", ".join(sorted(supported_platforms)) or "none"
        raise TaskCliError(
            f"unsupported task platform: {resolved.session_key.platform}",
            code="unsupported_platform",
            hint="Choose a session whose platform is enabled in Avibe before sending the request.",
            example="sesk8m4q2p7x",
            help_command=help_command,
            details={
                "requested_platform": resolved.session_key.platform,
                "configured_platforms": sorted(supported_platforms),
                "configured_platforms_text": supported_text,
            },
        )
    return resolved.session_key


def _resolve_session_target_args(
    args,
    *,
    required: bool,
    help_command: str,
) -> Optional[str]:
    session_id = (getattr(args, "session_id", None) or "").strip()
    if required and not session_id:
        raise TaskCliError(
            "--session-id is required",
            code="missing_session_target",
            hint="Run from an Avibe Agent shell to continue this conversation by default, or pass --session-id for the target Session.",
            example="vibe task add --session-id sesk8m4q2p7x --cron '0 * * * *' --message 'Share the hourly summary.'",
            help_command=help_command,
        )
    return session_id or None


class _CommandTarget(NamedTuple):
    """Where the work a command is about to write will actually speak.

    At most one field is set. ``session_id`` is a Session that exists now, so the
    caller is admitted to it directly. ``placement_scope_key`` is a target that
    names a Scope whose Session does not exist yet — the deprecated IM key for a
    thread nobody has opened — so the work describes a Session that will be
    created later, and the question is the reservation writer's: may this caller
    put work in that Scope, with that Agent. Neither set means the target names
    nothing to admit anyone to.
    """

    session_id: Optional[str] = None
    placement_scope_key: Optional[str] = None


def _resolve_command_target(session_id: Optional[str], session_key: str) -> _CommandTarget:
    """Read a command's named target, without creating anything it describes.

    A target is named one of two ways: an Agent Session ID — typed, or defaulted
    from the caller environment — or the legacy scope key the IM surfaces still
    accept. Both are resolved read-only, through the primitives their own dispatch
    uses, so asking who may drive a Session never creates the row the question is
    about.

    An empty target is not an authorization answer. A blank argument, an ID that
    does not parse and a malformed key are shape and lifecycle questions owned by
    the validator, the creation policy or the repair path that already reports
    them; a binding whose row is gone stays editable by the person who has to fix
    it. What must NOT be empty is a well-formed key whose Session has simply not
    been opened yet: that target is where future work lands, so it is returned as
    a placement rather than silently admitted.
    """
    from core.scheduled_tasks import parse_session_key, resolve_session_id_target, session_anchor_for_target

    if session_id:
        try:
            resolve_session_id_target(session_id)
        except ValueError:
            return _CommandTarget()
        return _CommandTarget(session_id=session_id)
    if not (session_key or "").strip():
        return _CommandTarget()
    try:
        target = parse_session_key(session_key)
    except ValueError:
        # Shape is the caller's own validator's question, reported in its
        # vocabulary. Nothing exists to admit anyone to.
        return _CommandTarget()

    from storage.sessions_service import SQLiteSessionsService

    _ensure_cli_sqlite_state()
    service = SQLiteSessionsService(paths.get_sqlite_state_path())
    try:
        row = service.find_session_for_anchor(
            scope_key=target.session_scope,
            session_anchor=session_anchor_for_target(target),
        )
    finally:
        service.close()
    existing = str((row or {}).get("id") or "") or None
    if existing:
        return _CommandTarget(session_id=existing)
    return _CommandTarget(placement_scope_key=target.session_scope)


def _require_cli_turn_authority(
    session_id: Optional[str],
    *,
    session_key: str = "",
    help_command: str,
) -> _CommandTarget:
    """Admit this invocation to the Session the work it is about to write runs in.

    A Run row, a callback route and a stored Task/Watch definition are all
    rebuilt later under the authority recorded when the row was written, so the
    question has to be answered before the row exists. Deciding only at dispatch
    lets a caller who may not chat in that Project — or may not use the Agent
    that Session selected — occupy the target anyway, and leaves the refusal
    somewhere nobody is waiting for it.

    It asks ``core.services.sessions`` the same pair a Workbench turn already
    answers, under this invocation's own authority: a local invocation keeps
    standalone Owner semantics, and a remote one is the caller the host signed.
    Saved automation CONTROL is deliberately not here — running, pausing or
    removing a stored definition stays Member admission over the authority the
    definition already carries, and must not restamp itself to whoever asked.

    Returns the target it read, because half the question can only be asked later:
    a target whose Session does not exist yet is admitted by Scope and Agent, and
    which Agent was selected is not known until the caller resolves it. Callers
    that can name such a target finish with ``_require_cli_target_placement``.
    """
    from storage.db import create_sqlite_engine

    target = _resolve_command_target(session_id, session_key)
    target_session_id = target.session_id
    if not target_session_id:
        return target

    from core.services import sessions as sessions_service
    from core.vibe_agents import VibeAgentAccessError
    from vibe.authorization import InstanceAuthorizationError

    _ensure_cli_sqlite_state()
    engine = create_sqlite_engine(paths.get_sqlite_state_path(), read_only=True)
    try:
        with engine.connect() as conn:
            sessions_service.require_session_turn_authority(conn, target_session_id)
    except LookupError as exc:
        # Same meaning ``vibe session get`` gives it: a Session the caller may
        # not reach is not a Session they get to learn about.
        raise TaskCliError(
            str(exc),
            code="session_not_found",
            hint="Target a Session you can continue, or create a new one for this work.",
            help_command=help_command,
            details={"session_id": target_session_id},
        ) from exc
    except InstanceAuthorizationError as exc:
        raise TaskCliError(
            str(exc),
            code=exc.code,
            help_command=help_command,
            details={"session_id": target_session_id, "minimum_role": exc.minimum_role},
        ) from exc
    except VibeAgentAccessError as exc:
        raise TaskCliError(
            str(exc),
            code="agent_access_forbidden",
            hint="The Agent this Session runs on is not one you can use.",
            help_command=help_command,
            details={"session_id": target_session_id},
        ) from exc
    finally:
        engine.dispose()
    return target


def _require_cli_placement_authority(
    scope_key: str,
    *,
    agent: Optional[VibeAgent],
    agent_name: Optional[str],
) -> None:
    """Admit a definition that will create its Sessions later, where it will create them.

    ``_require_cli_turn_authority`` answers this for a definition bound to a Session
    that exists, and the reservation writer answers it for one that reserves during
    the edit. A ``create_per_run`` definition does neither: it records a destination
    and creates a Session there on every fire, so without this the placement was
    admitted for the first time at dispatch — long after the caller who chose it
    could be told no.

    Refusals travel as they are: ``_print_task_error`` gives each one the code its
    preflight sibling already reports.
    """

    from core.services import sessions as sessions_service

    _ensure_cli_sqlite_state()
    sessions_service.require_session_placement_authority(
        scope_key=scope_key,
        agent_id=agent.id if agent else None,
        agent_name=agent.name if agent else (agent_name or None),
    )


def _require_cli_target_placement(
    target: _CommandTarget,
    *,
    agent: Optional[VibeAgent],
    agent_name: Optional[str] = None,
) -> None:
    """Finish ``_require_cli_turn_authority`` for a target that has no Session yet.

    A legacy key naming a thread nobody has opened is a real, supported target:
    the work is stored now and its Session is created on the first dispatch. So
    it is admitted like the placement it is, once the Agent that dispatch will
    select is known — not left unasked because there was no row to ask about.
    """

    if not target.placement_scope_key:
        return
    _require_cli_placement_authority(
        target.placement_scope_key,
        agent=agent,
        agent_name=agent_name,
    )


def _default_session_id_from_caller(caller_context) -> Optional[str]:
    if caller_context is None:
        return None
    session_id = (getattr(caller_context, "session_id", None) or "").strip()
    if not session_id:
        return None
    return session_id


def _apply_caller_session_default(args, caller_context) -> None:
    """Target the caller Session when the command names no Session of its own.

    No notice reports it: every payload already carries the resolved ``session_id``.
    """

    if (getattr(args, "session_id", None) or "").strip():
        return
    if bool(getattr(args, "create_session", False)) or bool(getattr(args, "create_session_per_run", False)):
        return
    if (getattr(args, "fork_session", None) or "").strip():
        return
    default_session_id = _default_session_id_from_caller(caller_context)
    if default_session_id:
        setattr(args, "session_id", default_session_id)


def _resolve_caller_session_id(
    args, *, help_command: str, caller_env: Optional[Mapping[str, str]] = None
) -> str:
    """The one Session a single-Session command acts on: ``--session-id``, else the caller."""

    _apply_caller_session_default(args, caller_context_from_env(caller_env))
    session_id = (getattr(args, "session_id", None) or "").strip()
    if not session_id:
        raise TaskCliError(
            "This command defaults to the caller Session, and no Avibe Agent caller Session is set.",
            code="missing_caller_session",
            hint="Run it from an Avibe Agent shell, or pass --session-id <id>.",
            help_command=help_command,
        )
    return session_id


def _require_caller_session_id(caller_context, *, purpose: str, help_command: str) -> str:
    session_id = _default_session_id_from_caller(caller_context)
    if session_id:
        return session_id
    raise TaskCliError(
        f"{purpose} requires an Avibe Agent caller Session.",
        code="missing_caller_session",
        hint="Run this command from an Avibe Agent shell, or pass an explicit Session ID.",
        help_command=help_command,
    )


def _default_run_id_from_caller(caller_context) -> Optional[str]:
    if caller_context is None:
        return None
    run_id = (getattr(caller_context, "run_id", None) or "").strip()
    if not run_id:
        return None
    return run_id


def _resolve_caller_run_id(args, *, purpose: str, help_command: str) -> tuple[str, Optional[dict[str, str]]]:
    run_id = (getattr(args, "run_id", None) or "").strip()
    if run_id:
        return run_id, None
    default_run_id = _default_run_id_from_caller(caller_context_from_env())
    if not default_run_id:
        raise TaskCliError(
            f"{purpose} id is required outside an Avibe Agent run environment.",
            code="missing_run_target",
            hint="Pass the run id explicitly, or run this command from an Avibe Agent shell where AVIBE_RUN_ID is injected.",
            help_command=help_command,
        )
    setattr(args, "run_id", default_run_id)
    return default_run_id, {
        "code": "run_defaulted_to_caller",
        "message": f"{purpose} defaulted to the caller Run from AVIBE_RUN_ID.",
        "run_id": default_run_id,
    }


def _parse_validated_scope_id(scope_id: str, *, help_command: str):
    from core.scheduled_tasks import parse_scope_id

    try:
        target = parse_scope_id(scope_id)
    except ValueError as exc:
        raise TaskCliError(
            str(exc),
            code="invalid_scope_id",
            hint="Pass a Scope ID from the scopes table, for example avibe::project::proj_123.",
            example="avibe::project::proj_abc123",
            help_command=help_command,
            details={"scope_id": scope_id},
        ) from exc

    supported_platforms = _supported_task_platforms()
    if target.platform not in supported_platforms:
        supported_text = ", ".join(sorted(supported_platforms)) or "none"
        raise TaskCliError(
            f"unsupported scope platform: {target.platform}",
            code="unsupported_platform",
            hint="Choose a scope whose platform is enabled in Avibe before sending the request.",
            example="avibe::project::proj_abc123",
            help_command=help_command,
            details={
                "requested_platform": target.platform,
                "configured_platforms": sorted(supported_platforms),
                "configured_platforms_text": supported_text,
            },
        )
    return target


def _validate_existing_scope_id(scope_id: str, *, help_command: str):
    from sqlalchemy import select
    from storage.db import create_sqlite_engine
    from storage.models import scope_settings, scopes

    target = _parse_validated_scope_id(scope_id, help_command=help_command)
    _ensure_cli_sqlite_state()
    engine = create_sqlite_engine(paths.get_sqlite_state_path(), read_only=True)
    try:
        with engine.connect() as conn:
            found = conn.execute(
                select(scopes.c.id, scope_settings.c.enabled)
                .select_from(scopes.outerjoin(scope_settings, scope_settings.c.scope_id == scopes.c.id))
                .where(scopes.c.id == target.session_scope)
                .limit(1)
            ).mappings().first()
    finally:
        engine.dispose()
    if found is None:
        raise TaskCliError(
            f"scope id not found: {target.session_scope}",
            code="scope_not_found",
            hint="Pass an existing Scope ID, or use --same-scope from an Avibe Agent Session.",
            help_command=help_command,
            details={"scope_id": target.session_scope},
        )
    if target.platform == "avibe" and target.scope_type == "project" and found["enabled"] is not None and not bool(found["enabled"]):
        raise TaskCliError(
            f"scope id is archived: {target.session_scope}",
            code="scope_archived",
            hint="Choose an active Workbench project scope.",
            help_command=help_command,
            details={"scope_id": target.session_scope},
        )
    return target


def _scope_id_from_session_id(session_id: str, *, help_command: str) -> Optional[str]:
    from core.scheduled_tasks import resolve_session_id_target

    resolved = resolve_session_id_target(session_id)
    return resolved.scope_id


def _require_scope_id_from_session_id(session_id: str, *, help_command: str) -> str:
    scope_id = _scope_id_from_session_id(session_id, help_command=help_command)
    if scope_id is None:
        raise TaskCliError(
            f"session has no scope: {session_id}",
            code="standalone_session_has_no_scope",
            hint="Use --scope-id to choose a scope, or omit --same-scope to create another standalone Session.",
            help_command=help_command,
            details={"session_id": session_id},
        )
    return scope_id


def _legacy_scope_key_from_target(value: Optional[str]) -> str:
    from core.scheduled_tasks import parse_scope_id, parse_session_key

    if not value:
        return ""
    try:
        return parse_scope_id(value).session_scope
    except ValueError:
        try:
            return parse_session_key(value).session_scope
        except ValueError:
            return ""


def _resolve_agent_run_scope_key(args, *, caller_context, source_session_id: Optional[str]) -> Optional[str]:
    project_name = (getattr(args, "project", None) or "").strip()
    if project_name:
        from storage import projects_service

        try:
            with _projects_cli_engine(read_only=True).connect() as conn:
                project = projects_service.resolve_project_target(conn, project_name)
        except LookupError as exc:
            raise TaskCliError(
                str(exc),
                code="project_not_found",
                hint="List active Projects with `vibe project list`, or choose a different Project.",
                help_command="vibe agent run --help",
                details={"project": project_name},
            ) from exc
        args._resolved_project_workdir = project["workdir"]
        return project["scope_id"]
    raw_scope_id = (getattr(args, "scope_id", None) or "").strip()
    if raw_scope_id:
        return _validate_existing_scope_id(raw_scope_id, help_command="vibe agent run --help").session_scope
    if bool(getattr(args, "same_scope", False)):
        if source_session_id:
            return _require_scope_id_from_session_id(source_session_id, help_command="vibe agent run --help")
        caller_session_id = _require_caller_session_id(
            caller_context,
            purpose="--same-scope",
            help_command="vibe agent run --help",
        )
        return _require_scope_id_from_session_id(caller_session_id, help_command="vibe agent run --help")
    if source_session_id:
        # Leave placement implicit so reserve_forked_session inherits the
        # source Session's scope (including standalone) and preserves its
        # anchor semantics. Most importantly, do not fall through to a caller
        # in another project. --scope-id remains the opt-in move.
        return None
    if caller_context is not None:
        try:
            return _scope_id_from_session_id(
                caller_context.session_id,
                help_command="vibe agent run --help",
            )
        except ValueError:
            # A stale/injected caller id that is not present in this state DB is
            # not a usable placement context; fall back to standalone creation.
            return None
    return None


def _resolve_definition_scope_key(args, *, caller_context, help_command: str) -> Optional[str]:
    raw_scope_id = (getattr(args, "scope_id", None) or "").strip()
    same_scope = bool(getattr(args, "same_scope", False))
    if raw_scope_id and same_scope:
        raise TaskCliError(
            "use either --same-scope or --scope-id, not both",
            code="conflicting_scope_target",
            hint="Use --same-scope to reuse the caller scope, or --scope-id to place the new Session explicitly.",
            help_command=help_command,
        )
    if raw_scope_id:
        return _validate_existing_scope_id(raw_scope_id, help_command=help_command).session_scope
    if same_scope:
        caller_session_id = _require_caller_session_id(
            caller_context,
            purpose="--same-scope",
            help_command=help_command,
        )
        return _require_scope_id_from_session_id(caller_session_id, help_command=help_command)
    return None


def _definition_metadata_with_scope(
    caller_context,
    *,
    scope_id: Optional[str],
    session_workdir: Optional[str] = None,
) -> dict:
    metadata = _definition_creation_metadata_from_caller(caller_context)
    if scope_id:
        metadata["session_scope_id"] = scope_id
    if session_workdir:
        metadata["session_workdir"] = session_workdir
    return metadata


def _scope_id_payload_from_session(session_id: Optional[str]) -> Optional[str]:
    from core.scheduled_tasks import resolve_session_id_target

    if not session_id:
        return None
    try:
        return resolve_session_id_target(session_id).scope_id
    except ValueError:
        return None


def _validate_callback_session_id(session_id: str, *, help_command: str) -> None:
    from core.scheduled_tasks import resolve_session_id_target

    try:
        resolve_session_id_target(session_id)
    except ValueError as exc:
        raise TaskCliError(
            str(exc),
            code="invalid_session_id",
            hint="Pass an existing Agent Session ID as the callback target.",
            help_command=help_command,
            details={"session_id": session_id},
        ) from exc
    # A callback is a turn in the Session it names, posted by this run. Both
    # spellings reach here -- an explicit ``--callback-session-id`` and the
    # caller's own Session when Avibe defaults it -- and the answer is needed
    # before the run is reserved or enqueued, because the callback route is
    # recorded on the row and replayed under the authority stored with it.
    _require_cli_turn_authority(session_id, help_command=help_command)


@dataclass(frozen=True)
class SessionListScope:
    """The Sessions a Session-owned list reads: one Session, or every Session.

    ``session_id=None`` is the explicit ``--global`` inventory. ``from_caller``
    records that the Session came from ``AVIBE_SESSION_ID`` rather than a flag, so
    a ``next_command`` repeats exactly the scope flags the caller typed.
    """

    session_id: Optional[str] = None
    from_caller: bool = False

    def command_args(self) -> list[str]:
        if self.session_id is None:
            return ["--global"]
        return [] if self.from_caller else ["--session-id", self.session_id]

    def payload(self) -> dict[str, Any]:
        return {"session_id": self.session_id, "global": self.session_id is None}


def _add_session_target_arg(parser) -> None:
    """Name the one Session a single-Session command acts on; the caller Session by default."""

    parser.add_argument(
        "--session-id",
        help="Agent Session ID. Defaults to the caller Session in an Avibe Agent shell.",
    )


def _add_session_scope_args(parser, *, items: str) -> None:
    """One grammar for every list of Session-owned records.

    The caller Session is the default; ``--session-id`` names another Session and
    ``--global`` reads every Session.
    """

    scope_group = parser.add_mutually_exclusive_group()
    scope_group.add_argument(
        "--session-id",
        help=f"List {items} of this Agent Session instead of the caller Session",
    )
    scope_group.add_argument(
        "--global",
        dest="global_scope",
        action="store_true",
        help=f"List {items} of every Session",
    )


def _resolve_session_list_scope(
    args,
    *,
    help_command: str,
    caller_env: Optional[Mapping[str, str]] = None,
) -> SessionListScope:
    if getattr(args, "global_scope", False):
        return SessionListScope()
    explicit = getattr(args, "session_id", None)
    if explicit is not None:
        session_id = str(explicit).strip()
        if not session_id:
            raise TaskCliError(
                "--session-id must name an Agent Session",
                code="invalid_session_id",
                hint="Pass an Agent Session ID, or --global to list every Session.",
                help_command=help_command,
            )
        return SessionListScope(session_id=session_id)
    session_id = _default_session_id_from_caller(caller_context_from_env(caller_env))
    if not session_id:
        raise TaskCliError(
            "This list defaults to the caller Session, and no Avibe Agent caller Session is set.",
            code="missing_caller_session",
            hint="Run it from an Avibe Agent shell, pass --session-id <id> for one Session, or --global for every Session.",
            help_command=help_command,
        )
    return SessionListScope(session_id=session_id, from_caller=True)


def _validate_delivery_args(
    *,
    session_key: str,
    session_id: Optional[str] = None,
    post_to: Optional[str],
    deliver_key: Optional[str],
    help_command: str,
):
    if post_to and deliver_key:
        raise TaskCliError(
            "use only one delivery override",
            code="conflicting_delivery_target",
            hint="Prefer --scope-id or --same-scope for new Agent-facing commands.",
            help_command=help_command,
        )

    if session_id:
        session_target = _validate_session_id_target(session_id, help_command=help_command)
    else:
        session_target = _parse_validated_session_key(session_key, help_command=help_command)
    delivery_target = None
    if deliver_key:
        delivery_target = _parse_validated_session_key(deliver_key, help_command=help_command)
        if delivery_target.platform != session_target.platform:
            raise TaskCliError(
                "legacy delivery target must use the same platform as the session target",
                code="invalid_delivery_target",
                hint="Keep session memory and delivery on the same IM platform. Change only the channel, user, or thread target.",
                help_command=help_command,
                details={
                    "session_platform": session_target.platform,
                    "delivery_platform": delivery_target.platform,
                },
            )
    elif post_to == "thread" and not session_target.thread_id:
        raise TaskCliError(
            "thread delivery override requires a thread-bound session target or explicit delivery target",
            code="invalid_delivery_target",
            hint="Use a thread-bound Agent Session ID, or keep delivery following the Session target.",
            help_command=help_command,
            details={"session_id": session_id, "session_key": session_key, "post_to": post_to},
        )
    return session_target, delivery_target


def _validate_delivery_override_for_target(
    session_target,
    *,
    post_to: Optional[str],
    deliver_key: Optional[str],
    help_command: str,
):
    delivery_target = None
    if deliver_key:
        delivery_target = _parse_validated_session_key(deliver_key, help_command=help_command)
        if delivery_target.platform != session_target.platform:
            raise TaskCliError(
                "legacy delivery target must use the same platform as the session target",
                code="invalid_delivery_target",
                hint="Keep session memory and delivery on the same IM platform. Change only the channel, user, or thread target.",
                help_command=help_command,
                details={
                    "session_platform": session_target.platform,
                    "delivery_platform": delivery_target.platform,
                },
            )
    elif post_to == "thread" and not session_target.thread_id:
        raise TaskCliError(
            "thread delivery override requires a thread-bound session target",
            code="invalid_delivery_target",
            hint="Use a thread-bound Agent Session ID, or keep delivery following the created Session target.",
            help_command=help_command,
            details={"post_to": post_to},
        )
    return session_target, delivery_target


def _collect_target_warnings(*targets) -> list[dict]:
    from core.services import settings as settings_service

    lark_targets = [target for target in targets if target is not None and target.platform == "lark" and target.is_dm]
    if not lark_targets:
        return []
    store = settings_service.get_settings_store()
    warnings: list[dict] = []
    seen: set[tuple[str, str, str]] = set()

    for target in lark_targets:
        dedupe_key = (target.platform, target.scope_type, target.scope_id)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)

        bound_user = store.get_user(target.scope_id, platform="lark")
        if bound_user is None:
            warnings.append(
                {
                    "code": "lark_user_not_bound",
                    "message": "The target Lark user is not bound in Avibe yet; delivery may fail at runtime.",
                    "details": {"session_key": target.to_key(include_thread=False)},
                }
            )
        elif not getattr(bound_user, "dm_chat_id", ""):
            warnings.append(
                {
                    "code": "lark_dm_chat_unbound",
                    "message": "The target Lark user has no dm_chat_id binding yet; delivery may fail at runtime.",
                    "details": {"session_key": target.to_key(include_thread=False)},
                }
            )

    return warnings


def _validate_agent_name_arg(agent_name: Optional[str], *, agent_store: VibeAgentStore | None = None) -> Optional[str]:
    value = (agent_name or "").strip()
    if not value:
        return None
    (agent_store if agent_store is not None else _agent_store()).require_enabled(value)
    return value


class _ScopeRoutingTarget(NamedTuple):
    agent_name: Optional[str]
    agent_id: Optional[str]


class _AgentTargetResolution(NamedTuple):
    agent: Optional[VibeAgent]
    requires_enabled_write_guard: bool
    preserves_existing_reference: bool = False


def _agent_write_guard_ids(
    resolution: _AgentTargetResolution,
) -> tuple[Optional[str], Optional[str]]:
    agent = resolution.agent
    if agent is None:
        return None, None
    if resolution.requires_enabled_write_guard:
        return agent.id, None
    if getattr(resolution, "preserves_existing_reference", False):
        return None, agent.id
    return None, None


def _resolve_scope_routing_target(session_key: str) -> _ScopeRoutingTarget:
    from core.scheduled_tasks import parse_scope_id, parse_session_key
    from sqlalchemy import select
    from storage.db import create_sqlite_engine
    from storage.models import agents, scope_settings
    from storage.settings_service import make_scope_id

    if not session_key:
        return _ScopeRoutingTarget(None, None)
    try:
        parsed = parse_scope_id(session_key)
    except ValueError:
        try:
            parsed = parse_session_key(session_key)
        except ValueError:
            return _ScopeRoutingTarget(None, None)
    scope_id = make_scope_id(parsed.platform, parsed.scope_type, parsed.scope_id)
    _ensure_cli_sqlite_state()
    engine = create_sqlite_engine(paths.get_sqlite_state_path(), read_only=True)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                select(scope_settings.c.agent_name, agents.c.id.label("agent_id"))
                .select_from(
                    scope_settings.outerjoin(agents, agents.c.name == scope_settings.c.agent_name)
                )
                .where(scope_settings.c.scope_id == scope_id)
                .limit(1)
            ).first()
            if row is None:
                return _ScopeRoutingTarget(None, None)
            agent_name = str(row.agent_name).strip() if row.agent_name else None
            agent_id = str(row.agent_id).strip() if row.agent_id else None
            return _ScopeRoutingTarget(agent_name, agent_id)
    finally:
        engine.dispose()


def _resolve_scope_agent_name(session_key: str) -> Optional[str]:
    return _resolve_scope_routing_target(session_key).agent_name


def _resolve_agent_target(
    *,
    agent_name: Optional[str],
    session_id: Optional[str],
    session_key: str,
    help_command: str,
    existing_agent_reference: bool = False,
    agent_store: VibeAgentStore | None = None,
) -> _AgentTargetResolution:
    from core.scheduled_tasks import resolve_session_id_target

    store = agent_store if agent_store is not None else _agent_store()
    try:
        requested = None
        if agent_name:
            requested = (
                store.require_reference(agent_name)
                if existing_agent_reference
                else store.require_enabled(agent_name)
            )
        if session_id:
            target = resolve_session_id_target(session_id)
            session_agent = (
                store.require_reference_by_id(target.agent_id)
                if target.agent_id
                else store.require_reference(target.agent_name)
                if target.agent_name
                else None
            )
            if requested is not None and session_agent is not None and requested.name != session_agent.name:
                raise TaskCliError(
                    "agent does not match the existing session agent",
                    code="agent_session_agent_mismatch",
                    hint="Omit --agent when continuing an existing Session, or pass the same Agent name already bound to that Session.",
                    details={
                        "agent": requested.name,
                        "session_id": session_id,
                        "session_agent": session_agent.name,
                    },
                    help_command=help_command,
                )
            if requested is not None and target.agent_backend and requested.backend != target.agent_backend:
                raise TaskCliError(
                    "agent backend does not match the existing session backend",
                    code="agent_session_backend_mismatch",
                    hint="Use an Agent with the same backend as the Session, or create a new Session.",
                    details={
                        "agent": requested.name,
                        "agent_backend": requested.backend,
                        "session_id": session_id,
                        "session_backend": target.agent_backend,
                    },
                    help_command=help_command,
                )
            return _AgentTargetResolution(
                session_agent or requested,
                requested is not None and not existing_agent_reference,
                requested is None or existing_agent_reference,
            )

        if requested is not None:
            return _AgentTargetResolution(
                requested,
                not existing_agent_reference,
                existing_agent_reference,
            )

        if session_key:
            scope_target = _resolve_scope_routing_target(session_key)
            if scope_target.agent_name:
                return _AgentTargetResolution(
                    (
                        store.require_reference_by_id(scope_target.agent_id)
                        if scope_target.agent_id
                        else store.require_reference(scope_target.agent_name)
                    ),
                    False,
                    True,
                )

        default_agent = store.get_default_agent()
        return _AgentTargetResolution(default_agent, default_agent is not None)
    finally:
        if agent_store is None:
            store.close()


def _resolve_agent_for_target(
    *,
    agent_name: Optional[str],
    session_id: Optional[str],
    session_key: str,
    help_command: str,
    existing_agent_reference: bool = False,
    agent_store: VibeAgentStore | None = None,
):
    return _resolve_agent_target(
        agent_name=agent_name,
        session_id=session_id,
        session_key=session_key,
        help_command=help_command,
        existing_agent_reference=existing_agent_reference,
        agent_store=agent_store,
    ).agent


def _resolve_agent_for_session_reservation(
    *,
    agent_name: Optional[str],
    agent_id: Optional[str] = None,
    deliver_key: str,
    help_command: str,
    agent_store: VibeAgentStore | None = None,
) -> Optional[VibeAgent]:
    resolved_agent_name = agent_name
    scope_target = _ScopeRoutingTarget(None, None)
    if not resolved_agent_name:
        scope_target = _resolve_scope_routing_target(deliver_key)
        resolved_agent_name = scope_target.agent_name

    store = agent_store if agent_store is not None else _agent_store()
    try:
        if agent_id:
            return store.require_reference_by_id(agent_id)
        if scope_target.agent_id:
            return store.require_reference_by_id(scope_target.agent_id)
        if resolved_agent_name:
            return store.require_reference(resolved_agent_name)
        return store.get_default_agent()
    finally:
        if agent_store is None:
            store.close()


def _resolve_watch_command(args, *, help_command: str) -> tuple[list[str], Optional[str]]:
    shell_command = (getattr(args, "shell", None) or "").strip()
    raw_command = list(getattr(args, "waiter_command", []) or [])
    if raw_command and raw_command[0] == "--":
        raw_command = raw_command[1:]

    if shell_command and raw_command:
        raise TaskCliError(
            "use either --shell or a command after '--', not both",
            code="conflicting_watch_command_inputs",
            hint="Pass a shell string with --shell, or pass the executable and its args after '--'.",
            help_command=help_command,
        )
    if shell_command:
        return [], shell_command
    if raw_command:
        return raw_command, None
    raise TaskCliError(
        "one of --shell or a command after '--' is required",
        code="missing_watch_command",
        hint="Pass a shell command with --shell, or add the watcher executable and its args after '--'.",
        help_command=help_command,
    )


def _resolve_task_command(args, *, help_command: str) -> tuple[list[str], Optional[str], bool]:
    """Command inputs for a scheduled task, or ``([], None, False)`` for a message task.

    Same two input shapes as ``_resolve_watch_command`` — ``--shell`` XOR a trailing
    ``-- argv`` — with one deliberate difference: neither being present is NOT an
    error here, because a task may instead carry a stored message for an Agent.
    """

    raw_shell = getattr(args, "shell", None)
    shell_command = (raw_shell or "").strip()
    raw_command = list(getattr(args, "command_argv", None) or [])
    argv_present = bool(raw_command)
    if raw_command and raw_command[0] == "--":
        raw_command = raw_command[1:]

    if shell_command and raw_command:
        raise TaskCliError(
            "use either --shell or a command after '--', not both",
            code="conflicting_task_command_inputs",
            hint="Pass a shell string with --shell, or pass the executable and its args after '--'.",
            help_command=help_command,
        )
    if raw_shell is not None and not shell_command:
        raise TaskCliError(
            "--shell cannot be empty",
            code="empty_task_command",
            hint="Pass the shell command to run on schedule, for example --shell './scripts/sync.sh'.",
            help_command=help_command,
        )
    if argv_present and not raw_command:
        raise TaskCliError(
            "a command is required after '--'",
            code="empty_task_command",
            hint="Add the executable and its args after '--', or use --shell for a shell command string.",
            help_command=help_command,
        )
    if shell_command:
        return [], shell_command, True
    if raw_command:
        return raw_command, None, True
    return [], None, False


def _watch_projection_payload(watch: Mapping[str, object], *, brief: bool = False) -> dict:
    """One watch for the CLI: the list row when ``brief``, else full detail.

    ``process_alive`` is a fact about the waiter process, deliberately not a state.
    The row carries it only as ``false`` on an enabled watch -- an observed waiter
    that exited while the row still claims to be armed, the case the Workbench
    marks dead. ``vibe watch show`` prints the observed value, and omits it when
    no waiter runtime has ever been observed.
    """

    if not brief:
        return _definition_detail_payload(watch)
    name = watch.get("name")
    return _present_fields(
        {
            "id": watch.get("id"),
            "name": name,
            # An unnamed watch is labelled by the waiter it runs.
            "command_preview": None if name else _task_command_preview(watch),
            "mode": watch.get("mode"),
            "session_id": watch.get("session_id"),
            "agent_name": watch.get("agent_name"),
            "lifecycle_state": watch.get("lifecycle_state"),
            "lifecycle_detail": watch.get("lifecycle_detail"),
            "lifecycle_finished_at": watch.get("lifecycle_finished_at"),
            # Only ``show --brief`` of a removed definition has one; lists never do.
            "removed_at": watch.get("removed_at"),
            "waiting_since": watch.get("waiting_since"),
            "running_since": watch.get("running_since"),
            "last_event_at": watch.get("last_event_at"),
            "last_exit_code": watch.get("last_exit_code") or None,
            "last_error": watch.get("last_error"),
            "process_alive": (
                False
                if watch.get("enabled")
                and watch.get("process_alive") is False
                and watch.get("lifecycle_state") != "removed"
                else None
            ),
            **({} if watch.get("lifecycle_state") == "removed" else _definition_health_fields(watch)),
        }
    )


def _watch_mutation_payload(
    watch, runtime_entry: Optional[dict[str, object]], reader: SQLiteBackgroundTaskStore | None = None
) -> dict:
    """The projected row a watch mutation just wrote.

    The twin of ``_task_mutation_payload``, and the reason watches needed one:
    they never had a health lookup of their own, so every create / pause /
    resume / update answered with no health at all while the same watch showed
    ``failing`` in ``vibe watch list``. Reading the projection back gives both
    definition types the one answer instead of one answer each.

    ``runtime_entry`` remains the fallback's liveness source; the projected row
    carries its own ``runtime`` and ``process_alive`` from the same heartbeat
    rows the Workbench reads.
    """

    projected = _read_definition_projection(lambda store: store.get_watch(watch.id), reader)
    if projected is None:
        from storage.message_deliveries import public_message_metadata

        projected = watch.to_dict()
        projected["message"] = watch.message or watch.prefix
        projected["metadata"] = public_message_metadata(projected.get("metadata") or {})
        projected["runtime"] = runtime_entry or {}
    return _watch_projection_payload(projected)


def _agent_payload(agent, *, brief: bool = False) -> dict:
    payload = agent.to_dict()
    if brief:
        # ``name`` is the Agent's key. Only a disabled Agent says ``enabled: false``;
        # only an archived one has ``archived_at``.
        return _present_fields(
            {
                "name": payload["name"],
                "backend": payload["backend"],
                "model": payload["model"],
                "reasoning_effort": payload["reasoning_effort"],
                "enabled": None if payload["enabled"] else False,
                "archived_at": payload["archived_at"],
                "source": payload["source"],
                "updated_at": payload["updated_at"],
            }
        )
    return payload


def _run_payload(run: dict, *, brief: bool = False) -> dict:
    """One Run for the CLI: the ``vibe runs list`` row when ``brief``, else full detail."""
    from storage.background import normalize_run_status

    from storage.message_deliveries import public_message_metadata

    normalized = dict(run)
    normalized["status"] = normalize_run_status(normalized.get("status"))
    activity_at = normalized.get("last_activity_at") or normalized.get("started_at")
    activity_basis = (
        "output"
        if normalized.get("last_activity_at")
        else ("start" if activity_at else None)
    )
    if brief:
        return _present_fields(
            {
                "id": normalized.get("id"),
                "run_type": normalized.get("run_type") or normalized.get("request_type"),
                "status": normalized.get("status"),
                "agent_name": normalized.get("agent_name"),
                "session_id": normalized.get("session_id"),
                "definition_id": normalized.get("definition_id") or normalized.get("task_id"),
                "created_at": normalized.get("created_at"),
                "started_at": normalized.get("started_at"),
                "last_activity_at": activity_at,
                "activity_basis": activity_basis,
                "activity_age_seconds": _seconds_since_iso(activity_at),
                "completed_at": normalized.get("completed_at"),
                "error": normalized.get("error"),
                "callback_session_id": normalized.get("callback_session_id"),
                "callback_status": normalized.get("callback_status"),
                "callback_run_id": normalized.get("callback_run_id"),
            }
        )
    metadata = public_message_metadata(normalized.get("metadata") or {})
    normalized["metadata"] = {
        key: value for key, value in metadata.items() if key not in _CLI_INTERNAL_RUN_METADATA_KEYS
    }
    normalized["run_type"] = normalized.get("run_type") or normalized.get("request_type")
    normalized["definition_id"] = normalized.get("definition_id") or normalized.get("task_id")
    # A callback names the Session its result came from only in metadata.
    normalized["source_session_id"] = normalized.get("source_session_id") or metadata.get("source_session_id")
    # ``source_actor`` is printed only when it is not the source Session or parent Run.
    if normalized.get("source_actor") in {normalized.get("source_session_id"), normalized.get("parent_run_id")}:
        normalized["source_actor"] = None
    normalized["cancel_requested"] = normalized.get("cancel_requested") or None
    normalized["definition_deleted"] = normalized.get("definition_deleted") or None
    detail: dict = {}
    for key, value in normalized.items():
        if key not in _CLI_OMITTED_RUN_FIELDS:
            detail[key] = value
        if key == "result_text":
            detail["other_outputs"] = _run_other_outputs(normalized)
    return _present_fields(detail)


def _run_other_outputs(run: Mapping[str, object]) -> list[str]:
    """Reply text the Run delivered that ``result_text`` does not already hold.

    Almost every delivered output is the final reply ``result_text`` repeats; a
    message sent mid-turn, or the only reply of a Run that ended without
    ``result_text``, is not.
    """

    payload = run.get("result_payload")
    outputs = payload.get("outputs") if isinstance(payload, dict) else None
    result_text = str(run.get("result_text") or "")
    texts: list[str] = []
    for output in outputs if isinstance(outputs, list) else []:
        text = output.get("text") if isinstance(output, dict) else None
        if isinstance(text, str) and text.strip() and text not in result_text and text not in texts:
            texts.append(text)
    return texts


def _who_read_result(
    args,
    *,
    caller_env: Optional[Mapping[str, str]] = None,
    engine: Any = None,
) -> tuple[bool, Any]:
    """Return ``(is_json_payload, data)`` for a read-only ``vibe who`` invocation."""
    from core.services.who import Roster, WhoNotFound
    from vibe.who_output import render

    caller_context = caller_context_from_env(caller_env)
    caller = _default_session_id_from_caller(caller_context)
    target = args.session_id
    now = datetime.now(timezone.utc)
    if target and args.all:
        raise ValueError("--all cannot be used with --session-id.")
    owned_engine = engine is None
    if owned_engine:
        engine = _open_session_engine(read_only=True)
    try:
        with engine.connect() as conn:
            # sqlite3 does not begin a read transaction for a bare SELECT.
            # Pin one snapshot before even the Bot lookup, through ranking and
            # row assembly. Releasing the transaction before returning to a pool
            # prevents holding an idle read snapshot open.
            conn.exec_driver_sql("BEGIN")
            try:
                payload = Roster(conn, caller, now).snapshot(
                    session_id=target,
                    handle=args.bot,
                    all_rows=args.all,
                )
            finally:
                try:
                    conn.exec_driver_sql("ROLLBACK")
                except Exception:
                    pass
    except WhoNotFound as exc:
        raise TaskCliError(str(exc), code="not_found") from exc
    finally:
        if owned_engine:
            engine.dispose()
    if args.json:
        return True, _cli_payload("who", **payload)
    return False, render(payload)


def cmd_who(args) -> int:
    from core.services.who import Roster, WhoNotFound, set_line
    from vibe.who_output import render

    setting = args.who_command == 'set'
    help_command = 'vibe who set --help' if setting else 'vibe who --help'
    try:
        if not setting:
            is_json, data = _who_read_result(args)
            if is_json:
                print(_json_text(data, stream=sys.stdout))
            else:
                print(data)
            return 0
        caller_context = caller_context_from_env()
        caller = _default_session_id_from_caller(caller_context)
        target = args.session_id
        now = datetime.now(timezone.utc)
        if target or args.bot or args.all:
            raise ValueError('vibe who set writes only the caller Session\'s own line.')
        if not caller:
            raise TaskCliError(
                'vibe who set requires an Avibe Agent caller Session.',
                code='missing_caller_session',
                hint="Run this from the Agent shell of the Session whose line it is; a line is what a Session says about itself.",
                help_command='vibe who set --help',
            )
        target = caller
        engine = _open_session_engine(read_only=False)
        try:
            with engine.begin() as conn:
                set_line(conn, target, None if args.clear else args.line or '', now)
            with engine.connect() as conn:
                # sqlite3 does not begin a read transaction for a bare SELECT.
                # Pin one snapshot before even the Bot lookup, through ranking and
                # row assembly. Closing the connection releases it before rendering.
                conn.exec_driver_sql("BEGIN")
                payload = Roster(conn, None, now).snapshot(
                    session_id=target, handle=args.bot, all_rows=args.all)
        finally:
            engine.dispose()
        if args.json:
            _print_cli_payload('who', **payload)
        else:
            print(render(payload))
        return 0
    except Exception as exc:
        if isinstance(exc, WhoNotFound):
            exc = TaskCliError(str(exc), code='not_found')
        _print_task_error(exc, help_command=help_command)
        return 1


def cmd_harness_status(args) -> int:
    """Print one bounded operational snapshot across Harness work types."""

    from core.services.harness_status import build_harness_status
    from vibe import internal_client

    try:
        scope = _resolve_session_list_scope(args, help_command="vibe harness status --help")
        request_store = _task_request_store(read_only=True)
        sqlite_store = request_store.sqlite_backend
        if sqlite_store is None:
            raise RuntimeError("Harness status requires the SQLite task store.")
        fetch_limit = MAX_PAGE_LIMIT + 1
        raw_runs = sqlite_store.list_active_runs(limit=fetch_limit, session_id=scope.session_id)
        raw_watches = sqlite_store.list_enabled_definitions(
            "watch",
            limit=fetch_limit,
            session_id=scope.session_id,
        )
        raw_tasks = sqlite_store.list_enabled_definitions(
            "scheduled",
            limit=fetch_limit,
            session_id=scope.session_id,
        )
        runs_truncated = len(raw_runs) > MAX_PAGE_LIMIT

        try:
            response = asyncio.run(
                internal_client.list_running_agents(
                    run_ids=[str(row.get("id")) for row in raw_runs if row.get("id")]
                )
            )
            body = response.get("body") if isinstance(response, dict) else None
            runtime_snapshot = dict(body) if isinstance(body, dict) else {}
            status_code = response.get("status_code") if isinstance(response, dict) else None
            runtime_snapshot["available"] = status_code == 200 and bool(
                runtime_snapshot.get("ok")
            )
            if not runtime_snapshot["available"]:
                runtime_snapshot["error"] = f"The controller returned status {status_code}."
        except internal_client.InternalServerTimeout:
            runtime_snapshot = {
                "available": False,
                "error": "The controller request timed out.",
            }
        except internal_client.InternalServerUnavailable:
            runtime_snapshot = {
                "available": False,
                "error": "The controller is unreachable.",
            }

        # Ownership is a point-in-time controller fact. Keep only Runs that were
        # active on both sides of that snapshot so a Run completing during the
        # request cannot be mislabeled as owner-missing.
        active_run_ids_after = sqlite_store.active_run_ids(
            row.get("id") for row in raw_runs
        )
        raw_runs = [
            row for row in raw_runs if str(row.get("id")) in active_run_ids_after
        ]

        snapshot = build_harness_status(
            runs=raw_runs[:MAX_PAGE_LIMIT],
            watches=raw_watches[:MAX_PAGE_LIMIT],
            tasks=raw_tasks[:MAX_PAGE_LIMIT],
            runtime_snapshot=runtime_snapshot,
            session_id=scope.session_id,
            truncated={
                "runs": runs_truncated,
                "watches": len(raw_watches) > MAX_PAGE_LIMIT,
                "tasks": len(raw_tasks) > MAX_PAGE_LIMIT,
            },
        )
        _print_cli_payload("harness_status", **scope.payload(), **snapshot)
        return 0
    except Exception as exc:
        _print_task_error(exc, help_command="vibe harness status --help")
        return 1


def _seconds_since_iso(timestamp: object) -> float | None:
    if not isinstance(timestamp, str) or not timestamp.strip():
        return None
    text = timestamp.strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        started_at = datetime.fromisoformat(text)
    except ValueError:
        return None
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - started_at).total_seconds())


def _watch_recovery_entry_count(runtime_store: WatchRuntimeStateStore) -> int:
    try:
        runtime_state = runtime_store.load_for_recovery()
    except Exception:
        return 1
    runtime_watches = runtime_state.get("watches") if isinstance(runtime_state, dict) else None
    if not isinstance(runtime_watches, dict):
        return 1
    return sum(
        1
        for entry in runtime_watches.values()
        if isinstance(entry, dict)
        and entry.get("running") is True
        and isinstance(entry.get("pid"), int)
        and not isinstance(entry.get("pid"), bool)
        and entry["pid"] > 0
    )


def _default_watch_startup_timeout_seconds(
    *,
    stable_running_seconds: float = WATCH_STARTUP_STABLE_RUNNING_SECONDS,
    recovery_entry_count: int = 0,
) -> float:
    from core.watches import WATCH_RECONCILE_INTERVAL_SECONDS, WATCH_RECOVERY_ENTRY_TIMEOUT_SECONDS

    recovery_budget = max(0, recovery_entry_count) * WATCH_RECOVERY_ENTRY_TIMEOUT_SECONDS
    return (
        WATCH_RECONCILE_INTERVAL_SECONDS
        + recovery_budget
        + stable_running_seconds
        + WATCH_STARTUP_JITTER_BUFFER_SECONDS
    )


async def _wait_for_watch_startup(
    store: ManagedWatchStore,
    runtime_store: WatchRuntimeStateStore,
    watch_id: str,
    *,
    timeout_seconds: float | None = None,
    poll_interval_seconds: float = 0.1,
    stable_running_seconds: float = WATCH_STARTUP_STABLE_RUNNING_SECONDS,
    reader: SQLiteBackgroundTaskStore | None = None,
):
    """Confirm a new Watch's first cycle, sleeping asynchronously between short reads.

    The controller serves this wait, so it holds no runtime-work worker while the
    Watch service it is waiting on needs one, and every read -- an error's
    projection included, through the lent ``reader`` -- runs off the loop.
    """

    from core.watches import ManagedWatch

    async def projection(watch, runtime_entry) -> dict:
        return await asyncio.to_thread(_watch_mutation_payload, watch, runtime_entry, reader)

    def observe(*, with_runtime: bool):
        backend = store.sqlite_backend
        if backend is not None:
            # Read this definition and its keyed runtime projection only. A busy
            # database changes data_version every poll; refreshing the shared
            # mirror here used to hydrate every historical Watch at 10 Hz.
            row = (reader or backend).get_watch(watch_id)
            if row is None:
                return None, None
            return ManagedWatch.from_dict(row), row.get("runtime")
        # The legacy file backend has no by-id query.
        store.maybe_reload()
        watch = store.get_watch(watch_id)
        if watch is None and not with_runtime:
            return None, None
        return watch, runtime_store.load().get("watches", {}).get(watch_id)

    inspect_command = f"vibe watch show {watch_id}"
    if timeout_seconds is None:
        timeout_seconds = _default_watch_startup_timeout_seconds(
            stable_running_seconds=stable_running_seconds,
            recovery_entry_count=await asyncio.to_thread(_watch_recovery_entry_count, runtime_store),
        )
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        watch, runtime_entry = await asyncio.to_thread(observe, with_runtime=False)
        if watch is None:
            raise TaskCliError(
                f"watch '{watch_id}' could not be verified because it disappeared during startup",
                code="watch_startup_failed",
                hint="Recreate the watch, then inspect its first-cycle state before reporting that monitoring is active.",
                example=inspect_command,
                help_command=inspect_command,
                details={"watch_id": watch_id},
            )
        if watch.last_error and not watch.enabled:
            raise TaskCliError(
                f"watch '{watch.name or watch.id}' failed during startup and has already been disabled",
                code="watch_startup_failed",
                hint="Inspect the stored watch error, fix the waiter or its dependencies, then recreate the watch if monitoring should continue.",
                example=inspect_command,
                help_command=inspect_command,
                details={"watch": await projection(watch, runtime_entry)},
            )
        # NO_EVENT_EXIT_CODE is a clean finish too: a once watch whose first cycle
        # already decided there is nothing to report has completed, not hung.
        if (
            watch.mode == "once"
            and watch.last_finished_at
            and not watch.last_error
            and watch.last_exit_code in (0, NO_EVENT_EXIT_CODE)
        ):
            return watch, runtime_entry
        if runtime_entry and runtime_entry.get("running"):
            stable_for = _seconds_since_iso(runtime_entry.get("started_at")) or _seconds_since_iso(watch.last_started_at)
            if stable_for is not None and stable_for >= stable_running_seconds:
                return watch, runtime_entry
        await asyncio.sleep(poll_interval_seconds)

    watch, runtime_entry = await asyncio.to_thread(observe, with_runtime=True)
    if watch is not None and watch.last_error and not watch.enabled:
        raise TaskCliError(
            f"watch '{watch.name or watch.id}' failed during startup and has already been disabled",
            code="watch_startup_failed",
            hint="Inspect the stored watch error, fix the waiter or its dependencies, then recreate the watch if monitoring should continue.",
            example=inspect_command,
            help_command=inspect_command,
            details={"watch": await projection(watch, runtime_entry)},
        )
    raise TaskCliError(
        f"watch '{watch_id}' was created but startup was not confirmed within {timeout_seconds:.0f} second(s)",
        code="watch_startup_unconfirmed",
        hint="Confirm that the Avibe service is running, then inspect the watch state before reporting that monitoring is active.",
        example=inspect_command,
        help_command=inspect_command,
        details={"watch": await projection(watch, runtime_entry) if watch is not None else {"id": watch_id}},
    )


#: Flags that only mean something for a definition that talks to an Agent Session.
#: Attribute name -> the flag as the user typed it, for the refusal message.
_TASK_SESSION_FLAG_ARGS: tuple[tuple[str, str], ...] = (
    ("session_id", "--session-id"),
    ("create_session", "--create-session"),
    ("create_session_per_run", "--create-session-per-run"),
    ("same_scope", "--same-scope"),
    ("scope_id", "--scope-id"),
    ("agent", "--agent"),
)

_TASK_MESSAGE_FLAG_ARGS: tuple[tuple[str, str], ...] = (
    ("message", "--message"),
    ("message_file", "--message-file"),
)


def _explicit_flag_names(args, candidates: tuple[tuple[str, str], ...]) -> list[str]:
    """Which of ``candidates`` the user actually passed, in declaration order."""

    present: list[str] = []
    for attribute, flag in candidates:
        value = getattr(args, attribute, None)
        if isinstance(value, bool):
            if value:
                present.append(flag)
        elif value is not None and str(value).strip():
            present.append(flag)
    return present


def _reject_session_flags_for_command_task(args, *, help_command: str) -> None:
    """A pure command task has no Session, so Session-shaped flags are inert config."""

    offenders = _explicit_flag_names(args, _TASK_SESSION_FLAG_ARGS)
    if not offenders:
        return
    raise TaskCliError(
        "a pure command task has no Agent session; use --on-failure agent to attach one",
        code="session_flags_with_command_task",
        hint=(
            "Drop "
            + ", ".join(offenders)
            + ", or add --on-failure agent so a failed run has an Agent Session to report into."
        ),
        example="vibe task add --cron '0 3 * * *' --shell './scripts/sync.sh'",
        help_command=help_command,
        details={"flags": offenders},
    )


def _reject_command_session_creation(args, *, help_command: str) -> None:
    if getattr(args, "create_session", False) or getattr(args, "create_session_per_run", False):
        raise TaskCliError(
            "command failure reports use an existing Session",
            code="command_requires_existing_owner",
            hint="Use --session-id, or omit it to use the creating Session when present.",
            help_command=help_command,
        )


def _validate_task_timeout(timeout: Optional[float], *, help_command: str) -> None:
    # ``isfinite`` and not just ``>= 0``: ``float("inf") >= 0`` is True, so ``--timeout
    # inf`` used to be stored and then waited on forever, while every reader of the
    # definition -- JSON output, the Workbench -- rejects a non-finite number and shows
    # the default instead. The documented spelling for "no timeout" is 0.
    if timeout is None or (math.isfinite(timeout) and timeout >= 0):
        return
    raise TaskCliError(
        "--timeout must be a finite number of seconds >= 0",
        code="invalid_timeout",
        hint="Use 0 for no timeout, or a positive number of seconds.",
        help_command=help_command,
        details={"timeout": timeout},
    )


def _validate_task_action_matrix(
    args,
    *,
    has_command: bool,
    requested_on_failure: Optional[str],
    effective_on_failure: str,
    help_command: str,
) -> None:
    """Which combinations of message, command and failure policy are creatable.

    One place rather than scattered guards, because the interesting failures are all
    CROSS-flag: a policy or a timeout that nothing would consume, a message no Agent
    would ever read, and Session flags on a definition that has no Session at all.
    """

    timeout = getattr(args, "timeout", None)
    if not has_command:
        if requested_on_failure is not None:
            raise TaskCliError(
                "--on-failure only applies to command tasks",
                code="on_failure_requires_command",
                hint="Add --shell or a command after '--', or drop --on-failure.",
                example="vibe task add --cron '0 3 * * *' --shell './scripts/sync.sh' --on-failure agent --message 'Diagnose the failure.'",
                help_command=help_command,
            )
        if timeout is not None:
            raise TaskCliError(
                "--timeout only applies to command tasks",
                code="timeout_requires_command",
                hint="Add --shell or a command after '--', or drop --timeout.",
                help_command=help_command,
            )
    _validate_task_timeout(timeout, help_command=help_command)
    message_flags = _explicit_flag_names(args, _TASK_MESSAGE_FLAG_ARGS)
    if has_command and message_flags and effective_on_failure == "none":
        raise TaskCliError(
            "a stored message needs an Agent to read it",
            code="message_without_consumer",
            hint="Add --on-failure agent so the message is sent when a run fails, or drop the message.",
            example="vibe task add --cron '0 3 * * *' --shell './scripts/sync.sh' --on-failure agent --message 'The nightly sync failed. Diagnose it.'",
            help_command=help_command,
            details={"flags": message_flags},
        )
    if not has_command and not message_flags:
        raise TaskCliError(
            "one of --message, --message-file, --shell, or a command after '--' is required",
            code="missing_task_action",
            hint=(
                "Use --message for a scheduled Agent turn, or --shell for a scheduled command "
                "that runs with no Agent involved."
            ),
            example="vibe task add --cron '0 3 * * *' --shell './scripts/sync.sh'",
            help_command=help_command,
        )


def cmd_task_add(args):
    return _control_command("task.add", args)


def _task_add(args, invocation: _ServiceInvocation) -> dict:
    stores = invocation.stores
    reserved_session_id: Optional[str] = None
    try:
        caller_context = caller_context_from_env(invocation.caller_env)
        caller_user_context = caller_resource_user_context(caller_context)
        command, shell_command, has_command = _resolve_task_command(
            args,
            help_command="vibe task add --help",
        )
        requested_on_failure = getattr(args, "on_failure", None)
        schedule_type = "cron" if args.cron else "at"
        automatic = has_command and requested_on_failure is None
        effective_on_failure = "auto" if automatic else requested_on_failure or "none"
        # Without an owner the report takes the notice path; creating a Session
        # just to receive the report would hide it from the actual owner.
        reports_failure = has_command and effective_on_failure != "none"
        if reports_failure:
            _reject_command_session_creation(args, help_command="vibe task add --help")
        has_owner = bool(_explicit_flag_names(args, _TASK_SESSION_FLAG_ARGS))
        if reports_failure and not has_owner:
            implicit_id = _default_session_id_from_caller(caller_context)
            if implicit_id:
                from core.scheduled_tasks import UnresolvableSessionTarget, resolve_session_id_target

                # Provenance survives its Session. Only bind a usable maintainer;
                # an explicit target, a denied admission, or a store fault must
                # still follow the existing error path rather than reroute work.
                try:
                    resolve_session_id_target(implicit_id, read_only=True)
                except UnresolvableSessionTarget as exc:
                    if exc.reason not in {"missing", "archived"}:
                        raise
                else:
                    has_owner = True
        is_pure_command = has_command and (not reports_failure or not has_owner)
        _validate_task_action_matrix(
            args,
            has_command=has_command,
            requested_on_failure=requested_on_failure,
            effective_on_failure="none" if is_pure_command else effective_on_failure,
            help_command="vibe task add --help",
        )
        if is_pure_command:
            _reject_session_flags_for_command_task(args, help_command="vibe task add --help")
            # Deliberately BEFORE any caller default is applied: inside an Avibe Agent
            # shell ``AVIBE_SESSION_ID`` would otherwise bind this task to the calling
            # conversation, and a pure cron command could not be created from chat at all.
            session_policy = None
            session_id = None
            session_key = ""
            agent_name = None
            expected_enabled_agent_id = None
            expected_reference_agent_id = None
            scope_key = None
            message = ""
            session_target = None
            delivery_target = None
            raw_cwd = (getattr(args, "cwd", None) or "").strip()
            cwd = (
                _resolve_existing_cwd(
                    raw_cwd,
                    help_command="vibe task add --help",
                    code="cwd_not_found",
                    label="task",
                    invocation_cwd=invocation.cwd,
                    invocation_home=invocation.home,
                )
                if raw_cwd
                else _invocation_directory(invocation.cwd, help_command="vibe task add --help")
            )
            session_workdir = None
        else:
            # The defaulted target is the definition's ``session_id``; no notice repeats it.
            _apply_caller_session_default(args, caller_context)
            session_policy = _validate_definition_session_policy(
                args,
                schedule_type=schedule_type,
                help_command="vibe task add --help",
                allow_caller_session_default=caller_context is not None,
            )
            scope_key = _resolve_definition_scope_key(args, caller_context=caller_context, help_command="vibe task add --help")
            # Optional only for an escalating command task, where the Agent turn is a
            # failure notice and the stored message is extra triage guidance.
            message = (
                _resolve_message_input(
                    args,
                    help_command="vibe task add --help",
                    example_command="vibe task add --session-id sesk8m4q2p7x --cron '0 * * * *'",
                )
                if not has_command or _explicit_flag_names(args, _TASK_MESSAGE_FLAG_ARGS)
                else ""
            )
            session_id = _resolve_session_target_args(
                args,
                required=session_policy == "existing",
                help_command="vibe task add --help",
            )
            session_key = ""
            # Before the reservation and before the definition row: a stored
            # schedule fires under the authority written with it, so the Session
            # it will speak in is admitted while the caller is still here to be
            # told no.
            command_target = _require_cli_turn_authority(
                session_id,
                session_key=session_key,
                help_command="vibe task add --help",
            )
            cwd = _resolve_definition_session_cwd(
                explicit_cwd=getattr(args, "cwd", None),
                existing_cwd=None,
                session_policy=session_policy,
                scoped_session=_has_modern_scope_target(args),
                has_command=has_command,
                help_command="vibe task add --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
            session_workdir = cwd
            cwd = _command_definition_spawn_cwd(
                cwd,
                has_command=has_command,
                session_policy=session_policy,
                explicit_cwd=getattr(args, "cwd", None),
                help_command="vibe task add --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
            if automatic and not getattr(args, "cwd", None) and session_policy == "existing":
                # Naming (or inheriting) the maintainer must not move a relative command.
                cwd = _invocation_directory(invocation.cwd, help_command="vibe task add --help")
            agent_resolution = _resolve_agent_target(
                agent_name=getattr(args, "agent", None),
                session_id=session_id,
                session_key=session_key or scope_key or "",
                help_command="vibe task add --help",
                agent_store=stores.agent_store,
            )
            agent = agent_resolution.agent
            agent_name = agent.name if agent else None
            expected_enabled_agent_id, expected_reference_agent_id = _agent_write_guard_ids(
                agent_resolution
            )
            # Where every future fire lands, admitted before the definition row.
            # A named target whose Session is still future, a per-run definition
            # that reserves one on each fire, and a reserved reusable Session all
            # ask the reservation writer's question; the first two ask it here.
            _require_cli_target_placement(command_target, agent=agent, agent_name=agent_name)
            if session_policy == "create_per_run":
                _require_cli_placement_authority(
                    scope_key or "",
                    agent=agent,
                    agent_name=agent_name,
                )
            elif session_policy == "create_once":
                session_id = _reserve_definition_session(
                    agent_name=agent_name,
                    agent_id=agent.id if agent else None,
                    deliver_key=scope_key or "",
                    # The SESSION half, captured before the command's overwrote it. The
                    # two agree here today, but reading the command's answer is what
                    # made the update path place a Session in a subprocess directory,
                    # and the same line is the one that would do it here.
                    workdir=session_workdir,
                    help_command="vibe task add --help",
                    require_enabled_agent=expected_enabled_agent_id is not None,
                    expected_reference_agent_id=expected_reference_agent_id,
                    agent_store=stores.agent_store,
                )
                reserved_session_id = session_id
            session_target, delivery_target = _validate_definition_delivery_target(
                session_policy=session_policy,
                session_id=session_id,
                session_key=session_key,
                post_to=None,
                deliver_key=None,
                scope_key=scope_key,
                help_command="vibe task add --help",
            )
        metadata = _definition_metadata_with_scope(
            caller_context,
            scope_id=scope_key,
            # ``session_workdir`` describes a Session this definition will create, which
            # is a different question from ``cwd`` -- where its command runs. A pure
            # command task creates no Session at all, and a per-run one lets its Session
            # keep whatever workdir creation resolves (see
            # ``_command_definition_spawn_cwd``, which answers only the command's half).
            session_workdir=session_workdir,
        )
        if has_command:
            metadata["on_failure"] = effective_on_failure
        # The invoking client's own local zone, as when it resolved this itself.
        timezone_name = args.timezone or getattr(args, "invocation_timezone", None) or _default_timezone_name()
        try:
            timezone = ZoneInfo(timezone_name)
        except Exception as exc:
            raise TaskCliError(
                f"invalid timezone: {timezone_name}",
                code="invalid_timezone",
                hint="Use a valid IANA timezone such as UTC, Asia/Shanghai, or America/Los_Angeles.",
                example="Asia/Shanghai",
                help_command="vibe task add --help",
                details={"timezone": timezone_name},
            ) from exc
        store = stores.task_store

        if args.cron:
            _validate_task_cron(args.cron, timezone, help_command="vibe task add --help")
            task = store.add_task(
                name=_normalize_task_name(getattr(args, "name", None)),
                session_key=session_key,
                session_id=session_id,
                prompt=message,
                schedule_type="cron",
                agent_name=agent_name,
                session_policy=session_policy,
                cwd=cwd,
                cron=args.cron,
                timezone_name=timezone_name,
                shell_command=shell_command or None,
                command=command or None,
                timeout_seconds=getattr(args, "timeout", None),
                metadata=metadata,
                expected_enabled_agent_id=expected_enabled_agent_id,
                expected_reference_agent_id=expected_reference_agent_id,
                user_context=caller_user_context,
            )
        else:
            try:
                run_at = _normalize_run_at(args.at, timezone_name)
            except ValueError as exc:
                raise TaskCliError(
                    f"invalid --at timestamp: {args.at}",
                    code="invalid_run_at",
                    hint="Use ISO 8601, for example 2026-03-31T09:00:00+08:00 or 2026-03-31T09:00:00.",
                    example="2026-03-31T09:00:00+08:00",
                    help_command="vibe task add --help",
                    details={"at": args.at, "timezone": timezone_name},
                ) from exc
            task = store.add_task(
                name=_normalize_task_name(getattr(args, "name", None)),
                session_key=session_key,
                session_id=session_id,
                prompt=message,
                schedule_type="at",
                agent_name=agent_name,
                session_policy=session_policy,
                cwd=cwd,
                run_at=run_at,
                timezone_name=timezone_name,
                shell_command=shell_command or None,
                command=command or None,
                timeout_seconds=getattr(args, "timeout", None),
                metadata=metadata,
                expected_enabled_agent_id=expected_enabled_agent_id,
                expected_reference_agent_id=expected_reference_agent_id,
                user_context=caller_user_context,
            )
        reserved_session_id = None
        warnings = _collect_target_warnings(session_target, delivery_target)
        task_payload = _task_mutation_payload(task, stores.definition_reader)
        return _definition_payload(task_payload, warnings=warnings)
    except Exception:
        if reserved_session_id:
            _release_cli_session_reservation(
                reserved_session_id,
                reason="task creation failed before its Session reservation was adopted",
            )
        raise


def _task_list_payload(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
    reader: SQLiteBackgroundTaskStore | None = None,
) -> dict:
    with _definition_read_store(reader) as store:
        page_result = store.list_scheduled_tasks_page(
            query=query,
            session_id=scope.session_id,
            page_request=page_request,
            include_successful_finished=include_finished,
            enabled_first=True,
        )
    command = ["vibe", "task", "list", *scope.command_args()]
    if include_finished:
        command.append("--include-finished")
    _add_optional_arg(command, "--q", query)
    return _definition_list_payload(
        page_result,
        payload_for_item=lambda task: _task_projection_payload(task, brief=True),
        command=command,
        scope=scope,
    )


def cmd_task_list(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
):
    print(
        _json_text(
            _task_list_payload(
                scope=scope,
                include_finished=include_finished,
                query=query,
                page_request=page_request,
            ),
            stream=sys.stdout,
        )
    )
    return 0


def cmd_task_show(task_id: str, *, brief: bool = False):
    with _definition_read_store() as store:
        task = store.get_scheduled_task(task_id, include_removed=True)
    if task is None:
        _print_task_error(_missing_definition_error("scheduled", task_id, action="show"))
        return 1
    task_payload = _task_projection_payload(task, brief=brief)
    _print_definition_payload(task_payload)
    return 0


def cmd_task_set_enabled(task_id: str, enabled: bool):
    return _control_command("task.resume" if enabled else "task.pause", argparse.Namespace(task_id=task_id))


def _task_set_enabled(task_id: str, enabled: bool, invocation: _ServiceInvocation) -> dict:
    from storage.background import DefinitionWriteConflict, TaskResumeBlocked, TaskScheduleRetired

    stores = invocation.stores
    store = stores.task_store
    task = store.get_task(task_id)
    if task is None:
        action = "resume" if enabled else "pause"
        raise _missing_definition_error("scheduled", task_id, action=action, reader=stores.definition_reader)
    try:
        updated = store.set_enabled(task_id, enabled)
    except TaskResumeBlocked as exc:
        raise TaskCliError(
            i18n_t("error.taskOwnerUnavailable.message"),
            code=exc.code,
            hint=i18n_t("error.taskOwnerUnavailable.hint", id=task_id),
            help_command=f"vibe task remove {task_id}",
            details={
                "task_id": task_id,
                "owner_session_id": exc.owner_session_id,
            },
        ) from exc
    except TaskScheduleRetired as exc:
        raise TaskCliError(
            i18n_t("error.taskScheduleRetired.message"),
            code=exc.code,
            hint=i18n_t("error.taskScheduleRetired.hint", id=task_id),
            help_command=f"vibe task update {task_id} --help",
            details={"task_id": task_id},
        ) from exc
    except DefinitionWriteConflict as exc:
        # Pause/resume is also a full-row write, so it is refused when a teardown
        # changed the definition first. Reporting the switch as flipped would be a lie
        # about a row this command did not write.
        raise _definition_conflict_cli_error(
            exc,
            help_command="vibe task list",
            details={"task_id": task_id},
        ) from exc
    return _definition_payload(_task_mutation_payload(updated, stores.definition_reader))


def cmd_task_remove(task_id: str):
    return _control_command("task.remove", argparse.Namespace(task_id=task_id))


def _task_remove(task_id: str, invocation: _ServiceInvocation) -> dict:
    stores = invocation.stores
    if not stores.task_store.remove_task(task_id):
        raise _missing_definition_error("scheduled", task_id, action="remove", reader=stores.definition_reader)
    return _cli_payload("run_definition", removed_id=task_id)


def _explicit_task_command_update_flags(args) -> list[str]:
    """Command-shaped update flags the user passed, in declaration order."""

    present: list[str] = []
    if getattr(args, "shell", None) is not None:
        present.append("--shell")
    if getattr(args, "command_argv", None) is not None:
        present.append("--")
    if getattr(args, "on_failure", None) is not None:
        present.append("--on-failure")
    if getattr(args, "timeout", None) is not None:
        present.append("--timeout")
    return present


def _resolve_definition_name_update(args, task, *, help_command: str) -> Optional[str]:
    if getattr(args, "name", None) is not None and getattr(args, "clear_name", False):
        raise TaskCliError(
            "use either --name or --clear-name, not both",
            code="conflicting_name_update",
            hint="Pass a new name with --name, or remove the stored name with --clear-name.",
            help_command=help_command,
        )
    if getattr(args, "clear_name", False):
        return None
    if getattr(args, "name", None) is not None:
        return _normalize_task_name(args.name)
    return task.name


def _validate_task_cron(cron: str, timezone: ZoneInfo, *, help_command: str) -> None:
    """Refuse a cron the scheduler cannot parse or whose weekday digits are ambiguous."""
    from apscheduler.triggers.cron import CronTrigger
    from core.cron_weekday import ambiguous_weekday_field, weekday_readings

    try:
        CronTrigger.from_crontab(cron, timezone=timezone)
    except ValueError as exc:
        raise TaskCliError(
            f"invalid cron expression: {cron}",
            code="invalid_cron",
            hint="Use standard 5-field crontab format: minute hour day-of-month month day-of-week.",
            example="0 * * * *",
            help_command=help_command,
            details={"cron": cron},
        ) from exc
    weekday = ambiguous_weekday_field(cron)
    if weekday is None:
        return
    hint = "Write weekday names (mon, tue, wed, thu, fri, sat, sun); they mean the same day everywhere."
    avibe_reading, crontab_reading = weekday_readings(weekday)
    if avibe_reading is not None and crontab_reading is not None:
        readings = f"Avibe (APScheduler) reads it as {avibe_reading}; crontab(5) reads it as {crontab_reading}."
        hint = f"{readings} {hint}"
    raise TaskCliError(
        f"Cron weekday field uses numbers: {weekday}",
        code="ambiguous_cron_weekday",
        hint=hint,
        example="0 9 * * mon-fri",
        help_command=help_command,
        details={"cron": cron, "day_of_week": weekday},
    )


def _resolve_definition_schedule_update(
    args,
    task,
    *,
    help_command: str,
) -> tuple[str, Optional[str], Optional[str], str]:
    """``(schedule_type, cron, run_at, timezone_name)`` for one stored definition."""

    timezone_name = args.timezone or task.timezone
    try:
        timezone = ZoneInfo(timezone_name)
    except Exception as exc:
        raise TaskCliError(
            f"invalid timezone: {timezone_name}",
            code="invalid_timezone",
            hint="Use a valid IANA timezone such as UTC, Asia/Shanghai, or America/Los_Angeles.",
            example="Asia/Shanghai",
            help_command=help_command,
            details={"timezone": timezone_name},
        ) from exc

    if args.cron and args.at:
        raise TaskCliError(
            "use either --cron or --at when updating the schedule",
            code="conflicting_schedule_inputs",
            hint="Pass only one schedule update flag at a time.",
            help_command=help_command,
        )
    if args.cron:
        _validate_task_cron(args.cron, timezone, help_command=help_command)
        return "cron", args.cron, None, timezone_name
    if args.at:
        try:
            run_at = _normalize_run_at(args.at, timezone_name)
        except ValueError as exc:
            raise TaskCliError(
                f"invalid --at timestamp: {args.at}",
                code="invalid_run_at",
                hint="Use ISO 8601, for example 2026-03-31T09:00:00+08:00 or 2026-03-31T09:00:00.",
                example="2026-03-31T09:00:00+08:00",
                help_command=help_command,
                details={"at": args.at, "timezone": timezone_name},
            ) from exc
        if datetime.fromisoformat(run_at) <= datetime.now(timezone):
            raise TaskCliError("--at must be in the future", code="invalid_run_at", help_command=help_command)
        return "at", None, run_at, timezone_name
    return task.schedule_type, task.cron, task.run_at, timezone_name


def _merge_task_command_update(
    args,
    task,
    *,
    help_command: str,
) -> tuple[Optional[str], Optional[list[str]], Optional[float]]:
    """Stored command fields with the provided flags applied.

    ``update_command_fields`` is all-or-nothing across the three columns, so an edit
    that names only one of them still has to send the other two back unchanged.
    """

    shell_command = task.shell_command
    command = task.command
    if getattr(args, "shell", None) is not None or getattr(args, "command_argv", None) is not None:
        resolved_command, resolved_shell, _has_command = _resolve_task_command(args, help_command=help_command)
        shell_command = resolved_shell
        command = resolved_command or None
    requested_timeout = getattr(args, "timeout", None)
    _validate_task_timeout(requested_timeout, help_command=help_command)
    timeout_seconds = requested_timeout if requested_timeout is not None else task.timeout_seconds
    return shell_command, command, timeout_seconds


def _task_update_pure_command(args, store, task, invocation: _ServiceInvocation, *, expected_state) -> dict:
    """Update a command task that has no Session, Agent, or delivery target.

    Kept off the main update path on purpose: that path resolves an Agent, defaults a
    Session policy to ``existing`` and validates a delivery target, all of which would
    invent bindings for a definition that deliberately has none — and would drop the
    stored ``cwd`` on the way, because ``existing`` Sessions own their own workdir.
    """

    help_command = "vibe task update --help"
    _reject_session_flags_for_command_task(args, help_command=help_command)
    name = _resolve_definition_name_update(args, task, help_command=help_command)
    schedule_type, cron, run_at, timezone_name = _resolve_definition_schedule_update(
        args,
        task,
        help_command=help_command,
    )
    shell_command, command, timeout_seconds = _merge_task_command_update(
        args,
        task,
        help_command=help_command,
    )
    raw_cwd = (getattr(args, "cwd", None) or "").strip()
    cwd = (
        _resolve_existing_cwd(
            raw_cwd,
            help_command=help_command,
            code="cwd_not_found",
            label="task",
            invocation_cwd=invocation.cwd,
            invocation_home=invocation.home,
        )
        if raw_cwd
        else task.cwd
    )
    metadata = dict(task.metadata or {})
    if getattr(args, "on_failure", None) is not None:
        metadata["on_failure"] = args.on_failure

    changes = {
        "name": name,
        "schedule_type": schedule_type,
        "cwd": cwd,
        "cron": cron,
        "run_at": run_at,
        "timezone": timezone_name,
        "metadata": metadata,
        "shell_command": shell_command,
        "command": command,
        "timeout_seconds": timeout_seconds,
    }
    current = {
        "name": task.name,
        "schedule_type": task.schedule_type,
        "cwd": task.cwd,
        "cron": task.cron,
        "run_at": task.run_at,
        "timezone": task.timezone,
        "metadata": task.metadata,
        "shell_command": task.shell_command,
        "command": task.command,
        "timeout_seconds": task.timeout_seconds,
    }
    if changes == current:
        raise TaskCliError(
            "no task fields were changed",
            code="no_task_changes",
            hint="Pass at least one field to update, such as --name, --cron, --shell, or --timeout.",
            help_command=help_command,
            details={"task_id": args.task_id},
        )

    updated = store.update_task(
        args.task_id,
        expected_state=expected_state,
        name=name,
        session_key=task.session_key,
        session_id=task.session_id,
        prompt=task.prompt,
        schedule_type=schedule_type,
        agent_name=task.agent_name,
        session_policy=task.session_policy,
        post_to=task.post_to,
        deliver_key=task.deliver_key,
        cwd=cwd,
        update_cwd=True,
        cron=cron,
        run_at=run_at,
        timezone_name=timezone_name,
        shell_command=shell_command,
        command=command,
        timeout_seconds=timeout_seconds,
        update_command_fields=True,
        metadata=metadata,
    )
    return _definition_payload(_task_update_payload(updated, invocation.stores.definition_reader))


def cmd_task_update(args):
    return _control_command("task.update", args)


def _task_update(args, invocation: _ServiceInvocation) -> dict:
    from core.scheduled_tasks import BINDING_FOLLOWS_SESSION_METADATA_KEY
    from storage.background import DefinitionWriteConflict, TaskScheduleRetired

    stores = invocation.stores
    reserved_session_id: Optional[str] = None
    try:
        store = stores.task_store
        task = store.get_task(args.task_id)
        if task is None:
            raise _missing_definition_error("scheduled", args.task_id, action="update", reader=stores.definition_reader)
        expected_state = store._read_state(task)

        # A definition is either a scheduled Agent message or a scheduled command, and
        # the two shapes are not convertible in place: switching would leave the other
        # shape's columns (a session binding, or a command line) stored as dead config.
        command_flags = _explicit_task_command_update_flags(args)
        message_flags = _explicit_flag_names(args, _TASK_MESSAGE_FLAG_ARGS)
        #
        # Scoped to ``on_failure=none``, because only THERE is a message a mode switch.
        # An escalating command task already stores one -- it is the guidance the
        # failure turn carries, and ``cmd_task_add`` REQUIRES that mode for a message
        # to be legal beside a command (``message_without_consumer``). Rejecting it for
        # every command task forbade the exact shape the add path blesses, so the
        # guidance could only be reworded by deleting and recreating the task.
        if task.has_command and task.on_failure != "none":
            _reject_command_session_creation(args, help_command="vibe task update --help")
        unbound_command = task.has_command and (task.on_failure == "none" or not (
            task.session_policy or task.session_id or task.session_key or getattr(args, "session_id", None)
        ))
        if unbound_command and message_flags:
            raise TaskCliError(
                "this task runs a command, so its message inputs cannot be changed",
                code="task_mode_immutable",
                hint="Remove this task and create it again to move between command and message tasks.",
                help_command="vibe task update --help",
                details={"task_id": args.task_id, "kind": "command", "flags": message_flags},
            )
        if not task.has_command and command_flags:
            raise TaskCliError(
                "this task sends a stored message, so command inputs cannot be added",
                code="task_mode_immutable",
                hint="Remove this task and create it again with --shell to make it a command task.",
                help_command="vibe task update --help",
                details={"task_id": args.task_id, "kind": "message", "flags": command_flags},
            )
        requested_on_failure = getattr(args, "on_failure", None)
        if requested_on_failure is not None and requested_on_failure != task.on_failure:
            raise TaskCliError(
                f"cannot change failure handling from '{task.on_failure}' to '{requested_on_failure}'",
                code="task_mode_immutable",
                hint=(
                    "Escalation decides whether this task owns an Agent Session at all. "
                    "Remove this task and create it again with the failure handling you want."
                ),
                help_command="vibe task update --help",
                details={
                    "task_id": args.task_id,
                    "on_failure": task.on_failure,
                    "requested_on_failure": requested_on_failure,
                },
            )
        if unbound_command:
            return _task_update_pure_command(args, store, task, invocation, expected_state=expected_state)

        if getattr(args, "reset_delivery", False) and (
            getattr(args, "scope_id", None) is not None
            or bool(getattr(args, "same_scope", False))
        ):
            raise TaskCliError(
                "use either --reset-delivery or a new delivery flag, not both",
                code="conflicting_delivery_target",
                hint="Pass --reset-delivery to clear delivery overrides, or pass --scope-id/--same-scope to replace placement.",
                help_command="vibe task update --help",
            )
        caller_context = caller_context_from_env(invocation.caller_env)
        caller_user_context = caller_resource_user_context(caller_context)
        scope_arg_present = (getattr(args, "scope_id", None) is not None) or bool(getattr(args, "same_scope", False))
        if scope_arg_present and not (
            bool(getattr(args, "create_session", False)) or bool(getattr(args, "create_session_per_run", False))
        ):
            raise TaskCliError(
                "scope placement flags only apply when creating Sessions",
                code="scope_without_session_creation",
                hint="Use --create-session or --create-session-per-run with --scope-id/--same-scope, or omit the scope placement flag.",
                help_command="vibe task update --help",
            )
        requested_scope_key = _resolve_definition_scope_key(
            args,
            caller_context=caller_context,
            help_command="vibe task update --help",
        )
        session_id_update = _resolve_session_target_args(
            args,
            required=False,
            help_command="vibe task update --help",
        )
        if session_id_update is not None:
            session_id = session_id_update
            session_key = ""
        else:
            session_id = task.session_id
            session_key = task.session_key
        if getattr(args, "reset_delivery", False):
            post_to = None
            deliver_key = None
        else:
            post_to = task.post_to
            deliver_key = task.deliver_key
        metadata = dict(task.metadata or {})
        if requested_scope_key:
            metadata["session_scope_id"] = requested_scope_key
        elif scope_arg_present:
            metadata.pop("session_scope_id", None)

        name = _resolve_definition_name_update(args, task, help_command="vibe task update --help")

        # Rejected rather than silently resolved, exactly as ``--name`` /
        # ``--clear-name`` above. The two flags mean opposite things and the pair had
        # no single sensible reading: ``--clear-agent`` won for ``agent_name`` (→
        # None) while the mere PRESENCE of ``--agent`` set
        # ``explicit_agent_requested``, which POPS the follow-the-session marker. The
        # definition then looked like "no Agent pinned and not following its
        # Session", so the resolve below wrote today's scope / default Agent back as
        # a hard pin — the exact regression the marker exists to prevent (HFR-245),
        # reachable in one command.
        if getattr(args, "agent", None) is not None and getattr(args, "clear_agent", False):
            raise TaskCliError(
                "use either --agent or --clear-agent, not both",
                code="conflicting_agent_update",
                hint=(
                    "Pin an Agent with --agent, or hand Agent authority back to the bound "
                    "Session with --clear-agent."
                ),
                help_command="vibe task update --help",
            )
        if getattr(args, "clear_agent", False):
            agent_name = None
        elif getattr(args, "agent", None) is not None:
            agent_name = _validate_agent_name_arg(args.agent, agent_store=stores.agent_store)
        else:
            agent_name = task.agent_name

        # "Follow the bound Session's Agent" is a durable state (set by a reset
        # rebind, or by ``--clear-agent``), not merely a missing ``agent_name``.
        # An explicit ``--agent`` is the user pinning again, so it ends the state.
        explicit_agent_requested = getattr(args, "agent", None) is not None
        if explicit_agent_requested:
            metadata.pop(BINDING_FOLLOWS_SESSION_METADATA_KEY, None)
        elif getattr(args, "clear_agent", False):
            metadata[BINDING_FOLLOWS_SESSION_METADATA_KEY] = True

        message_changed = any(
            getattr(args, name, None) is not None
            for name in ("message", "message_file")
        )
        message = (
            _resolve_message_input(
                args,
                help_command="vibe task update --help",
                example_command=f"vibe task update {args.task_id}",
            )
            if message_changed
            else task.prompt
        )

        schedule_type, cron, run_at, timezone_name = _resolve_definition_schedule_update(
            args,
            task,
            help_command="vibe task update --help",
        )

        session_policy = _definition_session_policy_for_update(
            args,
            current_policy=task.session_policy,
            current_schedule_type=task.schedule_type,
            next_schedule_type=schedule_type,
            help_command="vibe task update --help",
        )
        if session_policy == "create_per_run":
            session_id, session_key = None, ""
        # Which Session this definition will actually speak in, decided by the
        # policy above rather than by what is stored today.
        retains_existing_session = _update_retains_existing_session(
            session_policy,
            stored_session_id=task.session_id,
            create_session=bool(getattr(args, "create_session", False)),
        )
        # ...and therefore whether a Session can still own the Agent choice.
        follows_session_agent = _follows_session_agent_after_update(
            metadata,
            session_policy=session_policy,
        )
        command_target = _CommandTarget()
        if retains_existing_session:
            # An update rewrites the definition under the invoker, so the target it
            # keeps -- named here or inherited by leaving the binding alone -- is
            # reauthorized, unlike run/pause/resume, which only steer a definition
            # that already carries its own authority.
            command_target = _require_cli_turn_authority(
                session_id,
                session_key=session_key,
                help_command="vibe task update --help",
            )
        explicit_cwd = getattr(args, "cwd", None)
        _reject_inert_create_once_cwd_update(
            explicit_cwd=explicit_cwd,
            current_policy=task.session_policy,
            current_session_id=task.session_id,
            create_session=bool(getattr(args, "create_session", False)),
            has_command=task.has_command,
            help_command="vibe task update --help",
        )
        # This edit is not placing a Session: the definition is bound to one that owns
        # its own directory, or has already reserved its reusable one and passed no
        # --create-session to replace it. For a message task that leaves ``--cwd``
        # nothing to do, and the two refusals above say so. For a command task it
        # leaves exactly one question -- where the subprocess runs -- so the flag is
        # resolved as the command's alone and the Session's half is read back from
        # storage untouched. Without the branch, every path below writes SOME answer
        # into ``session_workdir``, and for a command task that answer is the command's
        # directory: an unrelated ``--name`` edit on a reserved definition wrote the
        # subprocess directory into ``metadata["session_workdir"]``.
        command_only_cwd = task.has_command and retains_existing_session
        if command_only_cwd:
            session_workdir = _stored_session_workdir(task, metadata)
            cwd = _resolve_command_only_cwd(
                explicit_cwd,
                stored_cwd=task.cwd,
                help_command="vibe task update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
        elif session_policy == "existing":
            cwd = _resolve_definition_session_cwd(
                explicit_cwd=explicit_cwd,
                existing_cwd=None,
                session_policy=session_policy,
                has_command=task.has_command,
                help_command="vibe task update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
        elif explicit_cwd is not None:
            cwd = _resolve_definition_session_cwd(
                explicit_cwd=explicit_cwd,
                existing_cwd=None,
                session_policy=session_policy,
                scoped_session=_has_modern_scope_target(args),
                help_command="vibe task update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
        elif getattr(args, "create_session", False) or getattr(args, "create_session_per_run", False):
            cwd = _resolve_definition_session_cwd(
                explicit_cwd=None,
                existing_cwd=_stored_session_workdir(task, metadata),
                session_policy=session_policy,
                scoped_session=_has_modern_scope_target(args) or bool(str(metadata.get("session_scope_id") or "").strip()),
                help_command="vibe task update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
        else:
            # Nothing in this edit asks about directories, so each half carries forward
            # from where that half is stored. For a message task ``task.cwd`` IS the
            # Session's answer; for a command task it is the command's alone, and
            # reading it here promoted it into ``metadata["session_workdir"]`` -- so a
            # plain ``--name`` on a per-run definition that deliberately left its
            # Sessions unplaced (SCT-047) pinned every future one to the directory
            # ``task add`` happened to be typed in, and a ``create_once`` definition
            # that had not reserved yet reserved there. The command half is untouched:
            # ``_command_definition_spawn_cwd`` falls back to ``stored_cwd`` below.
            cwd = _stored_session_workdir(task, metadata) if task.has_command else task.cwd
        if not command_only_cwd:
            session_workdir = cwd
            cwd = _command_definition_spawn_cwd(
                cwd,
                has_command=task.has_command,
                session_policy=session_policy,
                explicit_cwd=explicit_cwd,
                stored_cwd=task.cwd,
                help_command="vibe task update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
        scope_key = requested_scope_key or str(metadata.get("session_scope_id") or "").strip() or _legacy_scope_key_from_target(deliver_key)
        if session_policy == "create_once" and not scope_key:
            raise TaskCliError(
                "--scope-id or --same-scope is required when a stored definition creates one reusable Session",
                code="missing_delivery_target",
                hint="Pass --scope-id <scopes.id>, or run from an Avibe Agent Session and pass --same-scope.",
                help_command="vibe task update --help",
            )
        agent_resolution = _AgentTargetResolution(None, False)
        # Every branch below either rebinds this or leaves the definition's Agent to
        # someone else; the reservation writer reads it either way, and without a
        # value the follow-the-Session branch raised UnboundLocalError there.
        agent = None
        if follows_session_agent and not explicit_agent_requested:
            # Deliberately resolves NOTHING. Re-resolving here would write today's
            # scope/default Agent back onto a definition whose Agent authority now
            # belongs to its bound Session, and the pin wins over the Session row at
            # dispatch -- so an unrelated ``--name`` edit would silently move every
            # future fire onto a different Agent. The reservation below still resolves
            # and admits the Agent it gives the Session it creates.
            pass
        elif agent_name is None and session_policy != "existing":
            agent_resolution = _resolve_agent_target(
                agent_name=None,
                session_id=None,
                session_key=scope_key,
                help_command="vibe task update --help",
                agent_store=stores.agent_store,
            )
            agent = agent_resolution.agent
            agent_name = agent.name if agent else None
        elif agent_name is not None or session_id or session_key:
            agent_resolution = _resolve_agent_target(
                agent_name=agent_name,
                session_id=session_id,
                session_key=session_key,
                help_command="vibe task update --help",
                existing_agent_reference=not explicit_agent_requested,
                agent_store=stores.agent_store,
            )
            agent = agent_resolution.agent
            agent_name = agent.name if agent else None
        expected_enabled_agent_id, expected_reference_agent_id = _agent_write_guard_ids(
            agent_resolution
        )
        # See ``vibe task add``: the effective target's placement, once the Agent
        # this edit selects is known.
        _require_cli_target_placement(
            command_target,
            agent=agent_resolution.agent,
            agent_name=agent_name,
        )
        if session_policy == "create_per_run":
            _require_cli_placement_authority(
                scope_key,
                agent=agent_resolution.agent,
                agent_name=agent_name,
            )
        elif session_policy == "create_once" and (
            getattr(args, "create_session", False) or not session_id
        ):
            session_id = _reserve_definition_session(
                agent_name=agent_name,
                agent_id=agent.id if agent else None,
                deliver_key=scope_key,
                # The SESSION half, captured before ``_command_definition_spawn_cwd``
                # overwrote ``cwd`` with the command's. Reading ``cwd`` here handed the
                # replacement Session the directory the user picked for a subprocess,
                # so it stopped inheriting from its Scope -- the same defect
                # ``_stored_session_workdir`` closes one branch earlier, through the
                # one line that could reintroduce it.
                workdir=session_workdir,
                help_command="vibe task update --help",
                require_enabled_agent=expected_enabled_agent_id is not None,
                expected_reference_agent_id=expected_reference_agent_id,
                agent_store=stores.agent_store,
            )
            reserved_session_id = session_id
            session_key = ""
        if session_policy == "existing":
            metadata.pop("session_workdir", None)
        elif session_workdir:
            # The Session's half of the answer, not the command's: a per-run command
            # records the invocation directory in ``cwd`` above without pinning the
            # Session that escalation creates.
            metadata["session_workdir"] = session_workdir
        else:
            metadata.pop("session_workdir", None)
        session_target, delivery_target = _validate_definition_update_delivery_target(
            session_policy=session_policy,
            session_id=session_id,
            session_key=session_key,
            post_to=post_to,
            deliver_key=deliver_key,
            scope_key=scope_key,
            help_command="vibe task update --help",
        )

        # An escalating command task reaches here because it owns a Session for its
        # failure notice; only its command columns need merging, and a message task
        # sends all three back as ``None`` with the write gate closed.
        if task.has_command:
            shell_command, command, timeout_seconds = _merge_task_command_update(
                args,
                task,
                help_command="vibe task update --help",
            )
        else:
            shell_command = None
            command = None
            timeout_seconds = None

        changes = {
            "name": name,
            "session_id": session_id,
            "session_key": session_key,
            "prompt": message,
            "agent_name": agent_name,
            "session_policy": session_policy,
            "schedule_type": schedule_type,
            "post_to": post_to,
            "deliver_key": deliver_key,
            "cwd": cwd,
            "cron": cron,
            "run_at": run_at,
            "timezone": timezone_name,
            "metadata": metadata,
            "shell_command": shell_command,
            "command": command,
            "timeout_seconds": timeout_seconds,
        }
        current = {
            "name": task.name,
            "session_id": task.session_id,
            "session_key": task.session_key,
            "prompt": task.prompt,
            "agent_name": task.agent_name,
            "session_policy": task.session_policy,
            "schedule_type": task.schedule_type,
            "post_to": task.post_to,
            "deliver_key": task.deliver_key,
            "cwd": task.cwd,
            "cron": task.cron,
            "run_at": task.run_at,
            "timezone": task.timezone,
            "metadata": task.metadata,
            "shell_command": task.shell_command,
            "command": task.command,
            "timeout_seconds": task.timeout_seconds,
        }
        if changes == current:
            raise TaskCliError(
                "no task fields were changed",
                code="no_task_changes",
                hint="Pass at least one field to update, such as --name, --cron, --message, --session-id, or --scope-id.",
                help_command="vibe task update --help",
                details={"task_id": args.task_id},
            )

        updated = store.update_task(
            args.task_id,
            expected_state=expected_state,
            name=name,
            session_key=session_key,
            session_id=session_id,
            prompt=message,
            schedule_type=schedule_type,
            agent_name=agent_name,
            session_policy=session_policy,
            post_to=post_to,
            deliver_key=deliver_key,
            cwd=cwd,
            update_cwd=True,
            cron=cron,
            run_at=run_at,
            timezone_name=timezone_name,
            shell_command=shell_command,
            command=command,
            timeout_seconds=timeout_seconds,
            update_command_fields=task.has_command,
            metadata=metadata,
            expected_enabled_agent_id=expected_enabled_agent_id,
            expected_reference_agent_id=expected_reference_agent_id,
            user_context=caller_user_context,
        )
        reserved_session_id = None
        warnings = _collect_target_warnings(session_target, delivery_target)
        task_payload = _task_update_payload(updated, stores.definition_reader)
        return _definition_payload(task_payload, warnings=warnings)
    except DefinitionWriteConflict as exc:
        if reserved_session_id:
            _release_cli_session_reservation(
                reserved_session_id,
                reason="task update failed before its Session reservation was adopted",
            )
        raise _definition_conflict_cli_error(
            exc,
            help_command="vibe task update --help",
            details={"task_id": getattr(args, "task_id", exc.definition_id)},
        ) from exc
    except Exception as exc:
        if reserved_session_id:
            _release_cli_session_reservation(
                reserved_session_id,
                reason="task update failed before its Session reservation was adopted",
            )
        if isinstance(exc, TaskScheduleRetired):
            raise TaskCliError(
                "Cannot rewrite the recorded time of a retired one-shot.", code=exc.code,
                hint="Pass a new future --at or --cron to replace the schedule.",
                help_command="vibe task update --help",
            ) from exc
        raise


def cmd_task_run(task_id: str):
    return _control_command("task.run", argparse.Namespace(task_id=task_id))


def _task_run(task_id: str, invocation: _ServiceInvocation) -> dict:
    stores = invocation.stores
    task = stores.task_store.get_task(task_id)
    if task is None:
        raise _missing_definition_error("scheduled", task_id, action="run", reader=stores.definition_reader)
    request = stores.request_store.enqueue_task_run(task.id, task=task)
    # The same one ``run`` object ``vibe agent run`` answers with.
    return _cli_payload(
        "agent_run",
        run=_present_fields(
            {
                "id": request.id,
                "status": "queued",
                "run_type": request.request_type,
                "definition_id": task.id,
                "agent_name": task.agent_name,
                "session_id": task.session_id,
            }
        ),
    )


def _read_optional_text(path: str | None, *, field_name: str) -> str | None:
    if not path:
        return None
    try:
        return Path(path).read_text(encoding="utf-8").strip() or None
    except OSError as exc:
        raise TaskCliError(
            f"failed to read {field_name} file: {exc}",
            code=f"{field_name}_file_read_failed",
            details={f"{field_name}_file": path},
        ) from exc


def _parse_metadata_json(value: str | None) -> dict:
    if not value:
        return {}
    try:
        payload = json.loads(value)
    except ValueError as exc:
        raise TaskCliError("metadata must be valid JSON", code="invalid_metadata_json") from exc
    if not isinstance(payload, dict):
        raise TaskCliError("metadata JSON must be an object", code="invalid_metadata_json")
    return payload


def _add_json_noop(parser) -> None:
    """``--json`` on a command that already prints the JSON envelope: accepted, changes nothing."""

    parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)


def _add_json_flag(parser) -> None:
    """``--json`` on an operator command that prints text by default."""

    parser.add_argument("--json", action="store_true", help="Print the result as the JSON envelope.")


def cmd_agent_list(args):
    try:
        page_request = _page_request_from_args(args, help_command="vibe agent list --help")
        store = _agent_store(read_only=True)
        backend = getattr(args, "backend", None)
        disabled_only = bool(getattr(args, "disabled", False))
        include_disabled = disabled_only or bool(getattr(args, "include_disabled", False))
        agents = store.list_agents(include_disabled=include_disabled)
        if backend:
            agents = [agent for agent in agents if agent.backend == backend]
        if disabled_only:
            agents = [agent for agent in agents if not agent.enabled]
        result = page_sequence(agents, page_request)
        command = ["vibe", "agent", "list"]
        _add_optional_arg(command, "--backend", backend)
        if disabled_only:
            command.append("--disabled")
        elif include_disabled:
            command.append("--include-disabled")
        _print_cli_payload(
            "agents",
            agents=[_agent_payload(agent, brief=True) for agent in result.items],
            **_paginated_fields(result, command=command),
        )
        return 0
    except Exception as exc:
        _print_task_error(exc, help_command="vibe agent list --help")
        return 1


def cmd_agent_show(args):
    # Reading one Agent is selection-shaped — the row names its backend, model and
    # instructions — so it answers under use access to that exact resource, the
    # same ACL ``vibe agent list`` already filters by.
    from core.vibe_agents import VibeAgentAccessError

    try:
        agent = _agent_store(read_only=True).require_accessible(args.name)
    except VibeAgentAccessError as exc:
        _print_task_error(
            TaskCliError(str(exc), code="agent_access_forbidden", details={"agent": args.name})
        )
        return 1
    except Exception as exc:
        _print_task_error(TaskCliError(str(exc), code="agent_not_found", details={"agent": args.name}))
        return 1
    try:
        _print_cli_payload("agent", agent=_agent_payload(agent, brief=bool(getattr(args, "brief", False))))
        return 0
    except Exception as exc:
        _print_task_error(TaskCliError(str(exc), code="agent_not_found", details={"agent": args.name}))
        return 1


def cmd_agent_default(args):
    from core.vibe_agents import AgentBotLockedError, validate_agent_backend

    try:
        store = _agent_store()
        if store.get(args.name) is None:
            try:
                backend = validate_agent_backend(args.name)
            except ValueError:
                backend = None
            if backend:
                store.sync_builtin_default_agent(backend=backend, backend_enabled=True)
        store.set_default_agent_name(args.name)
        agent = store.require(args.name)
        _print_cli_payload("default_agent", default_agent_name=agent.name, agent=_agent_payload(agent, brief=True))
        return 0
    except AgentBotLockedError as exc:
        _print_task_error(_agent_lifecycle_cli_error(exc))
        return 1
    except Exception as exc:
        _print_task_error(exc)
        return 1


def _agent_models_current(agent, options: dict) -> dict:
    """Echo an Agent's currently-set model/effort and whether they remain valid."""
    by_value = {entry.get("value"): entry for entry in _with_removed_entries(options)}
    model = agent.model
    effort = agent.reasoning_effort
    # An OpenCode Agent may store a bare model id that routes through the configured
    # default provider; normalize it to the catalog's provider/model key before lookup
    # so a valid bare-id Agent is not reported as unknown.
    resolved = model
    if model and model not in by_value and "/" not in model:
        default_provider = options.get("default_provider")
        if default_provider and f"{default_provider}/{model}" in by_value:
            resolved = f"{default_provider}/{model}"
    model_known: bool | None = (resolved in by_value) if model else None
    effort_valid: bool | None = None
    if effort and model and model_known:
        effort_valid = effort in (by_value[resolved].get("reasoning_efforts") or [])
    valid = not (model_known is False or effort_valid is False)
    return {
        "model": model,
        "reasoning_effort": effort,
        "model_known": model_known,
        "reasoning_effort_valid": effort_valid,
        "valid": valid,
    }


def cmd_agent_models(args):
    from core.vibe_agents import VibeAgentAccessError, validate_agent_backend

    try:
        name = getattr(args, "name", None)
        backend_arg = getattr(args, "backend", None)
        provider = getattr(args, "provider", None)
        model = getattr(args, "model", None)
        if bool(name) == bool(backend_arg):
            raise TaskCliError(
                "provide exactly one of <name> or --backend",
                code="invalid_agent_models_target",
                hint="Pass an Agent name to use its backend, or --backend to query a backend directly.",
                help_command="vibe agent models --help",
            )
        agent = None
        if name:
            # Naming an Agent here reads that Agent's own model and effort, so it
            # follows the same use access as selecting it. The catalog options
            # below stay open: they describe a backend, not an Agent.
            try:
                agent = _agent_store(read_only=True).require_accessible(name)
            except VibeAgentAccessError as exc:
                raise TaskCliError(
                    str(exc), code="agent_access_forbidden", details={"agent": name}
                ) from exc
            except Exception as exc:
                raise TaskCliError(str(exc), code="agent_not_found", details={"agent": name}) from exc
            backend = agent.backend
        else:
            backend = validate_agent_backend(backend_arg)
        if provider and backend != "opencode":
            raise TaskCliError(
                f"--provider is only supported for the opencode backend, not '{backend}'",
                code="provider_not_supported",
                hint="Providers are an OpenCode concept; drop --provider for claude/codex.",
                help_command="vibe agent models --help",
            )
        # The Web route picker's menu (Model Hub's live answer, with each model's fast tier) when the service
        # answers; otherwise the configured or bundled catalog.
        options = _route_menu(
            backend,
            hub_agent_reader=_remote_hub_agent_reader(),
            provider=provider,
            help_command="vibe agent models --help",
        )
        # `current` validity is checked against the full set; --model only narrows
        # the displayed list, so an Agent's real model is never hidden from it.
        current = _agent_models_current(agent, options) if agent else None
        models = options.get("models", [])
        providers = options.get("providers")
        provider_rows = providers if isinstance(providers, list) else []
        if model:
            models = [entry for entry in models if entry.get("value") == model]
            matching_provider_ids = {
                entry.get("provider") for entry in models if entry.get("provider")
            }
            provider_rows = [
                entry for entry in provider_rows if entry.get("id") in matching_provider_ids
            ]
        catalog_rows = [("provider", entry) for entry in provider_rows]
        catalog_rows.extend(("model", entry) for entry in models)
        page_request = _page_request_from_args(args, help_command="vibe agent models --help")
        result = page_sequence(catalog_rows, page_request)
        page_providers = [entry for kind, entry in result.items if kind == "provider"]
        page_models = [entry for kind, entry in result.items if kind == "model"]
        command = ["vibe", "agent", "models"]
        if name:
            command.append(name)
        else:
            _add_optional_arg(command, "--backend", backend_arg)
        _add_optional_arg(command, "--provider", provider)
        _add_optional_arg(command, "--model", model)
        _print_cli_payload(
            "agent_models",
            agent=agent.name if agent else None,
            backend=backend,
            current=current,
            providers=page_providers if providers is not None else None,
            models=page_models,
            source=options.get("source"),
            live=options.get("live", False),
            notes=options.get("notes"),
            **_paginated_fields(result, command=command),
        )
        return 0
    except Exception as exc:
        _print_task_error(exc, help_command="vibe agent models --help")
        return 1


def _catalog_mismatches(
    backend: str, model: Optional[str], reasoning_effort: Optional[str]
) -> tuple[list[str], bool]:
    """What the backend's model catalog says against ``model`` and ``reasoning_effort``, and whether it is authoritative.

    The catalog is ``api.agent_model_options``, the one ``vibe agent models`` and the Web picker read. Vibey's is the
    Model Hub menu, authoritative: a model it does not list cannot run, and an effort its model does not list is never
    sent, so one it cannot load vouches for nothing and is itself a mismatch. claude and codex catalogs are bundled and
    may lag behind a new release, so a mismatch is advisory. OpenCode's is live (it needs the OpenCode server), so it
    is not checked here, keeping the commands fast; ``vibe agent models`` is the place for the full OpenCode check.
    """
    from vibe import api

    if backend == "opencode" or (not model and not reasoning_effort):
        return [], False
    authoritative = not is_native_cli_backend(backend)
    try:
        options = api.agent_model_options(backend)
    except Exception:
        options = {}
    if not options.get("ok"):
        unavailable = f"the {backend} model catalog could not be loaded, so the model and reasoning effort cannot be checked"
        return ([unavailable] if authoritative else []), authoritative
    by_value = {entry.get("value"): entry for entry in _with_removed_entries(options)}
    model_unknown = bool(model) and model not in by_value
    mismatches: list[str] = []
    if model_unknown:
        mismatches.append(
            f"model '{model}' is not in the {backend} model catalog"
            if authoritative
            else f"model '{model}' is not in the {backend} model catalog; it may be a typo or newer than the catalog"
        )
    if reasoning_effort:
        if model and not model_unknown:
            allowed = set(by_value[model].get("reasoning_efforts") or [])
            # An authoritative model that lists no efforts takes none.
            constrained = bool(allowed) or authoritative
            message = f"reasoning_effort '{reasoning_effort}' is not valid for model '{model}'"
        else:
            # model unset or unknown: accept any effort valid for some model of this backend
            # (Codex efforts are backend-wide; Claude's widest set still lives in some model)
            allowed = set()
            for entry in by_value.values():
                allowed.update(entry.get("reasoning_efforts") or [])
            constrained = bool(allowed)
            message = f"reasoning_effort '{reasoning_effort}' is not valid for backend '{backend}'"
        if constrained and reasoning_effort not in allowed:
            mismatches.append(message)
    return mismatches, authoritative


def _agent_value_warning_fields(agent) -> dict:
    """Best-effort, non-fatal warnings when an Agent's model/effort is unknown (``_catalog_mismatches``)."""
    if agent.backend not in ("claude", "codex", "antigravity"):
        return {}
    warnings, _ = _catalog_mismatches(agent.backend, agent.model, agent.reasoning_effort)
    if not warnings:
        return {}
    return {
        "warnings": warnings,
        "hint": f"Run `vibe agent models {agent.name}` to list valid models and reasoning efforts.",
    }


def _new_session_model_overrides(
    *,
    backend: str,
    agent_label: str,
    model: Optional[str],
    reasoning_effort: Optional[str],
    help_command: str,
    inherited_reasoning_effort: Optional[str] = None,
    speed: Optional[str] = None,
    hub_agent_reader=None,
) -> tuple[dict, dict]:
    """Check the model, effort, and speed a new Session will run on against the menu its Session will have.

    Return Session writes and response fields. ``model`` and ``reasoning_effort`` are the effective pair, except
    when a model override inherits an effort: pass that default as ``inherited_reasoning_effort`` so the same
    model-change rule as ``session update`` can clear it. With a Model Hub reader the menu is the Web route picker's; without
    one, the Agent's catalog: where it is authoritative (Vibey's Model Hub menu), a pair it does not offer is refused
    and its reservation released; elsewhere a mismatch is a warning on the run, as ``vibe agent create/update`` gives.
    """
    if hub_agent_reader is not None or speed is not None or inherited_reasoning_effort is not None:
        menu = _route_menu(backend, hub_agent_reader=hub_agent_reader, help_command=help_command)
        writes, notes = _check_session_route(
            menu,
            backend=backend,
            current={"model": None, "reasoning_effort": inherited_reasoning_effort, "speed": "standard"},
            model=model,
            reasoning_effort=reasoning_effort,
            speed=speed,
            menu_command=f"vibe agent models {agent_label}",
            help_command=help_command,
        )
        fields = {"warnings": notes, "hint": f"Run `vibe agent models {agent_label}` to list valid models and reasoning efforts."} if notes else {}
        return writes, fields
    mismatches, authoritative = _catalog_mismatches(backend, model, reasoning_effort)
    if not mismatches:
        return {}, {}
    hint = f"Run `vibe agent models {agent_label}` to list valid models and reasoning efforts."
    if authoritative:
        raise TaskCliError(
            mismatches[0],
            code="session_model_unavailable",
            hint=hint,
            help_command=help_command,
            details={"backend": backend, "model": model, "reasoning_effort": reasoning_effort},
        )
    return {}, {"warnings": mismatches, "hint": hint}


def cmd_agent_create(args):
    from core.vibe_agents import AgentNameValidationError, validate_agent_backend

    try:
        system_prompt = args.system_prompt
        if args.system_prompt_file:
            system_prompt = _read_optional_text(args.system_prompt_file, field_name="system_prompt")
        agent = _agent_store().create(
            name=args.name,
            backend=validate_agent_backend(args.backend),
            description=args.description,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            system_prompt=system_prompt,
            metadata=_parse_metadata_json(args.metadata),
            enabled=not bool(getattr(args, "disabled", False)),
        )
        _print_cli_payload("agent", agent=_agent_payload(agent), **_agent_value_warning_fields(agent))
        return 0
    except AgentNameValidationError as exc:
        key = f"error.agentNameValidation.{exc.code}"
        _print_task_error(
            TaskCliError(
                i18n_t(f"{key}.message", agent=exc.agent_name),
                code=exc.code,
                hint=i18n_t(f"{key}.hint", agent=exc.agent_name),
                details={"agent": exc.agent_name},
            )
        )
        return 1
    except Exception as exc:
        _print_task_error(exc)
        return 1


def cmd_agent_update(args):
    from core.vibe_agents import AgentAlwaysEnabledError, AgentArchivedEditError, AgentBotLockedError

    try:
        kwargs: dict[str, object] = {}
        if args.description is not None:
            kwargs["description"] = args.description
        if args.clear_description:
            kwargs["description"] = None
        if args.model is not None:
            kwargs["model"] = args.model
        if args.clear_model:
            kwargs["model"] = None
        if args.reasoning_effort is not None:
            kwargs["reasoning_effort"] = args.reasoning_effort
        if args.clear_reasoning_effort:
            kwargs["reasoning_effort"] = None
        if args.system_prompt is not None:
            kwargs["system_prompt"] = args.system_prompt
        if args.system_prompt_file:
            kwargs["system_prompt"] = _read_optional_text(args.system_prompt_file, field_name="system_prompt")
        if args.clear_system_prompt:
            kwargs["system_prompt"] = None
        if args.metadata is not None:
            kwargs["metadata"] = _parse_metadata_json(args.metadata)
        if getattr(args, "enable", False):
            kwargs["enabled"] = True
        if getattr(args, "disable", False):
            kwargs["enabled"] = False
        if not kwargs:
            raise TaskCliError(
                "no agent fields were changed",
                code="no_agent_changes",
                hint="Pass at least one editable field. Agent name and backend are immutable.",
            )
        agent = _agent_store().update(args.name, **kwargs)
        _print_cli_payload("agent", agent=_agent_payload(agent), **_agent_value_warning_fields(agent))
        return 0
    except (AgentArchivedEditError, AgentAlwaysEnabledError, AgentBotLockedError) as exc:
        _print_task_error(_agent_lifecycle_cli_error(exc))
        return 1
    except Exception as exc:
        _print_task_error(exc)
        return 1


def cmd_agent_set_enabled(args, *, enabled: bool):
    from core.vibe_agents import AgentAlwaysEnabledError, AgentArchivedEditError, AgentBotLockedError

    try:
        agent = _agent_store().set_enabled(args.name, enabled)
        _print_cli_payload("agent", agent=_agent_payload(agent))
        return 0
    except (AgentArchivedEditError, AgentAlwaysEnabledError, AgentBotLockedError) as exc:
        _print_task_error(_agent_lifecycle_cli_error(exc))
        return 1
    except Exception as exc:
        _print_task_error(exc)
        return 1


def _agent_lifecycle_cli_error(
    exc: AgentArchivedEditError | AgentAlwaysEnabledError | AgentBotLockedError,
) -> TaskCliError:
    key = f"error.agentLifecycle.{exc.code}"
    return TaskCliError(
        i18n_t(f"{key}.message", agent=exc.agent_name),
        code=exc.code,
        hint=i18n_t(f"{key}.hint", agent=exc.agent_name),
        details={"agent": exc.agent_name},
    )


def _agent_reference_rewrite_cli_error(exc: AgentReferenceRewriteError) -> TaskCliError:
    key = f"error.agentLifecycle.{exc.code}"
    return TaskCliError(
        i18n_t(f"{key}.message"),
        code=exc.code,
        hint=i18n_t(f"{key}.hint"),
    )


def _archive_deleted_bot_session(agent) -> dict:
    """Archive the Session a deleted Agent's removed Bot left, through the service's own archive lifecycle.

    No Bot can reconnect to it any more. The Agent is already deleted, so nothing here fails the command: the
    returned payload fields say whether the Session is archived as stored, and how to finish when it is not.
    """
    from storage.resource_access_service import resolve_resource_access_context
    from vibe import api, internal_client

    session_id = api.deleted_bot_session_id(agent)
    # A Bot's Session is its owner's (``docs/plans/bots.md`` D1): only the owner's deletion archives it.
    if not session_id or not resolve_resource_access_context(None).is_instance_owner:
        return {}
    try:
        result = asyncio.run(internal_client.archive_session(session_id))
    except Exception as exc:  # noqa: BLE001 - the Agent is deleted; what is stored says what became of the Session
        logger.warning("Archiving the Session %s of a deleted Agent had no answer: %s", session_id, exc)
        result = None
    body = result.get("body") if isinstance(result, dict) and isinstance(result.get("body"), dict) else {}
    session = body.get("session") if isinstance(body.get("session"), dict) else {}
    confirmed = isinstance(result, dict) and result.get("status_code") == 200 and session.get("status") == "archived"
    stored = True if confirmed else api.session_is_archived(session_id)
    if not stored:
        return {
            "bot_session": {"id": session_id, "archived": stored},
            "hint": (
                f"Its Bot's Session {session_id} may have been kept; `DELETE /api/sessions/{session_id}` on the Web "
                "API archives it while the service runs."
            ),
        }
    fields: dict = {"bot_session": {"id": session_id, "archived": True}}
    if not confirmed:
        fields["warnings"] = [
            f"{session_id} is archived but its reply was lost, so Vault grants it revoked were not released from "
            "the running agent."
        ]
    scopes = session.get("revoked_vault_grant_scopes") or []
    try:
        if scopes:
            api.release_vault_agent_scopes(scopes, reason=f"archive_session:{session_id}")
    except Exception as exc:  # noqa: BLE001 - the archive committed; the release is cleanup
        logger.warning("Releasing the Vault grants of the archived Session %s failed: %s", session_id, exc)
        fields.setdefault("warnings", []).append(
            f"The Vault grants of {session_id} were revoked but not released from the running agent."
        )
    try:
        # As the Web archive does: a Turn still running in it stops (best effort).
        asyncio.run(internal_client.cancel_dispatch(session_id))
    except Exception:  # noqa: BLE001 - best effort, as on the Web
        logger.debug("Cancelling a running Turn of %s failed", session_id, exc_info=True)
    return fields


def cmd_agent_remove(args):
    from core.vibe_agents import AgentArchiveError, AgentReferenceRewriteError

    try:
        store = _agent_store()
        try:
            archived = store.archive(args.name)
        except AgentArchiveError as exc:
            raise TaskCliError(
                i18n_t(
                    f"error.agentArchive.{exc.code}.message",
                    agent=exc.agent_name,
                ),
                code=exc.code,
                hint=i18n_t(
                    f"error.agentArchive.{exc.code}.hint",
                    agent=exc.agent_name,
                ),
                details={"agent": args.name},
            ) from exc
        except AgentReferenceRewriteError as exc:
            raise _agent_reference_rewrite_cli_error(exc) from exc
        if archived is None:
            raise TaskCliError(f"agent '{args.name}' not found", code="agent_not_found", details={"agent": args.name})
        bot_session = _archive_deleted_bot_session(archived.agent)
        _print_cli_payload(
            "agent",
            **bot_session,
            removed_agent=archived.original_name,
            archived_agent=_agent_payload(archived.agent, brief=True),
            references=archived.references,
            default_agent_name=archived.default_agent_name,
        )
        return 0
    except Exception as exc:
        _print_task_error(exc)
        return 1


def cmd_agent_import(args):
    from core.vibe_agents import iter_global_agent_files, parse_agent_file

    try:
        candidates = []
        skipped = []
        if args.file:
            if args.name or args.all:
                raise TaskCliError(
                    "--name and --all are only valid with --from",
                    code="invalid_agent_import_filter",
                    help_command="vibe agent import --help",
                )
            if not args.backend:
                raise TaskCliError(
                    "--backend is required when importing an arbitrary file",
                    code="missing_agent_backend",
                    hint=f"Pass --backend with one of: {', '.join(AGENT_BACKENDS)}.",
                )
            candidates.append(parse_agent_file(Path(args.file), backend=args.backend))
        else:
            if args.name and args.all:
                raise TaskCliError(
                    "use either --name or --all, not both",
                    code="invalid_agent_import_filter",
                    help_command="vibe agent import --help",
                )
            for path, backend in iter_global_agent_files(args.from_source):
                try:
                    candidate = parse_agent_file(path, backend=backend)
                except Exception as exc:
                    skipped.append({"source_ref": str(path), "reason": "invalid", "error": str(exc)})
                    continue
                if args.name and candidate.name != args.name:
                    continue
                candidates.append(candidate)
            if args.name and not candidates:
                raise TaskCliError(
                    f"agent '{args.name}' was not found in {args.from_source} global agents",
                    code="agent_import_source_not_found",
                    details={"source": args.from_source, "name": args.name},
                )
        result = _agent_store().import_candidates(candidates)
        _print_cli_payload(
            "agents",
            imported=[_agent_payload(agent, brief=True) for agent in result.imported],
            skipped=skipped + result.skipped,
        )
        return 0
    except Exception as exc:
        _print_task_error(exc)
        return 1


def _validate_run_session_policy(args, *, help_command: str) -> str:
    session_id = (getattr(args, "session_id", None) or "").strip()
    fork_session = (getattr(args, "fork_session", None) or "").strip()
    fork_self = bool(getattr(args, "fork_self", False))
    same_scope = bool(getattr(args, "same_scope", False))
    scope_id = (getattr(args, "scope_id", None) or "").strip()
    project = (getattr(args, "project", None) or "").strip()
    visibility = (getattr(args, "visibility", None) or "").strip()
    close_after = bool(getattr(args, "close_after", False))
    no_reply = bool(getattr(args, "no_reply", False))
    if _agent_run_is_async(args) and getattr(args, "wait_timeout", None) is not None:
        raise TaskCliError(
            "use --sync with --wait-timeout",
            code="conflicting_wait_policy",
            hint="Agent runs are async by default. Pass --sync when the CLI should wait, or remove --wait-timeout.",
            help_command=help_command,
        )
    if no_reply and (not session_id or fork_session or fork_self or bool(getattr(args, "sync_run", False))):
        raise TaskCliError(
            "--no-reply requires an existing --session-id or --bot run and cannot be used with --sync",
            code="invalid_no_reply_policy",
            hint="Use --no-reply only when messaging an existing Session or Bot asynchronously.",
            help_command=help_command,
        )
    if sum(bool(value) for value in (same_scope, bool(scope_id), bool(project))) > 1:
        raise TaskCliError(
            "use only one of --same-scope, --scope-id, or --project",
            code="conflicting_scope_placement",
            hint="Use --project to place a new Session in a named Project, or use one of the lower-level scope options.",
            help_command=help_command,
        )
    if fork_self and fork_session:
        raise TaskCliError(
            "use either --fork-self or --fork-session, not both",
            code="conflicting_session_policy",
            hint="Use --fork-self from inside an Avibe Agent shell, or pass an explicit --fork-session.",
            help_command=help_command,
        )
    if (fork_session or fork_self) and session_id:
        raise TaskCliError(
            "use fork without --session-id",
            code="conflicting_session_policy",
            hint="Fork creates a new Session from the source Session; --fork-self resolves it from AVIBE_SESSION_ID.",
            help_command=help_command,
        )
    if session_id and (
        (getattr(args, "model", None) or "").strip()
        or (getattr(args, "reasoning_effort", None) or "").strip()
        or getattr(args, "speed", None)
    ):
        raise TaskCliError(
            "--model, --reasoning-effort, and --speed only apply when the run creates a new Session",
            code="model_override_with_existing_session",
            hint=(
                "Switch the existing Session first with `vibe session update --session-id <id> --model ... "
                "--reasoning-effort ... --speed ...` (`vibe session models` lists the choices), then send the "
                "message; add --queue when a Turn is running, since a message that joins it keeps its old model."
            ),
            help_command=help_command,
        )
    if session_id and (same_scope or scope_id or project):
        raise TaskCliError(
            "scope placement flags only apply when creating a new Session",
            code="scope_with_existing_session",
            hint="An existing --session-id keeps its original scope.",
            help_command=help_command,
        )
    if session_id and visibility:
        raise TaskCliError(
            "visibility options only apply when creating or forking a Session",
            code="visibility_with_existing_session",
            hint="Use `vibe session update --session-id <id> --visible` or `--hidden` to change an existing Session.",
            help_command=help_command,
        )
    if close_after and session_id:
        raise TaskCliError(
            "--close-after requires a new or forked Agent Session",
            code="close_after_requires_owned_session",
            hint="Use --close-after with --agent or a fork. Existing Sessions keep their runtime lifecycle.",
            help_command=help_command,
        )
    if fork_session or fork_self:
        if project:
            raise TaskCliError(
                "--project cannot be combined with a fork",
                code="project_with_fork",
                hint="Fork the source Session without --project, or start a new Session with --project to place it in that directory.",
                help_command=help_command,
            )
        return "fork"
    if project and (getattr(args, "cwd", None) or "").strip():
        raise TaskCliError(
            "--cwd cannot be combined with --project",
            code="project_with_cwd",
            hint="The Project supplies the Session working directory; omit --cwd.",
            help_command=help_command,
        )
    if session_id:
        return "existing"
    return "none"


def _validate_definition_session_policy(
    args,
    *,
    schedule_type: str | None,
    help_command: str,
    allow_caller_session_default: bool = False,
) -> str:
    session_id = (getattr(args, "session_id", None) or "").strip()
    create_session = bool(getattr(args, "create_session", False))
    create_per_run = bool(getattr(args, "create_session_per_run", False))
    scope_id = (getattr(args, "scope_id", None) or "").strip()
    same_scope = bool(getattr(args, "same_scope", False))
    specified = sum(1 for value in (bool(session_id), create_session, create_per_run) if value)
    if specified > 1:
        raise TaskCliError(
            "use exactly one session policy",
            code="conflicting_session_policy",
            hint="Use --session-id, --create-session, or --create-session-per-run, but not more than one.",
            help_command=help_command,
        )
    if create_per_run and schedule_type == "at":
        raise TaskCliError(
            "--create-session-per-run is invalid for one-shot tasks",
            code="invalid_session_policy",
            hint="Use --create-session for a one-shot task because it only runs once.",
            help_command=help_command,
        )
    if (scope_id or same_scope) and not (create_session or create_per_run):
        raise TaskCliError(
            "scope placement flags only apply when creating Sessions",
            code="scope_without_session_creation",
            hint="Use --create-session or --create-session-per-run with --scope-id/--same-scope, or omit the scope placement flag.",
            help_command=help_command,
        )
    if create_session and not (scope_id or same_scope):
        raise TaskCliError(
            "--scope-id or --same-scope is required when a stored definition creates one reusable Session",
            code="missing_delivery_target",
            hint="Pass --scope-id <scopes.id>, or run from an Avibe Agent Session and pass --same-scope.",
            help_command=help_command,
        )
    if create_session:
        return "create_once"
    if create_per_run:
        return "create_per_run"
    if session_id:
        return "existing"
    if allow_caller_session_default:
        return "existing"
    raise TaskCliError(
        "one session policy is required",
        code="missing_session_policy",
        hint=(
            "Use --session-id to continue a Session, or --create-session with --same-scope/--scope-id to create one. "
            "Inside an Avibe Agent shell, this can continue the current conversation by default."
        ),
        help_command=help_command,
    )


def _definition_session_policy_for_update(
    args,
    *,
    current_policy: Optional[str],
    current_schedule_type: str,
    next_schedule_type: str,
    help_command: str,
) -> str:
    create_session = bool(getattr(args, "create_session", False))
    create_per_run = bool(getattr(args, "create_session_per_run", False))
    session_id = (getattr(args, "session_id", None) or "").strip()
    scope_id = (getattr(args, "scope_id", None) or "").strip()
    same_scope = bool(getattr(args, "same_scope", False))
    if create_session and create_per_run:
        raise TaskCliError(
            "use either --create-session or --create-session-per-run, not both",
            code="conflicting_session_policy",
            help_command=help_command,
        )
    if session_id and (create_session or create_per_run):
        raise TaskCliError(
            "use either --session-id or session creation, not both",
            code="conflicting_session_policy",
            help_command=help_command,
        )
    if create_per_run and next_schedule_type == "at":
        raise TaskCliError(
            "--create-session-per-run is invalid for one-shot tasks",
            code="invalid_session_policy",
            hint="Use --create-session for a one-shot task because it only runs once.",
            help_command=help_command,
        )
    if (scope_id or same_scope) and not (create_session or create_per_run):
        raise TaskCliError(
            "scope placement flags only apply when creating Sessions",
            code="scope_without_session_creation",
            hint="Use --create-session or --create-session-per-run with --scope-id/--same-scope, or omit the scope placement flag.",
            help_command=help_command,
        )
    if create_session:
        return "create_once"
    if create_per_run:
        return "create_per_run"
    if session_id:
        return "existing"
    if current_policy == "create_per_run" and current_schedule_type != next_schedule_type and next_schedule_type == "at":
        raise TaskCliError(
            "--create-session-per-run is invalid for one-shot tasks",
            code="invalid_session_policy",
            hint="Use --create-session when converting this definition to a one-shot task.",
            help_command=help_command,
        )
    return current_policy or "existing"


def _update_retains_existing_session(
    session_policy: str,
    *,
    stored_session_id: Optional[str],
    create_session: bool,
) -> bool:
    """Whether the edited definition keeps speaking in a Session that already exists.

    ``existing`` binds to one by definition, and a reusable ``create_once`` binding
    that has already reserved keeps it unless this edit asks for a replacement. The
    remaining shapes -- a first or replacement reservation, and one Session per run
    -- place the work somewhere that does not exist yet, so the old row is not the
    target and the destination Scope and Agent are what has to be admitted.
    """

    if session_policy == "existing":
        return True
    return (
        session_policy == "create_once"
        and bool(stored_session_id)
        and not create_session
    )


def _follows_session_agent_after_update(
    metadata: dict[str, Any],
    *,
    session_policy: str,
) -> bool:
    """Whether Agent authority still belongs to a Session, under this edit's policy.

    "Follow the bound Session's Agent" is authority held by a Session the definition
    has: ``--clear-agent`` hands it to the one it is bound to, and the reset rebind
    stamps it on a ``create_once`` definition pointed at a Session it just made. The
    marker then stops the edit from resolving an Agent, because there is nothing to
    decide -- the row the definition speaks in already answers, and re-resolving
    would pin today's default over it (HFR-245).

    ``create_per_run`` has no such row: every fire makes a throwaway Session from the
    definition itself, so the marker outlives what it described. Left standing it
    kept the edit from resolving an Agent while each future fire still picked one --
    the Scope's default, admitted for nobody, because the placement guard below was
    handed no Agent to ask about. It is cleared here, before that Agent is resolved
    and admitted, rather than after the row is saved.
    """
    from core.scheduled_tasks import BINDING_FOLLOWS_SESSION_METADATA_KEY

    if not metadata.get(BINDING_FOLLOWS_SESSION_METADATA_KEY):
        return False
    if session_policy != "create_per_run":
        return True
    metadata.pop(BINDING_FOLLOWS_SESSION_METADATA_KEY, None)
    return False


def _reject_inert_create_once_cwd_update(
    *,
    explicit_cwd: Optional[str],
    current_policy: Optional[str],
    current_session_id: Optional[str],
    create_session: bool,
    has_command: bool = False,
    help_command: str,
) -> None:
    """Refuse a ``--cwd`` that would change nothing, for the tasks where it changes nothing.

    A reusable Session that has already been reserved owns its workdir, so for a
    message task the flag is inert and saying so beats accepting it silently. A command
    task in the same position still has the other question to answer -- where its
    subprocess runs -- and this refusal reached it first, so the only way to repoint a
    nightly command was to replace an escalation Session that had nothing to do with
    the request. Same rule as ``_resolve_definition_session_cwd``'s, softened the same
    way and for the same reason.
    """

    if explicit_cwd is None or create_session or has_command:
        return
    if current_policy == "create_once" and current_session_id:
        raise TaskCliError(
            "--cwd cannot update an already-created reusable Session",
            code="cwd_with_existing_session",
            hint="Pass --create-session with --cwd to reserve a replacement Session, or omit --cwd because the existing Session keeps its own workdir.",
            help_command=help_command,
        )


def _validate_definition_update_delivery_target(
    *,
    session_policy: str,
    session_id: Optional[str],
    session_key: str,
    post_to: Optional[str],
    deliver_key: Optional[str],
    scope_key: Optional[str],
    help_command: str,
):
    return _validate_definition_delivery_target(
        session_policy=session_policy,
        session_id=session_id,
        session_key=session_key,
        post_to=post_to,
        deliver_key=deliver_key,
        scope_key=scope_key,
        help_command=help_command,
    )


def _validate_definition_delivery_target(
    *,
    session_policy: str,
    session_id: Optional[str],
    session_key: str,
    post_to: Optional[str],
    deliver_key: Optional[str],
    scope_key: Optional[str],
    help_command: str,
):
    if session_policy == "create_per_run":
        if not scope_key:
            if post_to or deliver_key:
                raise TaskCliError(
                    "delivery overrides require a scoped Session target",
                    code="missing_delivery_target",
                    hint="Add --scope-id/--same-scope, or omit delivery overrides for a standalone background Session.",
                    help_command=help_command,
                )
            return None, None
        session_target = _parse_validated_scope_id(scope_key, help_command=help_command)
        return _validate_delivery_override_for_target(
            session_target,
            post_to=post_to,
            deliver_key=deliver_key,
            help_command=help_command,
        )
    return _validate_delivery_args(
        session_id=session_id,
        session_key=session_key,
        post_to=post_to,
        deliver_key=deliver_key,
        help_command=help_command,
    )


def _resolve_run_cwd(
    args,
    *,
    session_policy: str,
    scoped_session: bool = False,
    invocation_cwd_default: bool = False,
    invocation_cwd: str | None = None,
    invocation_home: str | None = None,
    help_command: str,
) -> Optional[str]:
    """Working directory for a session this run RESERVES.

    An explicit ``--cwd`` must exist and always wins for blank session creation.
    Without it, explicit scope placement snapshots the scope default. A new
    delegated Session follows the caller shell cwd; a caller-less standalone
    Session gets its own Show workspace from the reservation service.
    Existing and forked sessions keep their own cwd, so ``--cwd`` is an error.
    """
    project_workdir = str(getattr(args, "_resolved_project_workdir", "") or "")
    if project_workdir:
        return project_workdir
    raw = (getattr(args, "cwd", None) or "").strip()
    if session_policy in {"existing", "fork"}:
        if raw:
            raise TaskCliError(
                "--cwd only applies when this run creates a blank session",
                code="cwd_with_existing_session",
                hint="Existing and forked Sessions keep their own working directory.",
                help_command=help_command,
            )
        return None
    if raw:
        expanded = str(_caller_home_path(raw, invocation_home) or os.path.expanduser(raw))
        if not os.path.isabs(expanded) and invocation_cwd == "":
            raise TaskCliError("The invocation working directory is unavailable", code="cwd_not_found", help_command=help_command)
        resolved = os.path.abspath(os.path.join(invocation_cwd or os.getcwd(), expanded))
        if not os.path.isdir(resolved):
            raise TaskCliError(
                f"--cwd directory does not exist: {resolved}",
                code="cwd_not_found",
                hint="Point --cwd to an existing directory, or omit it to use the session target's default workdir.",
                help_command=help_command,
            )
        return resolved
    if scoped_session:
        return None
    if invocation_cwd_default and invocation_cwd == "":
        raise TaskCliError("The invocation working directory is unavailable", code="cwd_not_found", help_command=help_command)
    return (invocation_cwd or os.getcwd()) if invocation_cwd_default else None


def _resolve_definition_session_cwd(
    *,
    explicit_cwd: Optional[str],
    existing_cwd: Optional[str],
    session_policy: str,
    scoped_session: bool = False,
    has_command: bool = False,
    help_command: str,
    invocation_cwd: Optional[str] = None,
    invocation_home: Optional[str] = None,
) -> Optional[str]:
    """Where a Session this definition CREATES should run. Never the command's answer.

    The ``existing`` refusal states a rule that is still true -- a Session bound here
    owns its own directory, and a definition pointing at one must not rewrite it. What
    it must not also do is refuse the OTHER question. A command task binds to an
    existing Session for a reason unrelated to where it runs (``--on-failure agent``
    needs somewhere to escalate), so the refusal landed on ``--cwd`` as collateral and
    left the command with no way to say where it spawns.

    ``has_command`` therefore softens the refusal rather than widening the return: this
    still answers only the Session question, and answers it ``None``, so nothing writes
    a workdir onto a Session that owns one. ``_command_definition_spawn_cwd`` picks the
    flag up as the command's half.
    """

    raw = (explicit_cwd or "").strip()
    if session_policy == "existing":
        if raw and not has_command:
            raise TaskCliError(
                "--cwd only applies when this definition creates new Sessions",
                code="cwd_with_existing_session",
                hint="An existing target Session keeps its own working directory.",
                help_command=help_command,
            )
        return None
    if raw:
        return _resolve_existing_cwd(
            raw,
            help_command=help_command,
            code="cwd_not_found",
            label="task",
            invocation_cwd=invocation_cwd,
            invocation_home=invocation_home,
        )
    if existing_cwd:
        return existing_cwd
    if scoped_session:
        return None
    if session_policy == "create_per_run":
        return None
    return _invocation_directory(invocation_cwd, help_command=help_command)


def _command_definition_spawn_cwd(
    session_cwd: Optional[str],
    *,
    has_command: bool,
    session_policy: str,
    explicit_cwd: Optional[str] = None,
    stored_cwd: Optional[str] = None,
    help_command: str = "vibe task add --help",
    invocation_cwd: Optional[str] = None,
    invocation_home: Optional[str] = None,
) -> Optional[str]:
    """Where this definition's COMMAND runs, given where its Session would run.

    ``_resolve_definition_session_cwd`` answers a Session question, and declines to
    answer it for ``create_per_run``: that Session does not exist yet, so creation
    resolves its workdir later from the Scope or the runtime default. A command cannot
    wait for that. It runs on the next tick from the definition's ``cwd``, and with
    nothing recorded there it fell through to the ``~/.avibe`` fallback -- so
    ``--shell './scripts/sync.sh'`` ran from the product state directory, where the
    relative path is missing and a relative write lands in persisted state.

    The invocation directory is the answer, for the same reason a pure command task
    already records it: it is where the user was standing when they described the
    command. Returned only for the policy that leaves the command with no other source
    -- an ``existing`` binding is read live from its Session at fire time, and
    ``create_once`` reserves its Session immediately -- and never over an explicit
    ``--cwd``.

    ``explicit_cwd`` is that flag arriving for the one policy whose Session question
    answers ``None`` on purpose. Every other policy has already folded it into
    ``session_cwd``, where it is BOTH answers at once: a created Session and its
    command run in the same place. An ``existing`` binding is the case where the two
    genuinely differ -- the Session keeps its directory, the command gets the one the
    user named -- so the flag is resolved here, under the same ``cwd_not_found`` check
    every other policy gives it, and stored as the definition's ``cwd``. Fire time
    already prefers that over the bound Session's live workdir
    (``_bound_session_workdir``), so omitting the flag keeps today's
    inherit-from-Session behaviour untouched.

    ``stored_cwd`` is what an UPDATE must not drop. A bound definition resolves its
    Session question to ``None`` on every edit, and the update path persists that with
    ``update_cwd=True`` -- so without this, renaming an escalating command task would
    silently un-pin the directory it was created with, and the next fire would go back
    to following the Session. Only the explicit flag replaces it, and it outranks the
    invocation directory for every policy rather than only for ``existing``: a policy
    change is not a request to move the command, and re-stamping the directory the
    UPDATE happened to run from is the same silent relocation in a different lane.
    It outranks ``session_cwd`` for the same reason. The two are equal wherever
    ``--cwd`` set both, and differ exactly where the user separated them -- a bound
    command moved to B while its Session keeps A -- so reading the Session half first
    let a later ``--create-session*`` carry A forward onto the command and move it
    back. ``stored_cwd`` defaults to ``None``, so ``task add`` -- which has nothing
    stored yet -- resolves exactly as it did before.
    """

    if not has_command:
        return session_cwd
    raw = (explicit_cwd or "").strip()
    if raw:
        # The flag is the command's answer wherever it arrives. A creating policy has
        # already folded it into ``session_cwd`` -- same directory, both halves -- so
        # resolving it again here returns the same path; an ``existing`` binding answers
        # its Session question ``None`` on purpose, and this is the only place the flag
        # can be picked up at all.
        return _resolve_existing_cwd(
            raw,
            help_command=help_command,
            code="cwd_not_found",
            label="task",
            invocation_cwd=invocation_cwd,
            invocation_home=invocation_home,
        )
    if stored_cwd:
        # Before ``session_cwd``, because the two can legitimately differ and only one of
        # them is an answer to this question. Once ``--cwd`` moves a bound command to B
        # while its Session keeps A, a later ``--create-session*`` carrying A forward
        # resolved the command to A as well -- moving it back, with nothing in the edit
        # asking to. Same rule as ``_resolve_command_only_cwd``'s and SCT-051's: only the
        # explicit flag replaces a stored directory.
        return stored_cwd
    if session_cwd:
        return session_cwd
    if session_policy == "create_per_run":
        return _invocation_directory(invocation_cwd, help_command=help_command)
    return None


def _resolve_command_only_cwd(
    explicit_cwd: Optional[str],
    *,
    stored_cwd: Optional[str],
    help_command: str,
    invocation_cwd: Optional[str] = None,
    invocation_home: Optional[str] = None,
) -> Optional[str]:
    """``--cwd`` for an edit that answers the command question and nothing else.

    Under the same ``cwd_not_found`` check every other policy gives the flag. Omitting
    it keeps the stored directory rather than re-deriving one, because a definition
    whose Session is already settled has no other source to fall back to and the
    invocation directory of an unrelated edit is not an answer anybody asked for.
    """

    raw = (explicit_cwd or "").strip()
    if raw:
        return _resolve_existing_cwd(
            raw,
            help_command=help_command,
            code="cwd_not_found",
            label="task",
            invocation_cwd=invocation_cwd,
            invocation_home=invocation_home,
        )
    return stored_cwd


def _stored_session_workdir(task, metadata: Optional[dict]) -> Optional[str]:
    """The SESSION half of what a definition already stores, for a policy change.

    Retargeting at ``--create-session``/``--create-session-per-run`` without naming a
    directory carries forward the one the definition already had. For a message task
    ``task.cwd`` IS that directory: the Session question and the run question are the
    same question, answered once at ``task add``.

    For a command task they can differ, and since the ``existing`` refusal was softened
    they routinely do -- ``task.cwd`` is where the COMMAND runs. The Session half lives
    in ``metadata["session_workdir"]``, or is deliberately absent: a bound definition
    never had one, and a per-run definition leaves it unset on purpose so an
    escalation's Session follows its Scope (SCT-047). Reading ``task.cwd`` for it
    promotes a directory the user picked for a subprocess into a Session placement they
    never asked for, and the newly created Session stops inheriting from its Scope with
    nothing in the edit saying so. ``_command_definition_spawn_cwd`` keeps the command
    half from its own ``stored_cwd``, so the two survive the retarget separately.
    """

    if not task.has_command:
        return task.cwd
    return str((metadata or {}).get("session_workdir") or "").strip() or None


def _has_modern_scope_target(args) -> bool:
    return (
        bool((getattr(args, "scope_id", None) or "").strip())
        or bool(getattr(args, "same_scope", False))
        or bool((getattr(args, "project", None) or "").strip())
    )


def _session_creation_metadata_from_caller(caller_context) -> dict:
    if caller_context is None:
        return {}
    return {
        "created_by": {
            "kind": "caller_context",
            "caller": caller_context.to_metadata(),
        }
    }


def _definition_creation_metadata_from_caller(caller_context) -> dict:
    return _session_creation_metadata_from_caller(caller_context)


def _agent_run_source_from_caller(caller_context) -> tuple[str, Optional[str], Optional[str], dict]:
    if caller_context is None:
        return "cli", None, None, {}
    metadata = {"caller_context": caller_context.to_metadata()}
    return "agent", caller_context.session_id, caller_context.run_id, metadata


def _agent_run_is_async(args) -> bool:
    return not bool(getattr(args, "sync_run", False))


def _resolve_failure_notice_route(
    caller_context,
    *,
    target_session_id: Optional[str] = None,
) -> Optional[str]:
    """Resolve the internal failure-notice route for a new Agent Run.

    Successful user-facing callbacks are retired. The historical callback
    flags remain parser-compatible no-ops; a delegated run still sends its caller an
    immediate notice when it fails, is canceled, or is interrupted. Legacy pending
    callback rows are drained by the scheduler using their stored route.
    """
    caller_session_id = caller_context.session_id if caller_context is not None else None
    if caller_session_id and target_session_id != caller_session_id:
        return caller_session_id
    return None


def _reserve_cli_session(
    *,
    agent,
    scope_key: Optional[str],
    workdir: Optional[str] = None,
    metadata: Optional[dict] = None,
    visibility: str = "background",
    authorization_context=None,
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> str:
    """Reserve a new Agent Session; ``model`` and ``reasoning_effort`` override the Agent's defaults for it."""
    # Route through ``core.services.sessions`` so the CLI shares the same
    # business API as the UI server and the future N3 internal endpoint;
    # see docs/plans/workbench-dispatch-architecture.md §6 (C2).
    from core.services import sessions as sessions_service

    if scope_key:
        target = _parse_validated_scope_id(scope_key, help_command="vibe agent run --help")
        session_anchor = _session_anchor_with_suffix(target, suffix="run")
        session_id = sessions_service.reserve_agent_session(
            scope_key=target.session_scope,
            agent_backend=agent.backend,
            session_anchor=session_anchor,
            agent_id=agent.id,
            agent_name=agent.name,
            model=model or agent.model,
            reasoning_effort=reasoning_effort or agent.reasoning_effort,
            workdir=workdir,
            visibility=visibility,
            metadata={"scope_placement": "explicit", **dict(metadata or {})},
            require_enabled_agent=True,
            authorization_context=authorization_context,
        )
    else:
        session_anchor = f"standalone_{uuid4().hex[:12]}"
        session_id = sessions_service.reserve_standalone_agent_session(
            agent_backend=agent.backend,
            session_anchor=session_anchor,
            agent_id=agent.id,
            agent_name=agent.name,
            model=model or agent.model,
            reasoning_effort=reasoning_effort or agent.reasoning_effort,
            workdir=workdir,
            visibility=visibility,
            metadata=metadata,
            require_enabled_agent=True,
            authorization_context=authorization_context,
        )
    if not session_id:
        raise TaskCliError(
            "failed to reserve a new Agent Session ID",
            code="session_reservation_failed",
            help_command="vibe agent run --help",
        )
    return session_id


def _session_anchor_with_suffix(target, *, suffix: str) -> str:
    from core.scheduled_tasks import session_anchor_for_target

    return f"{session_anchor_for_target(target)}:{suffix}_{uuid4().hex[:12]}"


def _sync_run_detached(run_payload: dict) -> bool:
    from storage.background import normalize_run_status

    return (
        run_payload.get("wait_state") == "detached"
        or run_payload.get("handoff_reason") == "wait_limit_reached"
        or normalize_run_status(run_payload.get("status")) not in {"succeeded", "failed", "canceled"}
    )


def _reserve_forked_cli_session(
    *,
    source_session_id: str,
    agent_name: Optional[str],
    model: Optional[str],
    reasoning_effort: Optional[str],
    scope_key: Optional[str],
    visibility: str,
    authorization_context=None,
    self_fork: bool = False,
):
    from core.services.session_fork import (
        SESSION_AGENT_UNAVAILABLE_CODE,
        SESSION_AGENT_UNAVAILABLE_I18N_KEY,
        SessionForkError,
        reserve_forked_session,
    )

    try:
        return reserve_forked_session(
            source_session_id=source_session_id,
            agent_name=agent_name or None,
            model=model,
            reasoning_effort=reasoning_effort,
            scope_id=scope_key,
            visibility=visibility,
            db_path=paths.get_sqlite_state_path(),
            authorization_context=authorization_context,
            self_fork=self_fork,
        )
    except SessionForkError as exc:
        if exc.code == SESSION_AGENT_UNAVAILABLE_CODE:
            key = SESSION_AGENT_UNAVAILABLE_I18N_KEY
            raise TaskCliError(
                i18n_t(f"{key}.message"),
                code=exc.code,
                hint=i18n_t(f"{key}.hint"),
                help_command="vibe agent run --help",
                details={"source_session_id": source_session_id, **exc.details},
            ) from exc
        raise TaskCliError(
            str(exc),
            code="session_fork_failed",
            hint="Fork requires a bound source Session and, when overriding --agent, the same backend.",
            help_command="vibe agent run --help",
            details={"source_session_id": source_session_id},
        ) from exc


def _reserve_definition_session(
    *,
    agent_name: Optional[str],
    agent_id: Optional[str] = None,
    deliver_key: str,
    help_command: str,
    workdir: Optional[str] = None,
    require_enabled_agent: bool = False,
    expected_reference_agent_id: Optional[str] = None,
    agent_store: VibeAgentStore | None = None,
) -> str:
    from core.services import sessions as sessions_service

    try:
        target = _parse_validated_scope_id(deliver_key, help_command=help_command)
    except TaskCliError:
        target = _parse_validated_session_key(deliver_key, help_command=help_command)
    agent = _resolve_agent_for_session_reservation(
        agent_name=agent_name,
        agent_id=agent_id,
        deliver_key=deliver_key,
        help_command=help_command,
        agent_store=agent_store,
    )
    if agent is None:
        raise TaskCliError(
            "no enabled default Agent is available for session creation",
            code="default_agent_unavailable",
            hint="Create or enable a default Agent before creating sessions without --agent.",
            help_command=help_command,
        )
    agent_backend = agent.backend
    session_anchor = _session_anchor_with_suffix(target, suffix="definition")
    session_id = sessions_service.reserve_agent_session(
        scope_key=target.session_scope,
        agent_backend=agent_backend,
        session_anchor=session_anchor,
        agent_id=agent.id if agent else None,
        agent_name=agent.name if agent else None,
        model=agent.model if agent else None,
        reasoning_effort=agent.reasoning_effort if agent else None,
        workdir=workdir,
        visibility="foreground",
        require_enabled_agent=require_enabled_agent,
        expected_reference_agent_id=expected_reference_agent_id,
    )
    if not session_id:
        raise TaskCliError(
            "failed to reserve a new Agent Session ID",
            code="session_reservation_failed",
            help_command=help_command,
        )
    return session_id


def _release_cli_session_reservation(session_id: str, *, reason: str) -> bool:
    """Release only the unadopted Session reserved by a failed CLI mutation."""

    from storage.sessions_service import SQLiteSessionsService

    service: Optional[SQLiteSessionsService] = None
    try:
        service = SQLiteSessionsService(paths.get_sqlite_state_path())
        return service.release_reserved_agent_session(session_id, reason=reason)
    except Exception:
        logger.exception(
            "Could not release the reserved Agent Session %s after a failed CLI mutation",
            session_id,
        )
        return False
    finally:
        if service is not None:
            try:
                service.close()
            except Exception:
                logger.exception(
                    "Could not close the Session store after releasing reservation %s",
                    session_id,
                )


def _bot_cli_payload(bot) -> dict:
    return {**bot.to_payload(), "directory": str(bot.directory)}


def _bot_cli_error(exc: Exception, *, help_command: str) -> int:
    from core.bots import BotError

    if isinstance(exc, BotError):
        exc = TaskCliError(str(exc), code=exc.code, help_command=help_command, details=exc.details or None)
    _print_task_error(exc, help_command=help_command)
    return 1


def _bot_avatar_arg(args, *, help_command: str):
    """``--emoji`` with ``--hue``, ``--clear-avatar``, or nothing (``...``)."""
    emoji = (getattr(args, "emoji", None) or "").strip()
    hue = getattr(args, "hue", None)
    if getattr(args, "clear_avatar", False):
        return None
    if not emoji and hue is None:
        return ...
    if not emoji or hue is None:
        raise TaskCliError(
            "--emoji and --hue go together",
            code="bot_avatar_invalid",
            hint="Pass one emoji and a hue from 0 to 359, for example --emoji '🛡️' --hue 210.",
            help_command=help_command,
        )
    return {"emoji": emoji, "hue": hue}


def cmd_bot_list(args):
    from core.bots import BotService

    try:
        page_request = _page_request_from_args(args, help_command="vibe bot list --help")
        with BotService() as service:
            service.ensure_main_bot()
            bots = service.list_bots()
        result = page_sequence(bots, page_request)
        _print_cli_payload(
            "bots",
            bots=[_bot_cli_payload(bot) for bot in result.items],
            **_paginated_fields(result, command=["vibe", "bot", "list"]),
        )
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command="vibe bot list --help")


def cmd_bot_show(args):
    from core.bots import MAIN_BOT_HANDLE, BotService

    try:
        with BotService() as service:
            bot = service.ensure_main_bot() if args.handle == MAIN_BOT_HANDLE else service.get_bot(args.handle)
        _print_cli_payload("bot", bot=_bot_cli_payload(bot))
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command="vibe bot show --help")


def cmd_bot_create(args):
    from core.bots import BotService

    help_command = "vibe bot create --help"
    try:
        avatar = _bot_avatar_arg(args, help_command=help_command)
        with BotService() as service:
            bot = service.create_bot(
                display_name=args.name,
                handle=args.handle,
                role=args.role,
                avatar=None if avatar is ... else avatar,
                model=args.model,
                reasoning_effort=args.reasoning_effort,
            )
        _print_cli_payload("bot", bot=_bot_cli_payload(bot))
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command=help_command)


def cmd_bot_set(args):
    from core.bots import BotService

    help_command = "vibe bot set --help"
    try:
        avatar = _bot_avatar_arg(args, help_command=help_command)
        with BotService() as service:
            bot = service.set_bot(args.agent, display_name=args.name, avatar=None if avatar is ... else avatar)
        _print_cli_payload("bot", bot=_bot_cli_payload(bot))
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command=help_command)


def cmd_bot_update(args):
    from core.bots import BotService

    help_command = "vibe bot update --help"
    try:
        fields: dict = {}
        if args.name is not None:
            fields["display_name"] = args.name
        avatar = _bot_avatar_arg(args, help_command=help_command)
        if avatar is not ...:
            fields["avatar"] = avatar
        if not fields:
            raise TaskCliError(
                "no Bot fields were changed",
                code="no_bot_changes",
                hint="Pass --name, --emoji with --hue, or --clear-avatar. The handle never changes.",
                help_command=help_command,
            )
        with BotService() as service:
            bot = service.update_bot(args.handle, **fields)
        _print_cli_payload("bot", bot=_bot_cli_payload(bot))
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command=help_command)


def cmd_bot_remove(args):
    from core.bots import BotService

    try:
        with BotService() as service:
            bot = service.remove_bot(args.handle)
        _print_cli_payload(
            "bot_removed",
            handle=bot.handle,
            agent_name=bot.agent.name,
            session_id=bot.session_id,
            directory=str(bot.directory),
        )
        return 0
    except Exception as exc:
        return _bot_cli_error(exc, help_command="vibe bot remove --help")


def _bot_examples_text() -> str:
    return dedent(
        """\
        A Bot is an enabled Vibey Agent with one permanent Session and its own directory,
          ~/.avibe/bots/<handle>/, which is its memory. Its role is the Agent's description.
        Message a Bot with `vibe agent run --bot <handle> --message ...`.

        Examples:
          vibe bot list
          vibe bot create --name 'Chief Security Officer' --handle cso --role 'Reviews security risks.'
          vibe bot set reviewer --name 'Reviewer'
          vibe bot update cso --emoji '🛡️' --hue 210
          vibe bot remove cso
        """
    )


_BOT_RUN_CONFLICTS = (
    ("agent", "--agent"),
    ("session_id", "--session-id"),
    ("fork_session", "--fork-session"),
    ("fork_self", "--fork-self"),
    ("model", "--model"),
    ("reasoning_effort", "--reasoning-effort"),
    ("speed", "--speed"),
    ("same_scope", "--same-scope"),
    ("scope_id", "--scope-id"),
    ("project", "--project"),
    ("visibility", "--visible"),
    ("cwd", "--cwd"),
    ("close_after", "--close-after"),
)
def _resolve_bot_run_target(args) -> None:
    """Resolve ``--bot <handle>`` to its permanent Session (``docs/plans/bots.md`` D4).

    A Bot keeps one conversation on its own model, so flags that pick or shape a Session do not apply.
    Its Session and directory are prepared here when missing, then the run continues as an ordinary
    ``--session-id`` run, including delivery, failure notices, and read receipts.
    """
    from core.bots import MAIN_BOT_HANDLE, BotError, BotService

    handle = (getattr(args, "bot", None) or "").strip()
    conflicts = [flag for attr, flag in _BOT_RUN_CONFLICTS if getattr(args, attr, None)]
    if conflicts:
        raise TaskCliError(
            f"--bot cannot be combined with {', '.join(conflicts)}",
            code="bot_run_conflict",
            hint=(
                "A Bot has one permanent Session on its own model. Message it with --bot alone; "
                "start a fresh worker of an Agent with --agent instead."
            ),
            help_command="vibe agent run --help",
        )
    try:
        with BotService() as service:
            bot = (
                service.ensure_main_bot()
                if handle == MAIN_BOT_HANDLE
                else service.get_bot(handle)
            )
            if bot.handle != MAIN_BOT_HANDLE:
                service.ensure_home(bot)
    except BotError as exc:
        raise TaskCliError(
            str(exc),
            code=exc.code,
            hint="List the Bots with `vibe bot list`.",
            help_command="vibe agent run --help",
            details={"bot": handle},
        ) from exc
    args.session_id = bot.session_id


def _projects_cli_engine(*, read_only: bool = False):
    _ensure_cli_sqlite_state()
    from storage.db import create_sqlite_engine

    return create_sqlite_engine(paths.get_sqlite_state_path(), read_only=read_only)


def _project_cli_payload(project: Mapping[str, Any], *, recent_sessions: Any = None) -> dict[str, Any]:
    payload = {
        "id": project.get("id"),
        "name": project.get("display_name") or project.get("id"),
        "path": project.get("folder_path") or "",
        "description": project.get("description") or "",
        "enabled": not bool(project.get("archived")),
    }
    if recent_sessions is not None:
        payload["recent_sessions"] = recent_sessions
    return payload


def cmd_project_list(args):
    from core.managed_skills import CATALOG_PAGE_SIZE
    from core.system_prompt_injection import project_catalog_page
    from storage import projects_service

    try:
        page_request = _page_request_from_args(args, help_command="vibe project list --help")
        with _projects_cli_engine(read_only=True).connect() as conn:
            projects = projects_service.list_projects(
                conn, creation_order=True, authorization_context=None
            )
        page_size = page_request.limit or CATALOG_PAGE_SIZE
        items, next_page = project_catalog_page(
            projects,
            page_request.page,
            page_size=page_size,
        )
        payload = {
            "projects": [_project_cli_payload(project) for project in items],
            "pagination": {
                "page": page_request.page,
                "returned": len(items),
                "has_more": next_page is not None,
                "next_page": next_page,
            },
        }
        if next_page is not None:
            payload["next_page"] = next_page
        _print_cli_payload("projects", **payload)
        return 0
    except Exception as exc:
        _print_task_error(exc)
        return 1


def cmd_project_show(args):
    from storage import projects_service, workbench_sessions_service

    try:
        with _projects_cli_engine(read_only=True).connect() as conn:
            target = projects_service.resolve_project_target(
                conn, args.name, active_only=False, require_workdir=False
            )
            project = projects_service.get_project(conn, target["id"], authorization_context=None)
            sessions = workbench_sessions_service.list_project_sessions_for_cli(
                conn,
                scope_id=project["scope_id"],
                status="active",
                limit=10,
                authorization_context=None,
            )
        _print_cli_payload("project", project=_project_cli_payload(project, recent_sessions=sessions))
        return 0
    except Exception as exc:
        _print_task_error(exc)
        return 1


def cmd_project_create(args):
    from storage import projects_service

    try:
        name = " ".join(str(args.name or "").split())
        if not name:
            raise TaskCliError("project name is required", code="project_name_required")
        raw_path = getattr(args, "path", None)
        if raw_path:
            folder = Path(raw_path).expanduser().resolve()
            if not folder.is_dir():
                raise TaskCliError(f"project path is not an existing directory: {folder}", code="project_path_not_found")
        else:
            root = Path(os.environ.get("AVIBE_PROJECTS_DIR") or (Path.home() / "Projects")).expanduser().resolve()
            folder = root / name
            folder.mkdir(parents=True, exist_ok=False)
        description = getattr(args, "description", None)
        with _projects_cli_engine().begin() as conn:
            project = projects_service.create_project(
                conn,
                str(folder),
                display_name=name,
                description=description if description is not None else projects_service._UNSET,
                authorization_context=None,
            )
        _print_cli_payload("project", project=_project_cli_payload(project))
        return 0
    except FileExistsError as exc:
        _print_task_error(TaskCliError(f"project path already exists: {exc.filename}", code="project_path_exists"))
        return 1
    except Exception as exc:
        _print_task_error(exc)
        return 1


def cmd_project_update(args):
    from storage import projects_service

    try:
        kwargs: dict[str, Any] = {}
        if getattr(args, "new_name", None) is not None:
            kwargs["display_name"] = args.new_name
        if getattr(args, "path", None) is not None:
            kwargs["folder_path"] = args.path
        if hasattr(args, "description"):
            kwargs["description"] = args.description
        if not kwargs:
            raise TaskCliError("at least one project field is required", code="project_update_empty")
        with _projects_cli_engine().begin() as conn:
            target = projects_service.resolve_project_target(
                conn, args.name, active_only=False, require_workdir=False
            )
            project = projects_service.update_project(conn, target["id"], authorization_context=None, **kwargs)
        _print_cli_payload("project", project=_project_cli_payload(project))
        return 0
    except Exception as exc:
        _print_task_error(exc)
        return 1


def cmd_agent_run(args):
    """DB-free client; admission and enqueue belong to the warm controller."""
    from core.control_requests import ADMISSION_SECONDS, failure, new_request
    from vibe import internal_client

    legacy_callback_flags = tuple(
        flag for flag, enabled in (
            ("--callback", bool(getattr(args, "callback", False))),
            ("--callback-session-id", bool((getattr(args, "callback_session_id", None) or "").strip())),
            ("--no-callback", bool(getattr(args, "no_callback", False))),
        ) if enabled
    )
    arguments = dict(vars(args))
    if arguments.get("message_file") is not None:
        # /dev/stdin and /dev/fd/N name this process's descriptors, not the
        # service's. Materialize here, but let service admission (and Bot target
        # resolution) still precede reporting a file/input error as before.
        try:
            arguments["message"] = _resolve_message_input(
                args, help_command="vibe agent run --help", example_command="vibe agent run --agent default",
            )
        except Exception as exc:
            arguments["message_input_error"] = _task_error_payload(exc, help_command="vibe agent run --help")
        arguments["message_file"] = None
    home = _invocation_home(args)
    if home is not None:
        arguments["invocation_home"] = home
    request = new_request("agent.run", arguments)
    wait = getattr(args, "wait_timeout", None)
    wait = wait if isinstance(wait, (int, float)) and math.isfinite(wait) else 1800.0
    timeout = ADMISSION_SECONDS + (max(0, wait) if getattr(args, "sync_run", False) else 0) + 5.0
    try:
        response = internal_client.control_request_sync(request.to_payload(), timeout=timeout)
    except internal_client.InternalServerUnavailable:
        response = failure("service_unavailable", "Avibe service unavailable; Agent Run not executed")
    except internal_client.InternalServerTimeout:
        response = failure(
            "execution_unknown", "Agent Run may have been enqueued; its result could not be confirmed",
            execution="execution_unknown",
        )
    if response["exit_code"] == 0 and legacy_callback_flags:
        print(
            "warning: deprecated Agent Run callback flags are ignored; use explicit reports and read receipts",
            file=sys.stderr,
        )
    stream = sys.stdout if response["exit_code"] == 0 else sys.stderr
    print(_json_text(response["payload"], stream=stream), file=stream)
    return response["exit_code"]


def _enqueue_agent_run(
    args, *, caller_env, invocation_cwd, agent_store, request_store, run_id: str | None = None, hub_agent_reader=None,
):
    """Existing enqueue semantics, with request-local inputs and service-owned stores.

    No process environment, working directory or output stream is changed. The
    control handler owns admission, result formatting and asynchronous waiting.
    """
    from core.scheduled_tasks import (
        AGENT_RUN_CALLBACK_FAILURE_ONLY,
        AGENT_RUN_CALLBACK_MODE_METADATA_KEY,
        AGENT_RUN_CLOSE_AFTER_METADATA_KEY,
        AGENT_RUN_DELIVERY_QUEUE,
        AGENT_RUN_DELIVERY_STEER,
        resolve_session_id_target,
    )

    reserved_session_id: Optional[str] = None
    try:
        bot_target = bool((getattr(args, "bot", None) or "").strip())
        if bot_target:
            _resolve_bot_run_target(args)
        caller_context = caller_context_from_env(caller_env)
        visibility = (getattr(args, "visibility", None) or "background").strip()
        run_async = _agent_run_is_async(args)
        input_error = getattr(args, "message_input_error", None)
        if input_error is not None:
            raise TaskCliError(
                input_error["error"], code=input_error["code"], hint=input_error.get("hint"),
                example=input_error.get("example"), help_command=input_error.get("help_command"),
                details=input_error.get("details"),
            )
        message = _resolve_message_input(
            args,
            help_command="vibe agent run --help",
            example_command="vibe agent run --agent default",
        )
        session_policy = _validate_run_session_policy(args, help_command="vibe agent run --help")
        delivery_intent = (
            AGENT_RUN_DELIVERY_QUEUE
            if bool(getattr(args, "queue", False))
            else AGENT_RUN_DELIVERY_STEER
        )
        agent_name = (args.agent or "").strip()
        if session_policy == "none" and not agent_name:
            raise TaskCliError(
                "--agent is required when running without an existing --session-id",
                code="missing_agent",
                hint="Pass --agent with the Avibe Agent name to run.",
                help_command="vibe agent run --help",
            )
        source_session_id = (args.fork_session or "").strip() or None
        if bool(getattr(args, "fork_self", False)):
            source_session_id = _require_caller_session_id(
                caller_context,
                purpose="--fork-self",
                help_command="vibe agent run --help",
            )
            setattr(args, "fork_session", source_session_id)
        session_id = (args.session_id or "").strip() or None
        session_key = ""
        scope_key = (
            _resolve_agent_run_scope_key(
                args,
                caller_context=caller_context,
                source_session_id=source_session_id,
            )
            if session_policy != "existing"
            else None
        )
        has_resolved_caller_placement = False
        if caller_context is not None and session_policy != "existing":
            try:
                resolve_session_id_target(caller_context.session_id)
                has_resolved_caller_placement = True
            except ValueError:
                pass
        run_cwd = _resolve_run_cwd(
            args,
            session_policy=session_policy,
            scoped_session=_has_modern_scope_target(args),
            invocation_cwd_default=has_resolved_caller_placement and not _has_modern_scope_target(args),
            invocation_cwd=invocation_cwd,
            invocation_home=getattr(args, "invocation_home", None),
            help_command="vibe agent run --help",
        )
        agent = agent_store.require_enabled(agent_name) if agent_name else None
        fork_result = None
        session_metadata = _session_creation_metadata_from_caller(caller_context)
        if session_policy in {"existing", "fork"} and session_id:
            target = resolve_session_id_target(session_id)
            session_key = target.session_key.to_key()
            agent = _resolve_agent_for_target(
                agent_name=agent_name or None,
                session_id=session_id,
                session_key=session_key,
                help_command="vibe agent run --help",
                agent_store=agent_store,
            )
            # The Agent resolved above is the SESSION's -- an explicit --agent
            # may only restate it -- so admitting the caller to the Session
            # answers both halves of the turn it is about to queue.
            _require_cli_turn_authority(session_id, help_command="vibe agent run --help")
        callback_session_id = _resolve_failure_notice_route(caller_context, target_session_id=session_id)
        if callback_session_id:
            try:
                _validate_callback_session_id(callback_session_id, help_command="vibe agent run --help")
            except TaskCliError:
                # The failure notice is a guarantee Avibe adds, not a route the caller asked for: a caller
                # Session it cannot post to leaves the run without that notice instead of refusing the run.
                callback_session_id = None
        close_after = bool(getattr(args, "close_after", False))
        # The caller's own authority, resolved once. A remote caller reserves
        # under it; a local caller stays ``None`` and keeps Owner semantics.
        caller_authorization = caller_resource_user_context(caller_context)
        # A new Session (blank or a fork) may run on its own model, kept on the Session, which
        # every later turn reads; it is checked against the Agent's catalog once the Session is reserved (below).
        model_override = (getattr(args, "model", None) or "").strip() or None
        effort_override = (getattr(args, "reasoning_effort", None) or "").strip() or None
        speed_override = getattr(args, "speed", None) or None
        if speed_override not in (None, *SESSION_SPEED_CHOICES):
            raise TaskCliError(
                f"invalid --speed '{speed_override}'",
                code="invalid_arguments",
                hint="Pass --speed fast or --speed standard.",
                help_command="vibe agent run --help",
            )
        if session_policy == "none":
            session_id = _reserve_cli_session(
                agent=agent,
                scope_key=scope_key,
                workdir=run_cwd,
                metadata=session_metadata,
                visibility=visibility,
                authorization_context=caller_authorization,
                model=model_override,
                reasoning_effort=effort_override,
            )
            reserved_session_id = session_id
        elif session_policy == "fork":
            fork_result = _reserve_forked_cli_session(
                source_session_id=source_session_id or "",
                agent_name=agent_name or None,
                model=args.model,
                reasoning_effort=args.reasoning_effort,
                scope_key=scope_key,
                visibility=visibility,
                authorization_context=caller_authorization,
                # Only --fork-self, which resolves the source from AVIBE_SESSION_ID, is the Agent's own fork
                # from inside its live Turn; --fork-session is a user's fork even when it names that Session.
                self_fork=bool(getattr(args, "fork_self", False)),
            )
            session_id = fork_result.session_id
            reserved_session_id = session_id
            if agent_name:
                agent = agent_store.require_enabled(agent_name)
        if session_id and not session_key:
            target = resolve_session_id_target(session_id)
            session_key = target.session_key.to_key()
            agent = _resolve_agent_for_target(
                agent_name=agent_name or None,
                session_id=session_id,
                session_key=session_key,
                help_command="vibe agent run --help",
                agent_store=agent_store,
            )
        override_fields: dict = {}
        route_writes: dict = {}
        effective_model = fork_result.model if fork_result else model_override or (agent.model if agent else None)
        effective_effort = (
            fork_result.reasoning_effort if fork_result else effort_override or (agent.reasoning_effort if agent else None)
        )
        if model_override or effort_override or speed_override:
            # Checked only after the reservation, which admitted the caller to the source Session or the Agent, so a
            # refusal tells nothing about a Session or Agent the caller cannot reach; a refused pair releases the
            # reservation (the ``except`` below). The pair is the one the Session will run on: each override over the
            # default it would otherwise keep, the source Session's for a fork, else the Agent's.
            inherited_effort = effective_effort if model_override and not effort_override else None
            route_writes, override_fields = _new_session_model_overrides(
                backend=agent.backend,
                agent_label=agent.name,
                model=effective_model,
                reasoning_effort=None if inherited_effort else effective_effort,
                inherited_reasoning_effort=inherited_effort,
                speed=speed_override,
                hub_agent_reader=hub_agent_reader,
                help_command="vibe agent run --help",
            )
            effective_effort = route_writes.get("reasoning_effort", effective_effort)
        if route_writes and session_id:
            from core.services import sessions as sessions_service

            # Persist the same route decision as session update, including clearing an incompatible inherited effort.
            from storage.db import get_cached_sqlite_engine

            with get_cached_sqlite_engine().begin() as conn:
                sessions_service.update_session(
                    conn,
                    session_id,
                    **route_writes,
                    authorization_context=caller_authorization,
                )
        source_kind, source_actor, parent_run_id, provenance_metadata = _agent_run_source_from_caller(caller_context)
        if fork_result:
            provenance_metadata = {
                **provenance_metadata,
                "session_fork": fork_result.fork.to_metadata(),
            }
        from storage.resource_access_service import metadata_with_resource_user_context

        # `caller_context` above is descriptive provenance. Deferred execution
        # rechecks authority from the stored snapshot instead, so a remote
        # caller's own identity has to travel with the Run; a local caller keeps
        # no key and stays local.
        provenance_metadata = metadata_with_resource_user_context(
            provenance_metadata, caller_authorization
        )
        if close_after:
            provenance_metadata[AGENT_RUN_CLOSE_AFTER_METADATA_KEY] = True
        if bool(getattr(args, "no_reply", False)):
            from core.scheduled_tasks import AGENT_RUN_NO_REPLY_METADATA_KEY

            provenance_metadata[AGENT_RUN_NO_REPLY_METADATA_KEY] = True
        if callback_session_id:
            provenance_metadata[AGENT_RUN_CALLBACK_MODE_METADATA_KEY] = AGENT_RUN_CALLBACK_FAILURE_ONLY
        request = request_store.enqueue_agent_run(
            agent_name=agent.name if agent else None,
            agent_id=agent.id if agent else None,
            agent_backend=agent.backend if agent else None,
            # An existing Session's run never carries an override (``_validate_run_session_policy``).
            model=effective_model,
            reasoning_effort=effective_effort,
            session_policy=session_policy,
            session_key=session_key,
            session_id=session_id,
            message=message,
            source_kind=source_kind,
            source_actor=source_actor,
            parent_run_id=parent_run_id,
            callback_session_id=callback_session_id,
            callback_active=run_async,
            run_id=run_id,
            delivery_intent=delivery_intent,
            metadata=provenance_metadata or None,
            expected_enabled_agent_id=(agent.id if agent is not None and bool(agent_name) else None),
        )
        reserved_session_id = None
        # One run object: resolved identity and placement, plus an explicit no-reply policy.
        # The failure-only callback route stays internal.
        payload = {
            "run": _present_fields(
                {
                    "id": request.id,
                    "status": "queued",
                    "run_type": request.request_type,
                    "agent_name": agent.name if agent else None,
                    "session_id": session_id,
                    "scope_id": _scope_id_payload_from_session(session_id),
                    "visibility": target.visibility if session_id else visibility,
                    **({"no_reply": True} if bool(getattr(args, "no_reply", False)) else {}),
                }
            ),
        }
        return _cli_payload("agent_run", **payload, **override_fields), callback_session_id
    except Exception:
        if reserved_session_id:
            _release_cli_session_reservation(
                reserved_session_id,
                reason="Agent Run enqueue failed before its Session reservation was adopted",
            )
        raise


async def _wait_for_run_result(
    store: TaskExecutionStore, run_id: str, *, wait_timeout: Optional[float],
    on_terminal_read: Callable[[], None] | None = None,
) -> dict:
    from storage.background import normalize_run_status

    started = time.monotonic()
    max_wait = wait_timeout if wait_timeout is not None else 1800.0
    while True:
        run = await asyncio.to_thread(store.get_run, run_id)
        if run and normalize_run_status(run.get("status")) in {"succeeded", "failed", "canceled"}:
            if on_terminal_read is not None:
                on_terminal_read()
            try:
                await asyncio.to_thread(store.record_sync_return, run_id)
            except Exception:
                # An optional safety-net receipt must never replace the result
                # the caller waited for. An unacknowledged pair can notify later.
                logger.warning("Failed to acknowledge sync return for Run %s", run_id, exc_info=True)
            return _run_payload(run)
        elapsed = time.monotonic() - started
        if elapsed >= max_wait:
            run = run or {"id": run_id}
            run["wait_state"] = "detached"
            run["handoff_reason"] = "wait_limit_reached"
            run["wait_elapsed_seconds"] = round(elapsed, 3)
            return _run_payload(run)
        await asyncio.sleep(0.25)


def _model_request_store():
    from core.agent_core.ai.request_artifacts import RequestArtifactStore

    return RequestArtifactStore(paths.get_model_request_artifacts_dir())


def _model_request_summary(meta: dict) -> dict:
    """One kept model request, by its typed facts: never a body, header value it did not allow, or error message."""

    request = meta.get("request") if isinstance(meta.get("request"), dict) else {}
    outcome = meta.get("outcome") if isinstance(meta.get("outcome"), dict) else {}
    return {
        "id": meta.get("id"),
        "state": meta.get("state"),
        "created_at": meta.get("created_at"),
        "finished_at": meta.get("finished_at"),
        "session_id": meta.get("session_id"),
        "turn_id": meta.get("turn_id"),
        "protocol": request.get("protocol"),
        "provider": request.get("provider"),
        "model": request.get("model"),
        "source_id": request.get("source_id"),
        "outcome": outcome.get("kind"),
        "error_kind": outcome.get("error_kind"),
        "http_status": outcome.get("http_status"),
        "request_bytes": request.get("body_bytes"),
        "size_bytes": meta.get("size_bytes"),
    }


def _model_request_error(exc: Exception, *, help_command: str) -> int:
    from core.agent_core.ai.request_artifacts import ArtifactStoreError

    if isinstance(exc, ArtifactStoreError):
        exc = TaskCliError(str(exc), code="model_request_unavailable", help_command=help_command)
    _print_task_error(exc, help_command=help_command)
    return 1


def cmd_model_requests_list(args):
    help_command = "vibe model-requests list --help"
    try:
        page_request = _page_request_from_args(args, help_command=help_command)
        store = _model_request_store()
        entries = store.entries()
        if getattr(args, "session_id", None):
            entries = [meta for meta in entries if meta.get("session_id") == args.session_id]
        if getattr(args, "state", None):
            entries = [meta for meta in entries if meta.get("state") == args.state]
        result = page_sequence(entries, page_request)
        command = ["vibe", "model-requests", "list"]
        _add_optional_arg(command, "--session-id", getattr(args, "session_id", None))
        _add_optional_arg(command, "--state", getattr(args, "state", None))
        _print_cli_payload(
            "model_requests",
            directory=str(store.root),
            model_requests=[_model_request_summary(meta) for meta in result.items],
            **_paginated_fields(result, command=command),
        )
        return 0
    except Exception as exc:
        return _model_request_error(exc, help_command=help_command)


def cmd_model_requests_show(args):
    help_command = "vibe model-requests show --help"
    try:
        from core.agent_core.ai.request_artifacts import META_FILE, REQUEST_FILE, RESPONSE_FILE

        store = _model_request_store()
        meta = store.meta(args.request_id)
        meta["state"] = store.state(meta)
        directory = store.path(args.request_id)
        files = {
            name: (directory / name).stat().st_size
            for name in (REQUEST_FILE, RESPONSE_FILE, META_FILE)
            if (directory / name).is_file()
        }
        _print_cli_payload("model_request", model_request=meta, directory=str(directory), files=files)
        return 0
    except Exception as exc:
        return _model_request_error(exc, help_command=help_command)


def cmd_model_requests_export(args):
    help_command = "vibe model-requests export --help"
    try:
        store = _model_request_store()
        target = store.export(args.request_id, Path(args.to))
        _print_cli_payload(
            "model_request_export",
            id=args.request_id,
            path=str(target),
            files=sorted(path.name for path in target.iterdir()),
        )
        return 0
    except FileExistsError:
        error = TaskCliError(
            f"{Path(args.to).expanduser() / args.request_id} already exists",
            code="model_request_export_exists",
            hint="Export into another directory, or remove the earlier export first.",
            help_command=help_command,
        )
        return _model_request_error(error, help_command=help_command)
    except Exception as exc:
        return _model_request_error(exc, help_command=help_command)


def _runs_list_payload(
    args,
    *,
    caller_env: Optional[Mapping[str, str]] = None,
    request_store: Any = None,
) -> dict:
    scope = _resolve_session_list_scope(
        args,
        help_command="vibe runs list --help",
        caller_env=caller_env,
    )
    page_request = _page_request_from_args(args, help_command="vibe runs list --help")
    created_after = _parse_cli_time_filter(
        getattr(args, "created_after", None),
        field_name="--created-after",
        help_command="vibe runs list --help",
    )
    created_before = _parse_cli_time_filter(
        getattr(args, "created_before", None),
        field_name="--created-before",
        help_command="vibe runs list --help",
    )
    store = request_store if request_store is not None else _task_request_store(read_only=True)
    result = store.list_runs_page(
        status=getattr(args, "status", None),
        run_type=getattr(args, "type", None),
        agent_name=getattr(args, "agent", None),
        agent_backend=getattr(args, "backend", None),
        session_id=scope.session_id,
        definition_id=getattr(args, "definition_id", None),
        created_after=created_after,
        created_before=created_before,
        query=getattr(args, "query", None),
        page_request=page_request,
        newest_first=True,
    )
    command = ["vibe", "runs", "list", *scope.command_args()]
    _add_optional_arg(command, "--status", getattr(args, "status", None))
    _add_optional_arg(command, "--type", getattr(args, "type", None))
    _add_optional_arg(command, "--agent", getattr(args, "agent", None))
    _add_optional_arg(command, "--backend", getattr(args, "backend", None))
    _add_optional_arg(command, "--definition-id", getattr(args, "definition_id", None))
    _add_optional_arg(command, "--created-after", created_after)
    _add_optional_arg(command, "--created-before", created_before)
    _add_optional_arg(command, "--q", getattr(args, "query", None))
    return _cli_payload(
        "agent_runs",
        **scope.payload(),
        runs=[_run_payload(run, brief=True) for run in result.items],
        **_paginated_fields(result, command=command),
    )


def cmd_runs_list(args):
    try:
        print(_json_text(_runs_list_payload(args), stream=sys.stdout))
        return 0
    except Exception as exc:
        _print_task_error(exc, help_command="vibe runs list --help")
        return 1


def cmd_runs_show(args):
    try:
        run_id, run_default_notice = _resolve_caller_run_id(
            args,
            purpose="Run",
            help_command="vibe runs show --help",
        )
    except Exception as exc:
        _print_task_error(exc, help_command="vibe runs show --help")
        return 1
    run = _task_request_store(read_only=True).get_run(run_id)
    if run is None:
        _print_task_error(TaskCliError(f"run '{run_id}' not found", code="run_not_found", details={"run_id": run_id}))
        return 1
    if getattr(args, "brief", False):
        _print_cli_payload("agent_run", run=_run_payload(run, brief=True))
        return 0
    run_payload = _run_payload(run)
    session_runtime = _live_session_runtime_for_run(run_payload)
    if session_runtime is not None:
        run_payload["session_runtime"] = session_runtime
    payload_fields = {"run": run_payload}
    if run_default_notice:
        payload_fields["run_default_notice"] = run_default_notice
    _print_cli_payload("agent_run", **payload_fields)
    return 0


def _live_session_runtime_for_run(run: dict) -> dict | None:
    """Attach authoritative controller ownership to an active Session Run."""
    from storage.background import normalize_run_status

    if normalize_run_status(run.get("status")) not in {"queued", "running"}:
        return None
    session_id = _run_session_id(run)
    if not session_id:
        return None
    from vibe import internal_client

    try:
        result = asyncio.run(internal_client.turn_state(session_id))
    except internal_client.InternalServerTimeout:
        return {"available": False, "reason": "controller_probe_timeout"}
    except internal_client.InternalServerUnavailable:
        return {"available": False, "reason": "controller_unavailable"}
    except Exception:
        logger.debug("Failed to inspect live Session owner for Run %s", run.get("id"), exc_info=True)
        return {"available": False, "reason": "controller_probe_failed"}
    body = result.get("body") if isinstance(result, dict) else None
    if result.get("status_code") != 200 or not isinstance(body, dict):
        return {"available": False, "reason": "controller_probe_rejected"}
    return {"available": True, **body}


def _run_type(run: dict | None) -> str:
    if not isinstance(run, dict):
        return ""
    return str(run.get("run_type") or run.get("request_type") or "").strip()


def _run_session_id(run: dict | None) -> str:
    if not isinstance(run, dict):
        return ""
    return str(run.get("session_id") or "").strip()


def _sender_is_canceling_own_run(run: dict | None, caller_context) -> bool:
    """A sender already knows when it explicitly cancels its own delegated Run."""

    if not isinstance(run, dict) or caller_context is None:
        return False
    caller_session_id = str(getattr(caller_context, "session_id", None) or "").strip()
    return bool(
        caller_session_id
        and str(run.get("source_kind") or "").strip() == "agent"
        and str(run.get("source_actor") or "").strip() == caller_session_id
        and str(run.get("callback_session_id") or "").strip() == caller_session_id
    )


def _should_attempt_live_run_cancel(run: dict | None) -> bool:
    from storage.background import normalize_run_status

    if not isinstance(run, dict):
        return False
    return (
        _run_type(run) == "agent_run"
        and normalize_run_status(run.get("status")) == "running"
        and bool(_run_session_id(run))
    )


def _recorded_only_cancel_result(*, reason_code: str, detail: object | None = None) -> dict:
    result = {
        "code": "cancel_request_recorded_only",
        "live_cancel_attempted": reason_code not in {"not_running_agent_run", "missing_session_id"},
        "live_cancel_confirmed": False,
        "reason_code": reason_code,
        "message": "Cancel request was recorded, but no live backend turn was stopped.",
    }
    if detail is not None:
        result["detail"] = detail
    return result


def _record_live_cancel_fallback(
    store: TaskExecutionStore,
    run_id: str,
    *,
    reason_code: str,
    suppress_callback: bool = False,
    restore_callback: bool = False,
    detail: object | None = None,
) -> dict:
    store.cancel_run(run_id, suppress_callback=suppress_callback)
    if restore_callback:
        store.mark_callback_pending(run_id)
    return _recorded_only_cancel_result(reason_code=reason_code, detail=detail)


def _initial_cancel_result(run: dict | None) -> dict:
    from storage.background import normalize_run_status

    if not isinstance(run, dict):
        return _recorded_only_cancel_result(reason_code="run_not_found")
    status = normalize_run_status(run.get("status"))
    if status == "queued":
        return {
            "code": "queued_canceled",
            "live_cancel_attempted": False,
            "live_cancel_confirmed": False,
            "message": "Queued run was canceled before it started.",
        }
    if _run_type(run) != "agent_run" or status != "running":
        return _recorded_only_cancel_result(reason_code="not_running_agent_run")
    if not _run_session_id(run):
        return _recorded_only_cancel_result(reason_code="missing_session_id")
    return {
        "code": "cancel_request_recorded",
        "live_cancel_attempted": False,
        "live_cancel_confirmed": False,
        "message": "Cancel request was recorded.",
    }


def _live_cancel_failure_code(status_code: int | None, body: object) -> str:
    body_code = ""
    body_status = ""
    if isinstance(body, dict):
        body_code = str(body.get("code") or "").strip()
        body_status = str(body.get("status") or "").strip()
    if body_code == "not_in_flight" or status_code == 404:
        return "not_in_flight"
    if body_code == "stop_failed" or status_code == 409:
        return "stop_failed"
    if body_status:
        return body_status
    if status_code is None:
        return body_code or "live_cancel_failed"
    if status_code >= 500:
        return body_code or "internal_error"
    return body_code or "live_cancel_not_confirmed"


def _live_cancel_was_confirmed(status_code: int | None, body: object) -> bool:
    if status_code is None or status_code < 200 or status_code >= 300:
        return False
    if isinstance(body, dict) and body.get("ok") is False:
        return False
    if not isinstance(body, dict):
        return False
    return str(body.get("status") or "").strip() in {"cancel_requested", "stale_released"}


async def _call_session_owner(turns, call: Callable[[Any], Any], status_code: Callable[[dict], int]) -> dict:
    """The live Session owner's answer, as ``{status_code, body}`` its HTTP adapter gave.

    Called in the controller rather than through a self HTTP round trip. Shielded,
    so a dropped request never interrupts an ownership transition the owner has
    begun; the bound, and its ``InternalServerUnavailable`` reading, are the ones
    the HTTP client had.
    """
    from core.control_requests import LIVE_OWNER_SECONDS
    from vibe import internal_client

    if turns is None:
        raise internal_client.InternalServerUnavailable("the live Session owner is unavailable")
    owner_call = asyncio.ensure_future(call(turns))
    owner_call.add_done_callback(lambda done: done.cancelled() or done.exception())
    try:
        body = await asyncio.wait_for(asyncio.shield(owner_call), LIVE_OWNER_SECONDS)
    except asyncio.TimeoutError as exc:
        raise internal_client.InternalServerUnavailable("the live Session owner did not answer in time") from exc
    return {"status_code": status_code(body), "body": body}


async def _cancel_live_agent_run(
    store: TaskExecutionStore,
    run: dict,
    turns,
    *,
    suppress_callback: bool = False,
) -> dict:
    from core.internal_server import cancel_status_code

    session_id = _run_session_id(run)
    run_id = str(run.get("id") or "").strip()
    from vibe import internal_client

    restore_callback = suppress_callback and str(run.get("callback_status") or "").strip() == "pending"

    async def _cancel_owner(owner):
        kwargs = {"agent_run_id": run_id}
        if suppress_callback:
            kwargs["suppress_callback"] = True
        return await owner.cancel(session_id, **kwargs)

    try:
        controller_result = await _call_session_owner(
            turns, _cancel_owner, cancel_status_code
        )
    except internal_client.InternalServerUnavailable as exc:
        return await asyncio.to_thread(
            _record_live_cancel_fallback,
            store,
            run_id,
            reason_code="internal_unavailable",
            suppress_callback=suppress_callback,
            detail=str(exc),
        )
    except Exception as exc:  # noqa: BLE001
        return await asyncio.to_thread(
            _record_live_cancel_fallback,
            store,
            run_id,
            reason_code="live_cancel_failed",
            suppress_callback=suppress_callback,
            detail=str(exc),
        )
    return await asyncio.to_thread(
        _settle_live_cancel,
        store,
        run_id,
        controller_result,
        suppress_callback=suppress_callback,
        restore_callback=restore_callback,
    )


def _settle_live_cancel(
    store: TaskExecutionStore,
    run_id: str,
    controller_result: dict,
    *,
    suppress_callback: bool = False,
    restore_callback: bool = False,
) -> dict:
    """Classify the owner's answer and record the durable half, as the Stop it answered."""
    from storage.background import normalize_run_status

    status_code = controller_result.get("status_code")
    try:
        normalized_status_code = int(status_code) if status_code is not None else None
    except (TypeError, ValueError):
        normalized_status_code = None
    body = controller_result.get("body") or {}
    if (
        normalized_status_code is not None
        and 200 <= normalized_status_code < 300
        and isinstance(body, dict)
        and str(body.get("status") or "").strip() == "run_detached"
    ):
        saved = store.get_run(run_id)
        return {
            "code": "run_canceled_without_live_stop",
            "live_cancel_attempted": False,
            "live_cancel_confirmed": False,
            "run_terminalized": bool(
                saved and normalize_run_status(saved.get("status")) == "canceled"
            ),
            "controller_status_code": normalized_status_code,
            "controller_response": body,
            "message": "Run was canceled before its input reached the live Session turn.",
        }
    if (
        normalized_status_code is not None
        and 200 <= normalized_status_code < 300
        and isinstance(body, dict)
        and str(body.get("status") or "").strip() == "run_settled"
    ):
        if restore_callback:
            store.mark_callback_pending(run_id)
        return {
            "code": "run_already_settled",
            "live_cancel_attempted": False,
            "live_cancel_confirmed": False,
            "run_terminalized": False,
            "controller_status_code": normalized_status_code,
            "controller_response": body,
            "message": "Run had already settled before cancellation acquired ownership.",
        }
    if not _live_cancel_was_confirmed(normalized_status_code, body):
        return _record_live_cancel_fallback(
            store,
            run_id,
            reason_code=_live_cancel_failure_code(normalized_status_code, body),
            suppress_callback=suppress_callback,
            restore_callback=restore_callback,
            detail={
                "controller_status_code": normalized_status_code,
                "controller_response": body,
            },
        )

    run_terminalized = store.mark_run_canceled(run_id, suppress_callback=suppress_callback)
    return {
        "code": "live_cancel_confirmed",
        "live_cancel_attempted": True,
        "live_cancel_confirmed": True,
        "run_terminalized": run_terminalized,
        "controller_status_code": normalized_status_code,
        "controller_response": body,
        "message": "Live backend turn was stopped and the run was marked canceled.",
    }


def cmd_runs_cancel(args):
    return _control_command("runs.cancel", args)


def _runs_cancel(args, invocation: _ServiceInvocation):
    store = invocation.stores.request_store
    run_id = args.run_id

    def payload(cancel_result: dict) -> dict:
        run = store.get_run(run_id)
        return _cli_payload(
            "agent_run",
            cancel_requested=True,
            cancel_code=cancel_result["code"],
            cancel_result=cancel_result,
            run=_run_payload(run or {"id": run_id}),
        )

    existing = store.get_run(run_id)
    if existing is None:
        raise TaskCliError(f"run '{run_id}' not found", code="run_not_found", details={"run_id": run_id})
    caller_context = caller_context_from_env(invocation.caller_env)
    suppress_callback = _sender_is_canceling_own_run(existing, caller_context)
    if _should_attempt_live_run_cancel(existing):
        turns = invocation.stores.session_turns

        async def cancel_live() -> dict:
            from core.runtime_work import answer_caught_cancellation, land_step

            async def stop_and_settle() -> dict:
                cancel_result = await _cancel_live_agent_run(
                    store,
                    existing,
                    turns,
                    suppress_callback=suppress_callback,
                )
                return await asyncio.to_thread(payload, cancel_result)

            # Once the owner is asked, this command still owns the durable half --
            # terminalizing, or recording the fallback -- so a dropped request waits
            # for that bounded step to land before its cancellation is answered.
            landed, cancelled = await land_step(stop_and_settle())
            if cancelled:
                answer_caught_cancellation(landed)
            return landed.result()

        return cancel_live
    if not store.cancel_run(run_id, suppress_callback=suppress_callback):
        raise TaskCliError(f"run '{run_id}' not found", code="run_not_found", details={"run_id": run_id})
    return payload(_initial_cancel_result(existing))


def _format_byte_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size /= 1024
        if size < 1024:
            return f"{size:.1f} {unit}"
    return f"{size:.1f} PiB"


def cmd_data_retention(args):
    from config.v2_config import V2Config
    from storage import agent_events_retention
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state

    maintenance = contextlib.ExitStack()
    try:
        if bool(getattr(args, "compact", False)):
            from vibe import runtime

            try:
                maintenance.enter_context(runtime.offline_maintenance())
            except runtime.OfflineMaintenanceUnavailable as exc:
                print(f"{exc} To run retention online, omit --compact. No retention was performed.", file=sys.stderr)
                return 1
        ensure_sqlite_state()
        should_run = bool(getattr(args, "run", False)) or bool(getattr(args, "compact", False))
        engine = create_sqlite_engine(read_only=not should_run)
        # LIFO cleanup closes SQLite before the offline boundary admits starts.
        maintenance.callback(engine.dispose)
        days_override = getattr(args, "days", None)
        # The configured window is the default; --days overrides for this call.
        # A recovered/unreadable config must not silently run with substituted
        # defaults: deletion is irreversible, so the run refuses unless the
        # user supplies an explicit --days window.
        policy = agent_events_retention.RetentionPolicy(
            enabled=False,
            days=agent_events_retention.DEFAULT_RETENTION_DAYS,
            recovered=True,
        )
        try:
            config = V2Config.load()
            policy = agent_events_retention.resolve_policy(config)
        except Exception:
            # Unreadable/missing config: the controller disables the
            # automatic pass, so the status must not claim it is enabled.
            policy = agent_events_retention.RetentionPolicy(
                enabled=False,
                days=agent_events_retention.DEFAULT_RETENTION_DAYS,
                recovered=True,
            )
        retention_days = policy.days
        enabled = policy.enabled
        config_recovered = policy.recovered
        if days_override is not None:
            retention_days = int(days_override)
            try:
                agent_events_retention.validate_retention_days(retention_days)
            except ValueError:
                # Never silently clamp an explicit window: --days 0 would
                # delete everything older than one day after normalization.
                print(
                    f"--days must be between {agent_events_retention.MIN_RETENTION_DAYS} and {agent_events_retention.MAX_RETENTION_DAYS}; refusing to run instead of silently clamping the window.",
                    file=sys.stderr,
                )
                return 1
            config_recovered = False
        if config_recovered and should_run:
            print(
                "The Avibe config could not be read (recovery defaults active); the retention policy is unknown. Re-run with an explicit --days window to delete anything.",
                file=sys.stderr,
            )
            return 1

        exit_code = 0
        if should_run:
            payload = agent_events_retention.run_once(
                engine,
                retention_days=retention_days,
                force=True,
                compact=bool(getattr(args, "compact", False)),
            )
            run_status = str(payload.get("status"))
            if run_status in {"busy", "lease_lost", "cancelled"}:
                # busy: nothing deleted; lease_lost: partial deletion without
                # completion marker — automation must retry both, not record
                # success.
                exit_code = 1
            # ok_with_contested_compaction keeps exit 0: deletion completed
            # and its marker is written; only the compaction was contested.
        else:
            payload = {"mode": "plan", "enabled": enabled, **agent_events_retention.retention_status(engine, retention_days=retention_days)}
        if getattr(args, "json", False):
            _print_cli_payload("data_retention", **payload)
        else:
            _print_data_retention_human(payload)
        return exit_code
    except Exception as exc:  # noqa: BLE001
        from storage.migrations import ServiceUpdatePending

        if isinstance(exc, ServiceUpdatePending):
            raise
        print(f"Trace retention command failed: {str(exc)}", file=sys.stderr)
        return 1
    finally:
        maintenance.close()


_COMPACTION_REASONS = {
    "checkpoint_busy": "the database is busy with concurrent readers/writers",
    "post_checkpoint_busy": "the database is busy with concurrent readers/writers",
    "insufficient_free_space": "there is not enough free disk space to rewrite the database safely",
    "free_space_unknown": "there is not enough free disk space to rewrite the database safely",
}


def _print_data_retention_human(payload: dict) -> None:
    from storage import agent_events_retention as _retention

    mode = str(payload.get("mode") or "run")
    if mode == "plan":
        plan = payload.get("plan") or {}
        print(
            "{count} trace row(s) older than {days} day(s) are eligible ({size} of payload text).".format(count=int(plan.get("eligible_count") or 0), size=_format_byte_size(int(plan.get("eligible_logical_bytes") or 0)), days=int(plan.get("retention_days") or _retention.DEFAULT_RETENTION_DAYS))
        )
        last = payload.get("last_run") or {}
        if last:
            print("Last retention run: {at}, deleted {rows} row(s).".format(at=str(last.get("finished_at")), rows=int(last.get("deleted_rows") or 0)))
        else:
            print("No retention run has completed yet.")
        if payload.get("enabled") is False:
            print("Trace retention is disabled in runtime config; the daily task will not delete anything.")
        compaction = payload.get("compaction") or {}
        print(
            "Reclaimable inside the database right now: {size}.".format(size=_format_byte_size(int(compaction.get("reclaimable_bytes") or 0)))
        )
        return
    status = str(payload.get("status") or "unknown")
    if status == "ok":
        print("Retention pass deleted {rows} trace row(s).".format(rows=int(payload.get("deleted_rows") or 0)))
        compaction = payload.get("compaction") or {}
        compaction_status = str(compaction.get("status") or "not_attempted")
        if compaction_status == "vacuumed":
            print("Database compacted; {size} returned to disk.".format(size=_format_byte_size(int(compaction.get("reclaimed_bytes") or 0))))
        elif compaction_status == "deferred":
            print(
                "Compaction deferred ({reason}); rows are deleted, disk space returns on a later safe pass.".format(
                    reason=_COMPACTION_REASONS.get(str(compaction.get("reason")), "compaction was not safe to run")
                )
            )
        elif compaction_status == "skipped":
            print("Compaction skipped: too little would be reclaimed.")
    elif status == "not_due":
        print("Retention already ran within the last day; nothing to do.")
    elif status == "busy":
        print("Another retention run is active; try again later.")
    elif status == "lease_lost":
        print("This pass lost its lease to another retention run; deletion stopped partway and no completion was recorded. Retry once the other run finishes.")
    elif status == "cancelled":
        print("Retention stopped at a batch boundary; no completion was recorded.")
    elif status == "ok_with_contested_compaction":
        print("Retention pass deleted {rows} trace row(s).".format(rows=int(payload.get("deleted_rows") or 0)))
        print("Compaction deferred ({reason}); rows are deleted, disk space returns on a later safe pass.".format(reason="compaction was not safe to run"))
    else:
        print(f"retention status: {status}")


def cmd_data_skill_usage(args):
    """Instance-management diagnostics; statistics remain off the user-facing UI."""
    try:
        from storage.resource_access_service import resolve_resource_access_context
        from storage import skill_observability
        from core.skill_observability import collection_enabled
        from storage.db import create_sqlite_engine, get_cached_sqlite_engine

        caller = caller_resource_user_context(caller_context_from_env())
        if not resolve_resource_access_context(caller).can_manage_instance:
            raise TaskCliError("Instance Member or Owner access is required.", code="forbidden")
        if args.clear and not args.yes:
            raise TaskCliError("Clearing Skill statistics requires --yes.", code="confirmation_required")
        if args.yes and not args.clear:
            raise TaskCliError("--yes requires --clear.", code="invalid_arguments")
        enabled = collection_enabled()
        from storage.importer import ensure_sqlite_state

        ensure_sqlite_state()
        if args.clear:
            with get_cached_sqlite_engine().begin() as conn:
                result = skill_observability.clear(conn)
        else:
            engine = create_sqlite_engine(read_only=True)
            try:
                with engine.connect() as conn:
                    result = skill_observability.status(conn)
            finally:
                engine.dispose()
        _print_cli_payload("skill_usage", enabled=enabled, **result)
        return 0
    except Exception as exc:
        _print_task_error(exc, help_command="vibe data skill-usage --help")
        return 1


DATA_QUERY_MAX_CHARS = 2000


def _bounded_query_rows(rows: list[dict], max_chars: int) -> tuple[list[dict], int]:
    """Rows with each text value cut to ``max_chars`` characters, and how many were cut.

    One message body can run to hundreds of thousands of characters; a page of them
    would fill an Agent's context. A cut value ends ``…[+N chars]``, so the Agent
    knows what it did not see and can read it with ``--max-chars 0`` or ``excerpt()``.
    """

    if max_chars <= 0:
        return rows, 0
    cut = 0
    bounded: list[dict] = []
    for row in rows:
        values = {}
        for column, value in row.items():
            if isinstance(value, str) and len(value) > max_chars:
                value = f"{value[:max_chars]}…[+{len(value) - max_chars} chars]"
                cut += 1
            values[column] = value
        bounded.append(values)
    return bounded, cut


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def _query_records_text(result, page_fields: dict, *, rows: list[dict], cut_note: str | None) -> str:
    """``vibe data query --format text``: each row as an expanded record, values verbatim.

    JSON escapes every newline and quote of a transcript or message body, so
    Agents re-printed rows just to read them. A multi-line value starts on the
    line after its column name, indented two spaces; SQL NULL prints ``(null)``.
    """

    lines: list[str] = []
    offset = (result.pagination.page - 1) * result.pagination.limit
    for number, row in enumerate(rows, start=offset + 1):
        lines.append(f"-[ RECORD {number} ]")
        for column, value in row.items():
            text = "(null)" if value is None else str(value)
            value_lines = text.splitlines()
            if len(value_lines) > 1:
                lines.append(f"{column}:")
                lines.extend(f"  {line}" if line else "" for line in value_lines)
            else:
                lines.append(f"{column}: {text}" if text else f"{column}:")
    if not rows:
        lines.append("(0 rows)")
    if cut_note:
        lines.append(cut_note)
    if page_fields.get("message"):
        lines.append(page_fields["message"])
    return "\n".join(lines)


def _query_more_rows_message(result, shown: int, page_fields: dict, *, with_command: bool) -> str | None:
    """The one line saying a page cut rows off: which rows it shows and how to read on.

    Text output ends it with the next page's command; JSON keeps that command in
    ``pagination.next_command`` alone.
    """

    pagination = page_fields["pagination"]
    if not pagination.get("has_more"):
        return None
    limit = result.pagination.limit
    first = (result.pagination.page - 1) * limit + 1
    line = f"Rows {first}-{first + shown - 1} shown; more match."
    if limit < MAX_PAGE_LIMIT:
        line += f" --limit reads up to {MAX_PAGE_LIMIT} per page."
    if not pagination.get("next_command"):
        return f"{line} Add --page {pagination['next_page']} --limit {limit} to continue."
    return f"{line} Next page: {pagination['next_command']}" if with_command else line


def cmd_data_query(args):
    from storage.read_only_query import ReadOnlyQueryError, run_read_only_query

    try:
        sql = getattr(args, "sql", None)
        sql_file = getattr(args, "sql_file", None)
        if sql_file:
            sql = sys.stdin.read() if sql_file == "-" else Path(sql_file).read_text(encoding="utf-8")
        page_request = _page_request_from_args(args, help_command="vibe data query --help")
        result = run_read_only_query(
            sql or "", page_request=page_request,
            user_context=caller_resource_user_context(caller_context_from_env()),
        )
        command = ["vibe", "data", "query"]
        if getattr(args, "sql", None):
            _add_optional_arg(command, "--sql", getattr(args, "sql", None))
        elif sql_file and sql_file != "-":
            _add_optional_arg(command, "--sql-file", sql_file)
        text_format = getattr(args, "format", "json") == "text"
        if text_format:
            command.extend(["--format", "text"])
        max_chars = getattr(args, "max_chars", DATA_QUERY_MAX_CHARS)
        if max_chars != DATA_QUERY_MAX_CHARS:
            command.extend(["--max-chars", str(max_chars)])
        rows, cut = _bounded_query_rows(result.rows, max_chars)
        cut_note = (
            f"{cut} value(s) cut at {max_chars} characters (marked …[+N chars]); "
            "read them whole with --max-chars 0, or around a term with excerpt(column, 'term')."
            if cut
            else None
        )
        omit_next_command = bool(sql_file == "-")
        page_fields = _paginated_fields(
            result.pagination,
            command=command,
            include_next_command=not omit_next_command,
        )
        more = _query_more_rows_message(result, len(rows), page_fields, with_command=text_format)
        if more:
            page_fields["message"] = more
        if text_format:
            print(_query_records_text(result, page_fields, rows=rows, cut_note=cut_note))
            return 0
        _print_cli_payload(
            "data_query",
            columns=result.columns,
            rows=rows,
            **({"truncated_values": cut, "truncation": cut_note} if cut else {}),
            **page_fields,
        )
        return 0
    except ReadOnlyQueryError as exc:
        _print_task_error(
            TaskCliError(str(exc), code=exc.code, hint=exc.hint, help_command="vibe data query --help")
        )
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command="vibe data query --help")
        return 1


def cmd_data_cache(args):
    """Summarize Vibey cache behavior from read-only diagnostic views."""
    from storage.read_only_query import ReadOnlyQueryError

    help_command = "vibe data cache --help"
    try:
        now = datetime.now(timezone.utc)
        since_text = _parse_cli_time_filter(
            getattr(args, "since", None) or "7d", field_name="--since", help_command=help_command
        )
        until_text = _parse_cli_time_filter(
            getattr(args, "until", None), field_name="--until", help_command=help_command
        )
        since = datetime.fromisoformat(since_text.replace("Z", "+00:00")) if since_text else now - timedelta(days=7)
        until = datetime.fromisoformat(until_text.replace("Z", "+00:00")) if until_text else now
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        since = since.astimezone(timezone.utc)
        until = until.astimezone(timezone.utc)
        if until <= since:
            raise TaskCliError("--until must be later than --since", code="invalid_time_range", help_command=help_command)
        from core.handlers.cache_metrics import report
        from storage.cache_window import DEFAULT_LOOKBACK_HOURS, cache_window_sql

        bounded = getattr(args, 'creation_window', False)
        hours = getattr(args, 'lookback_hours', None)
        emit_sql = getattr(args, 'print_sql', False)
        if (hours is not None or emit_sql) and not bounded:
            raise TaskCliError("--lookback-hours and --print-sql require --creation-window", code="invalid_time_range", help_command=help_command)
        hours = DEFAULT_LOOKBACK_HOURS if hours is None else hours
        if emit_sql:
            print(cache_window_sql(since, until, session_id=args.session_id, model=args.model, lookback_hours=hours))
            return 0
        payload = report(
            creation_window=bounded, lookback_hours=hours,
            since=since,
            until=until,
            session_id=getattr(args, "session_id", None),
            model=getattr(args, "model", None),
            user_context=caller_resource_user_context(caller_context_from_env()),
            db_path=paths.get_sqlite_state_path(),
        )
        _print_cli_payload("data_cache", **payload)
        return 0
    except ReadOnlyQueryError as exc:
        _print_task_error(TaskCliError(str(exc), code=exc.code, hint=exc.hint, help_command=help_command))
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


# Session commands: list/get are read-only; update changes title, visibility or scope placement.
# All three use the shared
# ``core.services.sessions`` business API (same entry the UI server uses) and
# never surface archived (soft-deleted) sessions.
# Lean list row: enough to locate a session and tell whether it is busy.
_SESSION_LIST_FIELDS = (
    "id",
    "title",
    "platform",
    "project_id",
    "agent_name",
    "agent_status",
    "last_active_at",
    "status",
)
# Detail (``get``) drops the lifecycle ``status`` (archived is never returned, so
# it is always "active"), the internal resume ``session_anchor`` (Agents resume by
# id), and ``agent_id`` (``agent_name`` is the Agent's unique key).
_SESSION_GET_OMIT = ("status", "session_anchor", "agent_id")


def _session_row(payload: dict, *, brief: bool) -> dict:
    if brief:
        # Storage's lifecycle status stays "active". The lean CLI row instead
        # exposes the digest/reply projection, when there is one.
        row = {key: payload.get(key) for key in _SESSION_LIST_FIELDS}
        row["status"] = payload.get("status_line")
        return _present_fields(row)
    return {key: value for key, value in payload.items() if key not in _SESSION_GET_OMIT}


def _validate_session_type(platform: str) -> None:
    from config.platform_registry import PLATFORM_REGISTRY

    if platform not in PLATFORM_REGISTRY:
        valid = ", ".join(sorted(PLATFORM_REGISTRY))
        raise TaskCliError(
            f"unknown --type '{platform}'",
            code="invalid_session_type",
            hint=f"Valid platforms: {valid} (avibe = Web/Workbench).",
            help_command="vibe session list --help",
        )


def _open_session_engine(*, read_only: bool = False):
    # Bootstrap/migrate the SQLite state first so a fresh Avibe home returns a clean
    # empty list / not-found instead of a raw "no such table" error (Codex P2).
    from storage.db import create_sqlite_engine

    _ensure_cli_sqlite_state()
    return create_sqlite_engine(paths.get_sqlite_state_path(), read_only=read_only)


def _session_list_payload(
    args,
    *,
    caller_env: Optional[Mapping[str, str]] = None,
    engine: Any = None,
) -> dict:
    platform = getattr(args, "type", None)
    if platform:
        _validate_session_type(platform)
    mine_session_id = None
    if getattr(args, "mine", False):
        mine_session_id = _default_session_id_from_caller(caller_context_from_env(caller_env))
        if not mine_session_id:
            raise TaskCliError(
                "--mine needs the caller Session from an Avibe Agent shell.",
                code="missing_caller_session",
                hint="Run it from an Avibe Agent shell, or omit --mine to list all visible Sessions.",
                help_command="vibe session list --help",
            )
    project_name = getattr(args, "project", None)
    page_request = _page_request_from_args(args, help_command="vibe session list --help")
    from core.services import sessions as sessions_service

    owned_engine = engine is None
    if owned_engine:
        engine = _open_session_engine(read_only=True)
    try:
        with engine.connect() as conn:
            project_id = None
            if project_name is not None:
                from storage import projects_service

                target = projects_service.resolve_project_target(
                    conn,
                    project_name,
                    active_only=True,
                    require_workdir=False,
                )
                project_id = target["id"]
            result = sessions_service.list_sessions_page(
                conn,
                platform=platform,
                project_id=project_id,
                mine_session_id=mine_session_id,
                page=page_request.page,
                limit=page_request.limit,
            )
    finally:
        if owned_engine:
            engine.dispose()
    command = ["vibe", "session", "list"]
    _add_optional_arg(command, "--type", platform)
    if getattr(args, "mine", False):
        command.append("--mine")
    _add_optional_arg(command, "--project", project_name)
    return _cli_payload(
        "agent_sessions",
        sessions=[_session_row(row, brief=True) for row in result.items],
        **_paginated_fields(result, command=command),
    )


def cmd_session_list(args):
    try:
        print(_json_text(_session_list_payload(args), stream=sys.stdout))
        return 0
    except Exception as exc:
        _print_task_error(exc, help_command="vibe session list --help")
        return 1


def cmd_session_get(args):
    from core.services import sessions as sessions_service

    try:
        session_id = _resolve_caller_session_id(
            args,
            help_command="vibe session get --help",
        )
        engine = _open_session_engine(read_only=True)
        with engine.connect() as conn:
            payload = sessions_service.get_active_session(conn, session_id)
    except LookupError:
        _print_task_error(
            TaskCliError(
                f"session '{session_id}' not found",
                code="session_not_found",
                details={"session_id": session_id},
            ),
            help_command="vibe session get --help",
        )
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command="vibe session get --help")
        return 1
    if getattr(args, "brief", False):
        _print_cli_payload("agent_session", session=_session_row(payload, brief=True))
        return 0
    _print_cli_payload(
        "agent_session",
        session=_session_row(payload, brief=False),
    )
    return 0


def cmd_session_send_now(args):
    """Promote a Session's exact FIFO head without adding work."""

    return _control_command("session.send-now", args)


def _session_send_now(args, invocation: _ServiceInvocation):
    from core.services import sessions as sessions_service

    session_id = None
    try:
        session_id = _resolve_caller_session_id(
            args,
            help_command="vibe session send-now --help",
            caller_env=invocation.caller_env,
        )
        with invocation.stores.session_engine.connect() as conn:
            # Promotion is chat work, so it is authorized before the owner is
            # asked to act under this request's authority.
            sessions_service.require_session_chat_access(conn, session_id)
    except LookupError as exc:
        raise _session_not_found(session_id) from exc
    turns = invocation.stores.session_turns

    async def promote() -> dict:
        from core.internal_server import send_now_status_code
        from vibe import internal_client

        try:
            controller_result = await _call_session_owner(
                turns, lambda owner: owner.send_now(session_id), send_now_status_code
            )
        except LookupError as exc:
            raise _session_not_found(session_id) from exc
        except internal_client.InternalServerUnavailable as exc:
            raise TaskCliError(
                "the live Session controller is unavailable",
                code="internal_unavailable",
                hint="Keep the queued messages intact and retry after the Avibe service is reachable.",
                details={"session_id": session_id, "detail": str(exc)},
            ) from exc
        return _session_send_now_payload(session_id, controller_result)

    return promote


def _session_not_found(session_id: Optional[str]) -> TaskCliError:
    return TaskCliError(
        f"session '{session_id}' not found",
        code="session_not_found",
        details={"session_id": session_id},
    )


def _session_send_now_payload(session_id: str, controller_result: dict) -> dict:
    raw_status_code = controller_result.get("status_code")
    try:
        status_code = int(raw_status_code)
    except (TypeError, ValueError):
        status_code = 500
    body = controller_result.get("body")
    result = dict(body) if isinstance(body, dict) else {}
    if not 200 <= status_code < 300 or result.get("ok") is False:
        code = str(result.get("code") or result.get("status") or "send_now_failed")
        detail = str(result.get("detail") or result.get("message") or code)
        raise TaskCliError(
            detail,
            code=code,
            hint="The active turn and durable queue were left intact; retry or let the turn finish normally.",
            details={
                "session_id": session_id,
                "controller_status_code": status_code,
                "controller_response": result,
            },
        )
    return _cli_payload(
        "session_send_now",
        session_id=session_id,
        status=str(result.get("status") or "unknown"),
        result=result,
    )


def _queued_agent_run_id(row: dict) -> str | None:
    metadata = row.get("metadata")
    if not isinstance(metadata, dict):
        return None
    provenance = metadata.get("scheduled_provenance")
    if not isinstance(provenance, dict):
        return None
    platform_specific = provenance.get("platform_specific")
    if not isinstance(platform_specific, dict):
        return None
    if str(platform_specific.get("task_trigger_kind") or "").strip() != "agent_run":
        return None
    run_id = str(platform_specific.get("task_execution_id") or "").strip()
    return run_id or None


def _session_queue_row(row: dict, *, position: int) -> dict:
    return {
        "position": position,
        "id": str(row.get("id") or ""),
        "text": str(row.get("text") or ""),
        "created_at": row.get("created_at"),
        "author": row.get("author"),
        "source": row.get("source"),
        "run_id": _queued_agent_run_id(row),
        "requires_explicit_retry": row.get("requires_explicit_retry") is True,
        "retry_reason": row.get("retry_reason"),
    }


def cmd_session_queue_list(args):
    from core.scheduled_tasks import resolve_session_id_target
    from core.services import sessions as sessions_service
    from storage import message_deliveries

    session_id = None
    try:
        session_id = _resolve_caller_session_id(
            args,
            help_command="vibe session queue list --help",
        )
        page_request = _page_request_from_args(
            args,
            help_command="vibe session queue list --help",
        )
        engine = _open_session_engine(read_only=True)
        with engine.connect() as conn:
            sessions_service.require_session_chat_access(conn, session_id)
            target = resolve_session_id_target(session_id, read_only=True)
            if target.session_key.platform != "avibe":
                raise TaskCliError(
                    "queue inspection requires a Web/Workbench Agent Session",
                    code="session_queue_unsupported_target",
                    details={
                        "session_id": session_id,
                        "platform": target.session_key.platform,
                    },
                )
            result = message_deliveries.list_queued_page(
                conn,
                session_id,
                page_request=page_request,
            )
    except LookupError:
        _print_task_error(
            TaskCliError(
                f"session '{session_id}' not found",
                code="session_not_found",
                details={"session_id": session_id},
            ),
            help_command="vibe session queue list --help",
        )
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command="vibe session queue list --help")
        return 1

    _print_cli_payload(
        "session_queue",
        session_id=session_id,
        queued=[
            _session_queue_row(
                row,
                position=page_request.offset + index,
            )
            for index, row in enumerate(result.items, start=1)
        ],
        **_paginated_fields(
            result,
            command=["vibe", "session", "queue", "list", "--session-id", session_id],
        ),
    )
    return 0


def cmd_session_queue_remove(args):
    return _control_command("session.queue.remove", args)


def _session_queue_remove(args, invocation: _ServiceInvocation):
    from core.scheduled_tasks import resolve_session_id_target
    from core.services import sessions as sessions_service
    from storage import message_deliveries
    from storage.background import run_update_event_transaction

    session_id = None
    message_id = str(getattr(args, "message_id", "") or "").strip()
    try:
        session_id = _resolve_caller_session_id(
            args,
            help_command="vibe session queue remove --help",
            caller_env=invocation.caller_env,
        )
        with run_update_event_transaction(invocation.stores.session_engine) as conn:
            from storage.agent_session_rows import reserve_write_lock

            reserve_write_lock(conn)
            # Inside the writer transaction, before the row is retired: the
            # refusal and the delete decide on the same committed state.
            sessions_service.require_session_chat_access(conn, session_id)
            target = resolve_session_id_target(session_id)
            if target.session_key.platform != "avibe":
                raise TaskCliError(
                    "queue removal requires a Web/Workbench Agent Session",
                    code="session_queue_unsupported_target",
                    details={
                        "session_id": session_id,
                        "platform": target.session_key.platform,
                    },
                )
            removed = message_deliveries.retire_queued_with_run(
                conn,
                session_id,
                message_id,
            )
    except LookupError as exc:
        raise _session_not_found(session_id) from exc

    payload = _cli_payload(
        "session_queue_remove",
        session_id=session_id,
        message_id=message_id,
        removed=removed,
        status="removed" if removed else "not_found",
    )
    if not removed:
        return payload

    async def notify_live_ui() -> dict:
        # Best-effort and bounded, off the runtime-work executor, before the answer.
        await asyncio.to_thread(_post_session_queue_updated_to_live_ui, session_id)
        return payload

    return notify_live_ui


#: The one model family each single-vendor native CLI runs; Vibey and OpenCode run every family on their menus.
_NATIVE_BACKEND_VENDORS = {"claude": "anthropic", "codex": "openai"}
_VENDOR_FAMILY_LABELS = {"anthropic": "Claude", "openai": "GPT"}


def _remote_hub_agent_reader():
    """Model Hub's Agent payload from the running service, the read the Web route picker makes."""
    from vibe.model_hub_client import ModelHubRemoteService

    return ModelHubRemoteService().get_agent_sources


def _route_menu(backend: str, *, hub_agent_reader, help_command: str, provider: Optional[str] = None) -> dict:
    from vibe import api

    menu = api.route_menu_options(backend, hub_agent_reader=hub_agent_reader, provider=provider)
    if not menu.get("ok"):
        raise TaskCliError(
            menu.get("error") or "failed to load model options",
            code="agent_models_unavailable",
            details={"backend": backend},
            help_command=help_command,
        )
    return menu


def _session_route(payload: dict, agent_store) -> tuple[Any, str, dict]:
    """A Session's Agent, backend, and effective model/effort/speed, with where each value comes from."""
    from core.agent_session_context import session_model_settings

    agent_name = (payload.get("agent_name") or "").strip()
    agent = agent_store.get(agent_name) if agent_name else agent_store.get_default_agent()
    backend = (payload.get("agent_backend") or "").strip() or (agent.backend if agent else "")
    # Dispatch's own resolution: an explicitly pinned null is the Session's setting, not inheritance.
    model, effort, explicit = session_model_settings(
        payload,
        fallback_model=agent.model if agent else None,
        fallback_reasoning_effort=agent.reasoning_effort if agent else None,
    )
    current = {
        "model": model,
        "reasoning_effort": effort,
        "speed": "fast" if payload.get("speed") == "fast" else "standard",
        "from": {
            name: "session" if name in explicit or payload.get(name) else "agent"
            for name in ("model", "reasoning_effort")
        },
    }
    return agent, backend, current


def _route_applies_from(backend: str) -> str:
    """When a Session's model, effort, or speed change reaches a Turn that is already running.

    Vibey resolves its route again for every model request, so its running Turn takes the change at the next
    one. A native CLI is given its model when a Turn starts, so its running Turn keeps what it started with.
    """
    return "next_request" if is_builtin_backend(backend) else "next_turn"


def _session_turn_running(conn, session_id: str, payload: dict) -> bool:
    from sqlalchemy import select

    from storage.models import session_turns

    if str(payload.get("agent_status") or "") == "running":
        return True
    open_turn = conn.execute(
        select(session_turns.c.id)
        .where(session_turns.c.session_id == str(session_id))
        .where(session_turns.c.state != "terminal")
        .limit(1)
    ).first()
    return open_turn is not None


def _bot_session_refusal(conn, session_id: str, caller_env=None) -> Optional[TaskCliError]:
    """A Bot Session's model is its user's: only the user (no calling Agent Session) or that Bot itself changes it.

    This guards against one Agent changing another's Bot by mistake; it is not a security boundary.
    """
    from storage.agent_session_rows import is_bot_session

    if not is_bot_session(conn, session_id):
        return None
    caller_session_id = _default_session_id_from_caller(caller_context_from_env(caller_env))
    if not caller_session_id or caller_session_id == str(session_id):
        return None
    return TaskCliError(
        f"session '{session_id}' is a Bot's Session, and its model, effort, and speed are its user's choice",
        code="bot_model_is_users",
        hint=(
            "Only the user or that Bot itself changes them. Ask the user, or message the Bot with "
            "`vibe agent run --bot <bot> --message ...`."
        ),
        details={"session_id": session_id},
    )


def _with_removed_entries(menu: dict) -> list[dict]:
    """A menu's entries plus, for a Direct menu, the rows removed from it.

    Removing takes a model off menus, not off a Session or Agent already on it, so checks of a stored or
    requested choice still find it; listing commands show ``menu["models"]`` alone.
    """
    from vibe import api

    entries = list(menu.get("models") or [])
    if menu.get("mode") == "hub" or not menu.get("backend"):
        return entries
    try:
        return entries + api.removed_menu_entries(str(menu["backend"]))
    except Exception:
        return entries


def _menu_entry(menu: dict, model: Optional[str]) -> Optional[dict]:
    if not model:
        return None
    entry = next((entry for entry in menu.get("models") or [] if entry.get("value") == model), None)
    return entry or next((entry for entry in _with_removed_entries(menu) if entry.get("value") == model), None)


def _check_session_route(
    menu: dict,
    *,
    backend: str,
    current: dict,
    model: Optional[str],
    reasoning_effort: Optional[str],
    speed: Optional[str],
    menu_command: str,
    help_command: str,
) -> tuple[dict, list[str]]:
    """Check a requested model/effort/speed against a Session's menu; returns the writes and any notes.

    Mirrors the Web route picker: a model whose efforts no longer include the current one clears the effort
    (the Session then uses its Agent's default), and fast stays on across a model without a fast tier, which
    then runs at the standard tier. A Hub menu and Vibey's are authoritative; a Direct Claude Code or Codex
    catalog may lag a release, so a same-family value it does not list is a warning.
    """
    authoritative = bool(menu.get("authoritative"))
    notes: list[str] = []
    writes: dict = {}
    target_model = current.get("model")
    if model:
        expected_vendor = _NATIVE_BACKEND_VENDORS.get(backend)
        if expected_vendor:
            from vibe.models_dev_catalog import model_vendor

            vendor = model_vendor(model)
            if vendor and vendor != expected_vendor:
                backend_label = display_name_for_backend(backend)
                family = _VENDOR_FAMILY_LABELS[expected_vendor]
                raise TaskCliError(
                    f"a {backend_label} Session runs only {family} models, not '{model}'",
                    code="model_family_unsupported",
                    hint=(
                        f"To use '{model}', start a new Session on an Agent that runs it (a Vibey Agent runs every "
                        "family) with a brief of the work so far, or switch this Session's Agent in the Web UI."
                    ),
                    details={"backend": backend, "model": model},
                    help_command=help_command,
                )
        if _menu_entry(menu, model) is None:
            message = f"model '{model}' is not on this Session's {backend} menu"
            if authoritative:
                raise TaskCliError(
                    message,
                    code="session_model_unavailable",
                    hint=f"Run `{menu_command}` to list the models it can switch to.",
                    details={"backend": backend, "model": model},
                    help_command=help_command,
                )
            notes.append(f"{message}; it may be a typo or newer than the catalog")
        writes["model"] = model
        target_model = model
    entry = _menu_entry(menu, target_model)
    allowed = list(entry.get("reasoning_efforts") or []) if entry else None
    if reasoning_effort:
        if allowed is not None and reasoning_effort not in allowed and (allowed or authoritative):
            message = (
                f"reasoning effort '{reasoning_effort}' is not offered for model '{target_model}'"
                + (f"; it offers {', '.join(allowed)}" if allowed else "; it takes none")
            )
            if authoritative:
                raise TaskCliError(
                    message,
                    code="session_effort_unavailable",
                    hint=f"Run `{menu_command}` to list each model's efforts.",
                    details={"model": target_model, "reasoning_effort": reasoning_effort, "allowed": allowed},
                    help_command=help_command,
                )
            notes.append(message)
        writes["reasoning_effort"] = reasoning_effort
    elif model and current.get("reasoning_effort") and allowed is not None and current["reasoning_effort"] not in allowed:
        writes["reasoning_effort"] = None
        notes.append(
            f"reasoning effort '{current['reasoning_effort']}' is not offered for '{model}', so it was cleared and the "
            "Session uses its Agent's default; pass --reasoning-effort to choose one"
        )
    if speed == "fast":
        if not entry or not entry.get("fast"):
            offered = [item["value"] for item in menu.get("models") or [] if item.get("fast")]
            raise TaskCliError(
                f"model '{target_model}' has no fast tier on this Session",
                code="fast_unavailable",
                hint=(
                    f"Fast is offered on: {', '.join(offered)}."
                    if offered
                    else "Fast mode needs a Model Hub route to an OpenAI or Anthropic model that has a fast tier."
                ),
                details={"model": target_model, "fast_models": offered},
                help_command=help_command,
            )
        if entry.get("fast") == "unconfirmed":
            notes.append(f"the last fast response on '{target_model}' did not confirm it ran at the fast tier")
    elif speed is None and model and current.get("speed") == "fast" and not (entry and entry.get("fast")):
        notes.append(f"'{model}' has no fast tier, so the Session runs at the standard tier until fast is available")
    if speed:
        writes["speed"] = "fast" if speed == "fast" else None
    return writes, notes


def cmd_session_models(args):
    from core.services import sessions as sessions_service

    help_command = "vibe session models --help"
    session_id = None
    try:
        session_id = _resolve_caller_session_id(args, help_command=help_command)
        engine = _open_session_engine(read_only=True)
        with engine.connect() as conn:
            try:
                payload = sessions_service.get_active_session(conn, session_id)
            except LookupError as exc:
                raise _session_not_found(session_id) from exc
            turn_running = _session_turn_running(conn, session_id, payload)
            refusal = _bot_session_refusal(conn, session_id)
        _agent, backend, current = _session_route(payload, _agent_store(read_only=True))
        current["turn_running"] = turn_running
        menu = _route_menu(backend, hub_agent_reader=_remote_hub_agent_reader(), help_command=help_command)
        notes = [
            "Changes apply from the running Turn's next model request; there is no need to wait for it or stop it."
            if _route_applies_from(backend) == "next_request"
            else "Changes apply from the next Turn; a running Turn keeps its model, effort, and speed."
        ]
        expected_vendor = _NATIVE_BACKEND_VENDORS.get(backend)
        if expected_vendor:
            notes.append(
                f"A {display_name_for_backend(backend)} Session runs only {_VENDOR_FAMILY_LABELS[expected_vendor]} "
                "models; another family needs a new Session."
            )
        if not menu.get("authoritative"):
            notes.append("This catalog may lag a release; a same-family model it does not list is accepted with a warning.")
        result = page_sequence(menu.get("models") or [], _page_request_from_args(args, help_command=help_command))
        command = ["vibe", "session", "models"]
        _add_optional_arg(command, "--session-id", getattr(args, "session_id", None))
        _print_cli_payload(
            "session_models",
            session_id=session_id,
            agent=payload.get("agent_name") or (_agent.name if _agent else None),
            backend=backend,
            current=current,
            changeable=refusal is None,
            **({"reason": refusal.code, "hint": refusal.hint} if refusal else {}),
            models=list(result.items),
            source=menu.get("source"),
            live=bool(menu.get("live")),
            notes=notes,
            **_paginated_fields(result, command=command),
        )
        return 0
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def cmd_session_update(args):
    return _control_command("session.update", args)


def _session_update(args, invocation: _ServiceInvocation):
    from core.services import sessions as sessions_service
    from storage.agent_session_rows import reserve_write_lock
    from storage.workbench_sessions_service import DELIBERATE_TITLE_SOURCES

    session_id = None
    try:
        if_untitled = bool(getattr(args, "if_untitled", False))
        model = (getattr(args, "model", None) or "").strip() or None
        reasoning_effort = (getattr(args, "reasoning_effort", None) or "").strip() or None
        speed = getattr(args, "speed", None) or None
        route_requested = bool(model or reasoning_effort or speed)
        if if_untitled and (
            getattr(args, "title", None) is None
            or getattr(args, "visibility", None) is not None
            or getattr(args, "scope_id", None) is not None
            or route_requested
        ):
            raise TaskCliError(
                "--if-untitled applies only to --title",
                code="invalid_arguments",
                hint="Pass --title with --if-untitled, and change other fields in a separate call.",
                help_command="vibe session update --help",
            )
        updates = {}
        if getattr(args, "title", None) is not None:
            updates["title"] = args.title
            updates["title_source"] = "agent"
        if getattr(args, "visibility", None) is not None:
            updates["visibility"] = args.visibility
        raw_scope_id = getattr(args, "scope_id", None)
        if raw_scope_id is not None:
            cleaned_scope_id = str(raw_scope_id).strip()
            updates["scope_id"] = (
                None
                if cleaned_scope_id.lower() == "none"
                else _validate_existing_scope_id(
                    cleaned_scope_id,
                    help_command="vibe session update --help",
                ).session_scope
            )
        if not updates and not route_requested:
            raise TaskCliError(
                "no update field supplied",
                code="missing_session_update",
                hint="Pass --title, --visible, --hidden, --scope-id, --model, --reasoning-effort, or --speed.",
                help_command="vibe session update --help",
            )
        session_id = _resolve_caller_session_id(
            args,
            help_command="vibe session update --help",
            caller_env=invocation.caller_env,
        )
        route_menu = None
        route_backend = ""
        if route_requested:
            if speed not in (None, *SESSION_SPEED_CHOICES):
                raise TaskCliError(
                    f"invalid --speed '{speed}'",
                    code="invalid_arguments",
                    hint="Pass --speed fast or --speed standard.",
                    help_command="vibe session update --help",
                )
            # The menu is read before the write transaction, which must stay short;
            # the write below checks the request again against the row it updates.
            with invocation.stores.session_engine.connect() as conn:
                route_session = sessions_service.get_active_session(conn, session_id)
                refusal = _bot_session_refusal(conn, session_id, invocation.caller_env)
                if refusal is not None:
                    raise refusal
                _agent, route_backend, _current = _session_route(route_session, invocation.stores.agent_store)
            route_menu = _route_menu(
                route_backend,
                hub_agent_reader=invocation.stores.hub_agent_reader,
                help_command="vibe session update --help",
            )
        with invocation.stores.session_engine.begin() as conn:
            # Hold the write lock from before the read, so a rename committed by the
            # Web UI cannot land between the --if-untitled check and this write.
            reserve_write_lock(conn)
            # Validate first so an archived/missing id is a clean not-found rather
            # than silently writing a title onto a soft-deleted row.
            previous_session = sessions_service.get_active_session(conn, session_id)
            title_source = (previous_session.get("metadata") or {}).get("title_source")
            updated = not (if_untitled and title_source in DELIBERATE_TITLE_SOURCES)
            route_fields: dict = {}
            if route_menu is not None:
                _agent, backend, current = _session_route(previous_session, invocation.stores.agent_store)
                if backend != route_backend:
                    raise TaskCliError(
                        f"session '{session_id}' moved to another backend while this update was checked",
                        code="session_route_changed",
                        hint="Run `vibe session models` again and retry.",
                        help_command="vibe session update --help",
                    )
                writes, notes = _check_session_route(
                    route_menu,
                    backend=backend,
                    current=current,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    speed=speed,
                    menu_command=f"vibe session models --session-id {session_id}",
                    help_command="vibe session update --help",
                )
                updates.update(writes)
                route_fields = {
                    "applies_from": _route_applies_from(backend),
                    "turn_running": _session_turn_running(conn, session_id, previous_session),
                }
                if notes:
                    route_fields["notes"] = notes
            payload = (
                sessions_service.update_session(conn, session_id, **updates)
                if updated
                else previous_session
            )
    except LookupError as exc:
        raise _session_not_found(session_id) from exc
    response = _cli_payload(
        "agent_session",
        updated=updated,
        session=_session_row(payload, brief=False),
        **route_fields,
    )
    if not updated:
        return response

    async def notify_live_ui() -> dict:
        # The DB write is committed above; ping a running UI so the rename shows
        # live (best-effort, bounded, off the executor; never affects the result).
        await asyncio.to_thread(
            _post_session_activity_to_live_ui,
            session_id,
            previous_scope_id=previous_session.get("scope_id"),
            previous_visibility=previous_session.get("visibility"),
        )
        return response

    return notify_live_ui


# ----- vault: secret management (design: docs/plans/vaults.md) -----
# The agent-facing CLI is value-free: it can find, request, approve/wait, and
# deliver existing vault material, but it never accepts plaintext secrets for create.


def _open_vault_engine(*, read_only: bool = False):
    from storage.db import create_sqlite_engine

    _ensure_cli_sqlite_state()
    return create_sqlite_engine(paths.get_sqlite_state_path(), read_only=read_only)


def _vault_caller_metadata() -> dict[str, str]:
    context = caller_context_from_env()
    return context.to_metadata() if context is not None else {}


def _vault_cli_session_id(args, *, caller_env=None) -> str | None:
    session_id = (getattr(args, "session_id", None) or "").strip()
    if session_id:
        return session_id
    context = caller_context_from_env(caller_env)
    return _default_session_id_from_caller(context)


def _vault_cli_requester(args) -> dict:
    requester = {"source": "agent-cli", "pid": os.getpid()}
    requester.update(_vault_caller_metadata())
    session_id = _vault_cli_session_id(args)
    if session_id:
        requester["session_id"] = session_id
    skill = (getattr(args, "skill", None) or "").strip()
    if skill:
        requester["skill"] = skill
    if _vault_callback_disabled(args):
        # Opt out of auto-resume: the daemon sweep marks this request's callback "skipped".
        requester["callback_disabled"] = True
    return requester


def _vault_callback_disabled(args) -> bool:
    """Whether this request opts out of the auto-resume callback at creation time.

    Only explicit ``--no-callback``. ``--wait`` must NOT pre-disable it: a finite wait can time
    out with the request still pending, and the agent must then still be auto-resumed when it
    later resolves. The redundant callback for a wait that DOES observe fulfillment is suppressed
    at that point instead (see ``cmd_vault_request``).
    """
    return bool(getattr(args, "no_callback", False))


def _vault_cli_delivery(args, **fields) -> dict:
    delivery = {key: value for key, value in fields.items() if value is not None}
    session_id = _vault_cli_session_id(args)
    if session_id:
        delivery["session_id"] = session_id
    skill = (getattr(args, "skill", None) or "").strip()
    if skill:
        delivery["skill"] = skill
    command = getattr(args, "operation_command", None)
    if command is None:
        command = getattr(args, "command", None)
        if command == "vault":
            command = None
    if command:
        delivery["command"] = command
    egress = getattr(args, "egress", None)
    if egress:
        delivery["egress"] = egress
    return delivery


def _vault_cli_signing_context(args, *, digest: str | None, message_hex: str | None, help_command: str) -> dict | None:
    from vibe import api
    from storage import vault_bitcoin, vault_signing_input

    raw = getattr(args, "signing_context_json", None)
    path = getattr(args, "signing_context_file", None)
    if raw is None and path is None:
        return None
    if raw is not None and path is not None:
        # The normal argparse path refuses this even for an empty literal,
        # before this function or any storage/file access can run.
        raise TaskCliError("signing-context input flags are mutually exclusive", code="invalid_signing_context", help_command=help_command)
    try:
        context = vault_signing_input.read_context_file(path) if path is not None else vault_signing_input.decode_context_json(raw)
    except vault_signing_input.SigningInputError as exc:
        raise TaskCliError(str(exc), code="invalid_signing_context", help_command=help_command) from exc
    try:
        return api._verifiable_signing_context_from_payload(
            {"signing_context": context}, digest=digest, message_hex=message_hex, required=True,
        )
    except api.VaultApiError as exc:
        code = "invalid_signing_context" if path is not None or vault_bitcoin.needs_ecdsa_preflight(context) else exc.code
        # Downstream diagnostics may include caller-defined fields/JSON paths.
        message = "signing context file failed validation" if path is not None else str(exc)
        raise TaskCliError(message, code=code, help_command=help_command) from exc


def _publish_cli_vaults_updated(
    *,
    scope: str,
    request: dict | None = None,
    grant: dict | None = None,
    secret_name: str | None = None,
    notify_request: bool = True,
) -> None:
    """Best-effort bridge for CLI/agent vault writes into browser SSE."""

    if request is None and grant is None and not secret_name:
        return
    if scope == "request" and isinstance(request, dict) and notify_request:
        _publish_cli_vault_request_notification(request)
    try:
        from core.inbox_events import VAULTS_UPDATED_EVENT, vaults_updated_payload
        from vibe import internal_client

        internal_client.publish_event_sync(
            VAULTS_UPDATED_EVENT,
            vaults_updated_payload(
                scope=scope,
                request_id=str(request.get("id") or "") if request else None,
                request_status=str(request.get("status") or "") if request else None,
                grant_id=str(grant.get("id") or "") if grant else None,
                grant_status=str(grant.get("status") or "") if grant else None,
                secret_name=secret_name or (str(request.get("secret_name") or "") if request else None),
            ),
            timeout=1.5,
        )
    except Exception:
        logger.debug("failed to publish CLI vault update event", exc_info=True)


def _publish_cli_vault_request_notification(request: dict) -> None:
    """Best-effort bridge for CLI-created Vault requests into IM notification delivery."""

    try:
        from vibe import internal_client

        internal_client.notify_vault_request_created_sync(request, timeout=2.0)
    except Exception:
        logger.debug("failed to publish CLI vault request notification", exc_info=True)


def _is_env_name(name: str) -> bool:
    """ASCII shell/env identifier: a letter or underscore, then letters/digits/underscores."""
    if not name or not name[0].isascii() or not (name[0].isalpha() or name[0] == "_"):
        return False
    return all(c.isascii() and (c.isalnum() or c == "_") for c in name)


def _parse_env_specs_parts(
    specs,
    *,
    help_command: str = "vibe vault run --help",
) -> tuple[dict[str, str], list[str]]:
    """Map ENV var name -> vault secret name from ``--env`` specs.

    Accepts ``NAME`` (inject as the same name), ``LOCAL=NAME`` (rename), and
    comma-separated ``A,B`` within one flag.
    """
    from storage import vault_service

    mapping: dict[str, str] = {}
    env_by_record: dict[str, str] = {}
    normalized: list[str] = []
    for spec in specs or []:
        for part in str(spec).split(","):
            part = part.strip()
            if not part:
                continue
            if "=" in part:
                local, _, vault_name = part.partition("=")
                local, vault_name = local.strip(), vault_name.strip()
            else:
                local = vault_name = part
                if "." in vault_name:
                    base, _, field = vault_name.partition(".")
                    local = f"{base}_{field.upper()}"
            if not local or not vault_name:
                raise TaskCliError(f"invalid --env spec: {part!r}", code="invalid_env_spec", help_command=help_command)
            if "." in vault_name:
                vault_service.validate_field_name(vault_name.partition(".")[2])
            # The local (LHS) becomes an env var name / is interpolated into `export`
            # lines for eval — reject anything that isn't a plain identifier so it can't
            # break the shell or smuggle in extra commands.
            if not _is_env_name(local):
                raise TaskCliError(f"invalid env var name: {local!r} (use [A-Za-z_][A-Za-z0-9_]*)", code="invalid_env_name", help_command=help_command)
            existing = mapping.get(local)
            if existing is not None and existing != vault_name:
                raise TaskCliError(
                    f"env var {local!r} maps to both {existing!r} and {vault_name!r}",
                    code="conflicting_env_alias",
                    help_command=help_command,
                )
            existing_env = env_by_record.get(vault_name)
            if existing_env is not None and existing_env != local:
                raise TaskCliError(
                    f"secret '{vault_name}' was selected as both {existing_env!r} and {local!r}",
                    code="conflicting_env_alias",
                    hint="Use one --env alias for each selected secret.",
                    help_command=help_command,
                )
            if existing == vault_name:
                continue
            mapping[local] = vault_name
            env_by_record[vault_name] = local
            normalized.append(vault_name if local == vault_name else f"{local}={vault_name}")
    return mapping, normalized


def _parse_env_specs(specs) -> dict:
    return _parse_env_specs_parts(specs)[0]


def _record_secret_name(record: str) -> str:
    return str(record).split(".", 1)[0]


def _arg_list(args, name: str) -> list[str]:
    value = getattr(args, name, None)
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def _add_vault_run_selection(
    selections: dict[str, str],
    *,
    vault_name: str,
    env_name: str,
    help_command: str = "vibe vault run --help",
) -> None:
    if not vault_name or not env_name:
        raise TaskCliError("vault run selector produced an empty secret or env name", code="invalid_selector")
    existing_secret = selections.get(env_name)
    if existing_secret is not None:
        if existing_secret != vault_name:
            raise TaskCliError(
                f"env var {env_name!r} is selected for both {existing_secret!r} and {vault_name!r}",
                code="conflicting_env_alias",
                help_command=help_command,
            )
        return
    existing_env = next((selected_env for selected_env, selected_secret in selections.items() if selected_secret == vault_name), None)
    if existing_env is not None and existing_env != env_name:
        raise TaskCliError(
            f"secret '{vault_name}' was selected as both {existing_env!r} and {env_name!r}",
            code="conflicting_env_alias",
            hint="Use one --env alias for each selected secret.",
            help_command=help_command,
        )
    selections[env_name] = vault_name


def _resolve_vault_run_selectors(
    engine,
    args,
    *,
    help_command: str = "vibe vault run --help",
    delivery_mode: str = "run",
) -> tuple[dict[str, str], dict]:
    """Expand --env/--tag/--skill to a canonical env-name -> record plan."""

    from storage import vault_service

    env_specs = list(getattr(args, "env", None) or [])
    normalized_env_specs: list[str] = []
    for spec in env_specs:
        for part in str(spec).split(","):
            # Conflicts belong to the canonical record plan: NAME and NAME.default
            # may name the same record under the same alias.
            _, normalized = _parse_env_specs_parts([part], help_command=help_command)
            normalized_env_specs.extend(normalized)
    tag_specs = _arg_list(args, "tag")
    skill_specs = _arg_list(args, "skill")
    selector_requested = bool(normalized_env_specs or tag_specs or skill_specs)
    selections: dict[str, str] = {}
    selector = {
        "env": normalized_env_specs,
        "tags": tag_specs,
        "skills": skill_specs,
    }
    try:
        with engine.connect() as conn:
            expanded = vault_service.expand_value_delivery_selector(
                conn,
                source_selector=selector,
                delivery_mode=delivery_mode,
            )
    except vault_service.InvalidRequestError as exc:
        message = str(exc)
        code = "conflicting_env_alias" if "conflict" in message or "maps to multiple" in message else "invalid_selector"
        raise TaskCliError(message, code=code, help_command=help_command) from exc

    for item in expanded.get("secrets") or []:
        _add_vault_run_selection(
            selections,
            vault_name=str(item.get("record") or ""),
            env_name=str(item.get("env") or ""),
            help_command=help_command,
        )
    source_selector = dict(expanded.get("source_selector") or {})

    if not selections and selector_requested:
        raise TaskCliError(
            "vault run selector matched no value-deliverable secrets",
            code="no_matching_secrets",
            hint="Check the --env, --tag, or --skill selector, or ask the user to store/link the secret first.",
            help_command=help_command,
        )
    if not selections:
        raise TaskCliError(
            "at least one --env NAME, --tag TAG, or --skill SKILL is required",
            code="missing_selector",
            help_command=help_command,
        )
    return selections, source_selector


def _source_selector_tags(source_selector: dict | None) -> list[str]:
    if not isinstance(source_selector, dict):
        return []
    tags = source_selector.get("tags")
    if not isinstance(tags, list):
        return []
    return [str(tag) for tag in tags if isinstance(tag, str) and tag]


def _needs_protected_selector_set(protected_names: list[str], source_selector: dict | None) -> bool:
    return bool(protected_names) and (len(protected_names) > 1 or bool(_source_selector_tags(source_selector)))


def _always_ask_names(metas: dict[str, dict], names: list[str]) -> list[str]:
    selected: list[str] = []
    for name in names:
        policy = metas.get(name, {}).get("policy")
        if isinstance(policy, dict) and policy.get("always_ask"):
            selected.append(name)
    return selected


def _vault_query_arg(args, *, help_command: str) -> str | None:
    query = (getattr(args, "query", None) or "").strip()
    query_flag = (getattr(args, "query_filter", None) or "").strip()
    if query and query_flag:
        raise TaskCliError("use positional query or --q, not both", code="invalid_query", help_command=help_command)
    return query or query_flag or None


def _vault_tag_filters(args) -> list[str]:
    return _split_vault_metadata_values(getattr(args, "tag", None))


def _vault_raw_tag_args(args) -> list[str]:
    raw = getattr(args, "tag", None)
    if isinstance(raw, str):
        return [raw]
    return [str(item) for item in raw or []]


def _vault_page_payload(
    *,
    items: list[dict],
    args,
    help_command: str,
    command: list[str],
) -> tuple[list[dict], dict]:
    page_request = _page_request_from_args(args, help_command=help_command)
    result = page_sequence(items, page_request)
    return result.items, _paginated_fields(result, command=command)["pagination"]


_PROTECTED_BITCOIN_FORMS = (
    ("p2tr", "Taproot key-path"),
    ("p2pkh", "Legacy (with the parent transaction)"),
    ("p2wpkh", "Native SegWit (with the BIP143 amount)"),
)


def _protected_bitcoin_signing_warning(secret: dict) -> str:
    """Name only the input forms the projected, pin-derived ``bitcoin_address_types`` list."""

    if secret.get("signer_kind") == "hd-seed":
        listed = {kind for account in secret.get("accounts") or [] for kind in account.get("bitcoin_address_types") or []}
    else:
        listed = set(secret.get("bitcoin_address_types") or [])
    forms = [label for kind, label in _PROTECTED_BITCOIN_FORMS if kind in listed]
    if not forms:
        return "No bitcoin_address_types are listed for this protected key; do not request Bitcoin signatures."
    return (
        f"Protected Bitcoin signing covers only the listed bitcoin_address_types: {', '.join(forms)}, "
        "each with its typed, bounded signing context. Every request needs fresh browser approval; "
        "the network is a requester-selected label, and signing does not broadcast."
    )


def _vault_secret_row(secret: dict) -> dict:
    """One ``vibe vault list`` / ``find`` row: what an Agent picks a secret by, never its value.

    Only a static secret has fields to reference, and ``NAME`` alone selects the
    default one, so ``default_field`` is named only when there are several. A
    A keypair exposes ``agent_signable: true`` when ``vibe vault sign`` can use it;
    this is independent of ``always_ask``, which reports whether each signature
    needs user approval. Both fields are read from the current public projection.
    """

    from vibe import api

    secret = api.vault_public_capabilities(secret)
    default_field = secret.get("default_field") or "value"
    fields = (secret.get("fields") or [default_field]) if secret.get("kind") != "keypair" else []
    return _present_fields(
        {
            "name": secret["name"],
            "kind": secret.get("kind"),
            "protection": secret.get("protection"),
            "temporary": secret.get("temporary"),
            "expires_at": secret.get("expires_at"),
            "fields": fields,
            "default_field": default_field if len(fields) > 1 else None,
            "fields_state": "corrupt" if secret.get("fields_state") == "corrupt" else None,
            "generated": secret.get("generated") or None,
            "tags": secret.get("tags"),
            "description": secret.get("description"),
            "policy": secret.get("policy"),
            "signer_kind": secret.get("signer_kind") if secret.get("signer_kind") == "hd-seed" else None,
            "accounts": [
                {key: account[key] for key in ("account", "name", "eth", "btc_taproot", "btc_legacy", "btc_segwit", "solana",
                                               "always_ask", "paths", "bitcoin_paths", "bitcoin_address_types") if key in account}
                for account in secret.get("accounts", [])
            ] if secret.get("signer_kind") == "hd-seed" else None,
            "signing_curve": secret.get("signing_curve"),
            "signing_addresses": secret.get("signing_addresses"),
            "bitcoin_address_types": secret.get("bitcoin_address_types"),
            "bitcoin_profile": secret.get("bitcoin_profile"),
            "solana_signing_note": (
                "HD Solana: use --chain solana --account N --message-hex <exact serialized message bytes>. If signing needs approval, build transactions with a durable nonce for delayed submission."
                if secret.get("signer_kind") == "hd-seed"
                else None
                if secret.get("signing_curve") != "ed25519"
                else "Sign with --scheme ed25519 --message-hex <exact non-empty serialized message, lowercase hex> and --signing-context-json '{\"kind\":\"solana-transaction-v1\",\"messageHex\":\"<the same hex>\"}'; --digest is refused. Needs browser approval and a compatible Vault sandbox. For delayed submission, build with a durable nonce before requesting approval."
                if secret.get("protection") == "protected"
                else "Sign with --scheme ed25519 --message-hex <exact serialized message bytes>; --digest is refused. If signing needs approval, build transactions with a durable nonce for delayed submission."
            ),
            "bitcoin_signing_warning": (
                None
                if secret.get("signing_curve") == "ed25519"
                else _protected_bitcoin_signing_warning(secret)
                if secret.get("kind") == "keypair" and secret.get("protection") == "protected"
                else "Taproot requires schnorr-secp256k1-bip341-keypath and a supporting avault build; raw BIP340 cannot spend these Taproot addresses."
                if secret.get("kind") == "keypair" and (secret.get("signing_addresses") or {}).get("btc_taproot")
                else None
            ),
            "always_ask": ((secret.get("policy") or {}).get("always_ask")
                           if "always_ask" in (secret.get("policy") or {}) else None),
            "agent_signable": bool(secret.get("per_use_sign")) or None,
        }
    )


def cmd_vault_list(args):
    from storage import vault_service

    help_command = "vibe vault list --help"
    try:
        engine = _open_vault_engine(read_only=True)
        tags = _vault_tag_filters(args)
        query = _vault_query_arg(args, help_command=help_command)
        with engine.connect() as conn:
            secrets = vault_service.list_secrets(
                conn,
                tags=tags,
                query=query,
                kind=getattr(args, "kind", None),
                protection=getattr(args, "protection", None),
            )
        command = ["vibe", "vault", "list"]
        for tag in _vault_raw_tag_args(args):
            _add_optional_arg(command, "--tag", tag)
        _add_optional_arg(command, "--q", query)
        _add_optional_arg(command, "--kind", getattr(args, "kind", None))
        _add_optional_arg(command, "--protection", getattr(args, "protection", None))
        page_items, page_payload = _vault_page_payload(
            items=[_vault_secret_row(secret) for secret in secrets],
            args=args,
            help_command=help_command,
            command=command,
        )
        payload = {
            "secrets": page_items,
            "pagination": page_payload,
        }
        if not page_items:
            payload["message"] = "No Vault secrets matched. Try `vibe vault find --q <keyword>` or ask the user to add one with `vibe vault request NAME --reason ...`."
        _print_cli_payload("vault_secrets", **payload)
        return 0
    except TaskCliError as exc:
        _print_task_error(exc)
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def cmd_vault_find(args):
    from storage import vault_service

    help_command = "vibe vault find --help"
    try:
        engine = _open_vault_engine(read_only=True)
        tags = _vault_tag_filters(args)
        query = _vault_query_arg(args, help_command=help_command)
        with engine.connect() as conn:
            secrets = vault_service.list_secrets(
                conn,
                tags=tags,
                query=query,
                kind=getattr(args, "kind", None),
                protection=getattr(args, "protection", None),
            )
        command = ["vibe", "vault", "find"]
        if getattr(args, "query", None):
            command.append(getattr(args, "query"))
        _add_optional_arg(command, "--q", getattr(args, "query_filter", None))
        for tag in _vault_raw_tag_args(args):
            _add_optional_arg(command, "--tag", tag)
        _add_optional_arg(command, "--kind", getattr(args, "kind", None))
        _add_optional_arg(command, "--protection", getattr(args, "protection", None))
        page_items, page_payload = _vault_page_payload(
            items=[_vault_secret_row(secret) for secret in secrets],
            args=args,
            help_command=help_command,
            command=command,
        )
        payload = {
            "secrets": page_items,
            "pagination": page_payload,
        }
        if not page_items:
            payload["message"] = "No Vault secrets matched. Try a broader keyword, inspect `vibe vault tags`, or request a missing static secret with `vibe vault request NAME --reason ...`."
        _print_cli_payload("vault_find", **payload)
        return 0
    except TaskCliError as exc:
        _print_task_error(exc)
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def cmd_vault_tags(args):
    from storage import vault_service

    help_command = "vibe vault tags --help"
    try:
        engine = _open_vault_engine(read_only=True)
        query = _vault_query_arg(args, help_command=help_command)
        with engine.connect() as conn:
            tags = vault_service.list_secret_tags(conn, query=query, tag_type=getattr(args, "type", None))
        command = ["vibe", "vault", "tags"]
        if getattr(args, "query", None):
            command.append(getattr(args, "query"))
        _add_optional_arg(command, "--q", getattr(args, "query_filter", None))
        _add_optional_arg(command, "--type", getattr(args, "type", None))
        page_items, page_payload = _vault_page_payload(
            # A skill tag says it is one by its ``skill:`` prefix.
            items=[{"tag": tag["tag"], "secret_count": tag["secret_count"]} for tag in tags],
            args=args,
            help_command=help_command,
            command=command,
        )
        payload = {
            "tags": page_items,
            "pagination": page_payload,
        }
        if not page_items:
            payload["message"] = "No Vault tags matched. Add tags with `vibe vault edit NAME --tag <tag>` or request a new secret with tags in --spec-json."
        _print_cli_payload("vault_tags", **payload)
        return 0
    except TaskCliError as exc:
        _print_task_error(exc)
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def cmd_vault_remove(args):
    from sqlalchemy import select
    from storage import vault_service
    from storage.models import agent_sessions

    help_command = "vibe vault remove --help"
    try:
        if "." in str(getattr(args, "name", "")):
            raise TaskCliError(
                "vibe vault remove deletes whole secrets; remove single fields in the Vaults page.",
                code="vault_field_delete_forbidden",
                help_command=help_command,
            )
        engine = _open_vault_engine()
        requester = _vault_cli_requester(args)
        with engine.begin() as conn:
            request, created = vault_service.create_delete_request(
                conn,
                args.name,
                reason=getattr(args, "reason", None),
                requester=requester,
                user_context=caller_resource_user_context(caller_context_from_env()),
                return_created=True,
            )
            stored_requester = request.get("requester") or {}
            session_id = requester.get("session_id")
            stored_callback_enabled = not bool(stored_requester.get("callback_disabled"))
            callback_target_matches = bool(session_id and stored_requester.get("session_id") == session_id)
            active_session = bool(
                session_id
                and conn.execute(
                    select(agent_sessions.c.id).where(
                        agent_sessions.c.id == session_id, agent_sessions.c.status == "active",
                    )
                ).first() is not None
            )
            callback_enabled = stored_callback_enabled and callback_target_matches and active_session
            if created:
                callback_enabled = (
                    not _vault_callback_disabled(args)
                    and stored_callback_enabled
                    and callback_target_matches
                    and active_session
                )
        _publish_cli_vaults_updated(scope="request", request=request, notify_request=created)
        followup = (
            "Avibe resumes this Session after the decision; do not rerun rm."
            if callback_enabled else
            f"Check the decision with: vibe vault await {request['id']}; do not rerun rm."
        )
        _print_cli_payload(
            "vault_delete_request", request_id=request["id"], request=request,
            message=f"Waiting for the user to approve deleting {args.name} in Avibe. {followup}",
        )
        return 0
    except vault_service.SecretNotFoundError:
        _print_task_error(TaskCliError(f"secret '{args.name}' not found", code="secret_not_found", help_command=help_command))
        return 1
    except vault_service.VaultSecretAccessError as exc:
        _print_task_error(TaskCliError(str(exc), code="vault_access_forbidden", help_command=help_command))
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def _split_vault_metadata_values(values: list[str] | str | None) -> list[str]:
    out: list[str] = []
    iterable = [values] if isinstance(values, str) else values or []
    for raw in iterable:
        for item in str(raw).split(","):
            item = item.strip()
            if item:
                out.append(item)
    return out


_VAULT_EDIT_ALLOWED_FIELDS = {"description", "tags", "policy"}
_VAULT_EDIT_SECRET_FIELDS = {
    "value",
    "sealed",
    "envelope",
    "blind_box",
    "ciphertext",
    "nonce",
    "wrap_meta",
    "private_key",
    "secret",
}


def _reject_vault_edit_secret_fields(value: object, *, path: str = "metadata") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key) in _VAULT_EDIT_SECRET_FIELDS:
                raise TaskCliError(f"{path}.{key} is not allowed in vault metadata", code="secret_material_rejected")
            _reject_vault_edit_secret_fields(item, path=f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_vault_edit_secret_fields(item, path=f"{path}[{index}]")


def _vault_edit_payload_from_args(args, *, current: dict, help_command: str) -> dict:
    metadata_json = getattr(args, "metadata_json", None)
    flag_fields = [
        getattr(args, "description", None) is not None,
        bool(getattr(args, "clear_description", False)),
        bool(getattr(args, "tag", None)),
        bool(getattr(args, "skill", None)),
        bool(getattr(args, "clear_tags", False)),
        bool(getattr(args, "allow_host", None)),
        bool(getattr(args, "clear_allowed_hosts", False)),
        getattr(args, "fetch_auth", None) is not None,
        bool(getattr(args, "clear_fetch_auth", False)),
        getattr(args, "auth_name", None) is not None,
    ]
    if metadata_json and any(flag_fields):
        raise TaskCliError("use --metadata-json or field flags, not both", code="invalid_metadata", help_command=help_command)
    if metadata_json:
        try:
            payload = json.loads(str(metadata_json))
        except ValueError as exc:
            raise TaskCliError(f"invalid metadata JSON: {exc}", code="invalid_metadata", help_command=help_command) from exc
        if not isinstance(payload, dict):
            raise TaskCliError("metadata JSON must be an object", code="invalid_metadata", help_command=help_command)
        try:
            _reject_vault_edit_secret_fields(payload)
        except TaskCliError as exc:
            exc.help_command = help_command
            raise
        extra_fields = set(payload) - _VAULT_EDIT_ALLOWED_FIELDS
        if extra_fields:
            raise TaskCliError(
                f"unsupported vault metadata fields: {', '.join(sorted(extra_fields))}",
                code="invalid_metadata",
                help_command=help_command,
            )
        return payload

    payload: dict[str, object] = {}
    if getattr(args, "description", None) is not None and getattr(args, "clear_description", False):
        raise TaskCliError("use --description or --clear-description, not both", code="invalid_metadata", help_command=help_command)
    if getattr(args, "description", None) is not None:
        payload["description"] = str(args.description)
    elif getattr(args, "clear_description", False):
        payload["description"] = None

    if getattr(args, "clear_tags", False) and (getattr(args, "tag", None) or getattr(args, "skill", None)):
        raise TaskCliError("use --clear-tags or --tag/--skill, not both", code="invalid_metadata", help_command=help_command)
    if getattr(args, "clear_tags", False):
        payload["tags"] = []
    elif getattr(args, "tag", None) or getattr(args, "skill", None):
        current_tags = [str(tag) for tag in current.get("tags") or [] if isinstance(tag, str) and tag]
        current_plain_tags = [tag for tag in current_tags if not tag.startswith("skill:")]
        current_skill_tags = [tag for tag in current_tags if tag.startswith("skill:")]
        tags = _split_vault_metadata_values(getattr(args, "tag", None)) if getattr(args, "tag", None) else current_plain_tags
        skill_tags = (
            [
                skill if skill.startswith("skill:") else f"skill:{skill}"
                for skill in _split_vault_metadata_values(getattr(args, "skill", None))
            ]
            if getattr(args, "skill", None)
            else current_skill_tags
        )
        tags.extend(skill_tags)
        payload["tags"] = tags

    policy_requested = any(
        [
            getattr(args, "allow_host", None),
            getattr(args, "clear_allowed_hosts", False),
            getattr(args, "fetch_auth", None) is not None,
            getattr(args, "clear_fetch_auth", False),
            getattr(args, "auth_name", None) is not None,
        ]
    )
    if policy_requested:
        if getattr(args, "clear_allowed_hosts", False) and getattr(args, "allow_host", None):
            raise TaskCliError("use --clear-allowed-hosts or --allow-host, not both", code="invalid_metadata", help_command=help_command)
        if getattr(args, "clear_fetch_auth", False) and getattr(args, "fetch_auth", None) is not None:
            raise TaskCliError("use --clear-fetch-auth or --fetch-auth, not both", code="invalid_metadata", help_command=help_command)
        if getattr(args, "auth_name", None) is not None and getattr(args, "fetch_auth", None) not in {"header", "query"}:
            raise TaskCliError("--auth-name requires --fetch-auth header or --fetch-auth query", code="invalid_metadata", help_command=help_command)
        current_policy = current.get("policy") if isinstance(current.get("policy"), dict) else {}
        policy: dict[str, object] = {}
        if getattr(args, "clear_allowed_hosts", False):
            policy["allowed_hosts"] = []
        elif getattr(args, "allow_host", None):
            policy["allowed_hosts"] = _split_vault_metadata_values(getattr(args, "allow_host", None))
        elif current_policy.get("allowed_hosts") is not None:
            policy["allowed_hosts"] = current_policy.get("allowed_hosts")

        if not getattr(args, "clear_fetch_auth", False):
            auth_type = getattr(args, "fetch_auth", None)
            if auth_type is None:
                current_auth = current_policy.get("auth") if isinstance(current_policy.get("auth"), dict) else None
                if current_auth:
                    policy["auth"] = current_auth
            elif auth_type == "bearer":
                policy["auth"] = {"type": "bearer"}
            else:
                policy["auth"] = {"type": auth_type, "name": str(getattr(args, "auth_name", "") or "").strip()}
        payload["policy"] = policy

    if not payload:
        raise TaskCliError("no metadata fields were provided", code="missing_metadata", help_command=help_command)
    return payload


def cmd_vault_generate(args):
    """Thin value-free client: generation and storage belong to the service."""
    recipe = {"type": args.type}
    for key in ("length", "bytes", "no_lookalikes"):
        value = getattr(args, key, None)
        if value is not None:
            recipe[key] = value
    for key in ("digits", "symbols"):
        value = getattr(args, f"no_{key}", None)
        if value is not None:
            recipe[key] = not value
    arguments = {key: getattr(args, key, None) for key in (
        "name", "field", "protection", "description", "tag", "skill", "allow_host", "fetch_auth", "auth_name",
    )}
    arguments["recipe"] = recipe
    response = _vault_control_request("vault.generate", arguments, timeout=65.0)
    payload = response["payload"]
    if not payload.get("ok"):
        payload.setdefault("help_command", "vibe vault generate --help")
    stream = sys.stdout if payload.get("ok") else sys.stderr
    print(_json_text(payload, stream=stream), file=stream)
    return response["exit_code"]


def cmd_vault_edit(args):
    from storage import vault_service
    from vibe import api

    help_command = "vibe vault edit --help"
    try:
        engine = _open_vault_engine()
        release_scopes: list[dict[str, str]] = []
        with engine.begin() as conn:
            current = vault_service.get_secret_meta(conn, args.name)
            payload = _vault_edit_payload_from_args(args, current=current, help_command=help_command)
            secret = vault_service.update_secret_metadata(
                conn,
                args.name,
                release_scopes=release_scopes,
                **{key: payload[key] for key in ("description", "tags", "policy") if key in payload},
            )
        api.release_vault_agent_scopes(release_scopes, reason="vault_edit")
        _publish_cli_vaults_updated(scope="secret", secret_name=secret.get("name") or args.name)
        _print_cli_payload(
            "vault_secret",
            secret=secret,
            message="Vault metadata updated. Secret value, kind, protection tier, and existing grant member snapshots were not changed.",
        )
        return 0
    except vault_service.SecretNotFoundError:
        _print_task_error(TaskCliError(f"secret '{args.name}' not found", code="secret_not_found", help_command=help_command))
        return 1
    except vault_service.SecretConflictError as exc:
        _print_task_error(TaskCliError(str(exc), code="secret_conflict", help_command=help_command))
        return 1
    except vault_service.VaultServiceError as exc:
        _print_task_error(TaskCliError(str(exc), code="invalid_metadata", help_command=help_command))
        return 1
    except TaskCliError as exc:
        _print_task_error(exc)
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def cmd_vault_access(args):
    from storage import vault_crypto, vault_service

    help_command = "vibe vault access --help"
    name = getattr(args, "name", "")
    try:
        if not vault_crypto.is_valid_secret_name(_record_secret_name(name)):
            raise TaskCliError(f"invalid secret reference: {name!r}", code="invalid_name", help_command=help_command)
        engine = _open_vault_engine()
        with engine.begin() as conn:
            record_meta = vault_service.get_secret_record_meta(conn, name)
            secret_name = str(record_meta["name"])
            record_name = str(record_meta["record_name"])
            request = vault_service.create_access_request(
                conn,
                secret_name,
                requester=_vault_cli_requester(args),
                delivery={**_vault_cli_delivery(args, mode="access"), "record": record_name},
            )
        _publish_cli_vaults_updated(scope="request", request=request)
        _print_cli_payload(
            "vault_access_request",
            request_id=request["id"],
            request=request,
            message=_vault_request_followup_message(args, request["id"], resolved_verb="approves or denies it"),
        )
        return 0
    except vault_service.SecretNotFoundError:
        _print_task_error(TaskCliError(f"secret '{name}' not found", code="secret_not_found", help_command=help_command))
        return 1
    except vault_service.InvalidFieldNameError as exc:
        _print_task_error(TaskCliError(str(exc), code="invalid_field_name", help_command=help_command))
        return 1
    except vault_service.FieldsCorruptError as exc:
        _print_task_error(TaskCliError(str(exc), code="fields_corrupt", help_command=help_command))
        return 1
    except vault_service.FieldNotFoundError as exc:
        _print_task_error(TaskCliError(str(exc), code="field_not_found", help_command=help_command))
        return 1
    except vault_service.FieldsNotSupportedError as exc:
        _print_task_error(TaskCliError(str(exc), code="fields_not_supported", help_command=help_command))
        return 1
    except vault_service.NotGrantableError as exc:
        _print_task_error(TaskCliError(str(exc), code="not_grantable", help_command=help_command))
        return 1
    except TaskCliError as exc:
        _print_task_error(exc)
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def _expire_agent_grant_after_missing(
    engine,
    grant_id: str,
    names: list[str],
    *,
    requester: dict | None = None,
    delivery: dict | None = None,
    purpose: str = "run",
) -> dict | None:
    from storage import vault_service

    first_request = None
    try:
        with engine.begin() as conn:
            vault_service.expire_grant(conn, grant_id, reason="grant-expired-agent-cache-missing")
            delivery_payload = dict(delivery or {})
            source_selector = delivery_payload.get("source_selector")
            if isinstance(source_selector, dict):
                try:
                    first_request = vault_service.create_access_request(
                        conn,
                        source_selector=source_selector,
                        requester=requester or {"source": "cli", "pid": os.getpid()},
                        delivery=delivery_payload,
                        purpose=purpose,
                    )
                except vault_service.NotGrantableError:
                    pass
            if first_request is None:
                for name in names:
                    resolved = vault_service.resolve_secret_access(
                        conn,
                        name,
                        requester=requester or {"source": "cli", "pid": os.getpid()},
                        delivery=delivery or {},
                        purpose=purpose,
                    )
                    if first_request is None and isinstance(resolved.get("request"), dict):
                        first_request = resolved["request"]
                        break
    except Exception:
        pass
    else:
        _publish_cli_vaults_updated(scope="grant", grant={"id": grant_id, "status": "expired"})
        _publish_cli_vaults_updated(scope="request", request=first_request)
    return first_request


def _agent_missing_grant(exc: Exception) -> bool:
    text = str(exc).lower()
    return "grant is missing or expired" in text or "grant does not cover" in text


def _vault_cli_delivery_context(args, *, mode: str, **extra) -> tuple[dict, dict, str | None]:
    session_id = _vault_cli_session_id(args)
    requester = {"source": "cli", "pid": os.getpid()}
    delivery = {"mode": mode, **extra}
    if session_id:
        requester["session_id"] = session_id
        delivery["session_id"] = session_id
    return requester, delivery, session_id


def _capture_vault_batch(
    engine, records: list[str], *, mode: str = "run", temporary_pins: dict[str, DeliveryIdentity] | None = None,
    provision_request_ids: list[str] | None = None,
):
    from storage import vault_service

    refs = list(dict.fromkeys(records))
    with engine.connect() as conn:
        captures = dict(zip(refs, vault_service.capture_deliveries(
            conn, refs, delivery_mode=mode, temporary_pins=temporary_pins, provision_request_ids=provision_request_ids,
        )))
    metas = {capture.identity.name: capture.metadata for capture in captures.values()}
    return metas, captures


def _check_vault_temporary_handoff(engine, identities, *, mode: str) -> None:
    from storage import vault_service

    if any(item.expires_at is not None for item in identities):
        with engine.connect() as conn:
            vault_service.require_live_temporary_deliveries(conn, identities, mode=mode)


def _vault_expired_error(engine, exc, *, help_command: str) -> TaskCliError:
    from storage import vault_service

    # The delivery transaction has rolled back. Commit cleanup separately so
    # the refusal cannot undo it, and never target a replacement by name.
    if exc.secret_id is not None:
        try:
            with engine.begin() as conn:
                vault_service.expire_temporary_secret(conn, exc.secret_id)
        except Exception:
            logger.warning("Failed to delete an expired temporary Vault record", exc_info=True)
    return TaskCliError(str(exc), code=exc.code, help_command=help_command)


@contextlib.contextmanager
def _vault_delivery_transaction(engine, captures):
    from storage import vault_service
    from storage.agent_session_rows import reserve_write_lock

    with engine.begin() as conn:
        reserve_write_lock(conn)
        vault_service.require_current_deliveries(conn, list(captures.values()))
        yield conn


class _AgentRunOutputBridge:
    """Stream protected child stdio through temporary FIFOs owned by this CLI."""

    def __init__(
        self,
        stdout,
        stderr,
        *,
        stdin=None,
        env_exclude: set[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        if not hasattr(os, "mkfifo"):
            raise TaskCliError("protected vault run output streaming requires Unix FIFOs", code="unsupported_platform")
        runtime_dir = paths.get_runtime_dir()
        runtime_dir.mkdir(parents=True, exist_ok=True)
        self._tmpdir = Path(tempfile.mkdtemp(prefix="vault-run-", dir=str(runtime_dir)))
        self._tmpdir.chmod(0o700)
        self.stdout_path = self._tmpdir / "stdout"
        self.stderr_path = self._tmpdir / "stderr"
        self.stdin_path = self._tmpdir / "stdin"
        self.env_path = self._tmpdir / "env.sh"
        self.keep_env_path = self._tmpdir / "keep-env"
        self._keeper_fds: list[int] = []
        try:
            os.mkfifo(self.stdout_path, 0o600)
            os.mkfifo(self.stderr_path, 0o600)
            os.mkfifo(self.stdin_path, 0o600)
            os.mkfifo(self.env_path, 0o600)
            keep_env_names = sorted(name for name in (env_exclude or set()) if _is_shell_env_name(name))
            self.keep_env_path.write_text("".join(f"{name}\n" for name in keep_env_names), encoding="utf-8")
            self.keep_env_path.chmod(0o600)
            self._keeper_fds = [
                os.open(self.stdout_path, os.O_RDWR | os.O_NONBLOCK),
                os.open(self.stderr_path, os.O_RDWR | os.O_NONBLOCK),
            ]
        except OSError as exc:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            raise TaskCliError("protected vault run stdio streaming requires Unix FIFOs", code="unsupported_platform") from exc
        stdin = stdin if stdin is not None else getattr(sys.stdin, "buffer", sys.stdin)
        self._stdin_stop = threading.Event()
        self._env_stop = threading.Event()
        env = os.environ if env is None else env
        self._env_thread = threading.Thread(
            target=self._write_env_fifo,
            args=(self.env_path, _shell_env_exports(env, exclude=env_exclude).encode("utf-8"), self._env_stop),
            daemon=True,
        )
        self._env_thread.start()
        self._stdin_thread = threading.Thread(
            target=self._copy_stdin_fifo,
            args=(self.stdin_path, stdin, self._stdin_stop),
            daemon=True,
        )
        self._stdin_thread.start()
        self._threads = [
            threading.Thread(target=self._copy_fifo, args=(self.stdout_path, stdout), daemon=True),
            threading.Thread(target=self._copy_fifo, args=(self.stderr_path, stderr), daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def close(self) -> None:
        for fd in self._keeper_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._keeper_fds.clear()
        for thread in self._threads:
            thread.join(timeout=2)
        self._stdin_stop.set()
        self._env_stop.set()
        self._stdin_thread.join(timeout=2)
        self._env_thread.join(timeout=2)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    @staticmethod
    def _copy_fifo(path: Path, target) -> None:
        try:
            with path.open("rb", buffering=0) as source:
                while True:
                    chunk = source.read(8192)
                    if not chunk:
                        break
                    target.write(chunk)
                    target.flush()
        except OSError:
            return

    @staticmethod
    def _write_env_fifo(path: Path, script: bytes, stop_event: threading.Event) -> None:
        fd = _AgentRunOutputBridge._open_fifo_writer(path, stop_event)
        if fd is None:
            return
        try:
            _AgentRunOutputBridge._write_all(fd, script, stop_event)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    @staticmethod
    def _copy_stdin_fifo(path: Path, source, stop_event: threading.Event) -> None:
        fd = _AgentRunOutputBridge._open_fifo_writer(path, stop_event)
        if fd is None:
            return
        try:
            while not stop_event.is_set():
                chunk = _AgentRunOutputBridge._read_stdin_chunk(source, stop_event)
                if not chunk:
                    return
                if isinstance(chunk, str):
                    chunk = chunk.encode()
                _AgentRunOutputBridge._write_all(fd, chunk, stop_event)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    @staticmethod
    def _open_fifo_writer(path: Path, stop_event: threading.Event) -> int | None:
        while not stop_event.is_set():
            try:
                return os.open(path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as exc:
                if exc.errno in {errno.ENXIO, errno.ENOENT}:
                    time.sleep(0.01)
                    continue
                return
        return None

    @staticmethod
    def _write_all(fd: int, data: bytes, stop_event: threading.Event) -> None:
        view = memoryview(data)
        offset = 0
        while offset < len(view) and not stop_event.is_set():
            try:
                written = os.write(fd, view[offset:])
            except BlockingIOError:
                time.sleep(0.01)
                continue
            except OSError:
                return
            if written <= 0:
                return
            offset += written

    @staticmethod
    def _read_stdin_chunk(source, stop_event: threading.Event):
        try:
            fileno = source.fileno()
        except (AttributeError, OSError, ValueError):
            try:
                return source.read(8192)
            except (OSError, ValueError):
                return b""
        while not stop_event.is_set():
            try:
                ready, _, _ = select_module.select([fileno], [], [], 0.05)
            except (OSError, ValueError):
                try:
                    return source.read(8192)
                except (OSError, ValueError):
                    return b""
            if ready:
                try:
                    return os.read(fileno, 8192)
                except OSError:
                    return b""
        return b""


def _is_shell_env_name(name: str) -> bool:
    if not name or not (name[0] == "_" or "A" <= name[0] <= "Z" or "a" <= name[0] <= "z"):
        return False
    return all(ch == "_" or "A" <= ch <= "Z" or "a" <= ch <= "z" or "0" <= ch <= "9" for ch in name)


def _shell_env_exports(env: Mapping[str, str], *, exclude: set[str] | None = None) -> str:
    excluded = exclude or set()
    lines: list[str] = []
    for name, value in env.items():
        if name in excluded:
            continue
        if not _is_shell_env_name(name) or "\x00" in value:
            continue
        lines.append(f"export {name}={shlex.quote(value)}\n")
    return "".join(lines)


def _agent_run_command(
    command_argv: list[str],
    *,
    cwd: str | None = None,
    stdout_path: str | None = None,
    stderr_path: str | None = None,
    stdin_path: str | None = None,
    env_path: str | None = None,
    keep_env_path: str | None = None,
) -> list[str]:
    """Preserve the invoking cwd when a resident agent executes the child.

    The current avault agent frame has no cwd field. Wrap the command in a tiny
    shell trampoline so the long-lived agent executes the requested argv from
    the CLI's working directory without shell-interpolating any user argument.
    """

    shell = shutil.which("sh") or "/bin/sh"
    env_binary = shlex.quote(shutil.which("env") or "/usr/bin/env")
    grep_binary = shlex.quote(shutil.which("grep") or "/usr/bin/grep")
    sed_binary = shlex.quote(shutil.which("sed") or "/usr/bin/sed")
    child_argv = list(command_argv)
    if child_argv:
        executable = child_argv[0]
        has_path_separator = os.sep in executable or (os.altsep is not None and os.altsep in executable)
        if not has_path_separator and (resolved := shutil.which(executable)):
            child_argv[0] = resolved
    if stdout_path and stderr_path and stdin_path and env_path and keep_env_path:
        return [
            shell,
            "-c",
            (
                'stdout_fifo=$1; stderr_fifo=$2; stdin_fifo=$3; env_file=$4; keep_env_file=$5; cwd=$6; shift 6; '
                'exec <"$stdin_fifo" >"$stdout_fifo" 2>"$stderr_fifo"; '
                f'for name in $({env_binary} | {sed_binary} "s/=.*//"); do '
                'case "$name" in ""|*[!ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_]*|[0123456789]*) continue;; esac; '
                f'if ! {grep_binary} -Fqx "$name" "$keep_env_file"; then unset "$name"; fi; '
                'done; '
                '. "$env_file"; cd "$cwd" || exit 125; exec "$@"'
            ),
            "avibe-vault-run",
            stdout_path,
            stderr_path,
            stdin_path,
            env_path,
            keep_env_path,
            cwd or os.getcwd(),
            *child_argv,
        ]
    return [
        shell,
        "-c",
        'cd "$1" || exit 125; shift; exec "$@"',
        "avibe-vault-run",
        cwd or os.getcwd(),
        *child_argv,
    ]


def _resolve_cli_output_path(path: str) -> str:
    output_path = Path(path).expanduser()
    if not output_path.is_absolute():
        output_path = Path.cwd() / output_path
    return str(output_path.resolve(strict=False))


def _preflight_cli_output_path(path: str, *, help_command: str) -> None:
    output_path = Path(path)
    if output_path.exists() and not output_path.is_file():
        raise TaskCliError(
            f"output path is not a regular file: {output_path}",
            code="output_unwritable",
            help_command=help_command,
        )
    parent = output_path.parent
    if not parent.exists():
        raise TaskCliError(f"output parent does not exist: {parent}", code="output_unwritable", help_command=help_command)
    if not parent.is_dir():
        raise TaskCliError(f"output parent is not a directory: {parent}", code="output_unwritable", help_command=help_command)
    try:
        with tempfile.NamedTemporaryFile(dir=str(parent), prefix=f".{output_path.name}.", delete=True):
            pass
    except OSError as exc:
        raise TaskCliError(f"cannot write output file: {exc}", code="output_unwritable", help_command=help_command) from exc


def _consume_one_shot_grants(grants: list[dict] | tuple[dict, ...] | None, *, reason: str, engine=None) -> None:
    from vibe import api

    try:
        kwargs = {"engine": engine} if engine is not None else {}
        api.consume_one_shot_grants(grants, reason=reason, **kwargs)
    except Exception:
        logger.debug("failed to consume one-shot vault grants after delivery", exc_info=True)


def _unique_one_shot_grants(grants: list[dict] | tuple[dict, ...] | None) -> list[dict]:
    unique: list[dict] = []
    seen: set[str] = set()
    for grant in grants or []:
        if not isinstance(grant, dict) or grant.get("one_shot") is not True:
            continue
        grant_id = str(grant.get("id") or "")
        if not grant_id or grant_id in seen:
            continue
        seen.add(grant_id)
        unique.append(grant)
    return unique


def _release_one_shot_reservations(engine, grants: list[dict] | tuple[dict, ...] | None) -> None:
    grants = _unique_one_shot_grants(grants)
    if not grants:
        return
    from storage import vault_service

    try:
        with engine.begin() as conn:
            for grant in grants:
                grant_id = str(grant["id"])
                with contextlib.suppress(
                    vault_service.GrantNotActiveError,
                    vault_service.GrantNotFoundError,
                    vault_service.InvalidGrantError,
                ):
                    vault_service.release_one_shot_reservation(conn, grant_id)
    except Exception:
        logger.debug("failed to release one-shot vault grant reservations", exc_info=True)


def _run_delivery_result(raw_result) -> tuple[int, bool]:
    if isinstance(raw_result, dict):
        exit_code = int(raw_result["exit_code"])
        return exit_code, bool(raw_result.get("delivered", True))
    exit_code = int(raw_result)
    return exit_code, True


def _mixed_grants_error(message: str) -> TaskCliError:
    return TaskCliError(message, code="mixed_grants")


def _raise_after_releasing_one_shot_reservations(engine, grants, exc):
    _release_one_shot_reservations(engine, grants)
    raise exc


def _consume_after_possible_use(grants: list[dict] | tuple[dict, ...] | None, *, reason: str, engine=None) -> None:
    """Fail closed for one-shot grants after handoff to avault/resident agent."""
    _consume_one_shot_grants(_unique_one_shot_grants(grants), reason=reason, engine=engine)


def _finish_one_shot_after_avault_error(
    engine,
    grants: list[dict] | tuple[dict, ...] | None,
    exc: Exception,
    *,
    reason: str,
) -> None:
    from vibe import api

    if isinstance(exc, api.AvaultPreHandoffError):
        _release_one_shot_reservations(engine, grants)
    else:
        _consume_after_possible_use(grants, reason=reason, engine=engine)


def _pin_vault_run_approval(delivery: dict, identities: list[DeliveryIdentity]) -> None:
    request_pins = list(dict.fromkeys(item.provision_request_id for item in identities if item.provision_request_id))
    if request_pins:
        delivery["temporary_provision_request_ids"] = request_pins


def _resolve_vault_run_delivery(
    engine,
    mapping: dict[str, str],
    command_argv: list[str],
    *,
    args=None,
    source_selector: dict | None = None,
    temporary_pins: dict[str, DeliveryIdentity] | None = None,
):
    from storage import vault_service

    requester, delivery, session_id = _vault_cli_delivery_context(args, mode="run", command=command_argv)
    if source_selector:
        delivery["source_selector"] = source_selector
    metas, captures = _capture_vault_batch(
        engine, list(mapping.values()), temporary_pins=temporary_pins,
        provision_request_ids=getattr(args, "provision_request_id", None),
    )
    if temporary_pins is not None:
        temporary_pins.update({
            ref: captured.identity for ref, captured in captures.items()
            if captured.identity.expires_at is not None
        })
    audit_identities = [capture.identity for capture in captures.values()]
    _pin_vault_run_approval(delivery, audit_identities)
    protected_names = [
        name
        for name in dict.fromkeys(_record_secret_name(record) for record in mapping.values())
        if str(metas[name].get("protection") or "standard") == "protected"
    ]
    standard_approval_error: TaskCliError | None = None
    approval_request_to_publish: dict | None = None
    if metas and not protected_names:
        with _vault_delivery_transaction(engine, captures) as conn:
            standard_names = list(dict.fromkeys(_record_secret_name(record) for record in mapping.values()))
            approval_names = _always_ask_names(metas, standard_names)
            common_grant = vault_service.find_active_grant_for_secrets(
                conn,
                approval_names or standard_names,
                session_id=session_id,
                purpose="run",
                reserve_one_shot=True,
            )
            if isinstance(common_grant, dict) and common_grant.get("one_shot") is True:
                return None, [common_grant], [
                    {
                        "name": record,
                        "env": env_name,
                        "envelope": captures[record].envelope,
                        "tier": "standard",
                    }
                    for env_name, record in mapping.items()
                ], audit_identities
            if approval_names and _source_selector_tags(source_selector):
                req = vault_service.create_access_request(
                    conn,
                    None,
                    source_selector=source_selector,
                    requester=requester,
                    delivery=delivery,
                    purpose="run",
                )
                approval_request_to_publish = req
                standard_approval_error = TaskCliError(
                    "standard always_ask secrets need approval before vault run delivery",
                    code="approval_required",
                    details={"request_id": req.get("id"), "secret_names": approval_names},
                )
        if standard_approval_error is not None:
            _publish_cli_vaults_updated(scope="request", request=approval_request_to_publish)
            raise standard_approval_error
    secrets = []
    grant: dict | None = None
    one_shot_grants: list[dict] = []
    approval_error: TaskCliError | None = None
    resolved_by_name: dict[str, dict] = {}
    try:
        with _vault_delivery_transaction(engine, captures) as conn:
            if protected_names:
                needs_selector_set = _needs_protected_selector_set(protected_names, source_selector)
                selector_standard_names = [
                    name
                    for name in dict.fromkeys(_record_secret_name(record) for record in mapping.values())
                    if name not in protected_names and str(metas[name].get("protection") or "standard") == "standard"
                ]
                selector_standard_approval_names = _always_ask_names(metas, selector_standard_names)
                common_standard_grant = None
                if selector_standard_approval_names:
                    common_standard_grant = vault_service.find_active_grant_for_secrets(
                        conn,
                        selector_standard_approval_names,
                        session_id=session_id,
                        purpose="run",
                        reserve_one_shot=True,
                    )
                    if isinstance(common_standard_grant, dict) and common_standard_grant.get("one_shot") is True:
                        one_shot_grants.append(common_standard_grant)
                        for standard_name in selector_standard_approval_names:
                            resolved_by_name[standard_name] = {
                                "status": "standard",
                                "secret": metas[standard_name],
                                "grant": common_standard_grant,
                            }
                grant = vault_service.find_active_grant_for_secrets(
                    conn,
                    protected_names,
                    session_id=session_id,
                    purpose="run",
                    reserve_one_shot=True,
                )
                if grant is None:
                    always_ask_names = _always_ask_names(metas, protected_names) if needs_selector_set else []
                    unresolved_standard_names = [name for name in selector_standard_approval_names if name not in resolved_by_name]
                    standard_always_ask_names = (
                        _always_ask_names(metas, unresolved_standard_names) if needs_selector_set else []
                    )
                    if always_ask_names or standard_always_ask_names:
                        approval_error = TaskCliError(
                            "always_ask secrets cannot be approved as one protected selector-set grant",
                            code="always_ask_selector_set",
                            details={
                                "protected_secret_names": protected_names,
                                "always_ask_secret_names": always_ask_names,
                                "standard_always_ask_secret_names": standard_always_ask_names,
                            },
                            hint="Run always_ask secrets individually so each per-use approval can be consumed once.",
                        )
                    else:
                        request_delivery = dict(delivery)
                        if needs_selector_set:
                            request_delivery["protected_secret_names"] = protected_names
                        req = vault_service.create_access_request(
                            conn,
                            None if needs_selector_set else protected_names[0],
                            source_selector=source_selector if needs_selector_set else None,
                            requester=requester,
                            delivery=request_delivery,
                            purpose="run",
                        )
                        approval_request_to_publish = req
                        approval_error = TaskCliError(
                            "protected secrets need approval before vault run delivery",
                            code="approval_required",
                            details={"request_id": req.get("id"), "protected_secret_names": protected_names},
                        )
                elif grant.get("one_shot") is True:
                    one_shot_grants.append(grant)
            for env_name, record in mapping.items():
                vault_name = _record_secret_name(record)
                if approval_error is not None:
                    break
                if vault_name in protected_names:
                    secrets.append(
                        {
                            "name": record,
                            "env": env_name,
                            "envelope": captures[record].envelope,
                            "tier": "protected",
                        }
                    )
                    continue
                resolved = resolved_by_name.get(vault_name)
                if resolved is None:
                    resolved = vault_service.resolve_secret_access(
                        conn,
                        record,
                        purpose="run",
                        requester=requester,
                        delivery=delivery,
                        reserve_one_shot=True,
                    )
                    resolved_by_name[vault_name] = resolved
                if resolved["status"] == "approval_required":
                    req = resolved.get("request") or {}
                    if isinstance(req, dict):
                        approval_request_to_publish = req
                    approval_error = TaskCliError(
                        f"secret '{vault_name}' needs approval before protected delivery",
                        code="approval_required",
                        details={"request_id": req.get("id")},
                    )
                    break
                if resolved["status"] == "standard":
                    current_grant = resolved.get("grant")
                    if isinstance(current_grant, dict) and current_grant.get("one_shot") is True:
                        one_shot_grants.append(current_grant)
                    item = {
                        "name": record,
                        "env": env_name,
                        "envelope": captures[record].envelope,
                        "tier": "standard",
                    }
                    secrets.append(item)
                    continue
                if resolved["status"] == "agent_delivery_ready":
                    raise TaskCliError("protected vault run requires one grant covering the protected selector set", code="mixed_grants")
                raise TaskCliError(f"unsupported vault access status: {resolved['status']}", code="vault_access_error")
    except Exception as exc:
        _raise_after_releasing_one_shot_reservations(engine, one_shot_grants, exc)
    if approval_error is not None:
        _publish_cli_vaults_updated(scope="request", request=approval_request_to_publish)
        _release_one_shot_reservations(engine, one_shot_grants)
        raise approval_error
    return grant, one_shot_grants, secrets, audit_identities


def _resolve_single_vault_delivery(
    engine,
    name: str,
    *,
    requester: dict,
    delivery: dict,
    purpose: str = "run",
    provision_request_id: str | None = None,
) -> tuple[dict | None, dict | None, CapturedDelivery]:
    from storage import vault_service
    from storage.agent_session_rows import reserve_write_lock

    with engine.begin() as conn:
        reserve_write_lock(conn)
        if provision_request_id is not None:
            vault_service.require_temporary_provision_deliveries(conn, [provision_request_id], [name], mode=purpose)
        resolved = vault_service.resolve_secret_access(
            conn,
            name,
            purpose=purpose,
            requester=requester,
            delivery=delivery,
            reserve_one_shot=True,
        )
        captured = (
            vault_service.capture_deliveries(conn, [name], delivery_mode=purpose)[0]
            if resolved["status"] in {"standard", "agent_delivery_ready"} else None
        )
    if resolved["status"] == "approval_required":
        req = resolved.get("request") or {}
        if isinstance(req, dict):
            _publish_cli_vaults_updated(scope="request", request=req)
        raise TaskCliError(
            f"secret '{name}' needs approval before protected delivery",
            code="approval_required",
            details={"request_id": req.get("id")},
        )
    if resolved["status"] == "standard":
        current_grant = resolved.get("grant")
        return None, current_grant if isinstance(current_grant, dict) and current_grant.get("one_shot") is True else None, captured
    if resolved["status"] == "agent_delivery_ready":
        current_grant = resolved["grant"]
        return current_grant, current_grant if current_grant.get("one_shot") is True else None, captured
    raise TaskCliError(f"unsupported vault access status: {resolved['status']}", code="vault_access_error")


def _resolve_vault_inject_delivery(
    engine,
    mapping: dict[str, str],
    *,
    path: str,
    fmt: str,
    args=None,
    source_selector: dict | None = None,
):
    from storage import vault_service

    requester, delivery, session_id = _vault_cli_delivery_context(args, mode="inject", path=path, format=fmt)
    names = list(mapping.values())
    secret_names = list(dict.fromkeys(_record_secret_name(record) for record in names))
    metas, captures = _capture_vault_batch(engine, names, mode="inject")
    audit_identities = [capture.identity for capture in captures.values()]
    if source_selector:
        delivery["source_selector"] = source_selector
    tiers = {str(meta.get("protection") or "standard") for meta in metas.values()}
    if len(tiers) > 1:
        raise TaskCliError("mixing protected and standard secrets in one vault inject is not wired yet", code="mixed_protection_tiers")
    if metas and tiers == {"protected"}:
        approval_request = None
        with _vault_delivery_transaction(engine, captures) as conn:
            common_grant = vault_service.find_active_grant_for_secrets(
                conn,
                secret_names,
                session_id=session_id,
                purpose="inject",
                reserve_one_shot=True,
            )
            if common_grant is not None:
                return common_grant, [common_grant] if common_grant.get("one_shot") is True else [], [
                    {
                        "name": record,
                        "key": env_name,
                        "envelope": captures[record].envelope,
                        "tier": "protected",
                    }
                    for env_name, record in mapping.items()
                ], audit_identities
            if (
                _needs_protected_selector_set(secret_names, source_selector)
                and not _always_ask_names(metas, secret_names)
            ):
                request_delivery = dict(delivery)
                request_delivery["protected_secret_names"] = secret_names
                approval_request = vault_service.create_access_request(
                    conn,
                    None,
                    source_selector=source_selector,
                    requester=requester,
                    delivery=request_delivery,
                    purpose="inject",
                )
        if approval_request is not None:
            _publish_cli_vaults_updated(scope="request", request=approval_request)
            raise TaskCliError(
                "protected secrets need approval before vault inject delivery",
                code="approval_required",
                details={"request_id": approval_request.get("id"), "protected_secret_names": secret_names},
            )
    if metas and tiers == {"standard"}:
        approval_request = None
        approval_names = _always_ask_names(metas, secret_names)
        with _vault_delivery_transaction(engine, captures) as conn:
            standard_secrets = [
                {
                    "name": record,
                    "key": env_name,
                    "envelope": captures[record].envelope,
                    "tier": "standard",
                }
                for env_name, record in mapping.items()
            ]
            common_grant = vault_service.find_active_grant_for_secrets(
                conn,
                approval_names or secret_names,
                session_id=session_id,
                purpose="inject",
                reserve_one_shot=True,
            )
            if isinstance(common_grant, dict) and common_grant.get("one_shot") is True:
                return None, [common_grant], standard_secrets, audit_identities
            if approval_names and _source_selector_tags(source_selector):
                approval_request = vault_service.create_access_request(
                    conn,
                    None,
                    source_selector=source_selector,
                    requester=requester,
                    delivery=delivery,
                    purpose="inject",
                )
        if approval_request is not None:
            _publish_cli_vaults_updated(scope="request", request=approval_request)
            raise TaskCliError(
                "standard always_ask secrets need approval before vault inject delivery",
                code="approval_required",
                details={"request_id": approval_request.get("id"), "secret_names": approval_names},
            )
    secrets = []
    grant: dict | None = None
    one_shot_grants: list[dict] = []
    approval_error: TaskCliError | None = None
    approval_request_to_publish: dict | None = None
    pre_delivery_error: TaskCliError | None = None
    resolved_by_name: dict[str, dict] = {}
    try:
        with _vault_delivery_transaction(engine, captures) as conn:
            for env_name, record in mapping.items():
                name = _record_secret_name(record)
                resolved = resolved_by_name.get(name)
                if resolved is None:
                    resolved = vault_service.resolve_secret_access(
                        conn,
                        record,
                        purpose="inject",
                        requester=requester,
                        delivery=delivery,
                        reserve_one_shot=True,
                    )
                    resolved_by_name[name] = resolved
                if resolved["status"] == "approval_required":
                    req = resolved.get("request") or {}
                    if isinstance(req, dict):
                        approval_request_to_publish = req
                    approval_error = TaskCliError(
                        f"secret '{name}' needs approval before protected delivery",
                        code="approval_required",
                        details={"request_id": req.get("id")},
                    )
                    break
                if resolved["status"] == "standard":
                    current_grant = resolved.get("grant")
                    if isinstance(current_grant, dict) and current_grant.get("one_shot") is True:
                        one_shot_grants.append(current_grant)
                    secrets.append(
                        {
                            "name": record,
                            "key": env_name,
                            "envelope": captures[record].envelope,
                            "tier": "standard",
                            "protected": False,
                        }
                    )
                    continue
                if resolved["status"] == "agent_delivery_ready":
                    current_grant = resolved["grant"]
                    if grant is None:
                        grant = current_grant
                    elif grant["id"] != current_grant["id"]:
                        if current_grant.get("one_shot") is True:
                            one_shot_grants.append(current_grant)
                        pre_delivery_error = _mixed_grants_error(
                            "protected vault inject currently requires all protected secrets to share one active grant",
                        )
                        break
                    if current_grant.get("one_shot") is True:
                        one_shot_grants.append(current_grant)
                    secrets.append(
                        {
                            "name": record,
                            "key": env_name,
                            "envelope": captures[record].envelope,
                            "tier": "protected",
                            "protected": True,
                        }
                    )
                    continue
                raise TaskCliError(f"unsupported vault access status: {resolved['status']}", code="vault_access_error")
    except Exception as exc:
        _raise_after_releasing_one_shot_reservations(engine, one_shot_grants, exc)
    if approval_error is not None:
        _publish_cli_vaults_updated(scope="request", request=approval_request_to_publish)
        _release_one_shot_reservations(engine, one_shot_grants)
        raise approval_error
    if pre_delivery_error is not None:
        _release_one_shot_reservations(engine, one_shot_grants)
        raise pre_delivery_error
    protected = [item for item in secrets if item["protected"]]
    standard = [item for item in secrets if not item["protected"]]
    if protected and standard:
        _release_one_shot_reservations(engine, one_shot_grants)
        raise TaskCliError(
            "mixing protected and standard secrets in one vault inject is not wired yet",
            code="mixed_protection_tiers",
        )
    selected = protected or standard
    return grant, one_shot_grants, [{key: value for key, value in item.items() if key != "protected"} for item in selected], audit_identities


def cmd_vault_run(args):
    from storage import vault_service

    help_command = "vibe vault run --help"
    try:
        engine = _open_vault_engine()
        mapping, source_selector = _resolve_vault_run_selectors(engine, args)
        command_argv = list(getattr(args, "command_argv", None) or [])
        if command_argv and command_argv[0] == "--":
            command_argv = command_argv[1:]
        if not command_argv:
            raise TaskCliError(
                "a command is required after --",
                code="missing_command",
                help_command=help_command,
                example="vibe vault run --env OPENAI_API_KEY -- python sync.py",
            )
        # Preflight the command BEFORE resolving — a missing binary shouldn't decrypt the
        # secret, bump use_count, or write a 'delivered' audit for a delivery that never
        # reached a child.
        if shutil.which(command_argv[0]) is None:
            raise TaskCliError(
                f"command not found: {command_argv[0]!r}",
                code="command_not_found",
                help_command=help_command,
                example="vibe vault run --env OPENAI_API_KEY -- python sync.py",
            )
        approval_wait = _vault_approval_wait_seconds(args, help_command=help_command)
        waited_for_approval = False
        # A pending batch can outlive its temporary member. Approval permits
        # resuming with the original member only, not reusing its name.
        temporary_pins: dict[str, DeliveryIdentity] = {}
        while True:
            try:
                grant, one_shot_grants, secrets, audit_identities = _resolve_vault_run_delivery(
                    engine,
                    mapping,
                    command_argv,
                    args=args,
                    source_selector=source_selector,
                    temporary_pins=temporary_pins,
                )
                break
            except TaskCliError as exc:
                if exc.code == "approval_required" and approval_wait > 0 and not waited_for_approval:
                    _wait_for_vault_delivery_approval(
                        args,
                        exc,
                        timeout=approval_wait,
                        help_command=help_command,
                        operation="vault run",
                    )
                    waited_for_approval = True
                    continue
                raise
    except vault_service.SecretExpiredError as exc:
        _print_task_error(_vault_expired_error(engine, exc, help_command=help_command))
        return 1
    except vault_service.SecretNotFoundError as exc:
        _print_task_error(TaskCliError(f"secret '{exc}' not found", code="secret_not_found", help_command=help_command))
        return 1
    except vault_service.KeypairNotValueDeliverableError as exc:
        _print_task_error(
            TaskCliError(
                str(exc),
                code="keypair_not_value_deliverable",
                hint="Use 'vibe vault sign' for keypair secrets.",
                help_command=help_command,
            )
        )
        return 1
    except vault_service.FieldsCorruptError as exc:
        _print_task_error(TaskCliError(str(exc), code="fields_corrupt", help_command=help_command))
        return 1
    except vault_service.FieldNotFoundError as exc:
        _print_task_error(TaskCliError(str(exc), code="field_not_found", help_command=help_command))
        return 1
    except vault_service.InvalidFieldNameError as exc:
        _print_task_error(TaskCliError(str(exc), code="invalid_field_name", help_command=help_command))
        return 1
    except vault_service.FieldsNotSupportedError as exc:
        _print_task_error(TaskCliError(str(exc), code="fields_not_supported", help_command=help_command))
        return 1
    except vault_service.UnsupportedProtectionError as exc:
        _print_task_error(TaskCliError(str(exc), code="protected_tier_unavailable", help_command=help_command))
        return 1
    except TaskCliError as exc:
        _print_task_error(exc)
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1
    # Hand the envelopes + command to avault: it decrypts, spawns the child with the secret
    # env, waits, and zeroizes. The plaintext never returns here. Protected agent runs stream
    # child stdout/stderr through temporary FIFOs because the resident-agent JSON protocol only
    # returns the exit code.
    from vibe import api

    handoff_started = False
    try:
        if grant is not None:
            secret_env_names = {str(secret["env"]) for secret in secrets if secret.get("env")}
            with _AgentRunOutputBridge(
                sys.stdout.buffer,
                sys.stderr.buffer,
                env_exclude=secret_env_names,
            ) as output_bridge:
                _check_vault_temporary_handoff(engine, audit_identities, mode="run")
                handoff_started = True
                result = api.avault_agent_deliver_run(
                    grant_id=grant["id"],
                    secrets=secrets,
                    context={"session_id": grant.get("session_id"), "purpose": "run"},
                    command=_agent_run_command(
                        command_argv,
                        stdout_path=str(output_bridge.stdout_path),
                        stderr_path=str(output_bridge.stderr_path),
                        stdin_path=str(output_bridge.stdin_path),
                        env_path=str(output_bridge.env_path),
                        keep_env_path=str(output_bridge.keep_env_path),
                    ),
                )
            exit_code = int(result["exit_code"])
            delivered = True
        else:
            _check_vault_temporary_handoff(engine, audit_identities, mode="run")
            handoff_started = True
            exit_code, delivered = _run_delivery_result(api.avault_deliver_run(secrets, command_argv))
    except vault_service.SecretExpiredError as exc:
        _release_one_shot_reservations(engine, one_shot_grants)
        _print_task_error(_vault_expired_error(engine, exc, help_command=help_command))
        return 1
    except vault_service.SecretNotFoundError as exc:
        _release_one_shot_reservations(engine, one_shot_grants)
        _print_task_error(TaskCliError(f"secret '{exc}' not found", code="secret_not_found", help_command=help_command))
        return 1
    except TaskCliError as exc:
        if handoff_started:
            _consume_after_possible_use(one_shot_grants, reason="vault-run-one-shot")
        else:
            _release_one_shot_reservations(engine, one_shot_grants)
        _print_task_error(exc)
        return 1
    except api.AvaultError as exc:
        if grant is not None and _agent_missing_grant(exc):
            _release_one_shot_reservations(
                engine,
                [one_shot_grant for one_shot_grant in one_shot_grants if one_shot_grant.get("id") != grant.get("id")],
            )
            requester, delivery, _session_id = _vault_cli_delivery_context(args, mode="run", command=command_argv)
            _pin_vault_run_approval(delivery, audit_identities)
            protected_names = [
                _record_secret_name(secret["name"])
                for secret in secrets
                if secret.get("tier") == "protected" and secret.get("name")
            ]
            protected_names = list(dict.fromkeys(protected_names))
            if source_selector:
                delivery["source_selector"] = source_selector
            if protected_names:
                delivery["protected_secret_names"] = protected_names
            _expire_agent_grant_after_missing(
                engine,
                grant["id"],
                protected_names or sorted(set(mapping.values())),
                requester=requester,
                delivery=delivery,
                purpose="run",
            )
            _print_task_error(TaskCliError("protected grant expired; approve the request again", code="approval_required", help_command=help_command))
            return 1
        _finish_one_shot_after_avault_error(engine, one_shot_grants, exc, reason="vault-run-one-shot")
        _print_task_error(_avault_cli_error(exc, f"avault deliver failed: {exc}", help_command=help_command))
        return 1
    except Exception as exc:
        if handoff_started:
            _consume_after_possible_use(one_shot_grants, reason="vault-run-one-shot")
        else:
            _release_one_shot_reservations(engine, one_shot_grants)
        _print_task_error(exc, help_command=help_command)
        return 1
    if delivered:
        _consume_after_possible_use(one_shot_grants, reason="vault-run-one-shot")
        # Standalone avault returns the same status channel for a child failure
        # and its own pre-spawn errors. Nonzero is not proof of a completed use
        # for temporary history; leave ordinary audit and reservation behavior intact.
        confirmed = [identity for identity in audit_identities
                     if identity.expires_at is None or grant is not None or exit_code == 0]
        try:
            with engine.begin() as conn:
                vault_service.record_deliveries(
                    conn, confirmed, requester={"source": "cli", "pid": os.getpid()}, mode="run"
                )
        except Exception:
            pass
    else:
        _release_one_shot_reservations(engine, one_shot_grants)
    return exit_code


def _wait_for_provision(request_id: str, *, timeout: float, poll_interval: float = 2.0) -> dict | None:
    from storage import vault_service

    deadline = time.monotonic() + timeout
    engine = _open_vault_engine()
    while True:
        with engine.begin() as conn:
            try:
                request = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_AGENT)
            except vault_service.RequestNotFoundError:
                raise
        if request.get("status") in {"fulfilled", "denied", "expired", "failed"}:
            return request
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))
    return None


def _vault_access_delivery_ready(request: dict, result: dict | None) -> bool:
    if request.get("request_type") != "access":
        return True
    if not isinstance(result, dict) or result.get("type") != "grant":
        return True
    grant = result.get("grant")
    return not isinstance(grant, dict) or bool(grant.get("delivery_ready"))


def _wait_for_vault_request(
    request_id: str,
    *,
    timeout: float,
    poll_interval: float = 2.0,
    require_delivery_ready: bool = False,
) -> dict | None:
    from vibe import api
    from storage import vault_service

    deadline = time.monotonic() + timeout
    engine = _open_vault_engine()
    while True:
        with engine.begin() as conn:
            try:
                request = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_AGENT)
            except vault_service.RequestNotFoundError:
                raise
            result = None
            if request.get("status") == "approved":
                result = api._vault_request_result(conn, request)
            if request.get("status") in {"approved", "denied", "expired", "failed", "fulfilled"}:
                if not (require_delivery_ready and not _vault_access_delivery_ready(request, result)):
                    return {"request": request, "result": result}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))
    return None


def _vault_approval_wait_seconds(args, *, help_command: str) -> float:
    wait_value = getattr(args, "approval_wait", None)
    no_wait = bool(getattr(args, "no_approval_wait", False))
    if no_wait and wait_value is not None:
        raise TaskCliError("use --approval-wait or --no-approval-wait, not both", code="invalid_wait", help_command=help_command)
    if no_wait:
        return 0.0
    if wait_value is None:
        return float(DEFAULT_VAULT_APPROVAL_WAIT_SECONDS)
    return float(wait_value)


def _approval_wait_callback_expected(args, *, caller_env=None) -> bool:
    return not _vault_callback_disabled(args) and bool(_vault_cli_session_id(args, caller_env=caller_env))


def _approval_wait_timeout_hint(args, request_id: str, *, caller_env=None) -> str:
    if _approval_wait_callback_expected(args, caller_env=caller_env):
        return (
            "Avibe will resume this Session when the user approves or denies the request. "
            "After approval, retry the original vault run/fetch command."
        )
    return f"Check the request later with: vibe vault await {request_id}"


def _print_vault_approval_wait_notice(request_id: str, *, timeout: float, operation: str) -> None:
    print(
        f"Waiting for Vault approval in the browser for {operation} "
        f"(request {request_id}, timeout {timeout:g}s)...",
        file=sys.stderr,
        flush=True,
    )


def _vault_terminal_request_error(request: dict, *, help_command: str) -> TaskCliError | None:
    request_id = str(request.get("id") or "")
    status = str(request.get("status") or "")
    if status == "denied":
        return TaskCliError(
            f"Vault request '{request_id}' was denied",
            code="request_denied",
            help_command=help_command,
            details={"request_id": request_id},
        )
    if status == "expired":
        return TaskCliError(
            f"Vault request '{request_id}' expired before approval",
            code="request_expired",
            help_command=help_command,
            details={"request_id": request_id},
        )
    if status == "failed":
        return TaskCliError(
            f"Vault request '{request_id}' failed",
            code="request_failed",
            help_command=help_command,
            details={"request_id": request_id},
        )
    return None


def _vault_approval_handed_off_error(args, request_id: str, *, help_command: str, caller_env=None) -> TaskCliError:
    return TaskCliError(
        f"Vault request '{request_id}' continues through its Session callback; this command did not run",
        code="approval_handed_off",
        hint=_approval_wait_timeout_hint(args, request_id, caller_env=caller_env),
        help_command=help_command,
        details={"request_id": request_id, "callback_expected": _approval_wait_callback_expected(args, caller_env=caller_env)},
    )


def _wait_for_vault_delivery_approval(args, exc: TaskCliError, *, timeout: float, help_command: str, operation: str) -> None:
    """Wait as the request's continuation owner; return only when this command may deliver.

    The waiter holds an OS lock for as long as it owns the request, so a waiter killed in any
    way hands a ready approval to the Session callback on the daemon's next pass. Losing the
    request to that callback, at arm or at completion, means this command must not deliver.
    """

    from storage import vault_service

    request_id = str((exc.details or {}).get("request_id") or "").strip()
    if not request_id:
        raise exc
    waiter_id = vault_service.new_request_waiter_id()
    engine = _open_vault_engine()
    try:
        lock = vault_service.acquire_request_waiter_lock(engine, waiter_id)
    except OSError:
        # Without proof of life this command cannot own the request; the callback keeps it.
        logger.debug("failed to take the vault request waiter lock", exc_info=True)
        raise exc
    terminal = True
    try:
        deadline_at = (datetime.now(timezone.utc) + timedelta(seconds=timeout)).isoformat()
        try:
            with engine.begin() as conn:
                vault_service.arm_request_waiter(
                    conn,
                    request_id,
                    waiter_id=waiter_id,
                    deadline_at=deadline_at,
                    liveness=vault_service.WAITER_LIVENESS_LOCK,
                )
        except vault_service.ContinuationClaimedError:
            raise _vault_approval_handed_off_error(args, request_id, help_command=help_command)
        terminal = False
        _print_vault_approval_wait_notice(request_id, timeout=timeout, operation=operation)
        waited = _wait_for_vault_request(request_id, timeout=timeout, require_delivery_ready=True)
        if waited is None:
            try:
                with engine.begin() as conn:
                    vault_service.timeout_request_waiter(conn, request_id, waiter_id=waiter_id)
                terminal = True
            except vault_service.ContinuationClaimedError:
                terminal = True
            except Exception:
                logger.debug("failed to mark vault request waiter timed out", exc_info=True)
            raise TaskCliError(
                f"Vault approval request '{request_id}' is still waiting for the user",
                code="approval_wait_timeout",
                hint=_approval_wait_timeout_hint(args, request_id),
                help_command=help_command,
                details={
                    "request_id": request_id,
                    "timeout_seconds": timeout,
                    "callback_expected": _approval_wait_callback_expected(args),
                },
            )
        request = waited.get("request") or {}
        terminal_error = _vault_terminal_request_error(request, help_command=help_command)
        try:
            with engine.begin() as conn:
                vault_service.complete_request_waiter(conn, request_id, waiter_id=waiter_id)
        except vault_service.ContinuationClaimedError:
            terminal = True
            raise _vault_approval_handed_off_error(args, request_id, help_command=help_command)
        terminal = True
        if terminal_error is not None:
            raise terminal_error
    finally:
        # Discard only once the database no longer says this waiter is active; otherwise a free
        # lock is the daemon's only evidence that this owner is gone.
        vault_service.release_request_waiter_lock(lock, discard=terminal)


def _vault_provision_success_usage(engine, name: str, *, temporary_request_id: str | None = None) -> str:
    from storage import vault_service

    try:
        with engine.connect() as conn:
            if temporary_request_id is None:
                metadata = vault_service.get_secret_meta(conn, name)
            else:
                metadata = vault_service.get_temporary_provision_secret(conn, temporary_request_id, name)
                if metadata is None:
                    raise TaskCliError(
                        "the temporary secret from this request is no longer available",
                        code="secret_not_found", details={"request_id": temporary_request_id},
                        help_command="vibe vault request --help",
                    )
    except vault_service.SecretNotFoundError:
        return " — check `vibe vault list` for its current availability."
    if temporary_request_id is not None:
        return vault_service.temporary_provision_usage(metadata, temporary_request_id)
    if vault_service.has_named_field_shape(metadata):
        return vault_service.provision_field_hint(metadata)
    return f" — use it via: vibe vault run --env {name} -- <command>"


def cmd_vault_request(args):
    from storage import vault_crypto, vault_service

    help_command = "vibe vault request --help"
    try:
        name = args.name
        if not vault_crypto.is_valid_secret_name(name):
            raise TaskCliError(f"invalid secret name: {name!r} (use ^[A-Za-z_][A-Za-z0-9_]*$)", code="invalid_name", help_command=help_command)
        spec = _load_vault_request_spec(args, help_command=help_command)
        engine = _open_vault_engine()
        with engine.begin() as conn:
            req = vault_service.create_provision_request(
                conn,
                name,
                reason=getattr(args, "reason", None),
                spec=spec,
                temporary_minutes=getattr(args, "temp", None),
                # Carry the caller session (AVIBE_SESSION_ID) so the provision card can be
                # scoped to the originating chat, like access/sign requests.
                requester=_vault_cli_requester(args),
            )
        _publish_cli_vaults_updated(scope="request", request=req, secret_name=name)
        if req.get("status") == "fulfilled":
            # Secret already existed — no point waiting.
            _print_cli_payload(
                "vault_request",
                request_id=req["id"],
                secret_name=name,
                status="fulfilled",
                request=req,
                message=f"'{name}' is already in the vault{_vault_provision_success_usage(engine, name)}",
            )
            return 0
        wait_seconds = getattr(args, "wait", None)
        if wait_seconds:
            waited = _wait_for_provision(req["id"], timeout=float(wait_seconds))
            if waited:
                # The wait delivered a terminal outcome synchronously, so suppress the
                # now-redundant async auto-resume callback for this request (best-effort — a
                # race with the ~2s sweep risks at most one benign duplicate resume). A wait
                # that TIMES OUT skips this and leaves the callback armed, so a later resolution
                # still wakes the agent.
                try:
                    with _open_vault_engine().begin() as conn:
                        vault_service.mark_request_callback(conn, str(req["id"]), status="skipped")
                except Exception:
                    pass
                if waited.get("status") == "denied":
                    _print_task_error(
                        TaskCliError(
                            f"request for '{name}' was denied",
                            code="request_denied",
                            help_command=help_command,
                            details={"request_id": req["id"]},
                        )
                    )
                    return 1
                if waited.get("status") == "expired":
                    _print_task_error(
                        TaskCliError(
                            f"request for '{name}' expired",
                            code="request_expired",
                            help_command=help_command,
                            details={"request_id": req["id"]},
                        )
                    )
                    return 1
                if waited.get("status") == "failed":
                    _print_task_error(
                        TaskCliError(
                            f"request for '{name}' failed",
                            code="request_failed",
                            help_command=help_command,
                            details={"request_id": req["id"]},
                        )
                    )
                    return 1
                usage = _vault_provision_success_usage(
                    engine, name, temporary_request_id=req["id"] if req.get("temporary") else None,
                )
                _print_cli_payload(
                    "vault_request",
                    request_id=req["id"],
                    secret_name=name,
                    status="fulfilled",
                    request=waited,
                    message=f"'{name}' is now available{usage}",
                )
                return 0
            _print_task_error(
                TaskCliError(
                    f"request for '{name}' was not fulfilled within {wait_seconds}s",
                    code="request_timeout",
                    help_command=help_command,
                    details={"request_id": req["id"]},
                )
            )
            return 1
        _print_cli_payload(
            "vault_request",
            request_id=req["id"],
            secret_name=name,
            status="pending",
            request=req,
            message=_vault_request_pending_message(
                name,
                req,
                has_spec=bool(spec),
                callback_enabled=not _vault_callback_disabled(args) and bool(_vault_cli_session_id(args)),
            ),
        )
        return 0
    except TaskCliError as exc:
        _print_task_error(exc)
        return 1
    except vault_service.SecretNameCaseConflictError as exc:
        _print_task_error(TaskCliError(str(exc), code="secret_name_case_conflict", help_command=help_command))
        return 1
    except vault_service.VaultSecretAccessError as exc:
        _print_task_error(TaskCliError(str(exc), code="vault_access_forbidden", help_command=help_command))
        return 1
    except vault_service.SecretExistsError as exc:
        _print_task_error(TaskCliError(f"secret '{exc}' already exists", code="secret_exists", help_command=help_command))
        return 1
    except vault_service.VaultServiceError as exc:
        _print_task_error(TaskCliError(str(exc), code="invalid_spec", help_command=help_command))
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def cmd_vault_sign(args):
    from vibe import api
    from storage import vault_crypto, vault_service

    help_command = "vibe vault sign --help"
    name = getattr(args, "name", "")
    try:
        if not vault_crypto.is_valid_secret_name(name):
            raise TaskCliError(f"invalid secret name: {name!r} (use ^[A-Za-z_][A-Za-z0-9_]*$)", code="invalid_name", help_command=help_command)
        selection = {
            key: value for key in ("chain", "account", "address_type")
            if (value := getattr(args, key, None)) is not None
        }
        derivation = api._sign_derivation_from_payload(selection)
        scheme, digest, message_hex = api._sign_input_from_payload(
            {
                **selection,
                "scheme": getattr(args, "scheme", None),
                "digest": getattr(args, "digest", None),
                "message_hex": getattr(args, "message_hex", None),
            }
        )
        signing_context = _vault_cli_signing_context(
            args, digest=digest, message_hex=message_hex, help_command=help_command,
        )
        engine = _open_vault_engine()
        derivation = api._preflight_hd_signing(engine, name, derivation, scheme, signing_context=signing_context)
        with engine.begin() as conn:
            meta = vault_service.get_secret_meta(conn, name)
            if meta.get("kind") != "keypair":
                raise TaskCliError(f"secret '{name}' is not a signing key", code="not_signing_key", help_command=help_command)
            if (meta.get("signer_kind") or "local") not in {"local", "hd-seed"}:
                raise TaskCliError(
                    f"secret '{name}' is not locally signable",
                    code="unsupported_signer_kind",
                    help_command=help_command,
                )
            needs_approval = vault_service.sign_needs_approval(conn, name, derivation=derivation)
            if meta.get("protection") == "protected" and signing_context is None:
                raise TaskCliError(
                    "protected signing requires --signing-context-json or --signing-context-file",
                    code="missing_signing_context",
                    help_command=help_command,
                )
            if needs_approval:
                request = vault_service.create_sign_request(
                    conn,
                    name,
                    digest=digest,
                    message_hex=message_hex,
                    scheme=scheme,
                    signing_context=signing_context,
                    requester=_vault_cli_requester(args),
                    delivery=_vault_cli_delivery(args, mode="sign"),
                    derivation=derivation,
                )
        if not needs_approval:
            sign_input = {"digest": digest} if message_hex is None else {"message_hex": message_hex}
            result = api.vault_sign(
                {
                    "name": name,
                    **selection,
                    **sign_input,
                    "scheme": scheme,
                    "signing_context": signing_context,
                    "requester": _vault_cli_requester(args),
                    "delivery": _vault_cli_delivery(args, mode="sign"),
                }
            )
            if result.get("ok") is True and isinstance(result.get("signature"), dict):
                _print_cli_payload(
                    "vault_signature",
                    name=name,
                    scheme=scheme,
                    **sign_input,
                    signature=result["signature"],
                    **({"derivation": derivation} if derivation is not None else {}),
                    **({"signing_public_key": result["signing_public_key"]} if "signing_public_key" in result else {}),
                )
                return 0
            # The user may enable ask-before-signing after our initial read. The
            # API's later policy check owns the handoff: never report a null
            # signature or create a second request when it returns approval.
            if result.get("code") in {"approval_required", "browser_signature_required"} and isinstance(result.get("request"), dict):
                request = result["request"]
            else:
                raise TaskCliError("signing did not return a signature or an approval request", code="invalid_request", help_command=help_command)
        request = api._attach_signed_sign_operation_context(str(request["id"]))
        _publish_cli_vaults_updated(scope="request", request=request)
        _print_cli_payload(
            "vault_sign_request",
            request_id=request["id"],
            request=request,
            message=_vault_request_followup_message(args, request["id"], resolved_verb="approves or denies the signature"),
        )
        return 0
    except vault_service.SecretNotFoundError:
        _print_task_error(TaskCliError(f"secret '{name}' not found", code="secret_not_found", help_command=help_command))
        return 1
    except vault_service.VaultSecretAccessError as exc:
        _print_task_error(TaskCliError(str(exc), code="vault_access_forbidden", help_command=help_command))
        return 1
    except api.VaultApiError as exc:
        _print_task_error(TaskCliError(str(exc), code=exc.code, help_command=help_command))
        return 1
    except vault_service.ProtectedSolanaUnsupportedError as exc:
        _print_task_error(TaskCliError(str(exc), code="protected_solana_unsupported", help_command=help_command))
        return 1
    except vault_service.InvalidSigningKeyError as exc:
        _print_task_error(TaskCliError(str(exc), code=getattr(exc, "code", "invalid_signing_key"), help_command=help_command))
        return 1
    except vault_service.InvalidRequestError as exc:
        _print_task_error(TaskCliError(str(exc), code="invalid_request", help_command=help_command))
        return 1
    except TaskCliError as exc:
        _print_task_error(exc)
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def cmd_vault_await(args):
    from vibe import api
    from storage import vault_service

    help_command = "vibe vault await --help"
    request_id = str(getattr(args, "request_id", "") or "").strip()
    timeout = float(getattr(args, "wait", None) or 0)
    try:
        engine = _open_vault_engine()
        with engine.begin() as conn:
            request = vault_service.get_request(conn, request_id, audience=vault_service.REQUEST_AUDIENCE_AGENT)
            result = api._vault_request_result(conn, request)
        if timeout > 0 and request.get("status") in {"pending", "signing"}:
            waited = _wait_for_vault_request(request_id, timeout=timeout)
            if waited is None:
                raise TaskCliError(
                    f"request '{request_id}' was not decided within {timeout:g}s",
                    code="request_timeout",
                    help_command=help_command,
                    details={"request_id": request_id},
                )
            request = waited["request"]
            result = waited.get("result")
        if request.get("status") == "denied":
            raise TaskCliError(
                f"request '{request_id}' was denied",
                code="request_denied",
                help_command=help_command,
                details={"request_id": request_id},
            )
        if request.get("status") == "expired":
            raise TaskCliError(
                f"request '{request_id}' expired",
                code="request_expired",
                help_command=help_command,
                details={"request_id": request_id},
            )
        if request.get("status") == "failed":
            raise TaskCliError(
                f"request '{request_id}' failed",
                code="request_failed",
                help_command=help_command,
                details={"request_id": request_id},
            )
        if request.get("status") not in {"approved", "fulfilled"}:
            _print_cli_payload("vault_request_status", request_id=request_id, status=request.get("status"), request=request)
            return 0
        _print_cli_payload("vault_request_result", request_id=request_id, status=request.get("status"), request=request, result=result)
        return 0
    except vault_service.RequestNotFoundError:
        _print_task_error(TaskCliError(f"request '{request_id}' not found", code="request_not_found", help_command=help_command))
        return 1
    except vault_service.InvalidRequestError as exc:
        _print_task_error(TaskCliError(str(exc), code="invalid_request", help_command=help_command))
        return 1
    except api.AvaultError as exc:
        _print_task_error(_avault_cli_error(exc, f"avault sign failed: {exc}", help_command=help_command))
        return 1
    except TaskCliError as exc:
        _print_task_error(exc)
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def _vault_temporary_minutes(value: str) -> int:
    from storage.vault_temporary import MAX_TEMPORARY_MINUTES, MIN_TEMPORARY_MINUTES

    if not value.isascii() or not value.isdecimal() or len(value) > 4 or not MIN_TEMPORARY_MINUTES <= int(value) <= MAX_TEMPORARY_MINUTES:
        raise argparse.ArgumentTypeError("--temp requires an integer from 5 to 1440 minutes")
    return int(value)


def cmd_vault_release(args):
    from storage import vault_crypto, vault_service

    help_command = "vibe vault release --help"
    name = args.name
    try:
        if not vault_crypto.is_valid_secret_name(name):
            raise TaskCliError("release needs a whole secret name", code="invalid_name", help_command=help_command)
        with _open_vault_engine().begin() as conn:
            vault_service.release_temporary_secret(conn, name)
        _publish_cli_vaults_updated(scope="secret", secret_name=name)
        _print_cli_payload("vault_released", secret_name=name)
        return 0
    except vault_service.TemporarySecretReleaseError as exc:
        _print_task_error(TaskCliError(str(exc), code=exc.code, help_command=help_command))
    except vault_service.VaultSecretAccessError as exc:
        _print_task_error(TaskCliError(str(exc), code="vault_access_forbidden", help_command=help_command))
    except vault_service.SecretNotFoundError as exc:
        _print_task_error(TaskCliError(f"secret '{exc}' not found", code="secret_not_found", help_command=help_command))
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
    return 1


def cmd_vault_withdraw(args):
    """Withdraw a pending Vault request of this Session, made by mistake.

    The caller is the Session running the command, never a ``--session-id`` it names, and it
    withdraws only requests recorded under it; the user can still deny any card.
    """
    from vibe import api
    from storage import vault_service

    help_command = "vibe vault withdraw --help"
    request_id = str(getattr(args, "request_id", "") or "").strip()
    session_id = _default_session_id_from_caller(caller_context_from_env())
    try:
        engine = _open_vault_engine()
        with engine.begin() as conn:
            request = vault_service.withdraw_request(conn, request_id, session_id=session_id)
        api._publish_vaults_updated(
            scope="request", request_id=request_id, request_status=request.get("status"),
            secret_name=request.get("secret_name"),
        )
        if not request.get("withdrawn"):
            raise vault_service.InvalidRequestError("request has expired")
        _print_cli_payload("vault_request_withdrawn", request_id=request_id, status=request.get("status"))
        return 0
    except vault_service.RequestNotFoundError:
        _print_task_error(TaskCliError(f"request '{request_id}' not found", code="request_not_found", help_command=help_command))
        return 1
    except vault_service.RequestNotYoursError:
        _print_task_error(TaskCliError(
            f"request '{request_id}' does not belong to this Session",
            code="request_not_yours",
            hint="A Session withdraws only its own requests; the user can deny any request on its card.",
            help_command=help_command,
        ))
        return 1
    except vault_service.InvalidRequestError as exc:
        _print_task_error(TaskCliError(
            f"request '{request_id}' cannot be withdrawn: {exc}",
            code="request_not_pending",
            help_command=help_command,
            details={"request_id": request_id},
        ))
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def _vault_request_followup_message(args, request_id: str, *, resolved_verb: str) -> str:
    """Agent-facing follow-up for an access/sign request.

    By default this Session auto-resumes when the request resolves, so the agent should just end
    its turn. We deliberately do NOT suggest ``vault await`` here: with the callback armed, awaiting
    would return the synchronous result AND still leave the callback to fire a second turn. To
    block synchronously the agent must opt out at creation with ``--no-callback`` (then this points
    at ``vault await``).
    """
    if _vault_callback_disabled(args) or not _vault_cli_session_id(args):
        return f"Request recorded. Check the result yourself with: vibe vault await {request_id}"
    return (
        f"Request recorded. This Session resumes automatically once the user {resolved_verb} — "
        f"end your turn now; you'll be woken with the outcome. (To block synchronously instead, "
        f"re-issue the request with --no-callback.)"
    )


def _vault_request_pending_message(
    name: str,
    request: dict[str, object],
    *,
    has_spec: bool,
    callback_enabled: bool = True,
) -> str:
    resume = (
        " This Session resumes automatically once it is provided — you can end your turn now."
        if callback_enabled
        else f" Check back with: vibe vault await {request['id']}."
    )
    if has_spec:
        return (
            f"Recorded a request for '{name}'. The user provides it from the chat request card or the Vaults "
            f"page 'Provide secret' row, whose request-specific form preserves the requested tags, policy, and "
            f"skill links.{resume} Then use: vibe vault run --env {name} -- <command>"
        )
    return (
        f"Recorded a request for '{name}'. The user provides it from the chat request card, the Vaults page "
        f"'Provide secret' row, or by adding a secret named {name}.{resume} Then use: vibe vault run --env {name} -- <command>"
    )


def _load_vault_request_spec(args, *, help_command: str) -> dict | None:
    spec_sources = [
        value
        for value in (
            getattr(args, "spec_json", None),
            getattr(args, "spec", None),
        )
        if value
    ]
    if len(spec_sources) > 1:
        raise TaskCliError("use only one of --spec-json or --spec", code="invalid_spec", help_command=help_command)

    raw: str | None = None
    if getattr(args, "spec_json", None):
        raw = str(args.spec_json)
    elif getattr(args, "spec", None):
        spec_arg = str(args.spec)
        if spec_arg == "-":
            raw = sys.stdin.read()
        else:
            try:
                raw = Path(spec_arg).read_text(encoding="utf-8")
            except OSError as exc:
                raise TaskCliError(f"cannot read --spec: {exc}", code="spec_unreadable", help_command=help_command) from exc

    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise TaskCliError(f"invalid request spec JSON: {exc}", code="invalid_spec", help_command=help_command) from exc
    if not isinstance(parsed, dict):
        raise TaskCliError("request spec must be a JSON object", code="invalid_spec", help_command=help_command)
    return parsed


def _host_allowed(host, allowed) -> bool:
    """Exact host match, or a leading-dot entry (``.github.com``) matching subdomains.

    Hostnames are case-insensitive, so both sides are lowercased — otherwise a stored
    ``API.GITHUB.COM`` would never match the lowercase ``urlsplit().hostname`` and a valid
    host-bound secret becomes unusable.
    """
    if not host:
        return False
    host = host.lower()
    for entry in allowed or []:
        entry = str(entry).strip().lower()
        if not entry:
            continue
        if entry.startswith("."):
            if host == entry[1:] or host.endswith(entry):
                return True
        elif host == entry:
            return True
    return False


# Headers that would override the request authority. The allowlist binds a secret to the URL
# hostname, so letting any of these through (via --header OR a stored auth-header policy) could
# route the credential-bearing request to a different vhost on the same endpoint.
_FORBIDDEN_FETCH_HEADER_NAMES = frozenset({"host"})


def _reject_forbidden_header(name, *, help_command: str) -> None:
    if str(name).strip().lower() in _FORBIDDEN_FETCH_HEADER_NAMES:
        raise TaskCliError(
            f"the {str(name).strip()!r} header cannot be set in vault fetch (it overrides the request authority)",
            code="forbidden_header",
            help_command=help_command,
        )


def _parse_headers(specs) -> dict:
    headers: dict[str, str] = {}
    for spec in specs or []:
        if ":" not in spec:
            raise TaskCliError(f"invalid --header (expected 'Name: value'): {spec!r}", code="invalid_header", help_command="vibe vault fetch --help")
        name, _, value = spec.partition(":")
        name = name.strip()
        _reject_forbidden_header(name, help_command="vibe vault fetch --help")
        headers[name] = value.strip()
    return headers


def _read_request_body(args):
    data = getattr(args, "data", None)
    data_file = getattr(args, "data_file", None)
    if data is not None and data_file:
        raise TaskCliError("use at most one of --data / --data-file", code="invalid_data", help_command="vibe vault fetch --help")
    if data is not None:
        return data.encode("utf-8")
    if data_file:
        try:
            return Path(data_file).read_bytes()
        except OSError as exc:
            raise TaskCliError(f"cannot read --data-file: {exc}", code="data_file_unreadable", help_command="vibe vault fetch --help") from exc
    return None


def _validate_vault_fetch_output(output: str | None, *, help_command: str) -> None:
    if not output:
        return
    out_path = Path(output)
    if out_path.exists():
        # Require an existing regular file: a dir can't be written as a file, and a
        # FIFO / device (e.g. /dev/full) passes os.access but write_bytes can block or
        # fail AFTER the credential-bearing request already ran.
        writable = out_path.is_file() and os.access(out_path, os.W_OK)
    else:
        writable = out_path.parent.is_dir() and os.access(out_path.parent, os.W_OK)
    if not writable:
        raise TaskCliError(
            f"output path is not writable: {output}",
            code="output_unwritable",
            help_command=help_command,
        )


def _build_vault_fetch_request(
    engine,
    *,
    name: str,
    url: str,
    host: str,
    method: str,
    headers: dict,
    body,
    help_command: str,
    record_meta: dict | None = None,
) -> dict:
    from storage import vault_service

    # The pre-approval check is effect-free. The final check consumes metadata
    # captured with the actual envelope/identity, never a later name lookup.
    if record_meta is None:
        with engine.connect() as conn:
            record_meta = vault_service.get_secret_record_meta(conn, name)
    policy = record_meta["policy"]
    if record_meta.get("kind") == "keypair":
        raise vault_service.KeypairNotValueDeliverableError(
            f"{name} is a signing key; use vault_sign instead of value delivery"
        )
    allowed = policy.get("allowed_hosts") or []
    if not allowed:
        raise TaskCliError(
            f"secret '{name}' has no allowed_hosts; it cannot be used via fetch "
            "(configure allowed hosts in the Vaults UI)",
            code="proxy_unbound",
            help_command=help_command,
        )
    if not _host_allowed(host, allowed):
        raise TaskCliError(
            f"host {host!r} is not allowed for secret '{name}'",
            code="host_not_allowed",
            help_command=help_command,
            details={"host": host, "allowed_hosts": allowed},
        )
    auth = policy.get("auth") or {"type": "bearer"}
    if auth.get("type") == "header":
        # Also guard legacy invalid Host-injection policies before handoff.
        _reject_forbidden_header(auth.get("name", ""), help_command=help_command)

    auth_type = auth.get("type") or "bearer"
    if auth_type == "header":
        inject = {"type": "header", "name": auth.get("name", "")}
    elif auth_type == "query":
        inject = {"type": "query", "name": auth.get("name", "")}
    else:
        inject = {"type": "bearer"}
    return {
        "method": method,
        "url": url,
        "allowed_hosts": allowed,
        "headers": headers,
        "body": body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body,
        "inject": inject,
    }


def _vault_fetch_method(value: str | None) -> str:
    method = (value or "GET").upper()
    if method in {"TRACE", "TRACK", "CONNECT"}:
        raise TaskCliError(
            f"method {method} is not allowed for vault fetch (it can echo the credential into the response)",
            code="method_not_allowed", help_command="vibe vault fetch --help",
        )
    return method


def _vault_fetch_host(url: str) -> str:
    from urllib.parse import urlsplit

    host = urlsplit(url).hostname
    if not host:
        raise TaskCliError(f"invalid --url: {url!r}", code="invalid_url", help_command="vibe vault fetch --help")
    scheme = (urlsplit(url).scheme or "").lower()
    if scheme != "https" and host not in {"localhost", "127.0.0.1", "::1"}:
        raise TaskCliError(
            f"refusing to attach a credential over plaintext {scheme or 'http'}:// to {host!r}; use https (loopback exempt)",
            code="insecure_transport", help_command="vibe vault fetch --help",
        )
    return host


def _vault_control_request(operation: str, arguments: dict, *, timeout: float) -> dict:
    from core.control_requests import failure, new_request, validate_vault_result
    from vibe import internal_client

    try:
        response = internal_client.control_request_sync(new_request(operation, arguments).to_payload(), timeout=timeout)
        return validate_vault_result(response, operation)
    except internal_client.InternalServerUnavailable:
        action = "generation" if operation == "vault.generate" else "fetch"
        return failure("service_unavailable", f"Avibe service unavailable; Vault {action} not executed")
    except (internal_client.InternalServerTimeout, ValueError):
        return failure("execution_unknown", "Vault request result could not be confirmed; do not replay it", execution="execution_unknown")


def _wait_for_vault_fetch_approval(args, approval: dict) -> dict:
    from core.control_requests import ADMISSION_SECONDS

    _print_vault_approval_wait_notice(approval["request_id"], timeout=approval["timeout"], operation="vault fetch")
    return _vault_control_request(
        "vault.fetch.await",
        {"request_id": approval["request_id"], "timeout": approval["timeout"],
         "session_id": getattr(args, "session_id", None)},
        timeout=ADMISSION_SECONDS + approval["timeout"] + 35.0,
    )


def cmd_vault_fetch(args):
    """DB-free caller: own files/stdio, never replay an uncertain handoff."""
    import base64

    from core.control_requests import failure

    help_command = "vibe vault fetch --help"
    arguments = {key: getattr(args, key, None) for key in (
        "auth", "url", "method", "header", "session_id", "approval_wait",
    )}
    if getattr(args, "provision_request_id", None) is not None:
        arguments["provision_request_id"] = args.provision_request_id
    arguments.update(caller_pid=os.getpid(), no_approval_wait=bool(getattr(args, "no_approval_wait", False)))
    output = getattr(args, "output", None)
    try:
        # Materialize process-local descriptors before IPC, but carry failures
        # until the service has applied the existing invocation admission.
        _parse_headers(arguments["header"])
        body = _read_request_body(args)
        _vault_fetch_method(arguments["method"])
        _validate_vault_fetch_output(output, help_command=help_command)
        _vault_fetch_host(arguments["url"])
        arguments["body_b64"] = base64.b64encode(body).decode("ascii") if body is not None else None
    except Exception as exc:
        arguments["input_error"] = _task_error_payload(exc, help_command=help_command)
    response = _vault_control_request("vault.fetch", arguments, timeout=125.0)
    approval = response.get("approval")
    if approval is not None and response["execution"] == "not_executed" and response["payload"].get("code") == "approval_required":
        response = _wait_for_vault_fetch_approval(args, approval)
        if response["execution"] == "not_executed" and response["payload"].get("kind") == "vault_fetch_approved" and response["exit_code"] == 0:
            try:
                _validate_vault_fetch_output(output, help_command=help_command)
            except Exception as exc:
                _print_task_error(exc, help_command=help_command)
                return 1
            # The previous fetch proved no handoff. Continue once, with the same
            # bytes and canonical record; never reopen a pipe or wait twice.
            arguments.update(auth=approval["auth"], no_approval_wait=True, approval_wait=None)
            if "provision_request_id" in approval:
                arguments["provision_request_id"] = approval["provision_request_id"]
            response = _vault_control_request("vault.fetch", arguments, timeout=125.0)
    payload = response["payload"]
    if payload.get("kind") != "vault_fetch":
        print(_json_text(payload, stream=sys.stderr), file=sys.stderr)
        return response["exit_code"]
    if not isinstance(payload.get("body"), str) or type(payload.get("status")) is not int:
        response = failure("execution_unknown", "Malformed Vault response; do not replay the request", execution="execution_unknown")
        print(_json_text(response["payload"], stream=sys.stderr), file=sys.stderr)
        return 1
    # avault returns UTF-8 upstream response bytes, never the credential.
    body_bytes = payload["body"].encode("utf-8")
    if output:
        try:
            Path(output).write_bytes(body_bytes)
        except OSError as exc:
            _print_task_error(TaskCliError(
                f"cannot write output file: {exc}", code="output_unwritable", help_command=help_command,
                hint="The upstream request already completed. Do not replay it to recover the output file.",
            ))
            return 1
    else:
        sys.stdout.buffer.write(body_bytes)
        sys.stdout.flush()
    return response["exit_code"]


def cmd_vault_export(args):
    # Deprecated. avault (the custody core) deliberately has no plaintext-to-stdout sink —
    # emitting `export NAME=...` for `eval` would hand the decrypted value back to the shell
    # (and anything capturing stdout). Use `vibe vault run`, which injects secrets straight
    # into a child process's environment — never your shell, never disk.
    help_command = "vibe vault run --help"
    _print_task_error(
        TaskCliError(
            "vibe vault export is no longer supported. Use "
            "'vibe vault run --env NAME -- <command>' to inject secrets directly into a "
            "process (off your shell and off disk).",
            code="export_deprecated",
            help_command=help_command,
        )
    )
    return 1


def cmd_vault_inject(args):
    # Advanced / not recommended (prefer 'run'): render secrets into a 0600 file for
    # tools that read config files. The value lands on disk. avault renders + writes the
    # file (it holds the plaintext); nothing lands in this process. Help-only.
    from storage import vault_service
    from vibe import api

    help_command = "vibe vault inject --help"
    engine = None
    grant = None
    one_shot_grants: list[dict] = []
    keys: list[str] = []
    secrets: list[dict] = []
    handoff_started = False
    try:
        keys = [k.strip() for k in (getattr(args, "keys", None) or "").split(",") if k.strip()]
        keys = list(dict.fromkeys(keys))  # dedupe, preserve order: A,A is one entry + one audit
        env_specs = list(getattr(args, "env", None) or [])
        tag_specs = _arg_list(args, "tag")
        skill_specs = _arg_list(args, "skill")
        if not keys and not env_specs and not tag_specs and not skill_specs:
            raise TaskCliError(
                "at least one --keys, --env NAME, --tag TAG, or --skill SKILL is required",
                code="missing_keys",
                help_command=help_command,
            )
        out = getattr(args, "out", None)
        if not out:
            raise TaskCliError("--out FILE is required", code="missing_out", help_command=help_command)
        fmt = (getattr(args, "format", None) or "dotenv").lower()
        if fmt in ("yaml", "toml"):
            # avault renders the file (it holds the plaintext); only dotenv/json are wired in P1.1.
            raise TaskCliError(
                f"--format {fmt} is not yet supported via avault (use dotenv or json)",
                code="format_unavailable",
                help_command=help_command,
            )
        if fmt not in ("dotenv", "json"):
            raise TaskCliError(f"unknown --format: {fmt!r} (dotenv|json)", code="invalid_format", help_command=help_command)
        engine = _open_vault_engine()
        resolved_out = _resolve_cli_output_path(str(out))
        _preflight_cli_output_path(resolved_out, help_command=help_command)
        selector_args = argparse.Namespace(**vars(args))
        selector_args.env = [*env_specs, *keys]
        mapping, source_selector = _resolve_vault_run_selectors(
            engine,
            selector_args,
            help_command=help_command,
            delivery_mode="inject",
        )
        grant, one_shot_grants, secrets, audit_identities = _resolve_vault_inject_delivery(
            engine,
            mapping,
            path=resolved_out,
            fmt=fmt,
            args=args,
            source_selector=source_selector,
        )
        # avault writes the 0600 file atomically; if the path is unwritable it raises and no
        # delivery is recorded.
        handoff_started = True
        if grant is not None:
            api.avault_agent_deliver_inject(
                grant_id=grant["id"],
                path=resolved_out,
                fmt=fmt,
                secrets=secrets,
            )
        else:
            api.avault_deliver_inject(resolved_out, fmt, secrets)
        _consume_after_possible_use(one_shot_grants, reason="vault-inject-one-shot")
        # The file is on disk → delivered. A bookkeeping failure must not report a failed command
        # (callers would retry though the secrets are already written), so record best-effort.
        try:
            with engine.begin() as conn:
                vault_service.record_deliveries(
                    conn,
                    audit_identities,
                    requester={"source": "cli", "pid": os.getpid()},
                    mode=f"inject:{fmt}",
                )
        except Exception:
            pass
        _print_cli_payload(
            "vault_inject",
            written=True,
            path=resolved_out,
            format=fmt,
            keys=[str(item["key"]) for item in secrets],
        )
        return 0
    except vault_service.SecretNotFoundError as exc:
        _print_task_error(TaskCliError(f"secret '{exc}' not found", code="secret_not_found", help_command=help_command))
        return 1
    except vault_service.KeypairNotValueDeliverableError as exc:
        _print_task_error(TaskCliError(str(exc), code="keypair_not_value_deliverable", help_command=help_command))
        return 1
    except vault_service.InvalidFieldNameError as exc:
        _print_task_error(TaskCliError(str(exc), code="invalid_field_name", help_command=help_command))
        return 1
    except vault_service.FieldsCorruptError as exc:
        _print_task_error(TaskCliError(str(exc), code="fields_corrupt", help_command=help_command))
        return 1
    except vault_service.FieldNotFoundError as exc:
        _print_task_error(TaskCliError(str(exc), code="field_not_found", help_command=help_command))
        return 1
    except vault_service.FieldsNotSupportedError as exc:
        _print_task_error(TaskCliError(str(exc), code="fields_not_supported", help_command=help_command))
        return 1
    except vault_service.UnsupportedProtectionError as exc:
        _print_task_error(TaskCliError(str(exc), code="protected_tier_unavailable", help_command=help_command))
        return 1
    except TaskCliError as exc:
        if handoff_started:
            _consume_after_possible_use(one_shot_grants, reason="vault-inject-one-shot")
        else:
            _release_one_shot_reservations(engine, one_shot_grants)
        _print_task_error(exc)
        return 1
    except vault_service.TemporarySecretDeliveryError as exc:
        _print_task_error(TaskCliError(str(exc), code=exc.code, help_command=help_command))
        return 1
    except api.AvaultError as exc:
        _finish_one_shot_after_avault_error(engine, one_shot_grants, exc, reason="vault-inject-one-shot")
        if engine is not None and isinstance(grant, dict) and _agent_missing_grant(exc):
            requester, delivery, _session_id = _vault_cli_delivery_context(
                args,
                mode="inject",
                path=resolved_out,
                format=fmt,
            )
            delivery["source_selector"] = source_selector
            delivery["protected_secret_names"] = list(
                dict.fromkeys(_record_secret_name(item["name"]) for item in secrets)
            )
            _expire_agent_grant_after_missing(
                engine,
                grant["id"],
                [str(item["name"]) for item in secrets] or keys,
                requester=requester,
                delivery=delivery,
                purpose="inject",
            )
            _print_task_error(TaskCliError("protected grant expired; approve the request again", code="approval_required", help_command=help_command))
            return 1
        _print_task_error(_avault_cli_error(exc, f"avault inject failed: {exc}", help_command=help_command))
        return 1
    except Exception as exc:
        if handoff_started:
            _consume_after_possible_use(one_shot_grants, reason="vault-inject-one-shot")
        else:
            _release_one_shot_reservations(engine, one_shot_grants)
        _print_task_error(exc, help_command=help_command)
        return 1


# (code, message, hint) for each ``api.avault_key_authorize`` failure reason.
_AVAULT_AUTHORIZE_FAILURES = {
    "stale_login_session": (
        "stale_login_session",
        "Avibe is still running in a macOS login session that has ended",
        "Do not retry. Open Terminal on the Mac's current desktop, run `vibe restart`, then try again from Avibe.",
    ),
    "not_completed": (
        "avault_authorization_not_completed",
        "avault authorization did not complete",
        "If you chose Deny or closed the dialog, macOS will not show it again for about 2 minutes; "
        "run this again after that.",
    ),
    "no_gui_session": (
        "avault_authorization_no_gui_session",
        "this session cannot show the macOS Keychain dialog",
        "Run this in Terminal on the Mac's desktop rather than over SSH, or choose Authorize avault on "
        "the Vault page in Avibe; the dialog then appears on that Mac's screen.",
    ),
    "timed_out": (
        "avault_authorization_timed_out",
        "nobody answered the macOS Keychain dialog within 10 minutes",
        "Run this again when you can answer the dialog on this Mac.",
    ),
    "avault_missing": ("avault_missing", "avault is not installed", "Run: vibe doctor repair avault --yes"),
    "avault_upgrade_required": (
        "avault_upgrade_required",
        "authorizing avault requires avault >= {minimum_version}",
        "Run: vibe doctor repair avault --yes",
    ),
}


def cmd_vault_key_authorize(args):
    """Run avault's one Keychain dialog for the person at this Mac."""
    from vibe import api

    help_command = "vibe vault key authorize --help"
    if caller_context_from_env() is not None:
        # Only an explicit user action may raise the dialog; an Agent hands the step back.
        _print_task_error(
            TaskCliError(
                "vibe vault key authorize must be run by the user, not by an Agent",
                code="user_action_required",
                hint=(
                    "Ask the user to choose Authorize avault on the Vault page in Avibe, or to run "
                    "`vibe vault key authorize` themselves on the Mac running Avibe."
                ),
                help_command=help_command,
            )
        )
        return 1
    if platform.system() == "Darwin":
        print(
            "Waiting for the macOS Keychain dialog on this Mac: enter this Mac's login password "
            "and choose Always Allow.",
            file=sys.stderr,
            flush=True,
        )
    result = api.avault_key_authorize()
    if result.get("ok"):
        _print_cli_payload("vault_key_authorize", status=result.get("reason"))
        return 0
    code, message, hint = _AVAULT_AUTHORIZE_FAILURES.get(
        str(result.get("reason")), _AVAULT_AUTHORIZE_FAILURES["not_completed"]
    )
    message = message.format(minimum_version=api.AVAULT_KEYCHAIN_AUTHORIZATION_MIN_VERSION)
    details = {"avault_error": result["detail"]} if result.get("detail") else None
    _print_task_error(TaskCliError(message, code=code, hint=hint, help_command=help_command, details=details))
    return 1


def _read_passphrase_stdin(help_command: str) -> str:
    data = sys.stdin.read()
    phrase = data.split("\n", 1)[0].strip() if data else ""
    if not phrase:
        raise TaskCliError("a passphrase is required on stdin", code="missing_passphrase", help_command=help_command)
    return phrase


def cmd_vault_key_export(args):
    from config.atomic_io import write_atomic
    from storage import vault_service
    from vibe import api

    help_command = "vibe vault key export --help"
    try:
        passphrase = _read_passphrase_stdin(help_command)
        blob = api.avault_key_export(passphrase)
        out = getattr(args, "out", None)
        if out:
            # 0600 from the moment the file exists (the blob holds the passphrase-wrapped
            # key) — write_atomic leaves no window where it's world-readable, whatever the
            # umask and whatever mode ``out`` already had.
            write_atomic(Path(out), json.dumps(blob, indent=2) + "\n")
            _print_cli_payload("vault_key_export", written=True, path=str(out))
        else:
            print(json.dumps(blob, indent=2))
            try:
                # print() may only buffer; flush so a piped consumer actually received the blob
                # before we audit it as exported.
                sys.stdout.flush()
            except BrokenPipeError:
                return 1  # pipe closed early → blob not delivered → don't audit
        # Exporting the machine key is the most sensitive vault op (it can decrypt every
        # standard-tier secret once the passphrase is known), so record a value-free audit row
        # for the activity panel. Best-effort: an audit-write hiccup must not fail a delivered
        # export.
        try:
            engine = _open_vault_engine()
            with engine.begin() as conn:
                vault_service.audit(
                    conn,
                    "key_exported",
                    requester={"source": "cli", "pid": os.getpid()},
                    delivery={"out": str(out) if out else "stdout"},
                )
        except Exception:
            pass
        return 0
    except api.AvaultError as exc:
        _print_task_error(_avault_cli_error(exc, f"avault key export failed: {exc}", code="vault_key_export_failed", help_command=help_command))
        return 1
    except TaskCliError as exc:
        _print_task_error(exc)
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def cmd_vault_key_import(args):
    from storage import vault_service
    from vibe import api

    help_command = "vibe vault key import --help"
    try:
        passphrase = _read_passphrase_stdin(help_command)
        try:
            blob = json.loads(Path(args.file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise TaskCliError(f"cannot read export file: {exc}", code="export_file_unreadable", help_command=help_command) from exc
        api.avault_key_import(blob, passphrase, force=bool(getattr(args, "force", False)))
        # Replacing the machine key changes vault decryptability for every standard-tier secret;
        # record it for the activity panel, symmetric with key export. Best-effort.
        try:
            engine = _open_vault_engine()
            with engine.begin() as conn:
                vault_service.audit(
                    conn, "key_imported", requester={"source": "cli", "pid": os.getpid()}, delivery={"file": str(args.file)}
                )
        except Exception:
            pass
        _print_cli_payload("vault_key_import", imported=True)
        return 0
    except api.AvaultError as exc:
        _print_task_error(_avault_cli_error(exc, f"avault key import failed: {exc}", code="vault_key_import_failed", help_command=help_command))
        return 1
    except TaskCliError as exc:
        _print_task_error(exc)
        return 1
    except Exception as exc:
        _print_task_error(exc, help_command=help_command)
        return 1


def cmd_watch_add(args):
    return _control_command("watch.add", args)


def _watch_add(args, invocation: _ServiceInvocation):
    """Create the Watch, then hand back its startup confirmation to await."""

    stores = invocation.stores
    reserved_session_id: Optional[str] = None
    try:
        caller_context = caller_context_from_env(invocation.caller_env)
        caller_user_context = caller_resource_user_context(caller_context)
        # The defaulted target is the definition's ``session_id``; no notice repeats it.
        _apply_caller_session_default(args, caller_context)
        session_policy = _validate_definition_session_policy(
            args,
            schedule_type="watch",
            help_command="vibe watch add --help",
            allow_caller_session_default=caller_context is not None,
        )
        scope_key = _resolve_definition_scope_key(args, caller_context=caller_context, help_command="vibe watch add --help")
        command, shell_command = _resolve_watch_command(args, help_command="vibe watch add --help")
        session_id = _resolve_session_target_args(
            args,
            required=session_policy == "existing",
            help_command="vibe watch add --help",
        )
        session_key = ""
        # Same gate as ``vibe task add``: the waiter's hook is a turn in this
        # Session, replayed later under the authority stored with the Watch.
        command_target = _require_cli_turn_authority(
            session_id,
            session_key=session_key,
            help_command="vibe watch add --help",
        )
        agent_resolution = _resolve_agent_target(
            agent_name=getattr(args, "agent", None),
            session_id=session_id,
            session_key=session_key or scope_key or "",
            help_command="vibe watch add --help",
            agent_store=stores.agent_store,
        )
        agent = agent_resolution.agent
        agent_name = agent.name if agent else None
        expected_enabled_agent_id, expected_reference_agent_id = _agent_write_guard_ids(
            agent_resolution
        )
        cwd = _resolve_watch_cwd(
            args.cwd,
            help_command="vibe watch add --help",
            default_to_invocation=True,
            invocation_cwd=invocation.cwd,
            invocation_home=invocation.home,
        )
        session_workdir = (
            _resolve_definition_session_cwd(
                explicit_cwd=getattr(args, "cwd", None),
                existing_cwd=None,
                session_policy=session_policy,
                scoped_session=_has_modern_scope_target(args),
                help_command="vibe watch add --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
            if session_policy != "existing"
            else None
        )
        # See ``vibe task add``: where the stored Watch's hook will land.
        _require_cli_target_placement(command_target, agent=agent, agent_name=agent_name)
        if session_policy == "create_per_run":
            _require_cli_placement_authority(
                scope_key or "",
                agent=agent,
                agent_name=agent_name,
            )
        elif session_policy == "create_once":
            session_id = _reserve_definition_session(
                agent_name=agent_name,
                agent_id=agent.id if agent else None,
                deliver_key=scope_key or "",
                workdir=session_workdir,
                help_command="vibe watch add --help",
                require_enabled_agent=expected_enabled_agent_id is not None,
                expected_reference_agent_id=expected_reference_agent_id,
                agent_store=stores.agent_store,
            )
            reserved_session_id = session_id
        session_target, delivery_target = _validate_definition_delivery_target(
            session_policy=session_policy,
            session_id=session_id,
            session_key=session_key,
            post_to=None,
            deliver_key=None,
            scope_key=scope_key,
            help_command="vibe watch add --help",
        )

        mode = "forever" if args.forever else "once"
        _validate_watch_timing(
            timeout_seconds=float(args.timeout),
            retry_delay_seconds=float(args.retry_delay),
            lifetime_timeout_seconds=float(args.lifetime_timeout),
            help_command="vibe watch add --help",
        )
        message = _resolve_optional_message_input(
            args,
            help_command="vibe watch add --help",
            example_command="vibe watch add --session-id sesk8m4q2p7x --message 'Continue when the waiter finishes.'",
        )

        retry_exit_codes = sorted(set(args.retry_exit_code or [DEFAULT_RETRY_EXIT_CODE]))
        store = stores.watch_store
        watch = store.add_watch(
            name=_normalize_watch_name(getattr(args, "name", None)),
            session_key=session_key,
            session_id=session_id,
            command=command,
            shell_command=shell_command,
            prefix=None,
            message=message,
            cwd=cwd,
            mode=mode,
            timeout_seconds=float(args.timeout),
            lifetime_timeout_seconds=float(args.lifetime_timeout),
            retry_exit_codes=retry_exit_codes,
            retry_delay_seconds=float(args.retry_delay),
            post_to=None,
            deliver_key=None,
            agent_name=agent_name,
            session_policy=session_policy,
            metadata=_definition_metadata_with_scope(caller_context, scope_id=scope_key, session_workdir=session_workdir),
            expected_enabled_agent_id=expected_enabled_agent_id,
            expected_reference_agent_id=expected_reference_agent_id,
            user_context=caller_user_context,
        )
        reserved_session_id = None
    except Exception:
        if reserved_session_id:
            _release_cli_session_reservation(
                reserved_session_id,
                reason="watch creation failed before its Session reservation was adopted",
            )
        raise
    runtime_store = stores.watch_runtime_store
    # Lent here, in the worker: opening the reader is SQLite work the loop must not do.
    reader = stores.definition_reader

    async def confirm_startup() -> dict:
        # The Watch exists from here on: a failed or unconfirmed startup is a
        # completed command reporting an error, never an unexecuted one. The wait
        # keeps its whole computed bound, however many waiters are recovering.
        started, runtime_entry = await _wait_for_watch_startup(store, runtime_store, watch.id, reader=reader)

        def payload() -> dict:
            warnings = _collect_target_warnings(session_target, delivery_target)
            watch_payload = _watch_mutation_payload(started, runtime_entry, reader)
            return _definition_payload(watch_payload, warnings=warnings)

        return await asyncio.to_thread(payload)

    return confirm_startup


def _watch_list_payload(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
    reader: SQLiteBackgroundTaskStore | None = None,
) -> dict:
    with _definition_read_store(reader) as store:
        page_result = store.list_watches_page(
            query=query,
            session_id=scope.session_id,
            page_request=page_request,
            include_successful_finished=include_finished,
            enabled_first=True,
        )
    command = ["vibe", "watch", "list", *scope.command_args()]
    if include_finished:
        command.append("--include-finished")
    _add_optional_arg(command, "--q", query)
    return _definition_list_payload(
        page_result,
        payload_for_item=lambda watch: _watch_projection_payload(watch, brief=True),
        command=command,
        scope=scope,
    )


def cmd_watch_list(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
):
    print(
        _json_text(
            _watch_list_payload(
                scope=scope,
                include_finished=include_finished,
                query=query,
                page_request=page_request,
            ),
            stream=sys.stdout,
        )
    )
    return 0


def cmd_watch_show(watch_id: str, *, brief: bool = False):
    with _definition_read_store() as store:
        watch = store.get_watch(watch_id, include_removed=True)
    if watch is None:
        _print_task_error(_missing_definition_error("watch", watch_id, action="show"))
        return 1
    watch_payload = _watch_projection_payload(watch, brief=brief)
    _print_definition_payload(watch_payload)
    return 0


def cmd_watch_set_enabled(watch_id: str, enabled: bool):
    return _control_command("watch.resume" if enabled else "watch.pause", argparse.Namespace(watch_id=watch_id))


def _watch_set_enabled(watch_id: str, enabled: bool, invocation: _ServiceInvocation) -> dict:
    from storage.background import DefinitionWriteConflict, JobWatchResumeRefused

    stores = invocation.stores
    store = stores.watch_store
    watch = store.get_watch(watch_id)
    if watch is None:
        action = "resume" if enabled else "pause"
        raise _missing_definition_error("watch", watch_id, action=action, reader=stores.definition_reader)
    try:
        updated = store.set_enabled(watch_id, enabled)
    except JobWatchResumeRefused as exc:
        raise TaskCliError(
            i18n_t("error.jobWatchResumeRefused.message"),
            code=exc.code,
            hint=i18n_t("error.jobWatchResumeRefused.hint", id=watch_id),
            help_command=f"vibe watch remove {watch_id}",
            details={"watch_id": watch_id},
        ) from exc
    except DefinitionWriteConflict as exc:
        raise _definition_conflict_cli_error(
            exc,
            help_command="vibe watch list",
            details={"watch_id": watch_id},
        ) from exc
    runtime_entry = stores.watch_runtime_store.load().get("watches", {}).get(updated.id)
    return _definition_payload(_watch_mutation_payload(updated, runtime_entry, stores.definition_reader))


def cmd_watch_update(args):
    return _control_command("watch.update", args)


def _watch_update(args, invocation: _ServiceInvocation) -> dict:
    from core.scheduled_tasks import BINDING_FOLLOWS_SESSION_METADATA_KEY
    from core.watches import JobWatchUpdateRefused
    from storage.background import DefinitionWriteConflict

    stores = invocation.stores
    reserved_session_id: Optional[str] = None
    try:
        store = stores.watch_store
        watch = store.get_watch(args.watch_id)
        if watch is None:
            raise _missing_definition_error("watch", args.watch_id, action="update", reader=stores.definition_reader)
        expected_state = store._read_state(watch)

        if getattr(args, "reset_delivery", False) and (
            getattr(args, "scope_id", None) is not None
            or bool(getattr(args, "same_scope", False))
        ):
            raise TaskCliError(
                "use either --reset-delivery or a new delivery flag, not both",
                code="conflicting_delivery_target",
                hint="Pass --reset-delivery to clear delivery overrides, or pass --scope-id/--same-scope to replace placement.",
                help_command="vibe watch update --help",
            )
        caller_context = caller_context_from_env(invocation.caller_env)
        caller_user_context = caller_resource_user_context(caller_context)
        scope_arg_present = (getattr(args, "scope_id", None) is not None) or bool(getattr(args, "same_scope", False))
        if scope_arg_present and not (
            bool(getattr(args, "create_session", False)) or bool(getattr(args, "create_session_per_run", False))
        ):
            raise TaskCliError(
                "scope placement flags only apply when creating Sessions",
                code="scope_without_session_creation",
                hint="Use --create-session or --create-session-per-run with --scope-id/--same-scope, or omit the scope placement flag.",
                help_command="vibe watch update --help",
            )
        requested_scope_key = _resolve_definition_scope_key(
            args,
            caller_context=caller_context,
            help_command="vibe watch update --help",
        )
        if getattr(args, "name", None) is not None and getattr(args, "clear_name", False):
            raise TaskCliError(
                "use either --name or --clear-name, not both",
                code="conflicting_name_update",
                hint="Pass a new name with --name, or remove the stored name with --clear-name.",
                help_command="vibe watch update --help",
            )
        if getattr(args, "clear_name", False):
            name = None
        elif getattr(args, "name", None) is not None:
            name = _normalize_watch_name(args.name, help_command="vibe watch update --help")
        else:
            name = watch.name

        session_id_update = _resolve_session_target_args(
            args,
            required=False,
            help_command="vibe watch update --help",
        )
        if session_id_update is not None:
            session_id = session_id_update
            session_key = ""
        else:
            session_id = watch.session_id
            session_key = watch.session_key
        if getattr(args, "reset_delivery", False):
            post_to = None
            deliver_key = None
        else:
            post_to = watch.post_to
            deliver_key = watch.deliver_key
        metadata = dict(watch.metadata or {})
        if requested_scope_key:
            metadata["session_scope_id"] = requested_scope_key
        elif scope_arg_present:
            metadata.pop("session_scope_id", None)

        command = list(watch.command)
        shell_command = watch.shell_command
        waiter_command = getattr(args, "waiter_command", None)
        if waiter_command == ["--"]:
            waiter_command = []
        if getattr(args, "shell", None) is not None or waiter_command:
            command, shell_command = _resolve_watch_command(args, help_command="vibe watch update --help")
        prefix = watch.prefix
        message_changed = any(
            getattr(args, name, None) is not None
            for name in ("message", "message_file")
        )
        if message_changed:
            message = _resolve_optional_message_input(
                args,
                help_command="vibe watch update --help",
                example_command=f"vibe watch update {args.watch_id}",
            )
        else:
            message = getattr(watch, "message", None) or watch.prefix
        # Same three durable Agent-authority states ``vibe task update`` keeps, on the
        # sibling definition command. Rejected rather than silently resolved, exactly
        # as ``--name`` / ``--clear-name`` above: the two flags mean opposite things
        # and the pair honours neither -- ``--clear-agent`` wins for ``agent_name``
        # (-> None) while the mere PRESENCE of ``--agent`` POPS the
        # follow-the-session marker, so the definition looks like "no Agent pinned and
        # not following its Session" and the resolve below writes today's scope /
        # default Agent back as a hard pin (HFR-255, HFR-256).
        if getattr(args, "agent", None) is not None and getattr(args, "clear_agent", False):
            raise TaskCliError(
                "use either --agent or --clear-agent, not both",
                code="conflicting_agent_update",
                hint=(
                    "Pin an Agent with --agent, or hand Agent authority back to the bound "
                    "Session with --clear-agent."
                ),
                help_command="vibe watch update --help",
            )
        if getattr(args, "clear_agent", False):
            agent_name = None
        elif getattr(args, "agent", None) is not None:
            agent_name = _validate_agent_name_arg(args.agent, agent_store=stores.agent_store)
        else:
            agent_name = watch.agent_name

        # "Follow the bound Session's Agent" is a durable state (set by
        # ``--clear-agent``, or by a reset rebind on a ``create_once`` definition),
        # not merely a missing ``agent_name``. An explicit ``--agent`` is the user
        # pinning again, so it ends the state.
        explicit_agent_requested = getattr(args, "agent", None) is not None
        if explicit_agent_requested:
            metadata.pop(BINDING_FOLLOWS_SESSION_METADATA_KEY, None)
        elif getattr(args, "clear_agent", False):
            metadata[BINDING_FOLLOWS_SESSION_METADATA_KEY] = True
        cwd = (
            None
            if getattr(args, "clear_cwd", False)
            else (
                _resolve_watch_cwd(
                    getattr(args, "cwd", None),
                    help_command="vibe watch update --help",
                    invocation_cwd=invocation.cwd,
                    invocation_home=invocation.home,
                )
                if getattr(args, "cwd", None) is not None
                else watch.cwd
            )
        )
        mode = "forever" if getattr(args, "forever", False) else ("once" if getattr(args, "once", False) else watch.mode)
        timeout_seconds = float(args.timeout) if getattr(args, "timeout", None) is not None else watch.timeout_seconds
        lifetime_timeout_seconds = (
            float(args.lifetime_timeout)
            if getattr(args, "lifetime_timeout", None) is not None
            else watch.lifetime_timeout_seconds
        )
        retry_delay_seconds = (
            float(args.retry_delay) if getattr(args, "retry_delay", None) is not None else watch.retry_delay_seconds
        )
        retry_exit_codes = (
            sorted(set(args.retry_exit_code))
            if getattr(args, "retry_exit_code", None) is not None
            else list(watch.retry_exit_codes)
        )
        _validate_watch_timing(
            timeout_seconds=timeout_seconds,
            retry_delay_seconds=retry_delay_seconds,
            lifetime_timeout_seconds=lifetime_timeout_seconds,
            help_command="vibe watch update --help",
        )
        session_policy = _definition_session_policy_for_update(
            args,
            current_policy=watch.session_policy,
            current_schedule_type="watch",
            next_schedule_type="watch",
            help_command="vibe watch update --help",
        )
        if session_policy == "create_per_run":
            session_id, session_key = None, ""
        creates_future_session = not _update_retains_existing_session(
            session_policy,
            stored_session_id=session_id,
            create_session=bool(getattr(args, "create_session", False)),
        )
        # ...and therefore whether a Session can still own the Agent choice.
        follows_session_agent = _follows_session_agent_after_update(
            metadata,
            session_policy=session_policy,
        )
        command_target = _CommandTarget()
        if not creates_future_session:
            # The effective target, named or inherited -- see ``vibe task update``.
            command_target = _require_cli_turn_authority(
                session_id,
                session_key=session_key,
                help_command="vibe watch update --help",
            )
        session_workdir = (
            _resolve_definition_session_cwd(
                explicit_cwd=getattr(args, "cwd", None),
                existing_cwd=None
                if getattr(args, "clear_cwd", False)
                else (str(metadata.get("session_workdir") or "").strip() or None),
                session_policy=session_policy,
                scoped_session=_has_modern_scope_target(args) or bool(str(metadata.get("session_scope_id") or "").strip()),
                help_command="vibe watch update --help",
                invocation_cwd=invocation.cwd,
                invocation_home=invocation.home,
            )
            if creates_future_session
            else None
        )
        scope_key = requested_scope_key or str(metadata.get("session_scope_id") or "").strip() or _legacy_scope_key_from_target(deliver_key)
        if session_policy == "create_once" and not scope_key:
            raise TaskCliError(
                "--scope-id or --same-scope is required when a stored definition creates one reusable Session",
                code="missing_delivery_target",
                hint="Pass --scope-id <scopes.id>, or run from an Avibe Agent Session and pass --same-scope.",
                help_command="vibe watch update --help",
            )
        agent_resolution = _AgentTargetResolution(None, False)
        # See ``vibe task update``: the reservation writer reads this on the
        # follow-the-Session branch too, where nothing else binds it.
        agent = None
        if follows_session_agent and not explicit_agent_requested:
            # Deliberately resolves NOTHING. Re-resolving here would write today's
            # scope/default Agent back onto a definition whose Agent authority now
            # belongs to its bound Session, and the pin wins over the Session row at
            # dispatch -- so an unrelated ``--name`` edit would silently move every
            # future watch hook onto a different Agent. The reservation below still
            # resolves and admits the Agent it gives the Session it creates.
            pass
        elif agent_name is None and session_policy != "existing":
            agent_resolution = _resolve_agent_target(
                agent_name=None,
                session_id=None,
                session_key=scope_key,
                help_command="vibe watch update --help",
                agent_store=stores.agent_store,
            )
            agent = agent_resolution.agent
            agent_name = agent.name if agent else None
        elif agent_name is not None or session_id or session_key:
            agent_resolution = _resolve_agent_target(
                agent_name=agent_name,
                session_id=session_id,
                session_key=session_key,
                help_command="vibe watch update --help",
                existing_agent_reference=not explicit_agent_requested,
                agent_store=stores.agent_store,
            )
            agent = agent_resolution.agent
            agent_name = agent.name if agent else None
        expected_enabled_agent_id, expected_reference_agent_id = _agent_write_guard_ids(
            agent_resolution
        )
        # See ``vibe task add``: the effective target's placement, once the Agent
        # this edit selects is known.
        _require_cli_target_placement(
            command_target,
            agent=agent_resolution.agent,
            agent_name=agent_name,
        )
        if session_policy == "create_per_run":
            _require_cli_placement_authority(
                scope_key,
                agent=agent_resolution.agent,
                agent_name=agent_name,
            )
        elif session_policy == "create_once" and (
            getattr(args, "create_session", False) or not session_id
        ):
            session_id = _reserve_definition_session(
                agent_name=agent_name,
                agent_id=agent.id if agent else None,
                deliver_key=scope_key,
                workdir=session_workdir,
                help_command="vibe watch update --help",
                require_enabled_agent=expected_enabled_agent_id is not None,
                expected_reference_agent_id=expected_reference_agent_id,
                agent_store=stores.agent_store,
            )
            reserved_session_id = session_id
            session_key = ""
        if session_workdir:
            metadata["session_workdir"] = session_workdir
        else:
            metadata.pop("session_workdir", None)
        session_target, delivery_target = _validate_definition_update_delivery_target(
            session_policy=session_policy,
            session_id=session_id,
            session_key=session_key,
            post_to=post_to,
            deliver_key=deliver_key,
            scope_key=scope_key,
            help_command="vibe watch update --help",
        )

        changes = {
            "name": name,
            "session_id": session_id,
            "session_key": session_key,
            "agent_name": agent_name,
            "session_policy": session_policy,
            "command": command,
            "shell_command": shell_command,
            "prefix": prefix,
            "message": message,
            "cwd": cwd,
            "mode": mode,
            "timeout_seconds": timeout_seconds,
            "lifetime_timeout_seconds": lifetime_timeout_seconds,
            "retry_exit_codes": retry_exit_codes,
            "retry_delay_seconds": retry_delay_seconds,
            "post_to": post_to,
            "deliver_key": deliver_key,
            "metadata": metadata,
        }
        current = {
            "name": watch.name,
            "session_id": watch.session_id,
            "session_key": watch.session_key,
            "agent_name": watch.agent_name,
            "session_policy": watch.session_policy,
            "command": watch.command,
            "shell_command": watch.shell_command,
            "prefix": watch.prefix,
            "message": getattr(watch, "message", None) or watch.prefix,
            "cwd": watch.cwd,
            "mode": watch.mode,
            "timeout_seconds": watch.timeout_seconds,
            "lifetime_timeout_seconds": watch.lifetime_timeout_seconds,
            "retry_exit_codes": watch.retry_exit_codes,
            "retry_delay_seconds": watch.retry_delay_seconds,
            "post_to": watch.post_to,
            "deliver_key": watch.deliver_key,
            "metadata": watch.metadata,
        }
        if changes == current:
            raise TaskCliError(
                "no watch fields were changed",
                code="no_watch_changes",
                hint="Pass at least one field to update, such as --name, --shell, --timeout, --session-id, or --scope-id.",
                help_command="vibe watch update --help",
                details={"watch_id": args.watch_id},
            )

        updated = store.update_watch(
            args.watch_id,
            **changes,
            expected_state=expected_state,
            expected_enabled_agent_id=expected_enabled_agent_id,
            expected_reference_agent_id=expected_reference_agent_id,
            user_context=caller_user_context,
        )
        reserved_session_id = None
        runtime_entry = stores.watch_runtime_store.load().get("watches", {}).get(updated.id)
        warnings = _collect_target_warnings(session_target, delivery_target)
        watch_payload = _watch_mutation_payload(updated, runtime_entry, stores.definition_reader)
        return _definition_payload(watch_payload, warnings=warnings)
    except JobWatchUpdateRefused as exc:
        if reserved_session_id:
            _release_cli_session_reservation(
                reserved_session_id,
                reason="watch update failed before its Session reservation was adopted",
            )
        raise TaskCliError(
            "This Watch waits on a command that is already running, so only its name, message, and lifetime can be changed.",
            code=exc.code,
            hint=f"Its Session, Agent, delivery, and command were fixed when the command was handed over. Change the name, message, or lifetime with `vibe watch update {exc.watch_id}`.",
            help_command="vibe watch update --help",
            details={"watch_id": exc.watch_id},
        ) from exc
    except DefinitionWriteConflict as exc:
        if reserved_session_id:
            _release_cli_session_reservation(
                reserved_session_id,
                reason="watch update failed before its Session reservation was adopted",
            )
        raise _definition_conflict_cli_error(
            exc,
            help_command="vibe watch update --help",
            details={"watch_id": getattr(args, "watch_id", exc.definition_id)},
        ) from exc
    except Exception:
        if reserved_session_id:
            _release_cli_session_reservation(
                reserved_session_id,
                reason="watch update failed before its Session reservation was adopted",
            )
        raise


def cmd_watch_remove(watch_id: str):
    return _control_command("watch.remove", argparse.Namespace(watch_id=watch_id))


def _watch_remove(watch_id: str, invocation: _ServiceInvocation) -> dict:
    stores = invocation.stores
    if not stores.watch_store.remove_watch(watch_id):
        raise _missing_definition_error("watch", watch_id, action="remove", reader=stores.definition_reader)
    return _cli_payload("run_definition", removed_id=watch_id)


def _add_dependency_download_failure(
    items: list[dict],
    error: dict | None,
    *,
    label: str,
    code_prefix: str,
    repair_target: str | None,
    language: str = "en",
    retry_action: str | None = None,
    failure_status: str = "fail",
) -> None:
    error = error or {}
    kind = str(error.get("kind") or "unknown")
    url = str(error.get("url") or i18n_t("doctor.value.selectedDependencyUrl", language))
    attempts = int(error.get("attempts") or 1)
    retry_action = retry_action or (
        i18n_t("doctor.action.repairCommand", language, target=repair_target)
        if repair_target
        else i18n_t("doctor.action.askillManual", language)
    )
    if kind == "http" and error.get("http_status") == 404:
        _add_doctor_item(
            items,
            failure_status,
            i18n_t("doctor.item.dependencyHttp404", language, label=label, url=url),
            i18n_t("doctor.action.dependencyHttp404", language),
            code=f"{code_prefix}_http_404",
            download_kind=kind,
        )
    elif kind == "http":
        status = error.get("http_status") or "error"
        _add_doctor_item(
            items,
            failure_status,
            i18n_t(
                "doctor.item.dependencyHttpErrorRetried"
                if attempts > 1
                else "doctor.item.dependencyHttpError",
                language,
                label=label,
                status=status,
                attempts=attempts,
                url=url,
            ),
            i18n_t("doctor.action.dependencyHttpError", language, retry=retry_action),
            code=f"{code_prefix}_http_error",
            download_kind=kind,
        )
    elif kind == "dns":
        _add_doctor_item(
            items,
            failure_status,
            i18n_t(
                "doctor.item.dependencyDnsFailedRetried"
                if attempts > 1
                else "doctor.item.dependencyDnsFailed",
                language,
                label=label,
                attempts=attempts,
                host=error.get("host") or url,
            ),
            i18n_t("doctor.action.dependencyDnsFailed", language, retry=retry_action),
            code=f"{code_prefix}_dns_failed",
            download_kind=kind,
        )
    elif kind == "tls":
        _add_doctor_item(
            items,
            failure_status,
            i18n_t("doctor.item.dependencyTlsFailed", language, label=label, url=url),
            i18n_t("doctor.action.dependencyTlsFailed", language),
            code=f"{code_prefix}_tls_failed",
            download_kind=kind,
        )
    elif kind in {"timeout", "network"}:
        _add_doctor_item(
            items,
            failure_status,
            i18n_t(
                "doctor.item.dependencyNetworkFailedRetried"
                if attempts > 1
                else "doctor.item.dependencyNetworkFailed",
                language,
                label=label,
                attempts=attempts,
                url=url,
            ),
            i18n_t("doctor.action.dependencyNetworkFailed", language, retry=retry_action),
            code=f"{code_prefix}_{kind}_failed",
            download_kind=kind,
        )
    elif kind in {"permission", "disk", "io"}:
        _add_doctor_item(
            items,
            failure_status,
            i18n_t(
                "doctor.item.dependencyStoreFailed",
                language,
                label=label,
                reason=error.get("message") or i18n_t("doctor.value.unknownError", language),
            ),
            i18n_t("doctor.action.dependencyStoreFailed", language),
            code=f"{code_prefix}_{kind}_failed",
            download_kind=kind,
        )
    else:
        _add_doctor_item(
            items,
            failure_status,
            i18n_t(
                "doctor.item.dependencyUnreachable",
                language,
                label=label,
                reason=error.get("message") or url,
            ),
            i18n_t("doctor.action.dependencyUnreachable", language),
            code=f"{code_prefix}_unreachable",
            download_kind=kind,
        )


def _managed_dependencies_doctor_items(*, language: str = "en", deep: bool = False) -> list[dict]:
    from vibe import api
    from core.dependency_network import probe_url

    labels = {
        "askill": "askill",
        "avault": "avault",
        "model-hub-engine": i18n_t("doctor.value.modelHubEngine", language),
        "tmux": "tmux runtime",
        "git-runtime": "Git Runtime",
        "node": "Node.js",
    }
    repair_targets = {
        "askill": "askill",
        "avault": "avault",
        "model-hub-engine": "model-hub-engine",
        "git-runtime": "git-runtime",
        "tmux": "tmux",
    }
    items: list[dict] = []
    try:
        dependencies = list(api.dependencies_status(offline=True).get("deps") or [])
        from core.git_runtime import git_runtime_status

        if not any(dependency.get("id") == "git-runtime" for dependency in dependencies):
            git_status = git_runtime_status()
            managed_git = git_status.get("managed") or {}
            git_ready = git_status.get("resolution") in {"vendored", "system"}
            dependencies.append(
                {
                    "id": "git-runtime",
                    "required": False,
                    "installed": git_ready,
                    "status": "ready" if git_ready else "missing",
                    "version": git_status.get("version") or managed_git.get("version"),
                    "source": git_status.get("resolution"),
                    "reason": managed_git.get("reason"),
                    "download_error": managed_git.get("download_error"),
                }
            )
    except Exception as exc:  # noqa: BLE001
        _add_doctor_item(
            items,
            "fail",
            i18n_t("doctor.item.dependencyStatusFailed", language, reason=exc),
            i18n_t("doctor.action.dependencyStatusFailed", language),
            code="dependencies.status_failed",
        )
        return items

    for dependency in dependencies:
        dependency_id = str(dependency.get("id") or "")
        if dependency_id == "show-runtime" or dependency_id not in labels:
            continue
        label = labels[dependency_id]
        status = str(dependency.get("status") or "missing")
        ready = bool(dependency.get("installed")) and status == "ready"
        version = dependency.get("version")
        if ready:
            if dependency_id == "git-runtime" and dependency.get("source") == "system":
                _add_doctor_item(
                    items,
                    "pass",
                    i18n_t("doctor.item.gitSystemReady", language),
                    code="dependencies.git-runtime.system_ready",
                )
            else:
                _add_doctor_item(
                    items,
                    "pass",
                    i18n_t(
                        "doctor.item.dependencyReadyVersioned" if version else "doctor.item.dependencyReady",
                        language,
                        label=label,
                        version=version,
                    ),
                    code=f"dependencies.{dependency_id}.ready",
                    dependency_status=None,
                )
            if dependency_id == "avault" and dependency.get("authorization_required"):
                # No repair target: only the user may raise the macOS dialog.
                _add_doctor_item(
                    items,
                    "warn",
                    i18n_t("doctor.item.avaultAuthorizationRequired", language),
                    i18n_t("doctor.action.avaultAuthorizationRequired", language),
                    code="dependencies.avault.authorization_required",
                )
            continue

        required = bool(dependency.get("required"))
        severity = "fail" if required else "warn"
        if dependency_id == "node":
            _add_doctor_item(
                items,
                severity,
                i18n_t("doctor.item.nodeNotReady", language, label=label),
                i18n_t("doctor.action.nodeNotReady", language),
                code="dependencies.node.not_ready",
            )
            continue

        dependency_reason = str(dependency.get("reason") or "")
        if status == "unsupported" or dependency_reason.endswith("_platform_unsupported"):
            _add_doctor_item(
                items,
                severity,
                i18n_t("doctor.item.dependencyPlatformUnsupported", language, label=label),
                i18n_t("doctor.action.dependencyPlatformUnsupported", language),
                code=f"dependencies.{dependency_id}.platform_unsupported",
                dependency_status=None,
            )
            continue

        repair_target: str | None = repair_targets[dependency_id]
        if dependency_id == "askill" and not api.askill_auto_install_supported():
            repair_target = None
        retry_action = (
            i18n_t("doctor.action.repairCommand", language, target=repair_target)
            if repair_target
            else i18n_t("doctor.action.askillManual", language)
        )
        probe = None
        if deep and dependency_id == "tmux":
            from core.tmux_runtime import TmuxRuntimeManager

            probe = TmuxRuntimeManager().probe_archive_reachability()
        elif deep and dependency_id == "model-hub-engine":
            from vibe.model_hub_runtime.installer import EngineRuntimeManager

            probe = EngineRuntimeManager().probe_archive_reachability()
        elif deep and dependency_id == "git-runtime":
            from core.git_runtime import GitRuntimeManager

            probe = GitRuntimeManager().probe_archive_reachability()

        probe_reason = str((probe or {}).get("reason") or "")
        if probe_reason.endswith("_archive_url_unsupported"):
            _add_doctor_item(
                items,
                severity,
                i18n_t(
                    "doctor.item.dependencyArchiveUrlUnsupported",
                    language,
                    label=label,
                    url=probe.get("url") or i18n_t("doctor.value.unknown", language),
                ),
                i18n_t("doctor.action.dependencyArchiveUrlUnsupported", language),
                code=f"dependencies.{dependency_id}.archive_url_unsupported",
            )
            continue

        _add_doctor_item(
            items,
            severity,
            i18n_t("doctor.item.dependencyNotReady", language, label=label),
            i18n_t("doctor.action.dependencyNotReady", language, retry=retry_action),
            code=f"dependencies.{dependency_id}.not_ready",
            repair_target=repair_target,
            repair_risk="low",
            dependency_status=status,
        )
        if not deep:
            continue

        if dependency_id in {"askill", "avault"}:
            url = api.askill_download_url() if dependency_id == "askill" else api.avault_download_url()
            probe = (
                probe_url(url, user_agent=f"avibe-{dependency_id}-doctor")
                if url
                else {"ok": False, "checked": False, "reason": f"{dependency_id}_platform_unsupported"}
            )
        elif dependency_id == "tmux" and probe is None:
            from core.tmux_runtime import TmuxRuntimeManager

            probe = TmuxRuntimeManager().probe_archive_reachability()
        elif dependency_id == "git-runtime" and probe is None:
            from core.git_runtime import GitRuntimeManager

            probe = GitRuntimeManager().probe_archive_reachability()

        if probe.get("ok"):
            _add_doctor_item(
                items,
                "pass",
                i18n_t("doctor.item.dependencyReachable", language, label=label, url=probe.get("url")),
                code=f"dependencies.{dependency_id}.reachable",
            )
        elif not probe.get("checked") and probe.get("reason") == "dependency_probe_unsupported":
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.dependencyProbeUnsupported", language, label=label),
                i18n_t("doctor.action.dependencyProbeUnsupported", language, retry=retry_action),
                code=f"dependencies.{dependency_id}.probe_unsupported",
            )
        elif probe.get("download_error"):
            _add_dependency_download_failure(
                items,
                probe.get("download_error"),
                label=label,
                code_prefix=f"dependencies.{dependency_id}.download",
                repair_target=repair_target,
                language=language,
                retry_action=retry_action,
                failure_status=severity,
            )
        elif not probe.get("checked"):
            _add_doctor_item(
                items,
                severity,
                i18n_t(
                    "doctor.item.dependencyProbeUnavailable",
                    language,
                    label=label,
                ),
                i18n_t("doctor.action.dependencyProbeUnavailable", language),
                code=f"dependencies.{dependency_id}.probe_unavailable",
                probe_reason=probe.get("reason"),
            )
    return items


def _show_runtime_install(payload: dict) -> dict:
    install = payload.get("install")
    return install if isinstance(install, dict) else {}


def _show_runtime_doctor_items(*, language: str = "en", deep: bool = False) -> list[dict]:
    from core.show_runtime import ShowRuntimeManager

    items: list[dict] = []
    try:
        manager = ShowRuntimeManager(offline=True if not deep else None)
        status = manager.status()
    except Exception as exc:  # noqa: BLE001
        _add_doctor_item(
            items,
            "fail",
            i18n_t("doctor.item.showRuntimeStatusFailed", language, reason=exc),
            i18n_t("doctor.action.showRuntimeStatusFailed", language),
            code="show_runtime.status_failed",
        )
        return items

    try:
        archive_cache = manager.archive_cache_status()
    except Exception:  # noqa: BLE001
        archive_cache = None
    archive_skipped_reason = str((archive_cache or {}).get("skipped_reason") or "")
    if archive_cache and archive_skipped_reason == "archive_inspection_failed":
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.archiveCacheSkipped", language),
            i18n_t("doctor.action.archiveCacheSkippedInspection", language),
            code="show_runtime.archive_cache_skipped",
            archive_cache_skip_reason=archive_skipped_reason,
        )
    elif archive_cache and archive_skipped_reason:
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.archiveCacheSkipped", language),
            i18n_t("doctor.action.archiveCacheSkipped", language),
            code="show_runtime.archive_cache_skipped",
            archive_cache_skip_reason=archive_skipped_reason,
        )
    elif archive_cache and int(archive_cache.get("candidate_count") or 0) > 0:
        _add_doctor_item(
            items,
            "warn",
            i18n_t(
                "doctor.item.archiveCacheReclaimable",
                language,
                count=int(archive_cache.get("candidate_count") or 0),
                size=_format_byte_size(int(archive_cache.get("candidate_bytes") or 0)),
            ),
            i18n_t("doctor.action.archiveCacheReclaimable", language),
            code="show_runtime.archive_cache_reclaimable",
        )
    elif archive_cache is not None:
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.archiveCacheClean", language),
            code="show_runtime.archive_cache_clean",
        )

    install = _show_runtime_install(status)
    if (
        install.get("state") == "failed"
        and status.get("reason") == "runtime_install_inspection_failed"
    ):
        inspection = (
            status.get("inspection_error")
            if isinstance(status.get("inspection_error"), dict)
            else {}
        )
        _add_doctor_item(
            items,
            "fail",
            i18n_t(
                "doctor.item.showRuntimeStatusFailed",
                language,
                reason=inspection.get("message") or status.get("reason"),
            ),
            i18n_t("doctor.action.showRuntimeStatusFailed", language),
            code="show_runtime.status_failed",
            status_reason=status.get("reason"),
        )
        return items
    installed = install.get("state") == "installed"
    provider = str(status.get("provider") or "unknown")
    display_provider = _doctor_display_value(provider, "show_runtime_provider", language)
    current_platform = status.get("platform") or i18n_t("doctor.value.currentPlatform", language)
    explicit_command = status.get("explicit_command")
    if explicit_command:
        if installed:
            _add_doctor_item(
                items,
                "pass",
                i18n_t("doctor.item.explicitCommandAvailable", language, command=explicit_command),
            )
        else:
            _add_doctor_item(
                items,
                "fail",
                i18n_t("doctor.item.explicitCommandMissing", language, command=explicit_command),
                i18n_t("doctor.action.explicitCommandMissing", language),
                code="show_runtime.explicit_command_missing",
            )
        return items

    node_available = bool(status.get("node_available"))
    node_supported = status.get("node_supported") is not False

    manifest = status.get("manifest") if isinstance(status.get("manifest"), dict) else None
    archive = status.get("archive") if isinstance(status.get("archive"), dict) else None
    archive_url = str((archive or {}).get("url") or "")
    archive_scheme = urllib.parse.urlparse(archive_url).scheme
    archive_scheme_supported = not archive_url or archive_scheme in {"https", "file"}
    legacy_archive = "github.com/avibe-bot/vibe-show-runtime/releases/latest/download/" in archive_url
    provider_repairable = True

    if provider == "manifest-cache":
        if not manifest:
            provider_repairable = False
            _add_doctor_item(
                items,
                "fail",
                i18n_t("doctor.item.manifestMissing", language),
                i18n_t("doctor.action.manifestMissing", language),
                code="show_runtime.manifest_missing",
            )
        elif not archive:
            provider_repairable = False
            _add_doctor_item(
                items,
                "fail",
                i18n_t(
                    "doctor.item.manifestPlatformUnsupported",
                    language,
                    platform=current_platform,
                ),
                i18n_t("doctor.action.manifestPlatformUnsupported", language),
                code="show_runtime.platform_unsupported",
            )
        else:
            _add_doctor_item(
                items,
                "pass",
                i18n_t(
                    "doctor.item.manifestReady",
                    language,
                    name=archive.get("name"),
                    url=archive_url,
                ),
                code="show_runtime.manifest_ready",
            )
    elif provider == "archive":
        if legacy_archive:
            provider_repairable = False
            _add_doctor_item(
                items,
                "fail",
                i18n_t("doctor.item.legacyArchiveProvider", language, url=archive_url),
                i18n_t("doctor.action.legacyArchiveProvider", language),
                code="show_runtime.legacy_archive_provider",
            )
        else:
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.unpinnedArchiveProvider", language),
                i18n_t("doctor.action.unpinnedArchiveProvider", language),
                code="show_runtime.unpinned_archive_provider",
            )
    elif provider == "npm":
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.developmentProvider", language, provider=display_provider),
            i18n_t("doctor.action.developmentProvider", language),
            code="show_runtime.development_provider",
            show_runtime_provider=provider,
        )
    else:
        provider_repairable = False
        _add_doctor_item(
            items,
            "fail",
            i18n_t("doctor.item.providerUnsupported", language, provider=display_provider),
            i18n_t("doctor.action.providerUnsupported", language),
            code="show_runtime.provider_unsupported",
            show_runtime_provider=provider,
        )

    if installed:
        _add_doctor_item(
            items,
            "pass",
            i18n_t(
                "doctor.item.showRuntimeInstalled",
                language,
                platform=current_platform,
            ),
            code="show_runtime.installed",
        )
        return items

    show_runtime_repairable = provider_repairable and node_available and node_supported and archive_scheme_supported
    show_runtime_retry_action = (
        i18n_t("doctor.action.showRuntimeRepair", language)
        if show_runtime_repairable
        else i18n_t("doctor.action.showRuntimeRetry", language)
    )
    _add_doctor_item(
        items,
        "fail",
        i18n_t(
            "doctor.item.showRuntimeNotReady",
            language,
            platform=current_platform,
        ),
        (
            i18n_t("doctor.action.showRuntimeRepair", language)
            if show_runtime_repairable
            else i18n_t("doctor.action.showRuntimeRetry", language)
        ),
        code="show_runtime.not_ready",
        repair_target="show-runtime" if show_runtime_repairable else None,
        repair_risk="low",
    )

    if not archive:
        return items
    if not deep:
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.archiveProbeSkipped", language),
            i18n_t("doctor.action.archiveProbeSkipped", language),
            code="show_runtime.archive_probe_skipped",
        )
        return items

    probe = manager.probe_archive_reachability()
    probe_reason = str(probe.get("reason") or "")
    if probe.get("ok"):
        target = probe.get("url") or probe.get("path") or (archive or {}).get("name")
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.archiveReachable", language, target=target),
            code="show_runtime.archive_reachable",
        )
    elif probe_reason == "runtime_archive_probe_unsupported":
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.archiveProbeUnsupported", language),
            i18n_t("doctor.action.archiveProbeUnsupported", language, retry=show_runtime_retry_action),
            code="show_runtime.archive_probe_unsupported",
        )
    elif probe.get("download_error"):
        is_manifest_failure = probe_reason.startswith("runtime_manifest_")
        _add_dependency_download_failure(
            items,
            probe.get("download_error"),
            label=i18n_t(
                "doctor.value.showRuntimeManifest" if is_manifest_failure else "doctor.value.showRuntimeArchive",
                language,
            ),
            code_prefix="show_runtime.manifest" if is_manifest_failure else "show_runtime.archive",
            repair_target="show-runtime" if show_runtime_repairable else None,
            language=language,
            retry_action=show_runtime_retry_action,
        )
    elif probe_reason == "runtime_archive_url_unsupported":
        _add_doctor_item(
            items,
            "fail",
            i18n_t(
                "doctor.item.archiveUrlUnsupported",
                language,
                url=probe.get("url") or (archive or {}).get("url"),
            ),
            i18n_t("doctor.action.archiveUrlUnsupported", language),
            code="show_runtime.archive_url_unsupported",
        )
    elif probe_reason.startswith("runtime_manifest_"):
        _add_doctor_item(
            items,
            "fail",
            i18n_t("doctor.item.manifestUnavailable", language),
            i18n_t("doctor.action.manifestUnavailable", language),
            code="show_runtime.manifest_unavailable",
            probe_reason=probe_reason,
        )
    elif probe_reason == "runtime_platform_unsupported":
        _add_doctor_item(
            items,
            "fail",
            i18n_t(
                "doctor.item.manifestPlatformUnsupported",
                language,
                platform=current_platform,
            ),
            i18n_t("doctor.action.showRuntimePlatformUnsupported", language),
            code="show_runtime.platform_unsupported",
        )
    else:
        _add_doctor_item(
            items,
            "fail",
            i18n_t(
                "doctor.item.archiveCheckFailed",
                language,
            ),
            i18n_t(
                "doctor.action.archiveCheckFailed",
                language,
                retry=show_runtime_retry_action,
            ),
            code="show_runtime.archive_check_failed",
            probe_reason=probe_reason,
        )
    return items


def _macos_login_session_doctor_items(*, language: str = "en") -> list[dict]:
    from vibe import api, runtime

    if platform.system() != "Darwin":
        return []
    owner_pid = runtime.resolve_service_owner_pid(include_starting=False)
    if owner_pid:
        state = api.macos_login_session_state(service_pid=owner_pid)
    else:
        return [{
            "status": "pass",
            "code": "login_session_local_fallback",
            "message": i18n_t("doctor.item.loginSessionLocalFallback", language),
        }]
    if state == "stale_login_session":
        return [{
            "status": "fail",
            "code": "stale_login_session",
            "message": i18n_t("doctor.item.staleLoginSession", language),
            "action": i18n_t("doctor.action.staleLoginSession", language),
        }]
    if state == "no_gui_session":
        return [{
            "status": "pass",
            "code": "no_gui_session",
            "message": i18n_t("doctor.item.noGuiSession", language),
        }]
    if state == "outside_gui_session":
        return [{
            "status": "warn",
            "code": "outside_gui_session",
            "message": i18n_t("doctor.item.outsideGuiSession", language),
            "action": i18n_t("doctor.action.outsideGuiSession", language),
        }]
    if state == "unknown":
        return [{
            "status": "warn",
            "code": "login_session_unknown",
            "message": i18n_t("doctor.item.loginSessionUnknown", language),
        }]
    return [{
        "status": "pass",
        "code": "login_session_healthy",
        "message": i18n_t("doctor.item.loginSessionHealthy", language),
    }]


def _doctor(*, deep: bool = False, language: str = "en"):
    """Run diagnostic checks and return results in UI-compatible format.

    The report is rendered in ``language``: English for the CLI, the configured
    UI language for the Web doctor panel, which passes it explicitly.

    Returns:
        {
            "mode": "deep|fast",
            "groups": [{"name": "...", "items": [{"status": "pass|warn|fail", "message": "...", "action": "..."}]}],
            "summary": {"pass": 0, "warn": 0, "fail": 0},
            "ok": bool
        }
    """
    from config.v2_config import V2Config
    from vibe import api

    groups = []
    summary = {"pass": 0, "warn": 0, "fail": 0}

    home_items = _home_migration_items(language=language)
    for item in home_items:
        status = item.get("status")
        if status in summary:
            summary[status] += 1
    groups.append({"name": i18n_t("doctor.group.runtimeHome", language), "items": home_items})

    # Configuration Group
    config_items = []
    config_path = paths.get_config_path()

    if config_path.exists():
        _add_doctor_item(
            config_items,
            "pass",
            i18n_t("doctor.item.configFound", language, path=config_path),
        )
        summary["pass"] += 1
    else:
        _add_doctor_item(
            config_items,
            "fail",
            i18n_t("doctor.item.configMissing", language),
            i18n_t("doctor.action.configMissing", language),
        )
        summary["fail"] += 1

    config = None
    try:
        config = V2Config.load(config_path)
        if config.load_warnings:
            recovery_notice = api.config_recovery_notice(config)
            if recovery_notice:
                recovery_language = getattr(config, "language", language) or language
                _add_doctor_item(
                    config_items,
                    "warn",
                    i18n_t("doctor.item.configRecovery", recovery_language),
                    i18n_t("doctor.action.configRecovery", recovery_language),
                    code="config.recovery",
                )
                summary["warn"] += 1
        else:
            _add_doctor_item(
                config_items,
                "pass",
                i18n_t("doctor.item.configLoaded", language),
            )
            summary["pass"] += 1
    except Exception as exc:
        _add_doctor_item(
            config_items,
            "fail",
            i18n_t("doctor.item.configLoadFailed", language, reason=exc),
            i18n_t("doctor.action.configLoadFailed", language),
        )
        summary["fail"] += 1

    groups.append({"name": i18n_t("doctor.group.configuration", language), "items": config_items})

    remote_access_items = []
    if config is None:
        _add_doctor_item(
            remote_access_items,
            "warn",
            i18n_t("doctor.item.remoteConfigMissing", language),
        )
    elif not config.remote_access.vibe_cloud.enabled:
        _add_doctor_item(remote_access_items, "pass", i18n_t("doctor.item.remoteDisabled", language))
    else:
        from vibe import remote_access

        remote_status = remote_access.status(config)
        if not remote_status.get("running"):
            _add_doctor_item(
                remote_access_items,
                "fail",
                i18n_t("doctor.item.remoteNotRunning", language),
                i18n_t("doctor.action.remoteNotRunning", language),
            )
        else:
            _add_doctor_item(remote_access_items, "pass", i18n_t("doctor.item.remoteRunning", language))

        quality = remote_status.get("tunnel_quality")
        if not isinstance(quality, dict):
            _add_doctor_item(
                remote_access_items,
                "warn",
                i18n_t("doctor.item.tunnelQualityUnavailable", language),
                i18n_t("doctor.action.tunnelQualityUnavailable", language),
            )
        else:
            state = str(quality.get("state") or "unknown")
            grade = str(quality.get("grade") or "unknown")
            protocol = str(quality.get("protocol") or "unknown")
            display_state = _doctor_tunnel_display_value(state, "state", language)
            display_grade = _doctor_tunnel_display_value(grade, "grade", language)
            display_protocol = _doctor_tunnel_display_value(protocol, "protocol", language)
            quality_details = {
                "tunnel_state": state,
                "tunnel_grade": grade,
                "tunnel_protocol": protocol,
            }
            try:
                sampled_at = datetime.fromisoformat(str(quality.get("sampled_at") or "").replace("Z", "+00:00"))
                quality_stale = time.time() - sampled_at.timestamp() > 150
            except (TypeError, ValueError):
                quality_stale = True
            if quality_stale:
                _add_doctor_item(
                    remote_access_items,
                    "warn",
                    i18n_t("doctor.item.tunnelQualityStale", language),
                    i18n_t("doctor.action.tunnelQualityStale", language),
                )
            else:
                rtt = quality.get("rtt_ms") if isinstance(quality.get("rtt_ms"), dict) else None
                request_path = (
                    quality.get("request_path")
                    if isinstance(quality.get("request_path"), dict)
                    else None
                )
                request_latency = (
                    request_path.get("latency_ms")
                    if remote_access.tunnel_quality.request_path_has_usable_latency(request_path)
                    else None
                )
                request_path_unavailable = bool(
                    request_path
                    and request_path.get("confidence") != "low"
                    and (
                        request_path.get("status") == "unavailable"
                        or int(request_path.get("success_count") or 0) == 0
                    )
                )
                quality_status = "pass" if state == "healthy" and grade in {"good", "fair", "unknown"} else "warn"
                if request_path_unavailable or (
                    state == "degraded" and int(quality.get("ha_connections") or 0) == 0
                ):
                    quality_status = "fail"
                if request_path_unavailable:
                    _add_doctor_item(
                        remote_access_items,
                        quality_status,
                        i18n_t(
                            "doctor.item.tunnelQualityRequestsUnavailable",
                            language,
                            state=display_state,
                            grade=display_grade,
                            succeeded=int(request_path.get("success_count") or 0),
                            samples=int(request_path.get("sample_count") or 0),
                            protocol=display_protocol,
                        ),
                        i18n_t("doctor.action.tunnelQualityWarn", language)
                        if quality_status == "warn"
                        else None,
                        **quality_details,
                    )
                elif request_latency is not None:
                    slow_rate = request_path.get("slow_request_rate") or {}
                    _add_doctor_item(
                        remote_access_items,
                        quality_status,
                        i18n_t(
                            "doctor.item.tunnelQualityLatency",
                            language,
                            state=display_state,
                            grade=display_grade,
                            p95=request_latency.get("p95"),
                            p99=request_latency.get("p99"),
                            slow_rate=round(float(slow_rate.get("over_1000_ms") or 0) * 100),
                            protocol=display_protocol,
                        ),
                        i18n_t("doctor.action.tunnelQualityWarn", language)
                        if quality_status == "warn"
                        else None,
                        **quality_details,
                    )
                elif rtt is None:
                    _add_doctor_item(
                        remote_access_items,
                        quality_status,
                        i18n_t(
                            "doctor.item.tunnelQualityRttUnavailable",
                            language,
                            state=display_state,
                            protocol=display_protocol,
                        ),
                        i18n_t("doctor.action.tunnelQualityWarn", language)
                        if quality_status == "warn"
                        else None,
                        **quality_details,
                    )
                else:
                    _add_doctor_item(
                        remote_access_items,
                        quality_status,
                        i18n_t(
                            "doctor.item.tunnelQualityRtt",
                            language,
                            state=display_state,
                            grade=display_grade,
                            median=rtt.get("median"),
                            maximum=rtt.get("max"),
                        ),
                        i18n_t("doctor.action.tunnelQualityWarn", language)
                        if quality_status == "warn"
                        else None,
                        **quality_details,
                    )

    for item in remote_access_items:
        item_status = item.get("status")
        if item_status in summary:
            summary[item_status] += 1
    groups.append({"name": i18n_t("doctor.group.remoteAccess", language), "items": remote_access_items})

    # Slack Group
    slack_items = []
    if config:
        try:
            config.slack.validate()
            _add_doctor_item(slack_items, "pass", i18n_t("doctor.item.slackTokenValid", language))
            summary["pass"] += 1

            # Check if tokens are actually set
            if config.slack.bot_token:
                _add_doctor_item(slack_items, "pass", i18n_t("doctor.item.slackBotConfigured", language))
                summary["pass"] += 1
            else:
                _add_doctor_item(
                    slack_items,
                    "warn",
                    i18n_t("doctor.item.slackBotMissing", language),
                    i18n_t("doctor.action.slackBotMissing", language),
                )
                summary["warn"] += 1

            if config.slack.app_token:
                _add_doctor_item(slack_items, "pass", i18n_t("doctor.item.slackAppConfigured", language))
                summary["pass"] += 1
            else:
                _add_doctor_item(
                    slack_items,
                    "warn",
                    i18n_t("doctor.item.slackAppMissing", language),
                    i18n_t("doctor.action.slackAppMissing", language),
                )
                summary["warn"] += 1

        except Exception as exc:
            _add_doctor_item(
                slack_items,
                "fail",
                i18n_t("doctor.item.slackValidationFailed", language, reason=exc),
                i18n_t("doctor.action.slackValidationFailed", language),
            )
            summary["fail"] += 1
    else:
        _add_doctor_item(slack_items, "fail", i18n_t("doctor.item.slackConfigMissing", language))
        summary["fail"] += 1

    groups.append({"name": i18n_t("doctor.group.slack", language), "items": slack_items})

    # Agent Backends Group
    agent_items = []
    if config:
        for backend in NATIVE_CLI_BACKENDS:
            backend_config = getattr(config.agents, backend)
            label = display_name_for_backend(backend)
            if backend_config.enabled:
                cli_path = backend_config.cli_path
                detection = api.detect_cli(
                    cli_path or (api.default_cli_for_backend(backend) or backend),
                    backend,
                )
                found_path = detection.get("path")
                if detection.get("status") == "ok":
                    _add_doctor_item(
                        agent_items,
                        "pass",
                        i18n_t("doctor.item.agentCliFound", language, agent=label, path=found_path),
                    )
                    summary["pass"] += 1
                else:
                    _add_doctor_item(
                        agent_items,
                        "warn",
                        i18n_t("doctor.item.agentCliUnhealthy" if detection.get("found") else "doctor.item.agentCliMissing", language, agent=label, path=cli_path),
                        i18n_t("doctor.action.agentCliMissing", language, agent=label),
                    )
                    summary["warn"] += 1
            else:
                _add_doctor_item(agent_items, "pass", i18n_t("doctor.item.agentDisabled", language, agent=label))
                summary["pass"] += 1

        # Default Agent check
        default_agent_name = None
        store = None
        try:
            store = _agent_store()
            default_agent = store.get_default_agent()
            default_agent_name = default_agent.name if default_agent else None
        except Exception:
            default_agent_name = None
        finally:
            if store is not None:
                store.close()
        _add_doctor_item(
            agent_items,
            "pass",
            i18n_t(
                "doctor.item.defaultAgent",
                language,
                agent=default_agent_name or i18n_t("doctor.value.notConfigured", language),
            ),
        )
        summary["pass"] += 1
    else:
        _add_doctor_item(agent_items, "fail", i18n_t("doctor.item.agentConfigMissing", language))
        summary["fail"] += 1

    groups.append({"name": i18n_t("doctor.group.agentBackends", language), "items": agent_items})

    # Runtime Group
    runtime_items = []
    if config:
        cwd = config.runtime.default_cwd
        if cwd and os.path.isdir(cwd):
            _add_doctor_item(runtime_items, "pass", i18n_t("doctor.item.workingDirectory", language, path=cwd))
            summary["pass"] += 1
        else:
            _add_doctor_item(
                runtime_items,
                "warn",
                i18n_t("doctor.item.workingDirectoryMissing", language, path=cwd),
                i18n_t("doctor.action.workingDirectoryMissing", language),
            )
            summary["warn"] += 1

        _add_doctor_item(
            runtime_items,
            "pass",
            i18n_t("doctor.item.logLevel", language, level=config.runtime.log_level),
        )
        summary["pass"] += 1

    # Check log file
    log_path = paths.get_logs_dir() / "vibe_remote.log"
    if log_path.exists():
        _add_doctor_item(runtime_items, "pass", i18n_t("doctor.item.logFile", language, path=log_path))
        summary["pass"] += 1
    else:
        _add_doctor_item(runtime_items, "pass", i18n_t("doctor.item.logFilePending", language))
        summary["pass"] += 1

    for item in [
        *_service_lifecycle_items(language=language, detect_extra_processes=deep),
        *_service_install_family_items(language=language, detect_extra_processes=deep),
        *_service_generation_items(language=language),
        *_restart_state_items(language=language),
        *_runtime_architecture_items(language=language),
        *_macos_login_session_doctor_items(language=language),
        *_show_git_checkpoint_items(language=language),
        *_scheduled_task_weekday_items(language=language),
    ]:
        runtime_items.append(item)
        status = item.get("status")
        if status in summary:
            summary[status] += 1

    groups.append({"name": i18n_t("doctor.group.runtime", language), "items": runtime_items})

    dependency_items = [
        *_managed_dependencies_doctor_items(language=language, deep=deep),
        *_show_runtime_doctor_items(language=language, deep=deep),
    ]
    for item in dependency_items:
        status = item.get("status")
        if status in summary:
            summary[status] += 1
    groups.append({"name": i18n_t("doctor.group.dependencies", language), "items": dependency_items})

    local_cli_items = [*_stable_launcher_items(language=language), *_local_cli_installation_items(language=language)]
    for item in local_cli_items:
        status = item.get("status")
        if status in summary:
            summary[status] += 1
    groups.append({"name": i18n_t("doctor.group.localCliInstallation", language), "items": local_cli_items})

    # Calculate overall status
    ok = summary["fail"] == 0

    result = {
        "mode": "deep" if deep else "fast",
        "groups": groups,
        "summary": summary,
        "ok": ok,
    }

    _write_json(paths.get_runtime_doctor_path(), result)
    return result


def _add_doctor_item(
    items: list[dict],
    status: str,
    message: str,
    action: str | None = None,
    *,
    code: str | None = None,
    repair_target: str | None = None,
    repair_risk: str | None = None,
    **details: object,
) -> None:
    item = {"status": status, "message": message}
    if code:
        item["code"] = code
    if action:
        item["action"] = action
    if repair_target:
        item["repairable"] = True
        item["repair"] = {
            "target": repair_target,
            "command": f"vibe doctor repair {repair_target}",
            "risk": repair_risk or "medium",
        }
    item.update({key: value for key, value in details.items() if value is not None})
    items.append(item)


def _path_entries_for_executable(name: str) -> list[Path]:
    candidates: list[Path] = []
    seen: set[str] = set()
    suffixes = [""]
    if sys.platform == "win32":
        suffixes = [".exe", ".cmd", ".bat", ""]

    for directory in os.get_exec_path():
        if not directory:
            continue
        for suffix in suffixes:
            candidate = (Path(directory) / f"{name}{suffix}").expanduser()
            try:
                resolved = candidate.resolve()
            except OSError:
                resolved = candidate.absolute()
            key = str(resolved)
            if key in seen or not candidate.exists():
                continue
            seen.add(key)
            candidates.append(resolved)
    return candidates


def _uv_tool_site_packages_for_vibe(vibe_path: Path) -> list[Path]:
    from vibe.upgrade import _launcher_generation, atomic_uv_install_root

    tool_roots: list[Path] = []
    seen_roots: set[str] = set()

    def add_tool_root(tool_root: Path) -> None:
        try:
            resolved = tool_root.expanduser().resolve()
        except OSError:
            resolved = tool_root.expanduser().absolute()
        key = str(resolved)
        if key not in seen_roots:
            seen_roots.add(key)
            tool_roots.append(resolved)

    # Atomic upgrades keep each validated uv environment in a durable
    # generation directory and switch only the stable PATH launcher.  Resolve
    # that generation directly so doctor inspects the active candidate just as
    # it inspects a conventional ``~/.local/share/uv/tools/<package>`` root.
    generation_root = atomic_uv_install_root().expanduser().resolve()
    generation = _launcher_generation(vibe_path, generation_root)
    if generation:
        for tools_dir in (generation / "uv" / "tools", generation / "tools"):
            for package_name in UV_TOOL_PACKAGE_NAMES:
                add_tool_root(tools_dir / package_name)

    parts = vibe_path.parts
    try:
        tools_index = parts.index("tools")
    except ValueError:
        pass
    else:
        if tools_index + 1 < len(parts) and parts[tools_index + 1] in UV_TOOL_PACKAGE_NAMES:
            add_tool_root(Path(*parts[: tools_index + 2]))

    uv_bin_dir = _uv_tool_dir(bin_dir=True)
    if uv_bin_dir is not None and _path_is_relative_to(vibe_path, uv_bin_dir):
        uv_tools_dir = _uv_tool_dir(bin_dir=False)
        if uv_tools_dir is not None:
            for package_name in UV_TOOL_PACKAGE_NAMES:
                add_tool_root(uv_tools_dir / package_name)

    site_packages_dirs: list[Path] = []
    for tool_root in tool_roots:
        site_packages_dirs.extend(_site_packages_dirs_for_tool_root(tool_root))
    return site_packages_dirs


def _site_packages_dirs_for_tool_root(tool_root: Path) -> list[Path]:
    candidates: list[Path] = []
    posix_lib_dir = tool_root / "lib"
    if posix_lib_dir.exists():
        candidates.extend(sorted(posix_lib_dir.glob("python*/site-packages")))

    windows_site_packages = tool_root / "Lib" / "site-packages"
    if windows_site_packages.exists():
        candidates.append(windows_site_packages)

    return candidates


def _uv_tool_dir(*, bin_dir: bool) -> Path | None:
    uv_path = shutil.which("uv")
    if not uv_path:
        return None
    command = [uv_path, "tool", "dir"]
    if bin_dir:
        command.append("--bin")
    try:
        result = subprocess.run(
            command,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = result.stdout.strip()
    if not output:
        return None
    return Path(output).expanduser()


def _path_is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.expanduser().resolve())
    except (OSError, ValueError):
        try:
            path.absolute().relative_to(parent.expanduser().absolute())
        except ValueError:
            return False
    return True


def _is_uv_tool_editable(site_packages: Path) -> bool:
    editable_patterns = ("_editable*_avibe_os*.pth", "_editable*_vibe_remote*.pth")
    if any(list(site_packages.glob(pattern)) for pattern in editable_patterns):
        return True
    for dist_info_pattern in ("avibe_os-*.dist-info/direct_url.json", "vibe_remote-*.dist-info/direct_url.json"):
        for direct_url in site_packages.glob(dist_info_pattern):
            try:
                payload = json.loads(direct_url.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if payload.get("dir_info", {}).get("editable") is True:
                return True
    return False


def _available_alembic_revisions(alembic_versions_dir: Path) -> set[str]:
    revisions: set[str] = set()
    if not alembic_versions_dir.exists():
        return revisions
    for migration in alembic_versions_dir.glob("*.py"):
        name = migration.name
        if name == "__init__.py":
            continue
        revision = name.split("_", 2)
        if len(revision) >= 2:
            revisions.add("_".join(revision[:2]))
    return revisions


def _current_sqlite_revision() -> str | None:
    from contextlib import closing

    db_path = paths.get_sqlite_state_path().expanduser().absolute()
    try:
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as conn:
            row = conn.execute("select version_num from alembic_version").fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    return str(row[0])


def _describe_launcher_selections(selections: list, language: str = "en") -> str:
    unknown = i18n_t("doctor.value.unknown", language)
    return "; ".join(
        f"{selection.launcher} -> {selection.version or unknown} ({selection.generation})"
        for selection in selections
    )


def _stable_launcher_items(*, language: str = "en") -> list[dict]:
    """Fail when two discoverable stable launchers select different installs."""
    from vibe.upgrade import newest_launcher_selection, stable_launcher_selections, top_ranked_selections

    items: list[dict] = []
    selections = stable_launcher_selections()
    if len(selections) < 2:
        return items
    unknown = i18n_t("doctor.value.unknown", language)
    if len({selection.generation for selection in selections}) == 1:
        _add_doctor_item(
            items,
            "pass",
            i18n_t(
                "doctor.item.launchersInStep",
                language,
                count=len(selections),
                version=selections[0].version or unknown,
            ),
            code="installation.stable_launchers",
        )
        return items
    target = newest_launcher_selection(selections)
    _add_doctor_item(
        items,
        "fail",
        i18n_t(
            "doctor.item.splitLaunchers",
            language,
            launchers=_describe_launcher_selections(selections, language),
        ),
        i18n_t(
            "doctor.action.splitLaunchersTied",
            language,
            launchers=_describe_launcher_selections(top_ranked_selections(selections), language),
        )
        if target is None
        else i18n_t(
            "doctor.action.splitLaunchers",
            language,
            repairCommand=_launcher_command(target.launcher, *STABLE_LAUNCHER_REPAIR_ARGS),
            version=target.version or unknown,
        ),
        code="installation.split_launchers",
        # Tied installs leave the repair nothing to choose, so doctor does not offer it.
        repair_target=None if target is None else "stable-launchers",
        repair_risk="low",
        launchers=[
            {
                "path": str(selection.launcher),
                "version": selection.version,
                "generation": str(selection.generation),
            }
            for selection in selections
        ],
    )
    return items


def _local_cli_installation_items(*, language: str = "en") -> list[dict]:
    from core.install_integrity import verify_site_packages

    items: list[dict] = []

    vibe_paths = _path_entries_for_executable("vibe")
    preferred_vibe = (Path.home() / ".local" / "bin" / "vibe").expanduser()
    active_vibe_path: Path | None = None
    if not vibe_paths:
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.cliMissing", language),
            i18n_t("doctor.action.cliMissing", language),
        )
    else:
        first_vibe = vibe_paths[0]
        active_vibe_path = first_vibe
        try:
            preferred_resolved = preferred_vibe.resolve()
        except OSError:
            preferred_resolved = preferred_vibe
        if preferred_vibe.exists() and first_vibe != preferred_resolved:
            _add_doctor_item(
                items,
                "warn",
                i18n_t(
                    "doctor.item.cliPathPrecedence",
                    language,
                    active=first_vibe,
                    preferred=preferred_resolved,
                ),
                i18n_t("doctor.action.cliPathPrecedence", language),
            )
        else:
            _add_doctor_item(items, "pass", i18n_t("doctor.item.cliPath", language, path=first_vibe))

    site_packages_dirs = _uv_tool_site_packages_for_vibe(active_vibe_path) if active_vibe_path is not None else []
    if not site_packages_dirs:
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.cliNotUvTool", language),
            i18n_t("doctor.action.cliNotUvTool", language),
        )
        return items

    recognized_revisions: set[str] = set()
    for site_packages in site_packages_dirs:
        if _is_uv_tool_editable(site_packages):
            _add_doctor_item(
                items,
                "fail",
                i18n_t("doctor.item.cliEditable", language, path=site_packages),
                i18n_t("doctor.action.cliEditable", language),
            )
        else:
            _add_doctor_item(
                items,
                "pass",
                i18n_t("doctor.item.cliNotEditable", language, path=site_packages),
            )

        # A successful package-manager exit only proves that its metadata was
        # written.  RECORD is the wheel-level evidence that every installed
        # file is still present and unchanged; this is what catches an
        # interrupted dependency copy such as a half-written package tree.
        if any(site_packages.glob("*.dist-info")):
            integrity = verify_site_packages(site_packages)
            if integrity.ok:
                _add_doctor_item(
                    items,
                    "pass",
                    i18n_t(
                        "doctor.item.packageIntegrityOk",
                        language,
                        count=integrity.checked_files,
                    ),
                    code="installation.package_integrity",
                )
            else:
                failure_detail = ", ".join(integrity.failures[:5]) or i18n_t(
                    "doctor.value.unknownError",
                    language,
                )
                remaining = max(0, len(integrity.failures) - 5)
                _add_doctor_item(
                    items,
                    "fail",
                    i18n_t(
                        "doctor.item.packageIntegrityFailedMore"
                        if remaining
                        else "doctor.item.packageIntegrityFailed",
                        language,
                        detail=failure_detail,
                        count=remaining,
                    ),
                    i18n_t("doctor.action.packageIntegrityFailed", language),
                    code="installation.package_integrity",
                )

        alembic_dir = site_packages / "storage" / "alembic"
        versions_dir = alembic_dir / "versions"
        if not alembic_dir.exists() or not versions_dir.exists():
            _add_doctor_item(
                items,
                "fail",
                i18n_t("doctor.item.alembicMissing", language, path=alembic_dir),
                i18n_t("doctor.action.alembicMissing", language),
            )
            continue

        revisions = _available_alembic_revisions(versions_dir)
        recognized_revisions.update(revisions)
        if revisions:
            _add_doctor_item(
                items,
                "pass",
                i18n_t("doctor.item.alembicFound", language, path=versions_dir),
            )
        else:
            _add_doctor_item(
                items,
                "fail",
                i18n_t("doctor.item.alembicRevisionsMissing", language, path=versions_dir),
                i18n_t("doctor.action.alembicRevisionsMissing", language),
            )

    sqlite_revision = _current_sqlite_revision()
    compatible_epoch = None
    if sqlite_revision is not None and sqlite_revision not in recognized_revisions:
        from storage.migrations import preflight_database

        try:
            decision = preflight_database(paths.get_sqlite_state_path(), read_only=True)
            if decision.compatible_open:
                compatible_epoch = decision.compatibility_epoch
        except (RuntimeError, sqlite3.Error, OSError):
            pass
    if compatible_epoch is not None:
        _add_doctor_item(
            items, "pass",
            i18n_t("doctor.item.sqliteRevisionCompatible", language, revision=sqlite_revision, epoch=compatible_epoch),
        )
    elif sqlite_revision is None:
        _add_doctor_item(items, "pass", i18n_t("doctor.item.sqliteRevisionAbsent", language))
    elif sqlite_revision in recognized_revisions:
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.sqliteRevisionKnown", language, revision=sqlite_revision),
        )
    else:
        _add_doctor_item(
            items,
            "fail",
            i18n_t("doctor.item.sqliteRevisionUnknown", language, revision=sqlite_revision),
            i18n_t("doctor.action.sqliteRevisionUnknown", language),
        )

    return items


def _doctor_tunnel_display_value(value: object, value_type: str, language: str) -> str:
    return _doctor_display_value(value, f"tunnel_{value_type}", language)


def _doctor_display_value(value: object, category: str, language: str) -> str:
    """Project finite Doctor vocabulary at the human-rendering boundary."""

    raw_value = str(value or "unknown")
    key = DOCTOR_DISPLAY_PROJECTIONS.get(category, {}).get(raw_value)
    return i18n_t(key, language) if key else i18n_t("doctor.value.unknown", language)


def _doctor_managed_reason_key(reason: str) -> str | None:
    projections = DOCTOR_DISPLAY_PROJECTIONS
    key = projections["repair_reason"].get(reason)
    if key:
        return key
    for suffix, suffix_key in sorted(
        projections["repair_suffix"].items(),
        key=lambda entry: len(entry[0]),
        reverse=True,
    ):
        if reason == suffix or reason.endswith(f"_{suffix}"):
            return suffix_key
    return None


def _doctor_managed_failure_detail(target: str, result: dict, language: str = "en") -> str:
    download_error = result.get("download_error") if isinstance(result.get("download_error"), dict) else None
    if download_error:
        kind = str(download_error.get("kind") or "")
        key = DOCTOR_DISPLAY_PROJECTIONS["download_kind"].get(kind)
        attempts = int(download_error.get("attempts") or 1)
        if key == "doctor.repair.dependencyDownloadHttp":
            return i18n_t(
                key,
                language,
                status=download_error.get("http_status") or i18n_t("doctor.value.unknown", language),
                attempts=attempts,
            )
        if key:
            return i18n_t(key, language, attempts=attempts)
        return i18n_t("doctor.repair.dependencyDownloadUnknown", language)

    reason = str(result.get("reason") or "")
    key = _doctor_managed_reason_key(reason)
    error = result.get("error") or i18n_t("doctor.value.unknownError", language)
    kwargs = {"target": target, "error": error}
    if reason == "avault_platform_unsupported":
        kwargs["platform"] = result.get("platform") or i18n_t("doctor.value.unknown", language)
    elif reason == "avault_checksum_mismatch":
        kwargs["expected_sha256"] = result.get("expected_sha256") or i18n_t("doctor.value.unknown", language)
        kwargs["actual_sha256"] = result.get("actual_sha256") or i18n_t("doctor.value.unknown", language)
    if key:
        return i18n_t(key, language, **kwargs)
    return i18n_t("doctor.repair.dependencyFailedDefault", language)


def _doctor_repair_result(target: str, status: str, message: str, **details) -> dict:
    payload = {"target": target, "status": status, "message": message}
    payload.update({key: value for key, value in details.items() if value is not None})
    return payload


def _write_refreshed_runtime_status() -> None:
    # Asked, not re-derived. A repair that wrote its own idea of the state word
    # would be the second place deciding one fact -- and the one that persists
    # it, so a lock holder still migrating would be recorded as `running` and
    # every later reader would inherit that answer instead of measuring.
    from vibe import runtime

    status = runtime.read_status()
    resolved = runtime.resolve_service_state()
    runtime.write_status(resolved.state, resolved.detail, resolved.service_pid, status.get("ui_pid"))


def _start_service_after_repair(
    target: str,
    success_key: str,
    failure_key: str,
    *,
    stopped_pids: list[int],
) -> dict:
    from vibe import runtime

    try:
        new_pid = runtime.start_service()
    except Exception as exc:
        _write_refreshed_runtime_status()
        return _doctor_repair_result(
            target,
            "failed",
            i18n_t(failure_key, reason=exc),
            stopped_pids=stopped_pids,
        )
    ui_pid = runtime.read_status().get("ui_pid")
    runtime.write_status("running", f"pid={new_pid}", new_pid, ui_pid)
    return _doctor_repair_result(
        target,
        "repaired",
        i18n_t(success_key),
        stopped_pids=stopped_pids,
        service_pid=new_pid,
    )


def _runtime_home_exists_for_repair() -> bool:
    runtime_home = paths.get_vibe_remote_dir()
    return runtime_home.is_dir()


def _repair_home_migration(*, dry_run: bool = False) -> dict:
    target = "home-migration"
    if os.environ.get(paths.AVIBE_HOME_ENV):
        return _doctor_repair_result(
            target,
            "skipped",
            i18n_t("doctor.repair.homeExplicit"),
        )

    avibe_home = Path.home() / paths.AVIBE_HOME_DIRNAME
    legacy_home = Path.home() / paths.LEGACY_HOME_DIRNAME
    avibe_present = avibe_home.exists() or avibe_home.is_symlink()
    legacy_present = legacy_home.exists() or legacy_home.is_symlink()

    if not avibe_present and not legacy_present:
        return _doctor_repair_result(target, "skipped", i18n_t("doctor.repair.homeNoRuntime"))

    if avibe_present and legacy_present and not legacy_home.is_symlink():
        return _doctor_repair_result(
            target,
            "failed",
            i18n_t("doctor.repair.homeConflict"),
        )

    if not avibe_present and legacy_home.is_symlink():
        return _doctor_repair_result(
            target,
            "failed",
            i18n_t("doctor.repair.homeSymlinkMissingCanonical"),
        )

    if avibe_present and legacy_home.is_symlink() and _path_points_to(legacy_home, avibe_home):
        return _doctor_repair_result(target, "skipped", i18n_t("doctor.repair.homeHealthy"))

    if dry_run:
        if not avibe_present and legacy_present and not legacy_home.is_symlink():
            return _doctor_repair_result(target, "planned", i18n_t("doctor.repair.homeDryMove"))
        if avibe_present:
            return _doctor_repair_result(target, "planned", i18n_t("doctor.repair.homeDryLink"))
        return _doctor_repair_result(target, "skipped", i18n_t("doctor.repair.homeNoNeed"))

    if avibe_present:
        if legacy_home.is_symlink() or not legacy_present:
            legacy_home.unlink(missing_ok=True)
            try:
                legacy_home.symlink_to(avibe_home, target_is_directory=True)
            except OSError as exc:
                return _doctor_repair_result(
                    target,
                    "failed",
                    i18n_t("doctor.repair.homeLinkFailed", reason=exc),
                )
            return _doctor_repair_result(target, "repaired", i18n_t("doctor.repair.homeLinkCreated"))
        return _doctor_repair_result(target, "skipped", i18n_t("doctor.repair.homeNoNeed"))

    migrated_home = paths.migrate_default_home()
    if not _path_points_to(migrated_home, avibe_home):
        return _doctor_repair_result(
            target,
            "failed",
            i18n_t("doctor.repair.homeMigrationIncomplete", path=migrated_home),
        )
    if not _path_points_to(legacy_home, avibe_home):
        return _doctor_repair_result(
            target,
            "failed",
            i18n_t("doctor.repair.homeMigrationLinkFailed"),
        )
    paths.ensure_data_dirs()
    return _doctor_repair_result(target, "repaired", i18n_t("doctor.repair.homeMigrated"))


def _repair_stale_restart_state(*, dry_run: bool = False) -> dict:
    from vibe import runtime

    target = "stale-restart-state"
    restart_path = runtime.get_restart_status_path()
    payload = runtime.read_json(restart_path) or {}
    if not payload:
        return _doctor_repair_result(target, "skipped", i18n_t("doctor.repair.restartAbsent"))
    if not _restart_status_is_stale(payload, restart_path):
        return _doctor_repair_result(target, "skipped", i18n_t("doctor.repair.restartCurrent"))
    if dry_run:
        return _doctor_repair_result(target, "planned", i18n_t("doctor.repair.restartDryRun"))
    restart_path.unlink(missing_ok=True)
    _write_refreshed_runtime_status()
    return _doctor_repair_result(target, "repaired", i18n_t("doctor.repair.restartRepaired"))


def _repair_duplicate_service_processes(*, dry_run: bool = False) -> dict:
    from vibe import runtime

    target = "duplicate-service-processes"
    if runtime.service_instance_lock_attached_to_process():
        return _doctor_repair_result(target, "failed", i18n_t("doctor.repair.cliOnly"))
    if not _runtime_home_exists_for_repair():
        return _doctor_repair_result(target, "skipped", i18n_t("doctor.repair.noRuntimeProcessState"))

    owner_pid = runtime.resolve_service_owner_pid(include_starting=False)
    extra_pids = runtime.extra_service_process_pids(owner_pid=owner_pid)
    if not extra_pids:
        return _doctor_repair_result(target, "skipped", i18n_t("doctor.repair.noExtraProcess"))
    if dry_run:
        return _doctor_repair_result(
            target,
            "planned",
            i18n_t(
                "doctor.repair.extraProcessDryRun",
                pids=",".join(map(str, extra_pids)),
            ),
            pids=extra_pids,
        )

    stopped: list[int] = []
    failed: list[int] = []
    for pid in extra_pids:
        if runtime.stop_pid(pid, timeout=5):
            stopped.append(pid)
        else:
            failed.append(pid)

    if not owner_pid and stopped and not failed:
        return _start_service_after_repair(
            target,
            "doctor.repair.duplicateStoppedStarted",
            "doctor.repair.duplicateStoppedStartFailed",
            stopped_pids=stopped,
        )

    _write_refreshed_runtime_status()
    if failed:
        return _doctor_repair_result(
            target,
            "failed",
            i18n_t("doctor.repair.extraProcessPartial"),
            stopped_pids=stopped,
            failed_pids=failed,
        )
    return _doctor_repair_result(
        target,
        "repaired",
        i18n_t("doctor.repair.extraProcessStopped"),
        stopped_pids=stopped,
    )


def _repair_stable_launchers(*, dry_run: bool = False) -> dict:
    """Point every managed stable launcher at the newest installed generation."""
    from storage.lock import MigrationLockTimeout
    from vibe.upgrade import (
        atomic_upgrade_lock,
        launcher_is_current_process,
        move_managed_launcher_locked,
        newest_launcher_selection,
        stable_launcher_selections,
        top_ranked_selections,
    )

    target_name = "stable-launchers"

    def in_step(selections: list) -> dict | None:
        if len({selection.generation for selection in selections}) < 2:
            return _doctor_repair_result(
                target_name, "skipped", i18n_t("doctor.repair.stableLaunchersInStep")
            )
        return None

    # Launchers already in step need no lock; taking it would create the
    # home of an install that has none.
    if (skipped := in_step(stable_launcher_selections())) is not None:
        return skipped
    if dry_run:
        return _doctor_repair_result(target_name, "planned", i18n_t("doctor.repair.dryStableLaunchers"))
    try:
        with atomic_upgrade_lock(timeout_seconds=DOCTOR_LAUNCHER_REPAIR_LOCK_TIMEOUT_SECONDS):
            selections = stable_launcher_selections()
            if (skipped := in_step(selections)) is not None:
                return skipped
            target = newest_launcher_selection(selections)
            if target is None:
                # Discovery order must never pick between tied installs.
                return _doctor_repair_result(
                    target_name,
                    "failed",
                    i18n_t(
                        "doctor.repair.stableLaunchersTied",
                        launchers=_describe_launcher_selections(top_ranked_selections(selections)),
                    ),
                    reason="stable_launchers_tied",
                )
            unknown = i18n_t("doctor.value.unknown")
            moved: list[Path] = []
            running = None
            for selection in selections:
                if selection.generation == target.generation:
                    continue
                # Windows cannot replace the image this repair runs from. The
                # target launcher is not running, so it can move this one.
                if launcher_is_current_process(selection.launcher):
                    running = selection
                    continue
                # A managed launcher has its export's name, so the target
                # install exports the same name (see managed_stable_launchers).
                exported = target.generation / "bin" / selection.launcher.name
                try:
                    # A launcher another installer replaced since discovery is left alone.
                    if move_managed_launcher_locked(selection.launcher, selection.generation, exported):
                        moved.append(selection.launcher)
                except (OSError, RuntimeError) as exc:
                    logger.warning("failed to repoint stable launcher %s", selection.launcher, exc_info=True)
                    return _doctor_repair_result(
                        target_name,
                        "failed",
                        i18n_t(
                            "doctor.repair.stableLauncherMoveFailed",
                            launcher=selection.launcher,
                            version=target.version or unknown,
                            generation=target.generation,
                        ),
                        reason="stable_launcher_move_failed",
                        error=str(exc),
                        launchers=[str(launcher) for launcher in moved],
                    )
            if running is not None:
                return _doctor_repair_result(
                    target_name,
                    "failed",
                    i18n_t(
                        "doctor.repair.stableLauncherRunning",
                        launcher=running.launcher,
                        repairCommand=_launcher_command(target.launcher, *STABLE_LAUNCHER_REPAIR_ARGS),
                    ),
                    reason="stable_launcher_running",
                    launchers=[str(launcher) for launcher in moved],
                )
            # Report what the launchers select now, not what was attempted: the
            # upgrade lock does not stop uv or another installer changing them.
            remaining = stable_launcher_selections()
            if len({selection.generation for selection in remaining}) > 1:
                return _doctor_repair_result(
                    target_name,
                    "failed",
                    i18n_t(
                        "doctor.repair.stableLaunchersStillSplit",
                        launchers=_describe_launcher_selections(remaining),
                    ),
                    reason="stable_launchers_still_split",
                    launchers=[str(launcher) for launcher in moved],
                )
    except MigrationLockTimeout:
        return _doctor_repair_result(
            target_name,
            "failed",
            i18n_t("doctor.repair.stableLaunchersBusy"),
            reason="upgrade_lock_busy",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("stable launcher repair failed", exc_info=True)
        return _doctor_repair_result(
            target_name,
            "failed",
            i18n_t("doctor.repair.stableLaunchersFailed"),
            reason="stable_launcher_repair_exception",
            error=str(exc),
        )
    return _doctor_repair_result(
        target_name,
        "repaired",
        i18n_t(
            "doctor.repair.stableLaunchersRepaired",
            launchers=", ".join(map(str, moved)),
            version=target.version or i18n_t("doctor.value.unknown"),
            generation=target.generation,
        ),
        launchers=[str(launcher) for launcher in moved],
        generation=str(target.generation),
    )


def _repair_stale_install_runtime(*, dry_run: bool = False) -> dict:
    from vibe import runtime

    target = "stale-install-runtime"
    if runtime.service_instance_lock_attached_to_process():
        return _doctor_repair_result(target, "failed", i18n_t("doctor.repair.cliOnly"))
    if not _runtime_home_exists_for_repair():
        return _doctor_repair_result(target, "skipped", i18n_t("doctor.repair.noRuntimeProcessState"))

    current_family = _current_cli_install_family()
    owner_pid = runtime.resolve_service_owner_pid(include_starting=False)
    service_pids = [pid for pid in [owner_pid] if pid]
    service_pids.extend(runtime.extra_service_process_pids(owner_pid=owner_pid))
    stale_pids: list[int] = []
    current_pids: list[int] = []
    for pid in sorted(set(service_pids)):
        family = _tool_family_from_text(runtime.get_process_command(pid))
        if current_family == PACKAGE_NAME and family == LEGACY_PACKAGE_NAME:
            stale_pids.append(pid)
        elif family == PACKAGE_NAME:
            current_pids.append(pid)
    if not stale_pids:
        return _doctor_repair_result(target, "skipped", i18n_t("doctor.repair.noLegacyProcess"))
    if dry_run:
        return _doctor_repair_result(
            target,
            "planned",
            i18n_t("doctor.repair.staleInstallDryRun", pids=",".join(map(str, stale_pids))),
            pids=stale_pids,
        )

    stopped: list[int] = []
    failed: list[int] = []
    for pid in stale_pids:
        if runtime.stop_pid(pid, timeout=5):
            stopped.append(pid)
        else:
            failed.append(pid)

    if failed:
        _write_refreshed_runtime_status()
        return _doctor_repair_result(
            target,
            "failed",
            i18n_t("doctor.repair.staleInstallPartial"),
            stopped_pids=stopped,
            failed_pids=failed,
        )

    if current_pids or (owner_pid is not None and owner_pid not in stale_pids):
        _write_refreshed_runtime_status()
        return _doctor_repair_result(
            target,
            "repaired",
            i18n_t("doctor.repair.staleInstallStopped"),
            stopped_pids=stopped,
        )

    return _start_service_after_repair(
        target,
        "doctor.repair.staleInstallStoppedStarted",
        "doctor.repair.staleInstallStoppedStartFailed",
        stopped_pids=stopped,
    )


def _repair_managed_dependency(target: str, installer, *, dry_run: bool = False) -> dict:
    if dry_run:
        return _doctor_repair_result(
            target,
            "planned",
            i18n_t(DOCTOR_REPAIR_DRY_RUN_I18N_KEYS[target]),
        )
    try:
        result = installer(force=True)
    except Exception as exc:  # noqa: BLE001
        return _doctor_repair_result(
            target,
            "failed",
            i18n_t(
                "doctor.repair.dependencyResultFailed",
                target=target,
                detail=i18n_t("doctor.repair.dependencyException", target=target, error=exc),
            ),
            reason=f"{target}_repair_exception",
            error=str(exc),
        )
    if not isinstance(result, dict):
        result = {
            "ok": False,
            "reason": f"{target}_invalid_result",
            "error": i18n_t("doctor.value.unknownError"),
        }
    if target == "model-hub-engine" and result.get("ok") and result.get("reason") == "waiting_for_controller":
        return _doctor_repair_result(
            target, "skipped", i18n_t("doctor.repair.dependencyStaged"),
            reason="waiting_for_controller", state="staged", path=result.get("path"), version=result.get("version"),
        )
    if result.get("ok"):
        version = result.get("version")
        detail = (
            i18n_t("doctor.repair.dependencyVersion", version=version)
            if version
            else i18n_t("doctor.repair.dependencyReadyDefault")
        )
        return _doctor_repair_result(
            target,
            "repaired" if result.get("changed", True) else "skipped",
            i18n_t(
                "doctor.repair.dependencyReady",
                target=target,
                detail=detail,
            ),
            path=result.get("path"),
            version=version,
        )
    download_error = result.get("download_error") if isinstance(result.get("download_error"), dict) else None
    detail = _doctor_managed_failure_detail(target, result)
    return _doctor_repair_result(
        target,
        "failed",
        i18n_t(
            "doctor.repair.dependencyResultFailed",
            target=target,
            detail=detail,
        ),
        reason=result.get("reason"),
        download_error=download_error,
        output=result.get("output"),
    )


def _repair_askill(*, dry_run: bool = False) -> dict:
    from vibe import api

    return _repair_managed_dependency("askill", api.ensure_askill_installed, dry_run=dry_run)


def _repair_avault(*, dry_run: bool = False) -> dict:
    from vibe import api

    return _repair_managed_dependency("avault", api.ensure_avault_installed, dry_run=dry_run)


def _repair_model_hub_engine(*, dry_run: bool = False) -> dict:
    from vibe import api

    return _repair_managed_dependency(
        "model-hub-engine",
        api.ensure_model_hub_engine_installed,
        dry_run=dry_run,
    )


def _repair_tmux(*, dry_run: bool = False) -> dict:
    from core.tmux_runtime import ensure_tmux_installed

    return _repair_managed_dependency("tmux", ensure_tmux_installed, dry_run=dry_run)


def _repair_git_runtime(*, dry_run: bool = False) -> dict:
    from core.git_runtime import GitRuntimeManager

    return _repair_managed_dependency("git-runtime", GitRuntimeManager().ensure, dry_run=dry_run)


def _repair_show_runtime(*, dry_run: bool = False) -> dict:
    from core.show_runtime import ShowRuntimeManager

    target = "show-runtime"
    if dry_run:
        return _doctor_repair_result(
            target,
            "planned",
            i18n_t(DOCTOR_REPAIR_DRY_RUN_I18N_KEYS[target]),
        )

    result = ShowRuntimeManager().repair()
    outcome = result.get("outcome")
    verification = (
        result.get("verification")
        if isinstance(result.get("verification"), dict)
        else {}
    )
    if outcome == "healthy":
        return _doctor_repair_result(
            target,
            "skipped",
            i18n_t("doctor.repair.showRuntimeHealthy"),
            provider=result.get("provider"),
            platform=result.get("platform"),
            install_dir=result.get("install_dir"),
        )
    if outcome == "repaired":
        return _doctor_repair_result(
            target,
            "repaired",
            i18n_t(
                (
                    "doctor.repair.showRuntimeReinstalled"
                    if result.get("was_installed")
                    else "doctor.repair.showRuntimeInstalled"
                ),
            ),
            provider=result.get("provider"),
            platform=result.get("platform"),
            install_dir=result.get("install_dir"),
        )

    reason = str(result.get("reason") or "runtime_prepare_failed")
    message_kwargs: dict[str, object]
    if result.get("explicit_command"):
        message_key = "doctor.repair.showRuntimeExplicitFailed"
        message_kwargs = {"reason": reason}
    elif reason == "runtime_legacy_archive_unavailable":
        message_key = "doctor.repair.showRuntimeLegacyUnavailable"
        message_kwargs = {}
    elif verification.get("state") == "undetermined":
        message_key = (
            "doctor.repair.showRuntimePostVerificationFailed"
            if result.get("verification_phase") == "after"
            else "doctor.repair.showRuntimeVerificationFailed"
        )
        message_kwargs = {"detail": verification.get("detail") or reason}
    elif result.get("verification_phase") == "after" and verification.get("state") == "not_startable":
        message_key = (
            "doctor.repair.showRuntimeReinstallStartFailed"
            if result.get("was_installed")
            else "doctor.repair.showRuntimeInstallStartFailed"
        )
        message_kwargs = {"reason": verification.get("reason") or reason}
    else:
        download_error = (
            result.get("download_error")
            if isinstance(result.get("download_error"), dict)
            else None
        )
        detail = str(download_error.get("message") or reason) if download_error else reason
        if download_error and download_error.get("url"):
            detail = f"{detail}: {download_error['url']}"
        message_key = "doctor.repair.showRuntimePrepareFailed"
        message_kwargs = {"detail": detail}
    download_error = (
        result.get("download_error")
        if isinstance(result.get("download_error"), dict)
        else None
    )
    return _doctor_repair_result(
        target,
        "failed",
        i18n_t(message_key, **message_kwargs),
        provider=result.get("provider"),
        platform=result.get("platform"),
        install_dir=result.get("install_dir"),
        installed=result.get("installed"),
        reason=reason,
        download_error=download_error,
        start_error=result.get("start_error"),
        explicit_command=result.get("explicit_command"),
        archive_url=result.get("archive_url"),
    )


def _repair_doctor_targets(targets: list[str], *, dry_run: bool = False, deep: bool = False) -> dict:
    requested_targets = targets or list(DOCTOR_DEFAULT_REPAIR_TARGETS)
    unknown = [target for target in requested_targets if target not in DOCTOR_REPAIR_TARGETS]
    if unknown:
        return {
            "ok": False,
            "kind": "doctor_repair",
            "dry_run": dry_run,
            "results": [
                _doctor_repair_result(
                    target,
                    "failed",
                    i18n_t(
                        "doctor.repair.unknownTarget",
                        target=target,
                        known_targets=", ".join(DOCTOR_REPAIR_TARGETS),
                    ),
                )
                for target in unknown
            ],
        }

    if dry_run:
        return {
            "ok": True,
            "kind": "doctor_repair",
            "dry_run": True,
            "results": [
                _doctor_repair_result(
                    target,
                    "planned",
                    i18n_t(DOCTOR_REPAIR_DRY_RUN_I18N_KEYS[target]),
                )
                for target in requested_targets
            ],
        }

    handlers = {
        "home-migration": _repair_home_migration,
        "stale-install-runtime": _repair_stale_install_runtime,
        "stable-launchers": _repair_stable_launchers,
        "duplicate-service-processes": _repair_duplicate_service_processes,
        "stale-restart-state": _repair_stale_restart_state,
        "askill": _repair_askill,
        "avault": _repair_avault,
        "model-hub-engine": _repair_model_hub_engine,
        "git-runtime": _repair_git_runtime,
        "show-runtime": _repair_show_runtime,
        "tmux": _repair_tmux,
    }
    results = [handlers[target](dry_run=dry_run) for target in requested_targets]
    payload = {
        "ok": not any(result["status"] == "failed" for result in results),
        "kind": "doctor_repair",
        "dry_run": dry_run,
        "results": results,
    }
    if not dry_run and any(result["status"] != "skipped" for result in results):
        refresh_deep = deep or bool(set(targets) & DOCTOR_DEPENDENCY_REPAIR_TARGETS)
        payload["doctor"] = _doctor(deep=refresh_deep)
    return payload


def _confirm_doctor_repair(targets: list[str]) -> bool:
    if not sys.stdin.isatty():
        return False
    target_text = ", ".join(targets or DOCTOR_DEFAULT_REPAIR_TARGETS)
    answer = input(
        i18n_t(
            "doctor.repairConfirm",
            targets=target_text,
        )
    )
    return answer.strip().lower() == "yes"


def _own_desktop_runtime_outside_session(controller_identity: Mapping[str, Any] | None = None) -> str | None:
    """Why the desktop host replaces its own running Runtime instead of adopting it, or None to keep it.

    ``controller_identity`` is the running Controller's health answer, asked
    for here when the caller has none. Only a Controller carrying this caller's
    Runtime id is judged: another desktop Runtime is a handover, and a
    user-managed Avibe is never this caller's to stop. The desktop host runs in
    the user's desktop session, and so does this command; the answer is the one
    the launch-at-login entry acts on for a CLI install
    (``login_autostart.service_outside_desktop_session``). A probe that fails
    keeps the Runtime. A caller that is not a desktop host on macOS asks
    nothing.
    """
    from vibe.desktop_runtime import desktop_runtime_id

    runtime_id = desktop_runtime_id()
    if sys.platform != "darwin" or runtime_id is None:
        return None
    try:
        from vibe import internal_client, login_autostart, runtime

        if controller_identity is None:
            controller_identity = internal_client.health_identity_sync()
        if controller_identity is None or controller_identity.get("desktop_runtime_id") != runtime_id:
            return None
        service_pid = runtime.resolve_service_owner_pid(include_starting=False)
        if service_pid is None:
            return None
        replace, reason = login_autostart.service_outside_desktop_session(service_pid, controller_identity)
    except Exception:  # noqa: BLE001 - a failed session probe must not fail a start or discovery
        logger.warning("Could not compare the desktop Runtime's login session with this one", exc_info=True)
        return None
    return reason if replace else None


def _handover_superseded_desktop_runtime(*, allowed: bool) -> int:
    """Replace a desktop-managed Controller this start must not reuse, before service reuse.

    That is another desktop Runtime, or this caller's own left in a login
    session other than the user's desktop session. Returns 0 to go on starting,
    3 when this start does not take the home over, and 2 when the superseded
    Runtime may be left partly running.
    """
    from vibe import runtime

    from vibe import internal_client
    from vibe.desktop_runtime import desktop_runtime_id

    expected_runtime_id = desktop_runtime_id()
    if expected_runtime_id is None:
        return 0
    controller_identity = internal_client.health_identity_sync()
    if controller_identity is None:
        return 0
    actual_runtime_id = controller_identity.get("desktop_runtime_id")
    if actual_runtime_id is None:
        return 0
    if actual_runtime_id == expected_runtime_id:
        # This caller's own Runtime is reused, as every start does, unless the
        # desktop host launches from a desktop session the Runtime is not in.
        # There the Keychain is out of reach, and after an ended login name
        # resolution too; only a start from the current session repairs that.
        reason = _own_desktop_runtime_outside_session(controller_identity) if allowed else None
        if reason is None:
            return 0
        superseded = f"desktop-managed Avibe Runtime that {reason}"
        print(f"Replacing this app's {superseded}.", file=sys.stderr)
    elif not allowed:
        # Only the desktop host asks for a handover, when a user launches or
        # retries its app; any other start leaves another desktop Runtime alone.
        print("Another desktop-managed Avibe Runtime is running here; this start does not replace it.", file=sys.stderr)
        return 3
    else:
        superseded = "superseded desktop-managed Avibe Runtime"
    # Health names the Runtime that answered; the stop signals only processes
    # that carry its id.
    result = runtime.stop_desktop_runtime(actual_runtime_id)
    if result.refusal is not None:
        print(f"Refused to stop the {superseded}: {result.refusal}", file=sys.stderr)
        return 3
    if result.failure is not None:
        print(f"Failed to stop the {superseded}: {result.failure}", file=sys.stderr)
        return 2
    # Anything still running is not the superseded Runtime's; the start claims
    # only what carries this Runtime's id.
    return 0


_CLI_UPGRADE_RESTART_BLOCKED_MESSAGE = (
    "The new version is installed, but Avibe couldn't restart by itself. "
    "Restart Avibe to finish the update."
)
_CLI_MAINTENANCE_LOCK_HELD_MESSAGE = (
    "Avibe can't start yet: a maintenance operation (restore or compaction) "
    "is using its data. It starts normally once that has finished."
)


def cmd_start(
    *,
    open_browser: bool | None = None,
    hand_over: bool = False,
    desktop_receipt: bool = False,
    desktop_receipt_version: int = 1,
    desktop_ready_timeout: float | None = None,
):
    from core import device_channel_release
    from vibe import runtime

    # A service failure recorded from here on belongs to this start.
    invoked_at = time.time()
    _guard_cli_default_state_migration()
    if runtime.offline_maintenance_holds_service_lock():
        print(_CLI_MAINTENANCE_LOCK_HELD_MESSAGE, file=sys.stderr)
        return 1
    paths.ensure_data_dirs()
    config = _ensure_config()
    receipt_origin = None
    receipt_bind_host = None
    if desktop_receipt:
        from vibe.desktop_runtime import desktop_origin

        receipt_bind_host = runtime.effective_ui_bind_host(config)
        receipt_origin = desktop_origin(receipt_bind_host, config.ui.setup_port)

    def emit_receipt(
        outcome: str,
        reason: str | None = None,
        *,
        schema_version: int = 1,
        pid: int | None = None,
        label: str | None = None,
        path: str | None = None,
        startup_refusal: dict | None = None,
    ) -> None:
        if receipt_origin is None:
            return
        from vibe.desktop_startup import emit_desktop_start_receipt

        if schema_version == 1:
            emit_desktop_start_receipt(
                origin=receipt_origin,
                outcome=outcome,  # type: ignore[arg-type]
                reason=reason,
            )
            return
        emit_desktop_start_receipt(
            origin=receipt_origin,
            outcome=outcome,  # type: ignore[arg-type]
            reason=reason,
            schema_version=schema_version,  # type: ignore[arg-type]
            **({"startup_refusal": startup_refusal} if startup_refusal else {}),
            pid=pid,
            label=label,
            path=path,
        )

    handover_status = _handover_superseded_desktop_runtime(allowed=hand_over)
    if handover_status:
        if desktop_receipt:
            emit_receipt("failed", "handover_refused" if handover_status == 3 else "handover_failed")
        return handover_status
    # Before anything is announced: a start refused here leaves the status, and
    # everything running, as it found them. The start below claims again what
    # it reuses and ends up with.
    try:
        runtime.claim_desktop_runtime_start()
    except runtime.DesktopRuntimeClaimRefused as refusal:
        _print_provenance_refusal("claim", refusal)
        if desktop_receipt:
            emit_receipt("failed", "runtime_claim_refused")
        return 3

    has_configured_platform_credentials = getattr(config, "has_configured_platform_credentials", None)
    if callable(has_configured_platform_credentials):
        ready = bool(has_configured_platform_credentials())
    else:
        ready = bool(getattr(getattr(config, "slack", None), "bot_token", ""))

    if not ready:
        _write_status("setup", "missing platform credentials")
    else:
        _write_status("starting")

    service_start = runtime.ProcessStartInfo()
    ui_start = runtime.ProcessStartInfo()
    started_service_pid: int | None = None
    startup_committed = False
    # Everything from here to the end of the start is one region under one
    # invariant: nothing THIS invocation created may survive a start that did not
    # finish. Both processes count. A service left behind is adopted as `reused`
    # on the next attempt, so nothing ever undoes it; a UI left behind keeps its
    # pid file and its listener, which the next attempt then has to fight. Every
    # failure in the region produces those orphans, whichever line raised.
    #
    # The guard is regional on purpose. Undoing one named failure inside its own
    # branch -- which is what the `ui_pid is None` refusal below used to do --
    # leaves every other failure in the same region to be discovered one at a
    # time, because the invariant belongs to the region, not to the branch a
    # reviewer happened to name first.
    #
    # `BaseException`, not `Exception`: a Ctrl-C during the readiness wait, the
    # longest thing in here, orphans the service exactly like a crash does.
    # `SystemExit` is included deliberately -- nothing in the region exits on
    # purpose, and an exit before the start finished is indistinguishable, to
    # the next launch, from any other start that never finished. The bare `raise` keeps
    # the original failure and its traceback unchanged.
    #
    # The region opens before `start_service`, not after it: that call spawns
    # the service and then waits for it to take the lock, and a Ctrl-C in that
    # wait left a live, reserved service that no rollback had been asked about.
    try:
        service_kwargs = {
            "wait_for_ready": False,
            "start_info": service_start,
        }
        startup_deadline = None
        if desktop_receipt:
            service_kwargs["initial_ready_timeout"] = 0
            startup_deadline = time.monotonic() + (
                runtime.SERVICE_SLOW_START_TIMEOUT_SECONDS
                if desktop_ready_timeout is None else desktop_ready_timeout
            )
        service_pid = runtime.start_service(**service_kwargs)
        started_service_pid = service_start.pid or service_pid
        service_reused = service_start.reused
        if not service_reused:
            from vibe.restart_supervisor import OUTSIDE_DESKTOP_SESSION_WARNING, outside_desktop_session

            # The service joins this command's login session; nothing running
            # could start it from inside the desktop session instead.
            if outside_desktop_session():
                print(OUTSIDE_DESKTOP_SESSION_WARNING, file=sys.stderr)
        bind_host = receipt_bind_host if receipt_bind_host is not None else runtime.effective_ui_bind_host(config)
        ui_kwargs = {"start_info": ui_start}
        if desktop_receipt:
            ui_kwargs["wait_for_ready"] = False
        else:
            ui_kwargs["require_bind"] = True
        ui_pid = runtime.start_ui(bind_host, config.ui.setup_port, **ui_kwargs)
        if ui_pid is None:
            # No pid means start_ui found a stale UI it could not stop and refused
            # to start a replacement that would only die on bind. Nothing below can
            # complete without that pid: the status writes carry it. Fail here and
            # let the region's guard undo the start.
            raise RuntimeError("Vibe UI could not be started because a stale UI process could not be stopped")
        # The WAIT below is asked unconditionally. The predicate that used to guard
        # it is the lock, which is taken before the database is migrated -- so it is
        # already true of a process that has not finished starting and may never, and
        # guarding with it skipped the wait in exactly the case the wait exists for.
        # Nothing is paid for asking: a service that is up answers on the first probe.
        #
        # The provisional "starting" WRITE is guarded, and the difference is the
        # point: `write_status` carries `started_at` forward only across consecutive
        # `running` writes, so announcing a transition for a service this command did
        # not start resets its recorded uptime to now and briefly shows a starting
        # service to every status consumer. `vibe start` against a live instance is
        # idempotent and must stay observably so.
        if not service_reused:
            runtime.write_status("starting", "waiting for service process", service_pid, ui_pid)
        # The wait resolves the authoritative service.lock holder rather than waiting
        # on the raw pid start_service handed back: under a delegated user scope that
        # pid can be a launcher that never takes the lock, so wait_for_service_ready
        # adopts and returns the real owner instead of stalling the full timeout.
        if desktop_receipt:
            assert startup_deadline is not None
            resolved_pid = runtime.wait_for_desktop_startup_ready(
                service_pid,
                bind_host,
                config.ui.setup_port,
                timeout=max(0.0, startup_deadline - time.monotonic()),
            )
        else:
            resolved_pid = runtime.wait_for_service_ready(
                service_pid,
                timeout=runtime.SERVICE_SLOW_START_TIMEOUT_SECONDS,
            )
        service_ready = resolved_pid is not None
        if resolved_pid is not None:
            runtime.claim_ready_service(resolved_pid, started_pid=service_pid)
            service_pid = resolved_pid
        if service_ready:
            runtime.write_status("running", "pid={}".format(service_pid), service_pid, ui_pid)
        elif desktop_receipt:
            alive = runtime.pid_alive(service_pid)
            detail = (
                "service process is still starting"
                if alive
                else runtime.service_exited_detail(service_pid)
            )
            runtime.write_status(
                "starting" if alive else "error",
                detail,
                service_pid,
                ui_pid,
            )
            raise RuntimeError("Vibe service and UI did not become ready before startup deadline")
        elif runtime.pid_alive(service_pid):
            runtime.write_status("starting", "service process is still starting", service_pid, ui_pid)
        else:
            detail = runtime.service_exited_detail(service_pid)
            runtime.write_status("error", detail, service_pid, ui_pid)
            failure = runtime.service_start_failure(service_pid)
            raise RuntimeError(
                failure["detail"] if failure
                else f"Vibe service process pid={service_pid} exited before acquiring the service lock"
            )

        ui_url = _local_ui_url(config)

        # Always print Web UI access instructions.
        print("Web UI:")
        print(f"  {ui_url}")
        print("")
        print("Want to open this Web UI from another device or a remote server?")
        print("  Run: vibe remote")
        print("  Avibe will guide you through creating a private avibe.bot URL.")
        print("")

        # If running over SSH, avoid trying to open a browser on the server.
        should_open_browser = config.ui.open_browser if open_browser is None else open_browser
        if should_open_browser and not _in_ssh_session():
            opened = _open_browser(ui_url)
            if not opened:
                print(f"(Tip) Could not auto-open a browser. Open this URL manually: {ui_url}")
                print("")
        if desktop_receipt:
            # Readiness and ownership are complete here. From this point on,
            # stdout transport is only an observation channel for the shell;
            # closing that channel must never roll back a Runtime that this
            # invocation has already started or adopted.
            startup_committed = True
            emit_receipt("ready")
            try:
                from vibe.install_generations import collect_install_generations

                collect_install_generations(cache_running_vibe_path())
            except Exception:
                logger.warning("Desktop startup housekeeping failed after Runtime became ready", exc_info=True)
            return 0
    except BaseException as exc:
        # The invariant is that this invocation leaves running nothing it
        # created -- not just the service. The region starts two processes, and
        # a guard that undid one left the other exactly as orphaned: a UI this
        # command spawned kept its pid file and its listener after the service
        # beneath it was stopped.
        #
        # The set does not need a new mechanism to be known. `start_service` and
        # `start_ui` already record what they did in their `ProcessStartInfo`:
        # a process adopted from a previous launch comes back as `reused`, and a
        # refusal that returned no pid captured nothing. So "what did this
        # invocation create" is exactly `pid is not None and not reused`, and
        # the undo runs in reverse order of creation -- the UI, then the service
        # it was pointed at.
        #
        # Without a desktop Runtime id, both undos find their process through
        # its pid record rather than the captured pid, and that is sound by
        # construction, not by luck: the spawn primitives write the record and
        # then capture the child, both inside the region that kills the child
        # if either step fails. So every live process this sees as created has
        # a record naming it, and no child that missed the capture is still
        # alive.
        #
        # The UI stop leaves the tunnel alone: `vibe start` never brings a
        # tunnel up. `remote_access.start()` is reached only from the UI's
        # explicit endpoint and from `vibe remote`; UI startup only starts
        # monitors. Any tunnel alive here therefore predates this command, and
        # tearing it down would destroy a remote URL this invocation did not
        # create -- the one irreversible mistake available to a rollback.
        #
        # A service that was already running is not ours to stop, and against
        # one this command has then changed nothing to undo. stop_service()
        # logs any pid it could not stop, so a rollback that itself fails still
        # leaves evidence; either way the start has failed. Under a desktop
        # Runtime id only the processes this start created are stopped, so one
        # another Runtime started meanwhile is left running.
        refused_service_pid = service_start.pid or started_service_pid
        if not startup_committed:
            runtime.roll_back_start(service_start, ui_start)
        failure = (
            runtime.service_start_failure(since=invoked_at)
            if not startup_committed and desktop_receipt
            else None
        )
        if (
            failure is None and not startup_committed and not desktop_receipt
            and refused_service_pid and isinstance(exc, RuntimeError)
        ):
            # An ordinary terminal start also owns its child's explanation, not
            # a traceback from the parent that merely saw the child exit.
            failure = runtime.service_start_failure(pid=refused_service_pid, since=invoked_at)
        if desktop_receipt and not startup_committed:
            try:
                if isinstance(exc, runtime.DesktopRuntimeClaimRefused):
                    emit_receipt("failed", "runtime_claim_refused")
                elif failure and desktop_receipt_version >= 3 and (refusal := failure.get("startup_refusal")):
                    emit_receipt("failed", refusal["kind"], schema_version=3, startup_refusal=refusal)
                elif failure is not None:
                    # Older hosts get a reason they understand.
                    emit_receipt("failed", failure["receipt_reason"])
                elif isinstance(exc, RuntimeError):
                    emit_receipt("failed", "runtime_not_ready")
                else:
                    emit_receipt("failed", "startup_failed")
            except Exception:
                logger.warning("Could not write the desktop startup failure receipt", exc_info=True)
        if isinstance(exc, runtime.DesktopRuntimeClaimRefused):
            _print_provenance_refusal("claim", exc)
            return 3
        if isinstance(exc, runtime.ServiceAlreadyRunningError):
            print(
                _CLI_MAINTENANCE_LOCK_HELD_MESSAGE
                if runtime.offline_maintenance_holds_service_lock()
                else str(exc),
                file=sys.stderr,
            )
            return 1
        if isinstance(exc, runtime.UIPortInUseError):
            print(
                f"Avibe didn't start: port {exc.port} is already used by another program or another Avibe instance. "
                f"Open {paths.get_config_path()}, set ui.setup_port to a free port, then start again.",
                file=sys.stderr,
            )
            return 1
        if not startup_committed and failure and failure.get("startup_refusal"):
            print(failure["detail"], file=sys.stderr)
            return 1
        raise
    if service_ready and not desktop_receipt:
        from vibe.install_generations import collect_install_generations

        collect_install_generations(cache_running_vibe_path())
    return 0


def cmd_desktop_endpoint() -> int:
    """Print the desktop shell's loopback endpoint descriptor.

    The shell adopts its own Runtime when it is ready, without starting
    anything. The descriptor therefore also tells the shell when that Runtime
    is one its start would replace, so it starts instead of adopting.
    """
    from vibe import runtime

    from vibe.desktop_runtime import desktop_endpoint_payload

    _guard_cli_default_state_migration()
    config = _ensure_config()
    bind_host = runtime.effective_ui_bind_host(config)
    replaced = _own_desktop_runtime_outside_session()
    if replaced is not None:
        # The shell keeps this command's stderr in its bootstrap log.
        print(f"This app's Runtime {replaced}; its start replaces it.", file=sys.stderr)
    payload = desktop_endpoint_payload(bind_host, config.ui.setup_port, replace_runtime=replaced is not None)
    print(json.dumps(payload, separators=(",", ":")))
    return 0


def cmd_desktop_remove_backends() -> int:
    """Delete the desktop's backend installs: 3 while an install holds them, 2 when part may remain."""

    from vibe.desktop_backends import DesktopBackendError, remove_desktop_backends

    try:
        remove_desktop_backends()
    except DesktopBackendError as exc:
        logger.error("Desktop backend removal failed: %s", exc)
        if exc.code == "install_locked":
            _print_stop_json({"reason": exc.code})
            return 3
        _print_stop_json({"failed": exc.code})
        return 2
    return 0


def cmd_desktop_notifications(limit: int) -> int:
    """Print recent Desktop notification decisions and current native deliveries."""

    from vibe.desktop_notifications import notification_diagnostics

    print(json.dumps(notification_diagnostics(limit), separators=(",", ":"), ensure_ascii=False))
    return 0


def cmd_vibe():
    """Compatibility default: bare `vibe` starts services and opens the Web UI."""
    return cmd_start()


def _stop_opencode_server(runtime_ids: frozenset[str] = frozenset()):
    """Terminate every recorded OpenCode server; with ``runtime_ids``, only that Runtime's.

    A server of another Runtime is left running, as the scoped stop leaves it.
    """
    from modules.agents.opencode.server import StopOutcome, stop_recorded_servers_sync

    # Forgetting the record of a server that already ended stops nothing.
    outcomes = stop_recorded_servers_sync(runtime_ids)
    # One survivor means OpenCode did not stop, however many others did.
    return bool(outcomes) and all(outcome is StopOutcome.STOPPED for outcome in outcomes)


def _pid_file_points_to_live_process(pid_path: Path) -> bool:
    from vibe import runtime

    if pid_path == paths.get_runtime_pid_path():
        return runtime.resolve_service_owner_pid(include_starting=True) is not None or bool(
            runtime.extra_service_process_pids()
        )
    try:
        raw_pid = pid_path.read_text(encoding="utf-8").strip()
        pid = int(raw_pid)
    except (OSError, ValueError):
        return False
    return _pid_alive(pid)


def _runtime_process_was_running() -> bool:
    from vibe import runtime

    return runtime.service_process_running() or runtime.ui_pid_file_points_to_running_ui()


# The part of a stop that did not stop: its localized diagnostic and the
# status detail, which stays English for machine readers.
_STOP_FAILURES = {
    "service": ("ERROR: Avibe service did not stop; preserving pidfile and aborting.", "service stop failed"),
    "ui": ("ERROR: Avibe UI did not stop; preserving pidfile and aborting.", "ui stop failed"),
    "installer": ("ERROR: Desktop backend installer processes did not stop.", "desktop backend install drain failed"),
    "opencode": ("ERROR: The OpenCode server this Runtime started did not stop.", "opencode stop failed"),
    "unknown": ("ERROR: A process this Runtime started could not be identified and was left running.", "unidentified runtime process left running"),
    "remote_access": ("ERROR: The remote access tunnel could not be stopped.", "remote access stop failed"),
}


def _stop_failed(part: str, write_status: Callable[..., None] | None = None) -> int:
    message, detail = _STOP_FAILURES[part]
    print(message, file=sys.stderr)
    (write_status or _write_status)("error", detail)
    return 2


def _write_status_unless_a_service_holds_the_lock(*status: str) -> None:
    # The service holding the lock owns the shared status, even another
    # Runtime's. The write holds the free lock, so no service can start, and
    # publish its own status, before it lands.
    from vibe import runtime

    runtime.desktop_service_lock_presence(while_absent=lambda: _write_status(*status))


def _report_opencode_stopped() -> None:
    print("OpenCode server stopped")


def _print_stop_json(payload: dict) -> None:
    print(json.dumps(payload, separators=(",", ":")), file=sys.stderr)


def _print_left_running(result: runtime.DesktopRuntimeStopResult) -> None:
    # A tunnel connector started by a desktop UI inherits its Runtime id, so
    # the scan may list it; what is reported is what still runs on return.
    from vibe import runtime

    left_running = [item for item in result.left_running if runtime.pid_alive(item.pid)]
    if left_running:
        _print_stop_json({"left_running": [{"pid": item.pid, "name": item.name} for item in left_running]})


def _stop_expected_desktop_runtime(runtime_id: str) -> int:
    from vibe import runtime

    result = runtime.stop_desktop_runtime(runtime_id)
    if result.outcome is runtime.DesktopRuntimeStopOutcome.NOT_OURS:
        _print_stop_json({"reason": result.refusal})
        return 3
    runtime.desktop_service_lock_presence(while_absent=_stop_model_hub_engine)
    if result.opencode_stopped:
        _report_opencode_stopped()
    # Unlike a full stop, an OpenCode server of this Runtime that survives
    # fails this stop: the desktop host replaces or removes the bundle it runs from.
    if result.outcome is runtime.DesktopRuntimeStopOutcome.FAILED:
        _print_left_running(result)
        status = _stop_failed(result.failure, _write_status_unless_a_service_holds_the_lock)
        remaining = [{"pid": item.pid, "role": item.role} for item in result.remaining]
        _print_stop_json({"failed": result.failure, "remaining": remaining})
        return status
    status = _stop_the_home_s_connector()
    _print_left_running(result)
    if status:
        _print_stop_json({"failed": "remote_access", "remaining": []})
    return status


def _stop_the_home_s_connector() -> int:
    # The tunnel connector serves this home's Web UI, whichever Runtime
    # started it. It stops only while this stop holds the free service lock,
    # so no service can run, and no UI of this home is left to serve it.
    from vibe import runtime

    outcome: list[int] = []

    def settle_the_connector() -> None:
        if runtime.ui_pid_file_points_to_running_ui() or runtime.stop_remote_access_connector():
            _write_status("stopped")
            outcome.append(0)
        else:
            outcome.append(_stop_failed("remote_access"))

    presence = runtime.desktop_service_lock_presence(while_absent=settle_the_connector)
    # The service holding the lock still owns the connector, and the status.
    if presence is runtime.DesktopRuntimePresence.MISMATCH or outcome == [0]:
        return 0
    if not outcome:
        # No free lock showed that no service still needs the connector.
        outcome.append(_stop_failed("remote_access", _write_status_unless_a_service_holds_the_lock))
    return outcome[0]


_PROVENANCE_REFUSALS = {
    "claim": "Another Avibe Runtime is running here and does not belong to this desktop app; nothing was stopped ({part}: {reason}).",
    "stop": "Nothing was stopped: this command runs from a desktop-managed Avibe Runtime, and the running {part} is not that Runtime's ({reason}). Stop it from the Avibe that started it.",
    "restart": "Nothing was restarted: this command runs from a desktop-managed Avibe Runtime, and the running {part} is not that Runtime's ({reason}). Restart it from the Avibe that started it.",
}


def _print_provenance_refusal(action: str, refusal: runtime.DesktopRuntimeClaimRefused) -> None:
    print(
        _PROVENANCE_REFUSALS[action].format(part=refusal.part, reason=refusal.reason),
        file=sys.stderr,
    )


def _desktop_provenance_refused(
    action: str,
    *,
    include_ui: bool = True,
    runtime_ids: frozenset[str] | None = None,
) -> bool:
    """Print why a desktop caller may not act on the Avibe running here, if it may not."""
    from vibe import runtime

    refusal = runtime.desktop_provenance_refusal(include_ui=include_ui, runtime_ids=runtime_ids)
    if refusal is None:
        return False
    _print_provenance_refusal(action, refusal)
    return True


def _stop_jobs() -> None:
    """End every command a job runs, Watch-owned or foreground, as a full stop ends other tool commands.

    Restarts and upgrades (and a desktop Runtime's scoped stop, which may be one)
    never come here, so those commands keep running. A failure is logged and
    leaves the commands to their own deadlines.
    """

    try:
        from core.watches import stop_all_jobs

        stop_all_jobs()
    except Exception:
        logger.warning("Could not stop the commands jobs run", exc_info=True)


def _stop_model_hub_engine() -> None:
    """End a Model Hub engine its service left running.

    A service stops its own engine, but a stop that ends the service outright --
    always on Windows, where it is TerminateProcess -- leaves the engine running
    and holding its port until the next start reaps it. The supervisor's stop
    reaps by the record and identity marker that service left, so it ends
    exactly that engine. Called only while holding the free service lock; a
    failure is logged and left to the next start.
    """

    try:
        from vibe.model_hub_runtime.supervisor import get_engine_supervisor

        get_engine_supervisor().stop()
    except Exception:
        logger.warning("Could not stop a Model Hub engine its service left running", exc_info=True)


def _stop_what_the_service_left() -> None:
    _stop_jobs()
    _stop_model_hub_engine()


def cmd_stop(*, expect_runtime_id: str | None = None):
    from vibe import runtime
    from vibe.desktop_runtime import desktop_caller_provenance

    if expect_runtime_id is not None:
        return _stop_expected_desktop_runtime(expect_runtime_id)
    # The service and UI are asked first, so a refusal stops nothing, and
    # again by each stop of the processes it is about to signal, so a Runtime
    # that took over in between is refused too. An OpenCode server of another
    # Runtime is left running.
    provenance = desktop_caller_provenance()
    if _desktop_provenance_refused("stop", runtime_ids=provenance):
        return 3
    service_was_running = _pid_file_points_to_live_process(paths.get_runtime_pid_path())
    ui_was_running = _pid_file_points_to_live_process(paths.get_runtime_ui_pid_path())

    try:
        service_stopped = runtime.stop_service(runtime_ids=provenance, shutdown_reason="full_stop")
        ui_stopped = runtime.stop_ui(runtime_ids=provenance)
    except runtime.DesktopRuntimeClaimRefused as refusal:
        _print_provenance_refusal("stop", refusal)
        return 3
    # Holding the free service lock: neither a service that failed to stop nor one
    # started since owns these commands while they are stopped.
    runtime.desktop_service_lock_presence(while_absent=_stop_what_the_service_left)
    from vibe.desktop_backends import reap_abandoned_desktop_backend_installs

    # Each tree's owner decides whether it is abandoned, so the reap runs
    # whichever stop above failed. It reaps the trees of the Runtime this stop
    # acts for; a caller naming two Runtimes acts for neither.
    installers_reaped = len(provenance) > 1 or reap_abandoned_desktop_backend_installs(*provenance)

    # Also terminate OpenCode server on full stop
    if _stop_opencode_server(provenance):
        _report_opencode_stopped()

    if service_was_running and service_stopped is False:
        return _stop_failed("service")
    if ui_was_running and ui_stopped is False:
        return _stop_failed("ui")
    if not installers_reaped:
        return _stop_failed("installer")

    _write_status("stopped")
    return 0


def _present_status_device_storage(payload: dict) -> dict:
    """Show non-ready device storage as a local status message; omit it when ready."""
    storage = payload.get("device_storage")
    if not isinstance(storage, dict):
        return payload
    shown = {key: value for key, value in payload.items() if key != "device_storage"}
    state = storage.get("state")
    message = storage.get("next")
    if state in {"waiting", "unusable"} and isinstance(message, str) and message.strip():
        shown["device_storage"] = {"state": state, "message": message.strip()}
    return shown


def cmd_status():
    from core.update_checker import UpdateState
    from vibe.upgrade import blocked_upgrade_for_cli, last_package_space_check, package_space_detail

    payload = _present_status_device_storage(json.loads(_render_status()))
    payload.update(last_package_space_check())
    status = UpdateState.load().package_status(__version__)
    if status["state"] != "ok":
        payload["auto_update_status"] = status
        if status["reason"] == "insufficient_free_space" and status.get("path") and all(
            isinstance(status.get(k), int) for k in ("required_bytes", "available_bytes")
        ):
            status["message"] = package_space_detail(status["required_bytes"], status["available_bytes"], status["path"])
            if status.get("cache_hint_eligible") is True:
                status["hint"] = i18n_t("storage.update.cliCacheHint", "en")
    if blocked := blocked_upgrade_for_cli(__version__):
        payload["upgrade_result"] = blocked
    _print_cli_payload("service_status", **payload)
    return 0


def _remote_access_result_status(result: dict) -> str:
    if not result.get("ok"):
        return "error"
    if result.get("running"):
        return "running"
    if result.get("paired"):
        return "paired"
    if result.get("enabled"):
        return "enabled"
    return "not paired"


def _print_remote_status(result: dict) -> None:
    print("Remote access:")
    print(f"  Status: {_remote_access_result_status(result)}")
    public_url = result.get("public_url")
    if public_url:
        print(f"  URL: {public_url}")
    if result.get("paired") is not None:
        print(f"  Paired: {'yes' if result.get('paired') else 'no'}")
    if result.get("enabled") is not None:
        print(f"  Enabled: {'yes' if result.get('enabled') else 'no'}")
    if result.get("running") is not None:
        print(f"  Tunnel: {'running' if result.get('running') else 'stopped'}")
    if result.get("binary_found") is not None:
        print(f"  cloudflared: {'found' if result.get('binary_found') else 'not found'}")
    direct = result.get("direct")
    if isinstance(direct, dict):
        print(f"  Direct paths: {'enabled' if direct.get('enabled') else 'disabled'}")
        print(f"  Direct state: {direct.get('state') or 'unknown'} ({direct.get('reason') or 'unknown'})")
        if direct.get("certificate_not_after"):
            print(f"  Direct certificate expiry: {direct['certificate_not_after']}")
        print(f"  Direct transport: {'running' if direct.get('transport_running') else 'stopped'}")
    binding_line = _REMOTE_BINDING_STATUS_LINES.get(result.get("binding_state"))
    if binding_line:
        print(f"  Binding: {binding_line}")
    if result.get("error"):
        print(f"  Error: {result.get('error')}")
    if result.get("detail"):
        print(f"  Detail: {result.get('detail')}")


#: Binding states that need the person at this computer; ordinary states add no line.
_REMOTE_BINDING_STATUS_LINES = {
    "binding_rejected": "refused by avibe.bot. See: vibe remote rebind",
    "pairing_recovery_required": "an earlier attempt is unfinished. Continue it: vibe remote rebind",
    "resetting": "a reset is unfinished. Continue it: vibe remote rebind",
    "unbinding": "being removed on avibe.bot. See: vibe remote rebind",
    "reset_repair_required": "a reset cannot finish. See: vibe remote rebind",
}

#: `vibe remote start` refusals that are about the binding, not the tunnel.
_REMOTE_START_BINDING_REFUSALS = {
    "binding_rejected": (
        "Remote access was not started: avibe.bot is refusing this computer's binding.",
        "See what can be done: vibe remote rebind",
    ),
    "reset_in_progress": (
        "Remote access was not started: a reset of this computer's binding has not finished.",
        "Continue it: vibe remote rebind",
    ),
}


_REMOTE_DISABLED_AFTER_PAIRING = (
    "Pairing saved. Remote access is disabled in this computer's settings and stays disabled."
)


#: The same refusals keyed by the local binding state, for a start that the
#: settings refused before it reached the binding.
_REMOTE_START_BINDING_STATES = {
    "binding_rejected": _REMOTE_START_BINDING_REFUSALS["binding_rejected"],
    "resetting": _REMOTE_START_BINDING_REFUSALS["reset_in_progress"],
    "reset_repair_required": _REMOTE_START_BINDING_REFUSALS["reset_in_progress"],
    "pairing_recovery_required": (
        "Remote access was not started: an earlier attempt to bind this computer has not finished.",
        "Continue it: vibe remote rebind",
    ),
}


def _remote_disabled_lines() -> tuple[str, ...]:
    """The way out when a bound computer has remote access disabled in settings.

    No page and no `vibe remote` command writes that setting, so the sentence
    names it and the file it is in, then the command that works afterwards.
    """
    return (
        "vibe remote start does not turn it on. In the settings file, set",
        "remote_access.vibe_cloud.enabled to true:",
        f"  {paths.get_config_path()}",
        "then run:",
        "  vibe remote start",
    )


def _read_pairing_key_from_args(args) -> str:
    pairing_key = (getattr(args, "pairing_key", None) or "").strip()
    if pairing_key:
        return pairing_key
    try:
        return getpass.getpass("Paste pairing key (input hidden): ").strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def _print_remote_setup_intro() -> None:
    print("Avibe Cloud remote access")
    print("")
    print("This connects your local Avibe Web UI to a private avibe.bot URL.")
    print("Your agent and code still run on this machine; the remote URL only opens the local Web UI through a managed secure tunnel.")
    print("")
    print("Step 1: Get your pairing key")
    print("  1. Open https://avibe.bot")
    print("  2. Sign up or log in")
    print("  3. Create a new remote-access bot")
    print("  4. Claim your personal domain")
    print("  5. Copy the one-time pairing key")
    print("")


def _wait_for_pairing_key_ready() -> bool:
    try:
        input("Press Enter when you have copied the pairing key, or Ctrl+C to cancel.")
        return True
    except (EOFError, KeyboardInterrupt):
        print("")
        return False


def _print_remote_pair_start() -> None:
    print("")
    print("Step 2: Pair this device")


def _print_remote_pair_failure(result: dict) -> None:
    error_code = str(result.get("error") or "unknown_error")
    if error_code in {"invalid_pairing_key", "pairing_key_expired", "pairing_key_used"}:
        print("Pairing key is invalid or expired.", file=sys.stderr)
        print("Create a new pairing key at https://avibe.bot, then run:", file=sys.stderr)
        print("  vibe remote", file=sys.stderr)
        return
    if error_code in {"pairing_request_failed", "backend_http_error"}:
        print("Could not reach Avibe Cloud.", file=sys.stderr)
        print("Check your network connection, then run:", file=sys.stderr)
        print("  vibe remote", file=sys.stderr)
        if result.get("detail"):
            print(f"Detail: {result['detail']}", file=sys.stderr)
        return
    if error_code == "operation_in_progress":
        print("Another change to this computer's binding or domain is running. No pairing key was used.", file=sys.stderr)
        print("When it has finished, run the command again.", file=sys.stderr)
        return
    if error_code == "pairing_local_write_unavailable":
        print("Remote access setup stopped before contacting Avibe Cloud.", file=sys.stderr)
        print("The local config cannot durably accept a pairing, so no pairing key was consumed.", file=sys.stderr)
        if result.get("detail"):
            print(f"Detail: {result['detail']}", file=sys.stderr)
        print("Fix the local config problem, then run:", file=sys.stderr)
        print("  vibe remote", file=sys.stderr)
        return
    if error_code == "pairing_save_failed_after_redeem":
        orphan = result.get("orphaned_binding") or {}
        print("The pairing was redeemed cloud-side but could not be saved locally.", file=sys.stderr)
        if orphan.get("instance_id"):
            print("Orphaned binding: instance {instance_id} (device {device_name}).".format(instance_id=orphan["instance_id"], device_name=orphan.get("device_name") or "unknown"), file=sys.stderr)
        print("The redeemed credentials are kept on this host, so no new pairing key is needed.", file=sys.stderr)
        print("Fix the local config problem, then run:", file=sys.stderr)
        print("  vibe remote pair", file=sys.stderr)
        if result.get("detail"):
            print(f"Detail: {result['detail']}", file=sys.stderr)
        return
    if error_code == "pairing_recovery_invalid":
        print("The saved pairing recovery record is invalid and cannot be replayed.", file=sys.stderr)
        if result.get("detail"):
            print(f"Detail: {result['detail']}", file=sys.stderr)
        return
    if error_code == "pairing_recovery_unavailable":
        print("Local pairing recovery could not start. No new pairing key was consumed.", file=sys.stderr)
        if result.get("detail"):
            print(f"Detail: {result['detail']}", file=sys.stderr)
        print("Fix the local config problem, then run:", file=sys.stderr)
        print("  vibe remote pair", file=sys.stderr)
        return
    if error_code in {
        "pairing_recovery_not_ready", "pairing_superseded_after_redeem", "pairing_redeem_indeterminate",
    }:
        message = (
            "A pairing operation has no durably recorded response. It may still be running or may have consumed the key. A keyless retry cannot recover it."
            if error_code == "pairing_recovery_not_ready"
            else "The pairing outcome is uncertain or was superseded locally. No recoverable response is guaranteed; do not reuse the submitted key."
        )
        print(message, file=sys.stderr)
        print("Check the cloud console and ensure no pairing is still running. To explicitly replace the pending attempt, substitute a fresh key and the intended backend URL in this command (the default backend is https://avibe.bot):", file=sys.stderr)
        print("  vibe remote pair NEW_PAIRING_KEY --backend-url BACKEND_URL", file=sys.stderr)
        if result.get("detail"):
            print(f"Detail: {result['detail']}", file=sys.stderr)
        return
    if error_code == "pairing_recovery_revoked":
        print("The saved pairing recovery was invalidated by a local unpair operation.", file=sys.stderr)
        if result.get("detail"):
            print(f"Detail: {result['detail']}", file=sys.stderr)
        return
    if error_code == "pairing_retirement_failed":
        pairing = result.get("pairing") or {}
        if pairing.get("applied") is False:
            message = (
                "This pairing attempt failed and was not applied. Fix local storage, then retry without a key to clear its failed-operation record."
                if pairing.get("retirement_pending")
                else "This pairing attempt failed and was not applied. Its cleanup could not be recorded. After fixing local storage, supply a fresh pairing key explicitly to 'vibe remote pair'; a keyless retry cannot recover this result."
            )
        else:
            message = "Pairing was applied, but its recovery record could not be retired. Retry without a new key."
        print(message, file=sys.stderr)
        if result.get("detail"):
            print(f"Detail: {result['detail']}", file=sys.stderr)
        if pairing.get("applied") is not False or pairing.get("retirement_pending"):
            print("Retry local pairing recovery with:", file=sys.stderr)
            print("  vibe remote pair", file=sys.stderr)
        return
    if error_code == "pairing_failure_retired":
        print("The failed pairing record was cleared. Get a fresh pairing key, then run the following command to enter it securely:", file=sys.stderr)
        print("  vibe remote pair", file=sys.stderr)
        return
    if error_code == "invalid_pairing_response":
        print("Avibe Cloud returned incomplete pairing data.", file=sys.stderr)
        print("Create a fresh pairing key and run:", file=sys.stderr)
        print("  vibe remote", file=sys.stderr)
        return
    print(f"Remote access setup failed: {error_code}", file=sys.stderr)
    if result.get("detail"):
        print(f"Detail: {result['detail']}", file=sys.stderr)
    print("Run 'vibe remote' to try again.", file=sys.stderr)


def _print_remote_start_failure(start_result: dict) -> None:
    error_code = str(start_result.get("error") or "unknown_error")
    if error_code != "remote_access_disabled":
        print("Remote access is paired, but the tunnel did not start.", file=sys.stderr)
    if error_code == "cloudflared_install_failed":
        print("Avibe could not install cloudflared automatically.", file=sys.stderr)
    elif error_code == "cloudflared_spawn_failed":
        print("Avibe could not launch cloudflared.", file=sys.stderr)
    elif error_code == "cloudflared_exited":
        print("cloudflared exited immediately after launch.", file=sys.stderr)
    elif error_code == "remote_access_disabled":
        # The same state as a pairing that starts nothing: the same words.
        print(_REMOTE_DISABLED_AFTER_PAIRING, file=sys.stderr)
        for line in _remote_disabled_lines():
            print(line, file=sys.stderr)
        return
    else:
        print(f"Reason: {error_code}", file=sys.stderr)
    if start_result.get("detail"):
        print(f"Detail: {start_result['detail']}", file=sys.stderr)
    print("After fixing the issue, run:", file=sys.stderr)
    print("  vibe remote start", file=sys.stderr)


def _print_remote_pair_success(result: dict, start_result: dict) -> None:
    print("")
    if not start_result.get("ok"):
        print("Step 3: Pairing saved")
        _print_remote_start_failure(start_result)
        return
    print("Step 3: Remote access is ready")
    public_url = result.get("public_url")
    if public_url:
        print("Open:")
        print(f"  {public_url}")
        print("")
        print("This URL opens the Web UI for this local Avibe instance.")
        print("When you open it, sign in with the same avibe.bot account to continue.")
    print("Tunnel: running" if result.get("running") else "Tunnel: ready")
    print("")
    print("Useful commands:")
    print("  vibe remote status   Check the remote URL and tunnel status")
    print("  vibe remote start    Start the tunnel again after a reboot or stop")
    print("  vibe remote stop     Stop remote access without deleting the pairing")


def _print_remote_already_configured(result: dict) -> None:
    print("Remote access is already configured.")
    public_url = result.get("public_url")
    if public_url:
        print("")
        print("Open:")
        print(f"  {public_url}")
        print("")
        print("When you open this URL, sign in with the same avibe.bot account to access this local Web UI.")
    print("")
    print(f"Tunnel: {'running' if result.get('running') else 'stopped'}")
    print("")
    print("Useful commands:")
    print("  vibe remote status   Show the remote URL and tunnel status")
    print("  vibe remote start    Start the tunnel again after a reboot or stop")
    print("  vibe remote stop     Temporarily disable remote access")
    print("")
    print("To bind this computer again, or to another account:")
    print("  vibe remote rebind")
    print("To change the domain, open Devices in Avibe.")


def _run_remote_pair(args, *, guided: bool) -> int:
    from vibe import remote_access

    pending_operation_exists = remote_access.pending_pairing_record_exists()
    if guided:
        current = remote_access.status()
        if current.get("paired") and not pending_operation_exists:
            _print_remote_already_configured(current)
            return 0

    # The guided entry point (``vibe`` / ``vibe remote``) is admitted at the
    # management floor so it can report what is already configured, but past this
    # line it performs exactly what ``vibe remote pair`` does: it writes this
    # machine's identity. Refusing here, before a pairing key is solicited or
    # spent, keeps both entry points on the one Owner answer.
    from vibe.authorization import InstanceAuthorizationError, require_instance_role

    try:
        require_instance_role(None, "owner")
    except InstanceAuthorizationError as exc:
        _print_task_error(
            TaskCliError(
                str(exc),
                code=exc.code,
                details={"command": "vibe remote pair", "minimum_role": exc.minimum_role},
            )
        )
        return 1

    if guided and not pending_operation_exists:
        _print_remote_setup_intro()
        if not _wait_for_pairing_key_ready():
            print("Remote access setup cancelled.")
            return 1
        _print_remote_pair_start()

    provided_pairing_key = (getattr(args, "pairing_key", None) or "").strip()
    if provided_pairing_key or not pending_operation_exists:
        pairing_key = _read_pairing_key_from_args(args)
    else:
        pairing_key = ""
    if not pairing_key and not pending_operation_exists:
        payload = {"ok": False, "error": "missing_pairing_key", "hint": "Run 'vibe remote' to restart setup."}
        if getattr(args, "json", False):
            _print_cli_payload("remote_pair", **payload)
        else:
            print("Pairing failed: missing pairing key.", file=sys.stderr)
            print("Run 'vibe remote' to restart setup.", file=sys.stderr)
        return 1

    if not getattr(args, "json", False):
        print("Pairing this device with Avibe Cloud remote access...", flush=True)
    result = remote_access.pair(
        pairing_key,
        getattr(args, "backend_url", "https://avibe.bot"),
        getattr(args, "device_name", "avibe"),
    )
    start_result = result.get("start") if isinstance(result.get("start"), dict) else {}
    # Pairing over a computer whose remote access was off keeps it off and starts
    # no tunnel. That is the result asked for, not a failed start.
    kept_off = bool(result.get("ok")) and "start" not in result
    # Disabled in settings is one state however the pairing reported it: with no start
    # at all, or with a start that the setting refused.
    settings_disabled = bool(result.get("ok")) and result.get("enabled") is False and (
        kept_off or start_result.get("error") == "remote_access_disabled")
    command_ok = bool(result.get("ok") and (kept_off or settings_disabled or start_result.get("ok")))
    if getattr(args, "json", False):
        payload = {**result, "ok": command_ok}
        if result.get("ok") and not command_ok:
            payload.setdefault("pairing", {"ok": True})
            payload.setdefault("error", str(start_result.get("error") or "remote_start_failed"))
        _print_cli_payload("remote_pair", **payload)
        return 0 if command_ok else 1

    if not result.get("ok"):
        _print_remote_pair_failure(result)
        return 1

    if settings_disabled:
        # Disabled in settings, not switched off: `vibe remote start` refuses it.
        print("")
        print(_REMOTE_DISABLED_AFTER_PAIRING)
        for line in _remote_disabled_lines():
            print(line)
        return 0
    if kept_off:
        print("")
        print("Pairing saved. Remote access was off on this computer and stays off.")
        print("Turn it on with:")
        print("  vibe remote start")
        return 0
    _print_remote_pair_success(result, start_result)
    return 0 if command_ok else 1


def cmd_remote_pair(args):
    return _run_remote_pair(args, guided=False)


def cmd_remote_setup(args):
    return _run_remote_pair(args, guided=True)


def cmd_remote_rebind(args):
    from vibe import remote_rebind

    return remote_rebind.run()


def cmd_remote_reset(args):
    from vibe import remote_rebind

    return remote_rebind.run_reset()


def cmd_remote_status(args):
    from vibe import remote_access, remote_rebind

    try:
        from config.v2_config import V2Config

        config = V2Config.load()
    except Exception:
        config = None  # status() reports its defaults for a config that does not load.
    result = remote_access.status(config)
    if config is not None:
        # The direct lifecycle lives in the UI process. This one only knows
        # the setting, so ask the owner as `remote direct status` does: one
        # bounded local read, and this process's own answer when none comes.
        try:
            live_direct = remote_access.live_direct_status(config)
        except Exception:
            live_direct = None  # The direct block is extra; status itself must still print.
        if live_direct is not None:
            result["direct"] = live_direct
    try:
        binding_state = remote_rebind.read_state()[0]
    except Exception:
        binding_state = None  # The binding note is extra; status itself must still print.
    if binding_state == "resetting":
        try:
            from config.v2_config import V2Config
            from vibe import binding_unbind

            if binding_unbind.device_state(V2Config.load()) == {"state": "unbinding"}:
                binding_state = "unbinding"
        except Exception:
            pass  # Keep the generic reset line.
    if binding_state in _REMOTE_BINDING_STATUS_LINES:
        result["binding_state"] = binding_state
    if getattr(args, "json", False):
        _print_cli_payload("remote_status", **result)
    else:
        _print_remote_status(result)
    return 0 if result.get("ok") else 1


def cmd_remote_start(args):
    from vibe import remote_access

    result = remote_access.start()
    if getattr(args, "json", False):
        _print_cli_payload("remote_start", **result)
    else:
        if result.get("ok"):
            if result.get("started"):
                print("Remote access tunnel started.")
            elif result.get("running"):
                print("Remote access tunnel is already running.")
            else:
                print("Remote access tunnel is ready.")
            if result.get("public_url"):
                print(f"Remote URL: {result['public_url']}")
        elif result.get("error") in _REMOTE_START_BINDING_REFUSALS:
            for line in _REMOTE_START_BINDING_REFUSALS[result["error"]]:
                print(line, file=sys.stderr)
        elif result.get("error") == "remote_access_disabled" and remote_access.status().get("paired"):
            from vibe import remote_rebind

            try:
                binding_state = remote_rebind.read_state()[0]
            except Exception:
                binding_state = None
            if binding_state == "bound":
                print("Remote access was not started: it is disabled in this computer's settings.", file=sys.stderr)
                lines = _remote_disabled_lines()
            else:
                # Start reports the setting before it looks at the binding. The setting is
                # part of what unfinished binding work compares, so a person is never sent
                # to edit it while that work, or a refused binding, is what stands in the way.
                lines = _REMOTE_START_BINDING_STATES.get(binding_state, (
                    "Remote access was not started.", "See what can be done: vibe remote rebind"))
            for line in lines:
                print(line, file=sys.stderr)
        else:
            print(f"Remote access failed to start: {result.get('error') or 'unknown_error'}", file=sys.stderr)
            if result.get("detail"):
                print(str(result["detail"]), file=sys.stderr)
    return 0 if result.get("ok") else 1


def cmd_remote_stop(args):
    from vibe import remote_access

    result = remote_access.stop()
    if getattr(args, "json", False):
        _print_cli_payload("remote_stop", **result)
    else:
        if result.get("ok"):
            print("Remote access tunnel stopped." if result.get("stopped") else "Remote access tunnel is already stopped.")
        else:
            print(f"Remote access failed to stop: {result.get('error') or 'unknown_error'}", file=sys.stderr)
            if result.get("detail"):
                print(str(result["detail"]), file=sys.stderr)
    return 0 if result.get("ok") else 1


def cmd_remote_direct(args):
    from config.v2_config import V2Config, update_config_fields
    from vibe import remote_access

    action = getattr(args, "direct_command", None)
    if action == "relay":
        from vibe.authorization import current_invocation_authority

        if current_invocation_authority() is not None:
            print("Run this command from the instance host shell.", file=sys.stderr)
            return 1
        enabled = args.trial_state == "on"
        from vibe.connection_settings import ConnectionError, adopt_host_enrollment, enroll_from_host, journal as connection_journal
        from config.v2_config import config_file_lock

        with config_file_lock():
            # Consume a released true *before* the first explicit off; neither
            # CLI off nor a Web write can revoke or establish enrollment.
            adopt_host_enrollment()
            if enabled:
                try:
                    enroll_from_host(V2Config.load())
                except ConnectionError as exc:
                    print(exc.code, file=sys.stderr)
                    return 1
            config = update_config_fields(lambda config: config.remote_access.vibe_cloud.set_path_choice("public_relay_trial", enabled))
            connection_journal.legacy_supersede(config, {"public_relay_trial"})
        print(f"Public relay trial setting: {args.trial_state}. Direct-path permission and installation are unchanged.")
        return 0
    if action == "install":
        from core.direct_transport_runtime import DirectTransportRuntimeManager

        result = DirectTransportRuntimeManager(offline=bool(getattr(args, "offline", False))).ensure()
        if getattr(args, "json", False):
            _print_cli_payload("remote_direct_install", **result)
        elif result.get("ok"):
            print("Direct transport installed. The direct-path setting is unchanged.")
        else:
            print(f"Direct transport not installed: {result.get('reason') or 'install_failed'}", file=sys.stderr)
        return 0 if result.get("ok") else 1
    if action in {"on", "off"}:
        enabled = action == "on"

        def apply(config) -> None:
            config.remote_access.vibe_cloud.set_path_choice("direct", enabled)

        from vibe.authorization import current_invocation_authority
        from vibe.connection_settings import ConnectionError, journal as connection_journal
        from config.v2_config import config_file_lock

        authority = current_invocation_authority()
        if authority is not None:
            from vibe.connection_runtime import delegated_direct_change
            try:
                result = delegated_direct_change(authority, enabled)
            except ConnectionError as exc:
                print(exc.code, file=sys.stderr)
                return 1
            except (OSError, ValueError, KeyError, TimeoutError):
                print('Connection change could not be confirmed. Read connection settings before retrying.', file=sys.stderr)
                return 1
            if getattr(args, 'json', False):
                _print_cli_payload('remote_direct', **result)
            else:
                print('Direct setting accepted.' if result['accepted'] else 'Direct setting saved.')
            return 0
        with config_file_lock():
            config = update_config_fields(apply)
            connection_journal.legacy_supersede(config, {"direct"})
        result = remote_access.status(config)
        result["direct_setting_changed"] = enabled
    else:
        config = V2Config.load()
        result = remote_access.status(config)
    live_direct = remote_access.live_direct_status(config, wait_for_setting=action in {"on", "off"})
    if live_direct is not None:
        result["direct"] = live_direct
    elif action in {"on", "off"}:
        from vibe import runtime

        if runtime.recorded_ui_is_gone():
            remote_access._report_runtime_status_async(
                config, event="direct_paths_enabled" if action == "on" else "direct_paths_disabled",
            )
    if getattr(args, "json", False):
        # This dedicated diagnostic must not inherit the ordinary tunnel
        # status's public URL, instance identifiers or filesystem paths.
        _print_cli_payload(
            "remote_direct", ok=bool(result.get("ok")), direct=result.get("direct") or {},
            **({"direct_setting_changed": result["direct_setting_changed"]}
               if "direct_setting_changed" in result else {}),
        )
    else:
        direct = result.get("direct") or {}
        if action == "on":
            print("Direct paths enabled.")
        elif action == "off":
            print("Direct paths disabled.")
        print(f"  State: {direct.get('state') or 'unknown'}")
        print(f"  Reason: {direct.get('reason') or 'unknown'}")
        if direct.get("certificate_not_after"):
            print(f"  Certificate expiry: {direct['certificate_not_after']}")
        print(f"  Transport: {'running' if direct.get('transport_running') else 'stopped'}")
    return 0 if result.get("ok") else 1


def _show_page_result(
    page,
    *,
    kind: str = "show_page",
    message: str,
    previous_payload: dict | None = None,
    extra: dict | None = None,
    include_annotation_guidance: bool = False,
) -> dict:
    from core.show_pages import show_page_payload

    payload = _cli_payload(kind, **show_page_payload(page), message=message)
    if previous_payload:
        payload.update(previous_payload)
    if extra:
        payload.update(extra)
    payload["next_actions"] = _show_page_next_actions(
        payload,
        include_annotation_guidance=include_annotation_guidance,
    )
    return payload


def _show_page_next_actions(payload: dict, *, include_annotation_guidance: bool = False) -> list[str]:
    session_id = payload.get("session_id") or "<session-id>"
    visibility = payload.get("visibility")
    actions = [
        f"Use this local workspace internally: {payload.get('path')}",
        "Do not send implementation details such as local paths to the user unless they ask for them.",
    ]
    active_url = payload.get("active_url")
    if active_url:
        actions.append(f"Send this URL to the user: {active_url}")
    elif visibility == "offline":
        actions.append(f"Bring the page online again with: vibe show update --session-id {session_id} --visibility private")
    elif not payload.get("url_guidance"):
        actions.append("No active URL is available right now.")
    actions.append("Treat the Show Page as the primary collaboration surface; put meaningful updates there first.")
    actions.append("Use visual thinking: diagrams, timelines, maps, comparisons, dashboards, or small prototypes when they help.")
    actions.append("To update the page later, edit src/App.tsx or api/*.ts; the private page hot-reloads when open.")
    if include_annotation_guidance:
        actions.append("Annotations: users can mark up this page; see vibe show marks / reply / annotate.")
    actions.append("For more options, run: vibe show --help")
    return actions


def _print_show_page_error(exc: Exception) -> None:
    code = getattr(exc, "code", "show_page_failed")
    payload = {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "code": code,
        "error": str(exc),
        "help_command": getattr(exc, "help_command", None) or "vibe show --help",
    }
    hint = getattr(exc, "hint", None)
    if hint:
        payload["hint"] = hint
    details = getattr(exc, "details", None)
    if details:
        payload["details"] = details
    print(_json_text(payload, stream=sys.stderr), file=sys.stderr)


def _load_show_page_store(*, read_only: bool = False):
    from core.show_pages import ShowPageStore

    if read_only:
        _ensure_cli_sqlite_state()
        return ShowPageStore(read_only=True)
    return ShowPageStore()


def _show_page_row(page_payload: Mapping[str, object]) -> dict:
    """One Show Page as ``vibe show list`` prints it.

    The row names the page, its visibility, the URL to share, and the workspace to
    edit. ``vibe show status`` prints the rest: the private and public URLs behind
    ``active_url``, access revision, share id, icon token, and history.
    """

    return _present_fields(
        {key: page_payload.get(key) for key in ("session_id", "visibility", "active_url", "path", "updated_at")}
    )


def cmd_show_list(args):
    from core.show_pages import avibe_cloud_connect_guidance, show_page_payload

    store = _load_show_page_store(read_only=True)
    try:
        scope = _resolve_session_list_scope(args, help_command="vibe show list --help")
        page_request = _page_request_from_args(args, help_command="vibe show list --help")
        updated_after = _parse_cli_time_filter(
            getattr(args, "updated_after", None),
            field_name="--updated-after",
            help_command="vibe show list --help",
        )
        updated_before = _parse_cli_time_filter(
            getattr(args, "updated_before", None),
            field_name="--updated-before",
            help_command="vibe show list --help",
        )
        result = store.list_page(
            visibility=getattr(args, "visibility", None),
            session_id=scope.session_id,
            updated_after=updated_after,
            updated_before=updated_before,
            query=getattr(args, "query", None),
            page_request=page_request,
        )
        command = ["vibe", "show", "list", *scope.command_args()]
        _add_optional_arg(command, "--visibility", getattr(args, "visibility", None))
        _add_optional_arg(command, "--updated-after", updated_after)
        _add_optional_arg(command, "--updated-before", updated_before)
        _add_optional_arg(command, "--q", getattr(args, "query", None))
        # Without a reachable URL every row lacks ``active_url`` for the same reason, so
        # the guidance is said once, and only then.
        url_guidance = avibe_cloud_connect_guidance()
        _print_cli_payload(
            "show_pages",
            **scope.payload(),
            count=len(result.items),
            **({"visibility": args.visibility} if getattr(args, "visibility", None) else {}),
            pages=[_show_page_row(show_page_payload(page)) for page in result.items],
            **_paginated_fields(result, command=command),
            **({"url_guidance": url_guidance} if url_guidance else {}),
        )
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        store.close()


def cmd_show_path(args):
    from core.show_pages import ensure_show_page_dir
    from core.show_runtime import ShowRuntimeContext

    store = _load_show_page_store()
    try:
        session_id = _resolve_caller_session_id(args, help_command="vibe show path --help")
        page = store.ensure(session_id)
        page_dir = ensure_show_page_dir(session_id)
        _prewarm_show_page_session_best_effort(
            session_id,
            context=ShowRuntimeContext.PRIVATE.value,
        )
        payload = _show_page_result(
            page,
            message=f"Show Page workspace is ready at {page_dir}.",
            include_annotation_guidance=True,
        )
        _print_json(payload)
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        store.close()


def _prewarm_show_page_session_best_effort(
    session_id: str,
    *,
    context: str,
) -> None:
    if _request_show_page_prewarm_best_effort(session_id, context=context) is None:
        logger.debug("Show Page session prewarm skipped for %s", session_id)


def cmd_show_status(args):
    from core.show_git import show_history_status

    store = _load_show_page_store(read_only=True)
    try:
        session_id = _resolve_caller_session_id(args, help_command="vibe show status --help")
        page = store.get(session_id)
        if page is None:
            raise TaskCliError(
                "No Show Page exists for this session.",
                code="show_page_not_found",
                hint=f"Run `vibe show path --session-id {session_id}` to create the workspace.",
                help_command="vibe show path --help",
                details={"session_id": session_id},
            )
        if getattr(args, "brief", False):
            from core.show_pages import show_page_payload

            _print_json(_cli_payload("show_page", **_show_page_row(show_page_payload(page))))
            return 0
        payload = _show_page_result(
            page,
            message=f"Show Page is {page.visibility}.",
            extra={
                "history": show_history_status(session_id),
                    },
        )
        _print_json(payload)
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        store.close()


def cmd_show_update(args):
    from core.show_pages import public_url, show_page_payload
    from core.show_runtime import ShowRuntimeContext

    store = _load_show_page_store()
    try:
        extra: dict = {}
        session_id = _resolve_caller_session_id(args, help_command="vibe show update --help")

        if getattr(args, "rotate_share", False):
            updated, previous_share_id = store.rotate_share(session_id)
            extra = {
                **extra,
                "previous_public_url": public_url(previous_share_id),
                "previous_share_id": previous_share_id,
                "message_detail": "Previous public share URL was revoked.",
            }
            message = "Public share link rotated."
        elif getattr(args, "share_id", None) is not None:
            # ``is not None`` so an explicit empty --share-id reaches
            # validate_share_id (a clear missing_share_id) instead of falling
            # through to a confusing visibility error.
            updated, previous_share_id = store.set_share_id(session_id, args.share_id)
            extra = {
                **extra,
                "previous_share_id": previous_share_id,
            }
            if previous_share_id and previous_share_id != updated.share_id:
                extra["previous_public_url"] = public_url(previous_share_id)
                extra["message_detail"] = "Previous public share URL was revoked."
            message = "Custom public link set."
        else:
            # Read the prior state for the transition message WITHOUT creating a
            # page first: update_visibility owns the archived guard + ensure, so
            # an archived/terminal session is rejected before any row (and its
            # /show/ route) is materialized. rotate_share / set_share_id guard
            # themselves the same way, so neither needs a pre-ensure either.
            existing = store.get(session_id)
            previous = show_page_payload(existing) if existing else None
            previous_visibility = existing.visibility if existing else "private"
            updated = store.update_visibility(session_id, args.visibility)
            message = f"Show Page is now {updated.visibility}."
            if previous_visibility == "private" and updated.visibility == "public":
                extra["previous_private_url"] = previous["private_url"] if previous else None
            elif previous_visibility == "public" and updated.visibility == "private":
                extra["previous_public_url"] = previous["public_url"] if previous else None
            elif updated.visibility == "offline":
                extra["previous_active_url"] = previous["active_url"] if previous else None
                message = "Show Page has been taken offline. Local files were not deleted."

        if updated.visibility != "offline":
            context = ShowRuntimeContext.SHARED if updated.visibility == "public" else ShowRuntimeContext.PRIVATE
            _prewarm_show_page_session_best_effort(
                updated.session_id,
                context=context.value,
            )
        payload = _show_page_result(updated, message=message, extra=extra)
        _print_json(payload)
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        store.close()


def _read_cli_text_argument(
    *,
    value: str | None,
    file_path: str | None,
    field_name: str,
    help_command: str = "vibe show mark --help",
) -> str:
    if file_path:
        source = sys.stdin.read() if file_path == "-" else Path(file_path).read_text(encoding="utf-8")
        text = source.strip()
    else:
        text = (value or "").strip()
    if not text:
        raise TaskCliError(
            f"{field_name} is required",
            code="invalid_arguments",
            help_command=help_command,
        )
    return text


def _bound_local_ui_host(setup_host: str) -> str:
    """Where this computer's CLI reaches the UI of a bound Avibe: loopback only.

    A saved host that is itself a loopback name or address is kept as written:
    the listener is there, and ``localhost`` may resolve to IPv6 alone, where an
    IPv4 literal would reach nothing. Any other host becomes the loopback
    address of its family. Decided on the literal value; nothing is resolved.
    """
    import ipaddress

    from vibe.desktop_runtime import desktop_loopback_host

    host = setup_host.strip()
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if bare.lower() == "localhost":
        return "localhost"
    try:
        if ipaddress.ip_address(bare).is_loopback:
            return bare
    except ValueError:
        pass
    return desktop_loopback_host(host)


def _local_ui_url(config: V2Config) -> str:
    """The Web UI address ``vibe`` prints and opens on this computer."""
    from vibe.network_position import BindingState, binding_state

    host = config.ui.setup_host
    if binding_state(config) is not BindingState.UNBOUND:
        host = _bound_local_ui_host(host)
        if ":" in host:
            host = f"[{host}]"
    return "http://{}:{}".format(host, config.ui.setup_port)


def _ui_show_events_host(config: V2Config) -> str:
    from vibe.network_position import BindingState, binding_state

    host = (getattr(config.ui, "setup_host", "") or "").strip() or "127.0.0.1"
    if binding_state(config) is not BindingState.UNBOUND:
        host = _bound_local_ui_host(host)
    if host in {"0.0.0.0", "*"}:
        return "127.0.0.1"
    if host == "::":
        return "[::1]"
    if ":" in host and not (host.startswith("[") and host.endswith("]")):
        return f"[{host}]"
    return host


def _local_show_events_targets(session_id: str) -> list[_LocalShowEventsTarget]:
    from config.v2_config import V2Config
    from vibe import runtime
    from urllib.parse import quote

    try:
        config = V2Config.load()
    except Exception:
        return []
    status = runtime.read_status()
    port = getattr(config.ui, "setup_port", None)
    if not status.get("ui_pid") or not port:
        return []
    path = f"/api/show/sessions/{quote(session_id, safe='')}/events"
    configured_host = _ui_show_events_host(config)
    configured_url = f"http://{configured_host}:{int(port)}{path}"
    if configured_host in {"127.0.0.1", "localhost", "[::1]"}:
        return [_LocalShowEventsTarget(configured_url)]

    loopback_url = f"http://127.0.0.1:{int(port)}{path}"
    try:
        ui_pid = int(status["ui_pid"])
    except (TypeError, ValueError):
        ui_pid = None
    return [
        _LocalShowEventsTarget(loopback_url, verify_ui_pid=ui_pid),
        _LocalShowEventsTarget(configured_url),
    ]


def _local_show_events_url(session_id: str) -> str | None:
    from config.v2_config import V2Config
    from vibe import runtime
    from urllib.parse import quote

    try:
        config = V2Config.load()
    except Exception:
        return None
    status = runtime.read_status()
    port = getattr(config.ui, "setup_port", None)
    if not status.get("ui_pid") or not port:
        return None
    return f"http://{_ui_show_events_host(config)}:{int(port)}/api/show/sessions/{quote(session_id, safe='')}/events"


def _local_show_prewarm_targets(session_id: str) -> list[_LocalShowEventsTarget]:
    return [
        _LocalShowEventsTarget(
            f"{target.url.rsplit('/', 1)[0]}/prewarm",
            verify_ui_pid=target.verify_ui_pid,
        )
        for target in _local_show_events_targets(session_id)
    ]


def _show_prewarm_target_matches_ui_pid(url: str, expected_ui_pid: int | None) -> bool:
    from urllib.parse import urlsplit, urlunsplit

    if expected_ui_pid is None:
        return False
    parts = urlsplit(url)
    status_url = urlunsplit((parts.scheme, parts.netloc, "/status", "", ""))
    request = urllib.request.Request(status_url, method="GET", headers={"X-Vibe-Show-Client": "cli"})
    try:
        with urllib.request.urlopen(request, timeout=1) as response:
            payload = json.loads(response.read().decode("utf-8") or "{}")
    except Exception:
        logger.debug("Failed to verify Show Page prewarm loopback target at %s", status_url, exc_info=True)
        return False
    try:
        actual_ui_pid = int(payload.get("ui_pid"))
    except (TypeError, ValueError):
        return False
    return actual_ui_pid == expected_ui_pid


def _request_show_page_prewarm_best_effort(
    session_id: str,
    *,
    context: str,
) -> dict | None:
    from core.show_pages import SHOW_CLI_EVENT_TOKEN_HEADER, show_cli_event_token

    targets = _local_show_prewarm_targets(session_id)
    if not targets:
        return None
    payload = {"context": context}
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Vibe-Show-Client": "cli",
        SHOW_CLI_EVENT_TOKEN_HEADER: show_cli_event_token(),
    }
    for target in targets:
        if target.verify_ui_pid is not None and not _show_prewarm_target_matches_ui_pid(target.url, target.verify_ui_pid):
            logger.debug("Skipping unverified Show Page prewarm loopback target at %s", target.url)
            continue
        url = target.url
        request = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                data = json.loads(response.read().decode("utf-8") or "{}")
                return data if isinstance(data, dict) else None
        except Exception:
            logger.debug("Failed to request Show Page prewarm from live UI at %s", url, exc_info=True)
    return None


def _reserve_dispatching_show_event(session_id: str, payload: dict) -> None:
    """Write a dispatching Show event here, under this invocation's authority.

    A dispatching event is deferred Agent work, and the controller rebuilds that
    turn from the reservation rather than from whatever woke it. The live UI is a
    separate process reached over a local token, so it would resolve a remote
    caller as this machine's Owner and record the wrong authority. Reserving
    first keeps the answer this invocation was admitted under; the POST that
    follows replays the same event id, so the live path still owns publishing and
    dispatch, and an unreachable UI still falls back exactly as before.

    Non-dispatching events start no turn and have no deferred consumer, so they
    stay on the single-write path.

    This reservation is the only point where the caller's authority is still
    known, so its failure is the command's failure. Falling through would hand
    the same turn to the live UI or to the local fallback, and both would write
    it again as this machine's Owner -- turning a refusal into an escalation and
    a storage fault into an unstamped row. Either path may replay this
    reservation once it exists; neither may create a second one after it did not.
    """

    from core.show_session_events import (
        ShowSessionEventStore,
        show_event_request_requests_dispatch,
    )

    if not show_event_request_requests_dispatch(payload):
        return
    store = ShowSessionEventStore()
    try:
        store.append(session_id, payload)
    finally:
        store.close()


def _post_show_event_to_live_ui(session_id: str, payload: dict) -> dict | None:
    from core.show_pages import SHOW_CLI_EVENT_TOKEN_HEADER, show_cli_event_token

    url = _local_show_events_url(session_id)
    if not url:
        return None
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Vibe-Show-Client": "cli",
            SHOW_CLI_EVENT_TOKEN_HEADER: show_cli_event_token(),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            parsed = json.loads(response.read().decode("utf-8"))
    except TimeoutError:
        return _resolve_show_event_after_ambiguous_live_timeout(session_id, payload)
    except urllib.error.HTTPError:
        return None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            return _resolve_show_event_after_ambiguous_live_timeout(session_id, payload)
        return None
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("dispatch_pending") is True:
        return _resolve_show_event_after_ambiguous_live_timeout(session_id, payload)
    return parsed.get("event") if parsed.get("ok") is True else None


def _resolve_show_event_after_ambiguous_live_timeout(
    session_id: str,
    payload: dict,
    *,
    wait_seconds: float = 15.0,
) -> dict | None:
    """Wait for acceptance, then let the caller replay the same reservation."""
    from core.show_session_events import ShowSessionEventStore
    from storage.delivery_states import ADMITTED_DELIVERY_STATES
    event_id = payload.get("id")
    if not isinstance(event_id, str) or not event_id:
        return None
    deadline = time.monotonic() + wait_seconds
    store = ShowSessionEventStore()
    try:
        while True:
            event = store.get_event(session_id, event_id)
            if event is None:
                return None
            delivery = event.get("delivery")
            if isinstance(delivery, dict):
                state = delivery.get("state")
                if state in ADMITTED_DELIVERY_STATES:
                    return event
                if state == "retired":
                    return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)
    finally:
        store.close()


def _post_show_mark_to_live_ui(session_id: str, payload: dict) -> dict | None:
    return _post_show_event_to_live_ui(session_id, payload)


def _post_session_activity_to_live_ui(
    session_id: str,
    *,
    previous_scope_id: Optional[str],
    previous_visibility: Optional[str],
) -> None:
    """Best-effort: ping a running UI so it broadcasts a ``session.activity`` update
    for this session (e.g. after ``vibe session update`` renames it). The CLI writes
    the DB in a separate process from the in-proc SSE broker, so without this the
    rename only shows after a page refresh. Silently no-ops when the UI isn't running
    or is unreachable — it must never affect the CLI command's own result."""
    _post_session_cli_event_to_live_ui(
        session_id,
        {
            "event": "session_updated",
            "previous_scope_id": previous_scope_id,
            "previous_visibility": previous_visibility,
        },
    )


def _post_session_queue_updated_to_live_ui(session_id: str) -> None:
    """Best-effort queue refresh for Web surfaces after an out-of-process CLI write."""

    _post_session_cli_event_to_live_ui(
        session_id,
        {"event": "queue_updated"},
    )


def _post_session_cli_event_to_live_ui(session_id: str, payload: dict) -> None:
    from config.v2_config import V2Config
    from vibe import runtime
    from urllib.parse import quote

    from core.show_pages import SHOW_CLI_EVENT_TOKEN_HEADER, show_cli_event_token

    try:
        config = V2Config.load()
    except Exception:
        return
    status = runtime.read_status()
    port = getattr(config.ui, "setup_port", None)
    if not status.get("ui_pid") or not port:
        return
    url = f"http://{_ui_show_events_host(config)}:{int(port)}/api/sessions/{quote(session_id, safe='')}/cli-activity"
    body = json.dumps(payload).encode("utf-8")
    http_request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Vibe-Show-Client": "cli",
            SHOW_CLI_EVENT_TOKEN_HEADER: show_cli_event_token(),
        },
    )
    try:
        with urllib.request.urlopen(http_request, timeout=3):
            pass
    except (OSError, TimeoutError, urllib.error.URLError, urllib.error.HTTPError):
        pass


def _with_show_event_dispatch(payload: dict) -> dict:
    if isinstance(payload.get("annotation"), dict):
        return {**payload, "annotation": {**payload["annotation"], "dispatch": True}}
    if isinstance(payload.get("payload"), dict):
        return {**payload, "payload": {**payload["payload"], "dispatch": True}}
    event_fields = {"type", "id", "session_id", "sessionId", "created_at", "createdAt", "anchor", "message"}
    event_payload = {key: value for key, value in payload.items() if key not in event_fields}
    return {**payload, "payload": {**event_payload, "dispatch": True}}


def _read_event_json_argument(value: str | None, file_path: str | None) -> dict:
    if value is None and file_path is None:
        return {}
    if value is not None and file_path is not None:
        raise TaskCliError(
            "use either --event-json or --event-json-file, not both",
            code="conflicting_event_json_inputs",
            help_command="vibe show event --help",
        )
    if file_path is not None:
        raw = _read_cli_text_argument(
            value=None,
            file_path=file_path,
            field_name="--event-json-file",
            help_command="vibe show event --help",
        )
    else:
        raw = value or ""
        if raw.startswith("@"):
            raw = _read_cli_text_argument(
                value=None,
                file_path=raw[1:],
                field_name="--event-json",
                help_command="vibe show event --help",
            )
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TaskCliError(
            f"invalid event JSON: {exc}",
            code="invalid_event_json",
            help_command="vibe show event --help",
        ) from exc
    if not isinstance(payload, dict):
        raise TaskCliError(
            "event JSON must be an object",
            code="invalid_event_json",
            help_command="vibe show event --help",
        )
    return payload


def _show_mark_target(args) -> str:
    return _read_cli_text_argument(
        value=args.target,
        file_path=None,
        field_name="target",
        help_command="vibe show mark --help",
    )


def _record_show_mark_event(session_id: str, payload: dict, event_store) -> dict:
    event = _post_show_mark_to_live_ui(session_id, payload)
    return event if event is not None else event_store.append(session_id, payload)


def _reply_target_from_annotation(annotation: dict) -> str:
    anchor = annotation.get("anchor") if isinstance(annotation.get("anchor"), dict) else {}
    payload = annotation.get("payload") if isinstance(annotation.get("payload"), dict) else {}
    scope = str(payload.get("scope") or "default").strip() or "default"
    for key in ("target", "selector"):
        value = str(anchor.get(key) or "").strip()
        if value:
            return value
    mark = str(anchor.get("mark") or "").strip()
    if mark:
        return f"mark-{scope}-{mark}"
    anchor_id = str(anchor.get("id") or "").strip()
    if anchor_id and anchor.get("kind") == "mark":
        return f"mark-{scope}-{anchor_id}"
    return f"annotation:{annotation['id']}"


def _show_mark_body_head(body: object, *, limit: int = 80) -> str:
    text = " ".join(str(body or "").split())
    return text if len(text) <= limit else f"{text[: limit - 3]}..."


def _show_mark_listing(mark: dict) -> dict:
    return {
        "id": mark.get("id"),
        "kind": mark.get("kind"),
        "target": mark.get("target"),
        "body_head": _show_mark_body_head(mark.get("body")),
        "read_state": mark.get("read_state") or "unread",
    }


def cmd_show_mark(args):
    from core.show_pages import ShowPageStore
    from core.show_session_events import ShowSessionEventStore, stable_assistant_mark_id

    page_store = ShowPageStore()
    event_store = ShowSessionEventStore()
    try:
        session_id = _resolve_caller_session_id(args, help_command="vibe show mark --help")
        page = page_store.ensure(session_id)
        target = _show_mark_target(args)
        body = _read_cli_text_argument(
            value=args.message,
            file_path=args.message_file,
            field_name="--message",
            help_command="vibe show mark --help",
        )
        scope = args.scope or "default"
        mark_id = stable_assistant_mark_id(scope=scope, target=target)
        replaced = any(
            mark.get("kind") == "note" and mark.get("scope") == scope and mark.get("target") == target
            for mark in event_store.active_marks(session_id)
        )
        payload = {
            "type": "assistant.mark.created",
            "mark": {
                "id": mark_id,
                "scope": scope,
                "target": target,
                "body": body,
            },
        }
        # Either flag alone is a valid invocation -- the parser advertises them
        # independently -- and `--anchor-text` is the one the chat transcript reads
        # to tell the user where a mark landed, so nesting it under the selector
        # dropped exactly the copy that locates the mark for a human.
        anchor = {
            key: value
            for key, value in (("selector", args.anchor_selector), ("text", args.anchor_text))
            if value
        }
        if anchor:
            payload["anchor"] = anchor
        event = _record_show_mark_event(session_id, payload, event_store)
        result = _show_page_result(
            page,
            kind="show_mark",
            message="Assistant mark replaced." if replaced else "Assistant mark recorded.",
            extra={
                        "event": event,
                "event_id": event["id"],
                "mark_id": mark_id,
                "message_id": event.get("message_id"),
                "replaced": replaced,
            },
        )
        _print_json(result)
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        page_store.close()
        event_store.close()


def cmd_show_reply(args):
    from core.show_pages import ShowPageStore
    from core.show_session_events import ShowSessionEventStore, stable_assistant_mark_id

    page_store = ShowPageStore()
    event_store = ShowSessionEventStore()
    try:
        session_id = _resolve_caller_session_id(args, help_command="vibe show reply --help")
        annotation = event_store.get_annotation_event(session_id, args.show_event_id)
        if annotation is None:
            recent_ids = event_store.recent_annotation_event_ids(session_id)
            recent_text = ", ".join(recent_ids) if recent_ids else "none"
            raise TaskCliError(
                f"Annotation event {args.show_event_id!r} was not found in this session. "
                f"Recent annotation event ids: {recent_text}.",
                code="show_annotation_not_found",
                hint="Use an event id dispatched for this Agent Session.",
                help_command="vibe show reply --help",
                details={"recent_annotation_event_ids": recent_ids},
            )

        page = page_store.ensure(session_id)
        body = _read_cli_text_argument(
            value=args.message,
            file_path=args.message_file,
            field_name="--message",
            help_command="vibe show reply --help",
        )
        annotation_payload = annotation.get("payload") or {}
        scope = str(annotation_payload.get("scope") or "default").strip() or "default"
        target = _reply_target_from_annotation(annotation)
        mark_id = stable_assistant_mark_id(scope=scope, reply_to=annotation["id"])
        replaced = any(mark.get("replyTo") == annotation["id"] for mark in event_store.active_marks(session_id))
        payload = {
            "type": "assistant.mark.created",
            "mark": {
                "id": mark_id,
                "scope": scope,
                "target": target,
                "body": body,
                "replyTo": annotation["id"],
            },
            "anchor": dict(annotation.get("anchor") or {}),
        }
        event = _record_show_mark_event(session_id, payload, event_store)
        replacement_notice = None
        if replaced:
            replacement_notice = "This annotation already had a reply; the active reply was replaced. Run: vibe show marks"
        result = _show_page_result(
            page,
            kind="show_reply",
            message="Show Page reply replaced." if replaced else "Show Page reply recorded.",
            extra={
                        "event": event,
                "event_id": event["id"],
                "mark_id": mark_id,
                "reply_to": annotation["id"],
                "replaced": replaced,
                **({"replacement_notice": replacement_notice} if replacement_notice else {}),
            },
        )
        _print_json(result)
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        page_store.close()
        event_store.close()


def cmd_show_marks(args):
    from core.show_session_events import ShowSessionEventStore

    _ensure_cli_sqlite_state()
    event_store = ShowSessionEventStore(read_only=True)
    try:
        session_id = _resolve_caller_session_id(args, help_command="vibe show marks --help")
        page_request = _page_request_from_args(args, help_command="vibe show marks --help")
        marks = [_show_mark_listing(mark) for mark in event_store.active_marks(session_id)]
        page = page_sequence(marks, page_request)
        command = ["vibe", "show", "marks", "--session-id", session_id]
        _print_cli_payload(
            "show_marks",
            session_id=session_id,
            count=len(page.items),
            marks=page.items,
            **_paginated_fields(page, command=command),
            )
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        event_store.close()


def cmd_show_unmark(args):
    from core.show_session_events import ShowSessionEventStore

    event_store = ShowSessionEventStore()
    try:
        session_id = _resolve_caller_session_id(args, help_command="vibe show unmark --help")
        active_marks = event_store.active_marks(session_id)
        results = []
        succeeded = 0
        for identifier in args.identifiers:
            matches = [
                mark for mark in active_marks if mark.get("id") == identifier or mark.get("target") == identifier
            ]
            if not matches:
                results.append({"input": identifier, "ok": False, "error": "active mark not found"})
                continue

            resolved_ids = []
            event_ids = []
            errors = []
            for mark in matches:
                mark_payload = {
                    key: mark[key]
                    for key in ("id", "scope", "target", "body", "createdAt", "updatedAt", "replyTo")
                    if mark.get(key) is not None
                }
                try:
                    event = _record_show_mark_event(
                        session_id,
                        {"type": "assistant.mark.resolved", "mark": mark_payload, "anchor": mark.get("anchor") or {}},
                        event_store,
                    )
                except Exception as exc:
                    errors.append(str(exc))
                    continue
                resolved_ids.append(mark["id"])
                event_ids.append(event["id"])
                active_marks = [candidate for candidate in active_marks if candidate.get("id") != mark["id"]]

            item_ok = bool(resolved_ids)
            if item_ok:
                succeeded += 1
            results.append(
                {
                    "input": identifier,
                    "ok": item_ok,
                    "mark_ids": resolved_ids,
                    "event_ids": event_ids,
                    **({"errors": errors} if errors else {}),
                }
            )

        _print_json(
            {
                **_cli_payload(
                    "show_unmark",
                    session_id=session_id,
                    succeeded=succeeded,
                    failed=len(results) - succeeded,
                    results=results,
                            ),
                # A partial result is still a result; ``ok`` is false only when nothing resolved.
                "ok": succeeded > 0,
            }
        )
        return 0 if succeeded > 0 else 1
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        event_store.close()


def cmd_show_event(args):
    from core.show_pages import ShowPageStore

    page_store = ShowPageStore()
    event_id_for_retry = None
    try:
        session_id = _resolve_caller_session_id(args, help_command="vibe show event --help")
        page = page_store.ensure(session_id)
        payload = _read_event_json_argument(args.event_json, args.event_json_file)
        if args.type:
            payload = {**payload, "type": args.type}
        if args.dispatch:
            payload = _with_show_event_dispatch(payload)
        event_id = payload.get("id")
        payload["id"] = (
            event_id.strip()
            if isinstance(event_id, str) and event_id.strip()
            else f"show_evt_{uuid4().hex[:16]}"
        )
        event_id_for_retry = payload["id"]
        _reserve_dispatching_show_event(session_id, payload)
        event = _post_show_event_to_live_ui(session_id, payload)
        if event is None:
            # The local bridge handles both shapes: non-dispatch events are
            # immediately visible, while any normalized dispatch:true event
            # reserves and synchronously settles through the unified entry.
            from vibe.ui_server import record_local_show_event

            event = record_local_show_event(session_id, payload)
        result = _show_page_result(
            page,
            kind="show_event",
            message="Show event recorded.",
            extra={
                        "event": event,
                "event_id": event["id"],
                "message_id": event.get("message_id"),
            },
        )
        _print_json(result)
        return 0
    except Exception as exc:
        if event_id_for_retry:
            details = getattr(exc, "details", None)
            retry_details = dict(details) if isinstance(details, dict) else {}
            retry_details["event_id"] = event_id_for_retry
            exc.details = retry_details
        _print_show_page_error(exc)
        return 1
    finally:
        page_store.close()


def cmd_show_annotate(args):
    from core.show_pages import ShowPageStore
    from core.show_session_events import ShowSessionEventStore

    page_store = ShowPageStore()
    event_store = None
    try:
        session_id = _resolve_caller_session_id(
            args,
            help_command="vibe show annotate --help",
        )
        if not (args.annotation_on or args.annotation_off or args.mode):
            raise TaskCliError(
                "pass --on, --off, or --mode",
                code="invalid_arguments",
                help_command="vibe show annotate --help",
            )
        if args.annotation_off and args.mode:
            raise TaskCliError(
                "--off cannot be combined with --mode",
                code="invalid_arguments",
                help_command="vibe show annotate --help",
            )

        page, _created = page_store.ensure_active(session_id)
        if args.annotation_on:
            control = {"action": "enable", **({"mode": args.mode} if args.mode else {})}
        elif args.annotation_off:
            control = {"action": "disable"}
        else:
            control = {"action": "set-mode", "mode": args.mode}
        payload = {"type": "system.annotation.control", "payload": control}
        event = _post_show_event_to_live_ui(session_id, payload)
        if event is None:
            event_store = ShowSessionEventStore()
            event = event_store.append(session_id, payload)

        result = _show_page_result(
            page,
            kind="show_annotation",
            message="Annotation control recorded.",
            extra={
                        "event": event,
                "event_id": event["id"],
                "message_id": event.get("message_id"),
            },
        )
        _print_json(result)
        return 0
    except Exception as exc:
        _print_show_page_error(exc)
        return 1
    finally:
        page_store.close()
        if event_store is not None:
            event_store.close()


def cmd_show(args):
    if args.show_command is None:
        args.show_help_parser.print_help()
        return 0
    if args.show_command == "list":
        return cmd_show_list(args)
    if args.show_command == "path":
        return cmd_show_path(args)
    if args.show_command == "status":
        return cmd_show_status(args)
    if args.show_command == "update":
        return cmd_show_update(args)
    if args.show_command == "mark":
        return cmd_show_mark(args)
    if args.show_command == "reply":
        return cmd_show_reply(args)
    if args.show_command == "marks":
        return cmd_show_marks(args)
    if args.show_command == "unmark":
        return cmd_show_unmark(args)
    if args.show_command == "event":
        return cmd_show_event(args)
    if args.show_command == "annotate":
        return cmd_show_annotate(args)
    raise TaskCliError(
        "show command is required",
        code="invalid_arguments",
        help_command="vibe show --help",
    )


def _doctor_repair_requested(args) -> bool:
    return bool(
        getattr(args, "fix", False)
        or getattr(args, "doctor_action", None) == "repair"
    )


def _print_doctor_repair_result(result: dict) -> None:
    title = i18n_t("doctor.repairTitle")
    if result.get("dry_run"):
        title += i18n_t("doctor.dryRunSuffix")
    print(f"\n  {title}")
    print("  " + "=" * 40)
    for item in result.get("results", []):
        status = item.get("status")
        if status in {"repaired", "planned"}:
            icon = "\033[32m✓\033[0m"
        elif status == "skipped":
            icon = "\033[33m!\033[0m"
        else:
            icon = "\033[31m✗\033[0m"
        print(f"  {icon} {item.get('target')}: {item.get('message')}")
    print()


def cmd_doctor(args=None):
    if args is not None and _doctor_repair_requested(args):
        targets = list(getattr(args, "doctor_repair_targets", []) or [])
        dry_run = bool(getattr(args, "dry_run", False))
        if not dry_run and not getattr(args, "yes", False) and not _confirm_doctor_repair(targets):
            print(i18n_t("doctor.repairNotRun"), file=sys.stderr)
            return 2
        result = _repair_doctor_targets(
            targets,
            dry_run=dry_run,
            deep=bool(getattr(args, "doctor_deep", False)),
        )
        if getattr(args, "json", False):
            payload = dict(result)
            kind = payload.pop("kind", "doctor_repair")
            _print_cli_payload(kind, **payload)
        else:
            _print_doctor_repair_result(result)
        return 0 if result.get("ok") else 1

    deep = bool(getattr(args, "doctor_deep", False)) if args is not None else False
    result = _doctor(deep=deep)
    if getattr(args, "json", False):
        _print_cli_payload("doctor_report", **result)
        return 0 if result["ok"] else 1

    # Terminal-friendly output
    print(f"\n  {i18n_t('doctor.title')}")
    print("  " + "=" * 40)

    for group in result.get("groups", []):
        print(f"\n  {group['name']}")
        print("  " + "-" * 30)
        for item in group.get("items", []):
            status = item["status"]
            if status == "pass":
                icon = "\033[32m✓\033[0m"  # Green checkmark
            elif status == "warn":
                icon = "\033[33m!\033[0m"  # Yellow warning
            else:
                icon = "\033[31m✗\033[0m"  # Red X

            print(f"  {icon} {item['message']}")
            if item.get("action"):
                print(f"      → {item['action']}")

    summary = result.get("summary", {})
    print("\n  " + "-" * 30)
    print(
        f"  \033[32m{i18n_t('doctor.summary.passed', count=summary.get('pass', 0))}\033[0m  "
        f"\033[33m{i18n_t('doctor.summary.warnings', count=summary.get('warn', 0))}\033[0m  "
        f"\033[31m{i18n_t('doctor.summary.failed', count=summary.get('fail', 0))}\033[0m"
    )
    print()

    return 0 if result["ok"] else 1


def cmd_screenshot(args):
    from vibe.screenshot import ScreenshotError, capture_screenshot

    try:
        result = capture_screenshot(getattr(args, "output", None))
    except ScreenshotError as exc:
        if getattr(args, "json", False):
            _print_task_error(TaskCliError(str(exc), code="screenshot_failed"))
        else:
            print(f"Screenshot failed: {exc}", file=sys.stderr)
        return 1

    if getattr(args, "json", False):
        _print_cli_payload("screenshot", path=str(result.path), backend=result.backend)
    else:
        print(str(result.path))
    return 0


def cmd_version(args=None):
    """Show current version."""
    if getattr(args, "json", False):
        _print_cli_payload("version", version=__version__)
        return 0
    print(f"avibe-os {__version__}")
    return 0


def get_latest_version() -> dict:
    """Fetch latest version info from PyPI.

    Returns:
        {"current": str, "latest": str, "has_update": bool, "error": str|None}
    """
    from vibe.upgrade import get_latest_version_info, prerelease_updates_enabled

    return get_latest_version_info(__version__, prereleases=prerelease_updates_enabled())


def _report_desktop_update_check(*, json_output: bool) -> int:
    """Report the desktop app's last check, the same snapshot ``/api/version`` relays."""
    from vibe.desktop_update_status import desktop_update_snapshot

    info = desktop_update_snapshot(__version__)
    if json_output:
        if info["error"]:
            _print_task_error(
                TaskCliError(
                    f"Failed to check for updates: {info['error']}",
                    code="update_check_failed",
                    hint="Check for updates in the Avibe desktop app on this computer.",
                    details={**info, "desktop_managed": True},
                )
            )
            return 1
        _print_cli_payload("update_check", **info, desktop_managed=True)
        return 0
    print(f"Current version: {info['desktop_version'] or __version__}")
    print("Updates are delivered with the Avibe desktop app.")
    checked = f" (checked {info['checked_at']})" if info["checked_at"] else ""
    if info["error"]:
        print(f"\033[33m{info['error']}{checked} Check for updates in the desktop app.\033[0m")
        return 1
    if info["has_update"]:
        print(f"\033[32mNew version available: {info['latest']}{checked}\033[0m")
        print("\nInstall it from the Avibe desktop app.")
    elif info["phase"] == "current":
        print(f"\033[32mYou are using the latest version.{checked}\033[0m")
    elif info["phase"] == "disabled":
        print("This build of the desktop app cannot update itself. Install a newer release manually.")
    else:
        print("The desktop app has not reported an update check yet.")
    return 0


def cmd_check_update(args=None):
    """Check for available updates."""
    from vibe.upgrade import is_desktop_managed_runtime, self_update_block

    if is_desktop_managed_runtime():
        return _report_desktop_update_check(json_output=getattr(args, "json", False))
    if getattr(args, "json", False):
        info = get_latest_version()
        if info["error"]:
            _print_task_error(
                TaskCliError(
                    f"Failed to check for updates: {info['error']}",
                    code="update_check_failed",
                    details={"current": info.get("current") or __version__},
                )
            )
            return 1
        if info["has_update"] and (block := self_update_block(language="en")):
            info = {**info, "self_update_block": block}
        _print_cli_payload("update_check", **info, desktop_managed=False)
        return 0
    print(f"Current version: {__version__}")
    print("Checking for updates...")

    info = get_latest_version()

    if info["error"]:
        print(f"\033[33mFailed to check for updates: {info['error']}\033[0m")
        return 1

    if info["has_update"]:
        print(f"\033[32mNew version available: {info['latest']}\033[0m")
        if block := self_update_block(language="en"):
            print(f"\n{block['message']}")
        else:
            print(f"\nRun '\033[1mvibe upgrade\033[0m' to update.")
    else:
        print("\033[32mYou are using the latest version.\033[0m")

    return 0


def _wait_for_upgrade_restart(job_id: str, timeout: float = 8.0) -> dict | None:
    """The scheduler seeded this job before returning. Never wait on a replacement job."""
    from vibe import runtime

    deadline = time.monotonic() + timeout
    while True:
        job = runtime.read_json(runtime.get_restart_status_path())
        if not isinstance(job, dict) or job.get("job_id") != job_id:
            return None
        if isinstance(job.get("ok"), bool):
            return job
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(0.2, remaining))


def cmd_upgrade():
    """Upgrade avibe-os to the latest version."""
    from core.install_integrity import verify_python_environment
    from vibe.restart_supervisor import schedule_restart
    from vibe.upgrade import (
        UPGRADE_INSTALL_TIMEOUT_SECONDS,
        UpgradeSpaceError,
        package_space_detail,
        _candidate_python,
        activate_upgrade_candidate,
        activation_block_reason,
        atomic_upgrade_lock,
        blocked_upgrade_for_cli,
        build_upgrade_plan,
        defer_upgrade_activation,
        discard_atomic_uv_install_generation,
        execute_upgrade_plan,
        get_deferred_activation_log_path,
        get_safe_cwd,
        is_desktop_managed_runtime,
        launcher_is_current_process,
        record_install_blocked_locked,
        record_install_locked,
        restart_is_pending,
        self_update_block,
        should_skip_show_runtime_prepare,
        upgrade_download_help,
        verify_upgrade_candidate,
    )

    print(f"Current version: {__version__}")
    if is_desktop_managed_runtime():
        print("This Runtime is managed by the Avibe desktop app. Update the app to update Avibe.")
        return 0
    if block := self_update_block(language="en"):
        _emit_upgrade_advisory(block["message"])
        return 2
    if blocked := blocked_upgrade_for_cli(__version__):
        if blocked.get("startup_refusal"):
            _emit_upgrade_advisory(f"Update installed but not started. {blocked['detail']}")
        else:
            _emit_upgrade_advisory(_CLI_UPGRADE_RESTART_BLOCKED_MESSAGE)
        return 2
    print("Checking for updates...")

    info = get_latest_version()

    if info["error"]:
        print(f"\033[33mFailed to check for updates: {info['error']}\033[0m")
    elif not info["has_update"]:
        print("\033[32mYou are already using the latest version.\033[0m")
        return 0
    else:
        print(f"New version available: {info['latest']}")

    current_vibe_path = cache_running_vibe_path()
    try:
        plan = build_upgrade_plan(
            vibe_path=current_vibe_path,
            target_version=info.get("latest"),
            package_spec=info.get("package_spec"),
        )
    except ValueError as exc:
        print(f"\033[31mUpdate failed: {exc}\033[0m")
        return 1
    if info["error"]:
        print("Attempting update anyway...")
    print("\nUpdating...")
    if plan.preflight_error:
        print(f"\033[31mUpdate cannot be activated safely: {plan.preflight_error}\033[0m")
        return 1
    print(f"Using {plan.method}: {' '.join(plan.command)}")
    runtime_was_running = _runtime_process_was_running()

    # Use a stable directory as cwd to avoid issues when running from a
    # directory that uv may delete during upgrade (e.g. inside the uv tool venv).
    safe_cwd = get_safe_cwd()
    restart = None
    restart_error = None
    deferred_activation = False
    deferred_activation_log = None
    deferred_activation_log_error = None
    restart_python = None
    activation_outcome = None
    activation_committed = False
    activation_postcommit_error = None

    try:
        with atomic_upgrade_lock():
            if restart_is_pending():
                print("\033[31mUpdate already has a restart in progress; wait for it to finish.\033[0m")
                return 1
            if plan.activation is not None and activation_block_reason(plan.activation) == "superseded":
                print("\033[31mUpdate was superseded by another activation; retry the update.\033[0m")
                return 1
            plan = record_install_locked(info.get("latest"), plan, safe_cwd)
            result = execute_upgrade_plan(
                plan,
                run=subprocess.run,
                capture_output=True,
                text=True,
                cwd=safe_cwd,
                timeout=UPGRADE_INSTALL_TIMEOUT_SECONDS,
            )
            if result.returncode == 0 and plan.activation is not None:
                verified_for_deferred_launch = False
                try:
                    if os.name == "nt" and launcher_is_current_process(plan.activation.launcher):
                        candidate_result = verify_upgrade_candidate(plan.activation)
                        if not candidate_result.ok:
                            raise RuntimeError(candidate_result.detail)
                        verified_for_deferred_launch = True
                        deferred_process = defer_upgrade_activation(
                            plan.activation,
                            parent_pid=os.getpid(),
                            restart_required=runtime_was_running,
                            prepare_show_runtime=not should_skip_show_runtime_prepare(),
                        )
                        activation_committed = True
                        deferred_activation = True
                        try:
                            deferred_activation_log = get_deferred_activation_log_path(deferred_process)
                        except Exception as exc:  # noqa: BLE001
                            deferred_activation_log_error = str(exc)
                    else:
                        restart_python = _candidate_python(plan.activation.candidate_launcher)
                        activation_outcome = activate_upgrade_candidate(plan.activation)
                        activation_committed = True
                except Exception as exc:  # noqa: BLE001
                    activation_committed = activation_committed or plan.activation.committed
                    if not activation_committed and verified_for_deferred_launch:
                        # The candidate passed verification. Let the ordinary upgrade failure
                        # path discard it and report the helper launch error.
                        raise
                    if not activation_committed:
                        discard_atomic_uv_install_generation(plan.activation.candidate_launcher)
                        print(f"\033[31mUpdate candidate failed integrity verification: {exc}\033[0m")
                        return 1
                    deferred_activation = deferred_activation or (
                        os.name == "nt" and launcher_is_current_process(plan.activation.launcher)
                    )
                    activation_postcommit_error = str(exc)
                    logger.warning("Upgrade activation completed with a post-commit error", exc_info=True)
            elif result.returncode != 0 and plan.activation is not None:
                discard_atomic_uv_install_generation(plan.activation.candidate_launcher)
            if result.returncode == 0 and plan.activation is None and plan.method == "pip":
                integrity = verify_python_environment(sys.executable)
                if not integrity.ok:
                    print(f"\033[31mUpdate installed an incomplete Python environment: {integrity.detail}\033[0m")
                    return 1
            if result.returncode == 0 and runtime_was_running and not deferred_activation:
                try:
                    restart = schedule_restart(
                        delay_seconds=0.0,
                        vibe_path=current_vibe_path,
                        trigger="upgrade",
                        prepare_show_runtime=not should_skip_show_runtime_prepare(),
                        **({"python_executable": str(restart_python)} if restart_python else {}),
                    )
                except Exception as exc:
                    restart_error = exc
                    record_install_blocked_locked()
                    logger.debug("Upgrade installed, but restart scheduling failed: %s", exc)
        if result.returncode == 0:
            if not deferred_activation and restart is None and restart_error is None:
                _prepare_show_runtime_after_install(current_vibe_path)
            if restart is None and restart_error is None and not deferred_activation:
                print("\033[32mUpdate successful!\033[0m")
            if activation_postcommit_error:
                _emit_upgrade_advisory(
                    f"Update activated the new version, but post-activation cleanup reported: "
                    f"{activation_postcommit_error}"
                )
            if activation_outcome is not None:
                _emit_activation_notice(activation_outcome)
            if deferred_activation:
                print("Update validated; launcher activation will complete after this command exits.")
                if deferred_activation_log_error is not None:
                    _emit_upgrade_advisory(
                        f"Deferred activation diagnostics unavailable: {deferred_activation_log_error}"
                    )
                else:
                    _emit_deferred_activation_notice(deferred_activation_log)
                if runtime_was_running:
                    print("Restart will be scheduled by the activation helper.")
                return 0
            if restart_error is not None:
                _emit_upgrade_advisory(_CLI_UPGRADE_RESTART_BLOCKED_MESSAGE)
                return 2
            if restart is not None:
                print("Update installed. Restart scheduled to use the new version.")
                _print_restart_job(restart)
                # Outside the installation lock: the supervisor needs it to proceed.
                completed = _wait_for_upgrade_restart(restart["job_id"])
                if completed is not None:
                    if completed["ok"]:
                        print("Update successful! The service is running.")
                        return 0
                    print(f"Update installed but not started. {completed.get('error') or 'Restart failed.'}")
                    return 2
                print("Run `vibe status` to inspect the restart result and database migration progress.")
            else:
                print("Avibe was not running; the new version will be used next time you start it.")
            return 0
        else:
            print(f"\033[31mUpdate failed:\033[0m\n{result.stderr}")
            print(upgrade_download_help(plan.method))
            return 1
    except UpgradeSpaceError as exc:
        print(package_space_detail(exc.required_bytes, exc.available_bytes, exc.path))
        if exc.cache_hint_eligible:
            print(i18n_t("storage.update.cliCacheHint", "en"))
        return 1
    except Exception as e:
        if plan.activation is not None:
            activation_committed = activation_committed or plan.activation.committed
        if plan.activation is not None and not activation_committed:
            discard_atomic_uv_install_generation(plan.activation.candidate_launcher)
        if restart_error is not None:
            _emit_upgrade_advisory(_CLI_UPGRADE_RESTART_BLOCKED_MESSAGE)
            return 2
        if activation_committed:
            _emit_upgrade_advisory(
                f"Update activated the new version, but post-activation reporting failed: {e}"
            )
            return 0
        print(f"\033[31mUpdate failed: {e}\033[0m")
        print(upgrade_download_help(plan.method))
        return 1


def _show_runtime_manager_from_args(args):
    from core.show_runtime import ShowRuntimeManager

    offline = True if getattr(args, "offline", False) else None
    return ShowRuntimeManager(
        runtime_source=getattr(args, "source", None),
        manifest_path=getattr(args, "manifest", None),
        manifest_url=getattr(args, "manifest_url", None),
        offline=offline,
        force_install=bool(getattr(args, "force", False)),
    )


def _git_runtime_status() -> dict:
    try:
        from core.git_runtime import git_runtime_status

        return git_runtime_status()
    except Exception as exc:  # noqa: BLE001
        return {
            "id": "git",
            "resolution": "none",
            "path": None,
            "version": None,
            "reason": str(exc),
        }


def _git_prepare_satisfies_strict(result: dict) -> bool:
    if result.get("ok"):
        return True
    return result.get("reason") in {
        "git_platform_unsupported",
        "git_runtime_unpublished",
    }


def _print_runtime_status(payload: dict) -> None:
    print("Show Runtime:")
    print(f"  Provider: {payload.get('provider')}")
    print(f"  Platform: {payload.get('platform')}")
    print(f"  Node: {'available' if payload.get('node_available') else 'missing'}")
    manifest = payload.get("manifest") or {}
    if manifest:
        print(f"  Manifest runtime: {manifest.get('runtime_version')}")
        print(f"  Manifest sha256: {manifest.get('sha256')}")
        print(f"  Manifest source: {manifest.get('source')}")
    archive = payload.get("archive") or {}
    if archive:
        print(f"  Archive: {archive.get('name')}")
        print(f"  Archive sha256: {archive.get('sha256')}")
    install = _show_runtime_install(payload)
    print(f"  Installed: {'yes' if install.get('state') == 'installed' else 'no'}")
    if install.get("install_dir"):
        print(f"  Install dir: {install.get('install_dir')}")
    if payload.get("reason"):
        print(f"  Reason: {payload.get('reason')}")
    git = payload.get("git") or {}
    print("Git Runtime:")
    print(f"  Resolution: {git.get('resolution') or 'none'}")
    print(f"  Version: {git.get('version') or 'unknown'}")
    if git.get("path"):
        print(f"  Path: {git['path']}")
    agent_git = git.get("agent") or {}
    print(f"  Agent PATH resolution: {agent_git.get('resolution') or 'none'}")
    if agent_git.get("path"):
        print(f"  Agent PATH: {agent_git['path']}")
    managed_git = git.get("managed") or {}
    if managed_git.get("reason"):
        print(f"  Managed runtime: {managed_git['reason']}")


def cmd_runtime(args) -> int:
    manager = _show_runtime_manager_from_args(args)
    command = getattr(args, "runtime_command", None)
    if command == "status":
        payload = manager.status()
        payload["git"] = _git_runtime_status()
        if getattr(args, "json", False):
            _print_cli_payload("runtime_status", **payload)
        else:
            _print_runtime_status(payload)
        return 0
    if command == "prepare":
        offline = True if getattr(args, "offline", False) else None
        payload = manager.prepare(force=getattr(args, "force", False), offline=offline)
        force = bool(getattr(args, "force", False))
        askill = _ensure_askill_during_prepare(offline=bool(offline), force=force)
        tmux = _ensure_tmux_during_prepare(offline=bool(offline), force=force)
        git = _ensure_git_during_prepare(offline=offline, force=force)
        ripgrep = _ensure_ripgrep_during_prepare(offline=offline, force=force)
        cloudflared = _ensure_cloudflared_during_prepare(offline=offline, force=force)
        avault = _ensure_avault_during_prepare(offline=bool(offline), force=force)
        model_hub_engine = _ensure_model_hub_engine_during_prepare(
            offline=bool(offline),
            force=force,
        )
        payload["askill"] = askill
        payload["avault"] = avault
        payload["model_hub_engine"] = model_hub_engine
        payload["tmux"] = tmux
        payload["git"] = git
        payload["ripgrep"] = ripgrep
        payload["cloudflared"] = cloudflared
        install = payload.get("install") if isinstance(payload.get("install"), dict) else {}
        policy = payload.get("policy") if isinstance(payload.get("policy"), dict) else {}
        runtime_prepared = bool(payload.get("ok"))
        if getattr(args, "json", False):
            _print_cli_payload("runtime_prepare", **payload)
        else:
            if runtime_prepared:
                print(i18n_t("runtime.prepare.prepared"))
                status = payload.get("status") or {}
                status_install = _show_runtime_install(status)
                if status_install.get("install_dir"):
                    print(f"Install dir: {status_install['install_dir']}")
            elif policy.get("state") == "skipped":
                print(
                    "Show Runtime preparation skipped: {reason}".format(reason=policy.get("reason") or "unknown"),
                    file=sys.stderr,
                )
            else:
                reason = payload.get("reason") or install.get("reason") or "unknown"
                print(
                    (
                        f"Show Runtime preparation failed: {reason}. Remove VIBE_SHOW_RUNTIME_SOURCE and use the "
                        "packaged runtime, or set VIBE_SHOW_RUNTIME_BIN to a runtime you built."
                        if reason == "runtime_source_unsupported"
                        else f"Show Runtime preparation failed: {reason}"
                    ),
                    file=sys.stderr,
                )
            if askill.get("skipped"):
                print(f"askill: skipped ({askill.get('reason') or 'skipped'}).")
            elif askill.get("ok"):
                print("askill installed." if askill.get("changed") else "askill ready.")
            else:
                print(f"askill not ready: {askill.get('message') or 'install failed'}", file=sys.stderr)
            if avault.get("skipped"):
                print(f"avault: skipped ({avault.get('reason') or 'skipped'}).")
            elif avault.get("ok"):
                print("avault installed." if avault.get("changed") else "avault ready.")
            else:
                print(f"avault not ready: {avault.get('message') or 'install failed'}", file=sys.stderr)
            if model_hub_engine.get("skipped"):
                print(
                    "Model Hub engine: skipped ({reason}).".format(reason=model_hub_engine.get("reason") or "skipped")
                )
            elif model_hub_engine.get("ok") and model_hub_engine.get("reason") == "waiting_for_controller":
                print("Model Hub engine files staged; waiting for the controller. Execution was not changed.")
            elif model_hub_engine.get("ok"):
                print(
                    "Model Hub engine installed."
                    if model_hub_engine.get("changed")
                    else "Model Hub engine ready."
                )
            else:
                print(
                    "Model Hub engine not ready: {reason}".format(reason=model_hub_engine.get("message")
                            or model_hub_engine.get("reason")
                            or "install failed"),
                    file=sys.stderr,
                )
            if tmux.get("skipped") or tmux.get("status") == "skipped":
                print(f"tmux: skipped ({tmux.get('reason') or 'skipped'}).")
            elif tmux.get("ok"):
                print("tmux installed." if tmux.get("changed") else "tmux ready.")
            else:
                print(f"tmux not ready: {tmux.get('message') or tmux.get('reason') or 'install failed'}", file=sys.stderr)
            if git.get("skipped"):
                print(f"git runtime: skipped ({git.get('reason') or 'skipped'}).")
            elif git.get("ok"):
                print("git runtime installed." if git.get("changed") else "git runtime ready.")
            else:
                print(
                    f"git runtime not ready: {git.get('message') or git.get('reason') or 'install failed'}",
                    file=sys.stderr,
                )
            if ripgrep.get("ok"):
                print(
                    "ripgrep installed." if ripgrep.get("changed") else "ripgrep ready."
                )
            else:
                print(
                    "ripgrep not ready: {reason}".format(reason=ripgrep.get("message") or ripgrep.get("reason") or "install failed"),
                    file=sys.stderr,
                )
            if cloudflared.get("skipped"):
                pass
            elif cloudflared.get("ok"):
                print(
                    "cloudflared installed." if cloudflared.get("changed") else "cloudflared ready."
                )
            else:
                print(
                    "cloudflared not ready: {reason}".format(reason=cloudflared.get("message") or cloudflared.get("reason") or "install failed"),
                    file=sys.stderr,
                )
        strict_ok = runtime_prepared and _git_prepare_satisfies_strict(git)
        return 1 if getattr(args, "strict", False) and not strict_ok else 0
    if command == "clean":
        dry_run = bool(getattr(args, "dry_run", False))
        keep_previous = getattr(args, "keep_previous", 1)
        payload = manager.clean(
            keep_previous=keep_previous,
            dry_run=dry_run,
        )
        managed_runtimes = _clean_managed_runtime_consumers(
            keep_previous=keep_previous,
            dry_run=dry_run,
        )
        payload.update(managed_runtimes)
        show_verdict = _runtime_clean_verdict(payload, dry_run=dry_run)
        managed_verdicts = {
            runtime_id: _runtime_clean_verdict(result, dry_run=dry_run)
            for runtime_id, result in managed_runtimes.items()
        }
        if getattr(args, "json", False):
            _print_cli_payload("runtime_clean", **payload)
        else:
            archives_value = payload.get("archives")
            archives = archives_value if isinstance(archives_value, Mapping) else {}
            skipped_reason = str(archives.get("skipped_reason") or "")
            outcome = str(archives.get("outcome") or "")
            # Consumer results are reported independently of the Show archive
            # outcome: a skipped archive pass must not hide what the rest of
            # the cleanup actually reclaimed (or would reclaim).
            verb = "Would remove" if dry_run else "Removed"
            removed = payload.get("removed") or []
            print(f"{verb} {len(removed)} Show Runtime cache item(s).")
            if show_verdict.failed:
                _print_runtime_clean_failure(
                    consumer="Show Runtime",
                    reason=show_verdict.reason,
                    dry_run=dry_run,
                )
            is_partial_run = outcome == "partial" and not dry_run
            if is_partial_run:
                print(
                    "Removed {count} downloaded Show Runtime archive(s) ({size}).".format(count=int(archives.get("removed_count") or 0), size=_format_byte_size(int(archives.get("removed_bytes") or 0)))
                )
                print(
                    " {failed} archive(s) could not be removed; check permissions and the Avibe log.".format(failed=int(archives.get("failed_count") or 0)),
                    file=sys.stderr,
                )
            elif skipped_reason:
                # A skipped/failed archive pass is not a completed zero-removal
                # cleanup; say so instead of printing placeholder counts, with
                # remediation that matches the actual reason.
                if skipped_reason == "archive_removal_failed":
                    print(
                        "{failed} archive(s) could not be removed; stale archives remain. Check runtime directory permissions and the Avibe log.".format(failed=int(archives.get("failed_count") or 0)),
                        file=sys.stderr,
                    )
                else:
                    message = (
                        f"Archive cleanup could not inspect the cache ({skipped_reason}); stale archives may remain. "
                        "Check runtime directory permissions and the Avibe log."
                        if skipped_reason == "archive_inspection_failed"
                        else f"Archive cleanup skipped ({skipped_reason}); stale archives may remain. "
                        "Try again after the running install or cleanup finishes."
                    )
                    print(message, file=sys.stderr)
            elif not show_verdict.archives_failed and (archives or not show_verdict.failed):
                archive_count = int(archives.get("candidate_count") or 0) if dry_run else int(archives.get("removed_count") or 0)
                archive_bytes = int(archives.get("candidate_bytes") or 0) if dry_run else int(archives.get("removed_bytes") or 0)
                print(
                    f"{verb} {archive_count} downloaded Show Runtime archive(s) ({_format_byte_size(archive_bytes)})."
                )
            for runtime_id, result in managed_runtimes.items():
                _print_managed_runtime_clean_result(
                    runtime_id=runtime_id,
                    result=result,
                    dry_run=dry_run,
                    verdict=managed_verdicts[runtime_id],
                )
        failed = show_verdict.failed or any(verdict.failed for verdict in managed_verdicts.values())
        return 1 if failed else 0
    raise TaskCliError("runtime command is required", code="invalid_arguments", help_command="vibe runtime --help")


def _prepare_show_runtime_after_install(vibe_path: str | None) -> None:
    from vibe.upgrade import get_safe_cwd, should_skip_show_runtime_prepare

    if should_skip_show_runtime_prepare():
        print("\033[33mSkipping Show Runtime preparation because VIBE_INSTALL_SKIP_SHOW_RUNTIME is set.\033[0m")
        return
    executable = vibe_path or shutil.which("vibe")
    if not executable:
        print("\033[33mShow Runtime was not prepared because the vibe executable was not found.\033[0m")
        return
    safe_cwd = get_safe_cwd()
    try:
        result = subprocess.run(
            [executable, "runtime", "prepare", "--strict"],
            capture_output=True,
            text=True,
            cwd=safe_cwd,
            # 600s (not 300s): prepare now refreshes both the Show Runtime AND
            # askill, so budget for two installers nested in this one call.
            timeout=600,
            check=False,
        )
    except Exception as exc:
        print(f"\033[33mShow Runtime preparation skipped: {exc}\033[0m")
        return
    if result.returncode == 0:
        print("Show Runtime prepared.")
        return
    detail = (result.stderr or result.stdout).strip()
    print("\033[33mShow Runtime preparation failed; Avibe upgrade is still installed.\033[0m")
    if detail:
        print(detail)


def _ensure_askill_during_prepare(offline: bool = False, force: bool = False) -> dict:
    """Ensure askill (a required local dependency) alongside the Show Runtime.

    Folded into ``vibe runtime prepare`` so askill auto-installs at exactly the
    same lifecycle points as the Show Page runtime (post install / upgrade),
    with a ``VIBE_INSTALL_SKIP_ASKILL`` escape hatch mirroring the Show Runtime
    one. Skipped under ``--offline`` (the askill download needs the network).
    Refreshes askill to the managed pin so prepare stays the chokepoint that
    keeps required local deps current on upgrade, but asks whether that refresh
    would change anything before downloading the ~100 MB binary again. An askill
    hiccup never fails the prepare; the Dependencies page offers a manual retry.

    ``force`` is prepare's ``--force``, and it means repair, not currency: a
    corrupted binary can still report the current version, so an explicit
    ``vibe runtime prepare --force`` must reinstall rather than ask. Currency is
    the default; repair stays available on request, exactly as it is for the
    Show Runtime, tmux, and git phases.
    """
    from vibe import api

    if offline:
        return {"ok": True, "skipped": True, "reason": "offline"}
    if os.environ.get("VIBE_INSTALL_SKIP_ASKILL", "").strip().lower() in _TRUTHY_ENV_VALUES:
        return {"ok": True, "skipped": True, "reason": "VIBE_INSTALL_SKIP_ASKILL"}
    try:
        if force:
            return api.ensure_askill_installed(force=True)
        result = api.refresh_askill_if_stale()
        if not (result.get("ok") and result.get("action") is None):
            return result
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)}
    # Already current, and the owner said so: report ready rather than skipped so
    # prepare's dependency lines read the same way as the pinned providers when
    # nothing needed doing.
    status = result.get("status") or {}
    return {
        "ok": True,
        "installed": True,
        "changed": False,
        "path": status.get("path"),
        "version": status.get("version"),
    }


def _ensure_tmux_during_prepare(offline: bool = False, force: bool = False) -> dict:
    """Ensure optional tmux alongside managed runtimes.

    tmux powers persistent Web Terminal sessions, but absence must never block
    prepare or upgrades: the terminal backend will fall back to ephemeral PTY.
    """
    if offline:
        return {"ok": True, "skipped": True, "reason": "offline"}
    if os.environ.get("VIBE_UI_ENABLE_TERMINAL", "").strip().lower() in _FALSY_ENV_VALUES:
        return {"ok": True, "status": "skipped", "reason": "terminal_disabled"}
    if os.environ.get("VIBE_INSTALL_SKIP_TMUX", "").strip().lower() in _TRUTHY_ENV_VALUES:
        return {"ok": True, "skipped": True, "reason": "VIBE_INSTALL_SKIP_TMUX"}
    try:
        from core.tmux_runtime import ensure_tmux_installed

        return ensure_tmux_installed(force=force)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)}


def _ensure_git_during_prepare(offline: bool | None = None, force: bool = False) -> dict:
    """Prepare verified vendored Git without making it a service-start requirement."""

    try:
        from core.git_runtime import GitRuntimeManager

        return GitRuntimeManager(offline=offline).ensure(force=force)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)}


def _ensure_ripgrep_during_prepare(offline: bool | None = None, force: bool = False) -> dict:
    """Prepare the managed ripgrep for Agent commands; its absence never fails prepare."""

    try:
        from core.ripgrep_runtime import RipgrepRuntimeManager

        return RipgrepRuntimeManager(offline=offline).ensure(force=force)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)}


def _ensure_cloudflared_during_prepare(offline: bool | None = None, force: bool = False) -> dict:
    """Prepare the pinned cloudflared while remote access is enabled; never fails prepare."""
    from config.v2_config import V2Config

    try:
        config = V2Config.load()
        cloud = config.remote_access.vibe_cloud
        if not (config.remote_access.provider == "vibe_cloud" and cloud.enabled and cloud.tunnel_token):
            return {"ok": True, "skipped": True, "reason": "remote_access_disabled"}
        from vibe import remote_access

        if remote_access._explicit_cloudflared(config):
            # The connector runs the configured binary, so the pin would go unused.
            return {"ok": True, "skipped": True, "reason": "explicit_cloudflared_path"}
        from core.cloudflared_runtime import CloudflaredRuntimeManager

        return CloudflaredRuntimeManager(offline=offline).ensure(force=force)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)}


def _format_byte_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size /= 1024
        if size < 1024:
            return f"{size:.1f} {unit}"
    return f"{size:.1f} PiB"


def _managed_runtime_cleaners() -> tuple[tuple[str, Callable[..., dict[str, Any]]], ...]:
    """Return the shared-runtime cleanup passes in stable output order."""

    from core.cloudflared_runtime import CloudflaredRuntimeManager
    from core.ripgrep_runtime import RipgrepRuntimeManager
    from core.tmux_runtime import get_tmux_runtime_manager
    from vibe.model_hub_runtime.installer import EngineRuntimeManager


    def clean_model_hub(*, keep_previous: int, dry_run: bool) -> dict[str, Any]:
        return EngineRuntimeManager().clean(
            keep_previous=keep_previous,
            dry_run=dry_run,
        )

    def clean_tmux(*, keep_previous: int, dry_run: bool) -> dict[str, Any]:
        return get_tmux_runtime_manager().clean(
            keep_previous=keep_previous,
            dry_run=dry_run,
        )

    def clean_ripgrep(*, keep_previous: int, dry_run: bool) -> dict[str, Any]:
        return RipgrepRuntimeManager().clean(
            keep_previous=keep_previous,
            dry_run=dry_run,
        )

    def clean_cloudflared(*, keep_previous: int, dry_run: bool) -> dict[str, Any]:
        return CloudflaredRuntimeManager().clean(
            keep_previous=keep_previous,
            dry_run=dry_run,
        )

    return (
        ("git", _clean_git_runtime),
        ("model_hub_engine", clean_model_hub),
        ("tmux", clean_tmux),
        ("ripgrep", clean_ripgrep),
        ("cloudflared", clean_cloudflared),
    )


def _clean_managed_runtime_consumers(*, keep_previous: int, dry_run: bool = False) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for runtime_id, cleaner in _managed_runtime_cleaners():
        try:
            result = cleaner(keep_previous=keep_previous, dry_run=dry_run)
            if not isinstance(result, Mapping):
                raise TypeError("runtime cleanup returned a non-mapping result")
            results[runtime_id] = dict(result)
        except Exception as exc:  # noqa: BLE001
            results[runtime_id] = {
                "ok": False,
                "removed": [],
                "reason": f"{runtime_id}_clean_failed",
                "message": str(exc),
            }
    return results


@dataclass(frozen=True)
class _RuntimeCleanVerdict:
    reason: str | None
    archives_failed: bool

    @property
    def failed(self) -> bool:
        return self.reason is not None


def _runtime_clean_verdict(result: Mapping[str, Any], *, dry_run: bool) -> _RuntimeCleanVerdict:
    archives_value = result.get("archives")
    archives = archives_value if isinstance(archives_value, Mapping) else {}
    archive_reason = archives.get("skipped_reason")
    failed_count = archives.get("failed_count")
    archives_failed = bool(archive_reason) or (
        not dry_run
        and (
            archives.get("outcome") == "partial"
            or (isinstance(failed_count, (int, float)) and failed_count > 0)
        )
    )
    nested_reason = archive_reason or ("archive_removal_failed" if archives_failed else None)
    ok = result.get("ok")
    reason = result.get("reason")
    top_level_failed = ok is False or (ok is not True and bool(reason))
    if not top_level_failed and not archives_failed:
        return _RuntimeCleanVerdict(reason=None, archives_failed=False)
    return _RuntimeCleanVerdict(
        reason=str(reason or nested_reason or "unknown"),
        archives_failed=archives_failed,
    )


def _managed_runtime_label(runtime_id: str) -> str:
    labels = {
        "git": "Git Runtime",
        "model_hub_engine": "Model Hub Runtime",
        "tmux": "tmux Runtime",
        "ripgrep": "ripgrep Runtime",
        "cloudflared": "cloudflared Runtime",
    }
    return labels.get(runtime_id, runtime_id.replace("-", " ").replace("_", " ").title())


def _print_runtime_clean_failure(
    *,
    consumer: str,
    reason: str | None,
    dry_run: bool,
) -> None:
    reason = reason or "unknown"
    print(
        f"{consumer} cache preview failed ({reason}); stale entries may remain."
        if dry_run
        else f"{consumer} cleanup failed ({reason}); stale entries remain.",
        file=sys.stderr,
    )


def _print_managed_runtime_clean_result(
    *,
    runtime_id: str,
    result: Mapping[str, Any],
    dry_run: bool,
    verdict: _RuntimeCleanVerdict,
) -> None:
    consumer = _managed_runtime_label(runtime_id)
    verb = "Would remove" if dry_run else "Removed"
    removed = result.get("removed")
    removed_count = len(removed) if isinstance(removed, list) else 0
    print(f"{verb} {removed_count} {consumer} cache item(s).")

    if verdict.failed:
        _print_runtime_clean_failure(
            consumer=consumer,
            reason=verdict.reason,
            dry_run=dry_run,
        )

    archives_value = result.get("archives")
    if not isinstance(archives_value, Mapping) or not archives_value:
        return
    archives = archives_value
    skipped_reason = str(archives.get("skipped_reason") or "")
    outcome = str(archives.get("outcome") or "")
    if outcome == "partial" and not dry_run:
        print(
            "Removed {count} downloaded {consumer} archive(s) ({size}).".format(consumer=consumer, count=int(archives.get("removed_count") or 0), size=_format_byte_size(int(archives.get("removed_bytes") or 0)))
        )
        print(
            "{consumer} archive cleanup was partial ({reason}); {failed} archive(s) could not be removed.".format(consumer=consumer, reason=skipped_reason or "archive_removal_failed", failed=int(archives.get("failed_count") or 0)),
            file=sys.stderr,
        )
        return
    if skipped_reason:
        print(
            f"{consumer} archive cleanup skipped ({skipped_reason}); stale archives may remain.",
            file=sys.stderr,
        )
        return
    if verdict.archives_failed:
        return
    count_key = "candidate_count" if dry_run else "removed_count"
    bytes_key = "candidate_bytes" if dry_run else "removed_bytes"
    count = int(archives.get(count_key) or 0)
    size = _format_byte_size(int(archives.get(bytes_key) or 0))
    print(f"{verb} {count} downloaded {consumer} archive(s) ({size}).")


def _clean_git_runtime(*, keep_previous: int, dry_run: bool = False) -> dict:
    try:
        from core.git_runtime import get_git_runtime_manager

        return get_git_runtime_manager().clean(keep_previous=keep_previous, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "removed": [],
            "reason": "git_clean_failed",
            "message": str(exc),
        }


def _ensure_avault_during_prepare(offline: bool = False, force: bool = False) -> dict:
    """Ensure avault (the Vault custody core) alongside other local deps.

    Raises avault to the managed pin on upgrade, but only downloads when the pin
    is not already satisfied: the reinstall it used to force on every prepare
    took ~20s to put back the release that was already installed. ``force`` is
    prepare's ``--force`` repair request and still reinstalls the managed
    release, since a corrupted binary can report the pinned version.
    """
    from vibe import api

    if offline:
        return {"ok": True, "skipped": True, "reason": "offline"}
    if os.environ.get("VIBE_INSTALL_SKIP_AVAULT", "").strip().lower() in _TRUTHY_ENV_VALUES:
        return {"ok": True, "skipped": True, "reason": "VIBE_INSTALL_SKIP_AVAULT"}
    try:
        if force:
            return api.ensure_avault_installed(force=True)
        return api.refresh_avault_if_stale()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)}


def _ensure_model_hub_engine_during_prepare(
    offline: bool = False,
    force: bool = False,
) -> dict:
    """Stage/repair required CPA files without making upgrade success depend on it."""
    from vibe import api

    try:
        return api.ensure_model_hub_engine_installed(
            force=force,
            offline=True if offline else None,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)}


def cmd_restart():
    """Restart all services (stop + start)."""
    return _cmd_restart_with_delay(0.0)


def _format_restart_delay(delay_seconds: float) -> str:
    if delay_seconds == int(delay_seconds):
        whole_seconds = int(delay_seconds)
        if whole_seconds % 60 == 0:
            minutes = whole_seconds // 60
            if minutes == 1:
                return "1 minute"
            return f"{minutes} minutes"
        if whole_seconds == 1:
            return "1 second"
        return f"{whole_seconds} seconds"
    return f"{delay_seconds:g} seconds"


def _print_restart_job(restart: dict) -> None:
    print(f"Job ID: {restart['job_id']}")
    if restart.get("handed_over"):
        print("The running Avibe, which is in this Mac's desktop session, performs the restart.")


def _schedule_delayed_restart(delay_seconds: float) -> int:
    from vibe.restart_supervisor import schedule_restart

    current_vibe_path = cache_running_vibe_path()
    result = schedule_restart(delay_seconds=delay_seconds, vibe_path=current_vibe_path, trigger="cli")
    print(f"Restart scheduled in {_format_restart_delay(delay_seconds)}.")
    _print_restart_job(result)
    print("This command exits immediately; the restart supervisor will run in the background.")
    print("Run `vibe status` to inspect the restart result and database migration progress.")
    return 0


def _generation_downgrade_blocks(command: str | None, *, allow_downgrade: bool = False) -> bool:
    """Report running an install older than the last activated one.

    ``vibe start`` and ``vibe restart`` refuse unless the downgrade is explicit.
    A supervisor-owned launch (``command`` is None, or the desktop shell) is
    only warned: blocking it would leave the service down instead of old.
    """
    from vibe.upgrade import current_generation, generation_downgrade, is_desktop_managed_runtime

    downgrade = generation_downgrade(current_generation())
    if downgrade is None:
        return False
    supervised = command is None or is_desktop_managed_runtime()
    if supervised:
        template = "Warning: this vibe runs Avibe {version} ({generation}), older than the last activated install {activatedVersion} ({activatedGeneration}). Use `{launcher}`, or run `{repairCommand}` to move every launcher to it."
    elif allow_downgrade:
        template = "Warning: running Avibe {version} ({generation}), older than the last activated install {activatedVersion} ({activatedGeneration}), because --allow-downgrade was given."
    else:
        template = "Refusing to {command} from Avibe {version} ({generation}): the last activated install is {activatedVersion} ({activatedGeneration}). Run `{rerunCommand}` instead, or pass --allow-downgrade to run the older build on purpose."
    print(
        template.format(
            command=command or "",
            version=downgrade.version,
            generation=downgrade.generation,
            activatedVersion=downgrade.activated.version,
            activatedGeneration=downgrade.activated.generation,
            launcher=_launcher_command(downgrade.activated.launcher),
            rerunCommand=_launcher_command(downgrade.activated.launcher, *([command] if command else [])),
            repairCommand=_launcher_command(downgrade.activated.launcher, *STABLE_LAUNCHER_REPAIR_ARGS),
        ),
        file=sys.stderr,
    )
    return not supervised and not allow_downgrade


def _cmd_restart_with_delay(delay_seconds: float) -> int:
    # Checked again by the restart job, which acts on whatever runs by then.
    from vibe import runtime
    from vibe.restart_supervisor import schedule_restart

    if runtime.offline_maintenance_holds_service_lock():
        print(_CLI_MAINTENANCE_LOCK_HELD_MESSAGE, file=sys.stderr)
        return 1
    if _desktop_provenance_refused("restart"):
        return 3
    if delay_seconds > 0:
        return _schedule_delayed_restart(delay_seconds)

    result = schedule_restart(delay_seconds=0.0, vibe_path=cache_running_vibe_path(), trigger="cli")
    print("Restart scheduled.")
    _print_restart_job(result)
    print("Run `vibe status` to inspect the restart result and database migration progress.")
    return 0


def build_parser():
    parser = VibeArgumentParser(prog="vibe")
    subparsers = parser.add_subparsers(dest="command")
    from vibe.cli_device_channel import add_device_parser

    add_device_parser(subparsers)
    # ``vibe mcp`` is dispatched from raw argv in ``main`` (server and tool names
    # are dynamic); this entry only lists it in ``vibe --help``.
    subparsers.add_parser("mcp", help="Discover and call generated MCP server tools (vibe mcp --help)", add_help=False)
    subparsers.add_parser("mcp-add", help="Add MCP servers to the Avibe Hub (vibe mcp-add --help)", add_help=False)
    subparsers.add_parser("mcp-discover", help="Discover native MCP servers and register reachable ones", add_help=False)

    stop_parser = subparsers.add_parser("stop", help="Stop all services")
    stop_parser.add_argument(
        "--expect-runtime-id",
        metavar="RUNTIME_ID",
        help="Stop only the processes the desktop Runtime with this id started.",
    )
    # Kept to one line: `vibe --help` has a byte budget (tests/test_vibe_cli.py).
    start_parser = subparsers.add_parser("start", help="Start services if needed; running processes are kept")
    start_parser.add_argument(
        "--no-open-browser",
        dest="open_browser",
        action="store_false",
        default=None,
        help="Start services without opening the Web UI in the system browser.",
    )
    start_parser.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="Start this install even though a newer one was activated since.",
    )
    start_parser.add_argument("--hand-over", action="store_true", help=argparse.SUPPRESS)
    start_parser.add_argument("--desktop-receipt", action="store_true", help=argparse.SUPPRESS)
    start_parser.add_argument(
        "--desktop-receipt-version",
        type=_positive_int,
        default=1,
        help=argparse.SUPPRESS,
    )
    start_parser.add_argument("--desktop-ready-timeout", type=_non_negative_float, help=argparse.SUPPRESS)
    # The desktop shell's own entry points: runnable, but never listed.
    desktop_parser = subparsers.add_parser("desktop")
    desktop_subparsers = desktop_parser.add_subparsers(dest="desktop_command", required=True)
    desktop_endpoint_parser = desktop_subparsers.add_parser("endpoint")
    desktop_endpoint_parser.add_argument("--json", action="store_true", required=True, help=argparse.SUPPRESS)
    desktop_subparsers.add_parser("remove-backends")
    desktop_notifications_parser = desktop_subparsers.add_parser("notifications")
    desktop_notifications_parser.add_argument("--limit", type=_notification_limit, default=50)
    restart_parser = subparsers.add_parser("restart", help="Restart all services")
    restart_parser.add_argument(
        "--delay-seconds",
        type=_non_negative_float,
        default=0,
        help="Schedule the restart to run asynchronously after N seconds, then exit immediately.",
    )
    restart_parser.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="Restart onto this install even though a newer one was activated since.",
    )
    # `__restart-supervisor` is deliberately absent here. It is never typed: this
    # program spawns it, and `vibe/restart_supervisor.py` owns both the argv it
    # builds and the parser that reads it back. Restating those flags here made
    # this parser a second, silently authoritative owner -- and the one that runs
    # first. See `_dispatch_restart_supervisor`.
    status_parser = subparsers.add_parser("status", help="Show service status")
    _add_json_noop(status_parser)
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Run diagnostics and optional safe repairs",
        description="Run Avibe diagnostics. Use the explicit repair action to apply common runtime fixes.",
    )
    doctor_parser.add_argument(
        "doctor_action",
        nargs="?",
        choices=("repair",),
        help="Run common repair playbooks instead of only reporting diagnostics.",
    )
    doctor_parser.add_argument(
        "doctor_repair_targets",
        nargs="*",
        type=_doctor_repair_target,
        help="Repair target(s). Defaults to all safe first-phase repair targets.",
    )
    doctor_depth_group = doctor_parser.add_mutually_exclusive_group()
    doctor_depth_group.add_argument(
        "--fast",
        dest="doctor_deep",
        action="store_false",
        default=False,
        help="Skip deep service process scans for a faster status-oriented diagnostic run.",
    )
    doctor_depth_group.add_argument(
        "--deep",
        dest="doctor_deep",
        action="store_true",
        help="Run full diagnostics, including duplicate service process scans.",
    )
    doctor_parser.add_argument("--fix", action="store_true", help="Alias for 'vibe doctor repair'.")
    doctor_parser.add_argument("--dry-run", action="store_true", help="Show repair actions without changing state.")
    doctor_parser.add_argument("-y", "--yes", action="store_true", help="Confirm repair actions non-interactively.")
    _add_json_flag(doctor_parser)
    version_parser = subparsers.add_parser("version", help="Show version")
    _add_json_flag(version_parser)
    check_update_parser = subparsers.add_parser("check-update", help="Check for updates")
    _add_json_flag(check_update_parser)
    subparsers.add_parser("upgrade", help="Update to latest version")
    skill_parser = subparsers.add_parser(
        "skill",
        help="List and load Skills through Avibe",
    )
    skill_subparsers = skill_parser.add_subparsers(
        dest="skill_command",
        metavar="{list,load}",
    )
    skill_subparsers.required = True
    skill_list_parser = skill_subparsers.add_parser(
        "list",
        help="List available Skills",
    )
    skill_list_parser.add_argument(
        "--page",
        type=int,
        default=1,
        help="Catalog page (default: 1)",
    )
    _add_json_noop(skill_list_parser)
    skill_load_parser = skill_subparsers.add_parser(
        "load",
        help="Load one or more Skills, printing each in the order given",
    )
    skill_load_parser.add_argument(
        "names",
        nargs="+",
        metavar="name",
        help="Skill name. Pass several to load them in one call.",
    )
    computer_parser = subparsers.add_parser(
        "computer",
        help="Use the local desktop through the active Avibe Agent Turn",
        description="Run an allowlisted Computer Use operation through the Avibe service. The caller Session is taken from the Agent environment and the service checks that it has an active Turn.",
        error_help_command="vibe computer --help",
        error_hint="Check the command syntax and run `vibe computer --help` for the Computer Use contract.",
    )
    computer_subparsers = computer_parser.add_subparsers(
        dest="computer_command",
        metavar="{run,js,js-reset,observe,zoom,activate,click,type,key,hotkey,scroll,drag,set-value,clipboard,launch,force-quit}",
    )
    computer_subparsers.required = True

    computer_run_parser = computer_subparsers.add_parser(
        "run",
        help="Run a JavaScript Computer Use script",
        description="Run an ESM file with the shipped @avibe/computer module, bound to this exact Avibe Agent Turn.",
        error_help_command="vibe computer run --help",
        error_hint="Check the command syntax and run `vibe computer --help` for the Computer Use contract.",
    )
    computer_run_parser.add_argument(
        "file",
        help="Path to a readable .mjs script.",
    )
    computer_run_parser.add_argument(
        "--arg",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Pass one script argument as name=value or name=@file. Values remain strings.",
    )
    _add_json_noop(computer_run_parser)

    computer_js_parser = computer_subparsers.add_parser(
        "js",
        help="Evaluate JavaScript in this Session's persistent Computer Use kernel",
        description="Evaluate code in a Node kernel that keeps top-level bindings between calls in this Avibe Session. computer and avibe are preloaded; top-level await is supported. Each call is bound to the current Agent Turn.",
        error_help_command="vibe computer js --help",
        error_hint="Check the command syntax and run `vibe computer --help` for the Computer Use contract.",
    )
    computer_js_parser.add_argument(
        "--code",
        required=True,
        help="JavaScript source, or @FILE to read it from a UTF-8 file.",
    )
    computer_js_parser.add_argument(
        "--timeout-ms",
        type=int,
        default=30000,
        help="Per-call timeout in milliseconds (default 30000, max 300000).",
    )
    _add_json_noop(computer_js_parser)
    computer_js_reset_parser = computer_subparsers.add_parser(
        "js-reset",
        help="Discard this Session's JavaScript kernel and all of its bindings; open apps are untouched",
        description="Discard this Session's JavaScript kernel and all of its bindings; open apps are untouched",
        error_help_command="vibe computer js-reset --help",
        error_hint="Check the command syntax and run `vibe computer --help` for the Computer Use contract.",
    )
    _add_json_noop(computer_js_reset_parser)

    def _add_computer_options(command_parser) -> None:
        command_parser.add_argument(
            "--args-json",
            help="JSON object of driver arguments, or @path to a JSON file.",
        )
        command_parser.add_argument(
            "--arg",
            action="append",
            default=[],
            metavar="NAME=VALUE",
            help="Override one driver argument; JSON values are parsed when valid.",
        )
        command_parser.add_argument(
            "--output",
            help="Caller-selected screenshot path for 'observe window'.",
        )
        command_parser.add_argument(
            "--json",
            action="store_true",
            help="Print the structured service response.",
        )

    computer_observe_parser = computer_subparsers.add_parser(
        "observe",
        help="Observe apps, windows, or one exact window",
        error_help_command="vibe computer observe --help",
        error_hint="Check the command syntax and run `vibe computer --help` for the Computer Use contract.",
    )
    computer_observe_subparsers = computer_observe_parser.add_subparsers(
        dest="computer_observe_command",
        metavar="{apps,windows,window}",
    )
    computer_observe_subparsers.required = True
    for name, help_text in (
        (
            "apps",
            "List visible applications",
        ),
        (
            "windows",
            "List windows",
        ),
        (
            "window",
            "Observe one exact window and optionally save a screenshot",
        ),
    ):
        leaf = computer_observe_subparsers.add_parser(
            name,
            help=help_text,
            error_help_command=f"vibe computer observe {name} --help",
            error_hint="Check the command syntax and run `vibe computer --help` for the Computer Use contract.",
        )
        _add_computer_options(leaf)

    for name, help_text in (
        ("zoom", "Inspect one exact window at a readable scale"),
        ("activate", "Bring one exact window to the front and leave it there"),
        ("click", "Click an observed element or exact window coordinate"),
        ("type", "Type text into an observed target"),
        ("key", "Press one key"),
        ("hotkey", "Press a key combination"),
        ("scroll", "Scroll an observed target"),
        ("drag", "Drag an observed target"),
        ("set-value", "Set an observed control value"),
        ("launch", "Launch an application or URL"),
        ("force-quit", "Force-terminate an application; unsaved state is lost."),
    ):
        leaf = computer_subparsers.add_parser(
            name,
            help=help_text,
            error_help_command=f"vibe computer {name} --help",
            error_hint="Check the command syntax and run `vibe computer --help` for the Computer Use contract.",
        )
        _add_computer_options(leaf)

    computer_clipboard_parser = computer_subparsers.add_parser(
        "clipboard",
        help="Read or write the system clipboard",
        error_help_command="vibe computer clipboard --help",
        error_hint="Check the command syntax and run `vibe computer --help` for the Computer Use contract.",
    )
    computer_clipboard_subparsers = computer_clipboard_parser.add_subparsers(
        dest="computer_clipboard_command",
        metavar="{read,write}",
    )
    computer_clipboard_subparsers.required = True
    for name, help_text in (
        (
            "read",
            "Read the system clipboard",
        ),
        (
            "write",
            "Write the system clipboard",
        ),
    ):
        leaf = computer_clipboard_subparsers.add_parser(
            name,
            help=help_text,
            error_help_command=f"vibe computer clipboard {name} --help",
            error_hint="Check the command syntax and run `vibe computer --help` for the Computer Use contract.",
        )
        _add_computer_options(leaf)

    debug_parser = subparsers.add_parser(
        "debug",
        help="Inspect internal Avibe state",
    )
    debug_subparsers = debug_parser.add_subparsers(dest="debug_command", metavar="{prompt,request}")
    debug_subparsers.required = True
    debug_prompt_parser = debug_subparsers.add_parser(
        "prompt",
        help="Inspect authored prompt sources",
    )
    debug_prompt_subparsers = debug_prompt_parser.add_subparsers(
        dest="prompt_debug_command",
        metavar="{export}",
    )
    debug_prompt_subparsers.required = True
    debug_prompt_export_parser = debug_prompt_subparsers.add_parser(
        "export",
        help="Export all prompt sources, optionally with the production rendering",
    )
    debug_prompt_export_parser.add_argument(
        "--context-file",
        help="JSON file with backend, optional agent_instructions and production builder options",
    )
    debug_prompt_export_parser.add_argument(
        "--format",
        choices=("json",),
        default="json",
        help="Export format",
    )
    _add_json_noop(debug_prompt_export_parser)
    debug_request_parser = debug_subparsers.add_parser("request", help="Inspect a model request without sending it")
    debug_request_subparsers = debug_request_parser.add_subparsers(dest="request_debug_command", required=True)
    debug_request_preview = debug_request_subparsers.add_parser(
        "preview", help="Reconstruct a Vibey Session's committed context with current configuration (Owner only)",
        description=(
            "Create owner-private request artifacts without calling a provider or changing the Session. "
            "Uses current Agent/system/tools/route configuration, not historical sent bytes. "
            "Queued inputs are excluded; context transitions and missing tool results are reported, not executed. "
            "Authentication is unbound. Requires the local controller; no Web forwarding route exists."
        ),
    )
    debug_request_preview.add_argument("--session-id", required=True, help="Existing active Vibey Session ID")
    debug_request_preview.add_argument("--context-seq", type=_non_negative_int, help="Inclusive committed context cutoff")
    _add_json_noop(debug_request_preview)
    runtime_parser = subparsers.add_parser(
        "runtime",
        help="Inspect and prepare managed runtimes",
        description="Inspect, prepare, and clean the managed runtimes used by Avibe.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe runtime --help",
    )
    runtime_subparsers = runtime_parser.add_subparsers(dest="runtime_command", metavar="{status,prepare,clean}")
    runtime_subparsers.required = True

    def add_runtime_provider_args(runtime_command_parser):
        runtime_command_parser.add_argument(
            "--source",
            choices=("manifest-cache", "manifest", "archive", "prebuilt", "npm"),
            help="Runtime provider override. Defaults to the packaged manifest cache.",
        )
        manifest_group = runtime_command_parser.add_mutually_exclusive_group()
        manifest_group.add_argument("--manifest", help="Read a development manifest from a local path.")
        manifest_group.add_argument("--manifest-url", help="Read a development manifest from a URL.")

    runtime_status_parser = runtime_subparsers.add_parser("status", help="Show managed runtime status")
    add_runtime_provider_args(runtime_status_parser)
    runtime_status_parser.add_argument("--offline", action="store_true", help="Do not fetch a remote manifest.")
    _add_json_flag(runtime_status_parser)

    runtime_prepare_parser = runtime_subparsers.add_parser(
        "prepare",
        help="Download, verify, and install the current platform runtime",
    )
    add_runtime_provider_args(runtime_prepare_parser)
    runtime_prepare_parser.add_argument("--force", action="store_true", help="Reinstall even when the cached runtime matches.")
    runtime_prepare_parser.add_argument("--offline", action="store_true", help="Use only the verified local cache.")
    runtime_prepare_parser.add_argument("--strict", action="store_true", help="Return a non-zero exit code when preparation fails.")
    _add_json_flag(runtime_prepare_parser)

    runtime_clean_help = "Remove stale Show, Git, Model Hub, tmux, ripgrep, and cloudflared runtime installs and archives; exit nonzero if any cleanup fails."
    runtime_clean_parser = runtime_subparsers.add_parser(
        "clean",
        help=runtime_clean_help,
        description=runtime_clean_help,
    )
    runtime_clean_parser.add_argument("--keep-previous", type=int, default=1, help="Number of previous runtime versions to keep.")
    runtime_clean_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report stale archives and cache entries without removing anything.",
    )
    _add_json_flag(runtime_clean_parser)
    remote_parser = subparsers.add_parser(
        "remote",
        help="Manage Avibe Cloud remote access",
        description="Start a guided Avibe Cloud remote-access setup, or manage the remote-access tunnel.",
        epilog=_remote_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote --help",
        error_hint="Run 'vibe remote' for guided setup, or use one of the remote subcommands below.",
    )
    remote_subparsers = remote_parser.add_subparsers(
        dest="remote_command",
        metavar="[command]",
    )

    remote_pair_parser = remote_subparsers.add_parser(
        "pair",
        help="Pair with a one-time pairing key from avibe.bot",
        description="Redeem an Avibe Cloud pairing key, save remote-access config, and start the managed tunnel.",
        epilog=_remote_pair_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote pair --help",
        error_hint="Pass a pairing key or omit it to be prompted securely.",
    )
    remote_pair_parser.add_argument(
        "pairing_key",
        nargs="?",
        help="One-time pairing key from avibe.bot. Omit to enter it securely.",
    )
    remote_pair_parser.add_argument(
        "--backend-url",
        default="https://avibe.bot",
        help="Avibe Cloud backend URL. Default: https://avibe.bot",
    )
    remote_pair_parser.add_argument(
        "--device-name",
        default="avibe",
        help="Human-friendly name for this local device. Default: avibe",
    )
    remote_pair_parser.add_argument(
        "--json",
        action="store_true",
        help="Print the pairing result as the JSON envelope.",
    )

    remote_subparsers.add_parser(
        "rebind",
        help="Bind this computer's remote access again (asks at the terminal)",
        description=(
            "Show which Avibe this computer is bound to, and bind it again. It asks its questions "
            "at the terminal, so it runs by hand only: not from an Agent, a Task, a script or a pipe. "
            "An SSH session works."
        ),
        epilog=_remote_rebind_help_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote rebind --help",
    )

    from vibe.remote_rebind import TEXT as _rebind_text

    remote_subparsers.add_parser(
        "reset",
        help=_rebind_text["local_reset_help"],
        description=_rebind_text["local_reset_description"],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote reset --help",
    )

    remote_status_parser = remote_subparsers.add_parser(
        "status",
        help="Show remote-access status",
        description="Show pairing, tunnel, and cloudflared status for Avibe Cloud remote access.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote status --help",
    )
    _add_json_flag(remote_status_parser)

    remote_start_parser = remote_subparsers.add_parser(
        "start",
        help="Start the remote-access tunnel",
        description="Start the managed cloudflared tunnel for the saved Avibe Cloud pairing.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote start --help",
    )
    _add_json_flag(remote_start_parser)

    remote_stop_parser = remote_subparsers.add_parser(
        "stop",
        help="Stop the remote-access tunnel",
        description="Stop the managed cloudflared tunnel without deleting the saved pairing.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote stop --help",
    )
    _add_json_flag(remote_stop_parser)

    remote_direct_parser = remote_subparsers.add_parser(
        "direct",
        help="Enable, disable, or inspect optional direct paths",
        description="Change the optional direct iOS path setting without restarting Avibe.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote direct --help",
    )
    remote_direct_subparsers = remote_direct_parser.add_subparsers(
        dest="direct_command",
        metavar="{on,off,status,install,relay}",
        required=True,
    )
    for direct_action, direct_help in (
        ("on", "Enable direct paths"),
        ("off", "Disable direct paths"),
        ("status", "Show direct-path status"),
    ):
        _add_json_flag(
            remote_direct_subparsers.add_parser(
                direct_action,
                help=direct_help,
                description=direct_help,
                error_help_command=f"vibe remote direct {direct_action} --help",
            )
        )

    relay_parser = remote_direct_subparsers.add_parser("relay", help="Configure optional relay use on this host")
    trial_parser = relay_parser.add_subparsers(dest="relay_command", required=True).add_parser("public-trial")
    trial_parser.add_argument("trial_state", choices=("on", "off"))

    direct_install_parser = remote_direct_subparsers.add_parser(
        "install",
        help="Install the published, pinned direct transport without changing its setting",
        description=(
            "Install only Avibe's packaged direct-transport pin. Does not enable direct paths, "
            "change pairing or restart Avibe. An already opted-in owner may start it once "
            "permission and certificate gates pass. Pending pins fail closed."
        ),
        error_help_command="vibe remote direct install --help",
    )
    direct_install_parser.add_argument("--offline", action="store_true", help="Use only the exact cached archive.")
    _add_json_flag(direct_install_parser)

    autostart_parser = subparsers.add_parser(
        "autostart",
        help="Start Avibe at login (macOS)",
        description=(
            "Turn launch at login on or off for this CLI install on macOS, or report it. At each desktop login "
            "Avibe starts, or replaces a service left over from another login session."
        ),
        error_help_command="vibe autostart --help",
    )
    autostart_subparsers = autostart_parser.add_subparsers(dest="autostart_command", metavar="{on,off,status}")
    autostart_subparsers.required = True
    for autostart_action, autostart_summary in (
        ("on", "Install the per-user LaunchAgent and load it into the desktop session."),
        ("off", "Unload and remove the LaunchAgent. A running Avibe keeps running."),
        ("status", "Show whether launch at login is on, whether it is loaded, and what it runs."),
    ):
        _add_json_flag(
            autostart_subparsers.add_parser(
                autostart_action,
                help=autostart_summary,
                description=autostart_summary,
                error_help_command=f"vibe autostart {autostart_action} --help",
            )
        )

    screenshot_parser = subparsers.add_parser(
        "screenshot",
        help="Capture a local desktop screenshot",
        description=(
            "Capture the local desktop as a PNG file. This is a CLI primitive; "
            "it does not add IM commands, bot buttons, or agent prompt injection."
        ),
    )
    screenshot_parser.add_argument(
        "-o",
        "--output",
        help="PNG output path. Defaults to ~/.avibe/screenshots/screenshot_<timestamp>.png.",
    )
    screenshot_parser.add_argument(
        "--json",
        action="store_true",
        help="Print a machine-readable result with the output path and capture backend.",
    )

    project_parser = subparsers.add_parser(
        "project",
        help="Manage Projects",
        description="Create, inspect, and update local work Projects.",
        error_help_command="vibe project --help",
    )
    project_subparsers = project_parser.add_subparsers(
        dest="project_command",
        metavar="{list,show,create,update}",
    )
    project_subparsers.required = True
    project_list_parser = project_subparsers.add_parser("list", help="List active Projects")
    project_list_parser.add_argument("--page", type=int, default=1, help="Catalog page (default: 1)")
    project_list_parser.add_argument("--limit", type=int, default=25, help="Rows per catalog page (default: 25)")
    _add_json_noop(project_list_parser)
    project_show_parser = project_subparsers.add_parser("show", help="Show a Project and recent Sessions")
    project_show_parser.add_argument("name", help="Project name or id")
    _add_json_noop(project_show_parser)
    project_create_parser = project_subparsers.add_parser("create", help="Create or register a Project")
    project_create_parser.add_argument("name", help="Project name")
    project_create_parser.add_argument("--path", help="Register an existing directory instead of creating ~/Projects/<name>")
    project_create_parser.add_argument("--description", default=argparse.SUPPRESS, help="Short Project description")
    _add_json_noop(project_create_parser)
    project_update_parser = project_subparsers.add_parser("update", help="Update a Project")
    project_update_parser.add_argument("name", help="Project name or id")
    project_update_parser.add_argument("--name", dest="new_name", help="New Project name")
    project_update_parser.add_argument("--path", help="New existing Project directory")
    project_update_parser.add_argument("--description", default=argparse.SUPPRESS, help="Short Project description; empty clears it")
    _add_json_noop(project_update_parser)
    agent_parser = subparsers.add_parser(
        "agent",
        help="Manage Avibe Agents",
        description="Create, inspect, import, update, and run Avibe-owned Agent definitions.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe agent --help",
    )
    agent_subparsers = agent_parser.add_subparsers(
        dest="agent_command",
        metavar="{list,show,models,create,update,enable,disable,remove,import,run}",
    )
    agent_subparsers.required = True

    agent_list_parser = agent_subparsers.add_parser("list", help="List Avibe Agents")
    agent_list_parser.add_argument("--backend", choices=AGENT_BACKENDS, help="Filter by backend")
    agent_list_parser.add_argument(
        "--include-disabled",
        action="store_true",
        help="Include disabled Agents while keeping pagination",
    )
    agent_list_parser.add_argument("--disabled", action="store_true", help="Show only disabled Agents")
    _add_pagination_args(agent_list_parser, help_command="vibe agent list --help")
    _add_json_noop(agent_list_parser)

    agent_show_parser = agent_subparsers.add_parser("show", help="Show one Avibe Agent")
    agent_show_parser.add_argument("name", help="Agent name")
    _add_brief_arg(agent_show_parser, list_command="vibe agent list")
    _add_json_noop(agent_show_parser)

    agent_default_parser = agent_subparsers.add_parser("default", help="Set the default Avibe Agent")
    agent_default_parser.add_argument("name", help="Agent name")
    _add_json_noop(agent_default_parser)

    agent_models_parser = agent_subparsers.add_parser(
        "models",
        help="List available models and reasoning efforts for an Agent or backend",
        description=(
            "List the models and reasoning-effort levels available to an Agent (by name) "
            "or to a backend directly. Reasoning efforts are nested per model. For OpenCode "
            "this includes custom providers and user-added models; use --provider to filter."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe agent models --help",
    )
    agent_models_parser.add_argument(
        "name", nargs="?", help="Agent name. Omit and pass --backend to query a backend directly."
    )
    agent_models_parser.add_argument(
        "--backend", choices=AGENT_BACKENDS, help="Query a backend directly instead of an Agent."
    )
    agent_models_parser.add_argument(
        "--provider", help="Filter to one OpenCode provider id (OpenCode backend only)."
    )
    agent_models_parser.add_argument("--model", help="Only show reasoning efforts for this model id.")
    _add_pagination_args(agent_models_parser, help_command="vibe agent models --help")
    _add_json_noop(agent_models_parser)

    agent_create_parser = agent_subparsers.add_parser("create", help="Create an Avibe Agent")
    agent_create_parser.add_argument("name", help="Globally unique Agent name")
    agent_create_parser.add_argument("--backend", required=True, choices=AGENT_BACKENDS)
    agent_create_parser.add_argument("--description")
    agent_create_parser.add_argument("--model")
    agent_create_parser.add_argument("--reasoning-effort")
    system_prompt_group = agent_create_parser.add_mutually_exclusive_group()
    system_prompt_group.add_argument("--system-prompt")
    system_prompt_group.add_argument("--system-prompt-file")
    agent_create_parser.add_argument("--metadata", help="JSON object stored with the Agent")
    agent_create_parser.add_argument("--disabled", action="store_true", help="Create the Agent disabled")
    _add_json_noop(agent_create_parser)

    agent_update_parser = agent_subparsers.add_parser("update", help="Update editable Avibe Agent fields")
    agent_update_parser.add_argument("name", help="Agent name. Name and backend are immutable.")
    agent_update_parser.add_argument("--description")
    agent_update_parser.add_argument("--clear-description", action="store_true")
    agent_update_parser.add_argument("--model")
    agent_update_parser.add_argument("--clear-model", action="store_true")
    agent_update_parser.add_argument("--reasoning-effort")
    agent_update_parser.add_argument("--clear-reasoning-effort", action="store_true")
    update_prompt_group = agent_update_parser.add_mutually_exclusive_group()
    update_prompt_group.add_argument("--system-prompt")
    update_prompt_group.add_argument("--system-prompt-file")
    update_prompt_group.add_argument("--clear-system-prompt", action="store_true")
    agent_update_parser.add_argument("--metadata", help="Replace metadata with a JSON object")
    enabled_group = agent_update_parser.add_mutually_exclusive_group()
    enabled_group.add_argument("--enable", action="store_true", help="Enable this Agent")
    enabled_group.add_argument("--disable", action="store_true", help="Disable this Agent")
    _add_json_noop(agent_update_parser)

    agent_enable_parser = agent_subparsers.add_parser("enable", help="Enable an Avibe Agent")
    agent_enable_parser.add_argument("name", help="Agent name")
    _add_json_noop(agent_enable_parser)

    agent_disable_parser = agent_subparsers.add_parser("disable", help="Disable an Avibe Agent")
    agent_disable_parser.add_argument("name", help="Agent name")
    _add_json_noop(agent_disable_parser)

    agent_remove_parser = agent_subparsers.add_parser("remove", help="Remove an Avibe Agent")
    agent_remove_parser.add_argument("name", help="Agent name")
    _add_json_noop(agent_remove_parser)

    agent_import_parser = agent_subparsers.add_parser("import", help="Import global or file-based Agents")
    import_source_group = agent_import_parser.add_mutually_exclusive_group(required=True)
    import_source_group.add_argument("--file", help="Import one markdown Agent file")
    import_source_group.add_argument("--from", dest="from_source", choices=NATIVE_CLI_BACKENDS)
    agent_import_parser.add_argument("--backend", choices=AGENT_BACKENDS, help="Backend for --file imports")
    agent_import_parser.add_argument("--name", help="Import one named global Agent from --from source")
    agent_import_parser.add_argument("--all", action="store_true", help="Import all global Agents from --from source")
    _add_json_noop(agent_import_parser)

    agent_run_parser = agent_subparsers.add_parser(
        "run",
        help="Run an Avibe Agent",
        description=(
            "New background Session, existing Session, or a fork. Runs are async. "
            "Needs Avibe running."
        ),
        epilog=_agent_run_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe agent run --help",
    )
    agent_run_parser.add_argument("--agent", metavar="NAME", help="Agent for a new Session (a fork: same backend only)")
    agent_run_parser.add_argument(
        "--bot", metavar="BOT", help="Message a Bot's Session"
    )
    agent_run_parser.add_argument(
        "--session-id", metavar="ID", help="Join this Session's running turn, or start one if idle"
    )
    agent_run_parser.add_argument("--queue", action="store_true", help="With --session-id/--bot: wait for the running turn")
    agent_run_parser.add_argument("--fork-session", metavar="ID", help="Fork this Session's context, backend, scope, and cwd")
    agent_run_parser.add_argument("--fork-self", action="store_true", help="Fork the caller Session")
    agent_run_parser.add_argument("--same-scope", action="store_true", help="Place the new Session in the caller's scope")
    agent_run_parser.add_argument("--scope-id", metavar="ID", help="Place the new Session in this scopes.id")
    agent_run_parser.add_argument("--project", metavar="NAME", help="New Session Project placement")
    agent_run_parser.add_argument(
        "--visible",
        dest="visibility",
        action="store_const",
        const="foreground",
        help="Make the new Session user-facing",
    )
    agent_run_parser.add_argument("--model", help="The new Session's model ('vibe agent models')")
    agent_run_parser.add_argument("--reasoning-effort", metavar="EFFORT", help="Its reasoning effort")
    agent_run_parser.add_argument("--speed", choices=SESSION_SPEED_CHOICES, metavar="SPEED", help="fast or standard")
    agent_run_parser.add_argument("--cwd", metavar="DIR", help="Working directory for a new, unforked Session")
    agent_run_parser.add_argument("--callback", action="store_true", help="Deprecated no-op")
    agent_run_parser.add_argument("--callback-session-id", metavar="ID", help="Deprecated no-op")
    agent_run_parser.add_argument("--no-callback", action="store_true", help="Deprecated no-op (the default)")
    agent_run_parser.add_argument(
        "--no-reply",
        action="store_true",
        help="Existing Session/Bot: no delegation or read receipt",
    )
    agent_run_parser.add_argument(
        "--close-after",
        action="store_true",
        help="Release the new Session's runtime at the end",
    )
    agent_run_parser.add_argument("--sync", dest="sync_run", action="store_true", help="Wait and print the finished run")
    agent_run_parser.add_argument("--wait-timeout", metavar="SEC", type=float, help="With --sync: maximum seconds to wait")
    agent_message_group = agent_run_parser.add_mutually_exclusive_group(required=True)
    agent_message_group.add_argument("--message", metavar="TEXT", help="Message for the Agent")
    agent_message_group.add_argument("--message-file", metavar="PATH", help="Read the message from a UTF-8 file")
    _add_json_noop(agent_run_parser)

    bot_parser = subparsers.add_parser(
        "bot",
        help="Manage Bots",
        description=(
            "List, create, and manage Bots: standing members with one permanent Session and a directory of "
            "their own memory. Bots belong to the instance Owner."
        ),
        epilog=_bot_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe bot --help",
    )
    bot_subparsers = bot_parser.add_subparsers(dest="bot_command", metavar="{list,show,create,set,update,remove}")
    bot_subparsers.required = True
    bot_list_parser = bot_subparsers.add_parser("list", help="List Bots, the main Bot first")
    _add_pagination_args(bot_list_parser, help_command="vibe bot list --help")
    _add_json_noop(bot_list_parser)
    bot_show_parser = bot_subparsers.add_parser("show", help="Show one Bot")
    bot_show_parser.add_argument("handle", help="Bot handle, such as main")
    _add_json_noop(bot_show_parser)

    def add_avatar_args(parser, *, clear: bool) -> None:
        parser.add_argument("--emoji", help="Avatar emoji, with --hue")
        parser.add_argument("--hue", type=int, metavar="0-359", help="Avatar background hue, with --emoji")
        if clear:
            parser.add_argument("--clear-avatar", action="store_true", help="Go back to the default avatar")

    bot_create_parser = bot_subparsers.add_parser(
        "create",
        help="Create a Vibey Agent and its Bot",
        description=(
            "Create a Vibey Agent, named after the handle, and make it a Bot with its Session and directory. "
            "Without --handle the handle comes from the name. Without --model the Bot follows the main Bot's model."
        ),
        error_help_command="vibe bot create --help",
    )
    bot_create_parser.add_argument("--name", required=True, help="Display name, in any language")
    bot_create_parser.add_argument(
        "--handle", help="Lowercase handle, 2 to 24 letters, digits, or hyphens; frozen once created"
    )
    bot_create_parser.add_argument("--role", help="The Bot's role, stored as its Agent's description")
    bot_create_parser.add_argument("--model", help="Model for the Bot's Agent")
    bot_create_parser.add_argument("--reasoning-effort", metavar="EFFORT", help="Reasoning effort for the Bot's Agent")
    add_avatar_args(bot_create_parser, clear=False)
    _add_json_noop(bot_create_parser)

    bot_set_parser = bot_subparsers.add_parser(
        "set",
        help="Make an existing Vibey Agent a Bot",
        description=(
            "Make an enabled Vibey Agent a Bot, other than the built-in vibey Agent and the default Agent. Its "
            "handle is its Agent name; an Agent that was a Bot before gets its old handle back, with its Session "
            "and directory."
        ),
        error_help_command="vibe bot set --help",
    )
    bot_set_parser.add_argument("agent", help="Agent name")
    bot_set_parser.add_argument("--name", required=True, help="Display name, in any language")
    add_avatar_args(bot_set_parser, clear=False)
    _add_json_noop(bot_set_parser)

    bot_update_parser = bot_subparsers.add_parser(
        "update",
        help="Change a Bot's display name or avatar",
        description=(
            "Change a Bot's display name or emoji avatar. Change its role, model, or instructions with "
            "`vibe agent update`. Bots are listed by recent use, so there is no position to set."
        ),
        error_help_command="vibe bot update --help",
    )
    bot_update_parser.add_argument("handle", help="Bot handle")
    bot_update_parser.add_argument("--name", help="New display name")
    add_avatar_args(bot_update_parser, clear=True)
    _add_json_noop(bot_update_parser)

    bot_remove_parser = bot_subparsers.add_parser(
        "remove",
        help="Remove the Bot role, keeping the Agent, Session, and directory",
        error_help_command="vibe bot remove --help",
    )
    bot_remove_parser.add_argument("handle", help="Bot handle")
    _add_json_noop(bot_remove_parser)

    runs_parser = subparsers.add_parser(
        "runs",
        help="Inspect and manage Agent run records",
        description="List, inspect, and request cancellation for Agent run records.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe runs --help",
    )
    runs_subparsers = runs_parser.add_subparsers(dest="runs_command", metavar="{list,show,cancel}")
    runs_subparsers.required = True
    runs_list_parser = runs_subparsers.add_parser(
        "list",
        help="List Agent runs",
        description=(
            "List Agent runs in the caller Session, newest first. Use --session-id for another "
            "Session or --global for every Session."
        ),
        error_help_command="vibe runs list --help",
    )
    _add_session_scope_args(runs_list_parser, items="runs")
    runs_list_parser.add_argument("--status", help="Filter by run status")
    runs_list_parser.add_argument("--type", help="Filter by run type")
    runs_list_parser.add_argument("--agent", help="Filter by Avibe Agent name")
    runs_list_parser.add_argument("--backend", choices=AGENT_BACKENDS, help="Filter by backend")
    runs_list_parser.add_argument("--definition-id", help="Filter by task or watch definition ID")
    runs_list_parser.add_argument("--created-after", help="Filter by created_at >= timestamp, or relative value such as 6h or 7d")
    runs_list_parser.add_argument("--created-before", help="Filter by created_at <= timestamp, or relative value such as 6h or 7d")
    runs_list_parser.add_argument("--q", dest="query", help="Search common run text fields")
    _add_pagination_args(runs_list_parser, help_command="vibe runs list --help")
    _add_json_noop(runs_list_parser)
    runs_show_parser = runs_subparsers.add_parser("show", help="Show one Agent run")
    runs_show_parser.add_argument("run_id", nargs="?")
    _add_brief_arg(runs_show_parser, list_command="vibe runs list")
    _add_json_noop(runs_show_parser)
    runs_cancel_parser = runs_subparsers.add_parser(
        "cancel",
        help="Request best-effort cancellation for one run; a run already in the live Session turn stops that whole turn, like Session Stop",
    )
    runs_cancel_parser.add_argument("run_id")
    _add_json_noop(runs_cancel_parser)

    model_requests_parser = subparsers.add_parser(
        "model-requests",
        help="Inspect model requests Vibey kept because they did not succeed",
        description=(
            "List, inspect, and export the exact bytes of Vibey model requests that failed, were cancelled, or "
            "ended without a known outcome. Output never includes a request or response body; export copies one "
            "into a private directory you choose."
        ),
        error_help_command="vibe model-requests --help",
    )
    model_requests_subparsers = model_requests_parser.add_subparsers(
        dest="model_requests_command", metavar="{list,show,export}"
    )
    model_requests_subparsers.required = True
    model_requests_list_parser = model_requests_subparsers.add_parser(
        "list",
        help="List kept model requests, newest first",
        error_help_command="vibe model-requests list --help",
    )
    model_requests_list_parser.add_argument("--session-id", help="Only requests of this Session")
    model_requests_list_parser.add_argument(
        "--state", choices=["failed", "cancelled", "unknown", "pending"], help="Only requests in this state"
    )
    _add_pagination_args(model_requests_list_parser, help_command="vibe model-requests list --help")
    _add_json_noop(model_requests_list_parser)
    model_requests_show_parser = model_requests_subparsers.add_parser(
        "show",
        help="Show one kept model request's metadata",
        error_help_command="vibe model-requests show --help",
    )
    model_requests_show_parser.add_argument("request_id")
    _add_json_noop(model_requests_show_parser)
    model_requests_export_parser = model_requests_subparsers.add_parser(
        "export",
        help="Copy one kept model request's files into DIR/<id>/",
        description=(
            "Copy request.bin, response.bin, and meta.json of one kept model request into a new private "
            "directory DIR/<id>/. The files may hold prompts and tool output; keep them private."
        ),
        error_help_command="vibe model-requests export --help",
    )
    model_requests_export_parser.add_argument("request_id")
    model_requests_export_parser.add_argument("--to", required=True, metavar="DIR", help="Directory to export into")
    _add_json_noop(model_requests_export_parser)

    who = subparsers.add_parser('who', help='Who is doing what right now', error_help_command='vibe who --help')
    who.add_argument('--all', action='store_true', help='Include Sessions active in the last 24 hours (at most 100)')
    lookup = who.add_mutually_exclusive_group()
    lookup.add_argument('--bot', metavar='HANDLE', help='Show one Bot and the Sessions it dispatched')
    lookup.add_argument('--session-id', metavar='ID', help='Show one Session with every field')
    _add_json_flag(who)
    who_set = who.add_subparsers(dest='who_command').add_parser('set', help="Write this Session's own line",
                                                                error_help_command='vibe who set --help')
    own = who_set.add_mutually_exclusive_group()
    own.add_argument('line', nargs='?', help='What this Session is doing')
    own.add_argument('--clear', action='store_true', help='Remove the own line')
    who_set.add_argument('--json', action='store_true', default=argparse.SUPPRESS, help='Print the row as JSON')

    harness_parser = subparsers.add_parser(
        "harness",
        help="Inspect unified Harness live state and anomalies",
        description="Inspect active Runs, armed Watches, upcoming Tasks, and live anomalies.",
        error_help_command="vibe harness --help",
    )
    harness_subparsers = harness_parser.add_subparsers(
        dest="harness_command",
        metavar="{status}",
    )
    harness_subparsers.required = True
    harness_status_parser = harness_subparsers.add_parser(
        "status",
        help="Show the bounded live/anomaly snapshot",
        description="Show live Runs, armed Watches, upcoming Tasks, and anomalies for the caller Session. Use --session-id for another Session or --global for every Session.",
        error_help_command="vibe harness status --help",
    )
    _add_session_scope_args(harness_status_parser, items="Harness work")
    _add_json_noop(harness_status_parser)

    session_parser = subparsers.add_parser(
        "session",
        help="Inspect, control, and update Agent sessions",
        description=(
            "Manage Avibe Agent sessions. 'list' and 'get' are read-only views; "
            "'send-now' promotes the exact queued head, steering it when active; "
            "'update' changes title, visibility, or scope. Commands that act on one "
            "Session take --session-id and default to the caller Session. Archived "
            "sessions are soft-deleted and never surfaced."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session --help",
        error_hint="Run one of the session subcommands below. Start with: vibe session list",
    )
    session_subparsers = session_parser.add_subparsers(
        dest="session_command",
        metavar="{list,get,queue,send-now,update}",
    )
    session_subparsers.required = True
    session_list_parser = session_subparsers.add_parser(
        "list",
        help="List active sessions, most-recently-active first",
        description=(
            f"List active (non-archived) Agent sessions, {DEFAULT_PAGE_LIMIT} per page, "
            "newest activity first."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session list --help",
    )
    session_list_parser.add_argument(
        "--type",
        help="Filter by platform: avibe (Web/Workbench), slack, discord, telegram, lark, wechat.",
    )
    session_list_scope = session_list_parser.add_mutually_exclusive_group()
    session_list_scope.add_argument(
        "--mine",
        action="store_true",
        help="List Sessions this caller dispatched to or exchanged Agent Runs with.",
    )
    session_list_scope.add_argument(
        "--project",
        metavar="NAME",
        help="List Sessions in the named Avibe Project (name or id).",
    )
    _add_pagination_args(session_list_parser, help_command="vibe session list --help")
    _add_json_noop(session_list_parser)
    session_get_parser = session_subparsers.add_parser(
        "get",
        help="Show one session's full detail by ID",
        description=(
            "Show full detail for one active session: the caller Session by default, or --session-id. "
            "An archived or missing ID is reported as not found."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session get --help",
    )
    _add_session_target_arg(session_get_parser)
    _add_brief_arg(session_get_parser, list_command="vibe session list")
    _add_json_noop(session_get_parser)
    session_send_now_parser = session_subparsers.add_parser(
        "send-now",
        help="Promote the exact existing FIFO queue head",
        description=(
            "Promote the exact current P3 queue head without adding a message. "
            "If a native Turn is active, Avibe steers that head into it; if the "
            "Session is idle, Avibe starts that head as a new Turn. A stale head "
            "is refused rather than replaced by the next queued item."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session send-now --help",
    )
    _add_session_target_arg(session_send_now_parser)
    _add_json_noop(session_send_now_parser)
    session_queue_parser = session_subparsers.add_parser(
        "queue",
        help="Inspect or remove queued Session messages",
        description=(
            "Inspect a Session's durable FIFO input queue or remove one queued "
            "message by its stable ID. Queue removal never targets transcript "
            "messages or reorders the remaining queue."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session queue --help",
    )
    session_queue_subparsers = session_queue_parser.add_subparsers(
        dest="session_queue_command",
        metavar="{list,remove}",
    )
    session_queue_subparsers.required = True
    session_queue_list_parser = session_queue_subparsers.add_parser(
        "list",
        help="List a Session's queued messages in FIFO order",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session queue list --help",
    )
    _add_session_target_arg(session_queue_list_parser)
    _add_pagination_args(
        session_queue_list_parser,
        help_command="vibe session queue list --help",
    )
    _add_json_noop(session_queue_list_parser)
    session_queue_remove_parser = session_queue_subparsers.add_parser(
        "remove",
        help="Remove one queued message by stable ID",
        description=(
            "Remove one message only when it is still queued in the named "
            "Session. A stale or cross-Session ID returns removed=false."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session queue remove --help",
    )
    session_queue_remove_parser.add_argument("message_id", help="Queued message ID")
    _add_session_target_arg(session_queue_remove_parser)
    _add_json_noop(session_queue_remove_parser)
    session_models_parser = session_subparsers.add_parser(
        "models",
        help="Show a Session's model, effort, and speed, and what it can switch to",
        description=(
            "Show one Session's current model, reasoning effort, and speed, and the menu it can switch to: "
            "the models, the efforts each allows, and which have a fast tier. The same menu as the Web "
            "model picker. Switch with `vibe session update --model/--reasoning-effort/--speed`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session models --help",
    )
    _add_session_target_arg(session_models_parser)
    _add_pagination_args(session_models_parser, help_command="vibe session models --help")
    _add_json_noop(session_models_parser)
    session_update_parser = session_subparsers.add_parser(
        "update",
        help="Update a session's title, visibility, scope, model, reasoning effort, or speed",
        description=(
            "Update one active Session. Moving scope never changes its stored working directory. "
            "A model, effort, or speed change reaches a running Vibey Turn at its next model request, and a "
            "Claude Code, Codex, or OpenCode Session at its next Turn (the reply's `applies_from`); "
            "`vibe session models` lists the values it accepts."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session update --help",
    )
    _add_session_target_arg(session_update_parser)
    session_update_parser.add_argument(
        "--title", help="New title. Pass an empty string to clear it (reverts to id-based display)."
    )
    session_update_parser.add_argument(
        "--if-untitled",
        action="store_true",
        help="Set --title only if no user or Agent has titled the Session; else keep it (updated: false).",
    )
    session_visibility_group = session_update_parser.add_mutually_exclusive_group()
    session_visibility_group.add_argument(
        "--visible",
        dest="visibility",
        action="store_const",
        const="foreground",
        help="Promote the Session into normal chat lists.",
    )
    session_visibility_group.add_argument(
        "--hidden",
        dest="visibility",
        action="store_const",
        const="background",
        help="Hide the Session from normal chat lists and suppress outward delivery.",
    )
    session_update_parser.add_argument(
        "--scope-id",
        help="Move to an existing scopes.id, or pass 'none' to make the Session standalone.",
    )
    session_update_parser.add_argument(
        "--model", help="Model for the Session from now on ('vibe session models')"
    )
    session_update_parser.add_argument(
        "--reasoning-effort", metavar="EFFORT", help="Reasoning effort for the Session from now on"
    )
    session_update_parser.add_argument(
        "--speed", choices=SESSION_SPEED_CHOICES, help="fast: the vendor's faster, pricier tier; standard: the default"
    )
    _add_json_noop(session_update_parser)

    vault_parser = subparsers.add_parser(
        "vault",
        help="Store and deliver secrets to agents without exposing values",
        description=(
            "Manage Vault secrets. Values are encrypted at rest and never printed to stdout: "
            "agents refer to them by name, tag, or skill tag. 'vibe vault run' injects static "
            "secrets into a child process environment, so avoid commands that print env vars or "
            "secret-bearing debug output."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault --help",
        error_hint="Run one of the vault subcommands below. Start with: vibe vault list",
    )
    vault_subparsers = vault_parser.add_subparsers(
        dest="vault_command",
        metavar="{list,find,tags,edit,remove,run,fetch,access,sign,await,request,release,export,inject,key}",
    )
    vault_subparsers.required = True

    vault_list_parser = vault_subparsers.add_parser(
        "list",
        help="List secrets (names + masked metadata; never values)",
        description="List secret names with masked metadata, 20 per page by default. Values are never shown.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault list --help",
    )
    vault_list_parser.add_argument("--tag", action="append", metavar="TAG[,TAG2]", help="Only list secrets with all of these tags. Repeatable; comma-separated values allowed.")
    vault_list_parser.add_argument("--q", dest="query_filter", help="Search value-free metadata such as name, description, tags, allowed hosts, or public signing address")
    vault_list_parser.add_argument("--kind", choices=["static", "keypair"], help="Only show this secret kind")
    vault_list_parser.add_argument("--protection", choices=["standard", "protected"], help="Only show this protection tier")
    _add_pagination_args(vault_list_parser, help_command="vibe vault list --help")
    _add_json_noop(vault_list_parser)

    vault_find_parser = vault_subparsers.add_parser(
        "find",
        help="Search secrets and signing keys by keyword",
        description="Search Vault secrets by keyword, 20 per page by default. Rows are the same value-free rows 'vibe vault list' prints.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault find --help",
    )
    vault_find_parser.add_argument("query", nargs="?", help="Keyword to search across value-free metadata")
    vault_find_parser.add_argument("--q", dest="query_filter", help="Keyword search; use instead of positional query")
    vault_find_parser.add_argument("--tag", action="append", metavar="TAG[,TAG2]", help="Only show secrets with all of these tags. Repeatable; comma-separated values allowed.")
    vault_find_parser.add_argument("--kind", choices=["static", "keypair"], help="Only show this secret kind")
    vault_find_parser.add_argument("--protection", choices=["standard", "protected"], help="Only show this protection tier")
    _add_pagination_args(vault_find_parser, help_command="vibe vault find --help")
    _add_json_noop(vault_find_parser)

    vault_tags_parser = vault_subparsers.add_parser(
        "tags",
        help="List available Vault tags",
        description="List normal tags and skill tags with secret counts, 20 per page by default.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault tags --help",
    )
    vault_tags_parser.add_argument("query", nargs="?", help="Keyword to search tag names")
    vault_tags_parser.add_argument("--q", dest="query_filter", help="Keyword search; use instead of positional query")
    vault_tags_parser.add_argument("--type", choices=["tag", "skill"], help="Only show normal tags or skill tags")
    _add_pagination_args(vault_tags_parser, help_command="vibe vault tags --help")
    _add_json_noop(vault_tags_parser)

    vault_remove_parser = vault_subparsers.add_parser(
        "remove",
        help="Request user approval to delete a secret",
        description="Ask the user to delete a secret by name. Returns a request ID; never deletes without approval.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault remove --help",
    )
    vault_remove_parser.add_argument("name", help="Secret name to delete")
    vault_remove_parser.add_argument("--reason", help="Why the secret should be deleted (shown to the user)")
    vault_remove_parser.add_argument(
        "--no-callback", action="store_true",
        help="Don't auto-resume this Session after the decision; check it with 'vibe vault await'",
    )
    _add_json_noop(vault_remove_parser)

    vault_generate_parser = vault_subparsers.add_parser(
        "generate",
        help="Generate and seal a new Standard secret without seeing its value",
        description=(
            "The running Avibe service asks avault to generate and seal one static Standard record. "
            "No value is returned. Creates a new secret, or an explicitly named NEW field of an existing "
            "Standard static secret. Never overwrites or rotates values. Use vibe vault request for "
            "existing values or Protected secrets. Requires Member capability and a compatible service/avault."
        ),
        epilog=(
            "Examples: vibe vault generate LOGIN --field password --length 32 --no-lookalikes; "
            "vibe vault generate LOGIN --field api_token --type hex --bytes 32"
        ),
        error_help_command="vibe vault generate --help",
    )
    vault_generate_parser.add_argument("name", help="New secret name, or existing static Standard secret for a new field")
    vault_generate_parser.add_argument("--field", help="New field label; new secrets default to value")
    vault_generate_parser.add_argument("--type", choices=["password", "hex", "base64"], default="password", help="Format (default password)")
    vault_generate_parser.add_argument("--length", type=int, help="Password characters, 8..100 (default 24); password only")
    vault_generate_parser.add_argument("--bytes", type=int, help="Random bytes, 16..64 (default 32); hex/base64 only")
    vault_generate_parser.add_argument("--no-digits", action="store_true", default=None, help="Exclude digits; password only")
    vault_generate_parser.add_argument("--no-symbols", action="store_true", default=None, help="Exclude symbols; password only")
    vault_generate_parser.add_argument("--no-lookalikes", action="store_true", default=None, help="Exclude 0 O 1 l I; password only")
    vault_generate_parser.add_argument("--description", help="Set description")
    vault_generate_parser.add_argument("--tag", action="append", metavar="TAG[,TAG2]", help="Replace normal tags; preserve skill tags (repeatable)")
    vault_generate_parser.add_argument("--skill", action="append", metavar="SKILL[,SKILL2]", help="Replace skill tags; preserve normal tags (repeatable)")
    vault_generate_parser.add_argument("--allow-host", action="append", metavar="HOST[,HOST2]", help="Replace allowed fetch hosts (repeatable)")
    vault_generate_parser.add_argument("--fetch-auth", choices=["bearer", "header", "query"], help="Set fetch credential injection mode")
    vault_generate_parser.add_argument("--auth-name", help="Header/query name for --fetch-auth header/query")
    vault_generate_parser.add_argument("--protection", help=argparse.SUPPRESS)
    _add_json_noop(vault_generate_parser)

    vault_edit_parser = vault_subparsers.add_parser(
        "edit",
        help="Edit value-free secret metadata",
        description=(
            "Edit Vault metadata only: description, tags/skill tags, and brokered-fetch policy. "
            "This command never accepts or changes secret values, key material, kind, protection tier, or name."
        ),
        epilog=(
            "Examples:\n"
            "  vibe vault edit OPENAI_API_KEY --description 'OpenAI production key' --tag prod --skill support\n"
            "  vibe vault edit GITHUB_TOKEN --allow-host api.github.com --fetch-auth bearer\n"
            "  vibe vault edit GITHUB_TOKEN --metadata-json '{\"tags\":[\"prod\"],\"policy\":{\"allowed_hosts\":[\"api.github.com\"]}}'"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault edit --help",
    )
    vault_edit_parser.add_argument("name", help="Secret name to edit")
    vault_edit_parser.add_argument("--description", help="Replace the description")
    vault_edit_parser.add_argument("--clear-description", action="store_true", help="Clear the description")
    vault_edit_parser.add_argument("--tag", action="append", metavar="TAG[,TAG2]", help="Replace normal tags. Repeatable; comma-separated values allowed.")
    vault_edit_parser.add_argument("--skill", action="append", metavar="SKILL[,SKILL2]", help="Replace skill tags using skill:<name>. Repeatable.")
    vault_edit_parser.add_argument("--clear-tags", action="store_true", help="Clear all normal and skill tags")
    vault_edit_parser.add_argument("--allow-host", action="append", metavar="HOST[,HOST2]", help="Replace allowed fetch hosts. Repeatable; comma-separated values allowed.")
    vault_edit_parser.add_argument("--clear-allowed-hosts", action="store_true", help="Clear allowed fetch hosts")
    vault_edit_parser.add_argument("--fetch-auth", choices=["bearer", "header", "query"], help="Set the fetch credential injection mode")
    vault_edit_parser.add_argument("--auth-name", help="Header or query parameter name for --fetch-auth header/query")
    vault_edit_parser.add_argument("--clear-fetch-auth", action="store_true", help="Clear explicit fetch auth policy")
    vault_edit_parser.add_argument("--metadata-json", help="Inline JSON object with description, tags, and/or policy")
    _add_json_noop(vault_edit_parser)

    vault_run_parser = vault_subparsers.add_parser(
        "run",
        help="Run a command with secrets injected into its environment",
        description=(
            "Resolve static secrets and exec a command with them in its environment only. Avibe "
            "does not print values itself, but the command's own stdout/stderr passes through; "
            "avoid commands that print env vars, config, or secret-bearing errors."
        ),
        epilog="Example: vibe vault run --env OPENAI_API_KEY --tag deploy --skill github-release -- python sync.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault run --help",
    )
    vault_run_parser.add_argument(
        "--env",
        action="append",
        metavar="NAME[,N2]|LOCAL=NAME",
        help="Inject secret NAME or NAME.field as env var NAME (NAME.field defaults to NAME_FIELD; LOCAL=NAME[.field] to rename; comma-separates several). Repeatable.",
    )
    vault_run_parser.add_argument("--tag", action="append", metavar="TAG", help="Inject all value-deliverable secrets with this tag. Repeatable.")
    vault_run_parser.add_argument("--skill", action="append", metavar="SKILL", help="Sugar for --tag skill:SKILL. Repeatable.")
    vault_run_parser.add_argument("--provision-request-id", action="append", metavar="ID",
                                  help="Require the selected temporary record from this fulfilled request (repeatable)")
    _add_vault_approval_wait_args(vault_run_parser)
    vault_run_parser.add_argument("command_argv", nargs=argparse.REMAINDER, help="-- followed by the command to run")
    _add_json_noop(vault_run_parser)

    vault_fetch_parser = vault_subparsers.add_parser(
        "fetch",
        help="Make an authenticated HTTP request without exposing the credential",
        description=(
            "Forward an HTTP request with a vault secret attached at egress (Authorization: Bearer "
            "by default). The agent never sees the credential — only the response body, which is "
            "written to stdout (or --output). The secret must declare --allow-host (domain binding): "
            "a request to any other host is refused before the secret is even decrypted."
        ),
        epilog="Example: vibe vault fetch --auth GITHUB_PAT --method POST --url https://api.github.com/repos/o/r/issues --data-file body.json",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault fetch --help",
    )
    vault_fetch_parser.add_argument("--auth", required=True, metavar="NAME[.field]", help="Secret record to attach as the request credential")
    vault_fetch_parser.add_argument("--url", required=True, help="Target URL (host must be in the secret's allowed_hosts)")
    vault_fetch_parser.add_argument("--method", default="GET", help="HTTP method (default GET)")
    vault_fetch_parser.add_argument("--header", action="append", metavar="'Name: value'", help="Extra request header (repeatable)")
    vault_fetch_parser.add_argument("--data", help="Request body (string)")
    vault_fetch_parser.add_argument("--data-file", help="Request body read from this file")
    vault_fetch_parser.add_argument("--output", help="Write the response body to this file instead of stdout")
    vault_fetch_parser.add_argument("--provision-request-id", metavar="ID",
                                    help="Require the selected temporary record from this fulfilled request")
    _add_vault_approval_wait_args(vault_fetch_parser)
    _add_json_noop(vault_fetch_parser)

    vault_access_parser = vault_subparsers.add_parser(
        "access",
        help="Request approval to use a static secret",
        description=(
            "Create a pending access request for a static secret in the current Agent Session. "
            "For protected secrets, the browser releases only an avault-bound DEK blind box; "
            "then run/fetch/inject deliver the value inside avault."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault access --help",
    )
    vault_access_parser.add_argument("name", help="Static secret or record reference NAME[.field] to request")
    vault_access_parser.add_argument("--session-id", help="Agent Session ID. Defaults from AVIBE_SESSION_ID inside an Agent shell.")
    vault_access_parser.add_argument("--skill", help="Skill requesting the secret")
    vault_access_parser.add_argument("--command", dest="operation_command", help="Command or operation shown to the user")
    vault_access_parser.add_argument("--egress", help="Egress description shown to the user")
    vault_access_parser.add_argument(
        "--no-callback",
        action="store_true",
        help="Don't auto-resume this Session when the request resolves (you'll re-check it yourself)",
    )
    _add_json_noop(vault_access_parser)

    vault_sign_parser = vault_subparsers.add_parser(
        "sign",
        help="Sign a digest or a Solana message (protected and ask-first standard keys need approval)",
        description=(
            "HD needs --chain. secp256k1 takes --digest; Solana takes exact --message-hex, not a hash. "
            "Protected/ask-first keys need approval (Solana: use a durable nonce; the caller creates and funds the nonce account). "
            'Protected contexts include {"kind":"solana-transaction-v1","messageHex":"HEX"} matching --message-hex; '
            "bitcoin-taproot-keypath-v1 with schnorr-secp256k1-bip341-keypath; bitcoin-p2wpkh-v1/bitcoin-p2pkh-v1 "
            "with ecdsa-secp256k1-der (p2pkh holds its parent tx: use --signing-context-file)."
        ),
        epilog=(
            "Example ($MESSAGE_HEX: unsigned serialized message):\n"
            '  vibe vault sign SOLANA_KEY --scheme ed25519 --message-hex "$MESSAGE_HEX"'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault sign --help",
    )
    vault_sign_parser.add_argument("name", help="Keypair secret name")
    vault_sign_parser.add_argument("--chain", choices=["evm", "bitcoin", "solana"], help="HD only; selects chain and scheme")
    vault_sign_parser.add_argument("--account", type=int, help="HD index 0..19 (default: 0)")
    vault_sign_parser.add_argument("--address-type", choices=["p2pkh", "p2wpkh", "p2tr"], help="HD only, default p2tr; one of bitcoin_address_types")
    vault_sign_parser.add_argument("--digest", help="32-byte digest as hex (secp256k1 schemes)")
    vault_sign_parser.add_argument(
        "--message-hex",
        help="Exact message bytes as hex, up to 1 MiB (ed25519 only)",
    )
    vault_sign_parser.add_argument(
        "--scheme",
        default=None,
        choices=[
            "ecdsa-secp256k1-recoverable",
            "ecdsa-secp256k1-der",
            "schnorr-secp256k1-bip340",
            "schnorr-secp256k1-bip341-keypath",
            "ed25519",
        ],
        help="Ordinary key scheme; HD chain/type fixes it",
    )
    vault_sign_parser.add_argument("--session-id", help="Session ID (Agent default: AVIBE_SESSION_ID)")
    vault_sign_parser.add_argument("--skill", help="Requesting Skill")
    vault_sign_parser.add_argument("--command", dest="operation_command", help="Operation shown to the user")
    vault_sign_parser.add_argument("--egress", help="Egress description shown to the user")
    vault_signing_context_input = vault_sign_parser.add_mutually_exclusive_group()
    vault_signing_context_input.add_argument(
        "--signing-context-json", metavar="JSON",
        help="Protected context JSON",
    )
    vault_signing_context_input.add_argument(
        "--signing-context-file", metavar="PATH",
        help="Same, as a regular UTF-8 file (max 2,162,688 bytes)",
    )
    vault_sign_parser.add_argument(
        "--no-callback",
        action="store_true",
        help="Don't auto-resume; check later with 'vault await'",
    )
    _add_json_noop(vault_sign_parser)

    vault_await_parser = vault_subparsers.add_parser(
        "await",
        help="Read or wait for a Vault request result",
        description="Return the request status/result. With --wait, poll until approved, denied, expired, or timeout.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault await --help",
    )
    vault_await_parser.add_argument("request_id", help="Vault request ID")
    vault_await_parser.add_argument("--wait", type=float, default=0, metavar="SECONDS", help="Poll for a decision up to SECONDS")
    _add_json_noop(vault_await_parser)

    vault_withdraw_parser = vault_subparsers.add_parser(
        "withdraw",
        help="Withdraw a pending Vault request of this Session, made by mistake",
        description=(
            "End a still-pending request of this Session (provide, access, sign or delete), in either tier. "
            "Its card leaves the pending list and a later approval is refused. A request being signed, "
            "decided or expired is left as it is."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault withdraw --help",
    )
    vault_withdraw_parser.add_argument("request_id", help="Vault request ID")
    _add_json_noop(vault_withdraw_parser)

    vault_export_parser = vault_subparsers.add_parser(
        "export",
        help="(advanced) Emit 'export NAME=...' lines for eval — prefer 'run'",
        description=(
            "Advanced/not recommended: print 'export NAME=value' lines for "
            "eval \"$(vibe vault export --env A --env B)\". The value transits the caller's shell, "
            "so this is weaker than 'run'; use only when several commands in one shell need the env."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault export --help",
    )
    vault_export_parser.add_argument("--env", action="append", metavar="NAME[,N2]|LOCAL=NAME", help="Secret(s) to export. Repeatable.")
    _add_json_noop(vault_export_parser)

    vault_inject_parser = vault_subparsers.add_parser(
        "inject",
        help="(advanced) Render secrets into a 0600 file — prefer 'run'",
        description=(
            "Advanced/not recommended: render secrets into a file for tools that read config files. "
            "The value lands on disk; prefer 'run' (env-only) where possible."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault inject --help",
    )
    vault_inject_parser.add_argument(
        "--keys",
        metavar="NAME[.field],...",
        help="Compatibility alias for comma-separated secret record references",
    )
    vault_inject_parser.add_argument(
        "--env",
        action="append",
        metavar="NAME[,N2]|LOCAL=NAME",
        help="Inject secret NAME or NAME.field using the same selectors as vault run",
    )
    vault_inject_parser.add_argument("--tag", action="append", metavar="TAG", help="Inject all value-deliverable records from secrets with this tag. Repeatable.")
    vault_inject_parser.add_argument("--skill", action="append", metavar="SKILL", help="Sugar for --tag skill:SKILL. Repeatable.")
    vault_inject_parser.add_argument("--out", required=True, metavar="FILE", help="Output file (written 0600)")
    vault_inject_parser.add_argument("--format", default="dotenv", choices=["dotenv", "json", "yaml", "toml"], help="Output format (default dotenv)")
    _add_json_noop(vault_inject_parser)

    vault_key_parser = vault_subparsers.add_parser(
        "key",
        help="Back up / restore the vault machine key (for migration)",
        description=(
            "Export the machine key as a passphrase-wrapped blob, or import it on another "
            "machine. The machine key encrypts standard-tier secrets at rest; back it up if "
            "you move the vault somewhere the state dir doesn't travel with it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault key --help",
        error_hint="Run: vibe vault key export  |  vibe vault key import <file>  |  vibe vault key authorize",
    )
    vault_key_sub = vault_key_parser.add_subparsers(dest="vault_key_command", metavar="{export,import,authorize}")
    vault_key_sub.required = True
    vault_key_export_parser = vault_key_sub.add_parser(
        "export",
        help="Export the machine key (passphrase read from stdin)",
        description="Export the machine key wrapped under a passphrase read from stdin. Writes JSON to --out or stdout.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault key export --help",
    )
    vault_key_export_parser.add_argument("--out", help="Write the export blob here (defaults to stdout); created 0600")
    _add_json_noop(vault_key_export_parser)
    vault_key_import_parser = vault_key_sub.add_parser(
        "import",
        help="Restore the machine key from an export (passphrase from stdin)",
        description="Restore the machine key from an export blob. Refuses to overwrite an existing key without --force.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault key import --help",
    )
    vault_key_import_parser.add_argument("file", help="Export blob file produced by 'vibe vault key export'")
    vault_key_import_parser.add_argument("--force", action="store_true", help="Overwrite an existing machine key")
    _add_json_noop(vault_key_import_parser)
    vault_key_authorize_parser = vault_key_sub.add_parser(
        "authorize",
        help="Let avault read the machine key after macOS asks (one macOS dialog)",
        description=(
            "Run once when Vault reports avault_authorization_required, usually right after the first "
            "Developer ID signed avault replaced an older one. macOS shows one Keychain dialog on this "
            "Mac's screen: enter this Mac's login password and choose Always Allow. Run it yourself in a "
            "logged-in desktop session; over SSH, use Authorize avault on the Vault page in Avibe "
            "instead. Agents must ask the user rather than run it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault key authorize --help",
    )
    _add_json_noop(vault_key_authorize_parser)

    vault_request_parser = vault_subparsers.add_parser(
        "request",
        help="Ask the user to provide a missing secret",
        description="Record a request for a secret the user hasn't stored yet. With --wait, block until they provide it.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault request --help",
    )
    vault_request_parser.add_argument("name", help="Secret name being requested")
    from storage.vault_temporary import DEFAULT_TEMPORARY_MINUTES

    vault_request_parser.add_argument("--temp", nargs="?", type=_vault_temporary_minutes,
                                      const=DEFAULT_TEMPORARY_MINUTES, metavar="MINUTES",
                                      help="Automatically delete the secret 5–1440 minutes after it is saved (default: 15)")
    vault_request_parser.add_argument("--reason", help="Why the secret is needed (shown to the user)")
    vault_release_parser = vault_subparsers.add_parser("release", help="Delete a temporary secret you are allowed to use")
    vault_release_parser.add_argument("name", help="Temporary secret name")
    _add_json_noop(vault_release_parser)
    vault_request_parser.add_argument("--spec", help="Read non-secret creation hints from this JSON file, or '-' for stdin")
    vault_request_parser.add_argument("--spec-json", help="Inline JSON object with non-secret creation hints")
    vault_request_parser.add_argument("--wait", type=float, metavar="SECONDS", help="Block until fulfilled, up to SECONDS")
    vault_request_parser.add_argument("--no-wait", action="store_true", help="Return immediately (default)")
    vault_request_parser.add_argument(
        "--no-callback",
        action="store_true",
        help="Don't auto-resume this Session when the secret is provided (you'll re-check it yourself)",
    )
    _add_json_noop(vault_request_parser)

    show_parser = subparsers.add_parser(
        "show",
        help="Create, inspect, and publish session Show Pages",
        description=(
            "Manage the one visual Show Page attached to an Agent Session. "
            "Use it when an agent needs a web page for diagrams, reports, dashboards, or visual explanations."
        ),
        epilog=_show_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show --help",
        error_hint="Run one of the show subcommands below. Start with: vibe show path --session-id <session-id>",
    )
    show_parser.set_defaults(show_help_parser=show_parser)
    show_subparsers = show_parser.add_subparsers(
        dest="show_command",
        metavar="{list,path,status,update,mark,reply,marks,unmark,event,annotate}",
    )
    show_subparsers.required = False

    show_list_parser = show_subparsers.add_parser(
        "list",
        help="List existing Show Pages",
        description=(
            "List existing Show Pages without creating new pages: the caller Session's page by default, "
            "another Session's with --session-id, or every Session's with --global."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show list --help",
    )
    show_list_parser.add_argument(
        "--visibility",
        choices=("private", "limited", "public", "offline"),
        help="Filter by Show Page visibility.",
    )
    _add_session_scope_args(show_list_parser, items="Show Pages")
    show_list_parser.add_argument("--updated-after", help="Filter by updated_at >= timestamp, or relative value such as 6h or 7d.")
    show_list_parser.add_argument("--updated-before", help="Filter by updated_at <= timestamp, or relative value such as 6h or 7d.")
    show_list_parser.add_argument("--q", dest="query", help="Search session ID, share ID, or visibility.")
    _add_pagination_args(show_list_parser, help_command="vibe show list --help")
    _add_json_noop(show_list_parser)

    data_parser = subparsers.add_parser(
        "data",
        help="Inspect Avibe data, and run explicit trace-retention maintenance",
        description="Inspect local Avibe SQLite state with guarded read-only SQL, or run explicit maintenance: `query` is read-only, `retention --run` deletes old internal trace events online, and `retention --compact` requires the service and Web UI to be stopped.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe data --help",
    )
    data_subparsers = data_parser.add_subparsers(dest="data_command", metavar="{query,cache,retention,skill-usage}")
    data_subparsers.required = True
    skill_usage_parser = data_subparsers.add_parser(
        "skill-usage", help="Inspect or clear local Skill statistics (Instance Member or Owner)",
        description="Inspect or clear local Skill statistics (Instance Member or Owner)",
        error_help_command="vibe data skill-usage --help",
    )
    skill_usage_parser.add_argument("--clear", action="store_true", help="Clear Skill events and daily statistics.")
    skill_usage_parser.add_argument("--yes", action="store_true", help="Confirm clearing Skill statistics.")
    _add_json_noop(skill_usage_parser)
    data_cache_parser = data_subparsers.add_parser(
        "cache",
        help="Summarize Vibey cache behavior and current-list cost estimates",
        description=(
            "Read Vibey cache request facts without changing local state. Cost figures use the cached current "
            "standard price list, not historical bills; unknown or inferred facts are labeled in the result."
        ),
        error_help_command="vibe data cache --help",
    )
    data_cache_parser.add_argument("--since", help="Start time (ISO 8601 or relative value such as 6h or 7d; default 7d).")
    data_cache_parser.add_argument("--until", help="Exclusive end time (ISO 8601 or relative value; default now).")
    data_cache_parser.add_argument("--session-id", help="Limit the report to one Session.")
    data_cache_parser.add_argument("--model", help="Limit the report to one served model id.")
    data_cache_parser.add_argument("--creation-window", action="store_true", help="Bound source reads by row creation time; idle/classification still uses request start. Default: request-start window.")
    data_cache_parser.add_argument("--lookback-hours", type=_non_negative_int, help="Hours before the creation window to search for a comparison baseline (default 1).")
    data_cache_parser.add_argument("--print-sql", action="store_true", help="Print the bounded creation-window request SELECT for vibe data query instead of executing it.")
    _add_json_noop(data_cache_parser)
    data_query_parser = data_subparsers.add_parser(
        "query",
        help="Run one read-only SQL query",
        description="Run one guarded read-only SQL query against the local SQLite state database.",
        epilog=(
            "History and diagnostics (raw tables stay queryable):\n"
            "  digests(session_id, title, agent_name, last_active_at, parent_session_id, digest_at, mind, memo, now, text)\n"
            "    what each Session is about and where it stands: a Vibey Session's latest checkpoint memory\n"
            "    (mind, memo, now; text holds all three), else its first input and latest reply\n"
            "  sessions(session_id, title, agent_name, backend, model, status, workdir, created_at, last_active_at, parent_session_id)\n"
            "  transcript(session_id, at, role, kind, text, turn_id, message_id)   role: user, agent, harness\n"
            "  turns(session_id, turn_id, started_at, ended_at, outcome, input, reply)\n"
            "  cache_requests: Vibey cache classification, TTL writes and current-list valuation (Member access).\n"
            "  tool_calls: Vibey calls + legacy traces; identity and status (Member access).\n"
            "excerpt(text, 'term'[, width]) shows the text around a match; REGEXP takes a Python pattern.\n"
            "  vibe data query --sql \"select session_id, title, excerpt(text, 'tax') from digests where text like '%tax%' order by last_active_at desc\" --format text\n"
            "  vibe data query --sql \"select session_id, at, excerpt(text, 'watch list') from transcript where text like '%watch list%' order by at desc\" --format text\n"
            "  vibe data query --sql \"select started_at, input, reply from turns where session_id = 'ses...' order by started_at\" --format text\n"
            "Discover the schema before guessing names:\n"
            "  vibe data query --sql \"select group_concat(name, ', ') as tables from pragma_table_list where schema = 'main'\"\n"
            f"Only schema PRAGMAs run: {', '.join(sorted(SCHEMA_PRAGMAS))}. "
            "Tasks and Watches are rows of run_definitions."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe data query --help",
    )
    sql_group = data_query_parser.add_mutually_exclusive_group(required=True)
    sql_group.add_argument("--sql", help="SQL SELECT/WITH statement or schema PRAGMA to run.")
    sql_group.add_argument("--sql-file", help="Read SQL from a UTF-8 file, or '-' for stdin.")
    data_query_parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="json (default) prints the JSON envelope; text prints each row as a record with values verbatim.",
    )
    data_query_parser.add_argument(
        "--max-chars",
        type=_non_negative_int,
        default=DATA_QUERY_MAX_CHARS,
        metavar="N",
        help=f"Cut each text value at N characters (default {DATA_QUERY_MAX_CHARS}); 0 keeps values whole.",
    )
    _add_pagination_args(data_query_parser, help_command="vibe data query --help")
    _add_json_noop(data_query_parser)
    data_retention_parser = data_subparsers.add_parser(
        "retention",
        help="Show or run bounded retention for internal agent trace events",
        description="Status and manual control for the agent_events trace retention policy: tool_call trace rows older than the retention window are deleted; messages, non-trace events, and newer traces are never touched.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe data retention --help",
    )
    data_retention_parser.add_argument(
        "--run",
        action="store_true",
        help="Run one retention pass now (bypasses the daily cadence gate, still respects the lease).",
    )
    data_retention_parser.add_argument(
        "--days",
        type=int,
        default=None,
        help=f"Retention window override in days (default: the configured value, currently {_configured_trace_retention_days()}).",
    )
    data_retention_parser.add_argument(
        "--compact",
        action="store_true",
        help="Also physically compact the database (VACUUM); implies --run. Requires both the service and Web UI to be stopped and excludes startup until maintenance finishes. Never stops them automatically; omit --compact for online retention.",
    )
    _add_json_flag(data_retention_parser)

    show_path_parser = show_subparsers.add_parser(
        "path",
        help="Create or resolve this session's Show Page directory",
        description="Create or resolve the local workspace for one session Show Page.",
        epilog=_show_path_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show path --help",
        error_hint="Pass --session-id, or run from an Avibe Agent shell where AVIBE_SESSION_ID is injected.",
    )
    show_path_parser.add_argument("--session-id", help="Agent Session ID for the Show Page.")
    _add_json_noop(show_path_parser)

    show_status_parser = show_subparsers.add_parser(
        "status",
        help="Show this session's Show Page state",
        description="Inspect one Show Page without creating it.",
        epilog=_show_status_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show status --help",
        error_hint="Pass --session-id, or run from an Avibe Agent shell where AVIBE_SESSION_ID is injected.",
    )
    show_status_parser.add_argument("--session-id", help="Agent Session ID for the Show Page.")
    _add_brief_arg(show_status_parser, list_command="vibe show list")
    _add_json_noop(show_status_parser)

    show_update_parser = show_subparsers.add_parser(
        "update",
        help="Update visibility, set a custom public link, or rotate the share link",
        description=(
            "Switch a Show Page between private, public, and offline states, set a custom "
            "public link suffix, or rotate its public share link."
        ),
        epilog=_show_update_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show update --help",
        error_hint="Pass --visibility private|public|offline, --share-id SLUG, or --rotate-share.",
    )
    show_update_parser.add_argument("--session-id", help="Agent Session ID for the Show Page.")
    show_update_action = show_update_parser.add_mutually_exclusive_group(required=True)
    show_update_action.add_argument(
        "--visibility",
        choices=("private", "public", "offline"),
        help="Set the active Show Page visibility.",
    )
    show_update_action.add_argument(
        "--share-id",
        metavar="SLUG",
        help=(
            "Set a custom public link suffix (the /p/<SLUG>/ segment): 3-64 chars, "
            "letters/numbers/dash/underscore, must be unique. Allowed only while public; "
            "replaces the previous public URL."
        ),
    )
    show_update_action.add_argument(
        "--rotate-share",
        action="store_true",
        help="Revoke the current public URL and create a new one. Allowed only while public.",
    )
    _add_json_noop(show_update_parser)

    show_mark_parser = show_subparsers.add_parser(
        "mark",
        help="Record an assistant mark event for a Show Page",
        description="Add an assistant-authored mark event to the Show Page event stream and session transcript.",
        epilog=_show_mark_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show mark --help",
        error_hint="Pass target and --message or --message-file. Pass --session-id outside an Avibe Agent shell.",
    )
    show_mark_parser.add_argument("--session-id", help="Agent Session ID for the Show Page.")
    show_mark_parser.add_argument("--scope", default="default", help='Mark scope. Defaults to "default".')
    show_mark_parser.add_argument("target", help="Target mark id or selector.")
    mark_body_group = show_mark_parser.add_mutually_exclusive_group(required=True)
    mark_body_group.add_argument("--message", help="Assistant mark body text.")
    mark_body_group.add_argument(
        "--message-file",
        help="Read assistant mark body from a UTF-8 file, or '-' for stdin.",
    )
    show_mark_parser.add_argument("--anchor-selector", help="Optional DOM selector for the anchored element.")
    show_mark_parser.add_argument("--anchor-text", help="Optional selected or summarized anchor text.")
    _add_json_noop(show_mark_parser)

    show_reply_parser = show_subparsers.add_parser(
        "reply",
        help="Reply to a human Show Page annotation",
        description="Create or replace the assistant reply mark paired with one annotation event in this session.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show reply --help",
        error_hint="Pass the dispatched annotation event id and --message or --message-file.",
    )
    show_reply_parser.add_argument("show_event_id", help="Human annotation event id from the dispatched message.")
    show_reply_parser.add_argument("--session-id", help="Agent Session ID for the Show Page.")
    reply_message_group = show_reply_parser.add_mutually_exclusive_group(required=True)
    reply_message_group.add_argument("--message", help="Reply body text.")
    reply_message_group.add_argument("--message-file", help="Read reply text from a UTF-8 file, or '-' for stdin.")
    _add_json_noop(show_reply_parser)

    show_marks_parser = show_subparsers.add_parser(
        "marks",
        help="List active assistant marks",
        description="List non-resolved assistant reply and note marks for this Agent Session.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show marks --help",
    )
    show_marks_parser.add_argument("--session-id", help="Agent Session ID for the Show Page.")
    _add_pagination_args(show_marks_parser, help_command="vibe show marks --help")
    _add_json_noop(show_marks_parser)

    show_unmark_parser = show_subparsers.add_parser(
        "unmark",
        help="Resolve assistant marks",
        description="Resolve one or more active assistant marks by mark id or exact target.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show unmark --help",
    )
    show_unmark_parser.add_argument("identifiers", nargs="+", metavar="ID_OR_TARGET")
    show_unmark_parser.add_argument("--session-id", help="Agent Session ID for the Show Page.")
    _add_json_noop(show_unmark_parser)

    show_event_parser = show_subparsers.add_parser(
        "event",
        help="Record a generic Show Page event",
        description="Record a Show Page annotation, intent, page-update, runtime, or assistant mark event.",
        epilog=_show_event_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show event --help",
        error_hint="Pass either --event-json/--event-json-file or --type with JSON fields. Pass --session-id outside an Avibe Agent shell.",
    )
    show_event_parser.add_argument("--session-id", help="Agent Session ID for the Show Page.")
    show_event_parser.add_argument("--type", help="Show event type, for example human.annotation.created.")
    event_json_group = show_event_parser.add_mutually_exclusive_group(required=True)
    event_json_group.add_argument("--event-json", help="Inline JSON object, or @path to read JSON from a file.")
    event_json_group.add_argument("--event-json-file", help="Read event JSON from a UTF-8 file, or '-' for stdin.")
    show_event_parser.add_argument(
        "--dispatch",
        action="store_true",
        help="For human intent/annotation events, request an Agent turn after recording the event.",
    )
    _add_json_noop(show_event_parser)

    show_annotate_parser = show_subparsers.add_parser(
        "annotate",
        help="Control the Show Page annotation overlay",
        description="Enable, disable, or change the mode of the Show Page annotation overlay.",
        epilog=_show_annotate_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show annotate --help",
        error_hint="Pass --on, --off, or --mode smart|screenshot.",
    )
    show_annotate_parser.add_argument("--session-id", help="Agent Session ID for the Show Page.")
    annotate_toggle = show_annotate_parser.add_mutually_exclusive_group()
    annotate_toggle.add_argument("--on", dest="annotation_on", action="store_true", help="Enable annotation.")
    annotate_toggle.add_argument("--off", dest="annotation_off", action="store_true", help="Disable annotation.")
    show_annotate_parser.add_argument(
        "--mode",
        choices=("smart", "screenshot"),
        help="Set annotation mode; with --on, enable directly in this mode.",
    )
    _add_json_noop(show_annotate_parser)

    task_parser = subparsers.add_parser(
        "task",
        help="Manage scheduled tasks",
        description="Create, inspect, and control scheduled Agent messages for Avibe.",
        epilog=_task_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe task --help",
        error_hint="Run one of the task subcommands below. Use 'vibe task add --help' for task creation details.",
    )
    task_subparsers = task_parser.add_subparsers(
        dest="task_command",
        metavar="{add,update,list,show,pause,resume,run,remove}",
    )
    task_subparsers.required = True

    task_add_parser = task_subparsers.add_parser(
        "add",
        help="Create a scheduled task",
        epilog=_task_add_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe task add --help",
        error_hint="Pass --cron or --at, plus --message, --shell, or a command after '--'.",
    )
    task_add_parser.add_argument("--name", help="Display name")
    task_add_parser.add_argument("--session-id", metavar="ID", help="Run in this Session instead of the caller")
    task_add_parser.add_argument("--create-session", action="store_true", help="Run in one new reusable Session")
    task_add_parser.add_argument("--create-session-per-run", action="store_true", help="Create a new Session for each run")
    task_add_parser.add_argument("--same-scope", action="store_true", help="Place a created Session in the caller's scope")
    task_add_parser.add_argument("--scope-id", metavar="ID", help="Place a created Session in this scopes.id")
    task_add_parser.add_argument("--agent", metavar="NAME", help="Agent that runs the message")
    task_add_parser.add_argument("--cwd", metavar="DIR", help="Created Session's directory; also where a command runs")
    schedule_group = task_add_parser.add_mutually_exclusive_group(required=True)
    schedule_group.add_argument("--cron", metavar="EXPR", help="Recurring 5-field cron schedule")
    schedule_group.add_argument("--at", metavar="TIME", help="One-shot ISO 8601 time")
    # Not ``required=True`` any more: a command task carries no message at all, so the
    # "message or command" choice is enforced in ``cmd_task_add`` where both inputs are
    # visible (``missing_task_action``).
    prompt_group = task_add_parser.add_mutually_exclusive_group()
    prompt_group.add_argument("--message", metavar="TEXT", help="Message sent on each run")
    prompt_group.add_argument("--message-file", metavar="PATH", help="Read the message from a UTF-8 file")
    task_add_parser.add_argument("--timezone", metavar="TZ", help="IANA timezone for --cron and a naive --at")
    task_add_parser.add_argument("--shell", metavar="CMD", help="Command task: one shell command string")
    task_add_parser.add_argument(
        "--on-failure",
        choices=["none", "agent"],
        default=None,
        help="Override the default: only record the failure (none), or report every failure (agent)",
    )
    task_add_parser.add_argument(
        "--timeout",
        metavar="SEC",
        type=float,
        help="Command task per-run timeout; 0 = none. Default: 21600",
    )
    task_add_parser.add_argument(
        "command_argv",
        nargs=argparse.REMAINDER,
        help="Or the command task's command after '--'",
    )
    _add_json_noop(task_add_parser)

    task_update_parser = task_subparsers.add_parser(
        "update",
        help="Update a scheduled task",
        description="Update one scheduled task in place; unspecified fields keep their values.",
        epilog=_task_update_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe task update --help",
        error_hint="Pass the task ID plus at least one field to change. Unspecified fields keep their existing values.",
    )
    task_update_parser.add_argument("task_id", help="Task ID from 'vibe task list'")
    task_update_parser.add_argument("--name", help="Set the display name")
    task_update_parser.add_argument("--clear-name", action="store_true", help="Clear the display name")
    task_update_parser.add_argument("--session-id", metavar="ID", help="Run in this Session")
    task_update_parser.add_argument("--create-session", action="store_true", help="Run in one new reusable Session")
    task_update_parser.add_argument("--create-session-per-run", action="store_true", help="Create a new Session for each run")
    task_update_parser.add_argument("--same-scope", action="store_true", help="Place created Sessions in the caller's scope")
    task_update_parser.add_argument("--scope-id", metavar="ID", help="Place created Sessions in this scopes.id")
    task_update_parser.add_argument("--agent", metavar="NAME", help="Set the Agent")
    task_update_parser.add_argument("--clear-agent", action="store_true", help="Clear the Agent override")
    task_update_parser.add_argument("--cwd", metavar="DIR", help="Directory for created Sessions, or the command's")
    task_update_parser.add_argument(
        "--reset-delivery",
        action="store_true",
        help="Clear the delivery override; deliver to the Session",
    )
    task_update_parser.add_argument("--cron", metavar="EXPR", help="Switch to this recurring cron schedule")
    task_update_parser.add_argument("--at", metavar="TIME", help="Switch to this one-shot ISO 8601 time")
    task_update_parser.add_argument("--message", metavar="TEXT", help="Replace the message")
    task_update_parser.add_argument("--message-file", metavar="PATH", help="Read the message from a UTF-8 file")
    task_update_parser.add_argument("--timezone", metavar="TZ", help="Set the IANA timezone")
    task_update_parser.add_argument("--shell", metavar="CMD", help="Replace the command; or pass one after '--'")
    task_update_parser.add_argument(
        "--on-failure",
        choices=["none", "agent"],
        default=None,
        help=argparse.SUPPRESS,
    )
    task_update_parser.add_argument("--timeout", metavar="SEC", type=float, help="Command per-run timeout; 0 = none")
    # No positional landing slot here: the trailing ``-- <command ...>`` tail is lifted
    # out of argv before argparse runs, exactly as for 'vibe watch update'.
    task_update_parser.set_defaults(command_argv=None)
    _add_json_noop(task_update_parser)

    task_subparsers.add_parser(
        "list",
        help="List scheduled tasks",
        description=(
            f"List the caller Session's scheduled tasks, {DEFAULT_PAGE_LIMIT} per page. Use --session-id for another "
            "Session or --global for every Session. Successful one-shot tasks are hidden by default; "
            "use --include-finished to page through their history."
        ),
        epilog="Use the returned task IDs with 'vibe task show', 'vibe task update', 'vibe task run', 'vibe task pause', 'vibe task resume', or 'vibe task remove'.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe task list --help",
    )
    task_list_parser = task_subparsers.choices["list"]
    _add_session_scope_args(task_list_parser, items="scheduled tasks")
    task_list_parser.add_argument(
        "--include-finished",
        action="store_true",
        help="Include successful one-shot task history while keeping pagination",
    )
    task_list_parser.add_argument(
        "--q",
        dest="query",
        help="Search common task text fields",
    )
    _add_pagination_args(task_list_parser, help_command="vibe task list --help")
    _add_json_noop(task_list_parser)

    task_show_parser = task_subparsers.add_parser(
        "show",
        help="Show a scheduled task",
        description="Show one scheduled task by ID.",
        epilog="Find task IDs with: vibe task list",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe task show --help",
    )
    task_show_parser.add_argument("task_id", help="Task ID from 'vibe task list'")
    _add_brief_arg(task_show_parser, list_command="vibe task list")
    _add_json_noop(task_show_parser)

    task_pause_parser = task_subparsers.add_parser(
        "pause",
        help="Pause a scheduled task",
        description="Disable one scheduled task without deleting it.",
        epilog="Find task IDs with: vibe task list",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe task pause --help",
    )
    task_pause_parser.add_argument("task_id", help="Task ID from 'vibe task list'")
    _add_json_noop(task_pause_parser)

    task_resume_parser = task_subparsers.add_parser(
        "resume",
        help="Resume a scheduled task",
        description="Re-enable one paused scheduled task.",
        epilog="Find task IDs with: vibe task list",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe task resume --help",
    )
    task_resume_parser.add_argument("task_id", help="Task ID from 'vibe task list'")
    _add_json_noop(task_resume_parser)

    task_run_parser = task_subparsers.add_parser(
        "run",
        help="Run a scheduled task immediately",
        description="Queue one immediate execution of an existing scheduled task.",
        epilog="Find task IDs with: vibe task list",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe task run --help",
    )
    task_run_parser.add_argument("task_id", help="Task ID from 'vibe task list'")
    _add_json_noop(task_run_parser)

    task_rm_parser = task_subparsers.add_parser(
        "remove",
        help="Remove a scheduled task",
        description="Remove one scheduled task from active management while preserving existing run history.",
        epilog="Find task IDs with: vibe task list",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe task remove --help",
    )
    task_rm_parser.add_argument("task_id", help="Task ID from 'vibe task list'")
    _add_json_noop(task_rm_parser)

    watch_parser = subparsers.add_parser(
        "watch",
        help="Manage background watches",
        description="Create, inspect, and control managed background watchers for Avibe.",
        epilog=_watch_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe watch --help",
        error_hint="Run one of the watch subcommands below. Use 'vibe watch add --help' for watch creation details.",
    )
    watch_subparsers = watch_parser.add_subparsers(
        dest="watch_command",
        metavar="{add,update,list,show,pause,resume,remove}",
    )
    watch_subparsers.required = True

    watch_add_parser = watch_subparsers.add_parser(
        "add",
        help="Create a managed background watch",
        description=(
            "Run a waiter in the background; on an event or a failure, start a follow-up Agent Run "
            "in the caller Session."
        ),
        epilog=_watch_add_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe watch add --help",
        error_hint="Pass the waiter as --shell '<command>' or as a command after '--'.",
    )
    watch_add_parser.add_argument("--name", help="Display name")
    watch_add_parser.add_argument("--session-id", metavar="ID", help="Follow up in this Session instead of the caller")
    watch_add_parser.add_argument("--create-session", action="store_true", help="Follow up in one new reusable Session")
    watch_add_parser.add_argument("--create-session-per-run", action="store_true", help="Create a new Session for each follow-up")
    watch_add_parser.add_argument("--same-scope", action="store_true", help="Place a created Session in the caller's scope")
    watch_add_parser.add_argument("--scope-id", metavar="ID", help="Place a created Session in this scopes.id")
    watch_add_parser.add_argument("--agent", metavar="NAME", help="Agent for the follow-up Run")
    watch_message_group = watch_add_parser.add_mutually_exclusive_group()
    watch_message_group.add_argument("--message", metavar="TEXT", help="Follow-up instructions; waiter stdout is appended")
    watch_message_group.add_argument("--message-file", metavar="PATH", help="Read the message from a UTF-8 file")
    watch_add_parser.add_argument("--cwd", metavar="DIR", help="Waiter working directory")
    watch_add_parser.add_argument(
        "--timeout",
        metavar="SEC",
        type=float,
        default=21600,
        help="Per-cycle timeout; 0 = none. Default: 21600",
    )
    watch_add_parser.add_argument("--forever", action="store_true", help="Re-arm after each event instead of stopping")
    watch_add_parser.add_argument(
        "--lifetime-timeout",
        metavar="SEC",
        type=float,
        default=0,
        help="Total lifetime; 0 = none (default)",
    )
    watch_add_parser.add_argument(
        "--retry-exit-code",
        metavar="N",
        dest="retry_exit_code",
        action="append",
        type=int,
        default=None,
        help=f"Still-waiting exit code; repeatable. Default: {DEFAULT_RETRY_EXIT_CODE}",
    )
    watch_add_parser.add_argument(
        "--retry-delay",
        metavar="SEC",
        type=float,
        default=30,
        help="Seconds before a still-waiting rerun. Default: 30",
    )
    watch_add_parser.add_argument("--shell", metavar="CMD", help="Waiter as one shell command string")
    watch_add_parser.add_argument(
        "waiter_command",
        nargs=argparse.REMAINDER,
        help="Or the waiter command after '--'",
    )
    _add_json_noop(watch_add_parser)

    watch_update_parser = watch_subparsers.add_parser(
        "update",
        help="Update one background watch",
        description="Update a watch's target, message, waiter, or timing. Unspecified fields keep their values.",
        epilog="Exit codes and modes: vibe watch add --help",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe watch update --help",
        error_hint="Pass at least one field to update, such as --name, --shell, --timeout, --session-id, or --scope-id.",
    )
    watch_update_parser.add_argument("watch_id", help="Watch ID from 'vibe watch list'")
    watch_update_parser.add_argument("--name", help="Set the display name")
    watch_update_parser.add_argument("--clear-name", action="store_true", help="Clear the display name")
    watch_update_parser.add_argument("--session-id", metavar="ID", help="Follow up in this Session")
    watch_update_parser.add_argument("--create-session", action="store_true", help="Follow up in one new reusable Session")
    watch_update_parser.add_argument("--create-session-per-run", action="store_true", help="Create a new Session for each follow-up")
    watch_update_parser.add_argument("--same-scope", action="store_true", help="Place created Sessions in the caller's scope")
    watch_update_parser.add_argument("--scope-id", metavar="ID", help="Place created Sessions in this scopes.id")
    watch_update_parser.add_argument("--agent", metavar="NAME", help="Set the follow-up Agent")
    watch_update_parser.add_argument("--clear-agent", action="store_true", help="Clear the Agent override")
    watch_update_parser.add_argument(
        "--reset-delivery",
        action="store_true",
        help="Clear the delivery override; deliver to the Session",
    )
    watch_update_message_group = watch_update_parser.add_mutually_exclusive_group()
    watch_update_message_group.add_argument("--message", metavar="TEXT", help="Replace the follow-up instructions")
    watch_update_message_group.add_argument("--message-file", metavar="PATH", help="Read the message from a UTF-8 file")
    watch_update_parser.add_argument("--cwd", metavar="DIR", help="Set the waiter working directory")
    watch_update_parser.add_argument("--clear-cwd", action="store_true", help="Clear the waiter working directory")
    watch_update_parser.add_argument("--timeout", metavar="SEC", type=float, help="Per-cycle timeout; 0 = none")
    watch_update_mode_group = watch_update_parser.add_mutually_exclusive_group()
    watch_update_mode_group.add_argument("--forever", action="store_true", help="Re-arm after each event")
    watch_update_mode_group.add_argument("--once", action="store_true", help="Stop after the first event")
    watch_update_parser.add_argument(
        "--lifetime-timeout",
        metavar="SEC",
        type=float,
        help="Total lifetime; 0 = none",
    )
    watch_update_parser.add_argument(
        "--retry-exit-code",
        metavar="N",
        dest="retry_exit_code",
        action="append",
        type=int,
        default=None,
        help="Replace the still-waiting exit codes; repeatable",
    )
    watch_update_parser.add_argument("--retry-delay", metavar="SEC", type=float, help="Seconds before a still-waiting rerun")
    watch_update_parser.add_argument("--shell", metavar="CMD", help="Replace the waiter; or pass a command after '--'")
    watch_update_parser.set_defaults(waiter_command=None)
    _add_json_noop(watch_update_parser)

    watch_list_parser = watch_subparsers.add_parser(
        "list",
        help="List background watches",
        description=(
            f"List the caller Session's background watches, {DEFAULT_PAGE_LIMIT} per page. Use --session-id for another "
            "Session or --global for every Session. Successful one-shot watches are hidden "
            "by default; use --include-finished to page through their history."
        ),
        epilog="Use the returned watch IDs with 'vibe watch show', 'vibe watch update', 'vibe watch pause', 'vibe watch resume', or 'vibe watch remove'.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe watch list --help",
    )
    _add_session_scope_args(watch_list_parser, items="background watches")
    watch_list_parser.add_argument(
        "--include-finished",
        action="store_true",
        help="Include successful one-shot watch history while keeping pagination",
    )
    watch_list_parser.add_argument(
        "--q",
        dest="query",
        help="Search common watch text fields",
    )
    _add_pagination_args(watch_list_parser, help_command="vibe watch list --help")
    _add_json_noop(watch_list_parser)

    watch_show_parser = watch_subparsers.add_parser(
        "show",
        help="Show one background watch",
        description="Show one managed background watch by ID.",
        epilog="Find watch IDs with: vibe watch list",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe watch show --help",
    )
    watch_show_parser.add_argument("watch_id", help="Watch ID from 'vibe watch list'")
    _add_brief_arg(watch_show_parser, list_command="vibe watch list")
    _add_json_noop(watch_show_parser)

    watch_pause_parser = watch_subparsers.add_parser(
        "pause",
        help="Pause one background watch",
        description="Disable one managed background watch without deleting it.",
        epilog="Find watch IDs with: vibe watch list",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe watch pause --help",
    )
    watch_pause_parser.add_argument("watch_id", help="Watch ID from 'vibe watch list'")
    _add_json_noop(watch_pause_parser)

    watch_resume_parser = watch_subparsers.add_parser(
        "resume",
        help="Resume one background watch",
        description="Re-enable one paused managed background watch.",
        epilog="Find watch IDs with: vibe watch list",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe watch resume --help",
    )
    watch_resume_parser.add_argument("watch_id", help="Watch ID from 'vibe watch list'")
    _add_json_noop(watch_resume_parser)

    watch_remove_parser = watch_subparsers.add_parser(
        "remove",
        help="Remove one background watch",
        description="Remove one managed background watch from active management while preserving existing run history.",
        epilog="Find watch IDs with: vibe watch list",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe watch remove --help",
    )
    watch_remove_parser.add_argument("watch_id", help="Watch ID from 'vibe watch list'")
    _add_json_noop(watch_remove_parser)
    _hide_subcommands(subparsers, "desktop")
    subparsers.metavar = "COMMAND"
    return parser


def _dispatch_restart_supervisor(argv: list[str]) -> int:
    """Hand a spawned restart job's own argv straight to its own parser.

    `__restart-supervisor` is not a command a person types; `schedule_restart`
    builds this argv and `vibe/restart_supervisor.py` parses it back. Declaring
    those flags on the top-level parser as well made two owners for one command,
    with a hand-copied translation between them -- and the top-level one runs
    first, so a flag added only to the supervisor's parser was not merely
    unavailable, it was rejected. That is how the rollback flags shipped dead:
    every unit test called `restart_supervisor.main([...])` directly, and the one
    path that goes through this file was the one path nothing exercised.

    Passing the tail through leaves a single parser for the command, so the two
    can no longer disagree.
    """

    from vibe.restart_supervisor import main as restart_supervisor_main

    return restart_supervisor_main(argv)


def _dispatch_login_start(argv: list[str]) -> int:
    """Run the login entry the `vibe autostart on` LaunchAgent starts at each desktop login.

    Not a command a person types. Its name is written into users' LaunchAgents,
    so it stays accepted for as long as one of those files can exist.
    """

    from vibe import login_autostart

    def start() -> int:
        # Like bare `vibe`, a start launchd asked for is never refused, only
        # told which newer install it is behind.
        _generation_downgrade_blocks(None)
        return cmd_start(open_browser=False)

    return login_autostart.run_login_entry(start=start)


def cmd_autostart(args) -> int:
    """Turn launch at login on or off for a macOS CLI install, or report it."""

    from vibe import login_autostart

    action = args.autostart_command
    run = {"on": login_autostart.enable, "off": login_autostart.disable, "status": login_autostart.status}[action]
    try:
        state = run()
    except (login_autostart.AutostartError, OSError) as exc:
        explained = isinstance(exc, login_autostart.AutostartError)
        message = str(exc) if explained else f"Launch at login could not be changed: {exc}"
        if args.json:
            _print_task_error(TaskCliError(message, code=exc.code if explained else "autostart_failed"))
        else:
            print(message, file=sys.stderr)
        return 1
    if args.json:
        _print_cli_payload(f"autostart_{action}", **state)
    else:
        print("\n".join(login_autostart.render(action, state)))
    return 0


def _dispatch_deferred_upgrade_activation(argv: list[str]) -> int:
    """Activate a Windows CLI upgrade after the parent launcher exits."""
    from vibe import runtime
    from vibe.restart_supervisor import schedule_restart
    from vibe.upgrade import (
        AtomicActivation,
        DEFERRED_ACTIVATION_TIMEOUT_SECONDS,
        activate_upgrade_candidate,
        activation_block_reason,
        atomic_upgrade_lock,
        discard_atomic_uv_install_generation,
        resume_deferred_install_locked,
    )

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--parent-started-at", type=float)
    parser.add_argument("--launcher", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--source-generation")
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--prepare-show-runtime", action="store_true")
    args = parser.parse_args(argv)

    deadline = time.monotonic() + DEFERRED_ACTIVATION_TIMEOUT_SECONDS
    while runtime.pid_alive(args.parent_pid):
        if args.parent_started_at is not None:
            observed = runtime.process_create_time(args.parent_pid)
            if observed is not None and observed != args.parent_started_at:
                break
        if time.monotonic() >= deadline:
            print("deferred upgrade activation timed out waiting for the parent launcher", file=sys.stderr)
            return 1
        time.sleep(0.1)

    source_generation = Path(args.source_generation) if args.source_generation else None
    activation = AtomicActivation(
        launcher=Path(args.launcher),
        candidate_launcher=Path(args.candidate),
        source_generation=source_generation,
    )
    activated = False
    activation_outcome = None
    activation_postcommit_error = None
    prepare_show_runtime = False
    try:
        with atomic_upgrade_lock():
            reason = activation_block_reason(activation)
            if reason == "restart_pending":
                discard_atomic_uv_install_generation(activation.candidate_launcher)
                print("deferred upgrade activation found another restart in progress", file=sys.stderr)
                return 1
            if reason == "superseded":
                discard_atomic_uv_install_generation(activation.candidate_launcher)
                print("deferred upgrade activation was superseded by another activation", file=sys.stderr)
                return 1
            resume_deferred_install_locked(activation.candidate_launcher)
            try:
                activation_outcome = activate_upgrade_candidate(activation)
                activated = True
            except Exception as exc:
                activated = activation.committed
                if not activated:
                    raise
                activation_postcommit_error = str(exc)
                logger.warning("Deferred activation completed with a post-commit error", exc_info=True)
            if args.restart:
                schedule_restart(
                    delay_seconds=0.0,
                    vibe_path=args.launcher,
                    trigger="upgrade",
                    prepare_show_runtime=args.prepare_show_runtime,
                    python_executable=sys.executable,
                )
            elif args.prepare_show_runtime:
                prepare_show_runtime = True
    except Exception as exc:
        activated = activated or activation.committed
        if not activated:
            discard_atomic_uv_install_generation(activation.candidate_launcher)
            print(f"deferred upgrade activation failed: {exc}", file=sys.stderr)
        else:
            print(f"deferred upgrade restart scheduling failed: {exc}", file=sys.stderr)
        return 1

    if prepare_show_runtime:
        try:
            _prepare_show_runtime_after_install(args.launcher)
        except Exception as exc:
            _emit_upgrade_advisory(
                f"deferred upgrade Show Runtime preparation failed: {exc}",
                stream=sys.stderr,
            )
            return 1

    if activation_postcommit_error:
        _emit_upgrade_advisory(
            f"Deferred activation completed, but post-activation cleanup reported: "
            f"{activation_postcommit_error}",
            stream=sys.stderr,
        )
    if activation_outcome is not None:
        _emit_activation_notice(activation_outcome)
    return 0


class _InstallerRetentionFormatter(RedactingFormatter):
    """Show an optional collection failure without an installation traceback."""

    def format(self, record: logging.LogRecord) -> str:
        # Leave the original exception intact for service/file log handlers.
        diagnostic = logging.makeLogRecord(record.__dict__)
        if diagnostic.exc_info:
            diagnostic.msg = f"{record.getMessage()}: {diagnostic.exc_info[1]}"
            diagnostic.args = ()
        diagnostic.exc_info = None
        diagnostic.exc_text = None
        return super().format(diagnostic)


def _dispatch_installer_activation(argv: list[str]) -> int:
    """Activate a staged one-command install through the shared Python owner."""
    from vibe.upgrade import (
        AtomicActivation,
        _launcher_generation,
        activate_installer_candidate,
        atomic_uv_install_root,
        discard_atomic_uv_install_generation,
    )

    if argv == ["--protocol-version"]:
        print("2")
        return 0
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--snapshot", action="store_true")
    parser.add_argument("--launcher", required=True)
    parser.add_argument("--candidate")
    parser.add_argument("--source-generation")
    args = parser.parse_args(argv)
    if args.snapshot:
        generation = _launcher_generation(Path(args.launcher), atomic_uv_install_root())
        if generation is not None:
            print(generation)
        return 0
    if not args.candidate:
        parser.error("--candidate is required unless --snapshot is used")
    activation = AtomicActivation(
        launcher=Path(args.launcher),
        candidate_launcher=Path(args.candidate),
        source_generation=Path(args.source_generation) if args.source_generation else None,
    )
    # Bootstrap activation does not start the service logging infrastructure.
    # Keep best-effort retention decisions visible even when activation succeeds.
    from vibe.install_generations import logger as retention_logger

    configure_library_logging()
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_InstallerRetentionFormatter())
    previous_level = retention_logger.level
    retention_logger.addHandler(handler)
    retention_logger.setLevel(logging.INFO)
    activation_committed = False
    try:
        activation_outcome = activate_installer_candidate(activation)
        activation_committed = True
        _emit_activation_notice(activation_outcome)
    except Exception as exc:
        activation_committed = activation_committed or activation.committed
        if not activation_committed:
            discard_atomic_uv_install_generation(activation.candidate_launcher)
            _emit_upgrade_advisory(f"installer activation failed: {exc}", stream=sys.stderr)
            return 1
        else:
            _emit_upgrade_advisory(
                f"installer activation completed, but post-activation reporting failed: {exc}",
                stream=sys.stderr,
            )
        return 0
    finally:
        retention_logger.removeHandler(handler)
        retention_logger.setLevel(previous_level)
        handler.close()
    return 0


def _device_leaf_paths():
    from vibe.cli_device_channel import leaf_paths

    return leaf_paths(VibeArgumentParser)


#: The role floor each public command namespace runs under, keyed by the parser
#: leaf path the user actually typed (aliases are their own keys). It is a
#: NAMESPACE floor, not a second policy engine: the resource answer — which
#: Project, Agent, page or secret — stays with the existing policy functions the
#: services call. ``None`` means the leaf deliberately carries no instance-role
#: contract, and every one of those is classified in the audit rather than left
#: out. A leaf missing from this table is admitted as Owner, so a command added
#: later fails closed until it is classified; ``test_cli_command_admission``
#: walks the parser so that classification cannot be forgotten silently.
_CLI_COMMAND_FLOORS: dict[tuple[str, ...], Optional[str]] = {
    # Public facts, unchanged: a version and an update check answer the same
    # thing to anyone, and status is not gated merely because doctor is.
    ("version",): None,
    ("check-update",): None,
    ("status",): None,
    ("desktop", "endpoint"): "member",
    ("desktop", "remove-backends"): "member",
    ("desktop", "notifications"): "member",
    # Computer Use is admitted as a local member operation, then narrowed by
    # the Controller to the caller's active Session and Turn.
    ("computer", "observe", "apps"): "member",
    ("computer", "observe", "windows"): "member",
    ("computer", "observe", "window"): "member",
    ("computer", "run"): "member",
    ("computer", "js"): "member",
    ("computer", "js-reset"): "member",
    ("computer", "zoom"): "member",
    ("computer", "activate"): "member",
    ("computer", "click"): "member",
    ("computer", "type"): "member",
    ("computer", "key"): "member",
    ("computer", "hotkey"): "member",
    ("computer", "scroll"): "member",
    ("computer", "drag"): "member",
    ("computer", "set-value"): "member",
    ("computer", "clipboard", "read"): "member",
    ("computer", "clipboard", "write"): "member",
    ("computer", "launch"): "member",
    ("computer", "force-quit"): "member",
    # Host scope, not instance scope: these act on this machine's screen and on
    # authored files, and have no role contract to repair here.
    ("screenshot",): None,
    ("debug", "prompt", "export"): None,
    ("debug", "request", "preview"): "owner",
    # Runtime, configuration and retention are operational management.
    (): "member",
    ("start",): "member",
    ("stop",): "member",
    ("restart",): "member",
    ("doctor",): "member",
    ("upgrade",): "member",
    ("runtime", "status"): "member",
    ("runtime", "prepare"): "member",
    ("runtime", "clean"): "member",
    # Remote access: operating the tunnel is management, but pairing writes this
    # machine's identity, so setup admits at the management floor and the command
    # itself keeps the Owner check in front of any pairing effect.
    ("remote",): "member",
    ("remote", "status"): "member",
    ("remote", "start"): "member",
    ("remote", "stop"): "member",
    ("remote", "pair"): "owner",
    ("remote", "rebind"): "owner",
    ("remote", "reset"): "owner",
    ("remote", "direct", "on"): "owner",
    ("remote", "direct", "off"): "owner",
    ("remote", "direct", "status"): "member",
    ("remote", "direct", "relay", "public-trial"): "owner",
    ("remote", "direct", "install"): "owner",
    # Launch at login writes a login item on this machine, outside the instance.
    ("autostart", "on"): "owner",
    ("autostart", "off"): "owner",
    ("autostart", "status"): "owner",
    # Projects mirror the Web surface: catalog reads are Viewer work, while
    # creating and editing the instance's Projects are Member work.
    ("project", "list"): "viewer",
    ("project", "show"): "viewer",
    ("project", "create"): "member",
    ("project", "update"): "member",
    # Agents: discovery, selection and running are use; the definition lifecycle
    # is management, admitted before any builtin synchronization or import.
    ("agent", "list"): "member",
    ("agent", "show"): "member",
    ("agent", "models"): "member",
    ("agent", "run"): "member",
    ("agent", "create"): "member",
    ("agent", "update"): "member",
    ("agent", "enable"): "member",
    ("agent", "disable"): "member",
    ("agent", "remove"): "member",
    ("agent", "import"): "member",
    ("agent", "default"): "member",
    # Bots are the instance Owner's (docs/plans/bots.md D1); ``agent run --bot`` asks the same in the Bot service.
    ("bot", "list"): "owner",
    ("bot", "show"): "owner",
    ("bot", "create"): "owner",
    ("bot", "set"): "owner",
    ("bot", "update"): "owner",
    ("bot", "remove"): "owner",
    # Harness: one instance-wide Member floor for reads and ordinary control.
    ("runs", "list"): "member",
    ("runs", "show"): "member",
    ("runs", "cancel"): "member",
    ("who",): "viewer",
    ("who", "set"): "member",
    ("harness", "status"): "member",
    ("task", "add"): "member",
    ("task", "update"): "member",
    ("task", "list"): "member",
    ("task", "show"): "member",
    ("task", "pause"): "member",
    ("task", "resume"): "member",
    ("task", "run"): "member",
    ("task", "remove"): "member",
    ("watch", "add"): "member",
    ("watch", "update"): "member",
    ("watch", "list"): "member",
    ("watch", "show"): "member",
    ("watch", "pause"): "member",
    ("watch", "resume"): "member",
    ("watch", "remove"): "member",
    # Sessions and their queue, mirroring the HTTP surface: reading is Viewer
    # work, editing and the queue are Editor work, and both sides are narrowed
    # further by the effective Project role of each session the command touches.
    ("session", "list"): "viewer",
    ("session", "get"): "viewer",
    ("session", "models"): "member",
    ("session", "update"): "member",
    ("session", "send-now"): "member",
    ("session", "queue", "list"): "member",
    ("session", "queue", "remove"): "member",
    # Vault: the namespace is Editor work, as it is over HTTP. Metadata and
    # deletion stay Member work, but that answer belongs to the secret's own
    # policy (``_require_secret_resource_management``), which now sees the
    # caller — the same split the browser goes through. Key material is this
    # machine's identity and is the one Owner floor here.
    ("vault", "list"): "member",
    ("vault", "find"): "member",
    ("vault", "tags"): "member",
    ("vault", "run"): "member",
    ("vault", "fetch"): "member",
    ("vault", "access"): "member",
    ("vault", "sign"): "member",
    ("vault", "await"): "member",
    ("vault", "withdraw"): "member",
    ("vault", "release"): "member",
    ("vault", "request"): "member",
    ("vault", "inject"): "member",
    ("vault", "export"): "member",
    ("vault", "generate"): "member",
    ("vault", "edit"): "member",
    ("vault", "remove"): "member",
    ("vault", "key", "export"): "owner",
    ("vault", "key", "import"): "owner",
    # Lets this machine's avault read its key; the Web action is instance-level too.
    ("vault", "key", "authorize"): "owner",
    # Show: reading a page is Viewer work and writing to one is Editor work; the
    # page's own ACL still decides which page, on both sides.
    ("show", "list"): "viewer",
    ("show", "path"): "viewer",
    ("show", "status"): "viewer",
    ("show", "marks"): "viewer",
    ("show", "update"): "member",
    ("show", "mark"): "member",
    ("show", "unmark"): "member",
    ("show", "reply"): "member",
    ("show", "event"): "member",
    ("show", "annotate"): "member",
    # Skills are a Member capability; these two already carry their own scope
    # contract and keep it.
    ("skill", "list"): "member",
    ("skill", "load"): "member",
    ("data", "query"): "member",
    ("data", "cache"): "member",
    ("data", "skill-usage"): "member",
    # Kept model requests hold whole prompts, tool definitions and output of every Session, as raw bytes: Owner
    # only, listing included.
    ("model-requests", "list"): "owner",
    ("model-requests", "show"): "owner",
    ("model-requests", "export"): "owner",
    ("data", "retention"): "member",
    # ``vibe mcp`` admits itself from raw argv (vibe/mcp_cli.py): discovery and
    # calls at Editor like Skills, management Owner-only. This floor is reached
    # only if argparse ever dispatches it. ``mcp-add`` / ``mcp-discover`` are
    # listed in ``vibe --help`` with add_help=False and also dispatched from argv.
    ("mcp",): "owner",
    ("mcp-add",): "owner",
    ("mcp-discover",): "owner",
    ("device",): "owner",
}
# `vibe device` keeps the floors of the commands it replaces (#4510): Editor, as `vibe schedule` had; none
# for Health, as `vibe mobile` had (the Health gate in vibe/cli_device_channel.py decides there); and none for
# `request`, which follows either kind: the service admits a request by its own kind (Editor for alarms and
# reminders, the Health gate for Health), as `vibe mobile requests` had no floor.
_CLI_COMMAND_FLOORS.update(
    {path: None if path[1:2] in (("health",), ("request",)) else "member" for path in _device_leaf_paths()}
)

#: Argv-level entry points the supervisor, the installer and the launch-at-login
#: LaunchAgent use. They are not parser leaves, and they are Owner work: an
#: invocation that declares a remote caller must not reach them as an alternate
#: entry.
_INTERNAL_ACTIVATION_COMMANDS = ("__restart-supervisor", "__activate-upgrade", "__activate-install", "__login-start")


def _cli_invocation_authority(env: Optional[Mapping[str, str]] = None):
    """Resolve, once, the authority this CLI invocation runs under.

    A genuinely local invocation resolves to ``None``, which keeps standalone
    Owner administration. A remote Agent invocation runs as the remote user whose
    snapshot Avibe injected — but only while that snapshot still describes this
    installation. The environment is carried across process boundaries and
    outlives the pairing it was minted under, so the claims alone are not
    provenance: they are validated the same way every other deferred consumer
    validates a stored snapshot, against the configured instance and its durable
    ready binding.

    A declared-remote invocation whose provenance is missing, malformed or no
    longer valid here stays an anonymous remote context and fails closed. It does
    not become local just because the claims it should have carried are absent or
    stale — that would turn a rejected remote caller into the machine's owner.
    """

    snapshot = caller_resource_user_context_from_env(env)
    if snapshot is None:
        return None

    from storage.resource_access_service import (
        RESOURCE_USER_CONTEXT_METADATA_KEY,
        resource_user_context_from_metadata,
    )
    from vibe.authorization import AuthorizationContext

    context = resource_user_context_from_metadata({RESOURCE_USER_CONTEXT_METADATA_KEY: snapshot})
    return AuthorizationContext(is_remote=True) if context is None else context


def _dispatch_path(parser: argparse.ArgumentParser, args) -> tuple[tuple[str, ...], bool]:
    """Return the parser leaf the user reached, and whether it needs a subcommand."""

    path: list[str] = []
    current = parser
    while True:
        action = next(
            (item for item in current._actions if isinstance(item, argparse._SubParsersAction)),
            None,
        )
        if action is None:
            return tuple(path), False
        chosen = getattr(args, action.dest, None)
        if not chosen or chosen not in action.choices:
            return tuple(path), True
        path.append(chosen)
        current = action.choices[chosen]


def _require_command_admission(parser: argparse.ArgumentParser, args) -> None:
    """Admit the invocation to this command's namespace before it can act."""

    path, subcommand_missing = _dispatch_path(parser, args)
    if path not in _CLI_COMMAND_FLOORS and subcommand_missing:
        # Not a command at all: argparse is about to print usage and exit, and no
        # product effect can run in between.
        return
    try:
        _require_command_path_admission(path)
    except TaskCliError as exc:
        _print_task_error(exc)
        sys.exit(1)


def _require_command_path_admission(path: tuple[str, ...]) -> None:
    """One admission decision for direct commands and service-owned requests."""
    from vibe.authorization import InstanceAuthorizationError, require_instance_role

    floor = _CLI_COMMAND_FLOORS.get(path, "owner")
    if floor is None:
        return
    try:
        require_instance_role(None, floor)
    except InstanceAuthorizationError as exc:
        command = " ".join(("vibe", *path)).strip()
        raise TaskCliError(
            str(exc), code=exc.code,
            details={"command": command, "minimum_role": exc.minimum_role},
        ) from exc


def _require_internal_activation_admission(command: str) -> None:
    from vibe.authorization import InstanceAuthorizationError, require_instance_role

    try:
        require_instance_role(None, "owner")
    except InstanceAuthorizationError as exc:
        print(f"{command}: {exc}", file=sys.stderr)
        sys.exit(1)


#: Each named mutation's existing semantics, run by the warm service for one
#: invocation. A result is the payload, or a coroutine function to await when the
#: command must still wait on other work; failures raise the command's error.
_SERVICE_COMMANDS: dict[str, Callable[[Any, _ServiceInvocation], Any]] = {
    "task.add": _task_add,
    "task.update": _task_update,
    "task.pause": lambda args, invocation: _task_set_enabled(args.task_id, False, invocation),
    "task.resume": lambda args, invocation: _task_set_enabled(args.task_id, True, invocation),
    "task.remove": lambda args, invocation: _task_remove(args.task_id, invocation),
    "task.run": lambda args, invocation: _task_run(args.task_id, invocation),
    "watch.add": _watch_add,
    "watch.update": _watch_update,
    "watch.pause": lambda args, invocation: _watch_set_enabled(args.watch_id, False, invocation),
    "watch.resume": lambda args, invocation: _watch_set_enabled(args.watch_id, True, invocation),
    "watch.remove": lambda args, invocation: _watch_remove(args.watch_id, invocation),
    "session.update": _session_update,
    "session.send-now": _session_send_now,
    "session.queue.remove": _session_queue_remove,
    "runs.cancel": _runs_cancel,
}


def main():
    """Parse static public arguments before loading the executing command's authority.

    Raw MCP and internal activations retain admission-before-parsing: their own
    parsers and identity/error precedence are existing contracts. Every executing
    command enters invocation_authority, including None for a local invocation,
    so nested local calls never inherit an outer remote authority.
    """

    argv = sys.argv[1:]
    if argv[:1] == ["__desktop-claim-pipe"]:
        # An internal child protocol, never an argparse/Harness command. Do not
        # echo extra argv or mask an inherited represented invocation as local.
        if len(argv) != 1:
            sys.exit(1)
        try:
            from vibe.authorization import current_invocation_authority

            if current_invocation_authority() is not None or _cli_invocation_authority() is not None:
                sys.exit(1)
            from vibe.desktop_claim_pipe import run_private_stdio

            status = run_private_stdio()
        except Exception:
            status = 1  # even missing handles or an authority-resolution error has no diagnostic body
        sys.exit(status)
    if argv[:2] == ["device", "health"]:
        from vibe.cli_device_channel import dispatch_health_cli

        sys.exit(dispatch_health_cli(argv))
    cache_running_vibe_path()
    # `vibe device`: the phone-device words (list, alarm, reminder, health, request) parse below; bare and --help
    # print their help; `vibe device voicebox ...` is the optional voice hardware (#4221), dispatched from raw argv.
    voice_device = False
    if argv[:1] == ["device"]:
        from vibe.cli_device_channel import print_device_help, route

        where = route(argv)
        if where == "help":
            print_device_help()
            sys.exit(0)
        voice_device = where == "voice"
    if not (argv and (argv[0] in (*_INTERNAL_ACTIVATION_COMMANDS, "mcp", "mcp-add", "mcp-discover") or voice_device)):
        parser = build_parser()
        args = parser.parse_args()
        if args.command == "version":
            sys.exit(cmd_version(args))
        if args.command == "show" and args.show_command is None:
            sys.exit(cmd_show(args))
        from core.control_requests import OPERATIONS

        if _dispatch_path(parser, args)[0] in OPERATIONS.values():
            # The service resolves and checks a named mutation's authority. Doing
            # it here would open SQLite in every otherwise thin CLI process.
            _dispatch_parsed_command(parser, args)
        if args.command == "vault" and args.vault_command in {"fetch", "generate"}:
            sys.exit(cmd_vault_generate(args) if args.vault_command == "generate" else cmd_vault_fetch(args))

    from vibe.authorization import invocation_authority

    with invocation_authority(_cli_invocation_authority()):
        if voice_device:
            from vibe.cli_device import main as device_main

            try:
                _require_command_path_admission(("device",))
            except TaskCliError as exc:
                _print_task_error(exc)
                sys.exit(1)
            sys.exit(device_main(argv[2:]))
        if argv and argv[0] in _INTERNAL_ACTIVATION_COMMANDS:
            _require_internal_activation_admission(argv[0])
        if argv and argv[0] == "__restart-supervisor":
            sys.exit(_dispatch_restart_supervisor(argv[1:]))
        if argv and argv[0] == "__activate-upgrade":
            sys.exit(_dispatch_deferred_upgrade_activation(argv[1:]))
        if argv and argv[0] == "__activate-install":
            sys.exit(_dispatch_installer_activation(argv[1:]))
        if argv and argv[0] == "__login-start":
            sys.exit(_dispatch_login_start(argv[1:]))
        if argv and argv[0] == "mcp":
            from vibe import mcp_cli

            sys.exit(mcp_cli.main(argv[1:]))
        if argv and argv[0] == "mcp-add":
            from vibe import mcp_cli

            sys.exit(mcp_cli.add_main(argv[1:]))
        if argv and argv[0] == "mcp-discover":
            from vibe import mcp_cli

            sys.exit(mcp_cli.discover_main(argv[1:]))
        _require_command_admission(parser, args)
        try:
            _dispatch_parsed_command(parser, args)
        except Exception as exc:
            migrations = sys.modules.get("storage.migrations")
            if migrations is not None and isinstance(exc, migrations.ServiceUpdatePending):
                _print_task_error(exc)
                sys.exit(1)
            raise


def _dispatch_parsed_command(parser: argparse.ArgumentParser, args) -> None:
    """Run the admitted command. Every branch exits; nothing returns to ``main``."""

    if args.command == "stop":
        if args.expect_runtime_id is not None:
            sys.exit(cmd_stop(expect_runtime_id=args.expect_runtime_id))
        sys.exit(cmd_stop())
    if args.command == "start":
        if _generation_downgrade_blocks("start", allow_downgrade=args.allow_downgrade):
            sys.exit(1)
        start_kwargs = {"open_browser": args.open_browser, "hand_over": args.hand_over}
        if args.desktop_receipt:
            start_kwargs["desktop_receipt"] = True
            if args.desktop_receipt_version != 1:
                start_kwargs["desktop_receipt_version"] = args.desktop_receipt_version
            if args.desktop_ready_timeout is not None:
                start_kwargs["desktop_ready_timeout"] = args.desktop_ready_timeout
        sys.exit(cmd_start(**start_kwargs))
    if args.command == "desktop" and args.desktop_command == "endpoint":
        sys.exit(cmd_desktop_endpoint())
    if args.command == "desktop" and args.desktop_command == "remove-backends":
        sys.exit(cmd_desktop_remove_backends())
    if args.command == "desktop" and args.desktop_command == "notifications":
        sys.exit(cmd_desktop_notifications(args.limit))
    if args.command == "restart":
        if _generation_downgrade_blocks("restart", allow_downgrade=args.allow_downgrade):
            sys.exit(1)
        sys.exit(_cmd_restart_with_delay(args.delay_seconds))
    if args.command == "status":
        sys.exit(cmd_status())
    if args.command == "skill":
        sys.exit(cmd_skill(args))
    if args.command == "device":
        from vibe.cli_device_channel import cmd_device

        sys.exit(cmd_device(args))
    if args.command == "computer":
        try:
            sys.exit(cmd_computer(args))
        except Exception as exc:
            _print_task_error(exc, help_command="vibe computer --help")
            sys.exit(1)
    if args.command == "debug":
        if args.debug_command == "request":
            sys.exit(cmd_debug_request_preview(args))
        sys.exit(cmd_debug_prompt(args))
    if args.command == "doctor":
        sys.exit(cmd_doctor(args))
    if args.command == "screenshot":
        sys.exit(cmd_screenshot(args))
    if args.command == "show":
        try:
            sys.exit(cmd_show(args))
        except Exception as exc:
            _print_task_error(exc, help_command="vibe show --help")
            sys.exit(1)
    if args.command == "version":
        sys.exit(cmd_version(args))
    if args.command == "check-update":
        sys.exit(cmd_check_update(args))
    if args.command == "upgrade":
        sys.exit(cmd_upgrade())
    if args.command == "runtime":
        try:
            sys.exit(cmd_runtime(args))
        except Exception as exc:
            _print_task_error(exc, help_command="vibe runtime --help")
            sys.exit(1)
    if args.command == "remote":
        if args.remote_command is None:
            sys.exit(cmd_remote_setup(args))
        if args.remote_command == "pair":
            sys.exit(cmd_remote_pair(args))
        if args.remote_command == "rebind":
            sys.exit(cmd_remote_rebind(args))
        if args.remote_command == "reset":
            sys.exit(cmd_remote_reset(args))
        if args.remote_command == "status":
            sys.exit(cmd_remote_status(args))
        if args.remote_command == "start":
            sys.exit(cmd_remote_start(args))
        if args.remote_command == "stop":
            sys.exit(cmd_remote_stop(args))
        if args.remote_command == "direct":
            sys.exit(cmd_remote_direct(args))
        parser.error("remote command is invalid")
    if args.command == "autostart":
        sys.exit(cmd_autostart(args))
    if args.command == "project":
        commands = {
            "list": cmd_project_list,
            "show": cmd_project_show,
            "create": cmd_project_create,
            "update": cmd_project_update,
        }
        command = commands.get(args.project_command)
        if command is None:
            parser.error("project command is required")
        sys.exit(command(args))
    if args.command == "agent":
        if args.agent_command == "list":
            sys.exit(cmd_agent_list(args))
        if args.agent_command == "show":
            sys.exit(cmd_agent_show(args))
        if args.agent_command == "default":
            sys.exit(cmd_agent_default(args))
        if args.agent_command == "models":
            sys.exit(cmd_agent_models(args))
        if args.agent_command == "create":
            sys.exit(cmd_agent_create(args))
        if args.agent_command == "update":
            sys.exit(cmd_agent_update(args))
        if args.agent_command == "enable":
            sys.exit(cmd_agent_set_enabled(args, enabled=True))
        if args.agent_command == "disable":
            sys.exit(cmd_agent_set_enabled(args, enabled=False))
        if args.agent_command == "remove":
            sys.exit(cmd_agent_remove(args))
        if args.agent_command == "import":
            sys.exit(cmd_agent_import(args))
        if args.agent_command == "run":
            sys.exit(cmd_agent_run(args))
        parser.error("agent command is required")
    if args.command == "bot":
        commands = {
            "list": cmd_bot_list,
            "show": cmd_bot_show,
            "create": cmd_bot_create,
            "set": cmd_bot_set,
            "update": cmd_bot_update,
            "remove": cmd_bot_remove,
        }
        command = commands.get(args.bot_command)
        if command is None:
            parser.error("bot command is required")
        sys.exit(command(args))
    if args.command == "runs":
        if args.runs_command == "list":
            sys.exit(cmd_runs_list(args))
        if args.runs_command == "show":
            sys.exit(cmd_runs_show(args))
        if args.runs_command == "cancel":
            sys.exit(cmd_runs_cancel(args))
        parser.error("runs command is required")
    if args.command == "model-requests":
        if args.model_requests_command == "list":
            sys.exit(cmd_model_requests_list(args))
        if args.model_requests_command == "show":
            sys.exit(cmd_model_requests_show(args))
        if args.model_requests_command == "export":
            sys.exit(cmd_model_requests_export(args))
        parser.error("model-requests command is required")
    if args.command == "who":
        sys.exit(cmd_who(args))
    if args.command == "harness":
        if args.harness_command == "status":
            sys.exit(cmd_harness_status(args))
        parser.error("harness command is required")
    if args.command == "session":
        if args.session_command == "list":
            sys.exit(cmd_session_list(args))
        if args.session_command == "get":
            sys.exit(cmd_session_get(args))
        if args.session_command == "queue":
            if args.session_queue_command == "list":
                sys.exit(cmd_session_queue_list(args))
            if args.session_queue_command == "remove":
                sys.exit(cmd_session_queue_remove(args))
            parser.error("session queue command is required")
        if args.session_command == "send-now":
            sys.exit(cmd_session_send_now(args))
        if args.session_command == "update":
            sys.exit(cmd_session_update(args))
        if args.session_command == "models":
            sys.exit(cmd_session_models(args))
        parser.error("session command is required")
    if args.command == "vault":
        if args.vault_command == "list":
            sys.exit(cmd_vault_list(args))
        if args.vault_command == "find":
            sys.exit(cmd_vault_find(args))
        if args.vault_command == "tags":
            sys.exit(cmd_vault_tags(args))
        if args.vault_command == "generate":
            sys.exit(cmd_vault_generate(args))
        if args.vault_command == "edit":
            sys.exit(cmd_vault_edit(args))
        if args.vault_command == "remove":
            sys.exit(cmd_vault_remove(args))
        if args.vault_command == "run":
            sys.exit(cmd_vault_run(args))
        if args.vault_command == "fetch":
            sys.exit(cmd_vault_fetch(args))
        if args.vault_command == "access":
            sys.exit(cmd_vault_access(args))
        if args.vault_command == "sign":
            sys.exit(cmd_vault_sign(args))
        if args.vault_command == "await":
            sys.exit(cmd_vault_await(args))
        if args.vault_command == "withdraw":
            sys.exit(cmd_vault_withdraw(args))
        if args.vault_command == "release":
            sys.exit(cmd_vault_release(args))
        if args.vault_command == "request":
            sys.exit(cmd_vault_request(args))
        if args.vault_command == "export":
            sys.exit(cmd_vault_export(args))
        if args.vault_command == "inject":
            sys.exit(cmd_vault_inject(args))
        if args.vault_command == "key":
            if args.vault_key_command == "export":
                sys.exit(cmd_vault_key_export(args))
            if args.vault_key_command == "import":
                sys.exit(cmd_vault_key_import(args))
            if args.vault_key_command == "authorize":
                sys.exit(cmd_vault_key_authorize(args))
            parser.error("vault key command is required")
        parser.error("vault command is required")
    if args.command == "data":
        if args.data_command == "query":
            sys.exit(cmd_data_query(args))
        if args.data_command == "cache":
            sys.exit(cmd_data_cache(args))
        if args.data_command == "skill-usage":
            sys.exit(cmd_data_skill_usage(args))
        if args.data_command == "retention":
            sys.exit(cmd_data_retention(args))
        parser.error("data command is required")
    if args.command == "task":
        if args.task_command == "add":
            sys.exit(cmd_task_add(args))
        if args.task_command == "update":
            sys.exit(cmd_task_update(args))
        if args.task_command == "list":
            try:
                page_request = _page_request_from_args(args, help_command="vibe task list --help")
            except TaskCliError as exc:
                _print_task_error(exc, help_command="vibe task list --help")
                sys.exit(1)
            try:
                scope = _resolve_session_list_scope(args, help_command="vibe task list --help")
            except TaskCliError as exc:
                _print_task_error(exc, help_command="vibe task list --help")
                sys.exit(1)
            sys.exit(
                cmd_task_list(
                    scope=scope,
                    include_finished=getattr(args, "include_finished", False),
                    query=getattr(args, "query", None),
                    page_request=page_request,
                )
            )
        if args.task_command == "show":
            sys.exit(cmd_task_show(args.task_id, brief=args.brief))
        if args.task_command == "pause":
            sys.exit(cmd_task_set_enabled(args.task_id, False))
        if args.task_command == "resume":
            sys.exit(cmd_task_set_enabled(args.task_id, True))
        if args.task_command == "run":
            sys.exit(cmd_task_run(args.task_id))
        if args.task_command == "remove":
            sys.exit(cmd_task_remove(args.task_id))
        parser.error("task command is required")
    if args.command == "watch":
        if args.watch_command == "add":
            sys.exit(cmd_watch_add(args))
        if args.watch_command == "update":
            sys.exit(cmd_watch_update(args))
        if args.watch_command == "list":
            try:
                page_request = _page_request_from_args(args, help_command="vibe watch list --help")
            except TaskCliError as exc:
                _print_task_error(exc, help_command="vibe watch list --help")
                sys.exit(1)
            try:
                scope = _resolve_session_list_scope(args, help_command="vibe watch list --help")
            except TaskCliError as exc:
                _print_task_error(exc, help_command="vibe watch list --help")
                sys.exit(1)
            sys.exit(
                cmd_watch_list(
                    scope=scope,
                    include_finished=getattr(args, "include_finished", False),
                    query=getattr(args, "query", None),
                    page_request=page_request,
                )
            )
        if args.watch_command == "show":
            sys.exit(cmd_watch_show(args.watch_id, brief=args.brief))
        if args.watch_command == "pause":
            sys.exit(cmd_watch_set_enabled(args.watch_id, False))
        if args.watch_command == "resume":
            sys.exit(cmd_watch_set_enabled(args.watch_id, True))
        if args.watch_command == "remove":
            sys.exit(cmd_watch_remove(args.watch_id))
        parser.error("watch command is required")
    # Bare `vibe` is also the supervisor entry (systemd, launchd); it is never
    # refused, only told which newer install it is behind.
    _generation_downgrade_blocks(None)
    sys.exit(cmd_vibe())
