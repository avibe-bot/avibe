"""User-facing CLI/status sentences and Desktop refusal projection for device startup states.

All copy here is English (the CLI rule) and only consulted when
``core.device_channel_release.SHIPS_V1`` is enabled. Adding a new local start
reason requires one row in ``_REASON_SPECS`` (plus its Desktop notice entry if
the state refuses startup).

Master adapter: until the switch PR adds ``device_upgrade.start_result`` and
``vibe.device_cutover_handoff.refused_start_result``, this module projects
master's ``local_status()`` shape into ``{reason, pid?, label?, path?}`` while
matching ``writer_pid`` and ``writer_start`` strictly and verifying blocker
process identity against ``runtime.process_start_token(pid)``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import sqlite3
import unicodedata
from typing import Literal

from config import paths
from core import device_channel_release

# Must stay aligned with ui/src/lib/support.ts and desktop/src-tauri/src/lib.rs
# (checked in tests/test_device_start_messages.py).
SUPPORT_EMAIL = "support@avibe.bot"

MAX_RECEIPT_PATH_BYTES = 1024

# Closed vocabulary of namable blocker labels from vibe/device_cutover_processes.py.
# "command unreadable" is deliberately excluded: per the display rule, a process
# is named in a sentence only when both pid and a readable label are known.
ALLOWED_BLOCKER_LABELS: frozenset[str] = frozenset(
    f"{exe} {entry}"
    for exe in ("python", "process")
    for entry in (
        "main.py",
        "service_main.py",
        "module main",
        "module vibe.service_main",
        "page server",
    )
)

REFUSAL_REASONS: frozenset[str] = frozenset(
    {
        "registry_link_target_missing",
        "registry_unreadable",
        "registry_recovery_files_present",
        "registry_phase_unknown",
        "registry_busy",
        "partial_cut_waiting_for_recovery",
        "partial_cut_waiting_for_process",
        "partial_cut_record_conflict",
        "device_recovery_failed",
        "device_recovery_busy",
    }
)

WAIT_REASONS: frozenset[str] = frozenset(
    {
        "coverage_unknown",
        "coverage_unknown_process",
        "record_conflict",
        "waiting_for_previous_service",
        "waiting_for_previous_ui",
        "waiting_for_admission",
        "sealing",
        "waiting_for_new_listener",
        "registry_uninitialized",
        "installer_busy",
        "private_store_unavailable",
    }
)

ALL_START_REASONS: frozenset[str] = REFUSAL_REASONS | WAIT_REASONS

PATH_REASONS: frozenset[str] = frozenset(
    {
        "registry_link_target_missing",
        "registry_unreadable",
        "registry_recovery_files_present",
    }
)

PROCESS_REASONS: frozenset[str] = frozenset(
    {
        "partial_cut_waiting_for_process",
        "coverage_unknown_process",
        "waiting_for_previous_service",
        "waiting_for_previous_ui",
    }
)

_GENERIC_REFUSAL_MESSAGE = "Avibe could not start; run `vibe status` for details."

_A1_NO_PROCESS = (
    "Run `vibe stop`, then `vibe start`; if that doesn't help, restart this computer.\n"
    "The last update didn't finish, and an older Avibe may still be running."
)
_A1_WITH_PROCESS = (
    "Quit the program below, or restart this computer, then run `vibe start` again.\n"
    "The last update didn't finish, and Avibe is waiting for that program to exit.\n"
    "{label} (PID {pid})"
)
_A2_LINK_TARGET_MISSING = (
    "Put the database file back (for example reconnect the drive it is on), then run `vibe start` again.\n"
    "Avibe's database is a link to a file that can't be found. Nothing was changed. "
    "To start fresh instead, remove the link.\n"
    "{path}"
)
_A3_UNREADABLE = (
    "Check that the drive holding the database is connected and the file can be read, then run `vibe start` again.\n"
    "Avibe couldn't read its database. Nothing was changed.\n"
    "{path}"
)
_A4_RECOVERY_FILES_PRESENT = (
    "Put the database file back (for example from a backup), leave the files beside it as they are, "
    "then run `vibe start` again.\n"
    "Avibe's database is missing or empty. Nothing was changed. If you have no backup, "
    "send the output of vibe status and the newest log file to {support}.\n"
    "{path}"
)
_A5_REGISTRY_BUSY = (
    "Wait a moment and run `vibe start` again; if it still doesn't start, restart this computer.\n"
    "Another program is using Avibe's database."
)
_A6_REGISTRY_PHASE_UNKNOWN = (
    "Restart this computer, then run `vibe start` again.\n"
    "Avibe couldn't tell what state its database is in, so it didn't start and changed nothing; "
    "that alone doesn't mean data is lost. If it still happens after the restart, "
    "don't delete, move or replace any Avibe files, and send the output of vibe status "
    "and the newest log file to {support}."
)
_A7_PARTIAL_CUT_RECORD_CONFLICT = (
    "Restart this computer, then run `vibe start` again.\n"
    "The last update didn't finish, and Avibe's record of its earlier processes doesn't match "
    "what is running. If it still happens after the restart, don't delete, move or replace any "
    "Avibe files, and send the output of vibe status and the newest log file to {support}."
)
_A8_DEVICE_RECOVERY_FAILED = (
    "Restart this computer, then run `vibe start` again.\n"
    "Avibe couldn't finish updating its device features, so it didn't start. If it still happens "
    "after the restart, don't delete, move or replace any Avibe files, and send the output of "
    "vibe status and the newest log file to {support}."
)
_A9_DEVICE_RECOVERY_BUSY = (
    "Wait a moment and run `vibe start` again; if it still doesn't start, restart this computer.\n"
    "Avibe couldn't finish updating its device features because its data is in use right now."
)
_B1_COVERAGE_PROCESS = (
    "Device features are waiting for another program to end before the update can finish: "
    "{label} (PID {pid})."
)
_B2_COVERAGE_UNKNOWN = (
    "Device features are not ready: Avibe could not confirm that every older Avibe process has "
    "exited; run `vibe restart`, and if this stays, restart this computer."
)
_B3_WAITING_PREVIOUS_PID = (
    "Avibe is finishing an update and waiting for its previous Avibe (PID {pid}) to exit; "
    "it continues by itself once that has happened."
)
_B3_WAITING_PREVIOUS_NO_PID = (
    "Avibe is finishing an update and waiting for its previous Avibe to exit; "
    "it continues by itself once that has happened."
)
_B4_FINISHING_UPDATE = (
    "Avibe is finishing an update; device features start by themselves when it is done."
)
_B5_INSTALLER_BUSY = (
    "An Avibe install or update is running; device features start by themselves once it has finished."
)
_B6_PRIVATE_STORE_UNAVAILABLE = (
    "Health is unavailable on this Avibe: its data can't be found (the store is missing or was "
    "replaced). Nothing was sent. Tell the user that Clear Health data in Settings › Devices "
    "starts fresh, after which the phone can be connected again; earlier days cannot be "
    "recovered by Avibe."
)
_B7_RECORD_CONFLICT = (
    "Device features are not ready: Avibe's record of its earlier processes does not match "
    "what is running on this computer; restart this computer, and if this stays, do not "
    "delete, move or replace any Avibe files, and send the output of vibe status and the "
    "newest log file to {support}."
)
_B8_REGISTRY_UNINITIALIZED = (
    "Avibe is getting its database ready and will restart once by itself; device features "
    "start by themselves when that is done."
)


@dataclass(frozen=True)
class ReasonSpec:
    kind: Literal["refusal", "wait"]
    template: str
    fallback: str
    required_fields: tuple[str, ...] = ()


_REASON_SPECS: dict[str, ReasonSpec] = {
    # A. Refusals: the instance does not come up.
    "partial_cut_waiting_for_recovery": ReasonSpec(
        kind="refusal",
        template=_A1_NO_PROCESS,
        fallback=_A1_NO_PROCESS,
    ),
    "partial_cut_waiting_for_process": ReasonSpec(
        kind="refusal",
        template=_A1_WITH_PROCESS,
        fallback=_A1_NO_PROCESS,
        required_fields=("pid", "label"),
    ),
    "registry_link_target_missing": ReasonSpec(
        kind="refusal",
        template=_A2_LINK_TARGET_MISSING,
        fallback=_GENERIC_REFUSAL_MESSAGE,
        required_fields=("path",),
    ),
    "registry_unreadable": ReasonSpec(
        kind="refusal",
        template=_A3_UNREADABLE,
        fallback=_GENERIC_REFUSAL_MESSAGE,
        required_fields=("path",),
    ),
    "registry_recovery_files_present": ReasonSpec(
        kind="refusal",
        template=_A4_RECOVERY_FILES_PRESENT,
        fallback=_GENERIC_REFUSAL_MESSAGE,
        required_fields=("path",),
    ),
    "registry_busy": ReasonSpec(
        kind="refusal",
        template=_A5_REGISTRY_BUSY,
        fallback=_A5_REGISTRY_BUSY,
    ),
    "registry_phase_unknown": ReasonSpec(
        kind="refusal",
        template=_A6_REGISTRY_PHASE_UNKNOWN,
        fallback=_A6_REGISTRY_PHASE_UNKNOWN,
    ),
    "partial_cut_record_conflict": ReasonSpec(
        kind="refusal",
        template=_A7_PARTIAL_CUT_RECORD_CONFLICT,
        fallback=_A7_PARTIAL_CUT_RECORD_CONFLICT,
    ),
    "device_recovery_failed": ReasonSpec(
        kind="refusal",
        template=_A8_DEVICE_RECOVERY_FAILED,
        fallback=_A8_DEVICE_RECOVERY_FAILED,
    ),
    "device_recovery_busy": ReasonSpec(
        kind="refusal",
        template=_A9_DEVICE_RECOVERY_BUSY,
        fallback=_A9_DEVICE_RECOVERY_BUSY,
    ),
    # B. Waits: the instance runs while device features wait.
    "coverage_unknown_process": ReasonSpec(
        kind="wait",
        template=_B1_COVERAGE_PROCESS,
        fallback=_B2_COVERAGE_UNKNOWN,
        required_fields=("pid", "label"),
    ),
    "coverage_unknown": ReasonSpec(
        kind="wait",
        template=_B2_COVERAGE_UNKNOWN,
        fallback=_B2_COVERAGE_UNKNOWN,
    ),
    "waiting_for_previous_service": ReasonSpec(
        kind="wait",
        template=_B3_WAITING_PREVIOUS_PID,
        fallback=_B3_WAITING_PREVIOUS_NO_PID,
        required_fields=("pid", "label"),
    ),
    "waiting_for_previous_ui": ReasonSpec(
        kind="wait",
        template=_B3_WAITING_PREVIOUS_PID,
        fallback=_B3_WAITING_PREVIOUS_NO_PID,
        required_fields=("pid", "label"),
    ),
    "waiting_for_admission": ReasonSpec(
        kind="wait",
        template=_B4_FINISHING_UPDATE,
        fallback=_B4_FINISHING_UPDATE,
    ),
    "sealing": ReasonSpec(
        kind="wait",
        template=_B4_FINISHING_UPDATE,
        fallback=_B4_FINISHING_UPDATE,
    ),
    "waiting_for_new_listener": ReasonSpec(
        kind="wait",
        template=_B4_FINISHING_UPDATE,
        fallback=_B4_FINISHING_UPDATE,
    ),
    "installer_busy": ReasonSpec(
        kind="wait",
        template=_B5_INSTALLER_BUSY,
        fallback=_B5_INSTALLER_BUSY,
    ),
    "private_store_unavailable": ReasonSpec(
        kind="wait",
        template=_B6_PRIVATE_STORE_UNAVAILABLE,
        fallback=_B6_PRIVATE_STORE_UNAVAILABLE,
    ),
    "record_conflict": ReasonSpec(
        kind="wait",
        template=_B7_RECORD_CONFLICT,
        fallback=_B7_RECORD_CONFLICT,
    ),
    "registry_uninitialized": ReasonSpec(
        kind="wait",
        template=_B8_REGISTRY_UNINITIALIZED,
        fallback=_B8_REGISTRY_UNINITIALIZED,
    ),
}


@dataclass(frozen=True)
class StartRefusal:
    reason: str
    message: str
    pid: int | None = None
    label: str | None = None
    path: str | None = None


def valid_pid(value: object) -> int | None:
    if type(value) is int and 0 < value <= 2**32 - 1:
        return value
    return None


def valid_label(value: object) -> str | None:
    if isinstance(value, str) and value in ALLOWED_BLOCKER_LABELS:
        return value
    return None


def _is_absolute_path(value: str) -> bool:
    if value.startswith("/"):
        return True
    if len(value) >= 3 and value[0].isascii() and value[0].isalpha() and value[1] == ":" and value[2] in ("\\", "/"):
        return True
    if value.startswith("\\\\") and len(value) > 2 and value[2] not in ("\\", "/"):
        return True
    return False


def _is_forbidden_path_char(ch: str) -> bool:
    code = ord(ch)
    return (
        unicodedata.category(ch) == "Cc"
        or code in (0x061C, 0x200E, 0x200F)
        or 0x202A <= code <= 0x202E
        or 0x2066 <= code <= 0x2069
    )


def valid_path(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if not _is_absolute_path(value):
        return None
    if any(_is_forbidden_path_char(ch) for ch in value):
        return None
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if len(encoded) > MAX_RECEIPT_PATH_BYTES:
        return None
    return value


def _default_registry_path() -> str | None:
    try:
        return valid_path(str(paths.get_sqlite_state_path()))
    except Exception:
        return None


def _live_blocker_process(blocker: Mapping[str, object] | None) -> tuple[int, str] | None:
    """Return ``(pid, label)`` only when readable, valid, and still the same live process."""
    if not isinstance(blocker, Mapping):
        return None
    pid = valid_pid(blocker.get("pid"))
    label = valid_label(blocker.get("label"))
    start = blocker.get("start")
    if pid is None or label is None or not isinstance(start, str) or not start:
        return None
    from vibe import runtime

    if runtime.process_start_token(pid) != start:
        return None
    return pid, label


def _normalize_start_result(raw: Mapping[str, object]) -> dict[str, object] | None:
    """Validate and normalize a ``{reason, pid?, label?, path?}`` presentation dict."""
    reason = raw.get("reason")
    if not isinstance(reason, str) or reason not in ALL_START_REASONS:
        return None
    result: dict[str, object] = {"reason": reason}
    if reason in PATH_REASONS:
        path = valid_path(raw.get("path")) or _default_registry_path()
        if path is not None:
            result["path"] = path
    elif reason in PROCESS_REASONS:
        pid = valid_pid(raw.get("pid"))
        label = valid_label(raw.get("label"))
        if pid is not None and label is not None:
            result["pid"] = pid
            result["label"] = label
    # For both record-conflict reasons (record_conflict, partial_cut_record_conflict)
    # and all fieldless reasons, PID/label are intentionally never exposed.
    return result


def project_handoff_status(handoff: Mapping[str, object]) -> dict[str, object] | None:
    """Adapter from master's ``local_status()`` (or #4700's ``start_result``) to
    the closed ``{reason, pid?, label?, path?}`` shape.
    """
    embedded = handoff.get("start_result")
    if isinstance(embedded, Mapping):
        return _normalize_start_result(embedded)

    reason = handoff.get("reason")
    if not isinstance(reason, str):
        return None
    blocker = handoff.get("last_observed_blocker")
    blocker_dict = blocker if isinstance(blocker, Mapping) else None
    blocker_reason = blocker_dict.get("reason") if blocker_dict is not None else None

    if reason == "coverage_unknown" and blocker_dict is not None:
        if blocker_reason == "record_conflict":
            return {"reason": "record_conflict"}
        live = _live_blocker_process(blocker_dict)
        if live is not None:
            return {"reason": "coverage_unknown_process", "pid": live[0], "label": live[1]}
        return {"reason": "coverage_unknown"}

    if reason == "partial_cut_waiting_for_recovery" and blocker_dict is not None:
        if blocker_reason == "record_conflict":
            return {"reason": "partial_cut_record_conflict"}
        live = _live_blocker_process(blocker_dict)
        if live is not None:
            return {"reason": "partial_cut_waiting_for_process", "pid": live[0], "label": live[1]}
        return {"reason": "partial_cut_waiting_for_recovery"}

    projected: dict[str, object] = {"reason": reason}
    if reason in PATH_REASONS:
        if "path" in handoff:
            projected["path"] = handoff.get("path")
    elif reason in PROCESS_REASONS:
        live = _live_blocker_process(blocker_dict)
        if live is not None:
            projected["pid"] = live[0]
            projected["label"] = live[1]
    return _normalize_start_result(projected)


def format_start_result_message(start_result: Mapping[str, object] | None) -> str | None:
    """Format one English CLI/status sentence for a normalized start result."""
    if not isinstance(start_result, Mapping):
        return None
    normalized = _normalize_start_result(start_result)
    if normalized is None:
        return None
    reason = normalized["reason"]
    assert isinstance(reason, str)
    spec = _REASON_SPECS.get(reason)
    if spec is None:
        return None
    values: dict[str, object] = {"support": SUPPORT_EMAIL}
    for field_name in spec.required_fields:
        if field_name not in normalized:
            return spec.fallback.format(support=SUPPORT_EMAIL)
        values[field_name] = normalized[field_name]
    try:
        return spec.template.format(**values)
    except (KeyError, ValueError):
        return spec.fallback.format(support=SUPPORT_EMAIL)


def format_handoff_message(handoff: Mapping[str, object] | None) -> str | None:
    """Format the English status sentence for a ``device_upgrade`` mapping."""
    if not isinstance(handoff, Mapping):
        return None
    return format_start_result_message(project_handoff_status(handoff))


def _start_refusal_from_result(result: Mapping[str, object] | None) -> StartRefusal | None:
    if not isinstance(result, Mapping):
        return None
    normalized = _normalize_start_result(result)
    if normalized is None:
        return None
    reason = normalized["reason"]
    assert isinstance(reason, str)
    if reason not in REFUSAL_REASONS:
        return None
    # Downgrade partial_cut_waiting_for_process without a valid (pid, label) pair
    # so both CLI and Desktop present the no-process A1 state consistently.
    if reason == "partial_cut_waiting_for_process" and (
        "pid" not in normalized or "label" not in normalized
    ):
        reason = "partial_cut_waiting_for_recovery"
        normalized = {"reason": reason}
    message = format_start_result_message(normalized)
    if not message:
        return None
    pid = normalized.get("pid") if isinstance(normalized.get("pid"), int) else None
    label = normalized.get("label") if isinstance(normalized.get("label"), str) else None
    path = normalized.get("path") if isinstance(normalized.get("path"), str) else None
    return StartRefusal(reason=reason, message=message, pid=pid, label=label, path=path)


def resolve_service_start_token(pid: int | None, cached_token: str | None = None) -> str | None:
    """Resolve the process birth token for ``pid`` without modifying ``vibe/runtime.py``.

    Checks ``cached_token`` first, then the companion identity list ``vibe.pid.json``
    written by ``start_service`` on spawn, and falls back to ``runtime.process_start_token``.
    """
    if isinstance(cached_token, str) and cached_token:
        return cached_token
    if type(pid) is not int or pid <= 0:
        return None
    companion = paths.get_runtime_pid_path().with_suffix(".pid.json")
    try:
        identities = json.loads(companion.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        identities = None
    if isinstance(identities, list):
        for item in identities:
            if (
                isinstance(item, dict)
                and item.get("pid") == pid
                and isinstance(item.get("start_token"), str)
                and item["start_token"]
            ):
                return item["start_token"]
    from vibe import runtime

    live = runtime.process_start_token(pid)
    if isinstance(live, str) and live:
        return live
    return None


def _matched_local_status(pid: int | None, start_token: str | None) -> dict[str, object] | None:
    """Return ``local_status()`` only when BOTH ``writer_pid`` and ``writer_start`` match."""
    if not device_channel_release.SHIPS_V1:
        return None
    if type(pid) is not int or pid <= 0 or not isinstance(start_token, str) or not start_token:
        return None
    from vibe import device_cutover_handoff

    record = device_cutover_handoff.local_status()
    if not isinstance(record, dict):
        return None
    if record.get("writer_pid") != pid or record.get("writer_start") != start_token:
        return None
    return record


def refused_start_result(
    pid: int | None,
    start_token: str | None,
) -> StartRefusal | None:
    """Read a startup refusal belonging to this exact service start by matching
    master's ``local_status()`` on both ``writer_pid`` and ``writer_start``.
    """
    record = _matched_local_status(pid, start_token)
    if record is None:
        return None
    return _start_refusal_from_result(project_handoff_status(record))


def matched_handoff_message(pid: int | None, start_token: str | None) -> str | None:
    """Return the English sentence for a hand-over record written by ``(pid, start_token)``."""
    record = _matched_local_status(pid, start_token)
    if record is None:
        return None
    return format_handoff_message(record)


def format_cut_state_exception(exc: BaseException) -> str | None:
    """Map an exception raised by ``device_cutover_handoff.cut_state()`` without
    writing any hand-over record.
    """
    if not device_channel_release.SHIPS_V1:
        return None
    from storage import device_cutover_admission as admission
    from storage.compatibility import CompatibilityEpochError
    from vibe import device_cutover_handoff

    if isinstance(exc, device_cutover_handoff._MissingRegistryTarget):
        return format_start_result_message({"reason": "registry_link_target_missing"})
    if isinstance(exc, device_cutover_handoff.InvalidCutoverState) and "recovery files present" in str(exc).lower():
        return format_start_result_message({"reason": "registry_recovery_files_present"})
    if device_cutover_handoff._sqlite_contention(exc):
        return format_start_result_message({"reason": "registry_busy"})
    if isinstance(exc, (sqlite3.DatabaseError, OSError)):
        return format_start_result_message({"reason": "registry_unreadable"})
    if isinstance(
        exc,
        (
            device_cutover_handoff.InvalidCutoverState,
            CompatibilityEpochError,
            admission.CutoverNotReady,
        ),
    ):
        return format_start_result_message({"reason": "registry_phase_unknown"})
    return None
