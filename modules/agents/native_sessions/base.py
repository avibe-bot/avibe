from __future__ import annotations

import json
import logging
import re
import shlex
from datetime import datetime
from pathlib import Path
from typing import Protocol

from core.first_prompt import FIRST_TITLE_LIMIT, first_prompt_title
from core.reply_enhancer import strip_quick_reply_buttons
from .types import BackendSessionTitle, NativeResumeSession

logger = logging.getLogger(__name__)
EDGE_SYMBOLS = " \t\r\n`*_~'\"“”‘’.,!?！？。，、：:;；-—…()（）[]【】<>《》「」『』{}|/\\"


class NativeSessionProvider(Protocol):
    agent_name: str

    def list_metadata(self, working_path: str) -> list[NativeResumeSession]:
        """Return lightweight session metadata for a working path."""

    def hydrate_preview(self, item: NativeResumeSession) -> NativeResumeSession:
        """Fill in the assistant preview text for one item."""

    def get_title(
        self,
        *,
        native_session_id: str,
        working_path: str,
        first_user_message: str = "",
    ) -> BackendSessionTitle | None:
        """Return a backfillable title for a native session, if available."""


def restart_step_name(name: str, raw: str | None, *, shell: bool) -> str:
    """Keep paths, option values and command arguments out of a restart fact."""
    if not isinstance(name, str) or not name:
        raise ValueError("missing tool name")
    if not shell:
        return name if re.fullmatch(r"[a-zA-Z_][\w.-]{0,63}", name) else "tool"
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("invalid command")
    if len(raw) > 4096:
        return name
    try:
        lexer = shlex.shlex(raw, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        command = list(lexer)
    except ValueError:
        return name
    if command[:1] == ["cd"] and command[2:3] in (["&&"], [";"]):
        command = command[3:]
    for word in command:
        if re.match(r"[a-zA-Z_]\w*=", word):
            continue
        # Even short, plain-looking positional arguments can be secrets.
        executable = word.rsplit("/", 1)[-1]
        return executable if re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,23}", executable) else name
    return name


def normalize_preview_text(text: str, *, strip_quick_replies: bool = True) -> str:
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    if strip_quick_replies:
        cleaned = strip_quick_reply_buttons(cleaned)
    if "\n---\n" in cleaned:
        cleaned = cleaned.split("\n---\n", 1)[0]
    lines = [line.strip() for line in cleaned.split("\n") if line.strip()]
    return " ".join(lines).strip()


def normalize_title_text(text: str, *, limit: int | None = None) -> str:
    cleaned = normalize_preview_text(text, strip_quick_replies=False)
    if not cleaned:
        return ""
    return cleaned[:limit] if limit is not None else cleaned


def derive_first_prompt_title(first_user_message: str, *, limit: int = FIRST_TITLE_LIMIT) -> BackendSessionTitle | None:
    """Derive a low-confidence backfill title from the first user message."""

    title = first_prompt_title(normalize_title_text(first_user_message), limit=limit)
    if not title:
        return None
    return BackendSessionTitle(title=title, source="derived_first_prompt", confidence="low")


def normalize_multiline_preview_text(
    text: str,
    *,
    strip_quick_replies: bool = True,
) -> str:
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    if strip_quick_replies:
        cleaned = strip_quick_reply_buttons(cleaned)
    if "\n---\n" in cleaned:
        cleaned = cleaned.split("\n---\n", 1)[0]

    normalized_lines: list[str] = []
    previous_blank = False
    for raw_line in cleaned.split("\n"):
        line = raw_line.strip()
        if not line:
            if normalized_lines and not previous_blank:
                normalized_lines.append("")
            previous_blank = True
            continue
        normalized_lines.append(line)
        previous_blank = False

    while normalized_lines and not normalized_lines[0]:
        normalized_lines.pop(0)
    while normalized_lines and not normalized_lines[-1]:
        normalized_lines.pop()

    return "\n".join(normalized_lines).strip()


def trim_edge_symbols(text: str) -> str:
    return (text or "").strip(EDGE_SYMBOLS)


def build_trailing_excerpt(
    text: str,
    limit: int,
    *,
    prefix_ellipsis: bool = True,
    strip_quick_replies: bool = True,
) -> str:
    cleaned = normalize_preview_text(text, strip_quick_replies=strip_quick_replies)
    if not cleaned:
        return ""
    excerpt = cleaned if len(cleaned) <= limit else cleaned[-limit:]
    excerpt = trim_edge_symbols(excerpt) or excerpt.strip()
    if not excerpt:
        return ""
    if len(cleaned) <= limit:
        return excerpt
    return f"...{excerpt}" if prefix_ellipsis else excerpt


def build_tail_preview(
    text: str,
    limit: int = 15,
    *,
    strip_quick_replies: bool = True,
) -> str:
    return build_trailing_excerpt(
        text,
        limit,
        prefix_ellipsis=True,
        strip_quick_replies=strip_quick_replies,
    )


def build_resume_preview(
    text: str,
    limit: int = 200,
    *,
    strip_quick_replies: bool = True,
) -> str:
    cleaned = normalize_multiline_preview_text(
        text,
        strip_quick_replies=strip_quick_replies,
    )
    if not cleaned:
        return ""
    excerpt = cleaned if len(cleaned) <= limit else cleaned[-limit:]
    excerpt = excerpt.strip()
    if len(cleaned) > limit:
        excerpt = excerpt.lstrip()
        return f"...{excerpt}" if excerpt else ""
    return excerpt


def parse_json_blob(blob: str) -> dict:
    try:
        value = json.loads(blob)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def ts_seconds(value: int | float | str | None, *, millis: bool = False) -> float:
    if value in (None, ""):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number / 1000.0 if millis else number


def dt_from_ts(value: int | float | str | None, *, millis: bool = False) -> datetime | None:
    seconds = ts_seconds(value, millis=millis)
    if seconds <= 0:
        return None
    return datetime.fromtimestamp(seconds)


def read_json_lines(path: Path) -> list[dict]:
    rows: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except Exception:
                continue
            if isinstance(value, dict):
                rows.append(value)
    except FileNotFoundError:
        return []
    except Exception as exc:
        logger.warning("Failed to read jsonl %s: %s", path, exc)
    return rows
