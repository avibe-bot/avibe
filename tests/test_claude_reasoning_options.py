from __future__ import annotations

import sys
import importlib.util
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _load_utils_module():
    module_path = Path(__file__).resolve().parents[1] / "modules" / "agents" / "opencode" / "utils.py"
    spec = importlib.util.spec_from_file_location("opencode_utils_for_test", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_utils = _load_utils_module()
build_claude_reasoning_options = _utils.build_claude_reasoning_options
format_claude_model_label = _utils.format_claude_model_label
normalize_claude_reasoning_effort = _utils.normalize_claude_reasoning_effort
resolve_model_reasoning_options = _utils.resolve_model_reasoning_options


def _values(*args):
    return [item["value"] for item in build_claude_reasoning_options(*args)]


def test_claude_options_are_the_stated_ones_or_those_every_model_has() -> None:
    assert _values() == ["__default__", "low", "medium", "high"]
    assert _values(["low", "ultra"]) == ["__default__", "low", "ultra"]
    assert _values([]) == ["__default__"]


@pytest.mark.parametrize("model", ["claude-fable-5", "claude-opus-5-5", "claude-sonnet-5", "opus", "sonnet[1m]"])
def test_one_million_context_label(model: str) -> None:
    assert format_claude_model_label(model) == f"{model} [1M]"


def test_model_reasoning_resolver_does_not_leak_another_model_map() -> None:
    fallback = build_claude_reasoning_options()
    reasoning_options = {
        "future-model": [
            {"value": "__default__", "label": "(Default)"},
            {"value": "ultra", "label": "Ultra"},
        ]
    }

    assert [
        item["value"]
        for item in resolve_model_reasoning_options(reasoning_options, "future-model", fallback)
    ] == ["__default__", "ultra"]
    assert resolve_model_reasoning_options(reasoning_options, "other-model", fallback) == fallback


@pytest.mark.parametrize(("effort", "stated", "sent"), [
    ("max", None, "max"),  # Nobody knows the model: the choice is sent as made, never dropped in silence.
    ("persistent", None, "persistent"),
    ("max", ["low", "high"], None),
    ("high", ["low", "high"], "high"),
    ("high", [], None),
    # Off is the model's to declare.
    ("none", None, None),
    ("none", ["low", "ultra"], None),
    ("none", ["low", "none"], "none"),
    (None, None, None),
    (None, ["low", "none"], None),
])
def test_an_effort_is_dropped_only_when_the_model_is_known_not_to_take_it(effort, stated, sent) -> None:
    assert normalize_claude_reasoning_effort(effort, stated) == sent
