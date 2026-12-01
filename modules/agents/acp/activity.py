"""Render ACP tool details for the shared Activity stream."""
import difflib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .events import AcpToolCallUpdate


_DIFF_PREVIEW_MAX_LINES = 4
_DIFF_PREVIEW_MAX_LINE_CHARS = 200
_DIFF_PREVIEW_COMPARE_WINDOW = 64


def _truncate_diff_line(line: str, max_chars: int = _DIFF_PREVIEW_MAX_LINE_CHARS) -> str:
    if len(line) <= max_chars:
        return line
    return line[: max_chars - 3] + "..."


def _format_diff_preview_lines(old_text: str | None, new_text: str) -> list[str]:
    new_lines = new_text.splitlines() if new_text else []
    if old_text is None:
        return [f"+ {_truncate_diff_line(line)}" for line in new_lines[:_DIFF_PREVIEW_MAX_LINES]]

    old_lines = old_text.splitlines() if old_text else []
    old_end = len(old_lines)
    new_end = len(new_lines)
    prefix = 0
    min_len = min(old_end, new_end)
    while prefix < min_len and old_lines[prefix] == new_lines[prefix]:
        prefix += 1
    while old_end > prefix and new_end > prefix and old_lines[old_end - 1] == new_lines[new_end - 1]:
        old_end -= 1
        new_end -= 1
    if prefix == old_end and prefix == new_end:
        return []

    old_window = old_lines[prefix : min(old_end, prefix + _DIFF_PREVIEW_COMPARE_WINDOW)]
    new_window = new_lines[prefix : min(new_end, prefix + _DIFF_PREVIEW_COMPARE_WINDOW)]
    matcher = difflib.SequenceMatcher(None, old_window, new_window, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        preview: list[str] = []
        if tag in ("replace", "delete"):
            for line in old_window[i1:i2][:_DIFF_PREVIEW_MAX_LINES]:
                preview.append(f"- {_truncate_diff_line(line)}")
        if tag in ("replace", "insert"):
            for line in new_window[j1:j2][:_DIFF_PREVIEW_MAX_LINES]:
                preview.append(f"+ {_truncate_diff_line(line)}")
        return preview
    return []


def _readable_tool_path(raw_path: str, cwd: str | None) -> str:
    if not cwd:
        return raw_path
    try:
        resolved = (Path(cwd) / raw_path).resolve()
    except OSError:
        return raw_path
    try:
        return str(resolved.relative_to(Path(cwd).resolve()))
    except (OSError, ValueError):
        return str(resolved)


def _extract_tool_content_texts(content: Sequence[Mapping[str, Any]]) -> list[str]:
    texts: list[str] = []
    for item in content:
        if not isinstance(item, Mapping):
            continue
        item_type = item.get("type")
        if item_type == "diff":
            continue
        inner = item.get("content") if item_type == "content" and isinstance(item.get("content"), Mapping) else item
        if isinstance(inner, Mapping) and inner.get("type") == "text":
            text = inner.get("text")
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
    return texts


def _format_tool_activity(update: AcpToolCallUpdate, state: dict[str, Any]) -> tuple[str, str]:
    """Render one ACP tool call or incremental update into concise activity text."""
    cwd = state.get("cwd")
    title = state.get("title") or state.get("tool_kind") or update.tool_call_id
    if title.startswith("File ") and cwd:
        readable = _readable_tool_path(title[5:], cwd)
        title = f"File {readable}"
    status = state.get("status")
    header = f"{title} ({status})" if status else title
    lines = [header]
    raw_input = state.get("raw_input")
    if state.get("tool_kind") == "execute" and isinstance(raw_input, Mapping):
        command = next((raw_input.get(key) for key in ("CommandLine", "command", "commandLine", "command_line") if raw_input.get(key)), None)
        if isinstance(command, str):
            lines.append(command[:1000])
    seen_locations: set[str] = set()
    for loc in state.get("locations", update.locations):
        if not isinstance(loc, Mapping):
            continue
        raw_path = loc.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        readable = _readable_tool_path(raw_path.strip(), cwd)
        line_num = loc.get("line")
        formatted = (
            f"{readable}:{line_num}"
            if isinstance(line_num, int) and not isinstance(line_num, bool)
            else readable
        )
        if formatted in seen_locations or readable in title:
            continue
        seen_locations.add(formatted)
        lines.append(formatted)
    raw_output = state.get("raw_output")
    if isinstance(raw_output, Mapping):
        for key in ("exitCode", "exit_code"):
            if key in raw_output:
                lines.append(f"exit {raw_output[key]}")
                break
        summary = raw_output.get("stdout") or raw_output.get("output") or raw_output.get("stderr")
    else:
        summary = raw_output
    preview_fragments: list[str] = []
    if isinstance(summary, str) and summary.strip():
        preview_fragments.append(summary.strip())
    for text in _extract_tool_content_texts(state.get("content", update.content)):
        if text not in preview_fragments:
            preview_fragments.append(text)
    if preview_fragments:
        combined = "\n".join(preview_fragments)
        lines.extend(combined[:1000].splitlines()[:4])

    for diff in state.get("diffs", update.diffs):
        lines.append(f"diff: {diff.path}")
        lines.extend(_format_diff_preview_lines(diff.old_text, diff.new_text))

    return "\n".join(lines), title
