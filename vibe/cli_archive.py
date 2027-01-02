"""Offline local Owner CLI commands for recovering or returning archived conversations.

These commands reach ``storage.archive_restore`` and ``storage.archive_maintenance``
directly, without creating a missing Avibe home, opening the ORM engine, or running
Alembic migrations.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

_Command = Literal["restore", "rehydrate-all"]


def _error_copy(code: str, command: _Command) -> tuple[str, str | None]:
    if code == "service_running":
        return (
            "Avibe is still running; offline archive maintenance cannot proceed.",
            "Stop Avibe first (for example with `vibe stop`), then run this command again.",
        )
    if code == "archive_busy":
        return (
            "The database or archive lock is busy.",
            "Wait for other local Avibe processes to exit, then retry.",
        )
    if code == "insufficient_space":
        if command == "restore":
            return (
                "Not enough free disk space on the state volume to stage and verify the archive safely. Nothing was changed.",
                "Free disk space on the volume that holds `state/vibe.sqlite`, then retry.",
            )
        return (
            "Not enough free disk space on the state volume to continue returning archived conversations. "
            "Any conversations already returned stay in `vibe.sqlite`.",
            "Free disk space on the volume that holds `state/vibe.sqlite`, then run `vibe data archive rehydrate-all` again to continue with the rest.",
        )
    if code == "archive_unavailable":
        if command == "restore":
            return (
                "The backup archive file is missing, unreadable, or damaged. Nothing was changed.",
                "Supply a matching verified backup `archive.sqlite` (never replace `vibe.sqlite`, and never delete or create an empty `archive.sqlite`).",
            )
        return (
            "The archive file is missing, unreadable, or damaged. "
            "Any conversations already returned stay in `vibe.sqlite`.",
            "Restore a matching verified backup first with `vibe data archive restore <backup>` (never replace `vibe.sqlite`, and never delete or create an empty `archive.sqlite`), then run `vibe data archive rehydrate-all` again to continue with the rest.",
        )
    if code == "archive_restore_refused":
        if command == "restore":
            return (
                "Archive restore refused: the source does not match this home's live `vibe.sqlite` pointers, "
                "has unsafe links or sidecars, or this home has no archived conversations. Live `vibe.sqlite` was not changed.",
                "Pass the matching `archive.sqlite` (or daily `<date>.archive.sqlite`) from a backup of this home.",
            )
        return (
            "Could not open this Avibe home or its database safely.",
            "Check `AVIBE_HOME`, confirm `state/vibe.sqlite` is present with no unsafe links, and make sure this Avibe version supports this database.",
        )
    if code == "archive_schema_mismatch":
        suffix = " Nothing was changed." if command == "restore" else ""
        return (
            f"The database or archive schema does not match this Avibe version.{suffix}",
            "If you just updated Avibe, start it once so it can finish updating the database, then stop it and retry. "
            "If the database was last used by a newer Avibe, install that version.",
        )
    if code == "archive_cleanup_pending":
        return (
            "Archived conversations were returned to `vibe.sqlite`, but pending cold-archive cleanup could not finish yet.",
            "Run `vibe data archive rehydrate-all` again once no other process holds the lock.",
        )
    if code == "rowid_occupied":
        return (
            "Could not allocate a free rowid while returning archived rows. "
            "Any conversations already returned stay in `vibe.sqlite`.",
            "Contact support if a table has exhausted SQLite rowids; no archived data was deleted.",
        )
    if code == "key_conflict":
        return (
            "A duplicate-key conflict stopped offline archive replay. "
            "Any conversations already returned stay in `vibe.sqlite`.",
            "Contact support with the database status; no archived data was deleted.",
        )
    if command == "restore":
        return (f"Archive restore failed ({code}). Live `vibe.sqlite` was not changed.", None)
    return (
        f"Returning archived conversations stopped ({code}). Any conversations already returned stay in `vibe.sqlite`.",
        "Run `vibe data archive rehydrate-all` again after resolving the error to continue with the rest.",
    )


def _task_error_for(exc: Exception, *, command: _Command, help_command: str):
    from vibe import cli

    code = str(getattr(exc, "code", None) or "archive_restore_refused")
    message, hint = _error_copy(code, command)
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
            f"Note: {len(uncleaned)} permanently deleted conversation(s) are not in this older backup, "
            f"so some of their words may remain in the search index: {shown}{extra}."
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

    help_command = "vibe data archive restore --help"
    try:
        result = restore(Path(args.source))
        if getattr(args, "json", False):
            cli._print_cli_payload("archive_restore", **result)
        else:
            _print_restore_human(result)
        return 0
    except ArchiveMaintenanceError as exc:
        cli._print_task_error(_task_error_for(exc, command="restore", help_command=help_command))
        return 1
    except Exception as exc:
        cli._print_task_error(exc, help_command=help_command)
        return 1


def cmd_archive_rehydrate_all(args) -> int:
    from storage.archive_maintenance import rehydrate_all
    from storage.archive_restore import ArchiveMaintenanceError
    from vibe import cli

    help_command = "vibe data archive rehydrate-all --help"
    try:
        result = rehydrate_all()
        if getattr(args, "json", False):
            cli._print_cli_payload("archive_rehydrate_all", **result)
        else:
            _print_rehydrate_all_human(result)
        return 0
    except ArchiveMaintenanceError as exc:
        cli._print_task_error(_task_error_for(exc, command="rehydrate-all", help_command=help_command))
        return 1
    except Exception as exc:
        cli._print_task_error(exc, help_command=help_command)
        return 1
