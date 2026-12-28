"""The opt-in desktop startup receipt written by ``vibe start``."""

from __future__ import annotations

import json
import sys
from typing import Literal, TypedDict

DESKTOP_START_RECEIPT_PREFIX = "@avibe-desktop-start:"
DESKTOP_START_RECEIPT_SCHEMA_VERSION: Literal[1] = 1
DESKTOP_START_RECEIPT_MAX_SCHEMA_VERSION: Literal[4] = 4
DESKTOP_START_RECEIPT_MAX_BYTES = 4096

V1_RECEIPT_REASONS: frozenset[str] = frozenset(
    {
        "startup_failed",
        "handover_refused",
        "handover_failed",
        "runtime_claim_refused",
        "runtime_not_ready",
        "database_disk_full",
        "database_disk_full_unconfirmed",
    }
)

V2_RECEIPT_REASONS: frozenset[str] = frozenset(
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


class DesktopStartReceipt(TypedDict, total=False):
    schema_version: Literal[1, 2, 3, 4]
    outcome: Literal["ready", "failed"]
    origin: str
    reason: str
    pid: int
    label: str
    path: str
    need_bytes: int
    nothing_changed: bool


def desktop_start_receipt_line(
    *,
    origin: str,
    outcome: Literal["ready", "failed"],
    reason: str | None = None,
    schema_version: Literal[1, 2, 3, 4] = DESKTOP_START_RECEIPT_SCHEMA_VERSION,
    pid: int | None = None,
    label: str | None = None,
    path: str | None = None,
    startup_refusal: dict | None = None,
) -> str:
    """Build one bounded receipt frame for the bundled desktop shell."""

    if schema_version == 4:
        from vibe.device_start_messages import valid_path

        if outcome != "failed" or reason != "interrupted_first_start":
            raise ValueError("v4 is only used for interrupted first start")
        checked_path = valid_path(path)
        if not checked_path:
            # Never put an unsafe path on the shell, or leave it waiting for a receipt.
            return desktop_start_receipt_line(origin=origin, outcome="failed", reason="runtime_not_ready")
    elif schema_version == 3:
        from vibe.device_start_messages import valid_path

        if outcome != "failed" or reason != "insufficient_disk_space" or not startup_refusal:
            raise ValueError("v3 is only used for migration space refusal")
        checked_path = valid_path(startup_refusal.get("path"))
        need = startup_refusal.get("need_bytes")
        unchanged = startup_refusal.get("nothing_changed")
        if not (checked_path and type(need) is int and 0 < need <= 2**53 - 1 and type(unchanged) is bool):
            # Never put an unsafe path on the shell, or leave it waiting for a receipt.
            return desktop_start_receipt_line(origin=origin, outcome="failed", reason="runtime_not_ready")
    elif schema_version not in (1, 2):
        raise ValueError(f"unsupported desktop startup receipt schema_version: {schema_version}")
    elif outcome == "ready":
        if reason is not None or pid is not None or label is not None or path is not None:
            raise ValueError("a ready receipt cannot carry a failure reason or detail fields")
    elif outcome == "failed":
        if not reason:
            raise ValueError("a failed receipt requires a reason")
        if schema_version == 1:
            if reason not in V1_RECEIPT_REASONS:
                raise ValueError(f"reason {reason!r} requires desktop startup receipt schema_version 2")
            if pid is not None or label is not None or path is not None:
                raise ValueError("schema_version 1 receipts cannot carry detail fields")
        elif reason not in V1_RECEIPT_REASONS and reason not in V2_RECEIPT_REASONS:
            raise ValueError(f"unknown desktop startup receipt reason: {reason!r}")
    else:
        raise ValueError(f"unsupported desktop startup receipt outcome: {outcome!r}")

    payload: DesktopStartReceipt = {
        "schema_version": schema_version,
        "outcome": outcome,
        "origin": origin,
    }
    if schema_version == 4:
        payload.update(reason="interrupted_first_start", path=checked_path)
    elif schema_version == 3:
        payload.update(reason="insufficient_disk_space", path=checked_path, need_bytes=need, nothing_changed=unchanged)
    elif reason is not None:
        if schema_version == 2 and reason in V2_RECEIPT_REASONS:
            from vibe.device_start_messages import PATH_REASONS, valid_label, valid_path, valid_pid

            if reason == "partial_cut_waiting_for_process":
                checked_pid = valid_pid(pid)
                checked_label = valid_label(label)
                if checked_pid is not None and checked_label is not None:
                    payload["reason"] = reason
                    payload["pid"] = checked_pid
                    payload["label"] = checked_label
                else:
                    payload["reason"] = "partial_cut_waiting_for_recovery"
            elif reason in PATH_REASONS:
                payload["reason"] = reason
                checked_path = valid_path(path)
                if checked_path is not None:
                    payload["path"] = checked_path
            else:
                payload["reason"] = reason
        else:
            payload["reason"] = reason
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    frame = DESKTOP_START_RECEIPT_PREFIX.encode("ascii") + encoded + b"\n"
    if len(frame) > DESKTOP_START_RECEIPT_MAX_BYTES:
        if schema_version in (3, 4):
            return desktop_start_receipt_line(origin=origin, outcome="failed", reason="runtime_not_ready")
        raise ValueError("desktop startup receipt exceeds its byte limit")
    return frame.decode("utf-8")


def emit_desktop_start_receipt(
    *,
    origin: str,
    outcome: Literal["ready", "failed"],
    reason: str | None = None,
    schema_version: Literal[1, 2, 3, 4] = DESKTOP_START_RECEIPT_SCHEMA_VERSION,
    pid: int | None = None,
    label: str | None = None,
    path: str | None = None,
    startup_refusal: dict | None = None,
) -> None:
    """Write and flush one receipt frame without changing normal CLI output."""

    sys.stdout.write(
        desktop_start_receipt_line(
            origin=origin,
            outcome=outcome,
            reason=reason,
            schema_version=schema_version,
            pid=pid,
            label=label,
            path=path,
            startup_refusal=startup_refusal,
        )
    )
    sys.stdout.flush()
