from __future__ import annotations

import hashlib
import itertools
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from core.mcp_hub import scope as mcp_scope
from core import managed_skills, show_git
from core.managed_skills import ManagedSkill
from core.prompt_registry import FAMILY_SECTIONS, PROMPT_MODULES, prompt_text
from core.prompt_studio_catalog import export_prompt_studio_catalog, render_prompt_context
from core.system_prompt_injection import build_system_prompt_injection
from modules.agents.catalog import AGENT_BACKENDS
from modules.agents.codex.agent import CodexAgent
from modules.im import MessageContext
from vibe import cli


_PREVIOUS_VERIFICATION_PRINCIPLE = (
    "- **Verify and communicate.** Confirm outcomes with evidence appropriate to the matter, "
    "and be honest about uncertainty. When reporting, lead with the conclusion and explain "
    "implications and matters that need the other person's decision."
)
_EVIDENCE_LED_PRINCIPLE = (
    "- **Verify and communicate.** Proactively seek evidence and deepen understanding. "
    "Ground judgments in facts and take responsibility for their reliability and practical value. "
    "Turn uncertainty into motivation for exploration and action, rather than an excuse to stop prematurely."
)


def _inputs(backend="codex", history="managed", skill_mode="pages"):
    options = {
        "context": {
            "user_id": "reviewer",
            "channel_id": "review",
            "platform": "avibe",
            "platform_specific": {
                "agent_session_id": "sesreview",
                "agent_session_target": {"native_session_fork": {"source_session_id": "sessource"}},
            },
        },
        "skills_cwd": "/fixture/project",
        "enabled_agents": [
            {"name": "zeta", "backend": "claude", "description": "Last"},
            {"name": "alpha", "backend": "codex", "description": "First"},
        ],
    }
    if backend == "vibey":
        # Only a Vibey Turn runs as a Bot; the main Bot also renders its own section.
        options["bot"] = {
            "handle": "main", "display_name": "", "role": "The user's main Bot.", "session_id": "ses_main",
            "builtin": True,
        }
        options["projects"] = [
            {"name": "Avibe", "description": "Build Avibe."},
        ]
    return {"backend": backend, "agent_instructions": "Custom {unchanged} instructions", "options": options}


def _environment(monkeypatch, history="managed", skill_mode="pages"):
    monkeypatch.setenv("CODEX_HOME", "/fixture/codex")
    monkeypatch.setattr(show_git, "show_git_checkpointing_active", lambda: history != "off")
    monkeypatch.setattr(show_git, "_workspace_is_self_managed", lambda _: history == "self-managed")
    names = [f"skill-{index:02}" for index in range(26)] + ["use-avibe-vault"]
    if skill_mode == "single":
        names = names[:1]
    skills = [
        ManagedSkill(name, f"Description {name}", Path("/fixture") / name, (0,), disable_model_invocation=skill_mode == "manual")
        for name in names
    ] if skill_mode != "empty" else []
    monkeypatch.setattr(managed_skills, "resolve_skills", lambda *_args, **_kwargs: skills)
    servers = [{"name": f"docs-{index:02}", "description": "Docs", "state": "ok"} for index in range(26 if skill_mode == "pages" else 1)]
    monkeypatch.setattr(mcp_scope, "summaries", lambda _selected: servers)


@pytest.mark.parametrize("backend,history,skill_mode", itertools.product(
    AGENT_BACKENDS, ("off", "managed", "self-managed"), ("empty", "manual", "single", "pages"),
))
def test_export_reconstructs_production_text_with_source_for_every_block(monkeypatch, backend, history, skill_mode):
    _environment(monkeypatch, history, skill_mode)
    request = _inputs(backend, history, skill_mode)
    result = render_prompt_context(request)
    options = dict(request["options"])
    options["backend"] = backend
    options["context"] = MessageContext(**options["context"])
    common = build_system_prompt_injection(**options)
    production = build_system_prompt_injection(agent_instructions=request["agent_instructions"], **options)
    assert production == common + "\n\n# Agent\n\n" + request["agent_instructions"]
    if backend == "codex":
        production = CodexAgent._render_developer_prompt_snapshot(production)

    assert result["text"] == production
    assert "".join(block["text"] for block in result["blocks"]) == production
    principles = prompt_text("agent-working-principles")
    assert production.count(principles) == 1
    assert production.index(principles) < production.index(prompt_text("base-capabilities-body"))
    assert [block["text"] for block in result["blocks"] if block["id"] == "agent-working-principles"] == [principles]
    catalog = {module.id: module for module in PROMPT_MODULES}
    ids = [block["id"] for block in result["blocks"]]
    assert ids == [module_id for module_id in catalog if module_id in ids]
    assert "computer-use-prompt" not in ids
    assert ids[-2 if backend == "codex" else -1] == "agent-instructions"
    for block in result["blocks"]:
        assert block["source_path"] == catalog[block["id"]].source_path
    assert result == render_prompt_context(request)
    assert request["options"]["context"]["platform"] == "avibe"
    if skill_mode in {"single", "pages"}:
        assert production.count(prompt_text("skills-prompt")) == 1
        assert (
            "Consider whether any available Skills would help in the current situation. "
            "Load those you choose with `vibe skill load -- <name> [<name> ...]`; "
            "reuse any already loaded in this conversation."
        ) in production
        assert "If the user requests a Skill by exact name, use that Skill." in production
        assert "vibe skill load -- <name>" in production
        assert ("vibe skill list --page 2" in production) == (skill_mode == "pages")
        assert "- skill-00: Description skill-00" in production
    elif skill_mode == "manual":
        assert (
            "If the user requests a Skill by exact name, load it with "
            "`vibe skill load -- <name>` or reuse it if already loaded in this conversation."
        ) in production
        assert "Consider whether any available Skills" not in production
        assert production.count("## Skills") == 1
    else:
        assert "skills-prompt" not in ids
        assert "skills-manual-prompt" not in ids
    assert "disable-model-invocation" not in production
    assert "Before acting on a task covered" not in production
    assert "reuse an earlier successful load that remains in context" not in production


@pytest.mark.parametrize("backend", AGENT_BACKENDS)
@pytest.mark.parametrize("custom", ["", "中文 {verbatim}\n\nKeep my spacing.\n"])
def test_custom_instructions_only_change_the_final_content_block(monkeypatch, backend, custom):
    _environment(monkeypatch)
    request = _inputs(backend)
    request["agent_instructions"] = ""
    common = render_prompt_context(request)
    request["agent_instructions"] = custom
    rendered = render_prompt_context(request)
    custom_blocks = [block for block in rendered["blocks"] if block["id"] == "agent-instructions"]
    assert len(custom_blocks) == bool(custom)
    assert [block for block in rendered["blocks"] if block["id"] != "agent-instructions"] == common["blocks"]
    if custom:
        assert custom_blocks[0]["text"] == "\n\n# Agent\n\n" + custom
        tokens = MarkdownIt().parse(rendered["text"])
        headings = [
            (token.tag, tokens[index + 1].content)
            for index, token in enumerate(tokens) if token.type == "heading_open"
        ]
        assert headings[-1] == ("h1", "Agent")
    catalog = export_prompt_studio_catalog()["documents"][0]["blocks"]
    assert [block["id"] for block in catalog][-2:] == [
        "runtime-agent-instructions", "runtime-runtime-snapshot-close",
    ]


@pytest.mark.parametrize("backend", AGENT_BACKENDS)
def test_evidence_led_principle_is_shared_by_production_export_and_studio(monkeypatch, backend):
    _environment(monkeypatch)
    request = _inputs(backend)
    rendered = render_prompt_context(request)
    options = dict(request["options"])
    options["backend"] = backend
    options["context"] = MessageContext(**options["context"])
    production = build_system_prompt_injection(agent_instructions=request["agent_instructions"], **options)
    if backend == "codex":
        production = CodexAgent._render_developer_prompt_snapshot(production)
    studio = next(
        block for block in export_prompt_studio_catalog()["documents"][0]["blocks"]
        if block["id"] == "runtime-agent-working-principles"
    )
    assert rendered["text"] == production
    assert studio["source_path"] == "core/prompts/agent-working-principles.md"
    for text in (prompt_text("agent-working-principles"), production, studio["source"]):
        assert text.count(_EVIDENCE_LED_PRINCIPLE) == 1
        assert _PREVIOUS_VERIFICATION_PRINCIPLE not in text


@pytest.mark.parametrize("backend", AGENT_BACKENDS)
@pytest.mark.parametrize("model", ["gpt-6.3-astra", "deepseek-v4-flash", "claude-opus-5-6", "gemini-4-neon-high", ""])
@pytest.mark.parametrize("slip", [True, False])
def test_gpt_reads_that_its_memory_is_not_its_closing_slip(backend, model, slip):
    """It handed in the slip in place of the memory it was asked for, or packed the memory into it (2027-01-01)."""
    line = "hedging everything. A <context-checkpoint-request> comes from the system: your final message is then the checkpoint it asks for, not the slip.\n\n"
    context = MessageContext(user_id="u", channel_id="c", platform="avibe", platform_specific={"agent_session_id": "sesabc1234567", "speaks_by_send": True, "slip": slip})
    prompt = build_system_prompt_injection(backend=backend, model=model, context=context, speaks_by_send=True, topics=True, slip=slip)
    assert ("It is your closing slip" in prompt) is slip
    reads_it = slip and backend == "vibey" and model.startswith("gpt")
    assert (line in prompt) is reads_it and prompt.count("context-checkpoint-request") == int(reads_it)


@pytest.mark.parametrize("backend", AGENT_BACKENDS)
@pytest.mark.parametrize("model,section", [
    ("gpt-5.5", "gpt-reporting-prompt"), ("openai/gpt-5.4-codex", "gpt-reporting-prompt"), ("avibe-0123456789abcdef01234567/o3", "gpt-reporting-prompt"),
    ("deepseek-v4-flash", "deepseek-news-prompt"), ("deepseek/deepseek-chat", "deepseek-news-prompt"), ("avibe-0123456789abcdef01234567/deepseek-v4-pro", "deepseek-news-prompt"),
    ("claude-opus-4-7", None), ("anthropic/claude-sonnet-4-6", None), ("gemini-3-pro", None), ("kimi-k3", None), ("", None),
])
def test_a_section_of_one_family_follows_the_principles_for_its_models_alone(monkeypatch, backend, model, section):
    _environment(monkeypatch)
    request = _inputs(backend)
    request["options"]["model"] = model
    result = render_prompt_context(request)
    options = dict(request["options"])
    options["backend"] = backend
    options["context"] = MessageContext(**options["context"])
    production = build_system_prompt_injection(agent_instructions=request["agent_instructions"], **options)
    if backend == "codex":
        production = CodexAgent._render_developer_prompt_snapshot(production)
    assert result["text"] == production

    ids = [block["id"] for block in result["blocks"]]
    assert set(FAMILY_SECTIONS.values()) & set(ids) == ({section} if section else set())
    guidance = prompt_text(section) if section else ""
    if section:
        assert production.count(guidance) == 1 and ids[ids.index("agent-working-principles") + 1] == section
    without = dict(request, options={key: value for key, value in request["options"].items() if key != "model"})
    assert (result["text"].replace(guidance, "") if section else result["text"]) == render_prompt_context(without)["text"]


def test_runtime_snapshot_has_only_tags_and_verbatim_content():
    prompt = "User-authored 内容 {unchanged}\n"
    assert prompt_text("runtime-snapshot-open") == "<avibe_runtime_instructions>\n\n"
    assert CodexAgent._render_developer_prompt_snapshot(prompt) == (
        "<avibe_runtime_instructions>\n\n" + prompt + "\n</avibe_runtime_instructions>"
    )


@pytest.mark.parametrize("backend", AGENT_BACKENDS)
@pytest.mark.parametrize("skill_mode", ["empty", "manual", "single", "pages"])
def test_retired_codex_only_prompt_modules_are_absent(monkeypatch, backend, skill_mode):
    _environment(monkeypatch, skill_mode=skill_mode)
    rendered = render_prompt_context(_inputs(backend, skill_mode=skill_mode))
    ids = {block["id"] for block in rendered["blocks"]}
    assert "codex-skill-reuse" not in ids
    assert "codex-generated-images" not in ids
    assert "## Codex-generated images" not in rendered["text"]


@pytest.mark.parametrize("backend,history,skill_mode", itertools.product(
    AGENT_BACKENDS, ("off", "managed", "self-managed"),
    ("empty", "manual", "single", "pages"),
))
def test_separated_capabilities_keep_independent_markdown_sections(monkeypatch, backend, history, skill_mode):
    _environment(monkeypatch, history, skill_mode)
    rendered = render_prompt_context(_inputs(backend, history, skill_mode))
    parser = MarkdownIt()
    tokens = parser.parse(rendered["text"])
    section = None
    sections = {}
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag == "h2":
            section = tokens[index + 1].content
            sections[section] = []
        elif token.type == "inline" and tokens[index - 1].type != "heading_open" and section:
            sections[section].extend(token.content.splitlines())
    expected_sections = {
        "skills-prompt": "Skills",
        "skills-manual-prompt": "Skills",
        "skills-pagination-prompt": "Available skills",
        "skills-catalog": "Available skills",
        "skills-more-notice": "Available skills",
    }
    for block in rendered["blocks"]:
        if block["id"] not in expected_sections:
            continue
        members = sections[expected_sections[block["id"]]]
        block_tokens = parser.parse(block["text"])
        for index, token in enumerate(block_tokens):
            if token.type == "inline" and (index == 0 or block_tokens[index - 1].type != "heading_open"):
                assert all(line in members for line in token.content.splitlines()), block["id"]
    assert ("Available skills" in sections) == (skill_mode in {"single", "pages"})


@pytest.mark.parametrize("backend", AGENT_BACKENDS)
def test_working_principles_remain_without_session_skills_or_optional_capabilities(backend):
    request = {
        "backend": backend,
        "options": {
            "include_quick_replies": False,
            "include_context_guidance": False,
        },
    }
    rendered = render_prompt_context(request)
    blocks = rendered["blocks"]
    if backend == "codex":
        blocks = blocks[1:-1]
    expected = [
        "base-capabilities-intro", "agent-working-principles", "base-capabilities-body",
    ]
    assert [block["id"] for block in blocks] == [*expected, "show-pages-prompt"]
    assert blocks[1]["text"] == prompt_text("agent-working-principles")
    assert rendered == render_prompt_context(request)


def test_exported_sources_cover_all_rendered_branches(monkeypatch):
    visited = set()
    for backend, history, skill_mode in itertools.product(
        AGENT_BACKENDS, ("off", "managed", "self-managed"), ("empty", "manual", "pages"),
    ):
        _environment(monkeypatch, history, skill_mode)
        request = _inputs(backend, history, skill_mode)
        if family := {"codex": "gpt-5.5", "opencode": "deepseek-v4-flash"}.get(backend):  # One of each that has a section of its own.
            request["options"]["model"] = family
        result = render_prompt_context(request)
        visited.update(block["id"] for block in result["blocks"])
    assert visited == {module.id for module in PROMPT_MODULES}


def test_pagination_keeps_its_own_source_provenance(monkeypatch):
    _environment(monkeypatch)
    rendered = render_prompt_context(_inputs())
    blocks = {block["id"]: block for block in rendered["blocks"]}
    rows = "\n".join(f"- skill-{index:02}: Description skill-{index:02}" for index in range(25))
    assert blocks["skills-catalog-heading"]["text"] == "\n\n## Available skills\n"
    assert blocks["skills-catalog"]["text"] == prompt_text("skills-catalog").format(skill_rows=rows)
    assert blocks["skills-more-notice"] == {
        "id": "skills-more-notice",
        "source_path": "core/prompts/skills-more.md",
        "text": "\n" + prompt_text("skills-more-notice").format(next_page=2),
    }
    assert "| Agent Name | Backend | Agent Description |" in prompt_text("harness-agents-prompt")


@pytest.mark.parametrize("backend", AGENT_BACKENDS)
def test_history_state_is_not_a_prompt_dependency(monkeypatch, backend):
    _environment(monkeypatch)
    request = _inputs(backend)
    before = render_prompt_context(request)

    def unexpected_probe(*_args):
        raise AssertionError("Prompt composition must not inspect Show history")

    monkeypatch.setattr(show_git, "show_git_checkpointing_active", unexpected_probe)
    monkeypatch.setattr(show_git, "_workspace_is_self_managed", unexpected_probe)
    assert render_prompt_context(request) == before
    assert not any(block["id"].startswith("show-history-") for block in before["blocks"])


def test_rendered_revision_changes_only_when_rendered_bytes_change(monkeypatch):
    _environment(monkeypatch)
    request = _inputs()
    before = render_prompt_context(request)
    request["options"]["enabled_agents"].reverse()
    assert render_prompt_context(request) == before
    request["options"]["context"]["message_id"] = "a-different-turn"
    assert render_prompt_context(request) == before
    request["agent_instructions"] = "Revised instructions"
    assert render_prompt_context(request)["revision"] != before["revision"]


def test_live_skill_changes_preserve_the_static_usage_prefix(monkeypatch):
    _environment(monkeypatch)
    request = _inputs()
    before = render_prompt_context(request)
    skills = managed_skills.resolve_skills("/fixture/project")
    updated = [replace(skill, description="Updated description") for skill in reversed(skills)]
    monkeypatch.setattr(managed_skills, "resolve_skills", lambda *_args, **_kwargs: updated)
    after = render_prompt_context(request)
    before_blocks = before["blocks"]
    after_blocks = after["blocks"]
    row_index = next(index for index, block in enumerate(before_blocks) if block["id"] == "skills-catalog")
    assert after_blocks[:row_index] == before_blocks[:row_index]
    assert after_blocks[row_index + 1:] == before_blocks[row_index + 1:]
    assert after_blocks[row_index]["text"] != before_blocks[row_index]["text"]
    assert after == render_prompt_context(request)


def test_debug_cli_exports_both_sources_and_production_blocks(monkeypatch, tmp_path, capsys):
    _environment(monkeypatch)
    source = export_prompt_studio_catalog()
    context_file = tmp_path / "context.json"
    context_file.write_text(json.dumps(_inputs()), encoding="utf-8")
    args = cli.build_parser().parse_args(["debug", "prompt", "export", "--context-file", str(context_file)])
    assert cli.cmd_debug_prompt(args) == 0
    exported = json.loads(capsys.readouterr().out)
    assert exported["documents"] == source["documents"]
    assert exported["catalog_revision"] == source["catalog_revision"]
    assert exported["rendered"]["scope"] == "avibe-injection"
    assert "{skill_rows}" not in exported["rendered"]["text"]
    assert "{enabled_agents_rows}" not in exported["rendered"]["text"]


def test_real_cli_discovers_updated_skill_and_exports_its_rendered_row(monkeypatch, tmp_path):
    for name, value in vars(managed_skills).items():
        if name.endswith("_ENV") and isinstance(value, str):
            monkeypatch.delenv(value, raising=False)
    project = tmp_path / "project"
    skill = project / ".agents" / "skills" / "review-example" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    context_file = tmp_path / "context.json"
    context_file.write_text(json.dumps({
        "backend": "opencode",
        "options": {"skills_cwd": str(project), "include_context_guidance": False},
    }), encoding="utf-8")
    command = [sys.executable, "-c", "from vibe.cli import main; main()", "debug", "prompt", "export", "--context-file", str(context_file)]

    def exported_row():
        payload = json.loads(subprocess.check_output(command, text=True, cwd=Path(__file__).resolve().parents[1]))
        rendered = payload["rendered"]
        assert "".join(block["text"] for block in rendered["blocks"]) == rendered["text"]
        return rendered

    skill.write_text("---\nname: review-example\ndescription: First revision\n---\nBody only on load.\n", encoding="utf-8")
    first = exported_row()
    assert "- review-example: First revision" in first["text"]
    assert "Body only on load." not in first["text"]
    skill.write_text("---\nname: review-example\ndescription: Second revision\n---\nBody only on load.\n", encoding="utf-8")
    second = exported_row()
    assert "- review-example: Second revision" in second["text"]
    assert second["revision"] != first["revision"]


@pytest.mark.parametrize("payload", [
    [], None, {"backend": "unknown"}, {"backend": "codex", "options": {"unknown": True}},
    {"backend": "claude", "options": {"backend": "codex"}},
])
def test_debug_cli_rejects_invalid_context_without_partial_json(tmp_path, capsys, payload):
    context_file = tmp_path / "context.json"
    context_file.write_text(json.dumps(payload), encoding="utf-8")
    args = cli.build_parser().parse_args(["debug", "prompt", "export", "--context-file", str(context_file)])
    assert cli.cmd_debug_prompt(args) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert captured.err


_EXPORT_ERRORS = {
    "invalidField": "Invalid field type or missing required field: {field}",
    "unknownField": "Unknown field: {field}",
    "invalidJson": "The context file must contain valid UTF-8 JSON.",
    "unreadableContext": "Cannot read the context file. Check its path and permissions.",
    "invalidContext": "The context must be a JSON object containing only backend, agent_instructions and options.",
    "invalidBackend": "backend must be claude, codex or opencode.",
}


def _export_error(kind: str, field: str = "") -> str:
    return "Prompt export failed: " + _EXPORT_ERRORS[kind].format(field=field) + "\n"


@pytest.mark.parametrize("options,field,kind", [
    ({"context": {"user_id": "u", "channel_id": "c", "platform_specific": [1]}}, "options.context.platform_specific", "invalidField"),
    ({"context": {"user_id": "u", "channel_id": "c", "platform_specific": "text"}}, "options.context.platform_specific", "invalidField"),
    ({"context": {"user_id": "u", "channel_id": "c", "unknown": 1}}, "options.context.unknown", "unknownField"),
    ({"context": {"user_id": "u"}}, "options.context.channel_id", "invalidField"),
    ({"include_show_pages": False}, "options.include_show_pages", "unknownField"),
    ({"include_codex_generated_images": True}, "options.include_codex_generated_images", "unknownField"),
    ({"agent_instructions": "second owner"}, "options.agent_instructions", "unknownField"),
    ({"enabled_agents": 123}, "options.enabled_agents", "invalidField"),
    ({"unknown": True}, "options.unknown", "unknownField"),
])
def test_cli_reports_validation_before_rendering(monkeypatch, tmp_path, capsys, options, field, kind):
    def unexpected_render(*_args, **_kwargs):
        pytest.fail("Invalid input reached production rendering")

    monkeypatch.setattr(managed_skills, "resolve_skills", unexpected_render)
    context_file = tmp_path / "context.json"
    context_file.write_text(json.dumps({
        "backend": "codex", "options": {"skills_cwd": "/fixture/project", **options},
    }), encoding="utf-8")
    args = cli.build_parser().parse_args(["debug", "prompt", "export", "--context-file", str(context_file)])
    assert cli.cmd_debug_prompt(args) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == _export_error(kind, field)


@pytest.mark.parametrize("agents,location", [
    ("codex", ""), ("", ""), ({"name": "codex"}, ""), ({}, ""),
    (True, ""), (123, ""), (1.5, ""),
    (["codex"], ".0"), ([None], ".0"), ([42], ".0"), ([[]], ".0"),
    ([{}], ".0"), ([{"description": "Code review"}], ".0"),
    ([{"name": "   "}], ".0"), ([{"name": "!!!"}], ".0"),
    ([{"name": "codex"}, {}], ".1"),
])
def test_cli_rejects_invalid_json_agent_inputs(monkeypatch, tmp_path, capsys, agents, location):
    def unexpected_discovery(*_args, **_kwargs):
        pytest.fail("Invalid Agent input reached production rendering")

    monkeypatch.setattr(managed_skills, "resolve_skills", unexpected_discovery)
    request = _inputs()
    request["options"]["enabled_agents"] = agents
    context_file = tmp_path / "context.json"
    context_file.write_text(json.dumps(request), encoding="utf-8")
    args = cli.build_parser().parse_args(["debug", "prompt", "export", "--context-file", str(context_file)])
    assert cli.cmd_debug_prompt(args) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == _export_error("invalidField", f"options.enabled_agents{location}")


@pytest.mark.parametrize("agents,expected_rows", [
    (None, []), ([], []),
    ([{"name": "codex"}], ["| codex | unknown | (no description) |"]),
    ([{"normalized_name": "Custom_Agent", "description": "Review"}], ["| Custom_Agent | unknown | Review |"]),
    ([{"name": "zeta"}, {"name": "alpha", "backend": "codex"}], [
        "| alpha | codex | (no description) |", "| zeta | unknown | (no description) |",
    ]),
])
def test_cli_renders_valid_json_agent_arrays(monkeypatch, tmp_path, capsys, agents, expected_rows):
    _environment(monkeypatch)
    request = _inputs()
    request["options"]["enabled_agents"] = agents
    context_file = tmp_path / "context.json"
    context_file.write_text(json.dumps(request), encoding="utf-8")
    args = cli.build_parser().parse_args(["debug", "prompt", "export", "--context-file", str(context_file)])
    assert cli.cmd_debug_prompt(args) == 0
    output = capsys.readouterr()
    assert output.err == ""
    rendered = json.loads(output.out)["rendered"]
    tables = [block for block in rendered["blocks"] if block["id"] == "harness-agents-prompt"]
    assert bool(tables) == bool(expected_rows)
    if tables:
        agents_table = tables[0]["text"].split("| Agent Name | Backend | Agent Description |", 1)[1]
        rows = [line for line in agents_table.splitlines() if line.startswith("| ")][1:]
        assert rows == expected_rows
    omitted = _inputs()
    del omitted["options"]["enabled_agents"]
    if agents is None:
        assert render_prompt_context(omitted) == rendered


@pytest.mark.parametrize("content,kind", [
    (b"{", "invalidJson"), (b"\xff", "invalidJson"), (None, "unreadableContext"),
    (b"null", "invalidContext"), (b'{}', "invalidBackend"),
    (b'{"backend":"codex","extra":1}', "invalidContext"),
])
def test_cli_reports_invalid_context_files(monkeypatch, tmp_path, capsys, content, kind):
    context_file = tmp_path / "context.json"
    if content is not None:
        context_file.write_bytes(content)
    args = cli.build_parser().parse_args(["debug", "prompt", "export", "--context-file", str(context_file)])
    assert cli.cmd_debug_prompt(args) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == _export_error(kind)


def test_approved_guidance_changes_preserve_all_other_injection_bytes(monkeypatch):
    outputs = []
    changed = {
        "skills-prompt",
        "skills-manual-prompt",
        "codex-skill-reuse",
        "codex-generated-images",
        "mcp-capabilities-prompt",
        "mcp-catalog",
        "mcp-pagination-prompt",
        "mcp-more-notice",
        # Updated in the partner-aligned system prompt refactor:
        "agent-working-principles",
        "base-capabilities-body",
        "quick-replies-prompt",
        "harness-agents-prompt",
        "project-context-prompt",
        "session-title-prompt",
    }
    for backend, history, skill_mode in itertools.product(
        ("claude", "codex", "opencode"), ("off", "managed", "self-managed"), ("empty", "manual", "pages"),
    ):
        _environment(monkeypatch, history, skill_mode)
        blocks = render_prompt_context(_inputs(backend, history, skill_mode))["blocks"]
        outputs.append("".join(block["text"] for block in blocks if block["id"] not in changed))
    digest = hashlib.sha256(json.dumps(outputs, ensure_ascii=False).encode()).hexdigest()
    # Captured on unmodified master (1f88ab551a) over all untouched blocks across all 27
    # (backend x history x skill_mode) combinations. Every byte outside `changed` stays pinned.
    assert digest == "f9e23706a3df4c7e126f9b43d44d173265785a5405a9ca7c6a5abf6a23da6080"
