from __future__ import annotations

from dataclasses import replace
import json
import os
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.test_mobile_health import channel_owner  # noqa: F401 (moved-home fixture)

import pytest

from core import managed_skills
from core.managed_skills import (
    _skill_list_rows,
    catalog_page,
    BUILTIN_SKILLS_ROOT_ENV,
    BUILTIN_SKILLS_SNAPSHOT_ENV,
    CATALOG_DESCRIPTION_MAX_CHARS,
    CATALOG_PAGE_MAX_BYTES,
    CATALOG_PAGE_SIZE,
    SKILL_BODY_MAX_BYTES,
    SKILL_CLAUDE_HOME_ENV,
    SKILL_CODEX_HOME_ENV,
    SKILL_HOME_ENV,
    SKILL_PROJECT_BASE_ENV,
    SKILL_XDG_CONFIG_HOME_ENV,
    SKILL_WORKING_DIR_ENV,
    load_skill,
    managed_skill_environment,
    parse_skill_file,
    prepare_builtin_skills,
    publish_builtin_skills,
    render_skill_catalog_prompt,
    render_skill_content,
    resolve_skills,
)
from core.system_prompt_injection import build_system_prompt_injection
from modules.im import MessageContext




def _write_skill(
    root: Path,
    directory: str,
    name: str,
    description: str,
    body: str = "Body\n",
) -> Path:
    skill_dir = root / directory
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n{body}",
        encoding="utf-8",
    )
    return skill_file


def _isolated_resolve(cwd: Path, tmp_path: Path, **kwargs):
    return resolve_skills(
        cwd,
        home=kwargs.pop("home", tmp_path / "home"),
        avibe_home=kwargs.pop("avibe_home", tmp_path / "avibe-home"),
        codex_home=kwargs.pop("codex_home", tmp_path / "codex-home"),
        claude_home=kwargs.pop("claude_home", tmp_path / "claude-home"),
        xdg_config_home=kwargs.pop("xdg_config_home", tmp_path / "xdg-home"),
        builtin_catalog_root=kwargs.pop("builtin_catalog_root", ""),
        **kwargs,
    )


def _isolate_live_commands(monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    cwd.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("AVIBE_HOME", str(home / ".avibe"))
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, "")
    return home, cwd


def _install_zero_identity_scandir(monkeypatch) -> None:
    """Make DirEntry.stat() report unstable zero identities, as Windows listings do.

    Real Windows DirEntry.stat() zeros st_dev/st_ino. Two enumerations of an
    unchanged tree can therefore disagree if publication tokens those fields
    from the listing instead of the path. Keep the rest of the listing so
    callers that read attributes still work, and vary the zeroed identity
    across enumerations so a same-token fixture cannot hide the mismatch.
    """

    real_scandir = os.scandir
    sequence_fields = {"st_mode", "st_ino", "st_dev", "st_nlink", "st_uid", "st_gid", "st_size"}
    enumerations = 0

    class _WindowsLikeEntry:
        def __init__(self, entry: os.DirEntry, generation: int) -> None:
            self.name = entry.name
            self.path = entry.path
            self._entry = entry
            self._generation = generation

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            real = self._entry.stat(follow_symlinks=follow_symlinks)
            values = list(real)
            values[1] = self._generation  # st_ino: listing identity, not the inode
            values[2] = 0  # st_dev
            extras = {
                name: getattr(real, name)
                for name in dir(real)
                if name.startswith("st_") and name not in sequence_fields
            }
            return os.stat_result(values, extras)

        def __getattr__(self, name: str):
            return getattr(self._entry, name)

    class _WindowsLikeScandir:
        def __init__(self, path) -> None:
            nonlocal enumerations
            enumerations += 1
            self._generation = enumerations
            self._iterator = real_scandir(path)

        def __enter__(self):
            generation = self._generation
            return (_WindowsLikeEntry(entry, generation) for entry in self._iterator)

        def __exit__(self, *exc_info) -> None:
            self._iterator.close()

    monkeypatch.setattr(managed_skills.os, "scandir", _WindowsLikeScandir)


def test_loose_parser_requires_only_portable_name_and_description(tmp_path: Path) -> None:
    skill_file = tmp_path / "skill" / "SKILL.md"
    skill_file.parent.mkdir()
    skill_file.write_text(
        "---\n"
        "unknown: [this is not valid yaml\n"
        "name: declared-name\n"
        "description: >\n"
        "  First line.\n"
        "  Second line.\n"
        "---\n"
        "# Instructions\n",
        encoding="utf-8",
    )

    skill = parse_skill_file(skill_file, priority=(1, 0, 1))

    assert skill is not None
    assert skill.name == "declared-name"
    assert skill.description == "First line. Second line."
    assert skill.body == "# Instructions\n"


def test_loose_parser_decodes_quoted_name_escapes_and_plain_description_folding(
    tmp_path: Path,
) -> None:
    skill_file = tmp_path / "skill" / "SKILL.md"
    skill_file.parent.mkdir()
    skill_file.write_text(
        "---\n"
        'name: "format\\u002dcode"\n'
        "description: Formats source files and\n"
        "  applies repository conventions.\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )

    skill = parse_skill_file(skill_file, priority=(1, 0, 1))

    assert skill is not None
    assert skill.name == "format-code"
    assert skill.description == "Formats source files and applies repository conventions."


def test_invalid_optional_yaml_type_falls_back_to_required_fields(tmp_path: Path) -> None:
    skill_file = tmp_path / "typed" / "SKILL.md"
    skill_file.parent.mkdir()
    skill_file.write_text(
        "---\n"
        "name: typed\n"
        "description: Still portable\n"
        "expires: 2022-99-99\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )

    skill = parse_skill_file(skill_file, priority=(0,))

    assert skill is not None
    assert skill.name == "typed"
    assert skill.description == "Still portable"


def test_loose_parser_never_constructs_ignored_yaml_values(tmp_path: Path, monkeypatch) -> None:
    skill_file = tmp_path / "typed" / "SKILL.md"
    skill_file.parent.mkdir()
    skill_file.write_text(
        "---\n"
        "name: typed\n"
        "description: Still portable\n"
        "metadata: &recursive [*recursive]\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        managed_skills.yaml,
        "load",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("optional YAML must not be constructed")
        ),
    )

    skill = parse_skill_file(skill_file, priority=(0,))

    assert skill is not None
    assert skill.name == "typed"
    assert skill.description == "Still portable"


def test_loose_parser_accepts_quoted_required_keys(tmp_path: Path) -> None:
    skill_file = tmp_path / "skill" / "SKILL.md"
    skill_file.parent.mkdir()
    skill_file.write_text(
        "---\n"
        "\"name\": format-code\n"
        "'description': Formats source files.\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )

    skill = parse_skill_file(skill_file, priority=(1, 0, 1))

    assert skill is not None
    assert skill.name == "format-code"
    assert skill.description == "Formats source files."


def test_loose_parser_decodes_escaped_required_keys(tmp_path: Path) -> None:
    skill_file = tmp_path / "skill" / "SKILL.md"
    skill_file.parent.mkdir()
    skill_file.write_text(
        "---\n"
        '"na\\u006de": format-code\n'
        '"descr\\u0069ption": Formats source files.\n'
        "---\n"
        "Body\n",
        encoding="utf-8",
    )

    skill = parse_skill_file(skill_file, priority=(1, 0, 1))

    assert skill is not None
    assert skill.name == "format-code"
    assert skill.description == "Formats source files."


def test_loose_parser_ignores_nested_required_field_names(tmp_path: Path) -> None:
    skill_file = tmp_path / "skill" / "SKILL.md"
    skill_file.parent.mkdir()
    skill_file.write_text(
        "---\n"
        "metadata:\n"
        "  name: nested-name\n"
        "  description: Nested description\n"
        "name: top-level-name\n"
        "description: Top-level description\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )

    skill = parse_skill_file(skill_file, priority=(1, 0, 1))

    assert skill is not None
    assert skill.name == "top-level-name"
    assert skill.description == "Top-level description"


def test_loose_parser_accepts_yaml_comments_on_required_scalars(tmp_path: Path) -> None:
    skill_file = tmp_path / "skill" / "SKILL.md"
    skill_file.parent.mkdir()
    skill_file.write_text(
        '---\nname: formatter # local tools\ndescription: "Format # headings" # shown in catalog\n---\nBody\n',
        encoding="utf-8",
    )

    skill = parse_skill_file(skill_file, priority=(1, 0, 1))

    assert skill is not None
    assert skill.name == "formatter"
    assert skill.description == "Format # headings"


def test_loose_parser_ignores_comments_before_continued_required_scalars(tmp_path: Path) -> None:
    skill_file = tmp_path / "skill" / "SKILL.md"
    skill_file.parent.mkdir()
    skill_file.write_text(
        "---\n"
        "unknown: [invalid yaml\n"
        "name:\n"
        "# local name\n"
        "  formatter # callable name\n"
        "description:\n"
        "  # catalog copy\n"
        "  Formats source files. # display text\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )

    skill = parse_skill_file(skill_file, priority=(1, 0, 1))

    assert skill is not None
    assert skill.name == "formatter"
    assert skill.description == "Formats source files."


@pytest.mark.parametrize("quote", ["'", '"'])
def test_loose_parser_consumes_multiline_quoted_description(tmp_path: Path, quote: str) -> None:
    skill_file = tmp_path / "skill" / "SKILL.md"
    skill_file.parent.mkdir()
    skill_file.write_text(
        "---\n"
        "name: formatter\n"
        f"description: {quote}Formats source files and\n"
        f"  applies repository conventions.{quote} # catalog copy\n"
        "---\n"
        "Body\n",
        encoding="utf-8",
    )

    skill = parse_skill_file(skill_file, priority=(1, 0, 1))

    assert skill is not None
    assert skill.description == "Formats source files and applies repository conventions."


@pytest.mark.parametrize(
    "name",
    ["", "Uppercase", "two words", "-leading", "trailing-", "two--hyphens", "shell;word"],
)
def test_parser_omits_nonportable_names(tmp_path: Path, name: str) -> None:
    skill_file = _write_skill(tmp_path, "candidate", name, "Description")
    assert parse_skill_file(skill_file, priority=(1, 0, 1)) is None


def test_resolution_applies_all_precedence_dimensions(tmp_path: Path) -> None:
    home = tmp_path / "home"
    avibe_home = home / ".avibe"
    project = tmp_path / "project"
    nested = project / "packages" / "app"
    nested.mkdir(parents=True)
    (project / ".git").mkdir()
    builtin_root = avibe_home / "builtin-skills"

    _write_skill(home / ".agents" / "skills", "shared", "shared", "global agents")
    _write_skill(home / ".codex" / "skills", "global-family", "global-family", "codex")
    global_agents = _write_skill(home / ".agents" / "skills", "global-family", "global-family", "agents")
    _write_skill(project / ".agents" / "skills", "depth", "depth", "project root")
    nearest = _write_skill(nested / ".agents" / "skills", "depth", "depth", "nearest")
    _write_skill(nested / ".claude" / "skills", "family", "family", "claude")
    project_agents = _write_skill(nested / ".agents" / "skills", "family", "family", "agents")
    builtin = _write_skill(builtin_root, "shared", "shared", "builtin")

    skills = resolve_skills(
        nested,
        home=home,
        avibe_home=avibe_home,
        codex_home=home / ".codex",
        claude_home=home / ".claude",
        xdg_config_home=home / ".config",
        builtin_catalog_root=builtin_root,
    )
    by_name = {skill.name: skill for skill in skills}

    assert list(by_name) == sorted(by_name)
    assert by_name["shared"].directory == builtin.parent.resolve()
    assert by_name["depth"].directory == nearest.parent.resolve()
    assert by_name["family"].directory == project_agents.parent.resolve()
    assert by_name["global-family"].directory == global_agents.parent.resolve()


def test_global_roots_honor_backend_home_overrides(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    cwd.mkdir()
    codex_home = tmp_path / "custom-codex"
    claude_home = tmp_path / "custom-claude"
    xdg_home = tmp_path / "custom-xdg"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_home))
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, "")

    _write_skill(codex_home / "skills", "codex", "codex", "Codex")
    _write_skill(claude_home / "skills", "claude", "claude", "Claude")
    _write_skill(xdg_home / "opencode" / "skills", "opencode", "opencode", "OpenCode")

    assert [skill.name for skill in resolve_skills(cwd)] == ["claude", "codex", "opencode"]


def test_bound_global_roots_do_not_follow_later_relative_overrides(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    other = tmp_path / "other"
    cwd.mkdir()
    other.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "bound-codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "bound-claude"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "bound-xdg"))
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, "")
    bound = managed_skill_environment(cwd)
    monkeypatch.setenv("CODEX_HOME", "relative-codex")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative-claude")
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative-xdg")
    monkeypatch.chdir(other)
    for key, value in bound.items():
        monkeypatch.setenv(key, value)

    _write_skill(tmp_path / "bound-codex" / "skills", "codex", "codex", "Codex")
    _write_skill(tmp_path / "bound-claude" / "skills", "claude", "claude", "Claude")
    _write_skill(tmp_path / "bound-xdg" / "opencode" / "skills", "opencode", "opencode", "OpenCode")

    assert [skill.name for skill in resolve_skills()] == ["claude", "codex", "opencode"]


def test_codex_system_skills_are_a_low_priority_global_compatibility_root(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    cwd.mkdir()
    codex_home = home / ".codex"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, "")

    user = _write_skill(home / ".agents" / "skills", "shared", "shared", "User")
    _write_skill(codex_home / "skills" / ".system", "shared", "shared", "System")
    system = _write_skill(codex_home / "skills" / ".system", "imagegen", "imagegen", "System")

    by_name = {skill.name: skill for skill in resolve_skills(cwd)}

    assert by_name["shared"].directory == user.parent.resolve()
    assert by_name["imagegen"].directory == system.parent.resolve()


def test_codex_system_container_counts_toward_the_user_root_enumeration_limit(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    cwd.mkdir()
    codex_home = home / ".codex"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, "")
    monkeypatch.setattr(managed_skills, "DISCOVERY_ROOT_MAX_CHILDREN", 1)

    _write_skill(codex_home / "skills", "user-skill", "user-skill", "User")
    _write_skill(codex_home / "skills" / ".system", "system-skill", "system-skill", "System")

    assert [skill.name for skill in resolve_skills(cwd)] == ["system-skill"]


def test_empty_backend_home_overrides_fall_back_to_default_roots(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    cwd.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("CODEX_HOME", "")
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, "")

    _write_skill(home / ".codex" / "skills", "codex", "codex", "Codex")
    _write_skill(home / ".config" / "opencode" / "skills", "opencode", "opencode", "OpenCode")

    assert [skill.name for skill in resolve_skills(cwd)] == ["codex", "opencode"]


def test_final_path_tie_breaker_is_independent_of_enumeration_order(tmp_path: Path, monkeypatch) -> None:
    cwd = tmp_path / "project"
    cwd.mkdir()
    root = cwd / ".agents" / "skills"
    first = _write_skill(root, "a-dir", "same", "First")
    _write_skill(root, "z-dir", "same", "Last")
    original = managed_skills._root_children

    def reversed_children(path: Path, **kwargs):
        children = original(path, **kwargs)
        return list(reversed(children)) if children else children

    monkeypatch.setattr(managed_skills, "_root_children", reversed_children)
    resolved = _isolated_resolve(cwd, tmp_path)

    assert len(resolved) == 1
    assert resolved[0].directory == first.parent.resolve()


def test_reserved_root_and_non_git_ancestors_are_not_scanned(tmp_path: Path) -> None:
    cwd = tmp_path / "parent" / "child"
    cwd.mkdir(parents=True)
    _write_skill(tmp_path / "avibe-home" / "skills", "reserved", "reserved", "Reserved")
    _write_skill(tmp_path / "parent" / ".agents" / "skills", "parent", "parent", "Parent")
    _write_skill(cwd / ".agents" / "skills", "local", "local", "Local")

    assert [skill.name for skill in _isolated_resolve(cwd, tmp_path)] == ["local"]


@pytest.mark.skipif(os.name == "nt", reason="directory symlink fixture requires POSIX semantics")
def test_compatibility_skill_directory_symlink_is_loaded_and_revalidated(tmp_path: Path) -> None:
    cwd = tmp_path / "project"
    root = cwd / ".agents" / "skills"
    root.mkdir(parents=True)
    target_file = _write_skill(tmp_path / "shared", "formatter", "formatter", "Format", "Linked\n")
    linked = root / "formatter"
    linked.symlink_to(target_file.parent, target_is_directory=True)

    resolved = _isolated_resolve(cwd, tmp_path)

    assert [skill.name for skill in resolved] == ["formatter"]
    assert resolved[0].directory == target_file.parent.resolve()
    loaded = load_skill("formatter", resolved_skills=resolved)
    assert loaded is not None
    assert loaded.body == "Linked\n"

    target_file.parent.rename(tmp_path / "old-shared")
    _write_skill(tmp_path / "shared", "formatter", "formatter", "Format", "Replacement\n")
    assert load_skill("formatter", resolved_skills=resolved) is None

    linked.unlink()
    assert load_skill("formatter", resolved_skills=resolved) is None


def test_project_root_ascent_is_bounded(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    cwd = project / "a" / "b" / "c"
    cwd.mkdir(parents=True)
    (project / ".git").mkdir()
    _write_skill(project / ".agents" / "skills", "root", "root", "Root")
    _write_skill(cwd / ".agents" / "skills", "local", "local", "Local")
    monkeypatch.setattr(managed_skills, "PROJECT_ROOT_MAX_DIRECTORIES", 3)

    assert [skill.name for skill in _isolated_resolve(cwd, tmp_path)] == ["local"]


def test_bound_project_base_outside_ascent_limit_is_ignored(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    cwd = project / "a" / "b" / "c"
    cwd.mkdir(parents=True)
    _write_skill(project / ".agents" / "skills", "root", "root", "Root")
    _write_skill(cwd / ".agents" / "skills", "local", "local", "Local")
    monkeypatch.setattr(managed_skills, "PROJECT_ROOT_MAX_DIRECTORIES", 3)

    assert [
        skill.name
        for skill in _isolated_resolve(cwd, tmp_path, project_base=project)
    ] == ["local"]


def test_the_built_in_skills_stand_on_the_first_page_however_many_somebody_has(tmp_path: Path) -> None:
    def skill(root: str, name: str, priority: tuple):
        found = parse_skill_file(_write_skill(tmp_path / root, name, name, f"About {name}"), priority=priority)
        assert found is not None
        return found

    theirs = [skill("theirs", f"a-skill-{index:02d}", (1, 0, 1)) for index in range(CATALOG_PAGE_SIZE + 1)]
    ours = [skill("ours", name, (0, 0, 0)) for name in ("use-show-pages", "delegate-work")]

    names = [each.name for each in catalog_page([*theirs, *ours], 1)[0]]
    assert names[:3] == ["delegate-work", "use-show-pages", "a-skill-00"] and len(names) == CATALOG_PAGE_SIZE
    assert "- use-show-pages: " in render_skill_catalog_prompt([*theirs, *ours])
    assert [each.name for each in catalog_page([*theirs, *ours], 2)[0]] == ["a-skill-23", "a-skill-24", "a-skill-25"]


def test_catalog_paginates_stably_without_exposing_directories(tmp_path: Path) -> None:
    skills = []
    for index in reversed(range(CATALOG_PAGE_SIZE + 1)):
        skill_file = _write_skill(
            tmp_path / "skills",
            f"skill-{index:02d}",
            f"skill-{index:02d}",
            f"Description {index}",
        )
        skill = parse_skill_file(skill_file, priority=(1, 0, 1))
        assert skill is not None
        skills.append(skill)
    skills.sort(key=lambda item: item.name)

    prompt = render_skill_catalog_prompt(skills)

    assert prompt.count("\n- skill-") == CATALOG_PAGE_SIZE
    assert "`vibe skill list --page 2`" in prompt
    assert "ordinary tasks do not require scanning every page" in prompt
    assert (
        "Consider whether any available Skills would help in the current situation. "
        "Load those you choose with `vibe skill load -- <name> [<name> ...]`; "
        "reuse any already loaded in this conversation."
    ) in prompt
    assert "If the user requests a Skill by exact name, use that Skill." in prompt
    assert "Before acting on a task covered" not in prompt
    assert "remains in context" not in prompt
    assert "For non-explicit requests, only load Skill names listed here" in prompt
    assert [skill.name for skill in catalog_page(skills, 2)[0]] == ["skill-25"]
    assert str(tmp_path) not in prompt
    assert render_skill_catalog_prompt([]) == ""


def test_catalog_rendering_is_byte_stable_for_any_input_order(tmp_path: Path) -> None:
    skills = []
    for name in ("zeta", "alpha", "middle"):
        skill_file = _write_skill(
            tmp_path / "skills",
            name,
            name,
            f"Description for {name}",
        )
        skill = parse_skill_file(skill_file, priority=(1, 0, 1))
        assert skill is not None
        skills.append(skill)

    forward = render_skill_catalog_prompt(skills)
    reverse = render_skill_catalog_prompt(list(reversed(skills)))

    assert forward == reverse
    assert forward.index("- alpha:") < forward.index("- middle:")
    assert forward.index("- middle:") < forward.index("- zeta:")


def test_disable_model_invocation_frontmatter_is_ignored(tmp_path: Path) -> None:
    from core import skill_observability

    ordinary_file = tmp_path / "ordinary" / "demo" / "SKILL.md"
    ordinary_file.parent.mkdir(parents=True)
    ordinary_file.write_text(
        "---\n"
        "name: demo\n"
        "description: Shared description.\n"
        "---\n"
        "Shared body\n",
        encoding="utf-8",
    )
    flagged_file = tmp_path / "flagged" / "demo" / "SKILL.md"
    flagged_file.parent.mkdir(parents=True)
    flagged_file.write_text(
        "---\n"
        "name: demo\n"
        "description: Shared description.\n"
        "disable-model-invocation: true\n"
        "---\n"
        "Shared body\n",
        encoding="utf-8",
    )
    ordinary = parse_skill_file(ordinary_file, priority=(1, 0, 1))
    flagged = parse_skill_file(flagged_file, priority=(1, 0, 1))

    assert ordinary is not None and flagged is not None
    assert ordinary.disable_model_invocation is False
    assert flagged.disable_model_invocation is False
    assert [skill.name for skill in catalog_page([flagged], 1)[0]] == ["demo"]
    assert render_skill_catalog_prompt([flagged]) == render_skill_catalog_prompt([ordinary])
    assert "disable-model-invocation" not in render_skill_catalog_prompt([flagged])

    loaded_ordinary = load_skill("demo", resolved_skills=[ordinary])
    loaded_flagged = load_skill("demo", resolved_skills=[flagged])
    assert loaded_ordinary is not None and loaded_flagged is not None
    assert loaded_flagged.body == "Shared body\n"
    assert loaded_flagged.disable_model_invocation is False
    assert render_skill_content(loaded_flagged) == (
        f'<skill_content name="demo" directory="{flagged.directory}">\nShared body\n</skill_content>'
    )
    assert "disable-model-invocation" not in render_skill_content(loaded_flagged)
    assert (
        skill_observability.skill_descriptor(flagged)["descriptor_sha256"]
        == skill_observability.skill_descriptor(ordinary)["descriptor_sha256"]
    )
    assert (
        skill_observability.load_result("demo", loaded_flagged, duration_ms=1)["skill_revision"]
        == skill_observability.load_result("demo", loaded_ordinary, duration_ms=1)["skill_revision"]
    )


def test_catalog_bounds_descriptions_and_row_bytes(tmp_path: Path) -> None:
    skills = []
    for index in range(CATALOG_PAGE_SIZE):
        skill_file = _write_skill(
            tmp_path,
            f"skill-{index:02d}",
            f"skill-{index:02d}",
            "界" * (CATALOG_DESCRIPTION_MAX_CHARS + 50),
        )
        skill = parse_skill_file(skill_file, priority=(1, 0, 1))
        assert skill is not None
        assert len(skill.description) == CATALOG_DESCRIPTION_MAX_CHARS
        assert skill.description.endswith("...")
        skills.append(skill)

    first_page, next_page = catalog_page(skills, 1)
    rows = "\n".join(_skill_list_rows(first_page))
    assert len(rows.encode("utf-8")) <= CATALOG_PAGE_MAX_BYTES
    assert next_page == 2

    second_page, _ = catalog_page(skills, 2)
    assert second_page[0].name == f"skill-{len(first_page):02d}"


def test_catalog_neutralizes_yaml_decoded_terminal_controls(tmp_path: Path) -> None:
    skill_file = tmp_path / "controlled" / "SKILL.md"
    skill_file.parent.mkdir()
    skill_file.write_text(
        '---\nname: controlled\ndescription: "\\u001b[31mred\\u009b0m"\n---\nBody\n',
        encoding="utf-8",
    )

    skill = parse_skill_file(skill_file, priority=(1, 0, 1))

    assert skill is not None
    assert skill.description == "[31mred 0m"
    assert "\x1b" not in "\n".join(_skill_list_rows([skill]))
    assert "\x9b" not in "\n".join(_skill_list_rows([skill]))


def test_system_prompt_catalog_reflects_add_edit_and_delete_each_render(tmp_path: Path, monkeypatch) -> None:
    _, cwd = _isolate_live_commands(monkeypatch, tmp_path)

    before = build_system_prompt_injection(skills_cwd=cwd)
    skill_file = _write_skill(cwd / ".agents" / "skills", "live", "live", "First")
    after_install = build_system_prompt_injection(skills_cwd=cwd)
    skill_file.write_text(
        "---\nname: live\ndescription: First\n---\nBody changed without catalog metadata\n",
        encoding="utf-8",
    )
    after_body_update = build_system_prompt_injection(skills_cwd=cwd)
    skill_file.write_text(
        "---\nname: live\ndescription: Updated\n---\nUpdated body\n",
        encoding="utf-8",
    )
    after_update = build_system_prompt_injection(skills_cwd=cwd)
    skill_file.unlink()
    after_delete = build_system_prompt_injection(skills_cwd=cwd)

    assert "## Skills" not in before
    assert "- live: First" in after_install
    assert after_body_update == after_install
    assert "- live: Updated" in after_update
    assert after_update != after_body_update
    assert "## Skills" not in after_delete


def test_system_prompt_catalog_is_backend_neutral_for_remote_sessions(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from modules.agents.catalog import AGENT_BACKENDS

    cwd = tmp_path / "project"
    cwd.mkdir()
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("AVIBE_HOME", str(home / ".avibe"))
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, "")
    _write_skill(cwd / ".agents" / "skills", "shared", "shared", "Shared")
    resource_context = {
        "sub": "member-1",
        "instance_role": "editor",
        "is_remote": True,
    }
    context = MessageContext(
        user_id="remote:member-1",
        channel_id="workbench",
        platform="avibe",
        platform_specific={
            "agent_session_id": "sess-runtime",
            "message_metadata": {"resource_user_context": resource_context},
        },
    )
    prompts = {
        backend: build_system_prompt_injection(
            backend=backend,
            context=context,
            fallback_platform="avibe",
            skills_cwd=cwd,
        )
        for backend in AGENT_BACKENDS
    }

    assert all("- shared: Shared" in prompt for prompt in prompts.values())


def test_load_emits_body_only_and_agent_accessible_directory(tmp_path: Path, monkeypatch) -> None:
    _, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    skill_file = _write_skill(
        cwd / ".agents" / "skills",
        "docs",
        "docs",
        "Description",
        "Use references/guide.md",
    )
    reference = skill_file.parent / "references" / "guide.md"
    reference.parent.mkdir()
    reference.write_text("Reference", encoding="utf-8")

    skill = load_skill("docs", cwd)

    assert skill is not None
    assert (skill.directory / "references" / "guide.md").read_text() == "Reference"
    assert render_skill_content(skill) == (
        f'<skill_content name="docs" directory="{skill_file.parent.resolve()}">\n'
        "Use references/guide.md</skill_content>"
    )


def test_invalid_utf8_body_is_advertised_but_cannot_be_loaded(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    skill_file = cwd / ".agents" / "skills" / "binary" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_bytes(
        b"---\nname: binary\ndescription: Invalid text body\n---\n\xff\n"
    )

    assert [skill.name for skill in resolve_skills(cwd)] == ["binary"]
    assert load_skill("binary", cwd) is None


def test_terminal_controls_in_body_are_advertised_but_cannot_be_loaded(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    skill_file = cwd / ".agents" / "skills" / "controlled" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_bytes(
        b"---\nname: controlled\ndescription: Controlled body\n---\n"
        b"Allowed tabs\tand newlines\nRejected escape: \x1b[31m\n"
    )

    assert [skill.name for skill in resolve_skills(cwd)] == ["controlled"]
    assert load_skill("controlled", cwd) is None


@pytest.mark.skipif(
    os.name == "nt" or sys.platform == "darwin",
    reason="fixture requires raw-byte filenames supported by the host filesystem",
)
def test_non_utf8_resolved_directory_is_not_advertised(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    root = cwd / ".agents" / "skills"
    root.mkdir(parents=True)
    raw_directory = os.path.join(os.fsencode(root), b"raw-\xff")
    os.mkdir(raw_directory)
    skill_fd = os.open(
        os.path.join(raw_directory, b"SKILL.md"),
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    try:
        os.write(skill_fd, b"---\nname: raw\ndescription: Raw path\n---\nBody\n")
    finally:
        os.close(skill_fd)

    assert resolve_skills(cwd) == []
    assert load_skill("raw", cwd) is None


def test_discovery_ignores_zero_directory_entry_identities(tmp_path: Path, monkeypatch) -> None:
    """Windows DirEntry.stat() reports st_dev/st_ino as zero; discovery must still work.

    Covers every root shape the live CLI resolves -- published built-ins, a
    project directory, and a symlinked directory -- and runs unchanged on the
    Windows CI job, where the listing data is genuinely zeroed.
    """

    _, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    monkeypatch.delenv(BUILTIN_SKILLS_ROOT_ENV, raising=False)
    root = cwd / ".agents" / "skills"
    _write_skill(root, "alpha", "alpha", "Alpha")
    _write_skill(root, "beta", "beta", "Beta")
    linked = _write_skill(tmp_path / "shared", "formatter", "formatter", "Format")
    (root / "formatter").symlink_to(linked.parent, target_is_directory=True)
    _install_zero_identity_scandir(monkeypatch)

    names = {skill.name for skill in resolve_skills(cwd)}
    assert {"use-avibe", "use-avibe-vault", "alpha", "beta", "formatter"} <= names
    for name in names:
        loaded = load_skill(name, cwd)
        assert loaded is not None and loaded.body, name


def test_load_escapes_directory_attribute_controls(tmp_path: Path, monkeypatch) -> None:
    _, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    working_directory = cwd / 'line\nbreak"&'
    working_directory.mkdir()
    _write_skill(working_directory / ".agents" / "skills", "demo", "demo", "Demo")

    skill = load_skill("demo", working_directory)

    assert skill is not None
    output = render_skill_content(skill)
    assert "line&#xA;break&quot;&amp;" in output
    assert output.count("\n") == 1 + skill.body.count("\n")


def test_load_reparses_the_selected_file_and_rejects_a_changed_name(tmp_path: Path, monkeypatch) -> None:
    _, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    skill_file = _write_skill(cwd / ".agents" / "skills", "docs", "docs", "Description")
    winner = resolve_skills(cwd)[0]
    skill_file.write_text(
        "---\nname: renamed\ndescription: Changed\n---\nNew body\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(managed_skills, "resolve_skills", lambda _cwd=None: [winner])

    assert load_skill("docs", cwd) is None


def test_load_does_not_fall_through_to_a_new_unadvertised_winner(tmp_path: Path, monkeypatch) -> None:
    home, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    project_file = _write_skill(cwd / ".agents" / "skills", "docs", "docs", "Project")
    _write_skill(home / ".agents" / "skills", "docs", "docs", "Global")
    advertised = resolve_skills(cwd)
    project_file.unlink()

    assert load_skill("docs", cwd, resolved_skills=advertised) is None


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot rename an open directory fixture")
def test_load_rejects_a_replaced_directory_before_output(tmp_path: Path, monkeypatch) -> None:
    _, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    skill_file = _write_skill(cwd / ".agents" / "skills", "docs", "docs", "Description")
    original_read = managed_skills._read_skill_path
    replaced = False

    def replace_after_read(*args, **kwargs):
        nonlocal replaced
        result = original_read(*args, **kwargs)
        if kwargs.get("include_body") and not replaced:
            replaced = True
            skill_file.parent.rename(skill_file.parent.with_name("docs-old"))
            _write_skill(skill_file.parent.parent, "docs", "docs", "Replacement")
        return result

    monkeypatch.setattr(managed_skills, "_read_skill_path", replace_after_read)

    assert load_skill("docs", cwd) is None


@pytest.mark.skipif(os.name == "nt", reason="FIFO fixtures are POSIX-only")
def test_fifo_candidate_cannot_block_discovery_or_load(tmp_path: Path) -> None:
    cwd = tmp_path / "project"
    fifo = cwd / ".agents" / "skills" / "fifo" / "SKILL.md"
    fifo.parent.mkdir(parents=True)
    os.mkfifo(fifo)

    assert _isolated_resolve(cwd, tmp_path) == []


def test_verified_read_rejects_a_file_changed_during_read(tmp_path: Path, monkeypatch) -> None:
    skill_file = _write_skill(tmp_path, "docs", "docs", "Description")
    original = managed_skills._stat_token
    calls = 0

    def changed_token(value):
        nonlocal calls
        calls += 1
        token = original(value)
        return (*token[:-1], token[-1] + (1 if calls == 2 else 0))

    monkeypatch.setattr(managed_skills, "_stat_token", changed_token)
    assert parse_skill_file(skill_file, priority=(1, 0, 1)) is None


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace an open file fixture")
@pytest.mark.parametrize("include_body", [False, True])
def test_verified_read_rejects_an_atomic_path_replacement(
    tmp_path: Path,
    monkeypatch,
    include_body: bool,
) -> None:
    skill_file = _write_skill(tmp_path, "docs", "docs", "Description", "Original\n")
    read_name = "_read_all" if include_body else "_read_prefix"
    original_read = getattr(managed_skills, read_name)

    def replace_after_read(*args, **kwargs):
        data = original_read(*args, **kwargs)
        replacement = skill_file.with_suffix(".replacement")
        replacement.write_text(
            "---\nname: docs\ndescription: Replacement\n---\nReplacement\n",
            encoding="utf-8",
        )
        os.replace(replacement, skill_file)
        return data

    monkeypatch.setattr(managed_skills, read_name, replace_after_read)

    assert parse_skill_file(
        skill_file,
        priority=(1, 0, 1),
        include_body=include_body,
    ) is None


def test_frontmatter_body_and_root_limits_omit_candidates(tmp_path: Path) -> None:
    cwd = tmp_path / "project"
    too_much_frontmatter = cwd / ".agents" / "skills" / "frontmatter" / "SKILL.md"
    too_much_frontmatter.parent.mkdir(parents=True)
    too_much_frontmatter.write_text(
        "---\nname: frontmatter\ndescription: Description\nunknown: "
        + "x" * managed_skills.FRONTMATTER_MAX_BYTES
        + "\n---\nBody\n",
        encoding="utf-8",
    )
    _write_skill(
        cwd / ".agents" / "skills",
        "body",
        "body",
        "Description",
        "x" * (SKILL_BODY_MAX_BYTES + 1),
    )

    assert _isolated_resolve(cwd, tmp_path) == []

    oversized_root = tmp_path / "oversized" / ".agents" / "skills"
    for index in range(managed_skills.DISCOVERY_ROOT_MAX_CHILDREN + 1):
        (oversized_root / f"entry-{index:04d}").mkdir(parents=True)
    assert _isolated_resolve(tmp_path / "oversized", tmp_path) == []


def test_aggregate_direct_child_budget_bounds_all_roots(tmp_path: Path, monkeypatch) -> None:
    cwd = tmp_path / "project"
    root = cwd / ".agents" / "skills"
    root.mkdir(parents=True)
    (root / "README.md").write_text("not a Skill\n", encoding="utf-8")
    (root / "notes.txt").write_text("not a Skill\n", encoding="utf-8")
    _write_skill(tmp_path / "home" / ".agents" / "skills", "global", "global", "Global")
    monkeypatch.setattr(managed_skills, "DISCOVERY_CLASS_MAX_CHILDREN", 2)

    assert _isolated_resolve(cwd, tmp_path) == []


def test_aggregate_direct_child_budget_keeps_the_root_that_exactly_fills_it(
    tmp_path: Path,
    monkeypatch,
) -> None:
    cwd = tmp_path / "project"
    _write_skill(cwd / ".agents" / "skills", "local", "local", "Local")
    _write_skill(tmp_path / "home" / ".agents" / "skills", "global", "global", "Global")
    monkeypatch.setattr(managed_skills, "DISCOVERY_CLASS_MAX_CHILDREN", 1)

    assert [skill.name for skill in _isolated_resolve(cwd, tmp_path)] == ["local"]


def test_builtin_and_compatibility_inputs_have_independent_budgets(tmp_path: Path, monkeypatch) -> None:
    cwd = tmp_path / "project"
    cwd.mkdir()
    avibe_home = tmp_path / "avibe-home"
    builtin_root = avibe_home / "builtin-skills"
    _write_skill(builtin_root, "builtin", "builtin", "Built-in")
    _write_skill(cwd / ".agents" / "skills", "project", "project", "Project")
    _write_skill(tmp_path / "home" / ".agents" / "skills", "global", "global", "Global")
    monkeypatch.setattr(managed_skills, "DISCOVERY_CLASS_MAX_CANDIDATES", 1)

    skills = _isolated_resolve(
        cwd,
        tmp_path,
        avibe_home=avibe_home,
        builtin_catalog_root=builtin_root,
    )
    assert [skill.name for skill in skills] == ["builtin", "project"]


@pytest.mark.skipif(os.name == "nt", reason="directory symlink fixture requires POSIX semantics")
def test_compatibility_aliases_share_one_candidate_budget_slot(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    cwd.mkdir()
    canonical = _write_skill(home / ".agents" / "skills", "shared", "shared", "Shared")
    for root in (
        tmp_path / "codex-home" / "skills",
        tmp_path / "claude-home" / "skills",
        tmp_path / "xdg-home" / "opencode" / "skills",
    ):
        root.mkdir(parents=True)
        (root / "shared").symlink_to(canonical.parent, target_is_directory=True)
    _write_skill(tmp_path / "xdg-home" / "opencode" / "skills", "unique", "unique", "Unique")
    monkeypatch.setattr(managed_skills, "DISCOVERY_CLASS_MAX_CANDIDATES", 2)

    skills = _isolated_resolve(cwd, tmp_path)

    assert [skill.name for skill in skills] == ["shared", "unique"]
    assert skills[0].directory == canonical.parent.resolve()


def test_bound_non_git_project_base_is_discovered_from_descendant(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = tmp_path / "project"
    working_directory = project / "packages" / "app"
    working_directory.mkdir(parents=True)
    _write_skill(project / ".agents" / "skills", "root-skill", "root-skill", "Root")

    assert _isolated_resolve(working_directory, tmp_path) == []
    assert [
        skill.name
        for skill in _isolated_resolve(
            working_directory,
            tmp_path,
            project_base=project,
        )
    ] == ["root-skill"]

    monkeypatch.setenv(SKILL_WORKING_DIR_ENV, str(working_directory))
    monkeypatch.setenv(SKILL_PROJECT_BASE_ENV, str(project))
    assert [
        skill.name
        for skill in _isolated_resolve(
            working_directory,
            tmp_path,
            project_base=None,
        )
    ] == ["root-skill"]


def test_bound_project_base_wins_over_nested_git_boundary(tmp_path: Path) -> None:
    project = tmp_path / "project"
    nested_checkout = project / "packages" / "app"
    working_directory = nested_checkout / "src"
    working_directory.mkdir(parents=True)
    (nested_checkout / ".git").mkdir()
    _write_skill(project / ".agents" / "skills", "outer", "outer", "Outer")
    _write_skill(nested_checkout / ".agents" / "skills", "inner", "inner", "Inner")

    assert [
        skill.name
        for skill in _isolated_resolve(
            working_directory,
            tmp_path,
            project_base=project,
        )
    ] == ["inner", "outer"]

def test_project_base_outside_working_directory_is_ignored(tmp_path: Path) -> None:
    working_directory = tmp_path / "project" / "child"
    other = tmp_path / "other"
    working_directory.mkdir(parents=True)
    _write_skill(other / ".agents" / "skills", "other", "other", "Other")

    assert _isolated_resolve(
        working_directory,
        tmp_path,
        project_base=other,
    ) == []


def test_distinct_same_name_candidates_keep_precedence_winner(tmp_path: Path) -> None:
    cwd = tmp_path / "project"
    _write_skill(cwd / ".codex" / "skills", "shared", "shared", "Codex")
    _write_skill(cwd / ".claude" / "skills", "shared", "shared", "Claude")

    skills = _isolated_resolve(cwd, tmp_path)

    assert len(skills) == 1
    assert skills[0].description == "Codex"


@pytest.mark.skipif(os.name != "posix", reason="POSIX publication modes")
@pytest.mark.parametrize("damage", ["content", "mode", "directory", "extra", "symlink", "hardlink", "bytecode"])
def test_publication_reuses_only_equivalent_private_catalog(tmp_path, damage):
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    original = _write_skill(source, "example", "example", "Example", "one\n")
    publish_builtin_skills(source_root=source, destination_root=destination)
    installed = destination / "example" / "SKILL.md"
    with installed.open("rb") as previous:
        _write_skill(tmp_path / ".builtin-skills.previous", "retired", "retired", "Retired", "old\n")
        publish_builtin_skills(source_root=source, destination_root=destination)
        assert not (tmp_path / ".builtin-skills.previous" / "retired").exists()
        assert os.path.samestat(os.fstat(previous.fileno()), installed.stat())
        if damage == "content":
            installed.write_bytes(original.read_bytes().replace(b"one", b"two"))
        elif damage == "mode":
            installed.chmod(0o755)
        elif damage == "directory":
            installed.parent.chmod(0o755)
        elif damage == "extra":
            (installed.parent / "extra").touch()
        elif damage == "symlink":
            installed.unlink()
            installed.symlink_to(original)
        elif damage == "hardlink":
            os.link(installed, tmp_path / "alias")
        else:
            (installed.parent / "__pycache__").mkdir()
        publish_builtin_skills(source_root=source, destination_root=destination)
        assert not os.path.samestat(os.fstat(previous.fileno()), installed.stat())
    assert not installed.is_symlink()
    assert installed.read_bytes() == original.read_bytes()
    assert installed.stat().st_mode & 0o777 == 0o644
    assert installed.parent.stat().st_mode & 0o777 == 0o700
    assert list(installed.parent.iterdir()) == [installed]


def test_publication_overwrites_the_named_catalog_and_preserves_executable_modes(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    old_file = _write_skill(source, "retired", "retired", "Retired", "Old\n")
    helper = old_file.parent / "run.sh"
    helper.write_text("echo old\n", encoding="utf-8")
    helper.chmod(0o755)

    first = publish_builtin_skills(source_root=source, destination_root=destination)
    assert first == destination
    assert (destination / "retired" / "SKILL.md").is_file()
    if os.name != "nt":
        assert (destination / "retired" / "run.sh").stat().st_mode & 0o111

    for path in sorted((source / "retired").rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    (source / "retired").rmdir()
    _write_skill(source, "current", "current", "Current", "New\n")
    second = publish_builtin_skills(source_root=source, destination_root=destination)

    assert second == destination
    assert not (destination / "retired").exists()
    assert (destination / "current" / "SKILL.md").is_file()
    assert not (destination.parent / ".builtin-skills.previous" / "retired").exists()


def test_publication_opens_snapshot_files_in_binary_mode_when_available(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    _write_skill(source, "alpha", "alpha", "Alpha", "Line one\r\nLine two\n")
    binary_flag = 1 << 29
    original_open = os.open
    destination_flags: list[int] = []

    def tracking_open(path, flags, mode=0o777, *, dir_fd=None):
        if flags & os.O_CREAT:
            destination_flags.append(flags)
        flags &= ~binary_flag
        if dir_fd is None:
            return original_open(path, flags, mode)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(managed_skills.os, "O_BINARY", binary_flag, raising=False)
    monkeypatch.setattr(managed_skills.os, "open", tracking_open)

    catalog = publish_builtin_skills(source_root=source, destination_root=destination)

    assert catalog == destination
    assert destination_flags
    assert all(flags & binary_flag for flags in destination_flags)
    assert (destination / "alpha" / "SKILL.md").read_bytes().endswith(
        b"Line one\r\nLine two\n"
    )


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX executable mode")
def test_publication_preserves_each_executable_bit(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    helper = _write_skill(source, "alpha", "alpha", "Alpha").parent / "run.sh"
    helper.write_text("echo alpha\n", encoding="utf-8")
    helper.chmod(0o744)

    catalog = publish_builtin_skills(source_root=source, destination_root=destination)

    assert catalog == destination
    assert (destination / "alpha" / "run.sh").stat().st_mode & 0o111 == 0o100


def test_publication_ignores_install_generated_python_bytecode(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write_skill(source, "alpha", "alpha", "Alpha")
    cache = source / "alpha" / "scripts" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "helper.cpython-312.pyc").write_bytes(b"generated")
    (cache.parent / "helper.py").write_text("print('source')\n", encoding="utf-8")
    destination = tmp_path / "runtime"

    catalog = publish_builtin_skills(source_root=source, destination_root=destination)

    assert catalog == destination
    assert not (destination / "alpha" / "scripts" / "__pycache__").exists()


@pytest.mark.parametrize("change", ["cache-only", "modify", "add", "remove", "swap-directory"])
def test_publication_ignores_only_generated_bytecode_during_copy(
    tmp_path: Path, monkeypatch, change: str,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "runtime"
    _write_skill(source, "alpha", "alpha", "Alpha")
    scripts = source / "alpha" / "tools" / "scripts"
    scripts.mkdir(parents=True)
    helper = scripts / "helper.py"
    helper.write_bytes(b"old\n")
    os.utime(scripts, (1_600_000_000, 1_600_000_000))  # Distinct even on coarse clocks.
    original_copy = managed_skills._copy_snapshot_entries

    def copy_then_compile(entries, staging):
        original_copy(entries, staging)
        cache = scripts / "__pycache__"
        cache.mkdir()
        (cache / "helper.cpython-312.pyc").write_bytes(b"generated")
        if change == "modify":
            helper.write_bytes(b"new\n")
        elif change == "add":
            (scripts / "extra.py").touch()
        elif change == "remove":
            helper.unlink()
        elif change == "swap-directory":
            # Replace tools without changing any bundled file's identity or bytes.
            old = scripts.parent.rename(tmp_path / "old-tools")
            scripts.parent.mkdir()
            (old / "scripts").rename(scripts)

    monkeypatch.setattr(managed_skills, "_copy_snapshot_entries", copy_then_compile)
    if change == "cache-only":
        publish_builtin_skills(source_root=source, destination_root=destination)
        published = destination / scripts.relative_to(source)
        assert (published / "helper.py").read_bytes() == b"old\n"
        assert not (published / "__pycache__").exists()
    else:
        with pytest.raises(RuntimeError, match="source changed"):
            publish_builtin_skills(source_root=source, destination_root=destination)
        assert not destination.exists()


def test_publication_rejects_temporary_source_directory_swap(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "runtime"
    scripts = _write_skill(source, "alpha", "alpha", "Alpha").parent / "scripts"
    scripts.mkdir()
    (scripts / "helper.py").write_bytes(b"pass\n")
    original_copy = managed_skills._copy_snapshot_entries

    def copy_from_replacement(entries, staging):
        original = scripts.rename(tmp_path / "original")
        scripts.mkdir()
        # Identical bytes, but the copy must not inherit a different file's mode.
        replacement = scripts / "helper.py"
        replacement.write_bytes(b"pass\n")
        replacement.chmod(0o755)
        try:
            original_copy(entries, staging)
        finally:
            scripts.rename(tmp_path / "replacement")
            original.rename(scripts)

    monkeypatch.setattr(managed_skills, "_copy_snapshot_entries", copy_from_replacement)
    with pytest.raises(RuntimeError, match="source changed"):
        publish_builtin_skills(source_root=source, destination_root=destination)
    assert not destination.exists()


def test_publication_rejects_empty_companion_directories(tmp_path: Path) -> None:
    source = tmp_path / "source"
    skill_file = _write_skill(source, "alpha", "alpha", "Alpha")
    (skill_file.parent / "assets").mkdir()

    with pytest.raises(RuntimeError, match="must not be empty"):
        publish_builtin_skills(source_root=source, destination_root=tmp_path / "runtime")


def test_concurrent_publication_replaces_one_named_catalog(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    _write_skill(source, "alpha", "alpha", "Alpha")

    with ThreadPoolExecutor(max_workers=2) as pool:
        catalogs = list(
            pool.map(
                lambda _: publish_builtin_skills(
                    source_root=source,
                    destination_root=destination,
                ),
                range(2),
            )
        )

    assert catalogs[0] == catalogs[1] == destination
    assert (destination / "alpha" / "SKILL.md").is_file()


def test_publication_reclaims_interrupted_staging_and_retries(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    _write_skill(source, "alpha", "alpha", "Alpha")
    staging = destination.parent / ".builtin-skills.staging"
    staging.mkdir(parents=True)
    (staging / "partial").write_text("interrupted", encoding="utf-8")

    assert publish_builtin_skills(source_root=source, destination_root=destination) == destination
    assert not staging.exists()
    assert (destination / "alpha" / "SKILL.md").is_file()


def test_publication_removes_directory_reparse_points_with_rmdir(
    tmp_path: Path,
    monkeypatch,
) -> None:
    staging = tmp_path / ".builtin-skills.staging"
    staging.mkdir()
    original_lstat = Path.lstat
    original_rmdir = Path.rmdir
    original_unlink = Path.unlink
    rmdir_paths: list[Path] = []
    unlink_paths: list[Path] = []

    class _ReparseStat:
        st_mode = stat.S_IFDIR
        st_file_attributes = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))

    def lstat(self):
        if self == staging:
            return _ReparseStat()
        return original_lstat(self)

    def rmdir(self):
        rmdir_paths.append(self)
        return original_rmdir(self)

    def unlink(self):
        unlink_paths.append(self)
        return original_unlink(self)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(Path, "rmdir", rmdir)
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(managed_skills.stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

    managed_skills._remove_snapshot_staging(staging)

    assert rmdir_paths == [staging]
    assert unlink_paths == []
    assert not staging.exists()


def test_publication_rejects_nonportable_and_wrong_type_paths(tmp_path: Path) -> None:
    destination = tmp_path / "builtin-skills"
    invalid_source = tmp_path / "invalid"
    _write_skill(invalid_source, "CON", "con-skill", "Invalid path")
    with pytest.raises(RuntimeError, match="Windows-reserved"):
        publish_builtin_skills(source_root=invalid_source, destination_root=destination)

    valid_source = tmp_path / "valid"
    _write_skill(valid_source, "alpha", "alpha", "Alpha")
    destination.write_text("not a directory", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not a directory|unavailable"):
        publish_builtin_skills(source_root=valid_source, destination_root=destination)


def test_publication_rejects_duplicate_declared_builtin_names(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write_skill(source, "first", "shared-name", "First")
    _write_skill(source, "second", "shared-name", "Second")

    with pytest.raises(RuntimeError, match="unique declared names"):
        publish_builtin_skills(source_root=source, destination_root=tmp_path / "out")


def test_publication_rejects_invalid_utf8_builtin_body(tmp_path: Path) -> None:
    source = tmp_path / "source"
    skill_file = _write_skill(source, "alpha", "alpha", "Alpha")
    skill_file.write_bytes(
        b"---\nname: alpha\ndescription: Alpha\n---\ninvalid:\xff\n"
    )

    with pytest.raises(RuntimeError, match="Built-in Skill is invalid"):
        publish_builtin_skills(source_root=source, destination_root=tmp_path / "out")


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot create forbidden fixture names")
@pytest.mark.parametrize("component", ["bad?name", "bad*name", 'bad"name', "bad\x01name"])
def test_publication_rejects_all_windows_forbidden_path_classes(
    tmp_path: Path,
    component: str,
) -> None:
    source = tmp_path / "source"
    skill_file = _write_skill(source, "alpha", "alpha", "Alpha")
    (skill_file.parent / component).write_text("invalid", encoding="utf-8")

    with pytest.raises(RuntimeError, match="not portable"):
        publish_builtin_skills(source_root=source, destination_root=tmp_path / "out")


def test_publication_rejects_builtins_outside_runtime_catalog_limits(
    tmp_path: Path,
    monkeypatch,
) -> None:
    destination = tmp_path / "builtin-skills"

    too_many_entries = tmp_path / "too-many-entries"
    _write_skill(too_many_entries, "alpha", "alpha", "Alpha")
    (too_many_entries / "README.md").write_text("extra\n", encoding="utf-8")
    monkeypatch.setattr(managed_skills, "DISCOVERY_ROOT_MAX_CHILDREN", 1)
    with pytest.raises(RuntimeError, match="at most"):
        publish_builtin_skills(source_root=too_many_entries, destination_root=destination)

    oversized_frontmatter = tmp_path / "oversized-frontmatter" / "alpha" / "SKILL.md"
    oversized_frontmatter.parent.mkdir(parents=True)
    oversized_frontmatter.write_text(
        "---\nname: alpha\ndescription: Alpha\nunknown: "
        + "x" * managed_skills.FRONTMATTER_MAX_BYTES
        + "\n---\nBody\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="invalid"):
        publish_builtin_skills(
            source_root=oversized_frontmatter.parents[1],
            destination_root=destination,
        )

    oversized_body = tmp_path / "oversized-body"
    _write_skill(
        oversized_body,
        "alpha",
        "alpha",
        "Alpha",
        "x" * (SKILL_BODY_MAX_BYTES + 1),
    )
    with pytest.raises(RuntimeError, match="invalid"):
        publish_builtin_skills(source_root=oversized_body, destination_root=destination)


def test_publication_bounds_the_complete_builtin_tree(
    tmp_path: Path,
    monkeypatch,
) -> None:
    destination = tmp_path / "builtin-skills"
    too_many_entries = tmp_path / "too-many-tree-entries"
    skill_file = _write_skill(too_many_entries, "alpha", "alpha", "Alpha")
    references = skill_file.parent / "references"
    references.mkdir()
    (references / "one.md").write_text("one\n", encoding="utf-8")
    monkeypatch.setattr(managed_skills, "BUILTIN_TREE_MAX_ENTRIES", 3)
    with pytest.raises(RuntimeError, match="3 entries"):
        publish_builtin_skills(source_root=too_many_entries, destination_root=destination)

    monkeypatch.setattr(managed_skills, "BUILTIN_TREE_MAX_ENTRIES", 4096)
    too_many_bytes = tmp_path / "too-many-tree-bytes"
    byte_skill = _write_skill(too_many_bytes, "alpha", "alpha", "Alpha")
    (byte_skill.parent / "reference.md").write_bytes(b"x" * 32)
    monkeypatch.setattr(managed_skills, "BUILTIN_TREE_MAX_BYTES", 64)
    with pytest.raises(RuntimeError, match="64 bytes"):
        publish_builtin_skills(source_root=too_many_bytes, destination_root=destination)


def test_publication_copies_only_the_bounded_enumeration(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    _write_skill(source, "alpha", "alpha", "Alpha")
    original_snapshot_entries = managed_skills._snapshot_entries
    source_enumerations = 0

    def enumerate_then_add_late_entry(root: Path):
        nonlocal source_enumerations
        entries = original_snapshot_entries(root)
        if Path(root) == source:
            source_enumerations += 1
            if source_enumerations == 1:
                (source / "late.bin").write_bytes(b"late")
        return entries

    monkeypatch.setattr(managed_skills, "_snapshot_entries", enumerate_then_add_late_entry)

    with pytest.raises(RuntimeError, match="source changed"):
        publish_builtin_skills(source_root=source, destination_root=destination)

    assert source_enumerations == 2
    assert not destination.exists()


def test_publication_charges_file_growth_at_copy_time(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    skill_file = _write_skill(source, "alpha", "alpha", "Alpha")
    monkeypatch.setattr(managed_skills, "BUILTIN_TREE_MAX_BYTES", 128)
    original_snapshot_entries = managed_skills._snapshot_entries
    source_enumerations = 0

    def enumerate_then_grow_file(root: Path):
        nonlocal source_enumerations
        entries = original_snapshot_entries(root)
        if Path(root) == source:
            source_enumerations += 1
            if source_enumerations == 1:
                skill_file.write_bytes(b"x" * 129)
        return entries

    monkeypatch.setattr(managed_skills, "_snapshot_entries", enumerate_then_grow_file)

    with pytest.raises(RuntimeError, match="128 bytes"):
        publish_builtin_skills(source_root=source, destination_root=destination)


def test_authoritative_builtin_source_contains_prompt_modules() -> None:
    source = managed_skills.builtin_skills_source()

    expected = {
        "use-avibe-harness": "Avibe Harness turns user intent into durable Agent work",
        "use-avibe-vault": "the child process receives static secrets as environment variables",
        "use-show-pages": "Every Show Page URL is agent-readable without page-specific code",
    }
    for name, migrated_text in expected.items():
        skill = parse_skill_file(
            source / name / "SKILL.md",
            priority=(0, 0, 0),
            include_body=True,
        )
        assert skill is not None
        assert skill.name == name
        assert skill.body is not None
        assert migrated_text in skill.body


def test_builtin_source_ignores_an_unrelated_top_level_skills_directory(
    tmp_path: Path,
    monkeypatch,
) -> None:
    site_packages = tmp_path / "site-packages"
    fake_core = site_packages / "core"
    fake_core.mkdir(parents=True)
    unrelated = site_packages / "skills"
    unrelated.mkdir()
    (site_packages / "pyproject.toml").write_text(
        '[tool.unrelated]\nname = "avibe-os"\n',
        encoding="utf-8",
    )
    package = site_packages / "vibe"
    packaged_source = package / "builtin_skills_source"
    packaged_source.mkdir(parents=True)
    init_file = package / "__init__.py"
    init_file.write_text("", encoding="utf-8")

    import vibe

    monkeypatch.setattr(managed_skills, "__file__", str(fake_core / "managed_skills.py"))
    monkeypatch.setattr(vibe, "__file__", str(init_file))

    assert managed_skills.builtin_skills_source() == packaged_source


def test_workbench_management_acl_does_not_narrow_runtime_catalog(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    cwd.mkdir()
    avibe_home = home / ".avibe"
    builtin_root = avibe_home / "builtin-skills"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("AVIBE_HOME", str(avibe_home))
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(builtin_root))
    _write_skill(builtin_root, "builtin", "builtin", "Built-in")
    _write_skill(
        builtin_root / ("a" * 64),
        "legacy",
        "legacy",
        "Legacy hashed snapshot",
    )
    _write_skill(cwd / ".agents" / "skills", "project", "project", "Project")
    skills = resolve_skills(cwd)

    assert [skill.name for skill in skills] == ["builtin", "project"]


def test_unbound_legacy_hashed_catalog_is_replaced_on_resolve(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    monkeypatch.delenv(BUILTIN_SKILLS_ROOT_ENV, raising=False)
    hashed = home / ".avibe" / "builtin-skills" / ("a" * 64)
    _write_skill(hashed, "legacy", "legacy", "Legacy")

    names = {skill.name for skill in resolve_skills(cwd)}

    assert "legacy" not in names
    assert "use-avibe" in names
    assert (home / ".avibe" / "builtin-skills" / "use-avibe" / "SKILL.md").is_file()
    assert not hashed.exists()


def test_missing_legacy_snapshot_bind_uses_named_catalog(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    catalog = home / ".avibe" / "builtin-skills"
    _write_skill(catalog, "builtin", "builtin", "Built-in")
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(catalog / ("a" * 64)))

    assert [skill.name for skill in resolve_skills(cwd)] == ["builtin"]


def test_prepare_failure_binds_an_empty_catalog_root(monkeypatch, tmp_path: Path) -> None:
    _isolate_live_commands(monkeypatch, tmp_path)
    monkeypatch.delenv(BUILTIN_SKILLS_ROOT_ENV, raising=False)
    monkeypatch.setenv("AVIBE_BUILTIN_SKILLS_SNAPSHOT_ID", "a" * 64)
    monkeypatch.setattr(
        managed_skills,
        "publish_builtin_skills",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("source invalid")),
    )

    with pytest.raises(RuntimeError, match="source invalid"):
        prepare_builtin_skills()

    assert os.environ[BUILTIN_SKILLS_ROOT_ENV] == ""
    assert "AVIBE_BUILTIN_SKILLS_SNAPSHOT_ID" not in os.environ


def test_empty_binding_does_not_serve_a_stale_named_catalog(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    _write_skill(home / ".avibe" / "builtin-skills", "stale", "stale", "Stale")
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, "")

    assert [skill.name for skill in resolve_skills(cwd)] == []
    assert managed_skill_environment(cwd)[BUILTIN_SKILLS_ROOT_ENV] == ""


def test_bound_reader_uses_previous_catalog_while_live_is_missing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    catalog = home / ".avibe" / "builtin-skills"
    previous = catalog.parent / ".builtin-skills.previous"
    _write_skill(previous, "previous", "previous", "Previous")
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(catalog))

    assert [skill.name for skill in resolve_skills(cwd)] == ["previous"]


def test_startup_retires_source_filter_skill_from_the_live_catalog_and_cli(monkeypatch, tmp_path, capsys):
    from vibe import cli

    home, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    monkeypatch.chdir(cwd)
    retired = "use-source-filter-hooks"
    old_source = tmp_path / "old-source"
    _write_requiring_skill(old_source, retired, retired, "cocoon")
    live = publish_builtin_skills(source_root=old_source, destination_root=home / ".avibe" / "builtin-skills")
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(live))
    config = managed_skills.paths.get_config_path()
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        json.dumps({"model_hub": {"hosted_tools": {"web_search": {"source_filter": True}}}}), encoding="utf-8",
    )
    # Reproduce the old release's enabled gate only while rendering its catalog.
    with monkeypatch.context() as old:
        old.setitem(managed_skills.BUILTIN_SKILL_REQUIREMENTS, "cocoon", managed_skills._source_filter_enabled)
        assert retired in render_skill_catalog_prompt(resolve_skills())

    assert prepare_builtin_skills() == live
    assert not (live / retired).exists()
    assert not (live.parent / ".builtin-skills.previous" / retired).exists()
    skills = resolve_skills()
    assert retired not in {skill.name for skill in skills}
    prompt = render_skill_catalog_prompt(skills)
    assert "use-avibe:" in prompt and retired not in prompt
    parser = cli.build_parser()
    assert cli.cmd_skill(parser.parse_args(["skill", "list"])) == 0
    names = {row["name"] for row in json.loads(capsys.readouterr().out)["skills"]}
    assert "use-avibe" in names and retired not in names
    assert cli.cmd_skill(parser.parse_args(["skill", "load", "--", retired])) == 1
    result = capsys.readouterr()
    assert not result.out and json.loads(result.err)["code"] == "skill_not_found"


def test_publication_keeps_only_still_shipped_skills_in_the_fallback(tmp_path: Path, monkeypatch) -> None:
    home, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    destination = home / ".avibe" / "builtin-skills"
    previous = destination.parent / ".builtin-skills.previous"
    _write_skill(tmp_path / "old", "retired", "retired", "Retired")
    _write_skill(tmp_path / "old", "shared", "shared", "Old")
    _write_skill(tmp_path / "new", "shared", "shared", "New")
    publish_builtin_skills(source_root=tmp_path / "old", destination_root=destination)
    publish_builtin_skills(source_root=tmp_path / "new", destination_root=destination)

    assert not (previous / "retired").exists()
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(destination))
    destination.rename(destination.with_name("unavailable"))
    assert [(s.name, s.description) for s in resolve_skills(cwd)] == [("shared", "Old")]


def test_publication_rejects_source_changes_before_swap(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    skill_file = _write_skill(source, "alpha", "alpha", "Alpha", "Old\n")
    original_copy = managed_skills._copy_snapshot_entries

    def copy_then_rewrite(entries, destination_root):
        original_copy(entries, destination_root)
        skill_file.write_text(
            "---\nname: alpha\ndescription: Alpha\n---\nNew\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(managed_skills, "_copy_snapshot_entries", copy_then_rewrite)

    with pytest.raises(RuntimeError, match="source changed"):
        publish_builtin_skills(source_root=source, destination_root=destination)


@pytest.mark.parametrize("colliding_tokens", [False, True], ids=["real-stat", "colliding-stat"])
@pytest.mark.parametrize("changed_file", [None, "SKILL.md", "helper.bin"], ids=["unchanged", "skill", "companion"])
@pytest.mark.parametrize("existing_catalog", [False, True], ids=["first-publish", "replacement"])
def test_publication_compares_validated_snapshot_with_source_bytes(
    tmp_path: Path,
    monkeypatch,
    colliding_tokens: bool,
    changed_file: str | None,
    existing_catalog: bool,
) -> None:
    """A same-size rewrite after validation must not publish the stale copy.

    The collision model changes only stat-token observations, not filesystem
    timestamps or file I/O. Real source/staging bytes are the independent oracle;
    the unchanged case proves a collision alone does not reject publication.
    """

    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    skill_file = _write_skill(source, "alpha", "alpha", "Alpha", "Old\n")
    helper = skill_file.parent / "helper.bin"
    helper.write_bytes(b"\x00\r\n\x1a" * (256 * 1024) + b"Old\n")
    expected = {path.name: path.read_bytes() for path in (skill_file, helper)}
    if existing_catalog:
        _write_skill(destination, "previous", "previous", "Previous")
    previous = destination.parent / ".builtin-skills.previous"
    _write_skill(previous, "backup", "backup", "Backup")
    staging = destination.parent / ".builtin-skills.staging"
    original_validate = managed_skills._validate_builtin_catalog
    validated = False

    if colliding_tokens:
        original_token = managed_skills._stat_token

        def same_interval_token(value):
            # Preserve real device/inode/size; model equal timestamp observations.
            return (*original_token(value)[:3], 0, 0)

        monkeypatch.setattr(managed_skills, "_stat_token", same_interval_token)

    def validate_then_rewrite(root):
        nonlocal validated
        original_validate(root)
        if root != staging:
            return
        validated = True
        for filename, data in expected.items():
            assert (root / "alpha" / filename).read_bytes() == data
        if changed_file is not None:
            path = skill_file.parent / changed_file
            data = expected[changed_file]
            replacement = data[:-4] + b"New\n"
            assert replacement != data and len(replacement) == len(data)
            path.write_bytes(replacement)  # Immediate real rewrite; no timing dependency.
            assert path.read_bytes() == replacement
            assert (root / "alpha" / changed_file).read_bytes() == data

    monkeypatch.setattr(managed_skills, "_validate_builtin_catalog", validate_then_rewrite)

    if changed_file is not None:
        with pytest.raises(RuntimeError, match="source changed"):
            publish_builtin_skills(source_root=source, destination_root=destination)
        assert destination.exists() == existing_catalog
        assert not (destination / "alpha").exists()
        if existing_catalog:
            assert (destination / "previous" / "SKILL.md").is_file()
        assert (previous / "backup" / "SKILL.md").is_file()
    else:
        assert publish_builtin_skills(source_root=source, destination_root=destination) == destination
        for filename, data in expected.items():
            assert (destination / "alpha" / filename).read_bytes() == data
    assert validated
    assert not staging.exists()


@pytest.mark.parametrize("descriptor_changes", [False, True], ids=["unchanged", "descriptor-change"])
def test_publication_compares_timestamps_within_the_same_stat_api(
    tmp_path: Path,
    monkeypatch,
    descriptor_changes: bool,
) -> None:
    """Windows path stat can expose birthtime as ctime while fstat exposes change time."""

    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    skill_file = _write_skill(source, "alpha", "alpha", "Alpha")
    expected = skill_file.read_bytes()
    identity = (skill_file.stat().st_dev, skill_file.stat().st_ino)
    original_fstat = os.fstat
    original_validate = managed_skills._validate_builtin_catalog
    validated = False
    verification_stats = 0

    class _DescriptorStat:
        def __init__(self, value, offset):
            self._value = value
            self.st_ctime_ns = value.st_ctime_ns + offset
            self.st_ctime = self.st_ctime_ns / 1_000_000_000

        def __getattr__(self, name):
            return getattr(self._value, name)

    def fstat(fd):
        nonlocal verification_stats
        value = original_fstat(fd)
        offset = 1_000_000_000
        if validated and (value.st_dev, value.st_ino) == identity:
            verification_stats += 1
            if descriptor_changes and verification_stats > 1:
                offset += 1
        # Model different API meanings, without touching filesystem timestamps.
        return _DescriptorStat(value, offset)

    def validate(root):
        nonlocal validated
        original_validate(root)
        if root == destination.parent / ".builtin-skills.staging":
            validated = True

    monkeypatch.setattr(managed_skills.os, "fstat", fstat)
    monkeypatch.setattr(managed_skills, "_validate_builtin_catalog", validate)

    if descriptor_changes:
        with pytest.raises(RuntimeError, match="source changed"):
            publish_builtin_skills(source_root=source, destination_root=destination)
        assert not destination.exists()
    else:
        assert publish_builtin_skills(source_root=source, destination_root=destination) == destination
        assert (destination / "alpha" / "SKILL.md").read_bytes() == expected
    assert skill_file.read_bytes() == expected
    assert verification_stats >= 2
    assert not (destination.parent / ".builtin-skills.staging").exists()


@pytest.mark.parametrize("mutation", ["replace", "remove", "symlink", "unreadable"])
def test_publication_rejects_source_file_changes_after_validation(
    tmp_path: Path,
    monkeypatch,
    mutation: str,
) -> None:
    """Final byte verification must retain fail-closed path and cleanup behavior."""

    if mutation == "symlink" and os.name == "nt":
        pytest.skip("symlink fixture requires POSIX semantics")
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    skill_file = _write_skill(source, "alpha", "alpha", "Alpha")
    source_bytes = skill_file.read_bytes()
    _write_skill(destination, "previous", "previous", "Previous")
    staging = destination.parent / ".builtin-skills.staging"
    original_validate = managed_skills._validate_builtin_catalog
    original_open = managed_skills._open_regular_file
    validated = False

    def validate_then_change(root):
        nonlocal validated
        original_validate(root)
        if root != staging:
            return
        validated = True
        if mutation == "replace":
            replacement = tmp_path / "replacement.md"
            replacement.write_bytes(source_bytes)
            os.replace(replacement, skill_file)
        elif mutation == "remove":
            skill_file.unlink()
        elif mutation == "symlink":
            replacement = tmp_path / "replacement.md"
            replacement.write_bytes(source_bytes)
            skill_file.unlink()
            skill_file.symlink_to(replacement)

    def open_unless_unreadable(path, **kwargs):
        if mutation == "unreadable" and validated and Path(path) == skill_file:
            # chmod is not a portable permission oracle (Windows/admin/root).
            raise PermissionError("source became unreadable")
        return original_open(path, **kwargs)

    monkeypatch.setattr(managed_skills, "_validate_builtin_catalog", validate_then_change)
    monkeypatch.setattr(managed_skills, "_open_regular_file", open_unless_unreadable)

    with pytest.raises(RuntimeError, match="source changed"):
        publish_builtin_skills(source_root=source, destination_root=destination)

    assert validated
    assert (destination / "previous" / "SKILL.md").is_file()
    assert not (destination / "alpha").exists()
    assert not staging.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace an open file fixture")
def test_publication_rejects_source_replacement_during_final_read(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Reading a pinned old file must not conceal a newly replaced source path."""

    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    skill_file = _write_skill(source, "alpha", "alpha", "Alpha")
    replacement = tmp_path / "replacement.md"
    replacement.write_bytes(skill_file.read_bytes())
    staging = destination.parent / ".builtin-skills.staging"
    original_validate = managed_skills._validate_builtin_catalog
    original_open = managed_skills._open_regular_file
    validated = False
    replaced = False

    def validate(root):
        nonlocal validated
        original_validate(root)
        if root == staging:
            validated = True

    def open_then_replace(path, **kwargs):
        nonlocal replaced
        result = original_open(path, **kwargs)
        if validated and not replaced and Path(path) == skill_file:
            os.replace(replacement, skill_file)
            replaced = True
        return result

    monkeypatch.setattr(managed_skills, "_validate_builtin_catalog", validate)
    monkeypatch.setattr(managed_skills, "_open_regular_file", open_then_replace)

    with pytest.raises(RuntimeError, match="source changed"):
        publish_builtin_skills(source_root=source, destination_root=destination)

    assert replaced
    assert not destination.exists()
    assert not staging.exists()


def test_publication_survives_zero_directory_entry_identities(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Windows DirEntry identities are zero; an unchanged source must still publish."""

    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    _write_skill(source, "alpha", "alpha", "Alpha")
    _install_zero_identity_scandir(monkeypatch)

    assert publish_builtin_skills(source_root=source, destination_root=destination) == destination
    assert (destination / "alpha" / "SKILL.md").is_file()


def test_publication_detects_source_change_with_zero_directory_entry_identities(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    skill_file = _write_skill(source, "alpha", "alpha", "Alpha", "Old\n")
    original_copy = managed_skills._copy_snapshot_entries
    _install_zero_identity_scandir(monkeypatch)

    def copy_then_rewrite(entries, destination_root):
        original_copy(entries, destination_root)
        skill_file.write_text(
            "---\nname: alpha\ndescription: Alpha\n---\nNew\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(managed_skills, "_copy_snapshot_entries", copy_then_rewrite)

    with pytest.raises(RuntimeError, match="source changed"):
        publish_builtin_skills(source_root=source, destination_root=destination)
    assert not destination.exists()


def test_publication_restores_previous_if_live_swap_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "builtin-skills"
    previous = destination.parent / ".builtin-skills.previous"
    _write_skill(source, "current", "current", "Current")
    _write_skill(destination, "previous", "previous", "Previous")
    real_rename = os.rename
    failed_live_swap = False

    def fail_live_swap(src, dst):
        nonlocal failed_live_swap
        if Path(dst) == destination and not failed_live_swap:
            failed_live_swap = True
            raise OSError("swap failed")
        return real_rename(src, dst)

    monkeypatch.setattr(managed_skills.os, "rename", fail_live_swap)

    with pytest.raises(OSError, match="swap failed"):
        publish_builtin_skills(source_root=source, destination_root=destination)

    assert (destination / "previous" / "SKILL.md").is_file()
    assert not (destination / "current").exists()


@pytest.mark.skipif(os.name == "nt", reason="symlink fixture requires POSIX semantics")
def test_publication_rejects_symlinks(tmp_path: Path) -> None:
    source = tmp_path / "source"
    skill_file = _write_skill(source, "alpha", "alpha", "Alpha")
    (skill_file.parent / "linked").symlink_to(skill_file)

    with pytest.raises(RuntimeError, match="not a directory or regular file"):
        publish_builtin_skills(source_root=source, destination_root=tmp_path / "out")


def test_bound_working_directory_and_catalog_are_inherited(monkeypatch, tmp_path: Path) -> None:
    home, advertised_cwd = _isolate_live_commands(monkeypatch, tmp_path)
    other_cwd = tmp_path / "other"
    other_cwd.mkdir()
    _write_skill(advertised_cwd / ".agents" / "skills", "advertised", "advertised", "Here")
    _write_skill(other_cwd / ".agents" / "skills", "other", "other", "There")
    monkeypatch.setenv(SKILL_WORKING_DIR_ENV, str(advertised_cwd))
    monkeypatch.chdir(other_cwd)

    assert [skill.name for skill in resolve_skills()] == ["advertised"]
    assert managed_skill_environment(advertised_cwd) == {
        SKILL_WORKING_DIR_ENV: str(advertised_cwd.resolve()),
        BUILTIN_SKILLS_ROOT_ENV: "",
        SKILL_HOME_ENV: str(home.resolve()),
        SKILL_CODEX_HOME_ENV: str((home / ".codex").resolve()),
        SKILL_CLAUDE_HOME_ENV: str((home / ".claude").resolve()),
        SKILL_XDG_CONFIG_HOME_ENV: str((home / ".config").resolve()),
    }


def test_managed_skill_environment_binds_valid_project_base(tmp_path: Path) -> None:
    project = tmp_path / "project"
    working_directory = project / "child"
    working_directory.mkdir(parents=True)

    env = managed_skill_environment(working_directory, project_base=project)

    assert env[SKILL_WORKING_DIR_ENV] == str(working_directory.resolve())
    assert env[SKILL_PROJECT_BASE_ENV] == str(project.resolve())
    assert SKILL_PROJECT_BASE_ENV not in managed_skill_environment(
        working_directory,
        project_base=tmp_path / "other",
    )


def test_managed_skill_environment_can_retain_an_explicit_builtin_catalog(
    tmp_path: Path,
) -> None:
    working_directory = tmp_path / "project"
    working_directory.mkdir()
    catalog_root = tmp_path / "old-home" / "builtin-skills"

    env = managed_skill_environment(
        working_directory,
        builtin_catalog_root=catalog_root,
    )

    assert env[BUILTIN_SKILLS_ROOT_ENV] == str(catalog_root.resolve())


def test_managed_skill_environment_disables_an_invalid_explicit_catalog(
    tmp_path: Path,
    caplog,
) -> None:
    working_directory = tmp_path / "project"
    working_directory.mkdir()

    with caplog.at_level("WARNING", logger="core.managed_skills"):
        env = managed_skill_environment(
            working_directory,
            builtin_catalog_root="relative-catalog",
        )

    assert env[BUILTIN_SKILLS_ROOT_ENV] == ""
    assert "Ignoring invalid built-in Skill catalog root" in caplog.text


def test_bound_builtin_root_survives_avibe_home_change(monkeypatch, tmp_path: Path) -> None:
    home, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    original_root = home / "first-avibe" / "builtin-skills"
    _write_skill(original_root, "builtin", "builtin", "Built-in")
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(original_root.resolve()))
    monkeypatch.setenv("AVIBE_HOME", str(home / "second-avibe"))

    assert [skill.name for skill in resolve_skills(cwd)] == ["builtin"]


def _write_requiring_skill(root: Path, directory: str, name: str, requirement: str) -> Path:
    skill_dir = root / directory
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        f"---\nname: {name}\ndescription: Needs {requirement}.\nrequires: {requirement}\n---\nBody\n",
        encoding="utf-8",
    )
    return skill_file


def test_switch_on_a_project_skill_controls_catalog_and_explicit_load(tmp_path, monkeypatch, capsys):
    """Unlike built-in availability hints, a switch also gates explicit and previously resolved loads."""
    from storage.db import get_cached_sqlite_engine
    from storage.models import state_meta
    from vibe import cli

    _, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    monkeypatch.chdir(cwd)
    key = "experimental.sketchbook"
    path = _write_skill(cwd / ".agents/skills", "sketch", "sketch", "Draw", "Sketch body")
    path.write_text(path.read_text().replace("name: sketch", f"name: sketch\nrequires_switch: {key}"))
    parser = cli.build_parser()
    args = parser.parse_args(["skill", "load", "--", "sketch"])
    assert not resolve_skills()
    assert cli.cmd_skill(args) == 1
    result = capsys.readouterr()
    assert not result.out and json.loads(result.err)["code"] == "skill_not_found"

    engine = get_cached_sqlite_engine()
    state_meta.create(engine, checkfirst=True)
    invalid_keys = ("123", "true", "null", "two words", "broken..key")
    with engine.begin() as conn:
        for switch in (key, *invalid_keys):
            conn.execute(state_meta.insert().values(key=switch, value_json='{"enabled":true}', updated_at="t"))
    invalid_declarations = (
        *invalid_keys,
        "", f"[{key}]", f"{key}\nrequires_switch: {key}",
        # Unrelated invalid YAML invokes the loose parser; the first declaration must not win.
        f"{key}\nunknown: [invalid yaml\nrequires_switch: experimental.off",
    )
    for index, declaration in enumerate(invalid_declarations):
        malformed = _write_skill(cwd / ".agents/skills", f"bad-{index}", f"bad-{index}", "Hidden")
        malformed.write_text(malformed.read_text().replace("description:", f"requires_switch: {declaration}\ndescription:"))
    catalog = resolve_skills()
    assert [s.name for s in catalog] == ["sketch"]
    assert cli.cmd_skill(args) == 0
    assert "Sketch body" in capsys.readouterr().out
    with engine.begin() as conn:
        conn.execute(state_meta.update().where(state_meta.c.key == key).values(value_json='{"enabled":false}'))
    assert not resolve_skills()
    assert load_skill("sketch", resolved_skills=catalog) is None
    # Rewriting the file in place must not remove the condition from an already selected Skill.
    path.write_text(path.read_text().replace(f"requires_switch: {key}\n", ""))
    assert load_skill("sketch", resolved_skills=catalog) is None
    assert load_skill("sketch").body == "Sketch body"


def test_switch_read_failure_only_hides_gated_candidates(tmp_path, monkeypatch):
    _, cwd = _isolate_live_commands(monkeypatch, tmp_path)
    root = cwd / ".agents/skills"
    _write_skill(root, "plain", "plain", "Always available")
    gated = _write_skill(root, "gated", "gated", "Conditional")
    gated.write_text(gated.read_text().replace("name: gated", "name: gated\nrequires_switch: example.flag"))
    # A real file but no state_meta table: this is a read failure, not the missing-file path.
    db_path = tmp_path / "tableless" / "vibe.sqlite"
    db_path.parent.mkdir()
    db_path.touch()
    monkeypatch.setattr(managed_skills.paths, "get_sqlite_state_path", lambda: db_path)
    assert [s.name for s in resolve_skills(cwd)] == ["plain"]
    assert load_skill("gated", cwd) is None
    assert load_skill("plain", cwd).body == "Body\n"


def test_flagged_skill_is_advertised_while_unavailable_builtin_remains_hidden(tmp_path: Path) -> None:
    ordinary_file = _write_skill(tmp_path / "skills", "ordinary", "ordinary", "Ordinary")
    flagged_file = tmp_path / "skills" / "flagged" / "SKILL.md"
    flagged_file.parent.mkdir()
    flagged_file.write_text(
        "---\nname: flagged\ndescription: Flagged\ndisable-model-invocation: true\n---\nBody\n",
        encoding="utf-8",
    )
    ordinary = parse_skill_file(ordinary_file, priority=(1, 0, 1))
    flagged = parse_skill_file(flagged_file, priority=(1, 0, 1))
    assert ordinary is not None and flagged is not None
    unavailable = replace(ordinary, name="unavailable", disable_model_invocation=True)

    assert [skill.name for skill in catalog_page([ordinary, flagged, unavailable], 1)[0]] == [
        "flagged",
        "ordinary",
    ]
    mixed_prompt = render_skill_catalog_prompt([ordinary, flagged, unavailable])
    assert "- ordinary: Ordinary" in mixed_prompt
    assert "- flagged: Flagged" in mixed_prompt
    assert "- unavailable:" not in mixed_prompt
    assert mixed_prompt.count("## Skills") == 1
    assert "disable-model-invocation" not in mixed_prompt

    unavailable_only_prompt = render_skill_catalog_prompt([unavailable])
    assert (
        "If the user requests a Skill by exact name, load it with "
        "`vibe skill load -- <name>` or reuse it if already loaded in this conversation."
    ) in unavailable_only_prompt
    assert "Otherwise, do not guess skill names." in unavailable_only_prompt
    assert "disable-model-invocation" not in unavailable_only_prompt
    assert "disable-model-invocation" not in render_skill_content(unavailable)


def test_builtin_skill_with_an_unknown_requirement_is_hidden_but_loadable_and_user_skills_are_not_gated(
    tmp_path: Path,
) -> None:
    builtin_root = tmp_path / "builtin"
    _write_requiring_skill(builtin_root, "future", "future-only", "not-a-known-capability")
    _write_skill(builtin_root, "always", "always", "Always listed.")
    cwd = tmp_path / "project"
    cwd.mkdir()
    # A third-party Skill cannot be hidden by a built-in availability condition.
    _write_requiring_skill(cwd / ".agents" / "skills", "user", "user-skill", "not-a-known-capability")

    skills = _isolated_resolve(cwd, tmp_path, builtin_catalog_root=builtin_root)
    assert [skill.name for skill in catalog_page(skills, 1)[0]] == ["always", "user-skill"]
    assert "future-only" in {skill.name for skill in skills}  # still loadable by name
    assert "future-only" not in render_skill_catalog_prompt(skills)


def test_computer_use_requirement_tracks_runtime_without_catalog_cache(
    tmp_path: Path,
    monkeypatch,
) -> None:
    builtin_root = tmp_path / "builtin"
    _write_requiring_skill(builtin_root, "computer-use", "computer-use", "computer-use-runtime")
    cwd = tmp_path / "project"
    cwd.mkdir()

    monkeypatch.setattr("core.computer_use.desktop_computer_use_shell_is_live", lambda: False)
    unavailable = _isolated_resolve(
        cwd,
        tmp_path,
        project_base=cwd,
        builtin_catalog_root=builtin_root,
    )
    assert [skill.name for skill in catalog_page(unavailable, 1)[0]] == []
    assert "computer-use" in {skill.name for skill in unavailable}

    monkeypatch.setattr("core.computer_use.desktop_computer_use_shell_is_live", lambda: True)
    available = _isolated_resolve(
        cwd,
        tmp_path,
        project_base=cwd,
        builtin_catalog_root=builtin_root,
    )
    assert [skill.name for skill in catalog_page(available, 1)[0]] == ["computer-use"]
    assert "- computer-use: Needs computer-use-runtime." in render_skill_catalog_prompt(available)

    baseline_root = tmp_path / "baseline"
    _write_skill(baseline_root, "computer-use", "computer-use", "Needs computer-use-runtime.")
    baseline = _isolated_resolve(
        cwd,
        tmp_path / "baseline-case",
        project_base=cwd,
        builtin_catalog_root=baseline_root,
    )
    assert render_skill_catalog_prompt(available) == render_skill_catalog_prompt(baseline)


def test_packaged_builtin_requirements_are_known_capabilities() -> None:
    from core.managed_skills import BUILTIN_SKILL_REQUIREMENTS, builtin_skills_source, parse_skill_file

    declared = {}
    for skill_file in sorted(builtin_skills_source().glob("*/SKILL.md")):
        skill = parse_skill_file(skill_file, priority=(0, 0, 0))
        assert skill is not None
        if skill.requires:
            declared[skill.name] = skill.requires
    assert declared == {"computer-use": "computer-use-runtime"}
    assert set(BUILTIN_SKILL_REQUIREMENTS) == {"source-filter", "computer-use-runtime"}
