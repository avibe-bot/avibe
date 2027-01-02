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
import signal
import sqlite3
import stat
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
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, NamedTuple, Optional
from uuid import uuid4
from zoneinfo import ZoneInfo

from config import paths
from config.atomic_io import read_snapshot
from config.json_time import parse_iso_datetime
from modules.agents.catalog import (
    AGENT_BACKENDS,
    NATIVE_CLI_BACKENDS,
    display_name_for_backend,
    is_builtin_backend,
    is_native_cli_backend,
)
from vibe import cli_text
from core.caller_context import (
    caller_context_from_env,
    caller_resource_user_context,
    caller_resource_user_context_from_env,
)
from core.watch_protocol import (
    DEFAULT_RETRY_EXIT_CODE,
    DONE_EXIT_CODE,
    DONE_MARKER,
    NO_EVENT_EXIT_CODE,
    NO_EVENT_MARKER,
)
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
    caller_env: Optional[Mapping[str, str]] = None


_PARSER_CAPTURE: ContextVar[_ParserCapture | None] = ContextVar("avibe_cli_parser_capture", default=None)


@contextlib.contextmanager
def _capture_parser_io(
    *,
    stderr_encoding: str = "utf-8",
    terminal_columns: int | None = None,
    caller_env: Optional[Mapping[str, str]] = None,
):
    """Capture argparse help/usage/error output for one request without touching process stdio."""
    capture = _ParserCapture(
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        stderr_encoding=stderr_encoding,
        terminal_columns=terminal_columns,
        caller_env=caller_env,
    )
    token = _PARSER_CAPTURE.set(capture)
    try:
        yield capture.stdout, capture.stderr
    finally:
        _PARSER_CAPTURE.reset(token)


def _visible_action(action):
    if not isinstance(action, argparse._SubParsersAction):
        return action
    hidden = _hidden_subcommand_names(action, dynamic_only=True)
    if not hidden:
        return action
    import copy

    visible_choices = [a for a in action._choices_actions if a.dest not in hidden]
    proxy = copy.copy(action)
    proxy._choices_actions = visible_choices
    proxy.metavar = "{" + ",".join(a.dest for a in visible_choices) + "}"
    return proxy


def _visible_actions(actions):
    """Without subcommands of which none is to be seen: ``{}`` tells nobody anything."""
    shown = [_visible_action(action) for action in actions]
    return [action for action in shown if not isinstance(action, argparse._SubParsersAction) or action._choices_actions]


class VibeArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        self.error_help_command = kwargs.pop("error_help_command", None)
        self.error_hint = kwargs.pop("error_hint", None)
        self.exact_help = kwargs.pop("exact_help", None)
        self.plain_error = kwargs.pop("plain_error", None)
        super().__init__(*args, **kwargs)

    def _has_dynamic_hidden_subcommands(self) -> bool:
        return any(
            isinstance(action, argparse._SubParsersAction)
            and bool(_hidden_subcommand_names(action, dynamic_only=True))
            for action in self._actions
        )

    def format_usage(self):
        if not self._has_dynamic_hidden_subcommands():
            return super().format_usage()
        formatter = self._get_formatter()
        formatter.add_usage(
            self.usage,
            _visible_actions(self._actions),
            self._mutually_exclusive_groups,
        )
        return formatter.format_help()

    def format_help(self):
        if self.exact_help is not None:
            return self.exact_help() if callable(self.exact_help) else self.exact_help
        if not self._has_dynamic_hidden_subcommands():
            return super().format_help()
        formatter = self._get_formatter()
        formatter.add_usage(
            self.usage,
            _visible_actions(self._actions),
            self._mutually_exclusive_groups,
        )
        formatter.add_text(self.description)
        for action_group in self._action_groups:
            formatter.start_section(action_group.title)
            formatter.add_text(action_group.description)
            formatter.add_arguments(_visible_actions(action_group._group_actions))
            formatter.end_section()
        formatter.add_text(self.epilog)
        return formatter.format_help()

    def _check_value(self, action, value):
        if action.choices is not None and value not in action.choices and (hidden := _hidden_subcommand_names(action)):
            visible = [choice for choice in action.choices if choice not in hidden]
            proxy = SimpleNamespace(
                choices=visible,
                option_strings=action.option_strings,
                dest=action.dest,
                metavar=action.metavar,
            )
            try:
                super()._check_value(proxy, value)
            except argparse.ArgumentError as exc:
                raise argparse.ArgumentError(action, exc.message) from None
        super()._check_value(action, value)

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
        previous_plain = self.plain_error
        send_parser = None
        previous_send_help = None
        previous_send_plain = None
        send_json = self.prog == "vibe" and parsed_args[:1] == ["send"] and "--json" in parsed_args
        if send_json:
            for action in self._actions:
                if isinstance(action, argparse._SubParsersAction) and "send" in action.choices:
                    send_parser = action.choices["send"]
                    previous_send_help = send_parser.error_help_command
                    previous_send_plain = send_parser.plain_error
                    send_parser.error_help_command = "vibe send --help"
                    send_parser.plain_error = None
                    break
        if self.prog == "vibe" and parsed_args[:2] == ["vault", "generate"]:
            self.error_help_command = "vibe vault generate --help"
        if self.prog == "vibe" and parsed_args[:1] == ["send"] and not send_json:
            self.plain_error = "Not sent: {message}. See `vibe send --help`."
        elif send_json:
            self.error_help_command = "vibe send --help"
            self.plain_error = None
        elif self.prog == "vibe" and parsed_args[:2] == ["inbox", "read"]:
            self.plain_error = "{message}. See `vibe inbox read --help`."
        elif self.prog == "vibe" and parsed_args[:1] == ["inbox"]:
            self.plain_error = "{message}. See `vibe inbox --help`."
        elif self.prog == "vibe" and parsed_args[:1] == ["outbox"]:
            self.plain_error = "{message}. See `vibe outbox --help`."
        elif self.prog == "vibe" and parsed_args[:1] == ["topic"]:
            self.plain_error = "{message}. See `vibe topic --help`."
        try:
            parsed = super().parse_args(parsed_args, namespace)
        finally:
            self.error_help_command = previous_help
            self.plain_error = previous_plain
            if send_parser is not None:
                send_parser.error_help_command = previous_send_help
                send_parser.plain_error = previous_send_plain
        if lifted_attribute is not None:
            setattr(parsed, lifted_attribute, lifted_command)
        return parsed

    def error(self, message):
        if self.plain_error is not None:
            from vibe.cli_send import _safe

            reason = _safe(" ".join(message.splitlines())).rstrip(".")
            self.exit(2, self.plain_error.format(message=reason) + "\n")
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
    payload = _task_error_payload(exc, help_command=help_command)
    if payload["code"] == "approval_required" and "hint" not in payload and (asked := (payload.get("details") or {}).get("request_id")):
        if stands := _card_stands(asked):
            payload["hint"] = stands
    print(_json_text(payload, stream=sys.stderr), file=sys.stderr)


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
    from storage.vault_service import SourceError

    if isinstance(exc, SourceError):
        return {"schema_version": 1, "ok": False, "kind": "error", "code": exc.code, "error": str(exc),
                **({"retry_after_secs": exc.retry_after_secs} if exc.retry_after_secs is not None else {})}
    if isinstance(exc, ServiceUpdatePending):
        return {"schema_version": 1, "ok": False, "kind": "error", "code": exc.code,
                "error": str(exc), "execution": "not_executed"}

    from storage.agent_session_rows import TOPIC_NOT_RUNNABLE

    if isinstance(exc, UnresolvableSessionTarget) and exc.reason == TOPIC_NOT_RUNNABLE:
        exc = TaskCliError(str(exc), code=TOPIC_NOT_RUNNABLE, help_command=help_command)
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

    if stream is sys.stdout and (pending := cli_text.notes.get()):
        payload = {**payload, "notes": [*(payload.get("notes") or []), *pending]}
        pending.clear()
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
        find_skill,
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
                skill = find_skill(name, allowed)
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
        desktop_refusal,
        format_human_result,
        prepare_arguments_for_output,
        translate_computer_error,
        tool_for_command,
        write_screenshot,
        write_desktop_screenshots,
        redact_desktop_image_data,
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
    elif args.computer_command == "cursor":
        command_path = ("cursor", args.computer_cursor_command)
    else:
        command_path = (args.computer_command,)

    try:
        tool = tool_for_command(command_path)
        desktop_tool = tool in {"get_avibe_desktop_state", "avibe_desktop_input"}
        if args.output and not desktop_tool and tool not in {"get_window_state", "zoom"}:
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

    screenshot_path = None
    desktop_paths: dict[str, str] = {}
    try:
        if desktop_tool:
            desktop_paths = write_desktop_screenshots(result, args.output)
        else:
            screenshot_path = write_screenshot(tool, result, args.output)
    except ComputerCliError as exc:
        raise TaskCliError(
            i18n_t(exc.key, **exc.params),
            code="computer_use_screenshot_missing",
            help_command="vibe computer --help",
        ) from exc
    if screenshot_path:
        body["screenshot_path"] = screenshot_path
    if desktop_paths:
        body["screenshot_paths"] = desktop_paths
        if args.json:
            redact_desktop_image_data(result, desktop_paths)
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
        for path in desktop_paths.values():
            print(translate("computer.cli.result.screenshot", path=path))
    return 1 if desktop_tool and desktop_refusal(result) else 0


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
        require_instance_role(None, "member")
        response = asyncio.run(request_preview(args.session_id, context_seq=args.context_seq))
        if response["status_code"] != 200:
            print("Request preview failed; check Member access, the Vibey Session and current model configuration.", file=sys.stderr)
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


# Mirrors config.v2_config.MODEL_HUB_HOSTED_TOOLS (a test keeps them equal); that module is too heavy to import at parse time.
MODEL_HUB_TOOL_NAMES = ("web_search", "x_search", "web_fetch", "image_generate")


def _add_pagination_args(parser, *, help_command: str, limit_default: str = str(DEFAULT_PAGE_LIMIT)) -> None:
    parser.add_argument("--page", type=int, help="Page number (default 1).")
    parser.add_argument(
        "--limit",
        type=int,
        help=f"Rows per page (default {limit_default}, at most {MAX_PAGE_LIMIT}).",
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


def _add_vault_grant_id_arg(parser) -> None:
    parser.add_argument(
        "--grant-id",
        default=None,
        metavar="ID",
        help="Bind delivery strictly to this active grant ID; fail closed with no new approval request if unavailable or mismatched.",
    )


def _normalize_vault_grant_id(raw_grant_id, *, help_command: str) -> str | None:
    if raw_grant_id is None:
        return None
    if not isinstance(raw_grant_id, str):
        raise TaskCliError("--grant-id must be a non-empty grant ID", code="invalid_grant_id", help_command=help_command)
    grant_id = raw_grant_id.strip()
    if not grant_id or len(grant_id) > 128 or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in grant_id):
        raise TaskCliError("--grant-id must be a valid non-empty grant ID", code="invalid_grant_id", help_command=help_command)
    return grant_id


def _grant_unavailable_error(
    grant_id: str,
    *,
    purpose: str,
    help_command: str,
    reason: str | None = None,
) -> TaskCliError:
    if reason == "protection_upgraded":
        message = (
            f"grant '{grant_id}' is no longer valid because this secret was moved to Protected; "
            f"request access again without --grant-id"
        )
        details = {"grant_id": grant_id, "reason": "protection_upgraded"}
    else:
        message = f"grant '{grant_id}' is not active or does not cover this {purpose} request"
        details = {"grant_id": grant_id}
    return TaskCliError(
        message,
        code="grant_unavailable",
        details=details,
        help_command=help_command,
    )


def _page_request_from_args(args, *, help_command: str, default_limit: int = DEFAULT_PAGE_LIMIT) -> PageRequest:
    """One page of a CLI list. A ``--limit`` above the maximum reads the maximum.

    Asking for more rows than one page holds is not a different decision, so it is
    served rather than refused; the response's ``pagination.limit`` reports the
    limit actually used, and ``next_command`` continues from there.
    """

    limit = getattr(args, "limit", None)
    if limit is not None:
        limit = min(limit, MAX_PAGE_LIMIT)
    try:
        return make_page_request(page=getattr(args, "page", None), limit=limit, default_limit=default_limit)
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

    try:
        arguments = _control_arguments(operation, args)
    except TaskCliError as exc:
        _print_task_error(exc, help_command=f"vibe {operation.replace('.', ' ')} --help")
        return 1
    request = new_request(operation, arguments)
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
    if operation.startswith("mail."):
        from vibe.mail_cli import render_response

        if render_response(args, response["payload"]):
            return response["exit_code"]
    if operation == "bot.speaking":
        return _print_bot_speaking(args, response)
    stream = sys.stdout if response["exit_code"] == 0 else sys.stderr
    print(_json_text(response["payload"], stream=stream), file=stream)
    return response["exit_code"]


_BOT_SPEAKING_REFUSALS = {
    "owner_only": "Refused: only the owner or a Member of this Avibe can see or change this setting.",
    "partner_caller": "Refused: a partner cannot change this setting.",
    "unsupported_operation": "Refused: the running Avibe service does not support this command yet.",
    "service_unavailable": "Refused: the Avibe service is not running.",
}


def _print_bot_speaking(args, response: Mapping[str, Any]) -> int:
    payload, handle = response["payload"], args.handle
    uncertain = f"Not certain: no clear answer came from the service. `vibe bot speaking {handle}` shows how it stands."
    if response["execution"] == "execution_unknown" or response["exit_code"] or not payload.get("ok"):
        msg = None if response["execution"] == "execution_unknown" else _BOT_SPEAKING_REFUSALS.get(payload.get("code", ""))
        print(msg or uncertain, file=sys.stderr)
        return 1
    word = "on" if payload.get("enabled") else "off"
    state = "" if args.value is None else ("already " if not payload.get("changed") else "now ")
    what = "the closing slip" if handle == "+slip" else "speaking by vibe send"  # "+every": all Sessions that are no partner.
    print(f"{handle}: {what} is {state}{word}.")
    return 0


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
        parsed = parse_iso_datetime(raw)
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


def _heredoc_ends_at_column_zero(text: str) -> str:
    """A shell ends a heredoc only at a line that is exactly the terminator, so an indented example needs it at column 0."""
    import re

    return re.sub(r"^[ \t]+MSG_END$", "MSG_END", text, flags=re.MULTILINE)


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
    return _heredoc_ends_at_column_zero(dedent(
        """\
        A message task stores --message and sends it to the target Session on each run.
        A command task (--shell, or a command after '--') runs with no Agent turn.
        By default, a recurring command reports the second matching failure once; a one-shot
          reports its first failure. Reports go to --session-id or the creating Session.
          Only if that Session is absent or cannot accept the report does the user get a notice.
        Write cron weekdays as names (mon ... sun): numbers are rejected, because Avibe reads
          0 as Monday and crontab(5) reads it as Sunday.

        Examples:
          vibe task add --cron '0 9 * * mon-fri' --message 'Share the morning summary.'
          vibe task add --cron '0 9 * * mon-fri' --message-file - <<'MSG_END'
          Run `git status` in $HOME; share it.
          MSG_END
        """
    ))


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
    return _heredoc_ends_at_column_zero(dedent(
        """\
        Examples:
          vibe watch add --name 'Wait for export' --message 'The export finished. Inspect it and continue.' --shell 'python3 scripts/wait_for_export.py'
          vibe watch add --create-session --scope-id slack::channel::C123 --message 'The CI job finished. Inspect the result.' -- python3 scripts/wait_for_ci.py --build 42
          vibe watch list
          vibe watch show 12ab34cd56ef
          vibe watch pause 12ab34cd56ef
        """
    ))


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
    from vibe.upgrade import find_uv_binary, is_desktop_managed_runtime, is_uv_tool_install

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

    # uv services the CLI tool install. Desktop updates its own Runtime, and
    # native backend availability is checked separately against the V2 switches.
    uv_required = not is_desktop_managed_runtime() and is_uv_tool_install()
    uv_path = find_uv_binary() if uv_required else None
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
    elif uv_required:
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
        recorded_pid = int(read_snapshot(pid_path, encoding="utf-8").strip())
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
          vibe remote login
          vibe remote status
          vibe remote start
          vibe remote stop
          vibe remote rebind
        """
    )


def _remote_pair_examples_text() -> str:
    return dedent(
        """\
        Guidance:
          Only if you already have a key from avibe.bot. Without one, sign in instead:
          `vibe remote login`.
          To bind a computer again, or to bind it to another account, use
          `vibe remote rebind`; it needs no key.
          Without a key, the CLI resumes a recoverable local pairing if one is pending.
          To replace an uncertain pending attempt, explicitly supply a fresh key and the same backend URL.
          Pairing saves the binding and starts the tunnel. On a computer that was already
          bound it replaces that binding; phones and browsers may then have to sign in once
          more. If the address changes, open the new one on them.
          If remote access was off there, it stays off.
          A pairing key works once. If it fails, a new one is needed.

        Examples:
          vibe remote pair vrp_abc123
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
                        on avibe.bot, then shows the account and the address and asks
                        you to accept them.
          unfinished    Continues the earlier attempt or reset. It never starts a
                        second one.

        Bind remote access again (browser)
          For the Avibe this computer is bound to now. Open Avibe at this computer's own
          address and go to Devices. On a server with no browser, forward the port from
          your own computer and open it there (5123 unless you changed the port):
              ssh -L 5123:127.0.0.1:5123 <user>@<this-server>
              http://127.0.0.1:5123
          After binding again, phones and browsers may have to sign in once more.
          Pages open on this computer are not affected.
          If someone may have copied this computer's Avibe data as a whole, binding again
          stops that copy's remote access.

        Bind as a new computer (this command)
          Deletes this computer's Avibe on avibe.bot first; its name stays with the
          account that owns it for 30 days. Then binds this computer as a new one, to
          the account you sign in with next. Everything on this computer is kept. If
          avibe.bot no longer accepts this computer's key, nothing is deleted there,
          and the command asks separately whether to clear this computer only. It
          lists what is lost and asks first.

        Taking the old address back
          If the old Avibe still exists, open the link that login or rebind prints, sign
          in with the account that owns it and choose to use an address you already have.
          The people with access keep it. If the address opens another computer now, that
          one can no longer be opened remotely once this one is bound. The name of a
          deleted Avibe is kept 30 days for the account that had it: choose it when asked
          for a name. avibe.bot decides whether you get it.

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
          vibe show new --title 'Family budget'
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
    return _heredoc_ends_at_column_zero(dedent(
        """\
        Add an assistant-authored mark event to the session's Show Page event stream.
        The mark is also projected into the session transcript as an assistant message.

        Target should be a short mark id or selector understood by the Show Page, usually
        a value produced by @avibe/show-sdk's mark helpers.

        Examples:
          vibe show mark mark-default-summary --session-id sesk8m4q2p7x --message 'Review this summary.'
          vibe show mark summary --session-id sesk8m4q2p7x --scope default --message-file - <<'MSG_END'
          Check `make build` output.
          MSG_END
        """
    ))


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
    return _heredoc_ends_at_column_zero(dedent(
        f"""\
        Waiter exit codes:
          0      new event: start follow-up Run
          {DEFAULT_RETRY_EXIT_CODE}     waiting (--retry-exit-code): rerun after --retry-delay
          {NO_EVENT_EXIT_CODE}     + stderr '{NO_EVENT_MARKER}': quiet cycle, no turn
          {DONE_EXIT_CODE}     + stderr '{DONE_MARKER}': end --forever (stdout = last report)
          other  failure (124 = timeout): once notifies, stops; --forever retries
        Once ends on 0 or marked {NO_EVENT_EXIT_CODE}; --forever re-arms until marked {DONE_EXIT_CODE}.
        Bare {NO_EVENT_EXIT_CODE}/{DONE_EXIT_CODE} fail; pipes can drop exit/marker. Rapid 0s pause.

        Examples:
          vibe watch add --name export --message 'The export finished. Check it.' -- python3 wait_export.py
          vibe watch add --forever --timeout 0 --shell './wait_deploy.sh' --message-file - <<'MSG_END'
          The deploy changed. Check `vibe logs`.
          MSG_END
        """
    ))


def _agent_run_examples_text() -> str:
    return _heredoc_ends_at_column_zero(dedent(
        """\
        You are told at once if it could not start, broke off or was stopped.

        Examples:
          vibe agent run --agent vibey --title 'Release notes' --message 'Update docs next.'
          vibe agent run --fork-self --message-file - <<'MSG_END'
          Check whether `make test` passes on $HOME/repo, and write to me.
          MSG_END
        """
    ))


def _hidden_subcommand_names(action, *, dynamic_only: bool = False) -> set[str]:
    rules = getattr(action, "_hidden_subcommand_rules", ())
    hidden: set[str] = set()
    for names, when in rules:
        if dynamic_only and when is None:
            continue
        if when is None or when():
            hidden.update(names)
    return hidden


def _hide_subcommands(subparsers, *names: str, when: Callable[[], bool] | None = None) -> None:
    """Keep internal subcommands runnable while leaving them out of help, usage, and error choices.

    ``help=argparse.SUPPRESS`` on a subcommand is not honored by the help listing,
    which prints a literal ``==SUPPRESS==`` row and still names it in the choices.
    """
    rules = getattr(subparsers, "_hidden_subcommand_rules", None)
    if rules is None:
        rules = []
        subparsers._hidden_subcommand_rules = rules  # type: ignore[attr-defined]
    rules.append((tuple(names), when))
    if when is None:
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


def _has_screen() -> bool:
    """Whether a browser can open where this command was typed: not over SSH, nor on a Linux without a desktop."""
    if _in_ssh_session():
        return False
    # BROWSER: an editor's terminal on another machine opens the page where its person sits.
    return not sys.platform.startswith("linux") or any(
        os.environ.get(key) for key in ("DISPLAY", "WAYLAND_DISPLAY", "WSL_DISTRO_NAME", "BROWSER"))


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


_DEFAULT_ENSURE_CONFIG = _ensure_config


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


def _read_utf8_input(path: str, *, flag: str = "--message-file") -> str:
    """Read on the invoking client, independent of the terminal's locale and newline mode."""
    if (path == "-" and sys.stdin is not None and sys.stdin.isatty()) or (path == "/dev/stdin" and os.isatty(0)):
        print(
            f"{flag} {path} reads standard input, which is a terminal here; "
            "pipe the text or write a heredoc (<<'MSG_END' ... MSG_END).",
            file=sys.stderr,
        )
        raise SystemExit(1)
    human = flag in {"--message-file", "--title"}
    if path != "-":
        if not human:
            return Path(path).read_text(encoding="utf-8")
        data = Path(path).read_text(encoding="utf-8", errors="surrogateescape")
        return cli_text.file_text(data, "stdin" if path == "/dev/stdin" else flag)
    if sys.stdin is None:
        return ""
    data = getattr(sys.stdin, "buffer", sys.stdin).read()
    try:
        if human:
            if lost := cli_text.lost_on_the_way(data):
                raise OSError(lost)
            return cli_text.file_text(data, "stdin")
        return data.decode("utf-8") if isinstance(data, bytes) else data
    except UnicodeDecodeError as exc:
        raise OSError(f"{flag} - is not valid UTF-8.") from exc


def _resolve_message_input(args, *, help_command: str, example_command: str, materialized: bool = False) -> str:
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
        return args.message if materialized else message
    if getattr(args, "message", None) is not None:
        raise TaskCliError(
            "message text cannot be empty",
            code="empty_message",
            hint="Provide non-empty text after --message, or use --message-file with a readable text file.",
            help_command=help_command,
        )
    if message_file:
        try:
            content = _read_message_file(args, message_file)
        except OSError as exc:
            raise TaskCliError(
                f"failed to read message file: {exc}",
                code="message_file_read_failed",
                hint="Use --message-file with a readable UTF-8 text file.",
                example=f"{example_command} --message-file briefing.md",
                help_command=help_command,
                details={"message_file": message_file},
            ) from exc
        if not content.strip():
            stdin = message_file in {"-", "/dev/stdin"}
            raise TaskCliError(
                "message on stdin is empty" if stdin else "message file is empty",
                code="empty_message",
                hint=("Write the text between <<'MSG_END' and MSG_END, or pass a plain line with --message."
                      if stdin else "Put the message text in the file, or pass it directly with --message."),
                example=f"{example_command} --message 'Share the hourly summary.'",
                help_command=help_command,
                details={"message_file": message_file},
            )
        return content if message_file == "-" else content.strip()
    raise TaskCliError(
        "one of --message or --message-file is required",
        code="missing_message",
        hint="Pass a plain line with --message, or the text with --message-file (a path, or '-' for stdin).",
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
        return {"text": _read_utf8_input(path)}
    except OSError as exc:
        return {"os_error": str(exc)}
    except Exception as exc:
        return {"error": str(exc)}


def _read_message_file(args, path: str) -> str:
    materialized = getattr(args, "message_file_input", None)
    if materialized is None:
        return _read_utf8_input(path)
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
    dt = parse_iso_datetime(value)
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


def _task_on_failure(task) -> Optional[str]:
    """A message task has no such policy."""
    from storage.background import command_failure_policy

    shell_command, command, metadata = _task_command_fields(task)
    return command_failure_policy(metadata) if shell_command or command else None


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
        "message_number", "message_sender", "answers_words", "failed_message_number", "failed_message_target", "failed_message_words",
        "delivery_intent",
        "delivery_outcome",
        "delivered_reports",
        "owed_failure_notice",
        "quota_wait",
        "quota_sync_read",
        "quota_stopped",
        "quota_stopped_by",
        "turn_failure_notification",
        "watch_recent_event_timestamps",
        "watch_lifetime_started_at",
        "task_schedule_consumed",
        "job_watch_authorization",
        "caller_context",
        "created_by",
        "words",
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
    if "storage.migrations" not in sys.modules:
        if os.environ.get("AVIBE_ALLOW_DEV_STATE_MIGRATION", "").strip().lower() in _TRUTHY_ENV_VALUES:
            return
        source_root = Path(__file__).resolve().parents[1]
        if not ((source_root / "pyproject.toml").exists() and (source_root / "storage" / "migrations.py").exists()):
            return
        home = Path.home().expanduser().resolve()
        target = paths.get_sqlite_state_path().expanduser().resolve()
        if target not in {
            (home / paths.AVIBE_HOME_DIRNAME / "state" / "vibe.sqlite").resolve(),
            (home / paths.LEGACY_HOME_DIRNAME / "state" / "vibe.sqlite").resolve(),
        }:
            return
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
    from config.v2_settings import BotRoute
    from core.scheduled_tasks import parse_scope_id, parse_session_key
    from storage.db import create_sqlite_engine
    from storage.settings_service import scope_agent_for_background_run

    if not session_key:
        return _ScopeRoutingTarget(None, None)
    try:
        parsed = parse_scope_id(session_key)
    except ValueError:
        try:
            parsed = parse_session_key(session_key)
        except ValueError:
            return _ScopeRoutingTarget(None, None)
    _ensure_cli_sqlite_state()
    engine = create_sqlite_engine(paths.get_sqlite_state_path(), read_only=True)
    try:
        with engine.connect() as conn:
            return _ScopeRoutingTarget(*scope_agent_for_background_run(conn, parsed))
    except BotRoute as exc:
        raise TaskCliError(str(exc), code="room_bound_to_bot") from exc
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
    if not resolved_agent_name and not agent_id:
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

    from storage.job_watch_privacy import project

    # Mutation fallbacks may carry the resident Watch rather than a read-store row.
    watch = project(watch)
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


def _run_message_number(run: dict) -> int | None:
    metadata = run.get("metadata")
    number = metadata.get("message_number") if isinstance(metadata, dict) else None
    return number if type(number) is int and number > 0 else None


def _run_payload(run: dict, *, brief: bool = False) -> dict:
    """One Run for the CLI: the ``vibe runs list`` row when ``brief``, else full detail."""
    from storage.background import normalize_run_status

    from storage.message_deliveries import public_message_metadata

    normalized = dict(run)
    if number := _run_message_number(run):
        normalized["number"] = number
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
                "number": normalized.get("number"),
                "run_type": normalized.get("run_type") or normalized.get("request_type"),
                "status": normalized.get("status"),
                "wait_state": normalized.get("wait_state"),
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


def _cli_run_result_payload(
    store: TaskExecutionStore | SQLiteBackgroundTaskStore,
    run: dict,
    *,
    brief: bool = False,
    include_withheld_reason: bool = False,
) -> dict:
    """Project a Run for the CLI, which does not authenticate a human at the terminal."""
    from core.scheduled_tasks import TurnResultPrivacy, classify_turn_result, private_turn_result_message
    from storage.background import TERMINAL_RUN_STATUSES, normalize_run_status

    if brief and not run.get("error") and not include_withheld_reason:
        return _run_payload(run, brief=True)
    status = normalize_run_status(run.get("status"))
    privacy = classify_turn_result(store, run, require_settled=False)
    withheld_reason = {
        TurnResultPrivacy.PERSON_INPUT: "person_input",
        TurnResultPrivacy.UNKNOWN: "unknown",
    }.get(privacy)
    if brief and not run.get("error"):
        payload = _run_payload(run, brief=True)
        if include_withheld_reason:
            payload["result_withheld_reason"] = withheld_reason
        return payload
    if privacy is TurnResultPrivacy.SHAREABLE:
        if not brief:
            run = _filter_cli_run_output_ledger(store, run)
        payload = _run_payload(run, brief=brief)
        if include_withheld_reason:
            payload["result_withheld_reason"] = None
        return payload
    # A reply can appear in the output ledger, provider diagnostics or other
    # free-form fields. Build the private view from status and identity only.
    safe_run = {key: run[key] for key in (
        "id", "run_type", "request_type", "status", "agent_name", "session_id", "definition_id", "task_id",
        "source_session_id", "parent_run_id", "callback_session_id", "callback_status", "callback_run_id",
        "created_at", "started_at", "last_activity_at", "completed_at", "exit_code", "cancel_requested",
        "cancel_requested_at", "wait_state", "handoff_reason", "wait_elapsed_seconds",
    ) if key in run}
    # A status alone is truthful for an active Run or an unresolved terminal
    # Turn. Only say it held a message from the user if we saw their accepted input.
    if privacy is TurnResultPrivacy.PERSON_INPUT and status in TERMINAL_RUN_STATUSES:
        safe_run["error" if brief else "result_text"] = private_turn_result_message(status)
    if number := _run_message_number(run):
        safe_run["number"] = number
    payload = _run_payload(safe_run, brief=brief)
    if include_withheld_reason:
        payload["result_withheld_reason"] = withheld_reason
    if privacy is TurnResultPrivacy.UNKNOWN:
        payload["result_withheld"] = True
    if privacy is TurnResultPrivacy.QUIET and not brief:
        # Without a word an empty result looks as if nothing had been answered.
        payload["note"] = "This Session answers with vibe send. Its Runs have no result."
        if letters := _letters_of_run(store, run):
            payload["answered_with"] = letters
    return payload


def _letters_of_run(store: TaskExecutionStore | SQLiteBackgroundTaskStore, run: dict) -> list[str]:
    """The letters the Turn of this Run wrote to the Session that had started it, by their addresses."""
    from core.send_address import sender_address

    metadata, asker = run.get("metadata"), run.get("source_actor")
    turn_id = metadata.get("turn_id") if isinstance(metadata, dict) else None
    if not turn_id or not asker or run.get("source_kind") != "agent":
        return []
    with (getattr(store, "sqlite_backend", None) or store).engine.connect() as conn:
        numbers = conn.exec_driver_sql(
            "SELECT number FROM agent_messages WHERE sender_turn_id = ? AND receiver_session_id = ? ORDER BY number", (turn_id, asker)).scalars().all()
        return [f"{sender_address(conn, str(run['session_id']))}/{number}" for number in numbers]


def _filter_cli_run_output_ledger(
    store: TaskExecutionStore | SQLiteBackgroundTaskStore, run: dict,
) -> dict:
    """Carried Runs can keep interim outputs from a different Turn."""
    from core.scheduled_tasks import TurnResultPrivacy, classify_turn_result

    payload = run.get("result_payload")
    outputs = payload.get("outputs") if isinstance(payload, dict) else None
    if not isinstance(outputs, list):
        return run
    private_by_turn: dict[str, bool] = {}
    shareable = []
    for entry in outputs:
        provenance = entry.get("provenance") if isinstance(entry, dict) else None
        turn_id = str(provenance.get("turn_id") or "").strip() if isinstance(provenance, dict) else ""
        if turn_id and turn_id not in private_by_turn:
            # Resolve the exact Turn recorded on this output, not a carried
            # Run's current Delivery or terminal metadata.
            output_run = {
                "session_id": run.get("session_id"), "status": run.get("status"),
                "completed_at": run.get("completed_at"), "metadata": {"turn_id": turn_id},
            }
            private_by_turn[turn_id] = classify_turn_result(
                store, output_run, require_settled=False,
            ) is not TurnResultPrivacy.SHAREABLE
        if not private_by_turn.get(turn_id):
            shareable.append(entry)
    return {**run, "result_payload": {**payload, "outputs": shareable}}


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
    address = getattr(args, "address", None)
    query = getattr(args, "q", None)
    now = datetime.now(timezone.utc)
    if address and (target or args.bot):
        raise ValueError("Give ADDRESS, --bot, or --session-id, not more than one.")
    if query is not None and query.strip() and (address or target or args.bot):
        raise ValueError("--q cannot be used with an address, --bot, or --session-id.")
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
                    address=address,
                    query=query,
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


def _who_not_found(exc: Exception, args) -> str | None:
    """The one plain sentence for an unknown address, the same from the running service and from here."""
    if isinstance(exc, TaskCliError) and exc.code == "not_found" and not getattr(args, "json", False):
        return str(exc)
    return None


#: For whoever remembers it. Since 3.3.0 every program writes the slip, and the line others see is made of that (the owner, 2026-12-29).
WHO_SET_IS_GONE = "Not set: `vibe who set` is gone. Others see what stands under `doing` in your closing slip, the JSON object that ends your Turn."


def cmd_who(args) -> int:
    from core.services.who import WhoNotFound
    from vibe.who_output import cmd_who_friend, cmd_who_label

    if args.who_command in ('add', 'remove'):
        return cmd_who_friend(args)
    if args.who_command == 'set':
        print(WHO_SET_IS_GONE, file=sys.stderr)
        return 1
    if getattr(args, 'label', None) or getattr(args, 'unlabel', None):
        return cmd_who_label(args)
    try:
        is_json, data = _who_read_result(args)
        print(_json_text(data, stream=sys.stdout) if is_json else data)
        return 0
    except Exception as exc:
        if sentence := _who_not_found(exc, args):
            print(sentence, file=sys.stderr)
            return 1
        if isinstance(exc, WhoNotFound):
            exc = TaskCliError(str(exc), code='not_found')
        _print_task_error(exc, help_command='vibe who --help')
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
    from vibe.cli_watch import _watch_recovery_entry_count as _impl

    return _impl(runtime_store)


def _default_watch_startup_timeout_seconds(
    *,
    stable_running_seconds: float = WATCH_STARTUP_STABLE_RUNNING_SECONDS,
    recovery_entry_count: int = 0,
) -> float:
    from vibe.cli_watch import _default_watch_startup_timeout_seconds as _impl

    return _impl(stable_running_seconds=stable_running_seconds, recovery_entry_count=recovery_entry_count)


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
    from vibe.cli_watch import _wait_for_watch_startup as _impl

    return await _impl(store, runtime_store, watch_id, timeout_seconds=timeout_seconds, poll_interval_seconds=poll_interval_seconds, stable_running_seconds=stable_running_seconds, reader=reader)


def cmd_task_add(args):
    from vibe.cli_task import cmd_task_add as _impl

    return _impl(args)


def _task_add(args, invocation: _ServiceInvocation) -> dict:
    from vibe.cli_task import _task_add as _impl

    return _impl(args, invocation)


def _task_list_payload(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
    reader: SQLiteBackgroundTaskStore | None = None,
) -> dict:
    from vibe.cli_task import _task_list_payload as _impl

    return _impl(scope=scope, include_finished=include_finished, query=query, page_request=page_request, reader=reader)


def cmd_task_list(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
):
    from vibe.cli_task import cmd_task_list as _impl

    return _impl(scope=scope, include_finished=include_finished, query=query, page_request=page_request)


def cmd_task_show(task_id: str, *, brief: bool = False):
    from vibe.cli_task import cmd_task_show as _impl

    return _impl(task_id, brief=brief)


def cmd_task_set_enabled(task_id: str, enabled: bool):
    from vibe.cli_task import cmd_task_set_enabled as _impl

    return _impl(task_id, enabled)


def _task_set_enabled(task_id: str, enabled: bool, invocation: _ServiceInvocation) -> dict:
    from vibe.cli_task import _task_set_enabled as _impl

    return _impl(task_id, enabled, invocation)


def cmd_task_remove(task_id: str):
    from vibe.cli_task import cmd_task_remove as _impl

    return _impl(task_id)


def _task_remove(task_id: str, invocation: _ServiceInvocation) -> dict:
    from vibe.cli_task import _task_remove as _impl

    return _impl(task_id, invocation)


def cmd_task_update(args):
    from vibe.cli_task import cmd_task_update as _impl

    return _impl(args)


def _task_update(args, invocation: _ServiceInvocation) -> dict:
    from vibe.cli_task import _task_update as _impl

    return _impl(args, invocation)


def cmd_task_run(task_id: str):
    from vibe.cli_task import cmd_task_run as _impl

    return _impl(task_id)


def _task_run(task_id: str, invocation: _ServiceInvocation) -> dict:
    from vibe.cli_task import _task_run as _impl

    return _impl(task_id, invocation)


def _read_optional_text(path: str | None, *, field_name: str) -> str | None:
    if not path:
        return None
    try:
        data = Path(path).read_text(encoding="utf-8", errors="surrogateescape")
        return cli_text.file_text(data, "--system-prompt-file").strip() or None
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
    from vibe.cli_agent import cmd_agent_list as _impl

    return _impl(args)


def cmd_agent_show(args):
    from vibe.cli_agent import cmd_agent_show as _impl

    return _impl(args)


def cmd_agent_default(args):
    from vibe.cli_agent import cmd_agent_default as _impl

    return _impl(args)


def _agent_models_current(agent, options: dict) -> dict:
    from vibe.cli_agent import _agent_models_current as _impl

    return _impl(agent, options)


def cmd_agent_models(args):
    from vibe.cli_agent import cmd_agent_models as _impl

    return _impl(args)


def _catalog_mismatches(
    backend: str, model: Optional[str], reasoning_effort: Optional[str]
) -> tuple[list[str], bool]:
    from vibe.cli_agent import _catalog_mismatches as _impl

    return _impl(backend, model, reasoning_effort)


def _agent_value_warning_fields(agent) -> dict:
    from vibe.cli_agent import _agent_value_warning_fields as _impl

    return _impl(agent)


def _new_session_model_overrides(
    *,
    backend: str,
    agent_label: str,
    model: Optional[str],
    reasoning_effort: Optional[str],
    help_command: str,
    inherited_reasoning_effort: Optional[str] = None,
    inherited_model: Optional[str] = None,
    speed: Optional[str] = None,
    hub_agent_reader=None,
) -> tuple[dict, dict]:
    from vibe.cli_agent import _new_session_model_overrides as _impl

    return _impl(
        backend=backend,
        agent_label=agent_label,
        model=model,
        reasoning_effort=reasoning_effort,
        help_command=help_command,
        inherited_reasoning_effort=inherited_reasoning_effort,
        inherited_model=inherited_model,
        speed=speed,
        hub_agent_reader=hub_agent_reader,
    )


def cmd_agent_create(args):
    from vibe.cli_agent import cmd_agent_create as _impl

    return _impl(args)


def cmd_agent_update(args):
    from vibe.cli_agent import cmd_agent_update as _impl

    return _impl(args)


def cmd_agent_set_enabled(args, *, enabled: bool):
    from vibe.cli_agent import cmd_agent_set_enabled as _impl

    return _impl(args, enabled=enabled)


def cmd_agent_remove(args):
    from vibe.cli_agent import cmd_agent_remove as _impl

    return _impl(args)


def cmd_agent_import(args):
    from vibe.cli_agent import cmd_agent_import as _impl

    return _impl(args)


def _validate_run_session_policy(args, *, help_command: str) -> str:
    from vibe.cli_agent import _validate_run_session_policy as _impl

    return _impl(args, help_command=help_command)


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
    from vibe.cli_agent import _resolve_run_cwd as _impl

    return _impl(
        args,
        session_policy=session_policy,
        scoped_session=scoped_session,
        invocation_cwd_default=invocation_cwd_default,
        invocation_cwd=invocation_cwd,
        invocation_home=invocation_home,
        help_command=help_command,
    )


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
    from dataclasses import replace

    # The Turn starter need not be the person whose request led to this command.
    if caller_context is not None:
        caller_context = replace(caller_context, user_id=None, message_id=None)
    return _session_creation_metadata_from_caller(caller_context)


def _session_anchor_with_suffix(target, *, suffix: str) -> str:
    from core.scheduled_tasks import session_anchor_for_target

    return f"{session_anchor_for_target(target)}:{suffix}_{uuid4().hex[:12]}"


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
    after_message_id: Optional[str] = None,
    agent_title: Optional[str] = None,
):
    from vibe.cli_agent import _reserve_forked_cli_session as _impl

    return _impl(
        source_session_id=source_session_id,
        agent_name=agent_name,
        model=model,
        reasoning_effort=reasoning_effort,
        scope_key=scope_key,
        visibility=visibility,
        authorization_context=authorization_context,
        self_fork=self_fork,
        after_message_id=after_message_id,
        agent_title=agent_title,
    )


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


def cmd_bot_list(args):
    from vibe.cli_bot_project import cmd_bot_list as _impl

    return _impl(args)


def cmd_bot_show(args):
    from vibe.cli_bot_project import cmd_bot_show as _impl

    return _impl(args)


def cmd_bot_create(args):
    from vibe.cli_bot_project import cmd_bot_create as _impl

    return _impl(args)


def cmd_bot_set(args):
    from vibe.cli_bot_project import cmd_bot_set as _impl

    return _impl(args)


def cmd_bot_update(args):
    from vibe.cli_bot_project import cmd_bot_update as _impl

    return _impl(args)


def cmd_bot_remove(args):
    from vibe.cli_bot_project import cmd_bot_remove as _impl

    return _impl(args)


def _bot_examples_text() -> str:
    return dedent(
        """\
        A Bot is an enabled Vibey Agent with one permanent Session and its own directory,
          ~/.avibe/bots/<handle>/, which is its memory. Its role is the Agent's description.
        Message a Bot with `vibe send <handle> <<'MSG_END'`.

        Examples:
          vibe bot list
          vibe bot create --name 'Chief Security Officer' --handle cso --role 'Reviews security risks.'
          vibe bot set reviewer --name 'Reviewer'
          vibe bot update cso --emoji '🛡️' --hue 210
          vibe bot remove cso
        """
    )


def _projects_cli_engine(*, read_only: bool = False):
    _ensure_cli_sqlite_state()
    from storage.db import create_sqlite_engine

    return create_sqlite_engine(paths.get_sqlite_state_path(), read_only=read_only)


def cmd_project_list(args):
    from vibe.cli_bot_project import cmd_project_list as _impl

    return _impl(args)


def cmd_project_show(args):
    from vibe.cli_bot_project import cmd_project_show as _impl

    return _impl(args)


def cmd_project_create(args):
    from vibe.cli_bot_project import cmd_project_create as _impl

    return _impl(args)


def cmd_project_update(args):
    from vibe.cli_bot_project import cmd_project_update as _impl

    return _impl(args)


def cmd_agent_run(args):
    from vibe.cli_agent import cmd_agent_run as _impl

    return _impl(args)


def _enqueue_agent_run(
    args,
    *,
    caller_env,
    invocation_cwd,
    agent_store,
    request_store,
    run_id: str | None = None,
    hub_agent_reader=None,
):
    from vibe.cli_agent import _enqueue_agent_run as _impl

    return _impl(
        args,
        caller_env=caller_env,
        invocation_cwd=invocation_cwd,
        agent_store=agent_store,
        request_store=request_store,
        run_id=run_id,
        hub_agent_reader=hub_agent_reader,
    )


def cmd_models_image(args):
    from vibe.cli_models import cmd_models_image as _impl

    return _impl(args)


def cmd_models_list(args):
    from vibe.cli_models import cmd_models_list as _impl

    return _impl(args)


def cmd_models_read(args):
    from vibe.cli_models import cmd_models_read as _impl

    return _impl(args)


def cmd_model_requests_list(args):
    from vibe.cli_bot_project import cmd_model_requests_list as _impl

    return _impl(args)


def cmd_model_requests_show(args):
    from vibe.cli_bot_project import cmd_model_requests_show as _impl

    return _impl(args)


def cmd_model_requests_export(args):
    from vibe.cli_bot_project import cmd_model_requests_export as _impl

    return _impl(args)


def _runs_list_payload(
    args,
    *,
    caller_env: Optional[Mapping[str, str]] = None,
    request_store: Any = None,
) -> dict:
    from vibe.cli_data_runs import _runs_list_payload as _impl

    return _impl(args, caller_env=caller_env, request_store=request_store)


def cmd_runs_list(args):
    from vibe.cli_data_runs import cmd_runs_list as _impl

    return _impl(args)


def cmd_runs_show(args):
    from vibe.cli_data_runs import cmd_runs_show as _impl

    return _impl(args)


def _live_session_runtime_for_run(run: dict) -> dict | None:
    from vibe.cli_data_runs import _live_session_runtime_for_run as _impl

    return _impl(run)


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


def cmd_runs_cancel(args):
    from vibe.cli_data_runs import cmd_runs_cancel as _impl

    return _impl(args)


def _runs_cancel(args, invocation: _ServiceInvocation):
    from vibe.cli_data_runs import _runs_cancel as _impl

    return _impl(args, invocation)


def _format_byte_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size /= 1024
        if size < 1024:
            return f"{size:.1f} {unit}"
    return f"{size:.1f} PiB"


def cmd_data_retention(args):
    from vibe.cli_data_runs import cmd_data_retention as _impl

    return _impl(args)


def _print_data_retention_human(payload: dict) -> None:
    from vibe.cli_data_runs import _print_data_retention_human as _impl

    return _impl(payload)


def cmd_data_slim(args):
    from vibe.cli_data_runs import cmd_data_slim as _impl

    return _impl(args)


def cmd_data_skill_usage(args):
    from vibe.cli_data_runs import cmd_data_skill_usage as _impl

    return _impl(args)


DATA_QUERY_MAX_CHARS = 2000


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def cmd_data_query(args):
    from vibe.cli_data_runs import cmd_data_query as _impl

    return _impl(args)


def cmd_data_cache(args):
    from vibe.cli_data_runs import cmd_data_cache as _impl

    return _impl(args)


def _session_row(payload: dict, *, brief: bool) -> dict:
    from vibe.cli_session import _session_row as _impl

    return _impl(payload, brief=brief)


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
    from vibe.cli_session import _session_list_payload as _impl

    return _impl(args, caller_env=caller_env, engine=engine)


def cmd_session_list(args):
    from vibe.cli_session import cmd_session_list as _impl

    return _impl(args)


def cmd_session_get(args):
    from vibe.cli_session import cmd_session_get as _impl

    return _impl(args)


def cmd_session_send_now(args):
    from vibe.cli_session import cmd_session_send_now as _impl

    return _impl(args)


def _session_send_now(args, invocation: _ServiceInvocation):
    from vibe.cli_session import _session_send_now as _impl

    return _impl(args, invocation)


def cmd_session_reset(args):
    from vibe.cli_session import cmd_session_reset as _impl

    return _impl(args)


def _session_reset(args, invocation: _ServiceInvocation):
    from vibe.cli_session import _session_reset as _impl

    return _impl(args, invocation)


def cmd_session_condense(args):
    from vibe.cli_session import cmd_session_condense as _impl

    return _impl(args)


def _session_condense(args, invocation: _ServiceInvocation):
    from vibe.cli_session import _session_condense as _impl

    return _impl(args, invocation)


def cmd_session_queue_list(args):
    from vibe.cli_session import cmd_session_queue_list as _impl

    return _impl(args)


def cmd_session_queue_remove(args):
    from vibe.cli_session import cmd_session_queue_remove as _impl

    return _impl(args)


def _session_queue_remove(args, invocation: _ServiceInvocation):
    from vibe.cli_session import _session_queue_remove as _impl

    return _impl(args, invocation)


def _remote_hub_agent_reader():
    from vibe.cli_session import _remote_hub_agent_reader as _impl

    return _impl()


def _route_menu(backend: str, *, hub_agent_reader, help_command: str, provider: Optional[str] = None) -> dict:
    from vibe.cli_session import _route_menu as _impl

    return _impl(backend, hub_agent_reader=hub_agent_reader, help_command=help_command, provider=provider)


def _with_removed_entries(menu: dict) -> list[dict]:
    from vibe.cli_session import _with_removed_entries as _impl

    return _impl(menu)


def _menu_entry(menu: dict, model: Optional[str]) -> Optional[dict]:
    from vibe.cli_session import _menu_entry as _impl

    return _impl(menu, model)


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
    from vibe.cli_session import _check_session_route as _impl

    return _impl(
        menu,
        backend=backend,
        current=current,
        model=model,
        reasoning_effort=reasoning_effort,
        speed=speed,
        menu_command=menu_command,
        help_command=help_command,
    )


def cmd_session_models(args):
    from vibe.cli_session import cmd_session_models as _impl

    return _impl(args)


def cmd_session_update(args):
    from vibe.cli_session import cmd_session_update as _impl

    return _impl(args)


def _session_update(args, invocation: _ServiceInvocation):
    from vibe.cli_session import _session_update as _impl

    return _impl(args, invocation)


# ----- vault: secret management (design: docs/plans/vaults.md) -----
# The agent-facing CLI is value-free: it can find, request, approve/wait, and
# deliver existing vault material, but it never accepts plaintext secrets for create.


def _open_vault_engine(*, read_only: bool = False):
    from storage.db import create_sqlite_engine

    _ensure_cli_sqlite_state()
    return create_sqlite_engine(
        paths.get_sqlite_state_path(),
        read_only=read_only,
        synchronous_full=not read_only,
    )


def _vault_caller_metadata() -> dict[str, str]:
    context = caller_context_from_env()
    return context.to_metadata() if context is not None else {}


def _vault_cli_session_id(args, *, caller_env=None) -> str | None:
    session_id = (getattr(args, "session_id", None) or "").strip()
    if session_id:
        return session_id
    context = caller_context_from_env(caller_env)
    return _default_session_id_from_caller(context)


def _add_show_page_owner_arg(parser) -> None:
    owner = parser.add_mutually_exclusive_group()
    owner.add_argument("--session-id", help="Agent Session ID for the Show Page.")
    owner.add_argument("--topic", metavar="TOPIC", help="The Show Page of this topic of yours (top...) instead of your main chat's")


def _add_vault_topic_arg(parser) -> None:
    parser.add_argument("--topic", metavar="TOPIC", help="Show the card in this topic of yours (top...), not where the user spoke to you last")


def _card_topic(conn, session_id: str | None, named: str, caller: dict[str, str]) -> dict[str, str]:
    """The topic a partner's card stands in: the one it named, else the one its Owner spoke in last in this Turn.

    ``caller`` is who runs the command. Another Session, or a person in a terminal, knows nothing of that Turn.
    """
    from storage import rooms
    from storage.resource_access_service import resolve_resource_access_context

    reader = resolve_resource_access_context()
    if not named:
        own = session_id and caller.get("session_id") == session_id
        topic = rooms.card_topic_unnamed(conn, reader, session_id, caller.get("message_id")) if own else None
    elif (topic := rooms.card_topic(conn, reader, session_id, named)) is None:  # Before anybody is asked.
        raise TaskCliError(f"{named} is not an open topic of this Session", code="room_not_found")
    return {"topic": topic} if topic else {}


def _vault_card_topic(args, session_id: str | None) -> dict[str, str]:
    named = (getattr(args, "topic", None) or "").strip()
    if not named and not session_id:
        return {}
    engine = _open_vault_engine(read_only=True)
    try:
        with engine.connect() as conn:
            if not named:
                from storage.agent_session_rows import is_bot_session

                if not is_bot_session(conn, session_id):
                    return {}
            return _card_topic(conn, session_id, named, _vault_caller_metadata())
    finally:
        engine.dispose()


def _card_stands(request_id: str) -> str:
    """Where the user finds the card, told to a partner. Empty where there is nothing to tell."""
    from storage import vault_service

    try:
        engine = _open_vault_engine(read_only=True)
        try:
            with engine.connect() as conn:
                return _stands_in(vault_service.request_stands_in(conn, request_id))
        finally:
            engine.dispose()
    except Exception:  # The request stands. What goes wrong here never says otherwise.
        logger.debug("could not look up where a vault card stands", exc_info=True)
        return ""


def _stands_in(room: object) -> str:
    return f"The card stands in {room}." if room and isinstance(room, str) else ""


def _and_where(request_id: str, message: str) -> str:
    return f"{_card_stands(request_id)} {message}".strip()


def _vault_cli_requester(args) -> dict:
    requester = {"source": "agent-cli", "pid": os.getpid()}
    requester.update(_vault_caller_metadata())
    session_id = _vault_cli_session_id(args)
    if session_id:
        requester["session_id"] = session_id
    requester.update(_vault_card_topic(args, session_id))
    skill = (getattr(args, "skill", None) or "").strip()
    if skill:
        requester["skill"] = skill
    reason = (getattr(args, "reason", None) or "").strip()
    if reason:
        requester["reason"] = reason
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
    reason = (getattr(args, "reason", None) or "").strip()
    if reason:
        delivery["reason"] = reason
    return delivery


def _read_vault_cli_signing_context(args, *, help_command: str) -> Any:
    from storage import vault_signing_input

    raw = getattr(args, "signing_context_json", None)
    path = getattr(args, "signing_context_file", None)
    if raw is None and path is None:
        return None
    if raw is not None and path is not None:
        # The normal argparse path refuses this even for an empty literal,
        # before this function or any storage/file access can run.
        raise TaskCliError("signing-context input flags are mutually exclusive", code="invalid_signing_context", help_command=help_command)
    try:
        return vault_signing_input.read_context_file(path) if path is not None else vault_signing_input.decode_context_json(raw)
    except vault_signing_input.SigningInputError as exc:
        raise TaskCliError(str(exc), code="invalid_signing_context", help_command=help_command) from exc


def _vault_cli_signing_context(args, context: Any, *, digest: str | None, message_hex: str | None, help_command: str) -> dict | None:
    from vibe import api
    from storage import vault_bitcoin

    path = getattr(args, "signing_context_file", None)
    if getattr(args, "signing_context_json", None) is None and path is None:
        return None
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
    env_from_specs = list(getattr(args, "env_from", None) or [])
    normalized_env_from: list[str] = []
    for spec in env_from_specs:
        for part in str(spec).split(","):
            name = part.strip()
            if not name:
                continue
            if name not in normalized_env_from:
                normalized_env_from.append(name)
    tag_specs = _arg_list(args, "tag")
    skill_specs = _arg_list(args, "skill")
    selector_requested = bool(normalized_env_specs or normalized_env_from or tag_specs or skill_specs)
    selections: dict[str, str] = {}
    selector = {
        "env": normalized_env_specs,
        "env_from": normalized_env_from,
        "tags": tag_specs,
        "skills": skill_specs,
    }
    try:
        if delivery_mode != "inject":
            from vibe import vault_sources
            vault_sources.prepare_selection(engine, selector)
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
            hint="Check the --env, --env-from, --tag, or --skill selector, or ask the user to store/link the secret first.",
            help_command=help_command,
        )
    if not selections:
        raise TaskCliError(
            "at least one --env NAME, --env-from NAME, --tag TAG, or --skill SKILL is required",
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


def _source_selector_env_from(source_selector: dict | None) -> list[str]:
    if not isinstance(source_selector, dict):
        return []
    env_from = source_selector.get("env_from")
    if not isinstance(env_from, list):
        return []
    return [str(name) for name in env_from if isinstance(name, str) and name]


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
    row = _present_fields(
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
    if "onepassword" in secret:
        row.update(source=secret["source"], onepassword=secret["onepassword"], fields=secret["fields"],
                   default_field=secret["default_field"], field_types=secret["field_types"])
    return row


def cmd_vault_list(args):
    from vibe import vault_sources

    help_command = "vibe vault list --help"
    try:
        engine = _open_vault_engine(read_only=True)
        tags = _vault_tag_filters(args)
        query = _vault_query_arg(args, help_command=help_command)
        secrets = vault_sources.search(
            engine, query=query, open_writer=_open_vault_engine, load_fields=False, tags=tags,
            kind=getattr(args, "kind", None), protection=getattr(args, "protection", None),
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
    from vibe import vault_sources

    help_command = "vibe vault find --help"
    try:
        tags = _vault_tag_filters(args)
        query = _vault_query_arg(args, help_command=help_command)
        engine = _open_vault_engine(read_only=True)
        secrets = vault_sources.search(
            engine, query=query, open_writer=_open_vault_engine, load_fields=True, tags=tags,
            kind=getattr(args, "kind", None), protection=getattr(args, "protection", None),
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
            message=_and_where(request["id"], f"Waiting for the user to approve deleting {args.name} in Avibe. {followup}"),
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
        if isinstance(payload.get("description"), str):
            payload["description"] = cli_text.text(payload["description"], "--metadata-json")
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
        from vibe import vault_sources
        vault_sources.prepare(engine, [name])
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
            message=_and_where(request["id"], _vault_request_followup_message(
                args, request["id"], resolved_verb="approves or denies it")),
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
    create_replacement: bool = True,
) -> dict | None:
    from storage import vault_service

    first_request = None
    try:
        with engine.begin() as conn:
            vault_service.expire_grant(conn, grant_id, reason="grant-expired-agent-cache-missing")
            if create_replacement:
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
        if first_request is not None:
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
    requester.update(_vault_card_topic(args, session_id))
    reason = (getattr(args, "reason", None) or "").strip()
    if reason:
        requester["reason"] = reason
        delivery["reason"] = reason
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
        if env_exclude:
            _validate_protected_agent_env_names(env_exclude)
        from core.private_fs import PrivatePathError, ensure_private_directory

        runtime_dir = paths.get_runtime_dir()
        try:
            ensure_private_directory(runtime_dir, repair=True)
        except (OSError, PrivatePathError) as exc:
            raise TaskCliError("protected vault run stdio streaming requires private runtime directory", code="unsupported_platform") from exc
        self._tmpdir = Path(tempfile.mkdtemp(prefix="vault-run-", dir=str(runtime_dir)))
        self._tmpdir.chmod(0o700)
        self.stdout_path = self._tmpdir / "stdout"
        self.stderr_path = self._tmpdir / "stderr"
        self.stdin_path = self._tmpdir / "stdin"
        self.env_path = self._tmpdir / "env.json"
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
        self._output_stop = threading.Event()
        stdout_fd = self._dup_output_fd(stdout)
        try:
            stderr_fd = self._dup_output_fd(stderr)
        except Exception:
            if stdout_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(stdout_fd)
            raise
        env = os.environ if env is None else env
        self._env_thread = threading.Thread(
            target=self._write_env_fifo,
            args=(self.env_path, _bridge_env_payload(env, exclude=env_exclude), self._env_stop),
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
            threading.Thread(
                target=self._copy_fifo,
                args=(self.stdout_path, stdout, stdout_fd, self._output_stop),
                daemon=True,
            ),
            threading.Thread(
                target=self._copy_fifo,
                args=(self.stderr_path, stderr, stderr_fd, self._output_stop),
                daemon=True,
            ),
        ]
        for thread in self._threads:
            thread.start()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        fast = exc_type is not None and issubclass(exc_type, (_VaultRunInterrupted, KeyboardInterrupt))
        self.close(fast=fast)

    def close(self, *, fast: bool = False) -> None:
        if fast:
            self._output_stop.set()
        for fd in self._keeper_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._keeper_fds.clear()
        self._stdin_stop.set()
        self._env_stop.set()
        if not fast:
            for thread in self._threads:
                thread.join(timeout=2)
            self._output_stop.set()
            self._stdin_thread.join(timeout=2)
            self._env_thread.join(timeout=2)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    @staticmethod
    def _dup_output_fd(target) -> int | None:
        """Duplicate a real OS fd for raw output writes so daemon threads never lock BufferedWriter."""
        fileno = getattr(target, "fileno", None)
        if fileno is None:
            return None
        try:
            raw_fd = fileno()
            if type(raw_fd) is not int or raw_fd < 0:
                return None
            flush = getattr(target, "flush", None)
            if flush is not None:
                flush()
            return os.dup(raw_fd)
        except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
            return None

    @staticmethod
    def _write_output_fd(target_fd: int, data: bytes, stop_event: threading.Event) -> None:
        view = memoryview(data)
        poller = select_module.poll() if hasattr(select_module, "poll") else None
        if poller is not None:
            poller.register(target_fd, select_module.POLLOUT)
        while view:
            if stop_event.is_set():
                return
            if poller is not None:
                try:
                    ready = poller.poll(50)
                except OSError:
                    ready = [(target_fd, select_module.POLLOUT)]
                if not ready:
                    continue
            try:
                written = os.write(target_fd, view[:4096])
            except InterruptedError:
                continue
            if written <= 0:
                return
            view = view[written:]

    @staticmethod
    def _copy_fifo(path: Path, target, target_fd: int | None, stop_event: threading.Event) -> None:
        try:
            with path.open("rb", buffering=0) as source:
                source_fd = source.fileno()
                poller = select_module.poll() if hasattr(select_module, "poll") else None
                if poller is not None:
                    poller.register(source_fd, select_module.POLLIN)
                while not stop_event.is_set():
                    if poller is not None:
                        try:
                            ready = poller.poll(50)
                        except OSError:
                            ready = [(source_fd, select_module.POLLIN)]
                        if not ready:
                            continue
                    try:
                        chunk = os.read(source_fd, 4096)
                    except InterruptedError:
                        continue
                    if not chunk:
                        break
                    if target_fd is not None:
                        _AgentRunOutputBridge._write_output_fd(target_fd, chunk, stop_event)
                    else:
                        target.write(chunk)
                        target.flush()
        except OSError:
            return
        finally:
            if target_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(target_fd)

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
        flags = os.O_WRONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        while not stop_event.is_set():
            try:
                fd = os.open(path, flags)
            except OSError as exc:
                if exc.errno in {errno.ENXIO, errno.ENOENT}:
                    time.sleep(0.01)
                    continue
                return None
            try:
                st = os.fstat(fd)
                if not stat.S_ISFIFO(st.st_mode):
                    os.close(fd)
                    return None
                if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
                    os.close(fd)
                    return None
            except OSError:
                try:
                    os.close(fd)
                except OSError:
                    pass
                return None
            return fd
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


def _bridge_env_payload(env: Mapping[str, str], *, exclude: set[str] | None = None) -> bytes:
    excluded = exclude or set()
    filtered: dict[str, str] = {}
    for name, value in env.items():
        if name in excluded:
            continue
        if not _is_shell_env_name(name) or "\x00" in value:
            continue
        try:
            name.encode("utf-8")
            value.encode("utf-8")
        except UnicodeEncodeError:
            continue
        filtered[name] = value
    return json.dumps({"v": 1, "env": filtered}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


_PROTECTED_AGENT_DISALLOWED_ENV_NAMES = frozenset({
    "__PYVENV_LAUNCHER__",
    "__CF_USER_TEXT_ENCODING",
    "LC_CTYPE",
    "LC_ALL",
    "LANG",
})
_PROTECTED_AGENT_DISALLOWED_ENV_PREFIXES = (
    "PYTHON",
    "DYLD_",
    "LD_",
)


def _is_protected_agent_disallowed_env_name(name: str) -> bool:
    return (
        name in _PROTECTED_AGENT_DISALLOWED_ENV_NAMES
        or name.startswith(_PROTECTED_AGENT_DISALLOWED_ENV_PREFIXES)
    )


def _validate_protected_agent_env_names(
    env_names: Iterable[str],
    *,
    help_command: str = "vibe vault run --help",
) -> None:
    bad = sorted(name for name in set(env_names) if _is_protected_agent_disallowed_env_name(name))
    if bad:
        joined = ", ".join(repr(name) for name in bad)
        raise TaskCliError(
            f"env var alias {joined} cannot be used with protected 'vibe vault run' because the runtime or interpreter reserves or modifies it at startup",
            code="unsupported_env_alias",
            hint="Rename the --env alias (for example --env MY_SECRET=SECRET_NAME).",
            help_command=help_command,
        )


def _trampoline_python_executable() -> str:
    """Resolve the actual running Python binary without trusting PYTHONEXECUTABLE."""
    candidate: str | None = None
    if sys.platform == "darwin":
        import ctypes

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        libc._NSGetExecutablePath.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint32)]
        libc._NSGetExecutablePath.restype = ctypes.c_int
        size = ctypes.c_uint32(1024)
        buf = ctypes.create_string_buffer(size.value)
        rc = libc._NSGetExecutablePath(buf, ctypes.byref(size))
        if rc == -1:
            buf = ctypes.create_string_buffer(size.value)
            rc = libc._NSGetExecutablePath(buf, ctypes.byref(size))
        if rc != 0:
            raise TaskCliError(
                "failed to resolve the current Python executable path for protected vault run",
                code="vault_bridge_error",
            )
        candidate = os.path.realpath(os.fsdecode(buf.value))
    elif sys.platform.startswith("linux"):
        try:
            candidate = os.path.realpath("/proc/self/exe")
        except OSError as exc:
            raise TaskCliError(
                f"failed to resolve /proc/self/exe for protected vault run: {exc}",
                code="vault_bridge_error",
            ) from exc
    else:
        if os.environ.get("PYTHONEXECUTABLE"):
            raise TaskCliError(
                "PYTHONEXECUTABLE is not allowed with protected 'vibe vault run'",
                code="vault_bridge_error",
            )
        base = getattr(sys, "_base_executable", None) or sys.executable
        candidate = os.path.realpath(base) if base else None

    if (
        not candidate
        or not os.path.isabs(candidate)
        or not os.path.isfile(candidate)
        or not os.access(candidate, os.X_OK)
    ):
        raise TaskCliError(
            "failed to locate an executable Python interpreter for protected vault run",
            code="vault_bridge_error",
        )
    return candidate


_AGENT_RUN_TRAMPOLINE = (
    "import fcntl, json, os, signal, stat, sys\n"
    "out_p, err_p, in_p, env_p, keep_p, cwd = sys.argv[1:7]\n"
    "child_argv = sys.argv[7:]\n"
    "if not child_argv:\n"
    "    sys.exit(125)\n"
    "uid = os.geteuid() if hasattr(os, 'geteuid') else None\n"
    "nf = getattr(os, 'O_NOFOLLOW', 0)\n"
    "def _open_checked(path, flags, expect_fifo):\n"
    "    try:\n"
    "        fd = os.open(path, flags | nf)\n"
    "    except OSError:\n"
    "        sys.exit(125)\n"
    "    try:\n"
    "        st = os.fstat(fd)\n"
    "        ok = stat.S_ISFIFO(st.st_mode) if expect_fifo else stat.S_ISREG(st.st_mode)\n"
    "        if not ok or (uid is not None and st.st_uid != uid):\n"
    "            os.close(fd)\n"
    "            sys.exit(125)\n"
    "        return fd\n"
    "    except Exception:\n"
    "        try:\n"
    "            os.close(fd)\n"
    "        except OSError:\n"
    "            pass\n"
    "        sys.exit(125)\n"
    "def _above_stdio(fd):\n"
    "    if fd <= 2:\n"
    "        moved = fcntl.fcntl(fd, fcntl.F_DUPFD, 3)\n"
    "        os.close(fd)\n"
    "        return moved\n"
    "    return fd\n"
    "in_fd = _above_stdio(_open_checked(in_p, os.O_RDONLY, True))\n"
    "out_fd = _above_stdio(_open_checked(out_p, os.O_WRONLY, True))\n"
    "err_fd = _above_stdio(_open_checked(err_p, os.O_WRONLY, True))\n"
    "os.dup2(in_fd, 0)\n"
    "os.dup2(out_fd, 1)\n"
    "os.dup2(err_fd, 2)\n"
    "for fd in (in_fd, out_fd, err_fd):\n"
    "    os.close(fd)\n"
    "keep_fd = _open_checked(keep_p, os.O_RDONLY, False)\n"
    "with os.fdopen(keep_fd, 'r', encoding='utf-8') as kf:\n"
    "    keep_names = {line.strip() for line in kf if line.strip()}\n"
    "kept = {}\n"
    "for name in keep_names:\n"
    "    if name not in os.environ:\n"
    "        sys.exit(125)\n"
    "    kept[name] = os.environ[name]\n"
    "env_fd = _open_checked(env_p, os.O_RDONLY, True)\n"
    "with os.fdopen(env_fd, 'rb') as ef:\n"
    "    raw = ef.read()\n"
    "try:\n"
    "    payload = json.loads(raw.decode('utf-8'))\n"
    "except Exception:\n"
    "    sys.exit(125)\n"
    "if not isinstance(payload, dict) or payload.get('v') != 1 or not isinstance(payload.get('env'), dict):\n"
    "    sys.exit(125)\n"
    "new_env = {}\n"
    "for k, v in payload['env'].items():\n"
    "    if not isinstance(k, str) or not isinstance(v, str) or not k or '=' in k or '\\x00' in k or '\\x00' in v:\n"
    "        sys.exit(125)\n"
    "    if k not in keep_names:\n"
    "        new_env[k] = v\n"
    "new_env.update(kept)\n"
    "for sig_name in ('SIGPIPE', 'SIGXFZ', 'SIGXFSZ'):\n"
    "    sig = getattr(signal, sig_name, None)\n"
    "    if sig is not None:\n"
    "        signal.signal(sig, signal.SIG_DFL)\n"
    "try:\n"
    "    os.chdir(cwd)\n"
    "except OSError:\n"
    "    sys.exit(125)\n"
    "try:\n"
    "    os.execvpe(child_argv[0], child_argv, new_env)\n"
    "except FileNotFoundError:\n"
    "    sys.exit(127)\n"
    "except OSError:\n"
    "    sys.exit(126)\n"
)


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
    """Preserve the invoking cwd and caller environment when a resident agent executes the child.

    The current avault agent frame has no cwd field. Wrap the command in an
    isolated Python trampoline (`<resolved-python> -I -S -B -c ...`) so the
    long-lived agent executes the requested argv with the caller's environment
    (streamed as JSON over a private FIFO) and the delivered secret values,
    without shell parsing, `eval`, site hooks, or PATH-resolved helper binaries.
    """

    python_exe = _trampoline_python_executable()
    child_argv = list(command_argv)
    if child_argv:
        executable = child_argv[0]
        has_path_separator = os.sep in executable or (os.altsep is not None and os.altsep in executable)
        if not has_path_separator and (resolved := shutil.which(executable)):
            child_argv[0] = resolved
    if stdout_path and stderr_path and stdin_path and env_path and keep_env_path:
        return [
            python_exe,
            "-I",
            "-S",
            "-B",
            "-c",
            _AGENT_RUN_TRAMPOLINE,
            stdout_path,
            stderr_path,
            stdin_path,
            env_path,
            keep_env_path,
            cwd or os.getcwd(),
            *child_argv,
        ]
    return [
        python_exe,
        "-I",
        "-S",
        "-B",
        "-c",
        (
            "import os, signal, sys\n"
            "for sig_name in ('SIGPIPE', 'SIGXFZ', 'SIGXFSZ'):\n"
            "    sig = getattr(signal, sig_name, None)\n"
            "    if sig is not None:\n"
            "        signal.signal(sig, signal.SIG_DFL)\n"
            "try:\n"
            "    os.chdir(sys.argv[1])\n"
            "except OSError:\n"
            "    sys.exit(125)\n"
            "try:\n"
            "    os.execvp(sys.argv[2], sys.argv[2:])\n"
            "except FileNotFoundError:\n"
            "    sys.exit(127)\n"
            "except OSError:\n"
            "    sys.exit(126)\n"
        ),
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


def _record_is_totp(metas: dict[str, dict], captures: dict[str, CapturedDelivery], record: str) -> bool:
    from storage import vault_service

    meta = metas.get(_record_secret_name(record))
    captured = captures.get(record)
    if not isinstance(meta, dict) or captured is None:
        return False
    return vault_service.field_type_for(meta, captured.identity.field) == "totp"


def _resolve_vault_run_delivery(
    engine,
    mapping: dict[str, str],
    command_argv: list[str],
    *,
    args=None,
    source_selector: dict | None = None,
    temporary_pins: dict[str, DeliveryIdentity] | None = None,
    committed_one_shot_grants: list[dict] | None = None,
    signal_guard: "_VaultRunSignalGuard | None" = None,
    grant_id: str | None = None,
):
    from storage import vault_service

    help_command = "vibe vault run --help"
    requester, delivery, session_id = _vault_cli_delivery_context(args, mode="run", command=shlex.join(command_argv))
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
    if protected_names:
        _validate_protected_agent_env_names(mapping.keys(), help_command=help_command)
    standard_approval_error: TaskCliError | None = None
    approval_request_to_publish: dict | None = None
    if metas and not protected_names:
        committed_standard_one_shot: list[dict] | None = None
        bound_standard_grant_matched = False
        with (signal_guard.critical() if signal_guard is not None else contextlib.nullcontext()):
            with _vault_delivery_transaction(engine, captures) as conn:
                standard_names = list(dict.fromkeys(_record_secret_name(record) for record in mapping.values()))
                approval_names = _always_ask_names(metas, standard_names)
                common_grant = vault_service.find_active_grant_for_secrets(
                    conn,
                    approval_names or standard_names,
                    session_id=session_id,
                    purpose="run",
                    grant_id=grant_id,
                    reserve_one_shot=True,
                )
                if grant_id is not None:
                    if common_grant is None:
                        raise _grant_unavailable_error(grant_id, purpose="run", help_command=help_command)
                    bound_standard_grant_matched = True
                    committed_standard_one_shot = [common_grant] if common_grant.get("one_shot") is True else []
                elif isinstance(common_grant, dict) and common_grant.get("one_shot") is True:
                    committed_standard_one_shot = [common_grant]
                elif approval_names and _source_selector_tags(source_selector):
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
            if bound_standard_grant_matched or committed_standard_one_shot is not None:
                resolved_standard_one_shot = committed_standard_one_shot or []
                if committed_one_shot_grants is not None:
                    committed_one_shot_grants.extend(resolved_standard_one_shot)
                return None, resolved_standard_one_shot, [
                    {
                        "name": record,
                        "env": env_name,
                        "envelope": captures[record].envelope,
                        "tier": "standard",
                        **({"totp": True} if _record_is_totp(metas, captures, record) else {}),
                    }
                    for env_name, record in mapping.items()
                ], audit_identities
        if standard_approval_error is not None:
            _publish_cli_vaults_updated(scope="request", request=approval_request_to_publish)
            raise standard_approval_error
    secrets = []
    grant: dict | None = None
    one_shot_grants: list[dict] = []
    approval_error: TaskCliError | None = None
    resolved_by_name: dict[str, dict] = {}
    with (signal_guard.critical() if signal_guard is not None else contextlib.nullcontext()):
        with _vault_delivery_transaction(engine, captures) as conn:
            if protected_names:
                needs_selector_set = _needs_protected_selector_set(protected_names, source_selector)
                selector_standard_names = [
                    name
                    for name in dict.fromkeys(_record_secret_name(record) for record in mapping.values())
                    if name not in protected_names and str(metas[name].get("protection") or "standard") == "standard"
                ]
                selector_standard_approval_names = _always_ask_names(metas, selector_standard_names)
                if grant_id is not None:
                    required_grant_names = list(dict.fromkeys([*protected_names, *selector_standard_approval_names]))
                    grant = vault_service.find_active_grant_for_secrets(
                        conn,
                        required_grant_names,
                        session_id=session_id,
                        purpose="run",
                        grant_id=grant_id,
                        reserve_one_shot=True,
                    )
                    if grant is None:
                        reason = vault_service.grant_unavailable_reason(
                            conn,
                            grant_id,
                            secret_names=required_grant_names,
                            session_id=session_id,
                            purpose="run",
                        )
                        raise _grant_unavailable_error(
                            grant_id,
                            purpose="run",
                            help_command=help_command,
                            reason=reason,
                        )
                    if grant.get("one_shot") is True:
                        one_shot_grants.append(grant)
                    for standard_name in selector_standard_approval_names:
                        resolved_by_name[standard_name] = {
                            "status": "standard",
                            "secret": metas[standard_name],
                            "grant": None,
                        }
                else:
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
                            if needs_selector_set or _source_selector_env_from(source_selector):
                                request_delivery["protected_secret_names"] = protected_names
                            req = vault_service.create_access_request(
                                conn,
                                None if needs_selector_set else protected_names[0],
                                source_selector=source_selector
                                if (needs_selector_set or _source_selector_env_from(source_selector))
                                else None,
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
                            **({"totp": True} if _record_is_totp(metas, captures, record) else {}),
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
                        create_request=(grant_id is None),
                        grant_id=grant_id,
                        require_grant_for_standard=(grant_id is not None and not protected_names),
                        reserve_one_shot=True,
                    )
                    resolved_by_name[vault_name] = resolved
                if resolved["status"] == "grant_unavailable":
                    raise _grant_unavailable_error(
                        grant_id or "",
                        purpose="run",
                        help_command=help_command,
                        reason=resolved.get("reason"),
                    )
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
                        **({"totp": True} if _record_is_totp(metas, captures, record) else {}),
                    }
                    secrets.append(item)
                    continue
                if resolved["status"] == "agent_delivery_ready":
                    raise TaskCliError("protected vault run requires one grant covering the protected selector set", code="mixed_grants")
                raise TaskCliError(f"unsupported vault access status: {resolved['status']}", code="vault_access_error")
            if approval_error is not None and one_shot_grants:
                # Release any earlier reservations in this same transaction so
                # the approval request commits without holding reservations
                # across the blocking notification call.
                for reserved_grant in _unique_one_shot_grants(one_shot_grants):
                    with contextlib.suppress(
                        vault_service.GrantNotActiveError,
                        vault_service.GrantNotFoundError,
                        vault_service.InvalidGrantError,
                    ):
                        vault_service.release_one_shot_reservation(conn, str(reserved_grant["id"]))
                one_shot_grants.clear()
        if approval_error is None and committed_one_shot_grants is not None:
            committed_one_shot_grants.extend(one_shot_grants)
    if approval_error is not None:
        _publish_cli_vaults_updated(scope="request", request=approval_request_to_publish)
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
    grant_id: str | None = None,
    help_command: str | None = None,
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
            create_request=(grant_id is None),
            grant_id=grant_id,
            reserve_one_shot=True,
        )
        captured = (
            vault_service.capture_deliveries(conn, [name], delivery_mode=purpose)[0]
            if resolved["status"] in {"standard", "agent_delivery_ready"} else None
        )
    if resolved["status"] == "grant_unavailable":
        raise _grant_unavailable_error(
            grant_id or "",
            purpose=purpose,
            help_command=help_command or f"vibe vault {purpose} --help",
            reason=resolved.get("reason"),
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
    grant_id: str | None = None,
):
    from storage import vault_service

    help_command = "vibe vault inject --help"
    requester, delivery, session_id = _vault_cli_delivery_context(
        args,
        mode="inject",
        path=path,
        format=fmt,
        command=vault_service.format_inject_command(path, fmt),
    )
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
                grant_id=grant_id,
                reserve_one_shot=True,
            )
            if common_grant is not None:
                return common_grant, [common_grant] if common_grant.get("one_shot") is True else [], [
                    {
                        "name": record,
                        "key": env_name,
                        "envelope": captures[record].envelope,
                        "tier": "protected",
                        **({"totp": True} if _record_is_totp(metas, captures, record) else {}),
                    }
                    for env_name, record in mapping.items()
                ], audit_identities
            if grant_id is not None:
                reason = vault_service.grant_unavailable_reason(
                    conn,
                    grant_id,
                    secret_names=secret_names,
                    session_id=session_id,
                    purpose="inject",
                )
                raise _grant_unavailable_error(
                    grant_id,
                    purpose="inject",
                    help_command=help_command,
                    reason=reason,
                )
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
                    **({"totp": True} if _record_is_totp(metas, captures, record) else {}),
                }
                for env_name, record in mapping.items()
            ]
            common_grant = vault_service.find_active_grant_for_secrets(
                conn,
                approval_names or secret_names,
                session_id=session_id,
                purpose="inject",
                grant_id=grant_id,
                reserve_one_shot=True,
            )
            if grant_id is not None:
                if common_grant is None:
                    raise _grant_unavailable_error(grant_id, purpose="inject", help_command=help_command)
                return None, ([common_grant] if common_grant.get("one_shot") is True else []), standard_secrets, audit_identities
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
                            **({"totp": True} if _record_is_totp(metas, captures, record) else {}),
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
                            **({"totp": True} if _record_is_totp(metas, captures, record) else {}),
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


class _VaultRunInterrupted(BaseException):
    """Signal-driven interruption of ``vibe vault run`` (130 for SIGINT, 143 for SIGTERM)."""

    def __init__(self, exit_code: int) -> None:
        super().__init__(f"vault run interrupted (exit {exit_code})")
        self.exit_code = exit_code


class _VaultRunSignalGuard:
    """Latch SIGINT/SIGTERM for ``vibe vault run`` and keep teardown/finalization atomic."""

    def __init__(self) -> None:
        self._saved: list[tuple[int, Any]] = []
        self._critical_depth = 0
        self.interrupted_code: int | None = None
        self.termination_requested = False

    def __enter__(self) -> "_VaultRunSignalGuard":
        if threading.current_thread() is not threading.main_thread():
            return self
        sigint = getattr(signal, "SIGINT", None)
        sigterm = getattr(signal, "SIGTERM", None)

        def _on_signal(signum, _frame):
            code = 130 if sigint is not None and signum == sigint else 143
            if self.interrupted_code is None:
                self.interrupted_code = code
            if signum == sigterm:
                # Escalate a foreground wait without unwinding settlement or
                # replacing the status of the first interrupt.
                self.termination_requested = True
            if self._critical_depth > 0:
                return
            # Latch and suppress any subsequent interrupts immediately from the
            # first signal through socket unwind, bridge teardown, and grant
            # cleanup until __exit__ restores prior handlers.
            self._critical_depth = 1
            raise _VaultRunInterrupted(self.interrupted_code)

        for sig in (sigint, sigterm):
            if sig is None:
                continue
            prev = signal.getsignal(sig)
            if prev == signal.SIG_IGN:
                continue
            self._saved.append((sig, prev))
            signal.signal(sig, _on_signal)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        for sig, prev in reversed(self._saved):
            with contextlib.suppress(OSError, ValueError):
                signal.signal(sig, prev)
        self._saved.clear()

    @contextlib.contextmanager
    def critical(self, *, raise_on_exit: bool = True):
        self._critical_depth += 1
        try:
            yield
        finally:
            self._critical_depth -= 1
            if raise_on_exit and self._critical_depth == 0 and self.interrupted_code is not None:
                code = self.interrupted_code
                self._critical_depth = 1
                raise _VaultRunInterrupted(code)


def cmd_vault_run(args):
    from storage import vault_service
    from vibe import api

    help_command = "vibe vault run --help"
    engine = None
    one_shot_grants: list[dict] = []
    handoff_started = False
    requested_grant_id: str | None = None
    standalone: subprocess.Popen | None = None

    def _spawn_standalone(*args, **kwargs) -> subprocess.Popen:
        # Latch signals until we own the handle, not through the blocking
        # envelope write or wait. A second signal cannot interrupt cleanup.
        nonlocal standalone
        with signal_guard.critical():
            standalone = subprocess.Popen(*args, **kwargs)
        return standalone

    def _stop_standalone(sig: int = signal.SIGTERM) -> bool:
        """Retire the handle before reporting errors or settling a handoff."""
        nonlocal standalone
        proc, standalone = standalone, None
        if proc is None:
            return False
        from core.process_isolation import interrupt_foreground_process

        # Don't let a cleanup failure derail settlement or expose argv.
        with contextlib.suppress(Exception):
            interrupt_foreground_process(proc, sig, terminate_requested=lambda: signal_guard.termination_requested)
        if proc.returncode is not None and proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        return True

    def _record_delivery(code: int) -> None:
        # A nonzero standalone status can also be avault's own pre-spawn
        # error. Don't count an ambiguous use in temporary history.
        confirmed = [identity for identity in audit_identities
                     if identity.expires_at is None or grant is not None or code == 0]
        try:
            with engine.begin() as conn:
                vault_service.record_deliveries(
                    conn, confirmed, requester={"source": "cli", "pid": os.getpid()}, mode="run"
                )
        except Exception:
            pass

    def _take_one_shot_grants() -> list[dict]:
        """Retire local reservation ownership exactly once inside a critical section."""
        if not one_shot_grants:
            return []
        taken = list(one_shot_grants)
        one_shot_grants.clear()
        return taken

    with _VaultRunSignalGuard() as signal_guard:
        try:
            try:
                requested_grant_id = _normalize_vault_grant_id(getattr(args, "grant_id", None), help_command=help_command)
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
                    one_shot_grants.clear()
                    try:
                        grant, resolved_one_shot, secrets, audit_identities = _resolve_vault_run_delivery(
                            engine,
                            mapping,
                            command_argv,
                            args=args,
                            source_selector=source_selector,
                            temporary_pins=temporary_pins,
                            committed_one_shot_grants=one_shot_grants,
                            signal_guard=signal_guard,
                            grant_id=requested_grant_id,
                        )
                        if not one_shot_grants and resolved_one_shot:
                            one_shot_grants.extend(resolved_one_shot)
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
            try:
                from vibe import vault_sources
                if os.name == "nt" and vault_sources.has_sources(secrets):
                    # Windows has no resident agent or Unix FIFOs. The one-shot
                    # client runs the original argv in this job, preserving
                    # all three streams and using separate pipes for control.
                    if grant is not None or any(s.get("tier") == "protected" for s in secrets):
                        raise vault_service.SourceError("wrong_kind", operation="deliver.run")
                    _validate_protected_agent_env_names((s["env"] for s in secrets), help_command=help_command)
                    _check_vault_temporary_handoff(engine, audit_identities, mode="run")
                    handoff_started = True
                    result = api.avault_agent_deliver_run(grant_id=None, secrets=secrets, command=command_argv)
                    exit_code = int(result["exit_code"])
                    delivered = True
                elif grant is not None or vault_sources.has_sources(secrets):
                    secret_env_names = {str(secret["env"]) for secret in secrets if secret.get("env")}
                    _validate_protected_agent_env_names(secret_env_names, help_command=help_command)
                    with _AgentRunOutputBridge(
                        sys.stdout.buffer,
                        sys.stderr.buffer,
                        env_exclude=secret_env_names,
                    ) as output_bridge:
                        agent_command = _agent_run_command(
                            command_argv,
                            stdout_path=str(output_bridge.stdout_path),
                            stderr_path=str(output_bridge.stderr_path),
                            stdin_path=str(output_bridge.stdin_path),
                            env_path=str(output_bridge.env_path),
                            keep_env_path=str(output_bridge.keep_env_path),
                        )
                        _check_vault_temporary_handoff(engine, audit_identities, mode="run")
                        handoff_started = True
                        result = api.avault_agent_deliver_run(
                            grant_id=grant["id"] if grant else None,
                            secrets=secrets,
                            context={"session_id": grant.get("session_id"), "purpose": "run"} if grant else None,
                            command=agent_command,
                        )
                    exit_code = int(result["exit_code"])
                    delivered = True
                else:
                    _check_vault_temporary_handoff(engine, audit_identities, mode="run")
                    handoff_started = True
                    exit_code, delivered = _run_delivery_result(
                        api.avault_deliver_run(secrets, command_argv, spawn=_spawn_standalone)
                    )
            except vault_service.SecretExpiredError as exc:
                with signal_guard.critical(raise_on_exit=False):
                    _release_one_shot_reservations(engine, _take_one_shot_grants())
                _print_task_error(_vault_expired_error(engine, exc, help_command=help_command))
                return 1
            except vault_service.SecretNotFoundError as exc:
                with signal_guard.critical(raise_on_exit=False):
                    _release_one_shot_reservations(engine, _take_one_shot_grants())
                _print_task_error(TaskCliError(f"secret '{exc}' not found", code="secret_not_found", help_command=help_command))
                return 1
            except TaskCliError as exc:
                with signal_guard.critical(raise_on_exit=False):
                    _stop_standalone()
                    grants_to_finalize = _take_one_shot_grants()
                    if handoff_started:
                        _consume_after_possible_use(grants_to_finalize, reason="vault-run-one-shot", engine=engine)
                    else:
                        _release_one_shot_reservations(engine, grants_to_finalize)
                _print_task_error(exc)
                return 1
            except api.AvaultError as exc:
                with signal_guard.critical(raise_on_exit=False):
                    _stop_standalone()
                    grants_to_finalize = _take_one_shot_grants()
                    if (
                        grant is not None
                        and _agent_missing_grant(exc)
                        and (requested_grant_id is None or isinstance(exc, api.AvaultPreHandoffError))
                    ):
                        _release_one_shot_reservations(
                            engine,
                            [one_shot_grant for one_shot_grant in grants_to_finalize if one_shot_grant.get("id") != grant.get("id")],
                        )
                        requester, delivery, _session_id = _vault_cli_delivery_context(args, mode="run", command=shlex.join(command_argv))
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
                        if requested_grant_id is not None:
                            _expire_agent_grant_after_missing(
                                engine,
                                grant["id"],
                                protected_names or sorted(set(mapping.values())),
                                requester=requester,
                                delivery=delivery,
                                purpose="run",
                                create_replacement=False,
                            )
                            _print_task_error(
                                _grant_unavailable_error(requested_grant_id, purpose="run", help_command=help_command)
                            )
                            return 1
                        replacement = _expire_agent_grant_after_missing(
                            engine,
                            grant["id"],
                            protected_names or sorted(set(mapping.values())),
                            requester=requester,
                            delivery=delivery,
                            purpose="run",
                        )
                        details = (
                            {"request_id": replacement.get("id")}
                            if isinstance(replacement, dict) and replacement.get("id")
                            else None
                        )
                        _print_task_error(
                            TaskCliError(
                                "protected grant expired; approve the request again",
                                code="approval_required",
                                details=details,
                                help_command=help_command,
                            )
                        )
                        return 1
                    _finish_one_shot_after_avault_error(engine, grants_to_finalize, exc, reason="vault-run-one-shot")
                _print_task_error(_avault_cli_error(exc, f"avault deliver failed: {exc}", help_command=help_command))
                return 1
            except Exception as exc:
                with signal_guard.critical(raise_on_exit=False):
                    _stop_standalone()
                    grants_to_finalize = _take_one_shot_grants()
                    if handoff_started:
                        _consume_after_possible_use(grants_to_finalize, reason="vault-run-one-shot", engine=engine)
                    else:
                        _release_one_shot_reservations(engine, grants_to_finalize)
                _print_task_error(exc, help_command=help_command)
                return 1
            with signal_guard.critical(raise_on_exit=False):
                grants_to_finalize = _take_one_shot_grants()
                if delivered:
                    _consume_after_possible_use(grants_to_finalize, reason="vault-run-one-shot", engine=engine)
                    _record_delivery(exit_code)
                else:
                    _release_one_shot_reservations(engine, grants_to_finalize)
                standalone = None
            return exit_code
        except (_VaultRunInterrupted, KeyboardInterrupt) as exc:
            exit_code = exc.exit_code if isinstance(exc, _VaultRunInterrupted) else 130
            with signal_guard.critical(raise_on_exit=False):
                interrupted_handoff = _stop_standalone(signal.SIGINT if exit_code == 130 else signal.SIGTERM)
                grants_to_finalize = _take_one_shot_grants()
                if engine is not None and grants_to_finalize:
                    if handoff_started:
                        _consume_after_possible_use(grants_to_finalize, reason="vault-run-one-shot", engine=engine)
                    else:
                        _release_one_shot_reservations(engine, grants_to_finalize)
                if interrupted_handoff:
                    _record_delivery(exit_code)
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


def _print_vault_approval_wait_notice(request_id: str, *, timeout: float, operation: str, stands: str = "") -> None:
    print(
        f"Waiting for Vault approval in the browser for {operation} "
        f"(request {request_id}, timeout {timeout:g}s)... {stands}".rstrip(),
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
        _print_vault_approval_wait_notice(request_id, timeout=timeout, operation=operation, stands=_card_stands(request_id))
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


_VAULT_REQUEST_LISTING_WORDS = frozenset({"list", "ls", "requests", "pending", "status"})


def cmd_vault_request(args):
    from storage import vault_crypto, vault_service

    help_command = "vibe vault request --help"
    try:
        name = args.name
        if isinstance(name, str) and name.strip().lower() in _VAULT_REQUEST_LISTING_WORDS:
            raise TaskCliError(
                f"'vibe vault request' creates a secure-input card for a missing secret; it does not list requests (refused {name!r})",
                code="invalid_name",
                hint=(
                    "To inspect pending Vault requests, query vault_requests via `vibe data query`. "
                    "To inspect one request ID, run `vibe vault await <request_id>`. "
                    "To list stored secrets, run `vibe vault list`."
                ),
                example=(
                    'vibe data query --sql "SELECT id, request_type, secret_name, status, created_at '
                    "FROM vault_requests WHERE status='pending'\" --format text"
                ),
                help_command=help_command,
            )
        if not vault_crypto.is_valid_secret_name(name):
            raise TaskCliError(f"invalid secret name: {name!r} (use ^[A-Za-z_][A-Za-z0-9_]*$)", code="invalid_name", help_command=help_command)
        spec = _load_vault_request_spec(args, help_command=help_command)
        description = spec.get("description") if spec else None
        if isinstance(description, str) and cli_text.SURROGATE.search(description):
            vault_service.normalize_provision_spec(spec)  # Reject secret material before repairing any text.
            path = getattr(args, "spec", None)
            source = "stdin" if path in ("-", "/dev/stdin") else "--spec" if path else "--spec-json"
            spec["description"] = cli_text.text(description, source)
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
            if stands := _card_stands(req["id"]):
                print(stands, file=sys.stderr, flush=True)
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
            message=_and_where(req["id"], _vault_request_pending_message(
                name,
                req,
                has_spec=bool(spec),
                callback_enabled=not _vault_callback_disabled(args) and bool(_vault_cli_session_id(args)),
            )),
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
    from storage import vault_arbitrary, vault_crypto, vault_protected_hd, vault_service, vault_solana

    help_command = "vibe vault sign --help"
    name = getattr(args, "name", "")
    try:
        if not vault_crypto.is_valid_secret_name(name):
            raise TaskCliError(f"invalid secret name: {name!r} (use ^[A-Za-z_][A-Za-z0-9_]*$)", code="invalid_name", help_command=help_command)
        selection = {
            key: value for key in ("chain", "account", "address_type")
            if (value := getattr(args, key, None)) is not None
        }
        if "chain" not in selection and getattr(args, "form", None) in ("bip322", "bip137"):
            # An ordinary key has every address; here it says which one the message is signed for.
            selection.pop("address_type", None)
        derivation = api._sign_derivation_from_payload(selection)

        def compressed_public_key() -> str:
            with _open_vault_engine().connect() as conn:
                chosen = derivation
                if chosen is not None and vault_service.get_secret_meta(conn, name).get("protection") == "protected":
                    chosen = vault_protected_hd.selection(chosen, intake=True)
                return vault_service.require_compressed_signing_public_key(
                    vault_service.get_signing_public_key(conn, name, derivation=chosen))

        def is_solana_key() -> bool:
            with _open_vault_engine().connect() as conn:
                return vault_solana.is_ed25519_key(vault_service.get_signing_public_key(conn, name))

        try:
            digest, message_hex, given = vault_arbitrary.build_cli_signing_inputs(
                args, selection=selection, get_compressed_public_key=compressed_public_key, is_solana_key=is_solana_key,
            )
        except vault_arbitrary.ArbitrarySigningError as exc:
            raise TaskCliError(str(exc), code="invalid_signing_context", help_command=help_command) from exc
        built = given is not None
        if not built:
            digest, message_hex = getattr(args, "digest", None), getattr(args, "message_hex", None)
            given = _read_vault_cli_signing_context(args, help_command=help_command)
        scheme, digest, message_hex = api._sign_input_from_payload(
            {
                **selection,
                "scheme": getattr(args, "scheme", None),
                "digest": digest,
                "message_hex": message_hex,
                # Content decides which schemes may sign it; the other kinds keep their order of checks.
                **({"signing_context": given} if vault_arbitrary.is_arbitrary_or_message_context(given) else {}),
            }
        )
        signing_context = given if built else _vault_cli_signing_context(
            args, given, digest=digest, message_hex=message_hex, help_command=help_command,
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
                    "A Protected key signs the content, not its digest: pass it with --content-text or --content-file (see help), or --signing-context-file "
                    "for a transaction. Only if the content cannot be had: --blind-digest; the user then sees the heaviest warning.",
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
            message=_and_where(request["id"], _vault_request_followup_message(
                args, request["id"], resolved_verb="approves or denies the signature")),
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
            raw = cli_text.file_text(getattr(sys.stdin, "buffer", sys.stdin).read())
        else:
            try:
                raw = cli_text.file_text(Path(spec_arg).read_text(encoding="utf-8", errors="surrogateescape"))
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
    if getattr(args, "spec", None):
        # A file is still strict UTF-8 outside the one permitted human field.
        try:
            json.dumps({k: v for k, v in parsed.items() if k != "description"}, ensure_ascii=False).encode()
        except UnicodeEncodeError:
            raise TaskCliError("invalid request spec JSON", code="invalid_spec", help_command=help_command) from None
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
    if record_meta.get("field_type") == "totp":
        raise TaskCliError(
            f"field '{name}' is a TOTP 2FA secret and cannot be delivered via vault fetch; use 'vibe vault totp' instead",
            code="totp_fetch_not_supported",
            help_command=help_command,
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

    _print_vault_approval_wait_notice(approval["request_id"], timeout=approval["timeout"], operation="vault fetch",
                                      stands=_stands_in(approval.get("stands_in")))
    return _vault_control_request(
        "vault.fetch.await",
        {"request_id": approval["request_id"], "timeout": approval["timeout"],
         "session_id": getattr(args, "session_id", None)},
        timeout=ADMISSION_SECONDS + approval["timeout"] + 35.0,
    )


def _fetch_replacement_approval(response: dict, *, prior_approval: dict) -> dict | None:
    if response["execution"] != "not_executed" or response["payload"].get("code") != "approval_required":
        return None
    details = response["payload"].get("details")
    if not isinstance(details, dict) or details.get("replacement") is not True:
        return None
    request_id = details.get("request_id")
    if not isinstance(request_id, str) or not request_id or request_id == prior_approval["request_id"]:
        return None
    replacement = {
        "auth": prior_approval["auth"],
        "request_id": request_id,
        "timeout": prior_approval["timeout"],
        "stands_in": details.get("stands_in"),
    }
    if "provision_request_id" in prior_approval:
        replacement["provision_request_id"] = prior_approval["provision_request_id"]
    return replacement


def cmd_vault_fetch(args):
    """DB-free caller: own files/stdio, never replay an uncertain handoff."""
    import base64

    from core.control_requests import failure

    help_command = "vibe vault fetch --help"
    original_no_approval_wait = bool(getattr(args, "no_approval_wait", False))
    arguments = {key: getattr(args, key, None) for key in (
        "auth", "url", "method", "header", "session_id", "approval_wait",
    )}
    if getattr(args, "provision_request_id", None) is not None:
        arguments["provision_request_id"] = args.provision_request_id
    for key in ("reason", "topic"):
        raw = getattr(args, key, None)
        if isinstance(raw, str) and raw.strip():
            arguments[key] = raw.strip()
    arguments.update(caller_pid=os.getpid(), no_approval_wait=original_no_approval_wait)
    output = getattr(args, "output", None)
    try:
        # Materialize process-local descriptors before IPC, but carry failures
        # until the service has applied the existing invocation admission.
        grant_id = _normalize_vault_grant_id(getattr(args, "grant_id", None), help_command=help_command)
        if grant_id is not None:
            arguments["grant_id"] = grant_id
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
    if (
        approval is not None
        and not original_no_approval_wait
        and response["execution"] == "not_executed"
        and response["payload"].get("code") == "approval_required"
    ):
        details = response["payload"].get("details") or {}
        waited_replacement = bool(details.get("replacement"))
        approval["stands_in"] = details.get("stands_in")
        while approval is not None:
            response = _wait_for_vault_fetch_approval(args, approval)
            if not (
                response["execution"] == "not_executed"
                and response["payload"].get("kind") == "vault_fetch_approved"
                and response["exit_code"] == 0
            ):
                break
            try:
                _validate_vault_fetch_output(output, help_command=help_command)
            except Exception as exc:
                _print_task_error(exc, help_command=help_command)
                return 1
            # The previous fetch proved no handoff. Continue once with the same
            # bytes and canonical record; allow at most one replacement-card wait
            # when avault rejects the grant pre-handoff (execution == "not_executed").
            arguments.update(
                auth=approval["auth"],
                no_approval_wait=True,
                approval_wait=None,
            )
            if approval.get("supports_prior_approval_request_id") is True:
                arguments["prior_approval_request_id"] = approval["request_id"]
            else:
                arguments.pop("prior_approval_request_id", None)
            if "provision_request_id" in approval:
                arguments["provision_request_id"] = approval["provision_request_id"]
            response = _vault_control_request("vault.fetch", arguments, timeout=125.0)
            if waited_replacement or original_no_approval_wait:
                break
            approval = _fetch_replacement_approval(response, prior_approval=approval)
            waited_replacement = approval is not None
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
    requested_grant_id: str | None = None
    try:
        requested_grant_id = _normalize_vault_grant_id(getattr(args, "grant_id", None), help_command=help_command)
        keys = [k.strip() for k in (getattr(args, "keys", None) or "").split(",") if k.strip()]
        keys = list(dict.fromkeys(keys))  # dedupe, preserve order: A,A is one entry + one audit
        env_specs = list(getattr(args, "env", None) or [])
        env_from_specs = list(getattr(args, "env_from", None) or [])
        tag_specs = _arg_list(args, "tag")
        skill_specs = _arg_list(args, "skill")
        if not keys and not env_specs and not env_from_specs and not tag_specs and not skill_specs:
            raise TaskCliError(
                "at least one --keys, --env NAME, --env-from NAME, --tag TAG, or --skill SKILL is required",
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
        selector_args = argparse.Namespace(**vars(args))
        selector_args.env = [*env_specs, *keys]
        mapping, source_selector = _resolve_vault_run_selectors(
            engine,
            selector_args,
            help_command=help_command,
            delivery_mode="inject",
        )
        # The probe creates a temporary file. Reject source selections first,
        # but still verify the destination before requesting or reserving grants.
        _preflight_cli_output_path(resolved_out, help_command=help_command)
        grant, one_shot_grants, secrets, audit_identities = _resolve_vault_inject_delivery(
            engine,
            mapping,
            path=resolved_out,
            fmt=fmt,
            args=args,
            source_selector=source_selector,
            grant_id=requested_grant_id,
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
        if isinstance(exc, api.AvaultPreHandoffError) and engine is not None and isinstance(grant, dict) and _agent_missing_grant(exc):
            # Proven pre-handoff cache miss: expire directly from reserved without releasing back to active.
            _release_one_shot_reservations(
                engine,
                [g for g in one_shot_grants if g.get("id") != grant.get("id")],
            )
            requester, delivery, _session_id = _vault_cli_delivery_context(
                args,
                mode="inject",
                path=resolved_out,
                format=fmt,
                command=vault_service.format_inject_command(resolved_out, fmt),
            )
            delivery["source_selector"] = source_selector
            delivery["protected_secret_names"] = list(
                dict.fromkeys(_record_secret_name(item["name"]) for item in secrets)
            )
            if requested_grant_id is not None:
                _expire_agent_grant_after_missing(
                    engine,
                    grant["id"],
                    [str(item["name"]) for item in secrets] or keys,
                    requester=requester,
                    delivery=delivery,
                    purpose="inject",
                    create_replacement=False,
                )
                _print_task_error(
                    _grant_unavailable_error(requested_grant_id, purpose="inject", help_command=help_command)
                )
                return 1
            replacement = _expire_agent_grant_after_missing(
                engine,
                grant["id"],
                [str(item["name"]) for item in secrets] or keys,
                requester=requester,
                delivery=delivery,
                purpose="inject",
            )
            details = (
                {"request_id": replacement.get("id")}
                if isinstance(replacement, dict) and replacement.get("id")
                else None
            )
            _print_task_error(
                TaskCliError(
                    "protected grant expired; approve the request again",
                    code="approval_required",
                    details=details,
                    help_command=help_command,
                )
            )
            return 1
        _finish_one_shot_after_avault_error(engine, one_shot_grants, exc, reason="vault-inject-one-shot")
        if requested_grant_id is None and engine is not None and isinstance(grant, dict) and _agent_missing_grant(exc):
            requester, delivery, _session_id = _vault_cli_delivery_context(
                args,
                mode="inject",
                path=resolved_out,
                format=fmt,
                command=vault_service.format_inject_command(resolved_out, fmt),
            )
            delivery["source_selector"] = source_selector
            delivery["protected_secret_names"] = list(
                dict.fromkeys(_record_secret_name(item["name"]) for item in secrets)
            )
            replacement = _expire_agent_grant_after_missing(
                engine,
                grant["id"],
                [str(item["name"]) for item in secrets] or keys,
                requester=requester,
                delivery=delivery,
                purpose="inject",
            )
            details = (
                {"request_id": replacement.get("id")}
                if isinstance(replacement, dict) and replacement.get("id")
                else None
            )
            _print_task_error(
                TaskCliError(
                    "protected grant expired; approve the request again",
                    code="approval_required",
                    details=details,
                    help_command=help_command,
                )
            )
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


def cmd_vault_totp(args):
    """Compute a live RFC 6238 TOTP code via local avault without exposing the raw seed."""
    from storage import vault_service
    from vibe import api

    help_command = "vibe vault totp --help"
    engine = None
    one_shot_grants: list[dict] = []
    handoff_started = False
    requested_grant_id: str | None = None
    grant: dict | None = None
    tier = "standard"
    record_name = ""
    requester: dict | None = None
    delivery: dict | None = None
    try:
        requested_grant_id = _normalize_vault_grant_id(getattr(args, "grant_id", None), help_command=help_command)
        ref = str(getattr(args, "ref", None) or "").strip()
        if not ref:
            raise TaskCliError("secret reference NAME or NAME.field is required", code="missing_ref", help_command=help_command)
        raw_min_ttl = getattr(args, "min_ttl", None)
        min_ttl_secs: int | None = None
        if raw_min_ttl is not None:
            if raw_min_ttl < 0 or raw_min_ttl > 60:
                raise TaskCliError("--min-ttl must be between 0 and 60 seconds", code="invalid_min_ttl", help_command=help_command)
            min_ttl_secs = int(raw_min_ttl)
        reason = str(getattr(args, "reason", None) or "").strip() or None
        if not api.avault_supports_totp():
            raise TaskCliError(
                "2FA codes aren't available on this machine yet because the local credential helper needs an update.",
                code="totp_unsupported",
                help_command=help_command,
            )
        engine = _open_vault_engine()
        from vibe import vault_sources
        vault_sources.prepare(engine, [ref])
        with engine.connect() as conn:
            row, entry = vault_service.resolve_totp_record_ref(conn, ref, delivery_mode="totp")
            secret_name = str(row["name"])
            field_name = str(entry["field"])
            record_name = str(entry["name"])
        requester, delivery, _session_id = _vault_cli_delivery_context(
            args, mode="totp", command=shlex.join(["vibe", "vault", "totp", f"{secret_name}.{field_name}"])
        )
        delivery["field"] = field_name
        if reason:
            delivery["reason"] = reason
            requester["reason"] = reason
        approval_wait = _vault_approval_wait_seconds(args, help_command=help_command)
        waited_for_approval = False
        while True:
            try:
                grant, one_shot_grant, captured = _resolve_single_vault_delivery(
                    engine,
                    record_name,
                    requester=requester,
                    delivery=delivery,
                    purpose="totp",
                    grant_id=requested_grant_id,
                    help_command=help_command,
                )
                break
            except TaskCliError as exc:
                if exc.code == "approval_required" and approval_wait > 0 and not waited_for_approval:
                    _wait_for_vault_delivery_approval(
                        args,
                        exc,
                        timeout=approval_wait,
                        help_command=help_command,
                        operation="vault totp",
                    )
                    waited_for_approval = True
                    continue
                raise
        if one_shot_grant is not None:
            one_shot_grants.append(one_shot_grant)
        # Re-read protection tier from the fresh post-approval capture to prevent TOCTOU.
        tier = str(captured.metadata.get("protection") or "standard")
        if tier == "protected":
            if grant is None:
                raise TaskCliError(
                    "protected TOTP code generation requires an active grant",
                    code="approval_required",
                    help_command=help_command,
                )
            handoff_started = True
            totp_result = api.avault_agent_totp(
                grant_id=grant["id"],
                name=record_name,
                tier="protected",
                envelope=captured.envelope,
                min_ttl_secs=min_ttl_secs,
            )
        else:
            handoff_started = True
            totp_result = api.avault_totp(record_name, captured.envelope, min_ttl_secs=min_ttl_secs)
        _consume_after_possible_use(one_shot_grants, reason="vault-totp-one-shot", engine=engine)
        try:
            with engine.begin() as conn:
                vault_service.audit(
                    conn,
                    "totp_code_issued",
                    secret_name=secret_name,
                    requester=requester,
                    grant_id=grant["id"] if grant is not None else None,
                    delivery={
                        "field": field_name,
                        "record": record_name,
                        "tier": tier,
                        "surface": "cli",
                        "period": totp_result["period"],
                    },
                )
        except Exception:
            pass
        _print_cli_payload(
            "vault_totp",
            name=secret_name,
            field=field_name,
            record=record_name,
            code=totp_result["code"],
            period=totp_result["period"],
            remaining_seconds=totp_result["remaining_seconds"],
            expires_at_unix=totp_result["expires_at_unix"],
        )
        return 0
    except vault_service.SecretNotFoundError as exc:
        _print_task_error(TaskCliError(f"secret '{exc}' not found", code="secret_not_found", help_command=help_command))
        return 1
    except vault_service.KeypairNotValueDeliverableError as exc:
        _print_task_error(TaskCliError(str(exc), code="keypair_not_value_deliverable", help_command=help_command))
        return 1
    except (
        vault_service.InvalidSecretNameError,
        vault_service.InvalidFieldNameError,
        vault_service.FieldNotFoundError,
        vault_service.FieldsNotSupportedError,
        vault_service.FieldsCorruptError,
        vault_service.InvalidRequestError,
        vault_service.TemporarySecretDeliveryError,
    ) as exc:
        _print_task_error(TaskCliError(str(exc), code="invalid_totp_target", help_command=help_command))
        return 1
    except vault_service.SourceError as exc:
        if engine is not None and one_shot_grants:
            _consume_after_possible_use(one_shot_grants, reason="vault-totp-failed", engine=engine)
        _print_task_error(exc, help_command=help_command)
        return 1
    except api.AvaultError as exc:
        if isinstance(exc, api.AvaultPreHandoffError) and engine is not None and tier == "protected" and grant is not None and _agent_missing_grant(exc):
            if one_shot_grants:
                _release_one_shot_reservations(
                    engine,
                    [g for g in one_shot_grants if g.get("id") != grant.get("id")],
                )
            if requested_grant_id is not None:
                _expire_agent_grant_after_missing(
                    engine,
                    grant["id"],
                    [record_name],
                    requester=requester,
                    delivery=delivery,
                    purpose="totp",
                    create_replacement=False,
                )
                _print_task_error(
                    _grant_unavailable_error(requested_grant_id, purpose="totp", help_command=help_command)
                )
                return 1
            req = _expire_agent_grant_after_missing(
                engine,
                grant["id"],
                [record_name],
                requester=requester,
                delivery=delivery,
                purpose="totp",
            )
            details = {"request_id": req.get("id")} if isinstance(req, dict) and req.get("id") else None
            _print_task_error(
                TaskCliError(
                    f"protected TOTP grant for '{record_name}' is no longer cached in avault; fresh approval required",
                    code="approval_required",
                    details=details,
                    help_command=help_command,
                )
            )
            return 1
        if engine is not None and one_shot_grants:
            if not handoff_started or isinstance(exc, api.AvaultPreHandoffError):
                _release_one_shot_reservations(engine, one_shot_grants)
            else:
                _consume_after_possible_use(one_shot_grants, reason="vault-totp-failed", engine=engine)
        if requested_grant_id is None and engine is not None and tier == "protected" and grant is not None and _agent_missing_grant(exc):
            req = _expire_agent_grant_after_missing(
                engine,
                grant["id"],
                [record_name],
                requester=requester,
                delivery=delivery,
                purpose="totp",
            )
            details = {"request_id": req.get("id")} if isinstance(req, dict) and req.get("id") else None
            _print_task_error(
                TaskCliError(
                    f"protected TOTP grant for '{record_name}' is no longer cached in avault; fresh approval required",
                    code="approval_required",
                    details=details,
                    help_command=help_command,
                )
            )
            return 1
        _print_task_error(TaskCliError(str(exc), code="avault_error", help_command=help_command))
        return 1
    except TaskCliError as exc:
        if engine is not None and one_shot_grants and not handoff_started:
            _release_one_shot_reservations(engine, one_shot_grants)
        _print_task_error(exc, help_command=help_command)
        return 1
    except Exception:
        if engine is not None and one_shot_grants and not handoff_started:
            _release_one_shot_reservations(engine, one_shot_grants)
        raise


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
    from vibe.cli_watch import cmd_watch_add as _impl

    return _impl(args)


def _watch_add(args, invocation: _ServiceInvocation):
    from vibe.cli_watch import _watch_add as _impl

    return _impl(args, invocation)


def _watch_list_payload(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
    reader: SQLiteBackgroundTaskStore | None = None,
) -> dict:
    from vibe.cli_watch import _watch_list_payload as _impl

    return _impl(scope=scope, include_finished=include_finished, query=query, page_request=page_request, reader=reader)


def cmd_watch_list(
    *,
    scope: SessionListScope,
    include_finished: bool = False,
    query: Optional[str] = None,
    page_request: PageRequest = PageRequest(),
):
    from vibe.cli_watch import cmd_watch_list as _impl

    return _impl(scope=scope, include_finished=include_finished, query=query, page_request=page_request)


def cmd_watch_show(watch_id: str, *, brief: bool = False):
    from vibe.cli_watch import cmd_watch_show as _impl

    return _impl(watch_id, brief=brief)


def cmd_watch_set_enabled(watch_id: str, enabled: bool):
    from vibe.cli_watch import cmd_watch_set_enabled as _impl

    return _impl(watch_id, enabled)


def _watch_set_enabled(watch_id: str, enabled: bool, invocation: _ServiceInvocation) -> dict:
    from vibe.cli_watch import _watch_set_enabled as _impl

    return _impl(watch_id, enabled, invocation)


def cmd_watch_update(args):
    from vibe.cli_watch import cmd_watch_update as _impl

    return _impl(args)


def _watch_update(args, invocation: _ServiceInvocation) -> dict:
    from vibe.cli_watch import _watch_update as _impl

    return _impl(args, invocation)


def cmd_watch_remove(watch_id: str):
    from vibe.cli_watch import cmd_watch_remove as _impl

    return _impl(watch_id)


def _watch_remove(watch_id: str, invocation: _ServiceInvocation) -> dict:
    from vibe.cli_watch import _watch_remove as _impl

    return _impl(watch_id, invocation)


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


def _vault_agent_doctor_items(*, language: str = "en") -> list[dict]:
    """Read-only Vault resident helper diagnostics for ``vibe doctor``."""
    from vibe import api

    items: list[dict] = []
    try:
        agent_status = api.get_vault_agent_status()
    except Exception as exc:  # noqa: BLE001
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.vaultAgentStatusFailed", language, reason=exc),
            code="vault.agent.status_failed",
        )
        return items

    binary_verified = bool(agent_status.get("binary_verified"))
    managed_unverified = bool(agent_status.get("managed_binary_unverified"))
    verified_version = agent_status.get("verified_version")
    verified_sha256 = agent_status.get("verified_sha256")
    verified_path = agent_status.get("verified_path")

    if binary_verified and verified_version and verified_sha256:
        _add_doctor_item(
            items,
            "pass",
            i18n_t(
                "doctor.item.vaultAgentBinaryVerified",
                language,
                version=verified_version,
                sha256=verified_sha256,
            ),
            code="vault.agent.binary.verified",
            binary_verified=True,
            verified_version=verified_version,
            verified_sha256=verified_sha256,
            verified_path=verified_path,
        )
    elif managed_unverified:
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.vaultAgentBinaryUnverified", language),
            i18n_t("doctor.action.vaultAgentBinaryRepair", language),
            code="vault.agent.binary.unverified",
            repair_target="avault",
            repair_risk="medium",
            binary_verified=False,
            managed_binary_unverified=True,
        )
    else:
        _add_doctor_item(
            items,
            "warn",
            i18n_t("doctor.item.vaultAgentBinaryMissing", language),
            i18n_t("doctor.action.vaultAgentBinaryRepair", language),
            code="vault.agent.binary.missing",
            repair_target="avault",
            repair_risk="medium",
            binary_verified=False,
            managed_binary_unverified=False,
        )

    resident_details = {
        "agent_status": agent_status.get("status"),
        "supported": agent_status.get("supported"),
        "running": agent_status.get("running"),
        "pid": agent_status.get("pid"),
        "socket_present": agent_status.get("socket_present"),
        "sidecar_present": agent_status.get("sidecar_present"),
        "sidecar_matches_verified_binary": agent_status.get("sidecar_matches_verified_binary"),
        "peer_matches_sidecar": agent_status.get("peer_matches_sidecar"),
        "peer_matches_verified_binary": agent_status.get("peer_matches_verified_binary"),
        "matches_verified_binary": agent_status.get("matches_verified_binary"),
    }

    if not agent_status.get("supported"):
        _add_doctor_item(
            items,
            "pass",
            i18n_t("doctor.item.vaultAgentUnsupported", language),
            code="vault.agent.unsupported",
            **resident_details,
        )
        return items

    state = str(agent_status.get("status") or "")
    if state == "untrusted_socket_path":
        _add_doctor_item(
            items,
            "fail",
            i18n_t("doctor.item.vaultAgentUntrustedSocket", language),
            i18n_t("doctor.action.vaultAgentUntrustedSocket", language),
            code="vault.agent.untrusted_socket_path",
            **resident_details,
        )
    elif not agent_status.get("running"):
        if state == "probe_failed":
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.vaultAgentProbeFailed", language),
                code="vault.agent.probe_failed",
                **resident_details,
            )
        else:
            _add_doctor_item(
                items,
                "pass",
                i18n_t("doctor.item.vaultAgentNotRunning", language),
                code="vault.agent.not_running",
                **resident_details,
            )
    else:
        pid = agent_status.get("pid")
        if agent_status.get("matches_verified_binary") is True and pid is not None:
            _add_doctor_item(
                items,
                "pass",
                i18n_t("doctor.item.vaultAgentMatched", language, pid=pid),
                code="vault.agent.ready",
                **resident_details,
            )
        elif pid is None:
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.vaultAgentPeerUnattested", language),
                code="vault.agent.peer_unattested",
                **resident_details,
            )
        elif state == "probe_failed":
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.vaultAgentPeerProbeFailed", language, pid=pid),
                code="vault.agent.peer_probe_failed",
                **resident_details,
            )
        elif not binary_verified:
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.vaultAgentListeningBinaryUnverified", language, pid=pid),
                code="vault.agent.binary_unverified",
                **resident_details,
            )
        elif not agent_status.get("sidecar_present"):
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.vaultAgentSidecarMissing", language, pid=pid),
                code="vault.agent.sidecar_missing",
                **resident_details,
            )
        elif agent_status.get("sidecar_matches_verified_binary") is not True:
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.vaultAgentSidecarMismatch", language, pid=pid),
                code="vault.agent.sidecar_mismatch",
                **resident_details,
            )
        else:
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.vaultAgentPeerMismatch", language, pid=pid),
                code="vault.agent.peer_mismatch",
                **resident_details,
            )

    return items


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

        if status == "not_required":
            continue

        required = bool(dependency.get("required"))
        severity = "fail" if required else "warn"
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

        if dependency_id == "node":
            _add_doctor_item(
                items,
                severity,
                i18n_t("doctor.item.nodeNotReady", language, label=label),
                i18n_t("doctor.action.nodeNotReady", language),
                code="dependencies.node.not_ready",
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
    from core.show_runtime import ShowRuntimeManager, deferred_show_preparation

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
    node_ready_or_managed = (node_available and node_supported) or bool(status.get("node_managed_available"))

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

    show_runtime_repairable = provider_repairable and node_ready_or_managed and archive_scheme_supported
    show_runtime_retry_action = (
        i18n_t("doctor.action.showRuntimeRepair", language)
        if show_runtime_repairable
        else i18n_t("doctor.action.showRuntimeRetry", language)
    )
    clean_deferred = (
        provider_repairable
        and archive_scheme_supported
        and not status.get("reason")
        and not status.get("download_error")
        and deferred_show_preparation(status) is not None
    )
    if not clean_deferred:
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


def _doctor_token_present(config: V2Config, key: str) -> bool:
    """Check storage only. Unsealing can start avault and change the same report."""
    from config.credential_fields import BY_KEY
    from vibe.system_secrets import SystemSecretStore

    item = BY_KEY[key]
    owner = item.owner(config)
    ref = getattr(owner, item.field + "_ref", None)
    if not ref:
        return bool(getattr(owner, item.field, None))
    try:
        path = SystemSecretStore().reference_path(item, ref, getattr(owner, item.field + "_generation", None))
        if path is None:
            return False
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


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
    if config and "slack" in config.platforms.enabled:
        try:
            config.slack.validate()
        except Exception as exc:
            _add_doctor_item(
                slack_items,
                "fail",
                i18n_t("doctor.item.slackValidationFailed", language, reason=exc),
                i18n_t("doctor.action.slackValidationFailed", language),
            )
            summary["fail"] += 1
        else:
            _add_doctor_item(slack_items, "pass", i18n_t("doctor.item.slackTokenValid", language))
            summary["pass"] += 1
            for field, label in (("bot_token", "slackBot"), ("app_token", "slackApp")):
                if _doctor_token_present(config, f"sys.im.slack.default.{field}"):
                    _add_doctor_item(slack_items, "pass", i18n_t(f"doctor.item.{label}Configured", language))
                    summary["pass"] += 1
                else:
                    reason = "NotFound" if getattr(config.slack, field + "_ref", None) else "Missing"
                    _add_doctor_item(
                        slack_items,
                        "warn",
                        i18n_t(f"doctor.item.{label}{reason}", language),
                        i18n_t(f"doctor.action.{label}Missing", language),
                    )
                    summary["warn"] += 1
    elif not config:
        _add_doctor_item(slack_items, "fail", i18n_t("doctor.item.slackConfigMissing", language))
        summary["fail"] += 1

    if slack_items:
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

    vault_agent_items = _vault_agent_doctor_items(language=language)
    for item in vault_agent_items:
        status = item.get("status")
        if status in summary:
            summary[status] += 1
    groups.append({"name": i18n_t("doctor.group.vaultResidentHelper", language), "items": vault_agent_items})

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
    from vibe.desktop_runtime import is_desktop_trampoline, is_private_desktop_runtime_path, private_desktop_runtime_root

    items: list[dict] = []

    vibe_paths = _path_entries_for_executable("vibe")
    preferred_vibe = (Path.home() / ".local" / "bin" / "vibe").expanduser()
    if sys.platform in ("darwin", "win32") and private_desktop_runtime_root() is not None:
        # Both the service and the terminal trampoline prepend the private bin.
        # Only the remaining entries describe what a terminal can resolve.
        in_terminal = [path for path in vibe_paths if not is_private_desktop_runtime_path(path)]
        if in_terminal and is_desktop_trampoline(in_terminal[0]):
            _add_doctor_item(items, "pass", i18n_t("doctor.item.cliPath", language, path=in_terminal[0]))
            return items
    if sys.platform == "darwin" and private_desktop_runtime_root() is not None:
        vibe_paths = in_terminal
        if not vibe_paths and is_desktop_trampoline(preferred_vibe):
            _add_doctor_item(
                items,
                "warn",
                i18n_t("doctor.item.desktopTerminalPath", language),
                i18n_t("doctor.action.desktopTerminalPath", language),
                copy_action=True,
            )
            return items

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
    from core.control_requests import new_request
    from core.git_runtime import GitRuntimeManager
    from vibe import internal_client, runtime

    result = _repair_managed_dependency("git-runtime", GitRuntimeManager().ensure, dry_run=dry_run)
    if result["status"] in {"repaired", "skipped"} and runtime.resolve_service_owner_pid(include_starting=False):
        try:
            request = new_request("show-git.refresh", {})
            response = internal_client.control_request_sync(request.to_payload(), timeout=10.0)
            result["checkpointing_active"] = response["payload"]["ok"]
        except (internal_client.InternalServerUnavailable, internal_client.InternalServerTimeout):
            logger.debug("Could not refresh Show Git in the running service", exc_info=True)
    return result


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
    Runtime has not released the service or UI.
    """
    from vibe import runtime

    from vibe import internal_client
    from vibe.desktop_runtime import desktop_runtime_id

    # Per-launch native receipt: explicitly remove it before spawning either
    # daemon. It never becomes service configuration or survives an app launch.
    update_receipt = os.environ.pop("AVIBE_DESKTOP_UPDATE_HANDOFF", None)
    expected_runtime_id = desktop_runtime_id()
    if expected_runtime_id is None:
        return 0
    cut_context = None
    if update_receipt is not None:
        if not allowed or os.environ.get("AVIBE_DESKTOP_SHELL") != "1":
            return 3
        cut_context = _parse_desktop_update_cut(update_receipt)
        if cut_context is None:
            _log_desktop_update_unconfirmed()
    controller_identity = internal_client.health_identity_sync()
    if controller_identity is None:
        # When the IPC listener is silent, only the verified forward launch
        # may name the predecessor, and process provenance still has to agree.
        if cut_context is None:
            return 0
        actual_runtime_id = cut_context["runtime_id"]
        if runtime.desktop_provenance_refusal(include_ui=False, runtime_ids=frozenset({actual_runtime_id})) is not None:
            return 3
        controller_identity = {}
    else:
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
    fresh_handoff = None

    def confirm_cut(service_targets) -> None:
        nonlocal fresh_handoff
        pid, start = cut_context.get("owner_pid"), cut_context.get("owner_start_token")
        owner = (pid, start) if type(pid) is int and pid > 0 and isinstance(start, str) and start else None
        if not runtime.desktop_update_cut_matches_owner(owner, service_targets):
            raise _DesktopUpdateOwnerChanged
        try:
            fresh_handoff = _confirm_desktop_update_cut(cut_context, actual_runtime_id)
        except (OSError, TypeError, ValueError):
            # IPC errors cannot veto a stop that proved the original process.
            _log_desktop_update_unconfirmed()
        if not runtime.desktop_update_cut_matches_owner(owner, service_targets):
            # The optional IPC grace may have waited while the lock changed.
            raise _DesktopUpdateOwnerChanged

    # Health names the Runtime that answered; the stop signals only processes
    # that carry its id. The optional update check runs after selecting those
    # process handles, before any of them are signalled.
    result = None
    try:
        if cut_context is None:
            result = runtime.stop_desktop_runtime(actual_runtime_id)
        else:
            result = runtime.stop_desktop_runtime(actual_runtime_id, before_signal=confirm_cut)
    except _DesktopUpdateOwnerChanged:
        # This is an ownership refusal, not a broken update eligible for
        # rollback. In particular, do not retry a stop without the pin.
        print("Desktop update could not verify the original Controller; it left the service running.", file=sys.stderr)
        return 3
    finally:
        if fresh_handoff is not None and (result is None or result.refusal is not None or result.remaining):
            token, holder, instance = fresh_handoff
            internal_client.desktop_update_handoff_sync(
                "abort", token, runtime_id=actual_runtime_id, holder=holder, instance=instance,
            )
    if result.refusal is not None:
        print(f"Refused to stop the {superseded}: {result.refusal}", file=sys.stderr)
        return 3
    if result.remaining:
        # A scoped stop still reports every survivor. Only handover can
        # proceed beside one: installers have a per-root lock and OpenCode
        # adoption is scoped to a Runtime. For an unreadable child, rely
        # on the service lock and UI record rather than guessing its role.
        for item in result.remaining:
            print(f"Desktop handover survivor: pid={item.pid} role={item.role} name={item.name!r}", file=sys.stderr)
        blocked = (
            any(item.role not in ("installer", "opencode", "unknown") for item in result.remaining)
            or runtime.desktop_service_lock_presence() is not runtime.DesktopRuntimePresence.ABSENT
            or not runtime.recorded_ui_is_gone(require_readable=True)
        )
        # The desktop host starts this with stderr on the null device. The last handover beside a survivor stays here.
        with contextlib.suppress(OSError):
            runtime.write_json(paths.get_runtime_dir() / "desktop-handover.json", {
                "at": time.time(), "went_on": not blocked,
                "survivors": [{"pid": item.pid, "role": item.role, "name": item.name} for item in result.remaining[:20]],
            })
        if blocked:
            print(f"Failed to stop the {superseded}: {result.failure}", file=sys.stderr)
            return 2
    # Normal startup still claims the service and UI before reusing either.
    return 0


class _DesktopUpdateOwnerChanged(Exception):
    pass


def _log_desktop_update_unconfirmed() -> None:
    logger.warning("Desktop update handoff not confirmed; using the ordinary Runtime handover.")


def _parse_desktop_update_cut(receipt: str) -> dict | None:
    import re
    from uuid import UUID

    from vibe.desktop_runtime import DESKTOP_RUNTIME_ID_ENV, desktop_runtime_id

    try:
        data = json.loads(receipt)
        if not isinstance(data, dict):
            return None
        runtime_id, home, token, holder, instance = (
            data.get(key) for key in ("runtime_id", "home", "token", "successor_holder", "instance")
        )
        if (not isinstance(runtime_id, str) or desktop_runtime_id({DESKTOP_RUNTIME_ID_ENV: runtime_id}) != runtime_id
                or not isinstance(home, str) or not Path(home).is_absolute()
                or paths.physical_home(Path(home)) != paths.physical_home(paths.get_vibe_remote_dir())
                or not isinstance(token, str) or str(UUID(token)) != token
                or not isinstance(holder, str) or str(UUID(holder)) != holder
                or not isinstance(instance, str) or not re.fullmatch(r"[0-9a-f]{32}", instance)):
            return None
        return data
    except (OSError, TypeError, ValueError):
        return None


def _confirm_desktop_update_cut(data: dict, runtime_id: str) -> tuple[str, str, str] | None:
    """A live receipt adds grace after the cut has verified the process pin."""
    from uuid import uuid4

    from vibe.internal_client import DesktopUpdateHandoffStatus as Status
    from vibe.internal_client import desktop_update_controller_instance_sync, desktop_update_handoff_sync

    token, holder, instance = (data[key] for key in ("token", "successor_holder", "instance"))

    def check_instance(observed: str | None) -> None:
        if observed is not None and observed != instance:
            raise _DesktopUpdateOwnerChanged

    if data["runtime_id"] != runtime_id:
        raise _DesktopUpdateOwnerChanged
    observed = desktop_update_controller_instance_sync()
    check_instance(observed)
    issued = data.get("issued_unix")
    if (observed != instance or type(issued) is not int or not 0 <= int(time.time()) - issued < 15 * 60):
        _log_desktop_update_unconfirmed()
        return None
    options = {"runtime_id": runtime_id, "holder": holder, "instance": instance}
    if data.get("lease_confirmed") is True:
        renewed, matched = desktop_update_handoff_sync("renew", token, **options)
        check_instance(matched)
        check_instance(desktop_update_controller_instance_sync())
        if renewed == Status.CONFIRMED:
            return None
        if renewed != Status.REFUSED or matched != instance:
            _log_desktop_update_unconfirmed()
            return None
        # The existing lease disappeared. Only the original answering peer
        # may accept a new attempt.
        token = str(uuid4())
    elif data.get("prepare_at_cut") is not True:
        _log_desktop_update_unconfirmed()
        return None
    # A verified Windows install reaches here with an identity pin, not a
    # lease. The existing prepare bounds grace for all work admitted so far.
    confirmed = False
    try:
        prepared, matched = desktop_update_handoff_sync("prepare", token, **options)
        check_instance(matched)
        check_instance(desktop_update_controller_instance_sync())
        if prepared == Status.CONFIRMED:
            confirmed = True
            return token, holder, instance
    finally:
        if not confirmed:
            with contextlib.suppress(OSError, TypeError, ValueError):
                desktop_update_handoff_sync("abort", token, **options)
    _log_desktop_update_unconfirmed()
    return None


_CLI_UPGRADE_RESTART_BLOCKED_MESSAGE = (
    "The new version is installed, but Avibe couldn't restart by itself. "
    "Restart Avibe to finish the update."
)
_CLI_MAINTENANCE_LOCK_HELD_MESSAGE = (
    "Avibe can't start yet: a maintenance operation (restore or compaction) "
    "is using its data. It starts normally once that has finished."
)


_SERVICE_READY_TIMEOUT_MESSAGE = "Vibe service and UI did not become ready before startup deadline"


class _ServiceStartFailed(RuntimeError):
    """The readiness wait ended without a service for this home."""


def cmd_start(
    *,
    open_browser: bool | None = None,
    show_local_address: bool = True,
    hand_over: bool = False,
    desktop_receipt: bool = False,
    desktop_receipt_version: int = 1,
    desktop_ready_timeout: float | None = None,
):
    from core import device_channel_release
    from vibe import runtime
    from vibe.restart_supervisor import wait_for_a_change_of_program

    if wait_for_a_change_of_program(lambda: desktop_receipt or print("Avibe is being updated. Waiting until that is done.", flush=True)):
        _start_as_the_program_that_came_out()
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
            # Load the readiness-wait and receipt modules only on the desktop
            # receipt path, before starting the budget clock, so cold imports
            # neither overrun --desktop-ready-timeout nor starve a short
            # override, while leaving ordinary `vibe start` untouched.
            import asyncio  # noqa: F401
            import httpx  # noqa: F401
            import vibe.desktop_startup  # noqa: F401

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
            ui_kwargs["service_pid"] = service_pid
        ui_pid = runtime.start_ui(bind_host, config.ui.setup_port, **ui_kwargs)
        if ui_pid is None:
            # No pid means start_ui found a stale UI it could not stop and refused
            # to start a replacement that would only die on bind. Nothing below can
            # complete without that pid: the status writes carry it. Fail here and
            # let the region's guard undo the start.
            raise RuntimeError("Vibe UI could not be started because a stale UI process could not be stopped")
        if ui_start.answers is False and runtime.service_instance_migrating(service_pid):
            print("Avibe is updating its database. This can take some minutes.", flush=True)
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
            from core.program_layer import ProgramLayers

            ProgramLayers().started()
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
            raise RuntimeError(_SERVICE_READY_TIMEOUT_MESSAGE)
        elif runtime.pid_alive(service_pid):
            # A reservation of uncertain origin blocks a duplicate launch, but
            # liveness alone cannot turn it into this home's successful start.
            if service_reused and runtime.resolve_service_owner_pid() != service_pid:
                raise _ServiceStartFailed(_SERVICE_READY_TIMEOUT_MESSAGE)
            runtime.write_status("starting", "service process is still starting", service_pid, ui_pid)
        else:
            detail = runtime.service_exited_detail(service_pid)
            runtime.write_status("error", detail, service_pid, ui_pid)
            raise _ServiceStartFailed(detail)

        # The service may have needed longer than the UI was waited for, so both are asked once more.
        if not service_ready or ui_start.answers is False and not runtime._wait_for_ui_and_service(
                ui_pid, service_pid, bind_host, config.ui.setup_port, timeout=5.0):
            from vibe import remote_access

            # The page may answer while the service behind it does not. `vibe start` would only find it running.
            starting = "Avibe: still starting. If this lasts, run: vibe restart"
            print(_AVIBE_BEHIND.get(remote_access.avibe_state() if service_ready else "", starting), file=sys.stderr)

        ui_url = _local_ui_url(config)
        if show_local_address:
            print("Web UI:")
            print(f"  {ui_url}")
            print("")
        cloud = getattr(getattr(config, "remote_access", None), "vibe_cloud", None)
        if not getattr(cloud, "instance_id", ""):
            print("Want to open this Web UI from another device?")
            print("  Run: vibe remote login")
            print("  It prints a link. Sign in there and choose a name.")
            print("")

        should_open_browser = config.ui.open_browser if open_browser is None else open_browser
        if should_open_browser and _has_screen():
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
        # The UI stop leaves the tunnel alone. A UI that starts restores one
        # that was asked for, in the background, so a tunnel alive here may be
        # this command's or older. Nothing says which, and tearing an older one
        # down would destroy a remote URL this invocation did not create -- the
        # one irreversible mistake available to a rollback.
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
                elif (
                    failure
                    and desktop_receipt_version >= 4
                    and failure.get("code") == runtime.SERVICE_START_FAILURE_INTERRUPTED_FIRST_START
                ):
                    emit_receipt("failed", failure["code"], schema_version=4, path=failure.get("path"))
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
        if not startup_committed and failure and (
            failure.get("startup_refusal")
            or failure.get("code") == runtime.SERVICE_START_FAILURE_INTERRUPTED_FIRST_START
        ):
            print(failure["detail"], file=sys.stderr)
            return 1
        raise
    if service_ready and not desktop_receipt:
        from vibe.install_generations import collect_install_generations

        collect_install_generations(cache_running_vibe_path())
    return 0


def _desktop_endpoint_bind_host(config: Any) -> str:
    """Resolve the UI bind host for ``vibe desktop endpoint`` without pulling in ``vibe.runtime``.

    Matches ``vibe.runtime.effective_ui_bind_host(config)`` exactly; falls back
    to ``vibe.runtime`` whenever it is already imported or when Avibe Cloud is
    enabled on ``localhost`` and needs DNS family resolution.
    """
    runtime_mod = sys.modules.get("vibe.runtime")
    if runtime_mod is not None:
        return runtime_mod.effective_ui_bind_host(config)
    setup_host = getattr(getattr(config, "ui", None), "setup_host", None) or "127.0.0.1"
    cloud = getattr(getattr(config, "remote_access", None), "vibe_cloud", None)
    if cloud is not None and cloud.enabled:
        normalized = setup_host.strip()
        if normalized.startswith("[") and normalized.endswith("]"):
            normalized = normalized[1:-1]
        if normalized.lower() == "localhost":
            from vibe import runtime

            return runtime.effective_ui_bind_host(config)
        import ipaddress

        try:
            address = ipaddress.ip_address(normalized)
        except ValueError:
            address = None
        if address is not None and address.is_loopback:
            return address.compressed
        if normalized in {"::", "::0"} or ":" in normalized:
            return "::"
        return "0.0.0.0"
    return setup_host


def _fast_desktop_endpoint_origin_fields() -> tuple[str, int] | None:
    """Read ``(bind_host, setup_port)`` directly from an existing valid ``config.json``.

    Avoids importing ``config.v2_config``, ``storage.migrations`` (Alembic /
    SQLAlchemy), and ``vibe.runtime`` on the hot ``vibe desktop endpoint --json``
    path. Returns ``None`` whenever the file is missing, malformed, or needs
    DNS-backed ``localhost`` family resolution under Avibe Cloud so the caller
    falls back to the full ``cmd_desktop_endpoint()`` path (including config
    seeding and recovery).
    """
    config_path = paths.get_config_path()
    try:
        with config_path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 2 * 1024 * 1024:
                return None
            raw = handle.read(2 * 1024 * 1024 + 1)
    except OSError:
        return None
    if len(raw) > 2 * 1024 * 1024:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None

    ui = payload.get("ui")
    if ui is None:
        ui = {}
    elif not isinstance(ui, dict):
        return None

    setup_host = ui.get("setup_host", "127.0.0.1")
    if not isinstance(setup_host, str):
        return None
    setup_host = setup_host or "127.0.0.1"

    setup_port = ui.get("setup_port", 5123)
    if isinstance(setup_port, bool) or not isinstance(setup_port, int) or not 1 <= setup_port <= 65535:
        return None

    remote_access = payload.get("remote_access")
    if remote_access is None:
        remote_access = {}
    elif not isinstance(remote_access, dict):
        return None
    vibe_cloud = remote_access.get("vibe_cloud")
    if vibe_cloud is None:
        vibe_cloud = {}
    elif not isinstance(vibe_cloud, dict):
        return None
    cloud_enabled = vibe_cloud.get("enabled", False)
    if not isinstance(cloud_enabled, bool):
        return None

    normalized = setup_host.strip()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
        if not normalized:
            return None
    if cloud_enabled:
        if normalized.lower() == "localhost":
            return None
        import ipaddress

        try:
            address = ipaddress.ip_address(normalized)
        except ValueError:
            address = None
        if address is not None and address.is_loopback:
            bind_host = address.compressed
        elif normalized in {"::", "::0"} or ":" in normalized:
            bind_host = "::"
        else:
            bind_host = "0.0.0.0"
    else:
        bind_host = setup_host
    return bind_host, setup_port


def _cmd_desktop_endpoint_fast() -> int:
    """Fast entrypoint for exact ``vibe desktop endpoint --json`` CLI invocations."""
    if sys.modules.get("vibe.runtime") is not None or _ensure_config is not _DEFAULT_ENSURE_CONFIG:
        return cmd_desktop_endpoint()
    _guard_cli_default_state_migration()
    fast_fields = _fast_desktop_endpoint_origin_fields()
    if fast_fields is None:
        return cmd_desktop_endpoint()
    from vibe.desktop_runtime import desktop_endpoint_payload

    bind_host, setup_port = fast_fields
    replaced = _own_desktop_runtime_outside_session()
    if replaced is not None:
        print(f"This app's Runtime {replaced}; its start replaces it.", file=sys.stderr)
    payload = desktop_endpoint_payload(bind_host, setup_port, replace_runtime=replaced is not None)
    print(json.dumps(payload, separators=(",", ":")))
    return 0


def cmd_desktop_endpoint() -> int:
    """Print the desktop shell's loopback endpoint descriptor.

    The shell adopts its own Runtime when it is ready, without starting
    anything. The descriptor therefore also tells the shell when that Runtime
    is one its start would replace, so it starts instead of adopting.
    """
    from vibe.desktop_runtime import desktop_endpoint_payload

    _guard_cli_default_state_migration()
    config = _ensure_config()
    bind_host = _desktop_endpoint_bind_host(config)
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


def _start_as_the_program_that_came_out() -> None:
    """Begin this `vibe start` again after a change of program.

    The loader chose this process's program before the change had ended. Should
    the new service be gone again by now, the old one would be started for the
    new pages. A command that only starts Avibe on its way goes on as it is.
    """

    command = list(sys.orig_argv)
    for index in range(1, len(command) - 1):
        if command[index : index + 2] == ["-m", "vibe"] and command[index + 2 : index + 3] in ([], ["start"]):
            os.execv(sys.executable, [sys.executable, *command[1:]])


def _start_from_cli(**kwargs) -> int:
    try:
        return cmd_start(**kwargs)
    except _ServiceStartFailed as exc:
        # cmd_start has already rolled back both children it owned.
        print(exc, file=sys.stderr)
        return 1


def cmd_vibe():
    """Compatibility default: bare `vibe` starts services and opens the Web UI."""
    return _start_from_cli()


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
        return runtime.service_occupant_pid() is not None or bool(runtime.extra_service_process_pids())
    try:
        raw_pid = read_snapshot(pid_path, encoding="utf-8").strip()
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
    "unverified_home": (
        "ERROR: Process {pid} is recorded in this home's pid file but could not be shown to belong to this Avibe home, so it was left running.",
        "process home unverified",
    ),
    "service": ("ERROR: Avibe service did not stop; preserving pidfile and aborting.", "service stop failed"),
    "ui": ("ERROR: Avibe UI did not stop; preserving pidfile and aborting.", "ui stop failed"),
    "installer": ("ERROR: Desktop backend installer processes did not stop.", "desktop backend install drain failed"),
    "opencode": ("ERROR: The OpenCode server this Runtime started did not stop.", "opencode stop failed"),
    "unknown": ("ERROR: A process this Runtime started could not be identified and was left running.", "unidentified runtime process left running"),
    "remote_access": ("ERROR: The remote access tunnel could not be stopped.", "remote access stop failed"),
}


def _stop_failed(
    part: str,
    write_status: Callable[..., None] | None = None,
    *,
    pid: int | None = None,
) -> int:
    message, detail = _STOP_FAILURES[part]
    if "{pid}" in message:
        if pid is None:
            raise ValueError(f"_stop_failed({part!r}) requires pid")
        message = message.format(pid=pid)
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
    runtime.desktop_service_lock_presence(while_absent=_stop_engine_and_avault_agent)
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


def _stop_avault_agent() -> None:
    """End the resident avault agent, and with it the approved Protected windows it holds.

    It outlives its service so that a restart or an update keeps them, neither of which comes here.
    Called only while holding the free service lock; what is left ends with a later start.
    """

    try:
        from vibe.avault_agent import AvaultAgentManager

        AvaultAgentManager().end_with_the_home()
    except Exception:
        logger.warning("Could not end the resident avault agent", exc_info=True)


def _stop_engine_and_avault_agent() -> None:
    _stop_model_hub_engine()
    _stop_avault_agent()


def _stop_what_the_service_left() -> None:
    _stop_jobs()
    _stop_engine_and_avault_agent()


def _desktop_managed_stop_refusal_message() -> str:
    # CLI stderr stays English regardless of config.language (AGENTS.md).
    key = "desktopRuntime.stopRefusedWindows" if sys.platform == "win32" else "desktopRuntime.stopRefused"
    return i18n_t(key, "en")


def _execute_home_stop(
    *,
    provenance: frozenset[str],
    refuse_desktop_managed: bool,
    check_provenance: bool = True,
) -> int:
    from vibe import runtime

    if check_provenance and _desktop_provenance_refused("stop", runtime_ids=provenance):
        return 3
    service_was_running = _pid_file_points_to_live_process(paths.get_runtime_pid_path())
    ui_was_running = _pid_file_points_to_live_process(paths.get_runtime_ui_pid_path())

    try:
        service_stopped = runtime.stop_service(
            runtime_ids=provenance,
            shutdown_reason="full_stop",
            refuse_desktop_managed=refuse_desktop_managed,
        )
        ui_stopped = runtime.stop_ui(
            runtime_ids=provenance,
            refuse_desktop_managed=refuse_desktop_managed,
        )
    except runtime.DesktopManagedStopRefused:
        print(_desktop_managed_stop_refusal_message(), file=sys.stderr)
        return 3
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
        unverified_pid = runtime.recorded_home_unverified(paths.get_runtime_pid_path())
        return (
            _stop_failed("unverified_home", pid=unverified_pid)
            if unverified_pid is not None
            else _stop_failed("service")
        )
    if ui_was_running and ui_stopped is False:
        unverified_pid = runtime.recorded_home_unverified(paths.get_runtime_ui_pid_path())
        return (
            _stop_failed("unverified_home", pid=unverified_pid)
            if unverified_pid is not None
            else _stop_failed("ui")
        )
    if not installers_reaped:
        return _stop_failed("installer")

    _write_status("stopped")
    return 0


def cmd_desktop_program(*, use: str | None, back: bool) -> int:
    """Which program this desktop Runtime runs (docs/plans/program-layer.md), or a change of it as from the update panel."""
    from vibe import api

    if use is None and not back:
        print(json.dumps(api.program_layer_status(), indent=2))
        return 0
    result = api.change_program("back" if back else str(use))
    print(json.dumps(result, indent=2))
    return 1 if result.get("ok") is False else 0


def cmd_desktop_stop_home(expect_runtime_id: str) -> int:
    """Desktop-only home-scoped rollback stop (never shared with plain ``vibe stop``)."""
    from vibe.desktop_runtime import (
        DESKTOP_RUNTIME_ID_ENV,
        DESKTOP_SHELL_ENV,
        desktop_caller_provenance,
        desktop_runtime_id,
    )

    if os.environ.get(DESKTOP_SHELL_ENV) != "1":
        _print_stop_json({"reason": "desktop_shell_required"})
        return 3
    if desktop_runtime_id({DESKTOP_RUNTIME_ID_ENV: expect_runtime_id}) != expect_runtime_id:
        _print_stop_json({"reason": "invalid_runtime_id"})
        return 3
    caller_provenance = desktop_caller_provenance()
    if caller_provenance != {expect_runtime_id}:
        _print_stop_json({"reason": "runtime_id_mismatch"})
        return 3
    return _execute_home_stop(
        provenance=frozenset({expect_runtime_id}),
        refuse_desktop_managed=False,
    )


def _agent_session_in_stop_home() -> str | None:
    # An accident guard for shell substitution, not a security boundary.
    session_id = _default_session_id_from_caller(caller_context_from_env())
    if not session_id:
        return None

    from core.managed_skills import BUILTIN_SKILLS_ROOT_ENV

    # All backends bind the service's catalog before a command can retarget AVIBE_HOME.
    # Prefer that origin: even distinct homes can have the same Bot Session ID.
    root = os.environ.get(BUILTIN_SKILLS_ROOT_ENV)
    if root and Path(root).name == "builtin-skills":
        origin = paths.physical_home(Path(root).parent)
        target = paths.physical_home(paths.get_vibe_remote_dir())
        if origin == target:
            return session_id
        try:
            return session_id if origin.samefile(target) else None
        except OSError:
            return None

    # If catalog publication failed, only count a live service in our process tree.
    # A copied home can have identical Session rows and stale pidfiles, but not the lock.
    from vibe import runtime

    # The usual service_lock_holder_pid() prepares the home, even for an empty guest.
    try:
        with runtime.get_service_lock_path().open("r", encoding="utf-8") as lock:
            if runtime._take_lock_file(lock):
                runtime._unlock_file(lock)
                return None
            holder = runtime._lock_file_pid(lock)
    except (OSError, UnicodeError):
        return None
    return session_id if holder is not None and holder in runtime._own_lineage() else None


def cmd_stop(*, expect_runtime_id: str | None = None):
    from vibe import runtime
    from vibe.desktop_runtime import desktop_caller_provenance
    from vibe.upgrade import is_desktop_managed_runtime

    if expect_runtime_id is not None:
        return _stop_expected_desktop_runtime(expect_runtime_id)

    # The service and UI are asked first, so a refusal stops nothing, and
    # again by each stop of the processes it is about to signal, so a Runtime
    # that took over in between is refused too. An OpenCode server of another
    # Runtime is left running.
    provenance = desktop_caller_provenance()
    if _desktop_provenance_refused("stop", runtime_ids=provenance):
        return 3

    caller_managed = is_desktop_managed_runtime()
    target_state = runtime.desktop_managed_target_state(
        require_managed_flag=bool(provenance) and not caller_managed,
    )
    if target_state == "managed" or (
        target_state == "absent"
        and caller_managed
        and runtime._desktop_app_still_installed(os.environ)
    ):
        print(_desktop_managed_stop_refusal_message(), file=sys.stderr)
        return 3

    session_id = _agent_session_in_stop_home()
    if session_id:
        label = session_id if session_id.isprintable() else ascii(session_id)[1:-1]
        print(
            f"Not stopped: this shell belongs to an Agent Session ({label}). "
            "Avibe is stopped by its user, from their own terminal, the tray or the app.",
            file=sys.stderr,
        )
        return 3

    return _execute_home_stop(
        provenance=provenance,
        refuse_desktop_managed=True,
        check_provenance=False,
    )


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


def _vault_wal_cleanup_status() -> dict:
    """Never initialize or migrate the database to obtain optional diagnostics."""
    try:
        path = paths.get_sqlite_state_path()
        if path.is_file():
            from storage.db import sqlite_engine_scope
            from storage.vault_service import wal_cleanup_owed_diagnostics

            with sqlite_engine_scope(path, read_only=True) as engine, engine.connect() as conn:
                diag = wal_cleanup_owed_diagnostics(conn)
            if diag["pending"]:
                return {"vault_wal_cleanup_owed": diag}
    except Exception:
        # Status and doctor must also work on an unreadable or partial install.
        pass
    return {}


def cmd_status():
    from core.update_checker import UpdateState
    from vibe.upgrade import blocked_upgrade_for_cli, last_package_space_check, package_space_detail

    payload = _present_status_device_storage(json.loads(_render_status()))
    payload.update(last_package_space_check())
    payload.update(_vault_wal_cleanup_status())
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


_REMOTE_BINDING_REFUSED_STATUS = (
    "Remote access isn't connected: this computer's binding is no longer valid. Bind again to restore it."
)


def _connector_confirmed_stopped(result: dict) -> bool:
    """True only when backend status explicitly confirms every tracked connector slot is stopped."""
    return (
        result.get("connector_presence") == "stopped"
        and result.get("running") is False
        and result.get("pid_state") != "unknown"
    )


def _connector_presence_not_stopped(result: dict) -> bool:
    """True when backend reports a non-stopped connector presence (`running`, `unknown`, or newer/unreadable)."""
    return "connector_presence" in result and result.get("connector_presence") != "stopped"


def _is_refused_and_stopped(result: dict) -> bool:
    """True only when avibe.bot refused the binding AND every tracked connector is confirmed stopped."""
    return (
        bool(result.get("ok"))
        and result.get("binding_state") == "binding_rejected"
        and _connector_confirmed_stopped(result)
    )


def _remote_access_result_status(result: dict) -> str:
    if not result.get("ok"):
        return "error"
    if _is_refused_and_stopped(result):
        return _REMOTE_BINDING_REFUSED_STATUS
    if result.get("running") or result.get("connector_presence") == "running":
        return "running"
    if result.get("paired"):
        return "bound"
    if result.get("enabled"):
        return "enabled"
    return "not bound"


def _tunnel_connected(result: dict) -> bool | None:
    """Whether Cloudflare has a connection of the running tunnel. None where it does not run or cannot be asked."""
    from vibe import remote_access

    if result.get("running") and remote_access._running_connector_has_metrics(result.get("pid")):
        return remote_access.connector_connects(within=1.0)
    return None


def _avibe_behind(result: dict) -> str | None:
    """How this computer's own Avibe is, where the address hangs on it: bound, and remote access on."""
    from vibe import remote_access

    return remote_access.avibe_state() if result.get("paired") and result.get("enabled") else None


_AVIBE_BEHIND = {
    "not_running": "Avibe: not running, so the address does not open. Start it: vibe start",
    "not_answering": "Avibe: running, but it does not answer yet. If this lasts, run: vibe start",
}
_OPEN_LATER = {
    "avibe_not_running": "Once Avibe runs, open:",
    "avibe_not_answering": "Once Avibe answers, open:",
}
_RUNNING_TUNNEL = {True: "connected", False: "running, not connected to Cloudflare", None: "running"}


def _reconnects_by_off_and_on(result: dict) -> bool:
    """Whether that is the one thing to do: not beside an error, a binding or an Avibe that needs something else."""
    return (
        result.get("local_reconnect_available") is True
        and bool(result.get("ok") and result.get("enabled") and result.get("paired"))
        and result.get("pid_state") != "unknown"
        and result.get("binding_state") not in _REMOTE_BINDING_STATUS_LINES
        and result.get("avibe") not in _AVIBE_BEHIND
    )


def _print_remote_status(result: dict) -> None:
    refused = _is_refused_and_stopped(result)
    print("Remote access:")
    print(f"  Status: {_remote_access_result_status(result)}")
    public_url = result.get("public_url")
    if public_url:
        print(f"  URL: {public_url}")
    if result.get("paired") is not None:
        print(f"  Bound: {'yes' if result.get('paired') else 'no'}")
    if result.get("enabled") is not None:
        print(f"  Enabled: {'yes' if result.get('enabled') else 'no'}")
    if not refused and result.get("running") is not None:
        if result.get("running") or result.get("connector_presence") == "running":
            print(f"  Tunnel: {_RUNNING_TUNNEL[result.get('tunnel_connected')]}")
        elif _connector_presence_not_stopped(result) or (
            result.get("binding_state") == "binding_rejected" and not _connector_confirmed_stopped(result)
        ):
            pass  # Do not claim stopped or waiting when secondary slots are unknown or unconfirmed.
        elif download := result.get("cloudflared_download"):
            total = f" of {download['total_bytes']:,}" if "total_bytes" in download else ""
            print(f"  Tunnel: downloading cloudflared ({download['downloaded_bytes']:,}{total} bytes)")
        elif _reconnects_by_off_and_on(result):
            print("  Remote access isn't connected. Turn it off and on again on this computer.")
        elif result.get("connector_requested") and result.get("enabled") and result.get("paired"):
            stage = "waiting to start" if result.get("binary_found") else "waiting for cloudflared"
            print(f"  Tunnel: {stage}")
        else:
            print("  Tunnel: stopped")
    if not refused and result.get("avibe") in _AVIBE_BEHIND:
        print(f"  {_AVIBE_BEHIND[result['avibe']]}")
    if result.get("binary_found") is not None:
        print(f"  cloudflared: {'found' if result.get('binary_found') else 'not found'}")
    direct = result.get("direct")
    if not refused and isinstance(direct, dict):
        print(f"  Direct paths: {'enabled' if direct.get('enabled') else 'disabled'}")
        print(f"  Direct state: {direct.get('state') or 'unknown'} ({direct.get('reason') or 'unknown'})")
        if direct.get("certificate_not_after"):
            print(f"  Direct certificate expiry: {direct['certificate_not_after']}")
        print(f"  Direct transport: {'running' if direct.get('transport_running') else 'stopped'}")
    if waiting := result.get("new_devices_waiting"):
        print(f"  New devices: {waiting} waiting for a yes. Answer: vibe remote allow")
    if link := result.get("login"):
        print(f"  Sign-in: a link is waiting until {link['expires_at']}. See: vibe remote login --wait")
    if refused:
        print("  Next: vibe remote login")
    else:
        binding_line = _REMOTE_BINDING_STATUS_LINES.get(result.get("binding_state"))
        if binding_line:
            print(f"  Binding: {binding_line}")
    if result.get("error"):
        print(f"  Error: {result.get('error')}")
    if result.get("detail"):
        print(f"  Detail: {result.get('detail')}")


#: Binding states that need the person at this computer; ordinary states add no line.
_REMOTE_BINDING_STATUS_LINES = {
    "binding_rejected": "refused by avibe.bot. Bind again, with the same address if you like: vibe remote login",
    "pairing_recovery_required": "an earlier attempt is unfinished. Continue it: vibe remote rebind",
    "resetting": "a reset is unfinished. Continue it: vibe remote rebind",
    "unbinding": "being removed on avibe.bot. See: vibe remote rebind",
    "reset_repair_required": "a reset cannot finish. See: vibe remote rebind",
    "needs_reentry": "damaged or missing. Sign in again: vibe remote login",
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
    "Binding saved. Remote access is disabled in this computer's settings and stays disabled."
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


def _print_remote_pair_failure(result: dict) -> None:
    error_code = str(result.get("error") or "unknown_error")
    if error_code in {"invalid_pairing_key", "pairing_key_expired", "pairing_key_used"}:
        print("This pairing key is not valid any more: it was used or replaced, or it has expired.", file=sys.stderr)
        print("Bind this computer by signing in instead, without a key:", file=sys.stderr)
        print("  vibe remote login", file=sys.stderr)
        return
    if error_code in {"pairing_request_failed", "backend_http_error"}:
        print("Could not reach Avibe Cloud.", file=sys.stderr)
        print("Check your network connection, then run:", file=sys.stderr)
        print("  vibe remote pair", file=sys.stderr)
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
        print("  vibe remote pair", file=sys.stderr)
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
        print("The record of the failed attempt was cleared. Bind this computer by signing in:", file=sys.stderr)
        print("  vibe remote login", file=sys.stderr)
        return
    if error_code == "invalid_pairing_response":
        print("Avibe Cloud returned incomplete pairing data.", file=sys.stderr)
        print("Bind this computer by signing in instead:", file=sys.stderr)
        print("  vibe remote login", file=sys.stderr)
        return
    print(f"Remote access setup failed: {error_code}", file=sys.stderr)
    if result.get("detail"):
        print(f"Detail: {result['detail']}", file=sys.stderr)
    print("Run 'vibe remote' to see what to do next.", file=sys.stderr)


def _print_remote_start_failure(start_result: dict) -> None:
    error_code = str(start_result.get("error") or "unknown_error")
    if error_code != "remote_access_disabled":
        print("This computer is bound, but the tunnel did not start.", file=sys.stderr)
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


def _print_remote_pair_success(result: dict, start_result: dict, *, binding_reported: bool) -> None:
    print("")
    if start_result.get("pending"):
        if public_url := result.get("public_url"):
            print(f"Remote URL: {public_url}")
        print("Avibe will prepare and start the tunnel in the background.")
        print("  vibe remote status   Check preparation and tunnel status")
        return
    if not start_result.get("ok"):
        if not binding_reported:
            print("Step 3: Binding saved")
        _print_remote_start_failure(start_result)
        return
    from vibe import remote_rebind

    closed = remote_rebind.what_keeps_it_closed()
    connected = closed is None
    if connected:
        if remote_rebind.until_it_opens():
            print("Step 3: Remote access is ready")
    else:
        if not binding_reported:
            print("Step 3: Binding saved")
        print(remote_rebind.TEXT[closed])
        print("")
    public_url = result.get("public_url")
    if public_url:
        print("Open:" if connected else _OPEN_LATER.get(closed, "Once it is connected, open:"))
        print(f"  {public_url}")
        print("")
        print("This URL opens the Web UI for this local Avibe instance.")
        print("When you open it, sign in with the same avibe.bot account to continue.")
    if connected:
        print("Tunnel: connected")
    print("")
    print("Useful commands:")
    print("  vibe remote status   Check the remote URL and tunnel status")
    print("  vibe remote start    Start the tunnel again after a reboot or stop")
    print("  vibe remote stop     Stop remote access without deleting the binding")


def _print_remote_already_configured(result: dict) -> None:
    print("Remote access is already configured.")
    connected, behind = _tunnel_connected(result), _avibe_behind(result)
    public_url = result.get("public_url")
    if public_url:
        print("")
        opens = result.get("running") and connected is not False
        print(_OPEN_LATER.get(f"avibe_{behind}", "Open:" if opens else "Once it is connected, open:"))
        print(f"  {public_url}")
        print("")
        print("When you open this URL, sign in with the same avibe.bot account to access this local Web UI.")
    print("")
    if result.get("running") or result.get("connector_presence") == "running":
        print(f"Tunnel: {_RUNNING_TUNNEL[connected]}")
    elif not _connector_presence_not_stopped(result):
        print("Tunnel: stopped")
    if behind in _AVIBE_BEHIND:
        print(_AVIBE_BEHIND[behind])
    print("")
    print("Useful commands:")
    print("  vibe remote status   Show the remote URL and tunnel status")
    print("  vibe remote start    Start the tunnel again after a reboot or stop")
    print("  vibe remote stop     Temporarily disable remote access")
    print("")
    print("To bind this computer to another account, or as a new one:")
    print("  vibe remote rebind")
    print("To change the domain, open Devices in Avibe.")


def _run_remote_pair(args) -> int:
    from vibe import remote_access

    pending_operation_exists = remote_access.pending_pairing_record_exists()
    # Bare ``vibe remote`` is admitted at the management floor so it can report what is
    # configured, but a saved pairing it finishes writes this machine's identity, as
    # ``vibe remote pair`` does. Refuse here, before anything is resumed or a key is spent.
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

    from vibe import remote_login_agent

    if remote_login_agent._inside_avibe():  # As for `vibe remote login`, and before anything is read or resumed.
        if getattr(args, "json", False):
            _print_cli_payload("remote_pair", ok=False, error="inside_avibe", hint=remote_login_agent.TEXT["inside"])
        else:
            print(remote_login_agent.TEXT["inside"], file=sys.stderr)
        return 1

    provided_pairing_key = (getattr(args, "pairing_key", None) or "").strip()
    pairing_key = provided_pairing_key
    if not pairing_key and not pending_operation_exists:
        from vibe.remote_login import TEXT as login_text

        # Whoever comes from avibe.bot's page for older versions has a key: ask for it first. A script gives it on
        # stdin, also with --json, so that it stays out of the command line.
        try:
            pairing_key = getpass.getpass(login_text["key_prompt"]).strip()
        except (EOFError, KeyboardInterrupt):
            print("", file=sys.stderr)
        if not pairing_key:
            if getattr(args, "json", False):
                _print_cli_payload("remote_pair", ok=False, error="missing_pairing_key", hint="Run 'vibe remote login'.")
            else:
                print(login_text["no_key"], file=sys.stderr)
            return 1

    json_output = getattr(args, "json", False)
    if remote_login_agent.still_runs():
        if json_output:
            _print_cli_payload("remote_pair", ok=False, error="sign_in_link_waiting", hint="Run 'vibe remote login --wait'.")
        return 1
    if not json_output:
        print("Pairing this device with Avibe Cloud remote access...", flush=True)
    binding_reported = False

    def report_binding():
        nonlocal binding_reported
        binding_reported = True
        print("Binding saved. Preparing the remote access tunnel...",
              file=sys.stderr if json_output else sys.stdout, flush=True)

    result = remote_access.pair_for_cli(
        pairing_key,
        getattr(args, "backend_url", "https://avibe.bot"),
        getattr(args, "device_name", "avibe"),
        on_bound=report_binding,
    )
    start_result = result.get("start") if isinstance(result.get("start"), dict) else {}
    # Pairing over a computer whose remote access was off keeps it off and starts
    # no tunnel. That is the result asked for, not a failed start.
    kept_off = bool(result.get("ok")) and "start" not in result
    # Disabled in settings is one state however the pairing reported it: with no start
    # at all, or with a start that the setting refused.
    settings_disabled = bool(result.get("ok")) and result.get("enabled") is False and (
        kept_off or start_result.get("error") == "remote_access_disabled")
    command_ok = bool(result.get("ok") and (
        kept_off or settings_disabled or start_result.get("ok") or start_result.get("pending")
    ))
    if json_output:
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
        print("Binding saved. Remote access was off on this computer and stays off.")
        print("Turn it on with:")
        print("  vibe remote start")
        return 0
    _print_remote_pair_success(result, start_result, binding_reported=binding_reported)
    return 0 if command_ok else 1


def cmd_remote_pair(args):
    return _run_remote_pair(args)


def cmd_remote_login(args):
    from vibe import remote_login, remote_login_agent

    if getattr(args, "carry", False):
        return remote_login_agent.carry()
    if (named := getattr(args, "account", None)) is not None:
        return remote_login_agent.start(named)
    if getattr(args, "wait", False):
        return remote_login_agent.wait()
    if getattr(args, "cancel", False):
        return remote_login_agent.cancel()
    return remote_login.run(again=getattr(args, "remote_command", None) == "login")


def cmd_remote_setup(args):
    """Bare `vibe remote`: finishes a saved pairing, otherwise the sign-in."""
    from vibe import remote_access, remote_login

    if remote_access.pending_pairing_record_exists() and remote_login.state() not in ("unanswered", "held_unanswered"):
        return _run_remote_pair(args)
    return cmd_remote_login(args)


def cmd_remote_rebind(args):
    from vibe import remote_login_agent, remote_rebind

    if remote_rebind._interactive() and remote_login_agent.still_runs():
        return 1
    return remote_rebind.run()


def cmd_remote_allow(args):
    from vibe import remote_allow

    return remote_allow.run()


def cmd_remote_reset(args):
    from vibe import remote_login_agent, remote_rebind

    if remote_rebind._interactive() and remote_login_agent.still_runs():
        return 1
    return remote_rebind.run_reset()


def cmd_remote_status(args):
    from vibe import remote_access, remote_rebind

    try:
        from config.v2_config import V2Config

        config = V2Config.load()
    except Exception:
        config = None  # status() reports its defaults for a config that does not load.
    result = remote_access.status(config)
    result["connector_requested"] = remote_access.connector_requested()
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
    json_mode = bool(getattr(args, "json", False))
    refused_stopped = _is_refused_and_stopped(result)
    if json_mode or not refused_stopped:
        if (connected := _tunnel_connected(result)) is not None:
            result["tunnel_connected"] = connected
        if behind := _avibe_behind(result):
            result["avibe"] = behind
    if result.get("paired") and result.get("enabled") and not result.get("running"):
        from core.cloudflared_runtime import CloudflaredRuntimeManager

        if download := CloudflaredRuntimeManager().download_progress():
            result["cloudflared_download"] = download
    if config is not None and (json_mode or not refused_stopped):
        # The direct lifecycle lives in the UI process. This one only knows
        # the setting, so ask the owner as `remote direct status` does: one
        # bounded local read, and this process's own answer when none comes.
        try:
            live_direct = remote_access.live_direct_status(config)
        except Exception:
            live_direct = None  # The direct block is extra; status itself must still print.
        if live_direct is not None:
            result["direct"] = live_direct
    from vibe import remote_allow, remote_login_agent

    if config is not None and result.get("paired") and (waiting := remote_allow.waiting_count(config)):
        result["new_devices_waiting"] = waiting
    if link := remote_login_agent.waiting():
        result["login"] = {"state": "waiting", "expires_at": link["expires_at"]}
    if json_mode:
        from vibe import tunnel_renewal
        if tunnel_renewal.ENABLED:
            tunnel_renewal.reporting(config, result)
            result.update(tunnel_renewal.status(config))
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
            if (behind := remote_access.avibe_state()) in _AVIBE_BEHIND:
                print(_AVIBE_BEHIND[behind])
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
    from vibe import remote_access, remote_login_agent

    # The person's word, not that of whatever Avibe started: that has no say over a link.
    unsettled = not remote_login_agent._inside_avibe() and remote_login_agent.still_runs()
    result = remote_access.stop()
    if unsettled:  # What still runs may bind this computer and turn it on after us: not a finished stop.
        print(remote_login_agent.TEXT["stop_again"], file=sys.stderr)
        if result.get("ok"):
            result = {**result, "ok": False, "error": "sign_in_link_waiting"}
    if getattr(args, "json", False):
        _print_cli_payload("remote_stop", **result)
    elif result.get("error") != "sign_in_link_waiting":  # That one is said above.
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
        from vibe.system_secrets import remote_config_lock

        with remote_config_lock():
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
        from vibe.system_secrets import remote_config_lock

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
        with remote_config_lock():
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


def cmd_show_list(args):
    from vibe.cli_show import cmd_show_list as _impl

    return _impl(args)


def cmd_show_new(args):
    from vibe.cli_show import cmd_show_new as _impl

    return _impl(args)


def cmd_show_path(args):
    from vibe.cli_show import cmd_show_path as _impl

    return _impl(args)


def _prewarm_show_page_session_best_effort(
    session_id: str,
    *,
    context: str,
) -> None:
    from vibe.cli_show import _prewarm_show_page_session_best_effort as _impl

    return _impl(session_id, context=context)


def cmd_show_status(args):
    from vibe.cli_show import cmd_show_status as _impl

    return _impl(args)


def cmd_show_update(args):
    from vibe.cli_show import cmd_show_update as _impl

    return _impl(args)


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
    from vibe.cli_show import _local_show_events_targets as _impl

    return _impl(session_id)


def _local_show_events_url(session_id: str) -> str | None:
    from vibe.cli_show import _local_show_events_url as _impl

    return _impl(session_id)


def _reserve_dispatching_show_event(session_id: str, payload: dict) -> None:
    from vibe.cli_show import _reserve_dispatching_show_event as _impl

    return _impl(session_id, payload)


def _post_show_event_to_live_ui(session_id: str, payload: dict) -> dict | None:
    from vibe.cli_show import _post_show_event_to_live_ui as _impl

    return _impl(session_id, payload)


def _resolve_show_event_after_ambiguous_live_timeout(
    session_id: str,
    payload: dict,
    *,
    wait_seconds: float = 15.0,
) -> dict | None:
    from vibe.cli_show import _resolve_show_event_after_ambiguous_live_timeout as _impl

    return _impl(session_id, payload, wait_seconds=wait_seconds)


def _post_show_mark_to_live_ui(session_id: str, payload: dict) -> dict | None:
    from vibe.cli_show import _post_show_mark_to_live_ui as _impl

    return _impl(session_id, payload)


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


def cmd_show_mark(args):
    from vibe.cli_show import cmd_show_mark as _impl

    return _impl(args)


def cmd_show_reply(args):
    from vibe.cli_show import cmd_show_reply as _impl

    return _impl(args)


def cmd_show_marks(args):
    from vibe.cli_show import cmd_show_marks as _impl

    return _impl(args)


def cmd_show_unmark(args):
    from vibe.cli_show import cmd_show_unmark as _impl

    return _impl(args)


def cmd_show_event(args):
    from vibe.cli_show import cmd_show_event as _impl

    return _impl(args)


def cmd_show_annotate(args):
    from vibe.cli_show import cmd_show_annotate as _impl

    return _impl(args)


def cmd_show(args):
    from vibe.cli_show import cmd_show as _impl

    return _impl(args)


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
    cleanup = _vault_wal_cleanup_status()
    if getattr(args, "json", False):
        _print_cli_payload("doctor_report", **result, **cleanup)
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

    if cleanup:
        print(f"\n  vault_wal_cleanup_owed: {json.dumps(cleanup['vault_wal_cleanup_owed'])}")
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


_PREVIEWS_UNREAD_MESSAGE = (
    "\033[33mThere is no newer stable version. The list of previews could not be read; try again later.\033[0m"
)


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
    elif info.get("previews_unread"):
        print(_PREVIEWS_UNREAD_MESSAGE)
        return 1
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


@contextlib.contextmanager
def _say_that_it_goes_on(doing: str, every: float = 30.0):
    """Minutes without a word look like a hang: say from time to time that it still goes on, and for how long."""
    over = threading.Event()
    begun = time.monotonic()

    def tell() -> None:
        while not over.wait(every):
            try:
                print(f"{doing} {round(time.monotonic() - begun)} seconds so far.", flush=True)
            except (OSError, ValueError):
                return  # Nobody reads it any more.

    teller = threading.Thread(target=tell, name="upgrade-progress", daemon=True)
    teller.start()
    try:
        yield
    finally:
        over.set()
        teller.join(timeout=1)


def cmd_upgrade():
    """Upgrade avibe-os to the latest version."""
    from core.install_integrity import verify_python_environment
    from vibe.restart_supervisor import schedule_restart
    from vibe.upgrade import (
        UPGRADE_INSTALL_TIMEOUT_SECONDS,
        UpgradePythonError,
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
        upgrade_failure_help,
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
    elif info.get("previews_unread"):
        print(_PREVIEWS_UNREAD_MESSAGE)
        return 1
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
    if plan.preflight_error:
        print(f"\033[31mUpdate cannot be activated safely: {plan.preflight_error}\033[0m")
        return 1
    print(f"Using {plan.method}: {' '.join(plan.command)}")
    runtime_was_running = _runtime_process_was_running()
    if runtime_was_running:
        from vibe.restart_supervisor import remote_restart_refusal
        if refusal := remote_restart_refusal():
            print(refusal['message'], file=sys.stderr)
            return 3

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
            print("\nUpdating. This can take a few minutes.", flush=True)
            with _say_that_it_goes_on("Still updating."):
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
                    if isinstance(restart, dict) and restart.get('ok') is False:
                        message = restart['message']
                        restart = None
                        raise RuntimeError(message)
                except Exception as exc:
                    restart_error = exc
                    record_install_blocked_locked()
                    logger.debug("Upgrade installed, but restart scheduling failed: %s", exc)
        if result.returncode == 0:
            if not deferred_activation and restart is None and restart_error is None:
                # What matters first. What follows is about single tools, and none of it undoes the update, nor does an error in it.
                activation_committed = True
                print("\033[32mUpdate successful!\033[0m", flush=True)
                _prepare_show_runtime_after_install(current_vibe_path)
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
    except UpgradePythonError as exc:
        print(str(exc))
        if exc.stable:
            print("Your current version still works. To update, leave any virtual environment first.")
            if os.name == "nt":
                print("In PowerShell, run:")
                print("irm https://avibe.bot/install.ps1 | iex")
            else:
                print("Avibe will restart once, briefly interrupting work in progress. Run:")
                print("bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --restart'")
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
        print(upgrade_failure_help(e, plan.method))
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
    node_usable = bool(payload.get("node_available")) and payload.get("node_supported") is not False
    node_label = (
        "available"
        if node_usable
        else "managed"
        if payload.get("node_managed_available")
        else "missing"
    )
    print(f"  Node: {node_label}")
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
        from core.show_runtime import deferred_show_preparation
        from vibe.upgrade import is_automatic_runtime_prepare

        offline = True if getattr(args, "offline", False) else None
        force = bool(getattr(args, "force", False))
        deferred = (
            deferred_show_preparation(manager.status(offline=True))
            if not force and is_automatic_runtime_prepare()
            else None
        )
        payload = deferred if deferred is not None else manager.prepare(force=force, offline=offline)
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
            if payload.get("deferred"):
                pass
            elif runtime_prepared:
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
    from vibe.upgrade import (
        RUNTIME_PREPARE_AUTOMATIC_ENV,
        get_safe_cwd,
        should_skip_show_runtime_prepare,
    )

    if should_skip_show_runtime_prepare():
        print("\033[33mSkipping the tools that come with Avibe, because VIBE_INSTALL_SKIP_SHOW_RUNTIME is set.\033[0m")
        return
    executable = vibe_path or shutil.which("vibe")
    if not executable:
        print("\033[33mThe tools that come with Avibe were not prepared, because the vibe executable was not found.\033[0m")
        return
    safe_cwd = get_safe_cwd()
    env = os.environ.copy()
    env[RUNTIME_PREPARE_AUTOMATIC_ENV] = "1"
    print("Preparing the tools that come with Avibe.", flush=True)
    try:
        with _say_that_it_goes_on("Still preparing the tools."):
            result = subprocess.run(
                [executable, "runtime", "prepare", "--strict"],
                capture_output=True,
                text=True,
                cwd=safe_cwd,
                env=env,
                # 600s (not 300s): prepare now refreshes both the Show Runtime AND
                # askill, so budget for two installers nested in this one call.
                timeout=600,
                check=False,
            )
    except Exception as exc:
        said = "preparing its tools did not finish"
        detail = "It took longer than 10 minutes." if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
    else:
        said = "not all of its tools are ready"
        # Only the Show Runtime and Git decide the exit code. The others say on a line of their own that they are missing.
        detail = ((result.stderr or result.stdout).strip() if result.returncode else
                  "\n".join(line for line in (result.stderr or "").splitlines() if " not ready: " in line))
        if not result.returncode and not detail:
            return
    print(f"\033[33mAvibe is updated, but {said}:\033[0m")
    if detail:
        print(detail)
    print("To try again: vibe runtime prepare")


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
        try:
            config = V2Config.load()
        except FileNotFoundError:
            config = V2Config.default()  # Installed and never started: remote access is not on.
        cloud = config.remote_access.vibe_cloud
        if not (config.remote_access.provider == "vibe_cloud" and cloud.enabled and cloud.has_credential('tunnel_token')):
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
    from vibe.model_hub_runtime.installer import EngineRuntimeManager

    try:
        result = api.ensure_model_hub_engine_installed(
            force=force,
            offline=True if offline else None,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)}
    if result.get("ok"):
        try:
            # An older Avibe that still runs, or one that was stopped, has kept its own engine above. The
            # installer calls this before it starts the new version, whose engine is to be here by then.
            EngineRuntimeManager(offline=True if offline else None).fetch_packaged_archive()
        except Exception:  # noqa: BLE001
            logger.warning("The engine of this version could not be fetched beforehand", exc_info=True)
    return result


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
    from vibe.restart_supervisor import desktop_restart_plan, schedule_restart

    if runtime.offline_maintenance_holds_service_lock():
        print(_CLI_MAINTENANCE_LOCK_HELD_MESSAGE, file=sys.stderr)
        return 1
    if _desktop_provenance_refused("restart"):
        return 3
    launcher, refusal = desktop_restart_plan(cache_running_vibe_path())
    if refusal:
        print(refusal, file=sys.stderr)
        return 3

    result = schedule_restart(delay_seconds=delay_seconds, vibe_path=launcher, trigger="cli")
    if result.get('ok') is False:
        print(result['message'], file=sys.stderr)
        return 3
    print(f"Restart scheduled in {_format_restart_delay(delay_seconds)}." if delay_seconds else "Restart scheduled.")
    _print_restart_job(result)
    if delay_seconds:
        print("This command exits immediately; the restart supervisor will run in the background.")
    print("Run `vibe status` to inspect the restart result and database migration progress.")
    return 0


def _add_message_args(group, description: str) -> None:
    group.add_argument(
        "--message", metavar="TEXT",
        help=f"{description}: a plain line, no quotes, backticks or $",
    )
    group.add_argument(
        "--message-file", metavar="PATH",
        help="Read a UTF-8 file, or '-' for stdin (heredoc)",
    )


def build_parser(*, account_browser: bool = False):
    parser = VibeArgumentParser(prog="vibe")
    # What people type at any program to see that it is there; `vibe version` is the command in the help.
    parser.add_argument("--version", action="version", version=f"avibe-os {__version__}", help=argparse.SUPPRESS)
    subparsers = parser.add_subparsers(dest="command")
    from vibe.cli_box import add_box_parsers
    from vibe.cli_device_channel import add_device_parser
    from vibe.cli_send import add_retired_room_parser, add_send_parser
    from vibe.cli_surface import add_surface_parser
    from vibe.mail_cli import add_mail_parser
    from vibe.topic_cli import add_topic_parser

    add_send_parser(subparsers)
    add_box_parsers(subparsers)
    add_topic_parser(subparsers)
    add_device_parser(subparsers, account_browser=account_browser)
    add_surface_parser(subparsers)
    add_mail_parser(subparsers)
    add_retired_room_parser(subparsers)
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
    desktop_program_parser = desktop_subparsers.add_parser("program")
    desktop_program_change = desktop_program_parser.add_mutually_exclusive_group()
    desktop_program_change.add_argument("--use", metavar="LAYER")
    desktop_program_change.add_argument("--back", action="store_true")
    desktop_stop_home_parser = desktop_subparsers.add_parser("stop-home")
    desktop_stop_home_parser.add_argument("--expect-runtime-id", required=True, metavar="RUNTIME_ID")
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
        metavar="{run,js,js-reset,observe,zoom,activate,click,type,key,hotkey,scroll,drag,set-value,clipboard,launch,force-quit,cursor}",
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
            help="Save a window screenshot at this path, or desktop screenshots in this directory.",
        )
        command_parser.add_argument(
            "--json",
            action="store_true",
            help="Print the structured service response.",
        )

    computer_observe_parser = computer_subparsers.add_parser(
        "observe",
        help="Observe apps, windows, or this Session's capture policy",
        error_help_command="vibe computer observe --help",
        error_hint="Check the command syntax and run `vibe computer --help` for the Computer Use contract.",
    )
    computer_observe_subparsers = computer_observe_parser.add_subparsers(
        dest="computer_observe_command",
        metavar="{apps,windows,window,session,desktop}",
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
        (
            "session",
            "Read this Session's Computer Use state",
        ),
        (
            "desktop",
            "Observe every display and the window stack when full desktop control is on",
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
        ("desktop-input", "Send a typed action against a recent desktop frame when full desktop control is on"),
        ("set-value", "Set an observed control value"),
        ("select-file", "Select one local file in an open macOS file picker"),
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

    computer_cursor_parser = computer_subparsers.add_parser(
        "cursor",
        help="Restyle this Session's agent cursor",
        description="Select the overlay cursor theme for this Avibe Session. It delivers no input and cannot address another Session. Visibility belongs to the user.",
        error_help_command="vibe computer cursor --help",
        error_hint="Check the command syntax and run `vibe computer --help` for the Computer Use contract.",
    )
    computer_cursor_subparsers = computer_cursor_parser.add_subparsers(
        dest="computer_cursor_command",
        metavar="{theme}",
    )
    computer_cursor_subparsers.required = True
    for name, help_text in (
        ("theme", "Select an installed theme for this Session's cursor"),
    ):
        leaf = computer_cursor_subparsers.add_parser(
            name,
            help=help_text,
            error_help_command=f"vibe computer cursor {name} --help",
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
        description="Bind this computer to an avibe.bot account by signing in, or manage the remote-access tunnel.",
        epilog=_remote_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote --help",
        error_hint="Run 'vibe remote login' to bind this computer, or use one of the remote subcommands below.",
    )
    remote_subparsers = remote_parser.add_subparsers(
        dest="remote_command",
        metavar="[command]",
    )

    from vibe.remote_login import TEXT as _login_text

    remote_login_parser = remote_subparsers.add_parser(
        "login",
        help=_login_text["help"],
        description=_login_text["description"],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote login --help",
    )
    login_way = remote_login_parser.add_mutually_exclusive_group()
    login_way.add_argument(
        "--account", metavar="EMAIL",
        help=(
            "For an Agent outside Avibe: print the link and return. Ask the user which avibe.bot account to use; do not "
            "guess it or take it from git or a file. Only that account can then bind the computer"
        ),
    )
    login_way.add_argument("--wait", action="store_true", help="Wait for that link and say how it ended")
    login_way.add_argument("--cancel", action="store_true", help="End the link that is waiting")
    login_way.add_argument("--carry", action="store_true", help=argparse.SUPPRESS)

    remote_pair_parser = remote_subparsers.add_parser(
        "pair",
        help="Bind with a pairing key you already have (use login instead)",
        description="Redeem an Avibe Cloud pairing key, save remote-access config, and start the managed tunnel.",
        epilog=_remote_pair_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote pair --help",
        error_hint="Pass the pairing key, or run 'vibe remote login' to bind without one.",
    )
    remote_pair_parser.add_argument(
        "pairing_key",
        nargs="?",
        help="One-time pairing key from avibe.bot.",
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

    from vibe.remote_allow import TEXT as _allow_text
    from vibe.remote_rebind import TEXT as _rebind_text

    remote_subparsers.add_parser(
        "allow",
        help=_allow_text["help"],
        description=_allow_text["description"],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote allow --help",
    )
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
        description="Show binding, tunnel, and cloudflared status for Avibe Cloud remote access.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote status --help",
    )
    _add_json_flag(remote_status_parser)

    remote_start_parser = remote_subparsers.add_parser(
        "start",
        help="Start the remote-access tunnel",
        description="Start the managed cloudflared tunnel for the saved Avibe Cloud binding.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe remote start --help",
    )
    _add_json_flag(remote_start_parser)

    remote_stop_parser = remote_subparsers.add_parser(
        "stop",
        help="Stop the remote-access tunnel",
        description="Stop the managed cloudflared tunnel without deleting the saved binding.",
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
    project_show_parser = project_subparsers.add_parser(
        "show",
        help="Show a Project and its recent Sessions and Bot topics",
    )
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
        usage="%(prog)s [options] (--message TEXT | --message-file PATH)",
        description=(
            "Bring in somebody new: a background Session, or a fork of one. It answers with a letter. "
            "To write to a Bot or a Session that is there: vibe send. Needs Avibe running."
        ),
        epilog=_agent_run_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe agent run --help",
    )
    agent_run_parser.add_argument("--agent", metavar="NAME", help="Agent for a new Session (a fork: same backend only)")
    agent_run_parser.add_argument("--fork-session", metavar="ID", help="Fork this Session's context, backend, scope, and cwd")
    agent_run_parser.add_argument(
        "--fork-after-message", metavar="ID",
        help="With --fork-session, branch after this Antigravity reply (Avibe result message ID)",
    )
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
    agent_run_parser.add_argument("--title", metavar="TITLE", help="Name the new or forked Session; people see its title")
    agent_run_parser.add_argument("--model", help="The new Session's model ('vibe agent models')")
    agent_run_parser.add_argument("--reasoning-effort", metavar="EFFORT", help="Its reasoning effort")
    agent_run_parser.add_argument("--speed", choices=SESSION_SPEED_CHOICES, metavar="SPEED", help="fast or standard")
    agent_run_parser.add_argument("--cwd", metavar="DIR", help="Working directory for a new, unforked Session")
    agent_run_parser.add_argument(
        "--close-after",
        action="store_true",
        help="Release the new Session's runtime at the end",
    )
    # Gone, and still understood: each answers with the command to use now (``vibe.cli_agent.old_form``).
    for flag in ("--bot", "--session-id", "--callback-session-id"):
        agent_run_parser.add_argument(flag, help=argparse.SUPPRESS)
    for flag in ("--queue", "--no-reply", "--callback", "--no-callback"):
        agent_run_parser.add_argument(flag, action="store_true", help=argparse.SUPPRESS)
    agent_run_parser.add_argument("--sync", dest="sync_run", action="store_true", help=argparse.SUPPRESS)
    agent_run_parser.add_argument("--wait-timeout", type=float, help=argparse.SUPPRESS)
    agent_message_group = agent_run_parser.add_mutually_exclusive_group(required=True)
    _add_message_args(agent_message_group, "Message for the Agent")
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
        help="Change a Bot's display name, avatar, or voice",
        description=(
            "Change a Bot's display name, emoji avatar, or the voice that reads its answers aloud. Change its role, model, or instructions with "
            "`vibe agent update`. Bots are listed by recent use, so there is no position to set."
        ),
        error_help_command="vibe bot update --help",
    )
    bot_update_parser.add_argument("handle", help="Bot handle")
    bot_update_parser.add_argument("--name", help="New display name")
    add_avatar_args(bot_update_parser, clear=True)
    from core.bot_voices import BOT_VOICES

    bot_update_parser.add_argument(
        "--voice", choices=(*BOT_VOICES, "default"), metavar="VOICE",
        help="Voice on voice hardware: " + "; ".join(f"{voice} ({words})" for voice, words in BOT_VOICES.items())
        + "; or 'default'",
    )
    _add_json_noop(bot_update_parser)

    bot_remove_parser = bot_subparsers.add_parser(
        "remove",
        help=(
            "Remove the Bot role, keeping the Agent, Session, and directory. "
            "Its Tasks and Watches pause and go on after `vibe bot set`."
        ),
        error_help_command="vibe bot remove --help",
    )
    bot_remove_parser.add_argument("handle", help="Bot handle")
    _add_json_noop(bot_remove_parser)
    bot_speaking_parser = bot_subparsers.add_parser("speaking", add_help=False)
    bot_speaking_parser.add_argument("handle", choices=("+slip", "+every", "+claude", "+codex", "+opencode", "+antigravity", "+chatapps"))
    bot_speaking_parser.add_argument("value", nargs="?", choices=("on", "off"), default=None)
    _hide_subcommands(bot_subparsers, "speaking")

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
    runs_show_parser.add_argument("run_id", nargs="?", help="Its id, or what `vibe send` printed: main/57")
    _add_brief_arg(runs_show_parser, list_command="vibe runs list")
    _add_json_noop(runs_show_parser)
    runs_cancel_parser = runs_subparsers.add_parser(
        "cancel",
        help="Request best-effort cancellation for one run; a run already in the live Session turn stops that whole turn, like Session Stop",
    )
    runs_cancel_parser.add_argument("run_id")
    _add_json_noop(runs_cancel_parser)

    models_parser = subparsers.add_parser(
        "models",
        help="Model Hub: inspect models, sources and quota; generate or edit images",
        description=(
            "Inspect Model Hub, or generate and edit images through it. 'list' shows the models you can use; "
            "'sources', 'routes', 'tools', 'quota', 'usage' and 'status' show where they come from, how "
            "requests are routed, hosted tool settings, subscription quota and balances, token usage and engine status, "
            "and change nothing (use the Web UI to change settings). 'image' creates or edits images with an "
            "image model from 'vibe models list --type image' and saves them to disk."
        ),
        error_help_command="vibe models --help",
    )
    models_subparsers = models_parser.add_subparsers(
        dest="models_command", metavar="{list,image,sources,routes,tools,quota,usage,status}", required=True,
    )
    models_list_parser = models_subparsers.add_parser(
        "list",
        help="List available chat models (default) or image-generation models",
        error_help_command="vibe models list --help",
    )
    models_list_parser.add_argument("--type", choices=("chat", "image"), default="chat", help="Model type (default: chat)")
    models_target = models_list_parser.add_mutually_exclusive_group()
    models_target.add_argument("--agent", metavar="NAME", help="Agent name (chat only)")
    models_target.add_argument("--backend", choices=AGENT_BACKENDS, help="Chat backend (default: vibey)")
    models_list_parser.add_argument("--provider", help="Filter to one OpenCode provider id (chat only)")
    models_list_parser.add_argument("--model", help="Filter by exact model id")
    _add_pagination_args(
        models_list_parser, help_command="vibe models list --help",
        limit_default=f"{DEFAULT_PAGE_LIMIT} for chat and {MAX_PAGE_LIMIT} for image",
    )
    _add_json_noop(models_list_parser)

    image = models_subparsers.add_parser(
        "image",
        help="Generate or edit images",
        description=(
            "Generate an image from a prompt, or edit reference images, with a Model Hub image model,\n"
            "and save the result locally. Prints JSON with the saved files (path, mime_type, width,\n"
            "height, bytes), the model and source used, and the cost. Images go to\n"
            "state/media/generated-images/ under the Avibe home unless --out is given. Choose a model\n"
            "from 'vibe models list --type image'."
        ),
        epilog=(
            "examples:\n"
            "  vibe models image --prompt 'a lighthouse at dusk'\n"
            "  vibe models image --prompt 'make the sky pink' --image photo.png --option output_format=png --out edited.png\n"
            "  vibe models image --prompt 'a logo' --option background=transparent --out logo.png"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe models image --help",
    )
    prompt = image.add_mutually_exclusive_group(required=True)
    prompt.add_argument("--prompt", metavar="TEXT", help="Prompt describing the image or the edit")
    prompt.add_argument("--prompt-file", metavar="PATH", help="Read the prompt from a UTF-8 file (up to 64 KiB)")
    image.add_argument("--model", metavar="ID", help="Image model ID (default: the Model Hub's current default)")
    image.add_argument(
        "--image", metavar="PATH", action="append",
        help="Reference image to edit or build on (JPEG, PNG, GIF or WebP); repeat for up to 8",
    )
    image.add_argument("--size", help="Output size as pixels (1024x1024) or aspect ratio (16:9), if the model supports it")
    image.add_argument("--n", metavar="COUNT", default=1, help="How many images to make, 1 to 4 (default: 1)")
    image.add_argument(
        "--out", metavar="PATH",
        help="Save here instead of state/media/generated-images/: a file, or a directory (a trailing / or --n above 1 means directory)",
    )
    image.add_argument(
        "--option", action="append", metavar="KEY=VALUE",
        help="Provider-specific option, such as quality=high or background=transparent (repeatable)",
    )
    image.add_argument(
        "--options-json", action="append", metavar="JSON",
        help="Provider-specific options as one JSON object (repeatable; merged with --option)",
    )
    _add_json_noop(image)

    def models_read_parser(name, help_text):
        parser = models_subparsers.add_parser(name, help=help_text, error_help_command=f"vibe models {name} --help")
        _add_json_noop(parser)
        return parser

    sources = models_read_parser("sources", "List Model Hub sources with their health and per-model issues")
    sources.add_argument("--source", metavar="ID", help="Only this source")
    _add_pagination_args(sources, help_command="vibe models sources --help", limit_default=str(MAX_PAGE_LIMIT))

    routes = models_read_parser("routes", "Show a backend's source order and per-model routing chains")
    target = routes.add_mutually_exclusive_group()
    target.add_argument("--agent", metavar="NAME", help="Agent name (uses that Agent's backend)")
    target.add_argument(
        "--backend", choices=AGENT_BACKENDS, help="Backend (default: vibey; antigravity is always direct)",
    )
    routes.add_argument("--model", metavar="ID", help="Only this model's chain")

    tools = models_read_parser("tools", "Show hosted tool (web_search, x_search, web_fetch, image_generate) settings and status")
    tools.add_argument("--tool", choices=MODEL_HUB_TOOL_NAMES, help="Only this tool")

    quota = models_read_parser("quota", "Show subscription quota windows and the balances of API-key sources")
    quota.add_argument("--source", metavar="ID", help="Only print this source and the account it spends (does not limit --refresh)")
    quota.add_argument(
        "--refresh", action="store_true",
        help="Fetch fresh quota from all subscriptions instead of the cached reading (balances keep their own schedule)",
    )

    usage = models_read_parser("usage", "Show token usage and API-equivalent USD cost")
    period = usage.add_mutually_exclusive_group()
    period.add_argument("--window", action="append", metavar="{24h,7d,30d,60d}", help="Preset window (without --window or --days: the last 30 days)")
    period.add_argument("--days", metavar="N", help="Number of days (default: 30)")

    status = models_read_parser("status", "Show engine and runtime status and recent events")
    status.add_argument("--events-limit", type=int, default=20, help="Recent events (default: 20, maximum: 100)")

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

    who = subparsers.add_parser(
        'who',
        help='What waits on you, what you dispatched, what you wait on',
        usage='vibe who [ADDRESS] [--all] [--q WORDS] [--bot HANDLE | --session-id ID] [--json]\n       vibe who ADDRESS [--label WORD] [--unlabel WORD] [--json]',
        description='ADDRESS: one Bot (product) or one Session (sesr3l8q5w2n7); ADDRESS/NUMBER drops the number.',
        error_help_command='vibe who --help',
    )
    who.add_argument('--all', action='store_true', help='Without an address: also list Bots and Sessions live or active in the last 24 hours (at most 100); with a Bot: more matters and 24 hours of peers')
    who.add_argument('--q', metavar='WORDS', help='Search visible Bots and Sessions active in the last 24 hours matching any of the words')
    who.add_argument('--label', metavar='WORD', action='append', help="Give a Bot (product) or a contact (qa@harbor) one of your user's labels, or a new one of at most 16 characters; may be repeated. Your user and the Bots here see it, the other side does not.")
    who.add_argument('--unlabel', metavar='WORD', action='append', help='Take a label off again; may be repeated')
    lookup = who.add_mutually_exclusive_group()
    lookup.add_argument('--bot', metavar='HANDLE', help='Show one Bot and the Sessions it dispatched')
    lookup.add_argument('--session-id', metavar='ID', help='Show one Session with every field')
    _add_json_flag(who)
    who_commands = who.add_subparsers(dest='who_command')
    who_set = who_commands.add_parser('set', add_help=False)
    who_set.parse_known_args = lambda args=None, namespace=None: (namespace or argparse.Namespace(), [])  # Whatever stands behind it.
    who_add = who_commands.add_parser(
        'add',
        help='Propose a friend on another Avibe to your user.',
        error_help_command='vibe who add --help',
    )
    who_add.add_argument('address', metavar='ADDRESS', help='Address on another Avibe, for example qa@harbor')
    who_add.add_argument('--say', required=True, metavar='TEXT', help='One sentence for your user and the other side, at most 100 characters.')
    who_remove = who_commands.add_parser(
        'remove',
        help='Take back somebody you proposed for the contacts.',
        error_help_command='vibe who remove --help',
    )
    who_remove.add_argument('address', metavar='ADDRESS', help='Address on another Avibe, for example qa@harbor')
    from vibe import cli_send as _cli_send

    _hide_subcommands(who_commands, 'set')
    _hide_subcommands(who_commands, 'add', 'remove', when=lambda: not _cli_send.caller_has_mailbox())

    who_read = VibeArgumentParser(
        prog='vibe who',
        usage='vibe who [ADDRESS] [--all] [--q WORDS] [--bot HANDLE | --session-id ID] [--json]',
        error_help_command='vibe who --help',
    )
    who_read.add_argument('address', nargs='?', metavar='ADDRESS', help='Show one Bot (handle) or Session (id)')
    who_read.add_argument('--all', action='store_true')
    who_read.add_argument('--q', metavar='WORDS')
    who_read.add_argument('--label', metavar='WORD', action='append')
    who_read.add_argument('--unlabel', metavar='WORD', action='append')
    who_read_lookup = who_read.add_mutually_exclusive_group()
    who_read_lookup.add_argument('--bot', metavar='HANDLE')
    who_read_lookup.add_argument('--session-id', metavar='ID')
    _add_json_flag(who_read)
    who_read.set_defaults(who_command=None)

    _who_base_parse = who.parse_known_args

    def _who_parse_known_args(args=None, namespace=None):
        tokens = list(args or ())
        skip_next = False
        first_pos = None
        for tok in tokens:
            if skip_next:
                skip_next = False
                continue
            if tok in {'--bot', '--session-id', '--q', '--label', '--unlabel'}:
                skip_next = True
                continue
            if tok.startswith('-'):
                continue
            first_pos = tok
            break
        if first_pos in {'set', 'add', 'remove'}:
            return _who_base_parse(tokens, namespace)
        if '-h' in tokens or '--help' in tokens:  # Also behind an address, which is none of its subcommands.
            return _who_base_parse(['--help'], namespace)
        return who_read.parse_known_args(tokens, namespace)

    who.parse_known_args = _who_parse_known_args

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
            "sessions are soft-deleted and never surfaced.\n"
            "Topics (top...) are not Sessions; manage them with `vibe topic`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session --help",
        error_hint="Run one of the session subcommands below. Start with: vibe session list",
    )
    session_subparsers = session_parser.add_subparsers(
        dest="session_command",
        metavar="{list,get,queue,send-now,update,condense}",
    )
    session_subparsers.required = True
    session_list_parser = session_subparsers.add_parser(
        "list",
        help="List active sessions, most-recently-active first",
        description=(
            f"List active (non-archived) Agent sessions, {DEFAULT_PAGE_LIMIT} per page, "
            "newest activity first. With --project or --q (without --mine), also includes "
            "active Bot topics the caller may read."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session list --help",
    )
    session_list_parser.add_argument(
        "--type",
        help="Filter by platform: avibe (Web/Workbench), slack, discord, telegram, lark, wechat.",
    )
    session_list_parser.add_argument(
        "--q",
        dest="q",
        metavar="TITLE",
        help="Filter by title (case-insensitive substring). Without --mine, also includes active readable Bot topics.",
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
        help="List Sessions and readable Bot topics in the named Avibe Project (name or id).",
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
    session_reset_parser = session_subparsers.add_parser(
        "reset",
        help="Reset a Bot conversation's context without removing its history",
        description=(
            "Owner-only recovery action for a Bot Session. Stops its current Turn, cuts its model context, "
            "and preserves its Session ID, message history, memory, Show Page, routing and Harness definitions. "
            "Requires an explicit Session ID and confirmation."
        ),
        error_help_command="vibe session reset --help",
    )
    session_reset_parser.add_argument("--session-id", required=True, help="Bot Session ID")
    session_reset_parser.add_argument("--yes", action="store_true", help="Confirm the context reset")
    _add_json_noop(session_reset_parser)
    session_condense_parser = session_subparsers.add_parser(
        "condense",
        help="Turn your own conversation into memory once its work is finished",
        description=(
            "Turn this conversation into your own memory now, as happens by itself when it gets long. "
            "Worth it when the work behind you is finished and something unrelated begins."
        ),
        error_help_command="vibe session condense --help",
    )
    _add_json_noop(session_condense_parser)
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
            "Update one active Session (for topics `top...`, use `vibe topic`). Moving scope never changes its stored working directory. "
            "A model, effort, or speed change reaches a running Vibey Turn at its next model request, and a "
            "Claude Code, Codex, or OpenCode Session at its next Turn (the reply's `applies_from`); "
            "`vibe session models` lists the values it accepts."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe session update --help",
    )
    _add_session_target_arg(session_update_parser)
    session_update_parser.add_argument(
        "--title", help="New title. Pass an empty string to clear it (reverts to id-based display). "
        "'-' reads it from stdin; a title without quotes, backticks or $ may be passed directly."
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
    _add_vault_topic_arg(vault_remove_parser)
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

    source_bulk_help = (
        "From 1Password: --tag/--skill give NAME (the entry's value), --env-from USERNAME, PASSWORD, "
        "CREDENTIAL, HOSTNAME, PORT, DATABASE, URL; other fields are ONEPW_<NAME>_<FIELD>."
    )
    vault_run_parser = vault_subparsers.add_parser(
        "run",
        help="Run a command with secrets injected into its environment",
        description=(
            "Resolve static secrets and exec a command with them in its environment only. Avibe "
            "does not print values itself, but the command's own stdout/stderr passes through; "
            "avoid commands that print env vars, config, or secret-bearing errors."
        ),
        epilog=source_bulk_help + "\nExample: vibe vault run --env OPENAI_API_KEY --tag deploy --skill github-release -- python sync.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault run --help",
    )
    vault_run_parser.add_argument(
        "--env",
        action="append",
        metavar="NAME[,N2]|LOCAL=NAME",
        help="Inject secret NAME or NAME.field as env var NAME (NAME.field defaults to NAME_FIELD; LOCAL=NAME[.field] to rename; comma-separates several). Repeatable.",
    )
    vault_run_parser.add_argument(
        "--env-from",
        action="append",
        metavar="NAME[,N2]",
        help="Expand every field of multi-field secret NAME directly as uppercase env vars (e.g. database_url -> DATABASE_URL, no secret-name prefix). Repeatable.",
    )
    vault_run_parser.add_argument("--tag", action="append", metavar="TAG", help="Inject all value-deliverable secrets with this tag. Repeatable.")
    vault_run_parser.add_argument("--skill", action="append", metavar="SKILL", help="Sugar for --tag skill:SKILL. Repeatable.")
    vault_run_parser.add_argument("--provision-request-id", action="append", metavar="ID",
                                  help="Require the selected temporary record from this fulfilled request (repeatable)")
    vault_run_parser.add_argument("--reason", metavar="TEXT", help="Why this secret is needed — one plain sentence shown on the approval card")
    _add_vault_grant_id_arg(vault_run_parser)
    _add_vault_approval_wait_args(vault_run_parser)
    _add_vault_topic_arg(vault_run_parser)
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
    vault_fetch_parser.add_argument("--reason", metavar="TEXT", help="Why this secret is needed — one plain sentence shown on the approval card")
    _add_vault_grant_id_arg(vault_fetch_parser)
    _add_vault_approval_wait_args(vault_fetch_parser)
    _add_vault_topic_arg(vault_fetch_parser)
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
    vault_access_parser.add_argument("--reason", metavar="TEXT", help="Why this secret is needed — one plain sentence shown on the approval card")
    vault_access_parser.add_argument(
        "--no-callback",
        action="store_true",
        help="Don't auto-resume this Session when the request resolves (you'll re-check it yourself)",
    )
    _add_vault_topic_arg(vault_access_parser)
    _add_json_noop(vault_access_parser)

    vault_sign_parser = vault_subparsers.add_parser(
        "sign",
        help="Sign a transaction, message, file or digest (protected and ask-first standard keys need approval)",
        usage="vibe vault sign [options] name",
        description=(
            "Protected keys sign what the user can read: --content-* for messages, sign-ins and files, "
            "a context for transactions and EIP-712. Standard keys take --digest, Solana the exact --message-hex. "
            "HD needs --chain. Protected/ask-first keys need approval "
            "(Solana: use a durable nonce; the caller creates and funds the nonce account). "
            'Contexts: {"kind":"solana-transaction-v1","messageHex":"HEX"}; '
            "bitcoin-taproot-keypath-v1 with schnorr-secp256k1-bip341-keypath; "
            "bitcoin-p2wpkh-v1/bitcoin-p2pkh-v1 with ecdsa-secp256k1-der (p2pkh: --signing-context-file)."
        ),
        epilog=(
            "Examples:\n"
            '  vibe vault sign ETH_KEY --content-text "$SIGN_IN" --as eip191 --reason "Sign in"\n'
            '  vibe vault sign SOLANA_KEY --scheme ed25519 --message-hex "$MESSAGE_HEX"'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault sign --help",
    )
    vault_sign_parser.add_argument("name", help="Keypair secret name")
    vault_sign_parser.add_argument("--chain", choices=["evm", "bitcoin", "solana"], help="HD chain")
    vault_sign_parser.add_argument("--account", type=int, metavar="N", help="HD index 0..19 (default 0)")
    vault_sign_parser.add_argument("--address-type", choices=["p2pkh", "p2wpkh", "p2tr"], help="HD (default p2tr), or --as bip322|bip137")
    vault_sign_parser.add_argument("--digest", metavar="HEX", help="32-byte digest hex (secp256k1)")
    vault_sign_parser.add_argument(
        "--message-hex",
        metavar="HEX",
        help="Exact message bytes hex, <=1 MiB (ed25519)",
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
        help="Key scheme (fixed by HD)",
    )
    vault_sign_parser.add_argument("--session-id", metavar="ID", help="Session ID (default AVIBE_SESSION_ID)")
    vault_sign_parser.add_argument("--skill", help="Requesting Skill")
    vault_sign_parser.add_argument("--command", dest="operation_command", metavar="CMD", help="Operation on card")
    vault_sign_parser.add_argument("--egress", help="Egress on card")
    vault_sign_parser.add_argument("--reason", metavar="TEXT", help="Reason on approval card")
    vault_signing_context_input = vault_sign_parser.add_mutually_exclusive_group()
    vault_signing_context_input.add_argument(
        "--signing-context-json", metavar="JSON",
        help="Protected context JSON",
    )
    vault_signing_context_input.add_argument(
        "--signing-context-file", metavar="PATH",
        help="Context UTF-8 file (<=2 MiB)",
    )
    vault_sign_parser.add_argument("--content-text", metavar="TEXT", help="Content to sign (<=256 KiB)")
    vault_sign_parser.add_argument("--content-file", metavar="PATH", help="... from a file")
    vault_sign_parser.add_argument("--content-hex", metavar="HEX", help="... as hex")
    vault_sign_parser.add_argument(
        "--as", dest="form", metavar="FORM",
        choices=["eip191", "bip322", "bip137", "solana", "sha256", "keccak256", "sha256d", "bip340-tagged", "raw-ed25519"],
        help="%(choices)s (default sha256; Solana raw-ed25519)",
    )
    vault_sign_parser.add_argument("--hash-tag", metavar="TAG", help="Tag for bip340-tagged")
    vault_sign_parser.add_argument("--previous-keys-file", metavar="PATH", help="Signed program key list before this one")
    vault_sign_parser.add_argument("--blind-digest", action="store_true", help="Protected: sign only --digest (heaviest warning)")
    vault_sign_parser.add_argument(
        "--no-callback",
        action="store_true",
        help="No auto-resume; use 'vault await'",
    )
    _add_vault_topic_arg(vault_sign_parser)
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
        epilog="Not for entries from 1Password: hand those to a command with vibe vault run.",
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
    vault_inject_parser.add_argument(
        "--env-from",
        action="append",
        metavar="NAME[,N2]",
        help="Expand every field of multi-field secret NAME directly as uppercase keys (no secret-name prefix). Repeatable.",
    )
    vault_inject_parser.add_argument("--tag", action="append", metavar="TAG", help="Inject all value-deliverable records from secrets with this tag. Repeatable.")
    vault_inject_parser.add_argument("--skill", action="append", metavar="SKILL", help="Sugar for --tag skill:SKILL. Repeatable.")
    vault_inject_parser.add_argument("--out", required=True, metavar="FILE", help="Output file (written 0600)")
    vault_inject_parser.add_argument("--format", default="dotenv", choices=["dotenv", "json", "yaml", "toml"], help="Output format (default dotenv)")
    vault_inject_parser.add_argument("--reason", metavar="TEXT", help="Why this secret is needed — one plain sentence shown on the approval card")
    _add_vault_topic_arg(vault_inject_parser)
    _add_vault_grant_id_arg(vault_inject_parser)
    _add_json_noop(vault_inject_parser)

    vault_totp_parser = vault_subparsers.add_parser(
        "totp",
        help="Compute a live 6/8-digit 2FA (TOTP) code without exposing the raw seed",
        description=(
            "Compute a current RFC 6238 TOTP code inside local avault for a TOTP-typed field "
            "(NAME or NAME.field). The raw 2FA seed never leaves avault."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe vault totp --help",
    )
    vault_totp_parser.add_argument("ref", metavar="NAME[.field]", help="Vault secret or TOTP field reference (e.g. GITHUB_LOGIN.totp)")
    vault_totp_parser.add_argument("--min-ttl", type=int, default=None, metavar="SECS", help="Wait for the next code if fewer than SECS remain (0-60)")
    vault_totp_parser.add_argument("--reason", default=None, metavar="TEXT", help="Why this 2FA code is needed — one plain sentence shown on the approval card")
    vault_totp_parser.add_argument("--session-id", default=None, help="Bind approval request/grant to this session id")
    _add_vault_grant_id_arg(vault_totp_parser)
    vault_totp_parser.add_argument("--approval-wait", type=float, default=None, metavar="SECS", help="Seconds to wait for approval if required")
    vault_totp_parser.add_argument("--no-approval-wait", action="store_true", help="Return approval_required immediately instead of waiting")
    _add_vault_topic_arg(vault_totp_parser)
    _add_json_noop(vault_totp_parser)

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
    _add_vault_topic_arg(vault_request_parser)
    _add_json_noop(vault_request_parser)

    show_parser = subparsers.add_parser(
        "show",
        help="Create, inspect, and publish session Show Pages",
        description=(
            "Manage the one visual Show Page attached to an Agent Session. "
            "Use `new` to create an independent Show Page in its own session. "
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
        metavar="{list,new,path,status,update,mark,reply,marks,unmark,event,annotate}",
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
        help="Inspect Avibe data, and run explicit retention or slimming maintenance",
        description="Inspect local Avibe SQLite state with guarded read-only SQL, or run explicit maintenance: `query` is read-only, `retention --run` / `slim --run` run online, and `--compact` requires the service and Web UI to be stopped.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe data --help",
    )
    data_subparsers = data_parser.add_subparsers(dest="data_command", metavar="{query,cache,retention,slim,skill-usage,archive}")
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
        description="Run one read-only SQL query on local SQLite state.",
        epilog=(
            "Views (raw tables stay queryable):\n"
            "  digests(session_id, title, agent_name, last_active_at, parent_session_id, digest_at, mind, memo, now, text, backend)\n"
            "    Latest checkpoint (text: mind, memo, now), or first input + latest reply\n"
            "  sessions(session_id, title, agent_name, backend, model, status, workdir, created_at, last_active_at, parent_session_id)\n"
            "    Bot topics inherit agent_name and backend from the Bot (sessions, digests)\n"
            "  transcript(session_id, at, topic, role, kind, text, turn_id, message_id, number, context_seq)\n"
            "    role: user/agent/harness; number: 50431 in product/50431; Bot session_id covers all topics (topic: top... or handle)\n"
            "  turns(session_id, turn_id, started_at, ended_at, outcome, input, reply)\n"
            "  cache_requests: Vibey cache facts + valuation (Member).\n"
            "  tool_calls: Vibey + legacy traces (Member); pending = queued/running, started_at falls back to created_at.\n"
            "  tool_results: full results in content_json (Member); search here, not agent_events.\n"
            "excerpt(text, 'term'[, width]): snippet around match; REGEXP: Python regex.\n"
            "  vibe data query --sql \"select session_id, title, excerpt(text, 'tax') from digests where text like '%tax%' order by last_active_at desc\" --format text\n"
            "  vibe data query --sql \"select session_id, at, excerpt(text, 'watch list') from transcript where session_id = 'ses...' and text like '%watch list%' order by at desc\" --format text\n"
            "  vibe data query --sql \"select started_at, input, reply from turns where session_id = 'ses...' order by started_at\" --format text\n"
            "Schema:\n"
            "  vibe data query --sql \"select group_concat(name, ', ') as tables from pragma_table_list where schema = 'main'\"\n"
            f"PRAGMAs: {', '.join(sorted(SCHEMA_PRAGMAS))}. Tasks/Watches: run_definitions."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe data query --help",
    )
    sql_group = data_query_parser.add_mutually_exclusive_group(required=True)
    sql_group.add_argument("--sql", help="SQL SELECT/WITH statement or schema PRAGMA.")
    sql_group.add_argument("--sql-file", help="UTF-8 file with SQL, or '-' for stdin.")
    data_query_parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="json (default) prints JSON envelope; text prints each row verbatim.",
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
    data_slim_parser = data_subparsers.add_parser(
        "slim",
        help="Preview or run bounded SQLite slimming and incremental auto_vacuum maintenance",
        description=(
            "Preview or reclaim zero-feature-loss SQLite dead weight: dead pre-compaction / stale-background "
            "thinking signatures, historical Epoch-3/4 compact backfills, and (with --compact) orphan legacy "
            "index cleanup plus auto_vacuum=INCREMENTAL and VACUUM."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe data slim --help",
    )
    data_slim_parser.add_argument(
        "--run",
        action="store_true",
        help="Run bounded online slimming batches now (default without --run is read-only plan).",
    )
    data_slim_parser.add_argument(
        "--compact",
        action="store_true",
        help=(
            "Also drop verified orphan legacy indexes, upgrade auto_vacuum to INCREMENTAL, and run VACUUM; "
            "implies --run. Requires both the service and Web UI to be stopped and excludes startup until "
            "maintenance finishes. Never stops them automatically; omit --compact for online slimming."
        ),
    )
    data_slim_parser.add_argument(
        "--inactive-days",
        type=int,
        default=30,
        metavar="N",
        help="Inactivity threshold in days for stale background sessions (minimum 7, default 30).",
    )
    data_slim_parser.add_argument(
        "--max-batches",
        type=int,
        default=None,
        metavar="N",
        help="Maximum number of write batches to run in this pass.",
    )
    _add_json_flag(data_slim_parser)

    data_archive_parser = data_subparsers.add_parser(
        "archive",
        help="Offline recovery for archived conversation history (local terminal)",
        description="Offline local tools for restoring or returning older archived conversations.",
        error_help_command="vibe data archive --help",
    )
    data_archive_subparsers = data_archive_parser.add_subparsers(dest="archive_command", required=True)
    archive_restore_parser = data_archive_subparsers.add_parser(
        "restore",
        help="Restore a verified matching archive.sqlite without modifying vibe.sqlite",
        description=(
            "Put back a verified archive.sqlite from a matching backup (a backup file, daily "
            "<date>.archive.sqlite, or backup directory) while leaving live vibe.sqlite and device "
            "state completely untouched. Moves any existing archive.sqlite into state/replaced-archive-<id>/ "
            "before replacing it. Requires Avibe to be stopped (`vibe stop`)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe data archive restore --help",
    )
    archive_restore_parser.add_argument(
        "source",
        help="Path to the backup archive.sqlite, daily <date>.archive.sqlite, or backup directory.",
    )
    _add_json_flag(archive_restore_parser)
    archive_rehydrate_parser = data_archive_subparsers.add_parser(
        "rehydrate-all",
        help="Return all archived conversations from archive.sqlite back into vibe.sqlite",
        description=(
            "Move every currently archived conversation back into vibe.sqlite in per-conversation "
            "order, preserving newer messages and keeping archive.sqlite in place. "
            "Requires Avibe to be stopped (`vibe stop`)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe data archive rehydrate-all --help",
    )
    _add_json_flag(archive_rehydrate_parser)

    show_new_parser = show_subparsers.add_parser(
        "new",
        help="Create an independent Show Page in its own session.",
        description="Create a private Show Page in a new background session from an Avibe Agent shell.",
        error_help_command="vibe show new --help",
    )
    show_new_parser.add_argument("--title", required=True, help="Name of the new Show Page.")
    _add_json_noop(show_new_parser)

    show_path_parser = show_subparsers.add_parser(
        "path",
        help="Create or resolve this session's Show Page directory",
        description="Create or resolve the local workspace for one session Show Page.",
        epilog=_show_path_examples_text(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show path --help",
        error_hint="Pass --session-id, or run from an Avibe Agent shell where AVIBE_SESSION_ID is injected.",
    )
    _add_show_page_owner_arg(show_path_parser)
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
    _add_show_page_owner_arg(show_status_parser)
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
    _add_show_page_owner_arg(show_update_parser)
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
    _add_show_page_owner_arg(show_mark_parser)
    show_mark_parser.add_argument("--scope", default="default", help='Mark scope. Defaults to "default".')
    show_mark_parser.add_argument("target", help="Target mark id or selector.")
    mark_body_group = show_mark_parser.add_mutually_exclusive_group(required=True)
    _add_message_args(mark_body_group, "Assistant mark body text")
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
    _add_show_page_owner_arg(show_reply_parser)
    reply_message_group = show_reply_parser.add_mutually_exclusive_group(required=True)
    _add_message_args(reply_message_group, "Reply body text")
    _add_json_noop(show_reply_parser)

    show_marks_parser = show_subparsers.add_parser(
        "marks",
        help="List active assistant marks",
        description="List non-resolved assistant reply and note marks for this Agent Session.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        error_help_command="vibe show marks --help",
    )
    _add_show_page_owner_arg(show_marks_parser)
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
    _add_show_page_owner_arg(show_unmark_parser)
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
    _add_show_page_owner_arg(show_event_parser)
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
    _add_show_page_owner_arg(show_annotate_parser)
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
    _add_message_args(prompt_group, "Message on each run")
    task_add_parser.add_argument("--timezone", metavar="TZ", help="IANA timezone for --cron and a naive --at")
    task_add_parser.add_argument("--shell", metavar="CMD", help="Command task: one shell command string")
    task_add_parser.add_argument(
        "--on-failure",
        choices=["agent", "none"],  # ``none`` until 3.3.1: taken as the default (``_told_that_none_is_gone``).
        metavar="agent",
        default=None,
        help="Report every failure, not only a repeated one",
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
    _add_message_args(task_update_parser, "Replace the message")
    task_update_parser.add_argument("--timezone", metavar="TZ", help="Set the IANA timezone")
    task_update_parser.add_argument("--shell", metavar="CMD", help="Replace the command; or pass one after '--'")
    task_update_parser.add_argument(
        "--on-failure",
        choices=["agent", "none"],  # ``none`` until 3.3.1: taken as the default (``_told_that_none_is_gone``).
        metavar="agent",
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
    _add_message_args(watch_message_group, "Follow-up instructions (waiter stdout is appended)")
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
    _add_message_args(watch_update_message_group, "Replace the follow-up instructions")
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
    _hide_subcommands(subparsers, "desktop", "mail")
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
        return _start_from_cli(open_browser=False)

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
    ("desktop", "program"): "member",
    ("desktop", "stop-home"): "owner",
    ("surface", "invite"): "owner",
    ("surface", "rotate"): "owner",
    ("surface", "revoke"): "owner",
    # Computer Use is admitted as a local member operation, then narrowed by
    # the Controller to the caller's active Session and Turn.
    ("computer", "observe", "apps"): "member",
    ("computer", "observe", "windows"): "member",
    ("computer", "observe", "window"): "member",
    ("computer", "observe", "session"): "member",
    # Desktop mode also requires the instance switch at Controller dispatch.
    ("computer", "observe", "desktop"): "member",
    ("computer", "desktop-input"): "member",
    ("computer", "select-file"): "member",
    ("computer", "cursor", "theme"): "member",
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
    ("debug", "request", "preview"): "member",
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
    ("remote", "login"): "owner",
    ("remote", "pair"): "owner",
    ("remote", "rebind"): "owner",
    ("remote", "allow"): "owner",
    ("remote", "reset"): "owner",
    ("remote", "direct", "on"): "member",
    ("remote", "direct", "off"): "member",
    ("remote", "direct", "status"): "member",
    ("remote", "direct", "relay", "public-trial"): "owner",
    ("remote", "direct", "install"): "member",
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
    ("models", "list"): "member",
    ("models", "image"): "member",
    ("models", "sources"): "member",
    ("models", "routes"): "member",
    ("models", "tools"): "member",
    ("models", "quota"): "member",
    ("models", "usage"): "member",
    ("models", "status"): "member",
    ("agent", "run"): "member",
    ("send",): "member",
    ("inbox",): "member",
    ("outbox",): "member",
    ("agent", "create"): "member",
    ("agent", "update"): "member",
    ("agent", "enable"): "member",
    ("agent", "disable"): "member",
    ("agent", "remove"): "member",
    ("agent", "import"): "member",
    ("agent", "default"): "member",
    # ``vibe topic`` answers in its own words who may not (core/handlers/topic_directory.py).
    ("topic",): None,
    **{("topic", verb): None for verb in ("list", "read", "new", "title", "move", "end", "archive", "restore")},
    ("mail", "log"): "member",
    ("mail", "purge"): "member",
    ("room",): None,
    # What was said is changed and taken back, a to-do struck and worded anew, an emoji put, by whoever can send (``send``).
    **{("room", verb): "member" for verb in ("rewrite", "withdraw", "react", "strike", "line")},
    ("bot", "list"): "member",
    ("bot", "show"): "member",
    ("bot", "create"): "member",
    ("bot", "set"): "member",
    ("bot", "update"): "member",
    ("bot", "remove"): "member",
    ("bot", "speaking"): None,
    # Harness: one instance-wide Member floor for reads and ordinary control.
    ("runs", "list"): "member",
    ("runs", "show"): "member",
    ("runs", "cancel"): "member",
    # Goals and last words of every Session, whatever its Project, and of the partners: not a Viewer's to read.
    ("who",): "member",
    ("who", "set"): "member",
    ("who", "label"): "member",  # A Bot's, as its name. Of a contact, `request_friends` asks who may change his name and note.
    ("who", "add"): "member",
    ("who", "remove"): "member",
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
    ("session", "reset"): "member",
    ("session", "condense"): "member",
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
    ("vault", "totp"): "member",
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
    ("show", "new"): "member",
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
    ("model-requests", "list"): "member",
    ("model-requests", "show"): "member",
    ("model-requests", "export"): "member",
    ("data", "retention"): "member",
    ("data", "slim"): "member",
    ("data", "archive", "restore"): "member",
    ("data", "archive", "rehydrate-all"): "member",
    # ``vibe mcp`` admits itself from raw argv (vibe/mcp_cli.py) at Member.
    # This floor is reached only if argparse ever dispatches it. ``mcp-add`` /
    # ``mcp-discover`` are listed in ``vibe --help`` with add_help=False and also
    # dispatched from argv.
    ("mcp",): "member",
    ("mcp-add",): "member",
    ("mcp-discover",): "member",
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
    from vibe.authorization import InstanceAuthorizationError, current_invocation_authority, require_instance_role

    floor = _CLI_COMMAND_FLOORS.get(path, "owner")
    if floor is None:
        return
    try:
        require_instance_role(None, floor)
    except InstanceAuthorizationError as exc:
        if path and path[0] == 'room':
            raise TaskCliError(str(exc), code='not_owner') from exc
        command = " ".join(("vibe", *path)).strip()
        raise TaskCliError(
            str(exc), code=exc.code,
            details={"command": command, "minimum_role": exc.minimum_role},
        ) from exc
    if path[:1] == ("surface",) and current_invocation_authority() is not None:
        raise TaskCliError("Use the local Owner terminal to manage Surfaces.", code="forbidden")
    if path[:2] == ("data", "archive") and current_invocation_authority() is not None:
        raise TaskCliError("Use a local terminal for offline archive maintenance.", code="forbidden")


def _require_internal_activation_admission(command: str) -> None:
    from vibe.authorization import InstanceAuthorizationError, require_instance_role

    try:
        require_instance_role(None, "owner")
    except InstanceAuthorizationError as exc:
        print(f"{command}: {exc}", file=sys.stderr)
        sys.exit(1)


def _mail_operation(args, invocation: _ServiceInvocation):
    from core.handlers.mail import execute_mail

    caller = caller_context_from_env(invocation.caller_env)
    return execute_mail(
        invocation.stores.session_engine,
        _default_session_id_from_caller(caller) or "",
        args,
        begun=caller.message_id if caller else None,
        exchange=invocation.stores.mail_exchange,
        defer_remote=True,
        send_executor=invocation.stores.acquire_mail_send_executor,
    )


def _who_label_operation(args, invocation: _ServiceInvocation):
    from core.handlers.who_labels import label

    return label(invocation.stores.session_engine, args.address, args.give, args.take)


def _room_operation(args, invocation: _ServiceInvocation):
    if args.room_command == "react":
        from core.handlers.room_reactions import room_reaction

        return room_reaction(args, invocation)
    if args.room_command in ("strike", "line"):
        from core.todos import operation

        return operation(args, invocation)
    from core.handlers.room_revisions import room_operation

    return room_operation(args, invocation)


def _bot_speaking_operation(args, invocation: _ServiceInvocation):
    from storage import agent_session_rows as sessions, turn_speech
    from storage.project_access_service import manages
    from vibe.authorization import current_invocation_authority, instance_owner_context

    authority = current_invocation_authority() or instance_owner_context()
    if not manages(authority):
        return dict(ok=False, code='owner_only')
    caller = caller_context_from_env(invocation.caller_env)
    if args.value is not None and caller and sessions.is_bot_session_id(caller.session_id):
        return dict(ok=False, code='partner_caller')
    if args.value is not None and caller and caller.session_id:
        with invocation.stores.session_engine.connect() as conn:
            if sessions.is_bot_session(conn, caller.session_id):
                return dict(ok=False, code='partner_caller')
    # For all at once: the final message is a slip for the system (``core.closing_slip``), and every Session speaks as the
    # partners do. Any other handle is a backend.
    backend = args.handle[1:]
    read, write = {
        '+slip': (turn_speech.slip_enabled, turn_speech.set_slip),
        '+every': (turn_speech.every_session, turn_speech.set_every_session),
        '+chatapps': (turn_speech.chat_apps, turn_speech.set_chat_apps),
    }.get(args.handle, (lambda conn: turn_speech.backend_speaks(conn, backend),
                        lambda conn, on: turn_speech.set_backend(conn, backend, on)))
    with invocation.stores.session_engine.begin() as conn:
        old = enabled = read(conn)
        if args.value is not None:
            sessions.reserve_write_lock(conn)
            write(conn, args.value == 'on')
            enabled = read(conn)
    return dict(ok=True, enabled=enabled, changed=enabled != old)


#: Each named mutation's existing semantics, run by the warm service for one
#: invocation. A result is the payload, or a coroutine function to await when the
#: command must still wait on other work; failures raise the command's error.
_SERVICE_COMMANDS: dict[str, Callable[[Any, _ServiceInvocation], Any]] = {
    "bot.speaking": _bot_speaking_operation,
    "letter.send": _mail_operation,
    "letter.retract": _mail_operation,
    "mail.propose": _mail_operation,
    "who.label": _who_label_operation,
    "mail.log": _mail_operation,
    "mail.purge": _mail_operation,
    "room.rewrite": _room_operation,
    "room.withdraw": _room_operation,
    "room.react": _room_operation,
    "room.strike": _room_operation,
    "room.line": _room_operation,
    "task.add": lambda args, invocation: _task_add(args, invocation),
    "task.update": lambda args, invocation: _task_update(args, invocation),
    "task.pause": lambda args, invocation: _task_set_enabled(args.task_id, False, invocation),
    "task.resume": lambda args, invocation: _task_set_enabled(args.task_id, True, invocation),
    "task.remove": lambda args, invocation: _task_remove(args.task_id, invocation),
    "task.run": lambda args, invocation: _task_run(args.task_id, invocation),
    "watch.add": lambda args, invocation: _watch_add(args, invocation),
    "watch.update": lambda args, invocation: _watch_update(args, invocation),
    "watch.pause": lambda args, invocation: _watch_set_enabled(args.watch_id, False, invocation),
    "watch.resume": lambda args, invocation: _watch_set_enabled(args.watch_id, True, invocation),
    "watch.remove": lambda args, invocation: _watch_remove(args.watch_id, invocation),
    "session.update": lambda args, invocation: _session_update(args, invocation),
    "session.send-now": lambda args, invocation: _session_send_now(args, invocation),
    "session.reset": lambda args, invocation: _session_reset(args, invocation),
    "session.condense": lambda args, invocation: _session_condense(args, invocation),
    "session.queue.remove": lambda args, invocation: _session_queue_remove(args, invocation),
    "runs.cancel": lambda args, invocation: _runs_cancel(args, invocation),
}


def main():
    return cli_text.run(_main)


def _desktop_update_drain(argv: list[str]) -> int:
    """Private owned-launcher bridge: 0 confirmed, 3 refused, 4 unsupported, 5 unconfirmed.

    Never expose this operation through the Web or the public command parser.
    The service verifies its exact IPC identity and Runtime id at dispatch.
    """
    try:
        from uuid import UUID

        from vibe.authorization import current_invocation_authority
        from vibe.desktop_runtime import DESKTOP_SHELL_ENV, desktop_caller_provenance

        if current_invocation_authority() is not None or _cli_invocation_authority() is not None:
            return 3
        if len(argv) not in (4, 5, 6) or argv[0] not in {"identify", "prepare", "renew", "abort"}:
            return 3
        operation, token, expected_runtime_id, holder, *rest = argv
        instance = rest[0] if rest else None
        next_holder = rest[1] if len(rest) == 2 else None
        try:
            if any(str(UUID(v)) != v for v in (token, holder, *([next_holder] if next_holder else []))):
                return 3
        except ValueError:
            return 3
        if (operation in {"identify", "prepare"} and rest) or (operation in {"renew", "abort"} and not instance):
            return 3
        if next_holder is not None and operation != "renew":
            return 3
        if os.environ.get(DESKTOP_SHELL_ENV) != "1" or desktop_caller_provenance() != {expected_runtime_id}:
            return 3
        from vibe import internal_client

        if operation == "identify":
            from vibe import runtime

            # A descriptor alone is not proof of an owner. The same live
            # service-lock process must bracket the read, with no mutating IPC.
            owner = runtime.desktop_update_controller_owner(expected_runtime_id)
            generation = internal_client.desktop_update_controller_instance_sync()
            if owner is None or generation is None:
                return 5
            print(json.dumps({"instance": generation, "owner_pid": owner[0], "owner_start_token": owner[1]}))
            # If the owner moved, keep the original pin for refusal at the
            # cut but do not authorize a fresh grace period.
            return 0 if runtime.desktop_update_controller_owner(expected_runtime_id) == owner else 5

        helper = getattr(internal_client, "desktop_update_handoff_sync", None)
        if helper is None:
            return 4
        owner = None
        if operation == "prepare":
            from vibe import runtime

            owner = runtime.desktop_update_controller_owner(expected_runtime_id)
            if owner is None:
                return 5
        result, generation = helper(
            operation, token, runtime_id=expected_runtime_id, holder=holder, instance=instance,
            next_holder=next_holder,
        )
        if owner is not None and generation is not None:
            # The exact process pin is useful even on an ambiguous response.
            # The launcher can also withdraw a fence that may have been armed.
            print(json.dumps({"instance": generation, "owner_pid": owner[0], "owner_start_token": owner[1]}))
            if runtime.desktop_update_controller_owner(expected_runtime_id) != owner:
                return 5
        return int(result)
    except Exception:
        # A possibly dispatched operation is not proof of an unsupported peer.
        return 5


def _main():
    """Parse static public arguments before loading the executing command's authority.

    Raw MCP and internal activations retain admission-before-parsing: their own
    parsers and identity/error precedence are existing contracts. Every executing
    command enters invocation_authority, including None for a local invocation,
    so nested local calls never inherit an outer remote authority.
    """

    argv = sys.argv[1:]
    if argv[:1] == ["__desktop-update-drain"]:
        sys.exit(_desktop_update_drain(argv[1:]))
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
    if argv[:1] == ["mail"] and len(argv) >= 2:
        from vibe.mail_cli import retired_mail_verb_line

        if line := retired_mail_verb_line(argv[1:]):
            print(line, file=sys.stderr)
            sys.exit(1)
    if argv[:2] == ["device", "health"]:
        from vibe.cli_device_channel import dispatch_health_cli

        sys.exit(dispatch_health_cli(argv))
    cache_running_vibe_path()
    if argv == ["desktop", "endpoint", "--json"]:
        from vibe.authorization import invocation_authority

        with invocation_authority(_cli_invocation_authority()):
            try:
                _require_command_path_admission(("desktop", "endpoint"))
            except TaskCliError as exc:
                _print_task_error(exc)
                sys.exit(1)
            sys.exit(_cmd_desktop_endpoint_fast())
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
        account_browser = False
        if argv[:2] == ["device", "tab"]:
            from core.device_channel_release import configured_browser_account_channel

            account_browser = configured_browser_account_channel()
        # Ordinary invocations keep the static parser and its call contract.
        parser = build_parser(account_browser=True) if account_browser else build_parser()
        args = parser.parse_args()
        cli_text.prepare(args)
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
        stop_kwargs: dict[str, object] = {}
        if args.expect_runtime_id is not None:
            stop_kwargs["expect_runtime_id"] = args.expect_runtime_id
        sys.exit(cmd_stop(**stop_kwargs))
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
        sys.exit(_start_from_cli(**start_kwargs))
    if args.command == "desktop" and args.desktop_command == "endpoint":
        sys.exit(cmd_desktop_endpoint())
    if args.command == "desktop" and args.desktop_command == "remove-backends":
        sys.exit(cmd_desktop_remove_backends())
    if args.command == "desktop" and args.desktop_command == "notifications":
        sys.exit(cmd_desktop_notifications(args.limit))
    if args.command == "desktop" and args.desktop_command == "program":
        sys.exit(cmd_desktop_program(use=args.use, back=args.back))
    if args.command == "desktop" and args.desktop_command == "stop-home":
        sys.exit(cmd_desktop_stop_home(args.expect_runtime_id))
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
    if args.command == "surface":
        from vibe.cli_surface import cmd_surface

        sys.exit(cmd_surface(args))
    if args.command == "send":
        from vibe.cli_send import cmd_send

        sys.exit(cmd_send(args))
    if args.command in {"inbox", "outbox"}:
        from vibe.cli_box import cmd_box

        sys.exit(cmd_box(args))
    if args.command == "topic":
        from vibe.topic_cli import cmd_topic

        sys.exit(cmd_topic(args))
    if args.command == "mail":
        sys.exit(_control_command(f"mail.{args.mail_command}", args))
    if args.command == "room":
        from vibe.cli_send import cmd_retired_room

        sys.exit(cmd_retired_room(args))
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
        if args.remote_command == "login":
            sys.exit(cmd_remote_login(args))
        if args.remote_command == "pair":
            sys.exit(cmd_remote_pair(args))
        if args.remote_command == "rebind":
            sys.exit(cmd_remote_rebind(args))
        if args.remote_command == "allow":
            sys.exit(cmd_remote_allow(args))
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
            "speaking": lambda a: _control_command("bot.speaking", a),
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
    if args.command == "models":
        if args.models_command == "image":
            sys.exit(cmd_models_image(args))
        if args.models_command == "list":
            sys.exit(cmd_models_list(args))
        sys.exit(cmd_models_read(args))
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
        if args.session_command == "reset":
            sys.exit(cmd_session_reset(args))
        if args.session_command == "condense":
            sys.exit(cmd_session_condense(args))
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
        if args.vault_command == "totp":
            sys.exit(cmd_vault_totp(args))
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
        if args.data_command == "slim":
            sys.exit(cmd_data_slim(args))
        if args.data_command == "archive":
            from vibe.cli_archive import cmd_archive_rehydrate_all, cmd_archive_restore

            if args.archive_command == "restore":
                sys.exit(cmd_archive_restore(args))
            if args.archive_command == "rehydrate-all":
                sys.exit(cmd_archive_rehydrate_all(args))
            parser.error("data archive command is required")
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
