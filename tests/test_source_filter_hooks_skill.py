"""The use-source-filter-hooks Skill: published for every backend and aligned with live hook contracts."""

from pathlib import Path

from core.handlers.model_hub import source_filter
from core.managed_skills import (
    BUILTIN_SKILLS_ROOT_ENV,
    load_skill,
    publish_builtin_skills,
)
from core.system_prompt_injection import build_system_prompt_injection
from modules.agents.catalog import AGENT_BACKENDS
from modules.im import MessageContext


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "use-source-filter-hooks" / "SKILL.md"
EXAMPLES = ROOT / "examples" / "source-filter"


def test_source_filter_hooks_skill_is_published_and_listed_for_every_backend(tmp_path, monkeypatch):
    """Generic managed-skill tests use synthetic fixtures and would miss invalid frontmatter or omission."""
    catalog = publish_builtin_skills(source_root=ROOT / "skills", destination_root=tmp_path / "builtin-skills")
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(catalog))
    project = tmp_path / "project"
    project.mkdir()
    context = MessageContext(
        user_id="fixture-user",
        channel_id="fixture-channel",
        platform="avibe",
        platform_specific={"agent_session_id": "fixture-session"},
    )

    for backend in AGENT_BACKENDS:
        prompt = build_system_prompt_injection(backend=backend, context=context, skills_cwd=project)
        line = next(row for row in prompt.splitlines() if row.startswith("- use-source-filter-hooks: "))
        assert "Information cocoon" in line and "信息茧房" in line and "source filter" in line, backend

    loaded = load_skill("use-source-filter-hooks", project)
    assert loaded is not None and loaded.directory == catalog / "use-source-filter-hooks"
    assert loaded.body and "examples/source-filter/run_hook.py" in loaded.body


def test_source_filter_hooks_skill_matches_hook_names_and_example_artifacts():
    """The skill names every real hook file and references the real offline runner, schemas, and samples."""
    text = SKILL.read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 150

    for hook in source_filter.HOOK_NAMES:
        assert f"`{hook}.py`" in text, hook
        assert (EXAMPLES / "schemas" / f"{hook}.request.schema.json").is_file()
        assert (EXAMPLES / "schemas" / f"{hook}.response.schema.json").is_file()
        assert (EXAMPLES / "samples" / f"{hook}.request.json").is_file()

    assert (EXAMPLES / "run_hook.py").is_file()
    for hook, variant in (
        ("after_search", "failed"),
        ("after_fetch", "failed"),
        ("after_read", "image"),
        ("after_bash", "error"),
    ):
        assert f"--variant {variant}" in text or variant in text
        assert (EXAMPLES / "samples" / f"{hook}.request.{variant}.json").is_file()
