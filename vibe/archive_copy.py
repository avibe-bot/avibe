"""Shared user-facing and Agent/CLI-facing copy formatters for unavailable cold session archives.

Human-facing copy (Web UI / API / IM chat apps) is concise, localized via ``vibe/i18n``,
and never exposes internal filenames. Agent/CLI-facing copy (``vibe data query``,
``vibe data cache``, ``vibe session list/get``) is English-only and puts the recovery
safety constraints first (never replace ``vibe.sqlite``, never delete or recreate
``archive.sqlite``), followed by a bounded sample of affected session IDs.
"""

from __future__ import annotations

from collections.abc import Iterable

from vibe.i18n import t

_MAX_INLINE_SESSION_IDS = 10
_MAX_DETAIL_SESSION_IDS = 20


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
    """Return Agent/CLI-facing English error message with safety rules first and capped IDs."""
    ids = _normalized_session_ids(affected_session_ids, session_id=session_id)
    count = len(ids)
    if count == 1:
        lead = "1 older conversation cannot be read."
        pronoun = "this conversation"
    elif count > 1:
        lead = f"{count} older conversations cannot be read."
        pronoun = "these conversations"
    else:
        lead = "Older conversations cannot be read."
        pronoun = "these conversations"

    rules = (
        f"{lead} "
        "`archive.sqlite` beside `vibe.sqlite` is missing, damaged, or belongs to another copy. "
        "Put back the one from the same backup as this `vibe.sqlite`, then try again. "
        f"Never replace `vibe.sqlite`, and never delete `archive.sqlite` or create an empty one: "
        f"that loses {pronoun}."
    )
    if not ids:
        return rules
    shown = ids[:_MAX_INLINE_SESSION_IDS]
    extra = count - len(shown)
    suffix = f" (and {extra} more)" if extra > 0 else ""
    label = "Affected session" if count == 1 else "Affected sessions"
    return f"{rules} {label}: {', '.join(shown)}{suffix}."


def archive_unavailable_cli_details(
    *,
    affected_session_ids: Iterable[str] | None = None,
    session_id: str | None = None,
    recovery_action: str | None = None,
) -> dict[str, object]:
    ids = _normalized_session_ids(affected_session_ids, session_id=session_id)
    details: dict[str, object] = {
        "session_id": session_id or (ids[0] if ids else None),
        "affected_session_count": len(ids),
        "affected_session_ids": ids[:_MAX_DETAIL_SESSION_IDS],
        "recovery_action": recovery_action or "restore_matching_archive",
    }
    if len(ids) > _MAX_DETAIL_SESSION_IDS:
        details["affected_session_ids_truncated"] = True
    return details
