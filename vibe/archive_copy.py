"""Shared user-facing and Agent/CLI-facing copy formatters for unavailable cold session archives.

Human-facing copy (Web UI / API / IM chat apps) is concise, localized via ``vibe/i18n``,
and never exposes internal filenames. Agent/CLI-facing copy (``vibe data query``,
``vibe data cache``, ``vibe session list/get``) is English-only and names exact recovery
constraints (never replace ``vibe.sqlite``, never delete or recreate ``archive.sqlite``).
"""

from __future__ import annotations

from collections.abc import Iterable

from vibe.i18n import t


def _normalized_session_ids(
    affected_session_ids: Iterable[str] | None = None,
    *,
    session_id: str | None = None,
) -> list[str]:
    seen: list[str] = []
    if affected_session_ids:
        for raw in affected_session_ids:
            sid = str(raw or "").strip()
            if sid and sid not in seen:
                seen.append(sid)
    if not seen and session_id:
        sid = str(session_id).strip()
        if sid:
            seen.append(sid)
    return seen


def archive_unavailable_human_message(
    lang: str | None,
    *,
    affected_session_ids: Iterable[str] | None = None,
    session_id: str | None = None,
) -> str:
    """Return Product-approved 1-sentence human copy for Web API & IM surfaces."""
    ids = _normalized_session_ids(affected_session_ids, session_id=session_id)
    if len(ids) > 1:
        return t("storage.archiveUnavailable.many", lang, count=len(ids))
    return t("storage.archiveUnavailable.one", lang)


def archive_unavailable_cli_message(
    *,
    affected_session_ids: Iterable[str] | None = None,
    session_id: str | None = None,
) -> str:
    """Return Agent/CLI-facing English error message with explicit recovery safety rules."""
    ids = _normalized_session_ids(affected_session_ids, session_id=session_id)
    count = len(ids)
    sessions_text = ", ".join(ids) if ids else "unknown"
    if count == 1:
        return (
            f"1 older conversation cannot be read: {sessions_text}. "
            "`archive.sqlite` beside `vibe.sqlite` is missing, damaged, or belongs to another copy. "
            "Put back the one from the same backup as this `vibe.sqlite`, then try again. "
            "Never replace `vibe.sqlite`, and never delete `archive.sqlite` or create an empty one: "
            "that loses this conversation."
        )
    prefix = f"{count} older conversations cannot be read: {sessions_text}." if count > 1 else (
        "Older conversations cannot be read."
    )
    return (
        f"{prefix} "
        "`archive.sqlite` beside `vibe.sqlite` is missing, damaged, or belongs to another copy. "
        "Put back the one from the same backup as this `vibe.sqlite`, then try again. "
        "Never replace `vibe.sqlite`, and never delete `archive.sqlite` or create an empty one: "
        "that loses these conversations."
    )


def archive_unavailable_cli_details(
    *,
    affected_session_ids: Iterable[str] | None = None,
    session_id: str | None = None,
    recovery_action: str | None = None,
) -> dict[str, object]:
    ids = _normalized_session_ids(affected_session_ids, session_id=session_id)
    return {
        "session_id": session_id or (ids[0] if ids else None),
        "affected_session_ids": ids,
        "recovery_action": recovery_action or "restore_matching_archive",
    }
