"""Single seam for declining later Avibe installs while a device cutover waits.

On an ordinary build (`core.device_channel_release.SHIPS_V1` is False),
`update_hold()` performs one constant read and returns None.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import contextvars
from typing import Any

RECORD_CONFLICT_REASONS = frozenset({"record_conflict", "partial_cut_record_conflict"})
HOLD_READ_TIMEOUT_SECONDS = 3.0
CUT_STATE_BUDGET_SECONDS = 1.5
FALLBACK_HOLD_REASON = "waiting_for_admission"
_SKIP_VERSION_HOLD_READ: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_skip_version_hold_read",
    default=False,
)


@contextmanager
def skip_version_hold_read() -> Iterator[None]:
    """Skip redundant `update_hold()` inside `get_version_info()` when the caller just checked."""
    token = _SKIP_VERSION_HOLD_READ.set(True)
    try:
        yield
    finally:
        _SKIP_VERSION_HOLD_READ.reset(token)


def should_skip_version_hold_read() -> bool:
    return _SKIP_VERSION_HOLD_READ.get()


def _readable_label(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    label = value.strip()
    if not label or label == "command unreadable" or label.endswith(" command unreadable"):
        return None
    return label


def update_hold(*, include_since: bool = False) -> dict[str, Any] | None:
    """Return the active cutover update hold for this home, or None."""
    from core import device_channel_release

    if not device_channel_release.SHIPS_V1:
        return None

    from vibe import device_cutover_handoff, runtime

    try:
        status = device_cutover_handoff.local_status()
    except Exception:
        return {"reason": FALLBACK_HOLD_REASON} if device_cutover_handoff._has_device_data() else None
    if status is None:
        return None
    try:
        if device_cutover_handoff.cut_state(budget_seconds=CUT_STATE_BUDGET_SECONDS) == "paired":
            return None
    except Exception:
        # Unreadable registry phase (e.g. registry_phase_unknown or
        # registry_link_target_missing) means cutover is not confirmed paired.
        pass

    if not device_cutover_handoff._has_device_data():
        return None
    reason = str(status["reason"])
    blocker = status.get("last_observed_blocker")
    blocker_reason = blocker.get("reason") if isinstance(blocker, Mapping) else None
    if reason in RECORD_CONFLICT_REASONS or blocker_reason == "record_conflict":
        normalized_reason = (
            "partial_cut_record_conflict"
            if reason in ("partial_cut_waiting_for_recovery", "partial_cut_record_conflict")
            else "record_conflict"
        )
        return {"reason": normalized_reason}

    hold: dict[str, Any] = {"reason": reason}
    if isinstance(blocker, Mapping):
        pid = blocker.get("pid")
        label = _readable_label(blocker.get("label"))
        start = blocker.get("start")
        if (
            type(pid) is int
            and pid > 0
            and label is not None
            and isinstance(start, str)
            and start
            and runtime.process_start_token(pid) == start
        ):
            hold["pid"] = pid
            hold["label"] = label
            if include_since:
                from datetime import datetime, timezone
                at = status.get('recorded_at')
                if type(at) in (int, float):
                    try:
                        hold['since'] = datetime.fromtimestamp(at, timezone.utc).isoformat()
                    except (ValueError, OSError, OverflowError):
                        pass
    return hold


async def update_hold_async(*, timeout: float = HOLD_READ_TIMEOUT_SECONDS) -> dict[str, Any] | None:
    """Async wrapper for event-loop callers; single constant read when off.

    When `SHIPS_V1` is True, bounds the hold check so callers never hang against
    Desktop's 5 s probe timeout and fails closed (without naming a process) on
    timeout or unexpected error.
    """
    from core import device_channel_release

    if not device_channel_release.SHIPS_V1:
        return None
    try:
        return await asyncio.wait_for(asyncio.to_thread(update_hold), timeout=timeout)
    except Exception:
        # A timeout is not evidence of device data. Retain the fallback only
        # if the independent, non-waiting data probe can establish it.
        from vibe.device_cutover_handoff import _has_device_data
        try:
            if await asyncio.wait_for(asyncio.to_thread(_has_device_data), timeout=timeout):
                return {"reason": FALLBACK_HOLD_REASON}
        except Exception:
            pass
        return None


def hold_upgrade_result(hold: Mapping[str, Any], running_version: str | None) -> dict[str, Any]:
    """Typed upgrade_result payload for an install declined by a waiting cutover."""
    reason = str(hold["reason"])
    result: dict[str, Any] = {
        "state": "update_held_by_cutover",
        "installed_version": None,
        "running_version": running_version,
        "reason": reason,
    }
    pid = hold.get("pid")
    label = _readable_label(hold.get("label"))
    if reason not in RECORD_CONFLICT_REASONS and type(pid) is int and pid > 0 and label is not None:
        result["pid"] = pid
        result["label"] = label
    return result


def hold_upgrade_response(
    hold: Mapping[str, Any],
    *,
    running_version: str | None = None,
    language: str | None = None,
) -> dict[str, Any]:
    """Structured refusal payload returned by `do_upgrade` and `POST /api/upgrade`."""
    if running_version is None:
        from vibe import __version__

        running_version = __version__
    if language is None:
        try:
            from config.v2_config import V2Config

            language = V2Config.load().language
        except Exception:
            language = "en"
    return {
        "ok": False,
        "code": "update_held_by_cutover",
        "update_hold": dict(hold),
        "upgrade_result": hold_upgrade_result(hold, running_version),
        "message": format_panel_hold_message(hold, language),
        "output": None,
        "activation_notice": None,
        "restarting": False,
    }


def format_cli_hold_message(hold: Mapping[str, Any]) -> str:
    """Three-part CLI explanation for `vibe upgrade` (action first, then why, then mono program line)."""
    reason = str(hold.get("reason") or "")
    if reason in RECORD_CONFLICT_REASONS:
        return (
            "Restart this computer, then run `vibe upgrade` again.\n"
            "The update was not installed and nothing was changed: the last update hasn't finished."
        )
    pid = hold.get("pid")
    label = _readable_label(hold.get("label"))
    if type(pid) is int and pid > 0 and label is not None:
        return (
            "Quit the program below, or restart this computer, then run `vibe upgrade` again.\n"
            "The update was not installed and nothing was changed: the last update hasn't finished, "
            "and Avibe is waiting for that program to exit.\n"
            f"{label} (PID {pid})"
        )
    return (
        "Run `vibe restart`; if it is still the same, restart this computer, then run `vibe upgrade` again.\n"
        "The update was not installed and nothing was changed: the last update hasn't finished."
    )


def format_panel_hold_message(hold: Mapping[str, Any], language: str = "en") -> str:
    """One-sentence localized explanation for IM 'Update Now' replies and API messages."""
    from vibe.i18n import t as i18n_t

    reason = str(hold.get("reason") or "")
    if reason in RECORD_CONFLICT_REASONS:
        return i18n_t("update.cutoverHoldRestartComputer", language)
    pid = hold.get("pid")
    label = _readable_label(hold.get("label"))
    if type(pid) is int and pid > 0 and label is not None:
        return i18n_t("update.cutoverHoldNamed", language, label=label, pid=pid)
    return i18n_t("update.cutoverHold", language)
