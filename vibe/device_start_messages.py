"""Validation of fields in older Desktop startup receipts."""

from __future__ import annotations

import unicodedata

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

PATH_REASONS: frozenset[str] = frozenset(
    {
        "registry_link_target_missing",
        "registry_unreadable",
        "registry_recovery_files_present",
    }
)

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
