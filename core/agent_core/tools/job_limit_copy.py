"""Agent-facing copy when Avibe stops a process group at a resource limit."""

from __future__ import annotations

_MIB = 1024**2
_GIB = 1024**3


def _format_unit(value_bytes: int, unit_bytes: int, unit: str) -> str:
    text = f"{value_bytes / unit_bytes:.1f}"
    if text.endswith(".0"):
        text = text[:-2]
    return f"{text} {unit}"


def _format_memory_pair(amount: int, limit: int) -> tuple[str, str]:
    for unit_bytes, unit in ((_GIB, "GB"), (_MIB, "MiB")):
        amount_text = _format_unit(amount, unit_bytes, unit)
        limit_text = _format_unit(limit, unit_bytes, unit)
        zero_text = f"0 {unit}"
        if (amount and amount_text == zero_text) or (limit and limit_text == zero_text):
            continue
        if amount != limit and amount_text == limit_text:
            continue
        return amount_text, limit_text
    return f"{amount} bytes", f"{limit} bytes"


def limit_line(
    kind: str,
    amount: int,
    limit: int,
    *,
    exit_code: int | None = None,
    uncertain: bool = False,
) -> str:
    if uncertain:
        prefix = (
            f"This command had ended with code {exit_code}. "
            "Avibe tried to stop what it left running"
            if exit_code is not None
            else "Avibe tried to stop this command"
        )
        suffix = " Some processes may still be running."
    else:
        prefix = (
            f"This command had ended with code {exit_code}. "
            "What it left running was stopped by Avibe"
            if exit_code is not None
            else "Command stopped by Avibe"
        )
        suffix = ""

    if kind == "processes":
        return (
            f"{prefix}: it had {amount} processes at once; "
            f"the limit on this computer is {limit}.{suffix}"
        )
    if kind == "memory":
        amount_text, limit_text = _format_memory_pair(amount, limit)
        return (
            f"{prefix}: it used {amount_text} of memory; "
            f"the limit on this computer is {limit_text}.{suffix}"
        )
    raise ValueError(f"Unsupported limit kind: {kind!r}")
