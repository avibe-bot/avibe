"""Helpers for reading OpenCode user config files."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Final, Optional

logger = logging.getLogger(__name__)

# Known OpenCode reasoning options, including explicitly declared Off, mirrored
# from ``vibe.backend_model_catalog.REASONING_EFFORT_VOCABULARY``.
#
# Mirrored rather than imported: this module is stdlib-only so the OpenCode
# read path can stay cheap, while the catalog module pulls in the whole
# ``config`` / ``modules`` import graph. A contract test asserts the mirror, so
# a tier added to the vocabulary cannot silently fall out of OpenCode's save
# path again — which is how catalog-declared ``ultra`` became unsavable (#1840).
OPENCODE_REASONING_VARIANTS: Final[tuple[str, ...]] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
    "persistent",
)
# OpenCode's own token for the absence of reasoning. It is a switch, not a
# level, so Anthropic-compatible providers translate it to a disabled thinking
# block rather than an enabled one naming this value.
_NO_REASONING_VARIANT: Final[str] = "none"

_CUSTOM_PROVIDER_META_KEY = "vibe_remote"
_CUSTOM_PROVIDER_ADAPTERS = {
    "openai-compatible": "@ai-sdk/openai-compatible",
    "anthropic-compatible": "@ai-sdk/anthropic",
}
_CUSTOM_PROVIDER_LABELS = {
    "openai-compatible": "OpenAI compatible",
    "anthropic-compatible": "Anthropic compatible",
}
_RESERVED_PROVIDER_IDS = {
    "alibaba-cn",
    "anthropic",
    "deepseek",
    "github-copilot",
    "google",
    "groq",
    "lm-studio",
    "lmstudio",
    "minimax",
    "mistral",
    "moonshot",
    "ollama",
    "openai",
    "openrouter",
    "poe",
    "together",
    "vercel",
    "xai",
}


@dataclass(slots=True)
class OpenCodeConfigProbeResult:
    config: Optional[Dict[str, Any]] = None
    content: Optional[str] = None
    path: Optional[Path] = None
    existing_paths: list[Path] = field(default_factory=list)
    errors: list[tuple[Path, str]] = field(default_factory=list)

    @property
    def providers(self) -> Dict[str, Dict[str, Any]]:
        """Direct read view only. Writes and Hub import need the original namespaces."""
        return iter_opencode_config_providers(self.config)


class OpenCodeRuntimeConfigInvalidError(RuntimeError):
    """The inherited OpenCode runtime override cannot be safely managed."""


def managed_opencode_runtime_config_content(
    raw: str | bytes | None,
    disabled_mcp: Dict[str, Any] | None = None,
    opencode_version: str | None = None,
    *,
    v2_plugin_dir: str | Path | None = None,
) -> str:
    """Apply Avibe-owned OpenCode runtime policy without mutating user config."""

    if raw is None:
        payload: Any = {}
    else:
        try:
            content = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
            if not isinstance(content, str):
                raise TypeError("runtime config override must be text")
            payload = parse_jsonc_object(content)
        except (TypeError, UnicodeDecodeError, ValueError) as exc:
            raise OpenCodeRuntimeConfigInvalidError(
                "OpenCode runtime config override is invalid JSONC"
            ) from exc
    if not isinstance(payload, dict):
        raise OpenCodeRuntimeConfigInvalidError(
            "OpenCode runtime config override must be a JSON object"
        )

    major = (
        opencode_version.lstrip("v").split(".", 1)[0]
        if isinstance(opencode_version, str) and opencode_version.strip()
        else ""
    )
    is_v1 = major == "1"
    is_v2 = major == "2"

    if not is_v2:
        tools = payload.get("tools")
        managed_tools = dict(tools) if isinstance(tools, dict) else {}
        managed_tools["skill"] = False
        payload["tools"] = managed_tools

        permission = payload.get("permission")
        if permission is None:
            managed_permission: dict[str, Any] = {}
        elif isinstance(permission, str):
            managed_permission = {"*": permission}
        elif isinstance(permission, dict):
            managed_permission = dict(permission)
        else:
            raise OpenCodeRuntimeConfigInvalidError(
                "OpenCode runtime permission override must be a string or object"
            )
        managed_permission["skill"] = "deny"
        payload["permission"] = managed_permission

    managed_mcp = payload.get("mcp")
    managed_mcp = dict(managed_mcp) if isinstance(managed_mcp, dict) else {}
    # Computer Use is exposed through ``vibe computer`` and must never be
    # reintroduced from a stale user or runtime configuration.
    managed_mcp.pop("avibe_computer", None)
    # V2 supports a policy that covers project-native servers whose names are
    # unknown to Avibe. Unknown versions keep the V2 integration policy; V1 keeps
    # the existing per-name behavior and cannot suppress project-level MCP.
    if is_v1:
        for name, entry in (disabled_mcp or {}).items():
            current = managed_mcp.get(name)
            managed_mcp[name] = {**(current if isinstance(current, dict) else entry), "enabled": False}
        for name, entry in list(managed_mcp.items()):
            if isinstance(entry, dict):
                managed_mcp[name] = {**entry, "enabled": False}
    else:
        existing_policies = payload.get("policies")
        policies = list(existing_policies) if isinstance(existing_policies, list) else []
        required_policies: tuple[dict[str, str], ...] = (
            (
                {"action": "integration.use", "resource": "mcp:*", "effect": "deny"},
                {"action": "tool.use", "resource": "question", "effect": "deny"},
                {"action": "tool.use", "resource": "skill", "effect": "deny"},
            )
            if is_v2
            else ({"action": "integration.use", "resource": "mcp:*", "effect": "deny"},)
        )
        for policy in required_policies:
            if policy not in policies:
                policies.append(policy)
        if is_v2 and isinstance(payload.get("provider"), dict) and payload.get("enabled_providers"):
            hub_providers = payload["provider"]
            v2_providers: dict[str, Any] = {}
            for pid, pcfg in hub_providers.items():
                if not isinstance(pid, str) or not isinstance(pcfg, dict):
                    continue
                raw_models = pcfg.get("models") if isinstance(pcfg.get("models"), dict) else {}
                v2_models: dict[str, Any] = {}
                for mid, mcfg in raw_models.items():
                    if not isinstance(mid, str) or not isinstance(mcfg, dict):
                        continue
                    entry: dict[str, Any] = {
                        "modelID": str(mcfg.get("id") or mid),
                        "name": str(mcfg.get("name") or mid),
                        "settings": {},
                        "headers": dict(mcfg["headers"]) if isinstance(mcfg.get("headers"), dict) else {},
                        "body": {},
                    }
                    raw_variants = mcfg.get("variants")
                    if isinstance(raw_variants, dict) and raw_variants:
                        entry["variants"] = [{"id": str(vid)} for vid in raw_variants]
                    v2_models[mid] = entry
                opts = pcfg.get("options") if isinstance(pcfg.get("options"), dict) else {}
                prov_settings: dict[str, Any] = {"transport": "http"}
                if isinstance(opts.get("baseURL"), str) and opts["baseURL"]:
                    prov_settings["baseURL"] = opts["baseURL"]
                if isinstance(opts.get("apiKey"), str) and opts["apiKey"]:
                    prov_settings["apiKey"] = opts["apiKey"]
                prov_entry: dict[str, Any] = {
                    "name": str(pcfg.get("name") or pid),
                    "settings": prov_settings,
                    "headers": {},
                    "body": {},
                    "models": v2_models,
                }
                if isinstance(pcfg.get("npm"), str) and pcfg["npm"]:
                    prov_entry["package"] = pcfg["npm"]
                v2_providers[pid] = prov_entry
            if v2_providers:
                payload["providers"] = v2_providers
                payload["disabled_providers"] = []
                # Last-match-wins: deny all non-Hub providers first, then allow Hub providers.
                hub_policies = [
                    {"action": "provider.use", "resource": "*", "effect": "deny"},
                    *(
                        {"action": "provider.use", "resource": pid, "effect": "allow"}
                        for pid in sorted(v2_providers)
                    ),
                ]
                for policy in hub_policies:
                    if policy not in policies:
                        policies.append(policy)
        payload["policies"] = policies
    if is_v2 and v2_plugin_dir is not None:
        plugin_entry = {"package": str(v2_plugin_dir)}
        existing_plugins = payload.get("plugins")
        plugins = list(existing_plugins) if isinstance(existing_plugins, list) else []
        if plugin_entry not in plugins:
            plugins.append(plugin_entry)
        payload["plugins"] = plugins
    if managed_mcp:
        payload["mcp"] = managed_mcp
    else:
        payload.pop("mcp", None)
    return json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n"


def get_opencode_config_paths(home: Path | None = None) -> list[Path]:
    resolved_home = home or Path.home()
    return [
        resolved_home / ".config" / "opencode" / "opencode.json",
        resolved_home / ".opencode" / "opencode.json",
    ]


def _strip_jsonc_comments(source: str) -> str:
    result: list[str] = []
    in_string = False
    escaped = False
    in_line_comment = False
    in_block_comment = False

    i = 0
    while i < len(source):
        char = source[i]
        next_char = source[i + 1] if i + 1 < len(source) else ""

        if in_line_comment:
            if char == "\n":
                in_line_comment = False
                result.append(char)
            i += 1
            continue

        if in_block_comment:
            if char == "*" and next_char == "/":
                in_block_comment = False
                i += 2
                continue
            if char == "\n":
                result.append(char)
            i += 1
            continue

        if in_string:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            i += 1
            continue

        if char == '"':
            in_string = True
            result.append(char)
            i += 1
            continue

        if char == "/" and next_char == "/":
            in_line_comment = True
            i += 2
            continue

        if char == "/" and next_char == "*":
            in_block_comment = True
            i += 2
            continue

        result.append(char)
        i += 1

    return "".join(result)


def _strip_trailing_commas(source: str) -> str:
    result: list[str] = []
    in_string = False
    escaped = False

    i = 0
    while i < len(source):
        char = source[i]

        if in_string:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            i += 1
            continue

        if char == '"':
            in_string = True
            result.append(char)
            i += 1
            continue

        if char == ",":
            j = i + 1
            while j < len(source) and source[j] in " \t\r\n":
                j += 1
            if j < len(source) and source[j] in "}]":
                i += 1
                continue

        result.append(char)
        i += 1

    return "".join(result)


def parse_jsonc_object(content: str) -> Dict[str, Any]:
    normalized = _strip_trailing_commas(_strip_jsonc_comments(content.lstrip("\ufeff"))).strip()
    if not normalized:
        raise ValueError("empty JSONC content")

    parsed = json.loads(normalized)
    if not isinstance(parsed, dict):
        raise ValueError("root is not a JSON object")
    return parsed


@dataclass(slots=True)
class _JsoncTopLevelProperty:
    key: str
    key_start: int
    value_start: int
    value_end: int
    delimiter_index: int
    delimiter: str


def _consume_json_string(source: str, start: int) -> int:
    i = start + 1
    escaped = False
    while i < len(source):
        char = source[i]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            return i + 1
        i += 1
    raise ValueError("unterminated string")


def _consume_jsonc_comment(source: str, start: int) -> int:
    next_char = source[start + 1] if start + 1 < len(source) else ""
    if next_char == "/":
        i = start + 2
        while i < len(source) and source[i] != "\n":
            i += 1
        return i
    if next_char == "*":
        i = start + 2
        while i + 1 < len(source):
            if source[i] == "*" and source[i + 1] == "/":
                return i + 2
            i += 1
        raise ValueError("unterminated block comment")
    raise ValueError("expected JSONC comment")


def _skip_jsonc_whitespace_and_comments(source: str, start: int) -> int:
    i = start
    while i < len(source):
        char = source[i]
        if char in " \t\r\n":
            i += 1
            continue
        if char == "/" and i + 1 < len(source) and source[i + 1] in "/*":
            i = _consume_jsonc_comment(source, i)
            continue
        return i
    return i


def _find_matching_jsonc_delimiter(source: str, start: int, opening: str, closing: str) -> int:
    depth = 0
    i = start
    while i < len(source):
        char = source[i]
        if char == '"':
            i = _consume_json_string(source, i)
            continue
        if char == "/" and i + 1 < len(source) and source[i + 1] in "/*":
            i = _consume_jsonc_comment(source, i)
            continue
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError(f"unterminated {opening}{closing} structure")


def _consume_jsonc_primitive(source: str, start: int) -> int:
    i = start
    while i < len(source):
        char = source[i]
        if char in " \t\r\n,}]":
            return i
        if char == "/" and i + 1 < len(source) and source[i + 1] in "/*":
            return i
        i += 1
    return i


def _consume_jsonc_value(source: str, start: int) -> int:
    if start >= len(source):
        raise ValueError("missing JSON value")

    char = source[start]
    if char == '"':
        return _consume_json_string(source, start)
    if char == "{":
        return _find_matching_jsonc_delimiter(source, start, "{", "}") + 1
    if char == "[":
        return _find_matching_jsonc_delimiter(source, start, "[", "]") + 1
    return _consume_jsonc_primitive(source, start)


def _line_start(source: str, index: int) -> int:
    return source.rfind("\n", 0, index) + 1


def _detect_newline(source: str) -> str:
    return "\r\n" if "\r\n" in source else "\n"


def _indent_slice(source: str, line_start: int, token_start: int) -> str:
    return source[line_start:token_start].replace("\ufeff", "")


def _scan_jsonc_top_level_properties(
    source: str, object_start: int | None = None
) -> tuple[int, int, list[_JsoncTopLevelProperty]]:
    """Members of the root object, or of the object starting at ``object_start``."""

    if object_start is None:
        root_start = 1 if source.startswith("\ufeff") else 0
        root_start = _skip_jsonc_whitespace_and_comments(source, root_start)
    else:
        root_start = object_start
    if root_start >= len(source) or source[root_start] != "{":
        raise ValueError("root is not a JSON object")

    root_end = _find_matching_jsonc_delimiter(source, root_start, "{", "}")
    properties: list[_JsoncTopLevelProperty] = []

    i = root_start + 1
    while True:
        i = _skip_jsonc_whitespace_and_comments(source, i)
        if i >= root_end:
            break
        if source[i] != '"':
            raise ValueError("expected object property")

        key_end = _consume_json_string(source, i)
        key = json.loads(source[i:key_end])

        colon_index = _skip_jsonc_whitespace_and_comments(source, key_end)
        if colon_index >= len(source) or source[colon_index] != ":":
            raise ValueError("expected ':' after object property name")

        value_start = _skip_jsonc_whitespace_and_comments(source, colon_index + 1)
        value_end = _consume_jsonc_value(source, value_start)
        delimiter_index = _skip_jsonc_whitespace_and_comments(source, value_end)
        delimiter = source[delimiter_index] if delimiter_index < len(source) else ""

        if delimiter not in {",", "}"}:
            raise ValueError("expected ',' or '}' after object property")

        properties.append(
            _JsoncTopLevelProperty(
                key=key,
                key_start=i,
                value_start=value_start,
                value_end=value_end,
                delimiter_index=delimiter_index,
                delimiter=delimiter,
            )
        )

        if delimiter == "}":
            break
        i = delimiter_index + 1

    return root_start, root_end, properties


def upsert_jsonc_object_member(source: str, parent_key: str, key: str, value: object) -> str:
    """Set ``parent_key.key`` to ``value`` (or insert it), leaving every other byte in place.

    Preserves the file's existing formatting, indentation, comments and member
    order. Falls back to a plain ``ValueError`` when the parent is missing or
    not an object; callers decide how to degrade.
    """

    root_start, _root_end, properties = _scan_jsonc_top_level_properties(source)
    parent = next((prop for prop in reversed(properties) if prop.key == parent_key), None)
    if parent is None or source[parent.value_start] != "{":
        raise ValueError(f"{parent_key} is not an object")

    start, end, members = _scan_jsonc_top_level_properties(source, parent.value_start)
    has_multiline_layout = "\n" in source[start:end]

    def serialize_at(child_indent: str) -> str:
        """``value`` as this file lays it out: one unit per depth under ``child_indent``."""

        if not has_multiline_layout:
            return json.dumps(value, ensure_ascii=False)
        unit = _indent_unit(source, start, end) or "  "
        text = json.dumps(value, indent=unit, ensure_ascii=False)
        return _reindent_json(text, child_indent, unit)

    matching = next((member for member in reversed(members) if member.key == key), None)
    if matching is not None:
        member_indent = _indent_slice(source, _line_start(source, matching.key_start), matching.key_start)
        if member_indent.strip() == "" and has_multiline_layout:
            return source[: matching.value_start] + serialize_at(member_indent) + source[matching.value_end :]
        serialized_value = json.dumps(value, indent=2 if has_multiline_layout else None, ensure_ascii=False)
        return source[: matching.value_start] + serialized_value + source[matching.value_end :]

    newline = _detect_newline(source)
    parent_line_start = _line_start(source, start)
    parent_indent = source[parent_line_start:parent.key_start]
    first_member_indent = None
    if members:
        candidate = _indent_slice(source, _line_start(source, members[0].key_start), members[0].key_start)
        if candidate.strip() == "":
            first_member_indent = candidate
    child_indent = first_member_indent or (parent_indent + (_indent_unit(source, start, end) or "  "))
    property_text = f"{json.dumps(key)}: {serialize_at(child_indent)}"

    closing_line_start = _line_start(source, end)
    closing_brace_on_own_line = source[closing_line_start:end].strip() == ""
    trailing_comma = members[-1].delimiter == "," if members else False

    if not members:
        if has_multiline_layout and closing_brace_on_own_line:
            insertion = f"{child_indent}{property_text}{newline}"
            return source[:closing_line_start] + insertion + source[closing_line_start:]
        return source[: start + 1] + property_text + source[end:]

    updated_source = source
    if not trailing_comma:
        last_member = members[-1]
        updated_source = updated_source[: last_member.value_end] + "," + updated_source[last_member.value_end :]

    if not has_multiline_layout:
        insertion_point = end + (0 if trailing_comma else 1)
        prefix = " " if updated_source[insertion_point - 1] not in "{[ \t\r\n" else ""
        suffix = "," if trailing_comma else ""
        return (
            updated_source[:insertion_point]
            + f"{prefix}{property_text}{suffix}"
            + updated_source[insertion_point:]
        )

    insertion_point = closing_line_start + (0 if trailing_comma else 1)
    if closing_brace_on_own_line:
        suffix = "," if trailing_comma else ""
        insertion = f"{child_indent}{property_text}{suffix}{newline}"
        return updated_source[:insertion_point] + insertion + updated_source[insertion_point:]
    insertion_point = end + (0 if trailing_comma else 1)
    suffix = "," if trailing_comma else ""
    insertion = f"{newline}{child_indent}{property_text}{suffix}{newline}{parent_indent}"
    return updated_source[:insertion_point] + insertion + updated_source[insertion_point:]


def _reindent_json(serialized: str, indent: str, unit: str) -> str:
    """Offset every continuation line of a serialized value by its member indent."""

    return serialized.replace("\n", "\n" + indent)


def _indent_unit(source: str, start: int, end: int) -> str | None:
    """The file's nesting unit: the first root-level property's indent, else ``None``."""

    _rs, _re, properties = _scan_jsonc_top_level_properties(source)
    for prop in properties:
        indent = _indent_slice(source, _line_start(source, prop.key_start), prop.key_start)
        if indent.strip() == "" and indent:
            return indent
    return None


def set_jsonc_top_level_string_property(source: str, key: str, value: str) -> str:
    parse_jsonc_object(source)

    root_start, root_end, properties = _scan_jsonc_top_level_properties(source)
    serialized_value = json.dumps(value)

    matching_property = next((prop for prop in reversed(properties) if prop.key == key), None)
    if matching_property is not None:
        return (
            source[: matching_property.value_start]
            + serialized_value
            + source[matching_property.value_end :]
        )

    newline = _detect_newline(source)
    root_line_start = _line_start(source, root_start)
    closing_line_start = _line_start(source, root_end)
    root_indent = _indent_slice(source, root_line_start, root_start)
    first_property_indent = None
    if properties:
        first_property = properties[0]
        first_property_line_start = _line_start(source, first_property.key_start)
        candidate_indent = _indent_slice(source, first_property_line_start, first_property.key_start)
        if candidate_indent.strip() == "":
            first_property_indent = candidate_indent

    child_indent = first_property_indent or (root_indent + "  ")
    property_text = f'{json.dumps(key)}: {serialized_value}'
    has_multiline_layout = "\n" in source[root_start:root_end]
    closing_brace_on_own_line = source[closing_line_start:root_end].strip() == ""

    if not properties:
        if has_multiline_layout:
            insertion = f"{child_indent}{property_text}{newline}"
            return source[:closing_line_start] + insertion + source[closing_line_start:]
        return source[: root_start + 1] + property_text + source[root_end:]

    last_property = properties[-1]
    updated_source = source
    trailing_comma = last_property.delimiter == ","

    if not has_multiline_layout:
        insertion_point = root_end
        if not trailing_comma:
            updated_source = updated_source[: last_property.value_end] + "," + updated_source[last_property.value_end :]
            insertion_point += 1
        prefix = " " if updated_source[insertion_point - 1] not in "{[ \t\r\n" else ""
        suffix = "," if trailing_comma else ""
        return updated_source[:insertion_point] + f"{prefix}{property_text}{suffix}" + updated_source[insertion_point:]

    insertion_point = closing_line_start
    if not trailing_comma:
        updated_source = updated_source[: last_property.value_end] + "," + updated_source[last_property.value_end :]
        if insertion_point > last_property.value_end:
            insertion_point += 1

    if has_multiline_layout and closing_brace_on_own_line:
        suffix = "," if trailing_comma else ""
        insertion = f"{child_indent}{property_text}{suffix}{newline}"
        return updated_source[:insertion_point] + insertion + updated_source[insertion_point:]

    if has_multiline_layout:
        insertion_point = root_end
        if not trailing_comma:
            insertion_point += 1
        suffix = "," if trailing_comma else ""
        insertion = f"{newline}{child_indent}{property_text}{suffix}{newline}{root_indent}"
        return updated_source[:insertion_point] + insertion + updated_source[insertion_point:]


def append_jsonc_top_level_array_item(source: str, key: str, item: Any) -> str:
    """Append ``item`` to top-level JSONC array ``key`` without disturbing existing items or comments."""
    parse_jsonc_object(source)
    _root_start, _root_end, properties = _scan_jsonc_top_level_properties(source)
    matching = next((prop for prop in reversed(properties) if prop.key == key), None)
    if matching is None or source[matching.value_start] != "[":
        raise ValueError(f"{key} is not an array")
    array_start = matching.value_start
    array_end = matching.value_end - 1
    if array_end <= array_start or source[array_end] != "]":
        raise ValueError(f"{key} is not an array")

    i = _skip_jsonc_whitespace_and_comments(source, array_start + 1)
    last_item_end: int | None = None
    has_trailing_comma = False
    while i < array_end:
        item_end = _consume_jsonc_value(source, i)
        last_item_end = item_end
        delim_idx = _skip_jsonc_whitespace_and_comments(source, item_end)
        if delim_idx >= array_end:
            has_trailing_comma = False
            break
        if source[delim_idx] == ",":
            has_trailing_comma = True
            i = _skip_jsonc_whitespace_and_comments(source, delim_idx + 1)
            continue
        raise ValueError(f"unexpected token in array '{key}'")

    serialized = json.dumps(item)
    has_multiline = "\n" in source[array_start : array_end + 1]
    newline = _detect_newline(source)
    if last_item_end is None:
        if has_multiline:
            closing_line_start = _line_start(source, array_end)
            closing_indent = _indent_slice(source, closing_line_start, array_end)
            clean_closing = closing_indent if closing_indent.strip() == "" else ""
            item_indent = clean_closing + "  "
            prefix = "" if source[closing_line_start:array_end].strip() == "" else newline
            return source[:array_end] + f"{prefix}{item_indent}{serialized}{newline}{clean_closing}" + source[array_end:]
        return source[:array_end] + serialized + source[array_end:]

    updated = source
    insert_at = array_end
    if not has_trailing_comma:
        updated = updated[:last_item_end] + "," + updated[last_item_end:]
        insert_at += 1
    if has_multiline:
        closing_line_start = _line_start(updated, insert_at)
        closing_indent = _indent_slice(updated, closing_line_start, insert_at)
        clean_closing = closing_indent if closing_indent.strip() == "" else ""
        item_indent = clean_closing + "  "
        prefix = "" if updated[closing_line_start:insert_at].strip() == "" else newline
        return updated[:insert_at] + f"{prefix}{item_indent}{serialized}{newline}{clean_closing}" + updated[insert_at:]
    return updated[:insert_at] + f" {serialized}" + updated[insert_at:]


def remove_jsonc_member(source: str, parent_key: str | tuple[str, ...], key: str) -> str:
    """Drop ``parent_key.key`` from the text, leaving every other byte in place."""

    start, end, members = _scan_jsonc_top_level_properties(source)
    for part in (parent_key,) if isinstance(parent_key, str) else parent_key:
        parent = next((prop for prop in reversed(members) if prop.key == part), None)
        if parent is None or source[parent.value_start] != "{":
            raise ValueError(f"{part} is not an object")
        start, end, members = _scan_jsonc_top_level_properties(source, parent.value_start)
    index = next((i for i in range(len(members) - 1, -1, -1) if members[i].key == key), None)
    if index is None:
        raise KeyError(key)
    member = members[index]
    if len(members) == 1:
        return source[: start + 1] + source[end:]
    if member.delimiter == ",":
        line_start = _line_start(source, member.key_start)
        cut_start = line_start if source[line_start : member.key_start].strip() == "" else member.key_start
        cut_end = member.delimiter_index + 1
        if cut_start == line_start:
            rest = len(source[cut_end:]) - len(source[cut_end:].lstrip(" \t"))
            if source.startswith("\r\n", cut_end + rest) or source.startswith("\n", cut_end + rest):
                cut_end = source.index("\n", cut_end + rest) + 1
        else:
            cut_end += len(source[cut_end:]) - len(source[cut_end:].lstrip(" \t"))
        return source[:cut_start] + source[cut_end:]
    previous = members[index - 1]
    return source[: previous.delimiter_index] + source[member.value_end :]


def load_first_opencode_user_config(
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> OpenCodeConfigProbeResult:
    active_logger = logger_instance or logger
    result = OpenCodeConfigProbeResult()

    for config_path in get_opencode_config_paths(home):
        if not config_path.exists():
            continue

        result.existing_paths.append(config_path)
        try:
            content = config_path.read_text(encoding="utf-8")
            result.config = parse_jsonc_object(content)
            result.content = content
            result.path = config_path
            return result
        except Exception as exc:
            active_logger.warning(f"Failed to load {config_path}: {exc}")
            result.errors.append((config_path, str(exc)))
            continue

    return result


def _load_or_create_user_config(
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> tuple[Dict[str, Any], Path]:
    active_logger = logger_instance or logger
    probe = load_first_opencode_user_config(home=home, logger_instance=active_logger)

    if probe.path is not None and probe.config is not None:
        return probe.config, probe.path
    if probe.existing_paths:
        raise ValueError("Existing OpenCode config could not be parsed")
    return {}, get_opencode_config_paths(home)[0]


_PROVIDER_NAMESPACES: tuple[tuple[str, str], ...] = (
    ("provider", "options"),
    ("providers", "settings"),
)


def _get_provider_config(
    config: Dict[str, Any],
    provider_id: str,
    *,
    block_key: str = "provider",
) -> Dict[str, Any]:
    provider_map = config.setdefault(block_key, {})
    if not isinstance(provider_map, dict):
        raise ValueError(f"OpenCode config field '{block_key}' is not an object")

    provider_config = provider_map.setdefault(provider_id, {})
    if not isinstance(provider_config, dict):
        raise ValueError(f"OpenCode provider '{provider_id}' config is not an object")
    return provider_config


def _existing_provider_targets(
    config: Dict[str, Any],
    provider_id: str,
) -> list[tuple[str, str, Dict[str, Any]]]:
    """Return every existing ``(block_key, settings_key, provider_config)`` entry for *provider_id*."""
    targets: list[tuple[str, str, Dict[str, Any]]] = []
    for block_key, settings_key in _PROVIDER_NAMESPACES:
        provider_map = config.get(block_key)
        if not isinstance(provider_map, dict) or provider_id not in provider_map:
            continue
        provider_config = provider_map.get(provider_id)
        if not isinstance(provider_config, dict):
            raise ValueError(f"OpenCode provider '{provider_id}' config is not an object")
        targets.append((block_key, settings_key, provider_config))
    return targets


def read_opencode_provider_auth_targets(provider_id: str) -> set[tuple[str | None, str | None]]:
    """Return distinct (base URL, API key) pairs from the sections an edit would touch."""
    config, _ = _load_or_create_user_config()
    pairs = set()
    for _, field, provider in _existing_provider_targets(config, provider_id):
        settings = provider.get(field, {})
        if not isinstance(settings, dict):
            raise ValueError(f"OpenCode provider '{provider_id}' {field} are not an object")
        url = settings.get("baseURL")
        key = settings.get("apiKey")
        if (url is not None and not isinstance(url, str)) or (key is not None and not isinstance(key, str)):
            raise ValueError("Invalid OpenCode provider settings")
        pairs.add((url or None, key or None))
    return pairs


def _provider_write_targets(
    config: Dict[str, Any],
    provider_id: str,
) -> list[tuple[str, str, Dict[str, Any]]]:
    """Resolve the config namespace(s) to update for *provider_id*.

    Existing providers are updated in every namespace where they appear (V1-only,
    V2-only, or both in mixed configs) so effective readback always reflects the
    latest write. New providers use ``providers`` only when the config already
    uses V2 ``providers`` without a legacy ``provider`` block; otherwise V1
    ``provider`` remains the default for backward compatibility.
    """
    existing = _existing_provider_targets(config, provider_id)
    if existing:
        return existing
    if isinstance(config.get("providers"), dict) and not isinstance(config.get("provider"), dict):
        return [("providers", "settings", _get_provider_config(config, provider_id, block_key="providers"))]
    return [("provider", "options", _get_provider_config(config, provider_id, block_key="provider"))]


def _write_opencode_config(config: Dict[str, Any], target_path: Path) -> Path:
    from config.atomic_io import write_atomic

    if "$schema" not in config:
        config["$schema"] = "https://opencode.ai/config.json"
    write_atomic(
        target_path,
        json.dumps(config, indent=2) + "\n",
        follow_symlinks=True,
        mode=0o600,
    )
    return target_path


def _prune_empty_provider_config(config: Dict[str, Any], provider_id: str) -> None:
    for block_key, _settings_key in _PROVIDER_NAMESPACES:
        provider_map = config.get(block_key)
        if not isinstance(provider_map, dict):
            continue
        provider_config = provider_map.get(provider_id)
        if isinstance(provider_config, dict) and not provider_config:
            provider_map.pop(provider_id, None)
        if not provider_map:
            config.pop(block_key, None)


def _normalize_model_id(model_id: str, *, provider_id: str | None = None) -> str:
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("model_id is required")
    candidate = model_id.strip()
    normalized_provider = provider_id.strip().lower() if isinstance(provider_id, str) else ""
    if normalized_provider and candidate.lower().startswith(f"{normalized_provider}/"):
        raise ValueError("model_id must not include a provider prefix")
    return candidate


def _normalize_custom_provider_id(provider_id: str) -> str:
    if not isinstance(provider_id, str) or not provider_id.strip():
        raise ValueError("provider_id is required")
    candidate = provider_id.strip().lower()
    if len(candidate) > 64:
        raise ValueError("provider_id is too long")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", candidate):
        raise ValueError("provider_id must use lowercase letters, numbers, dot, hyphen, or underscore")
    return candidate


def is_reserved_opencode_provider_id(provider_id: str) -> bool:
    if not isinstance(provider_id, str):
        return False
    return provider_id.strip().lower() in _RESERVED_PROVIDER_IDS


def iter_opencode_config_providers(config: Any) -> Dict[str, Dict[str, Any]]:
    """Return merged provider configs across V1 ``provider`` and V2 ``providers`` keys."""
    if not isinstance(config, dict):
        return {}
    merged: Dict[str, Dict[str, Any]] = {}
    for key, _ in _PROVIDER_NAMESPACES:
        block = config.get(key)
        if not isinstance(block, dict):
            continue
        for pid, cfg in block.items():
            if not isinstance(pid, str) or not isinstance(cfg, dict):
                continue
            prev = merged.get(pid)
            if isinstance(prev, dict):
                combined = {**prev, **cfg}
                prev_opts = opencode_provider_settings(prev)
                cur_opts = opencode_provider_settings(cfg)
                if prev_opts or cur_opts:
                    combined["options"] = {**prev_opts, **cur_opts}
                prev_models = prev.get("models") if isinstance(prev.get("models"), dict) else {}
                cur_models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
                if prev_models or cur_models:
                    combined["models"] = {**prev_models, **cur_models}
                merged[pid] = combined
            else:
                merged[pid] = dict(cfg)
    return merged


def opencode_provider_settings(provider_config: Any) -> Dict[str, Any]:
    """Return merged transport/auth settings from V1 ``options`` and V2 ``settings``."""
    if not isinstance(provider_config, dict):
        return {}
    out: Dict[str, Any] = {}
    for key in ("options", "settings"):
        block = provider_config.get(key)
        if isinstance(block, dict):
            out.update(block)
    return out


def _explicit_custom_provider_adapter(provider_config: Dict[str, Any]) -> Optional[str]:
    meta = provider_config.get(_CUSTOM_PROVIDER_META_KEY)
    if isinstance(meta, dict) and meta.get("custom") is True:
        adapter = meta.get("adapter")
        if isinstance(adapter, str) and adapter in _CUSTOM_PROVIDER_ADAPTERS:
            return adapter
    return None


def _provider_package_adapter(provider_config: Dict[str, Any]) -> Optional[str]:
    package = provider_config.get("npm") or provider_config.get("package")
    for adapter, name in _CUSTOM_PROVIDER_ADAPTERS.items():
        if package == name:
            return adapter
    return None


def get_opencode_custom_provider_adapter(
    provider_id: str,
    provider_config: Dict[str, Any],
) -> Optional[str]:
    """Return the compatible-provider adapter for a user custom provider.

    ``vibe_remote.custom`` is the strongest marker, but OpenCode may normalize
    config through its own schema and drop unknown metadata. A non-reserved
    provider block using one of the compatible AI SDK packages with a baseURL is
    still a user-created compatible provider and must stay visible in Settings.
    """

    if not isinstance(provider_id, str) or not isinstance(provider_config, dict):
        return None
    if is_reserved_opencode_provider_id(provider_id):
        return None

    explicit = _explicit_custom_provider_adapter(provider_config)
    if explicit is not None:
        return explicit

    adapter = _provider_package_adapter(provider_config)
    if adapter is None:
        return None
    options = opencode_provider_settings(provider_config)
    base_url = options.get("baseURL")
    if not isinstance(base_url, str) or not base_url.strip():
        return None
    return adapter


def _ensure_custom_provider_meta(
    provider_id: str,
    provider_config: Dict[str, Any],
) -> None:
    adapter = get_opencode_custom_provider_adapter(provider_id, provider_config)
    if adapter is None:
        return
    meta = provider_config.get(_CUSTOM_PROVIDER_META_KEY)
    if isinstance(meta, dict) and meta.get("custom") is True:
        return
    provider_config[_CUSTOM_PROVIDER_META_KEY] = {
        "custom": True,
        "adapter": adapter,
        "adapter_label": _CUSTOM_PROVIDER_LABELS[adapter],
    }


def _normalize_custom_provider_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name is required")
    candidate = name.strip()
    if len(candidate) > 80:
        raise ValueError("name is too long")
    return candidate


def _normalize_custom_provider_adapter(adapter: str) -> str:
    if not isinstance(adapter, str):
        raise ValueError("adapter is required")
    candidate = adapter.strip().lower()
    if candidate not in _CUSTOM_PROVIDER_ADAPTERS:
        raise ValueError("adapter must be openai-compatible or anthropic-compatible")
    return candidate


def _normalize_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("base_url is required")
    candidate = base_url.strip()
    if not candidate.lower().startswith(("http://", "https://")):
        raise ValueError("base_url must start with http:// or https://")
    return candidate


def _provider_uses_anthropic_thinking(
    provider_id: str, provider_config: Dict[str, Any], *, v2: bool
) -> bool:
    if isinstance(provider_id, str) and provider_id.strip().lower() == "anthropic":
        return True
    explicit = _explicit_custom_provider_adapter(provider_config)
    if explicit is not None:
        return explicit == "anthropic-compatible"
    if v2:
        return _provider_package_adapter(provider_config) == "anthropic-compatible"
    # Legacy provider entries use npm and can predate the custom marker.
    meta = provider_config.get(_CUSTOM_PROVIDER_META_KEY)
    return (isinstance(meta, dict) and meta.get("adapter") == "anthropic-compatible") or (
        provider_config.get("npm") == _CUSTOM_PROVIDER_ADAPTERS["anthropic-compatible"]
    )


def _normalize_reasoning_variants(
    reasoning_efforts: Any,
    *,
    provider_id: str,
    provider_config: Dict[str, Any],
    v2_model_id: str | None,
) -> Dict[str, Dict[str, Any]]:
    if reasoning_efforts is None:
        return {}
    if not isinstance(reasoning_efforts, list):
        raise ValueError("reasoning_efforts must be a list")
    variants: Dict[str, Dict[str, Any]] = {}
    uses_anthropic_thinking = _provider_uses_anthropic_thinking(provider_id, provider_config, v2=v2_model_id is not None)
    for raw in reasoning_efforts:
        if not isinstance(raw, str):
            raise ValueError("reasoning_efforts entries must be strings")
        effort = raw.strip()
        if not effort:
            continue
        if effort not in OPENCODE_REASONING_VARIANTS:
            raise ValueError(f"unsupported reasoning effort: {effort}")
        if not uses_anthropic_thinking:
            variants[effort] = {"reasoningEffort": effort}
        elif effort == _NO_REASONING_VARIANT:
            variants[effort] = {"thinking": {"type": "disabled"}}
        elif v2_model_id is None:
            variants[effort] = {"thinking": {"type": "enabled", "effort": effort}}
        else:
            # OpenCode 2.x rejects enabled thinking without a budget before sending the request.
            from core.agent_core.ai.claude_thinking import legacy_thinking_budget, uses_adaptive_thinking

            if uses_adaptive_thinking(v2_model_id):
                variants[effort] = {"thinking": {"type": "adaptive"}, "effort": "low" if effort == "minimal" else effort}
            else:
                variants[effort] = {"thinking": {"type": "enabled", "budgetTokens": legacy_thinking_budget(effort)}}
    return variants


def normalize_opencode_model_variants(raw_variants: Any) -> Dict[str, Dict[str, Any]]:
    """Normalize V1 dict and V2 list model variants into ``{variant_id: variant_dict}``."""
    if isinstance(raw_variants, dict):
        return {
            vid.strip(): (dict(info) if isinstance(info, dict) else {})
            for vid, info in raw_variants.items()
            if isinstance(vid, str) and vid.strip()
        }
    if isinstance(raw_variants, list):
        out: Dict[str, Dict[str, Any]] = {}
        for item in raw_variants:
            if isinstance(item, dict):
                vid = item.get("id")
                if isinstance(vid, str) and vid.strip():
                    out[vid.strip()] = dict(item)
        return out
    return {}


def normalize_opencode_model_entry(model_info: Dict[str, Any]) -> Dict[str, Any]:
    """Return a shallow copy of a model entry with V2 list variants normalized to a dict."""
    entry = dict(model_info)
    if "variants" in entry and isinstance(entry["variants"], (dict, list)):
        entry["variants"] = normalize_opencode_model_variants(entry["variants"])
    return entry


def opencode_provider_models(provider_config: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Include built-in overrides as well as models created by the user."""
    models = provider_config.get("models")
    if not isinstance(models, dict):
        return {}
    return {
        model_id: normalize_opencode_model_entry(model_info)
        for model_id, model_info in models.items()
        if isinstance(model_id, str) and isinstance(model_info, dict)
    }


def _is_vibe_user_model(model_id: str, model_info: Dict[str, Any]) -> bool:
    meta = model_info.get(_CUSTOM_PROVIDER_META_KEY)
    if isinstance(meta, dict) and meta.get("user_model") is True:
        return True
    # Backward compatibility for user models written earlier in this PR before
    # the explicit marker existed. Normal built-in overrides usually set only
    # options/variants; Vibe-created rows carried their own id/name.
    return (
        model_info.get("id") == model_id or model_info.get("modelID") == model_id
    ) and model_info.get("name") == model_id


def read_opencode_provider_user_models(
    provider_id: str,
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Dict[str, Dict[str, Any]]:
    """Return models explicitly configured under ``provider.<id>.models``.

    OpenCode merges its built-in catalog with this user config block.
    We mark these rows as user-managed in the Settings UI; built-in rows
    are read-only because OpenCode currently exposes provider-level
    disablement, not a stable "hide one built-in model" option.
    """

    active_logger = logger_instance or logger
    probe = load_first_opencode_user_config(home=home, logger_instance=active_logger)
    return {
        mid: model for mid, model in opencode_provider_models(probe.providers.get(provider_id, {})).items()
        if _is_vibe_user_model(mid, model)
    }


def read_opencode_custom_providers(
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Dict[str, Dict[str, Any]]:
    active_logger = logger_instance or logger
    probe = load_first_opencode_user_config(home=home, logger_instance=active_logger)
    return {
        pid: provider for pid, provider in probe.providers.items()
        if get_opencode_custom_provider_adapter(pid, provider) is not None
    }


def is_opencode_custom_provider(
    provider_id: str,
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> bool:
    return provider_id in read_opencode_custom_providers(home=home, logger_instance=logger_instance)


def upsert_opencode_custom_provider(
    provider_id: str,
    name: str,
    adapter: str,
    base_url: str,
    *,
    api_key: str | None = None,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Path:
    active_logger = logger_instance or logger
    provider_id = _normalize_custom_provider_id(provider_id)
    name = _normalize_custom_provider_name(name)
    adapter = _normalize_custom_provider_adapter(adapter)
    base_url = _normalize_base_url(base_url)

    config, target_path = _load_or_create_user_config(home=home, logger_instance=active_logger)
    merged_providers = iter_opencode_config_providers(config)
    provider_exists = provider_id in merged_providers
    if not provider_exists and (
        is_reserved_opencode_provider_id(provider_id)
        or provider_id.startswith("avibe-")
    ):
        raise ValueError("provider_id already exists")
    if provider_exists and get_opencode_custom_provider_adapter(
        provider_id,
        merged_providers[provider_id],
    ) is None:
        raise ValueError("provider_id already exists")

    for block_key, settings_key, provider_config in _provider_write_targets(config, provider_id):
        options = provider_config.setdefault(settings_key, {})
        if not isinstance(options, dict):
            raise ValueError(f"OpenCode provider '{provider_id}' {settings_key} are not an object")

        provider_config["name"] = name
        if block_key == "providers":
            provider_config["package"] = _CUSTOM_PROVIDER_ADAPTERS[adapter]
        else:
            provider_config["npm"] = _CUSTOM_PROVIDER_ADAPTERS[adapter]
        options["baseURL"] = base_url
        if api_key:
            options["apiKey"] = api_key
        provider_config[_CUSTOM_PROVIDER_META_KEY] = {
            "custom": True,
            "adapter": adapter,
            "adapter_label": _CUSTOM_PROVIDER_LABELS[adapter],
        }
        models = provider_config.setdefault("models", {})
        if not isinstance(models, dict):
            raise ValueError(f"OpenCode provider '{provider_id}' models are not an object")
    return _write_opencode_config(config, target_path)


def remove_opencode_custom_provider(
    provider_id: str,
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Optional[Path]:
    active_logger = logger_instance or logger
    provider_id = _normalize_custom_provider_id(provider_id)
    probe = load_first_opencode_user_config(home=home, logger_instance=active_logger)
    if probe.path is None or probe.config is None:
        return None

    config = probe.config
    merged = iter_opencode_config_providers(config).get(provider_id)
    if not isinstance(merged, dict):
        return probe.path
    if get_opencode_custom_provider_adapter(provider_id, merged) is None:
        raise ValueError("Only custom providers can be removed")
    for block_key, _settings_key in _PROVIDER_NAMESPACES:
        provider_map = config.get(block_key)
        if not isinstance(provider_map, dict):
            continue
        provider_map.pop(provider_id, None)
        if not provider_map:
            config.pop(block_key, None)
    return _write_opencode_config(config, probe.path)


def upsert_opencode_provider_model(
    provider_id: str,
    model_id: str,
    *,
    reasoning_efforts: Any = None,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Path:
    active_logger = logger_instance or logger
    model_id = _normalize_model_id(model_id, provider_id=provider_id)
    config, target_path = _load_or_create_user_config(home=home, logger_instance=active_logger)

    # A shared ID can point to different SDKs in the two namespaces.
    for block_key, _settings_key, provider_config in _provider_write_targets(config, provider_id):
        variants = _normalize_reasoning_variants(
            reasoning_efforts,
            provider_id=provider_id,
            provider_config=provider_config,
            v2_model_id=model_id if block_key == "providers" else None,
        )
        models = provider_config.setdefault("models", {})
        if not isinstance(models, dict):
            raise ValueError(f"OpenCode provider '{provider_id}' models are not an object")

        model_config = models.setdefault(model_id, {})
        if not isinstance(model_config, dict):
            raise ValueError(f"OpenCode provider '{provider_id}' model '{model_id}' is not an object")

        if block_key == "providers":
            model_config.update(
                {
                    "modelID": model_id,
                    "name": model_id,
                    _CUSTOM_PROVIDER_META_KEY: {"user_model": True},
                }
            )
            if variants:
                model_config["variants"] = [
                    {"id": vid, "settings": settings} for vid, settings in variants.items()
                ]
            else:
                model_config.pop("variants", None)
        else:
            model_config.update(
                {
                    "id": model_id,
                    "name": model_id,
                    _CUSTOM_PROVIDER_META_KEY: {"user_model": True},
                }
            )
            if variants:
                model_config["variants"] = variants
            else:
                model_config.pop("variants", None)

    return _write_opencode_config(config, target_path)


def remove_opencode_provider_model(
    provider_id: str,
    model_id: str,
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Optional[Path]:
    active_logger = logger_instance or logger
    model_id = _normalize_model_id(model_id, provider_id=provider_id)
    probe = load_first_opencode_user_config(home=home, logger_instance=active_logger)

    if probe.path is None or probe.config is None:
        return None

    config = probe.config
    targets = _existing_provider_targets(config, provider_id)
    if not targets:
        return probe.path
    changed = False
    for _block_key, _settings_key, provider_config in targets:
        models = provider_config.get("models")
        if not isinstance(models, dict):
            continue
        if model_id in models:
            models.pop(model_id, None)
            changed = True
            if not models:
                provider_config["models"] = {}
    if not changed:
        return probe.path

    _prune_empty_provider_config(config, provider_id)
    return _write_opencode_config(config, probe.path)


_UNSET: object = object()


def upsert_opencode_provider_auth_settings(
    provider_id: str,
    *,
    api_key: Any = _UNSET,
    base_url: Any = _UNSET,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Optional[Path]:
    """Atomically apply ``apiKey`` and/or ``baseURL`` changes in one config write.

    Each parameter uses ``_UNSET`` to mean unchanged, ``None`` to remove, and a
    string to upsert. Updating both fields on one in-memory document prevents
    partial key-only writes when a write fails.
    """
    if api_key is _UNSET and base_url is _UNSET:
        return None
    active_logger = logger_instance or logger
    needs_create = (isinstance(api_key, str) and bool(api_key)) or (
        isinstance(base_url, str) and bool(base_url)
    )
    if needs_create:
        config, target_path = _load_or_create_user_config(home=home, logger_instance=active_logger)
        targets = _provider_write_targets(config, provider_id)
    else:
        probe = load_first_opencode_user_config(home=home, logger_instance=active_logger)
        if probe.path is None or probe.config is None:
            return None
        config = probe.config
        target_path = probe.path
        targets = _existing_provider_targets(config, provider_id)
        if not targets:
            return target_path

    for _block_key, settings_key, provider_config in targets:
        if api_key is not _UNSET:
            if api_key:
                options = provider_config.setdefault(settings_key, {})
                if not isinstance(options, dict):
                    raise ValueError(f"OpenCode provider '{provider_id}' {settings_key} are not an object")
                options["apiKey"] = api_key
                _ensure_custom_provider_meta(provider_id, provider_config)
            else:
                for key_name in ("options", "settings"):
                    options = provider_config.get(key_name)
                    if isinstance(options, dict):
                        options.pop("apiKey", None)
                        if not options:
                            provider_config.pop(key_name, None)
        if base_url is not _UNSET:
            if base_url:
                options = provider_config.setdefault(settings_key, {})
                if not isinstance(options, dict):
                    raise ValueError(f"OpenCode provider '{provider_id}' {settings_key} are not an object")
                options["baseURL"] = base_url
                _ensure_custom_provider_meta(provider_id, provider_config)
            else:
                for key_name in ("options", "settings"):
                    options = provider_config.get(key_name)
                    if isinstance(options, dict):
                        options.pop("baseURL", None)
                        if not options:
                            provider_config.pop(key_name, None)

    _prune_empty_provider_config(config, provider_id)
    return _write_opencode_config(config, target_path)


def upsert_opencode_provider_api_key(
    provider_id: str,
    api_key: str,
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Path:
    path = upsert_opencode_provider_auth_settings(
        provider_id,
        api_key=api_key,
        home=home,
        logger_instance=logger_instance,
    )
    assert path is not None
    return path


def remove_opencode_provider_api_key(
    provider_id: str,
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Optional[Path]:
    return upsert_opencode_provider_auth_settings(
        provider_id,
        api_key=None,
        home=home,
        logger_instance=logger_instance,
    )


def upsert_opencode_provider_base_url(
    provider_id: str,
    base_url: str,
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Path:
    """Persist a provider's custom ``baseURL`` into ``opencode.json``.

    OpenCode's own auth endpoint (``PUT /auth/{provider_id}``) only stores
    the API key; the per-provider ``baseURL`` lives in the user config
    under ``provider.<id>.options.baseURL`` (V1) or
    ``providers.<id>.settings.baseURL`` (V2).
    """
    path = upsert_opencode_provider_auth_settings(
        provider_id,
        base_url=base_url,
        home=home,
        logger_instance=logger_instance,
    )
    assert path is not None
    return path


def remove_opencode_provider_base_url(
    provider_id: str,
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Optional[Path]:
    """Drop a provider's custom ``baseURL`` from ``opencode.json``.

    Mirrors :func:`remove_opencode_provider_api_key`: removes across both V1
    and V2 namespaces and prunes empty ``options`` / ``settings`` / provider
    blocks so the file does not accumulate empty scaffolding.
    """
    return upsert_opencode_provider_auth_settings(
        provider_id,
        base_url=None,
        home=home,
        logger_instance=logger_instance,
    )


def get_opencode_auth_path(home: Path | None = None) -> Path:
    """Return the absolute path to OpenCode's per-provider auth bundle.

    OpenCode stores ``{providerId: {type: "api"|"oauth", key?, ...}}`` at
    ``~/.local/share/opencode/auth.json``. The Settings UI uses this to
    render a masked preview ("``sk-proj-•••H8mN``") for each configured
    cloud provider — mirroring the Claude / Codex pages so the user can
    see at a glance which providers carry a stored key without having to
    expand each card.
    """
    resolved_home = home or Path.home()
    return resolved_home / ".local" / "share" / "opencode" / "auth.json"


def read_opencode_provider_keys(
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Dict[str, Optional[str]]:
    """Return ``{provider_id: plaintext_key | None}`` from auth.json.

    Plaintext keys never leave the server: ``vibe.api.get_opencode_providers``
    pipes each value through ``_mask_api_key`` before forwarding to the
    Settings UI. ``None`` entries mark OAuth-type providers (or any
    other ``type`` that doesn't carry a static key) — the UI can use
    presence-vs-None to decide whether to show a masked preview vs the
    "signed in via OAuth" affordance.

    A missing or unparseable file returns an empty dict; callers should
    not treat that as an error since OpenCode lazily creates the file
    on first ``PUT /auth/<id>`` call.
    """
    entries = read_opencode_provider_auth_entries(
        home=home, logger_instance=logger_instance
    )
    out: Dict[str, Optional[str]] = {}
    for provider_id, entry in entries.items():
        if entry.get("type") == "api":
            key = entry.get("key")
            out[provider_id] = key if isinstance(key, str) and key else None
        else:
            out[provider_id] = None
    return out


def read_opencode_provider_auth_entries(
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Dict[str, Dict[str, Any]]:
    """Return the raw ``auth.json`` entries keyed by provider_id.

    Useful when callers need both the ``type`` (``"api"`` / ``"oauth"`` /
    other) AND the optional key — the Settings UI surfaces "currently
    active: OAuth" / "API key" badges from the ``type`` field. Plaintext
    secrets stay in process; ``vibe.api.get_opencode_providers`` masks
    or strips before serialising.
    """
    active_logger = logger_instance or logger
    path = get_opencode_auth_path(home)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        active_logger.debug("OpenCode auth.json read failed: %s", exc)
        return {}
    if not isinstance(data, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for provider_id, entry in data.items():
        if not isinstance(provider_id, str) or not isinstance(entry, dict):
            continue
        out[provider_id] = entry
    return out


def read_opencode_provider_base_url(
    provider_id: str,
    *,
    home: Path | None = None,
    logger_instance: Optional[logging.Logger] = None,
) -> Optional[str]:
    """Return the persisted ``baseURL`` for a provider, if any.

    Used by the providers-listing endpoint so the Settings UI can
    pre-populate the Base URL input with the user's last saved value
    instead of starting empty on every reload.
    """

    active_logger = logger_instance or logger
    probe = load_first_opencode_user_config(home=home, logger_instance=active_logger)
    options = opencode_provider_settings(probe.providers.get(provider_id))
    value = options.get("baseURL")
    return value if isinstance(value, str) and value.strip() else None
