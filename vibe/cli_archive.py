"""Offline local Owner CLI commands for recovering or returning archived conversations.

These commands reach ``storage.archive_restore`` and ``storage.archive_maintenance``
directly, without creating a missing Avibe home, opening the ORM engine, or running
Alembic migrations.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

_ERROR_MESSAGES: dict[str, tuple[str, str]] = {
    "service_running": (
        "Avibe is still running; offline archive maintenance cannot proceed.",
        "Stop Avibe first (for example with `vibe stop`), then run this command again.",
    ),
    "archive_busy": (
        "The database or archive lock is busy.",
        "Wait for other local Avibe processes to exit, then retry.",
    ),
    "insufficient_space": (
        "Not enough free disk space on the state volume to stage and verify the archive safely. Nothing was changed.",
        "Free disk space on the volume that holds `state/vibe.sqlite`, then retry.",
    ),
    "archive_unavailable": (
        "The archive file is missing, unreadable, or damaged. Nothing was changed.",
        "Supply a matching verified backup `archive.sqlite` (never replace `vibe.sqlite`, and never delete or create an empty `archive.sqlite`).",
    ),
    "archive_restore_refused": (
        "Archive restore refused: the source does not match this home's live `vibe.sqlite` pointers, has unsafe links or sidecars, or this home has no archived conversations. Live `vibe.sqlite` was not changed.",
        "Pass the matching `archive.sqlite` (or daily `<date>.archive.sqlite`) from a backup of this home.",
    ),
    "archive_schema_mismatch": (
        "Unsupported database or archive schema version for this Avibe installation. Nothing was changed.",
        "Upgrade Avibe to a version that reads this schema before retrying.",
    ),
    "archive_cleanup_pending": (
        "Archived conversations were returned to `vibe.sqlite`, but pending cold-archive cleanup could not finish yet.",
        "Run `vibe archive rehydrate-all` again once no other process holds the lock.",
    ),
    "rowid_occupied": (
        "Strict-slot replay could not reuse an occupied rowid. Nothing was lost.",
        "Run `vibe archive rehydrate-all` without strict-slot mode to assign fresh rowids in conversation order.",
    ),
    "key_conflict": (
        "Strict replay encountered a duplicate key conflict with a newer hot row. Nothing was lost.",
        "Run `vibe archive rehydrate-all` without strict-slot mode to preserve both histories.",
    ),
}


def _task_error_for(exc: Exception, *, help_command: str):
    from vibe import cli

    code = str(getattr(exc, "code", None) or "archive_restore_refused")
    message, hint = _ERROR_MESSAGES.get(
        code,
        (f"Offline archive operation failed ({code}). Nothing in `vibe.sqlite` was replaced.", None),
    )
    return cli.TaskCliError(message, code=code, hint=hint, help_command=help_command)


def _print_restore_human(payload: dict[str, Any]) -> None:
    verified = int(payload.get("verified_sessions") or 0)
    source_path = payload.get("source_path") or ""
    displaced_path = payload.get("displaced_path")
    uncleaned = list(payload.get("uncleaned_purges") or ())

    noun = "conversation" if verified == 1 else "conversations"
    print(f"Restored archive.sqlite for {verified} archived {noun} from {source_path}.")
    print("Live vibe.sqlite and device state were not modified.")
    if displaced_path:
        print(f"Previous archive file preserved at {displaced_path}.")
    if uncleaned:
        shown = ", ".join(str(gen) for gen in uncleaned[:10])
        extra = f" (and {len(uncleaned) - 10} more)" if len(uncleaned) > 10 else ""
        print(
            f"Note: {len(uncleaned)} previously purged generation(s) were absent from this older backup, "
            f"so their residual search words could not be cleaned automatically: {shown}{extra}."
        )


def _print_rehydrate_all_human(payload: dict[str, Any]) -> None:
    sessions = int(payload.get("sessions_rehydrated") or 0)
    rows_by_table = payload.get("rows_by_table") or {}
    total_rows = sum(int(count) for count in rows_by_table.values()) if isinstance(rows_by_table, dict) else 0
    if sessions == 0:
        print("No archived conversations needed returning to vibe.sqlite.")
        return
    noun = "conversation" if sessions == 1 else "conversations"
    row_noun = "row" if total_rows == 1 else "rows"
    print(f"Returned {sessions} archived {noun} ({total_rows} {row_noun}) to vibe.sqlite.")
    print("archive.sqlite was kept in place and is no longer referenced by live pointers.")


def cmd_archive_restore(args) -> int:
    from storage.archive_restore import ArchiveMaintenanceError, restore
    from vibe import cli

    help_command = "vibe archive restore --help"
    try:
        result = restore(Path(args.source))
        if getattr(args, "json", False):
            cli._print_cli_payload("archive_restore", **result)
        else:
            _print_restore_human(result)
        return 0
    except ArchiveMaintenanceError as exc:
        cli._print_task_error(_task_error_for(exc, help_command=help_command))
        return 1
    except Exception as exc:
        cli._print_task_error(exc, help_command=help_command)
        return 1


def cmd_archive_rehydrate_all(args) -> int:
    from storage.archive_maintenance import rehydrate_all
    from storage.archive_restore import ArchiveMaintenanceError
    from vibe import cli

    help_command = "vibe archive rehydrate-all --help"
    try:
        result = rehydrate_all()
        if getattr(args, "json", False):
            cli._print_cli_payload("archive_rehydrate_all", **result)
        else:
            _print_rehydrate_all_human(result)
        return 0
    except ArchiveMaintenanceError as exc:
        cli._print_task_error(_task_error_for(exc, help_command=help_command))
        return 1
    except Exception as exc:
        cli._print_task_error(exc, help_command=help_command)
        return 1
