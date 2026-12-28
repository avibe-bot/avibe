import json
from pathlib import Path

from core import managed_skills
from vibe.cli import build_parser, cmd_skill


def _write_skill(root: Path, name: str, description: str, body: str) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n{body}",
        encoding="utf-8",
    )
    return skill_file


def _isolate_catalog(monkeypatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    cwd.mkdir()
    empty_builtins = tmp_path / "builtins"
    empty_builtins.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("AVIBE_HOME", str(home / ".avibe"))
    monkeypatch.setattr(managed_skills, "builtin_skills_source", lambda: empty_builtins)
    return cwd


def _skill_content(skill_file: Path, body: str) -> str:
    return f'<skill_content name="{skill_file.parent.name}" directory="{skill_file.parent.resolve()}">\n{body}</skill_content>\n'


def test_skill_list_prints_the_json_envelope(monkeypatch, tmp_path, capsys):
    cwd = _isolate_catalog(monkeypatch, tmp_path)
    _write_skill(cwd / ".agents" / "skills", "docs", "Read project docs.", "Use references/guide.md\n")

    assert cmd_skill(build_parser().parse_args(["skill", "list"])) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    assert payload["ok"] is True
    assert payload["kind"] == "skills"
    assert payload["skills"] == [{"name": "docs", "description": "Read project docs."}]
    assert payload["pagination"] == {"page": 1, "returned": 1, "has_more": False, "next_page": None}


def test_skill_list_treats_disable_model_invocation_identically_and_hides_unavailable_builtins(
    monkeypatch, tmp_path, capsys
):
    cwd = _isolate_catalog(monkeypatch, tmp_path)
    builtin_root = tmp_path / "builtin"
    unavailable = _write_skill(builtin_root, "unavailable-builtin", "Needs capability.", "Body\n")
    unavailable.write_text(
        unavailable.read_text(encoding="utf-8").replace(
            "description: Needs capability.\n",
            "description: Needs capability.\nrequires: not-a-known-capability\n",
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(managed_skills.BUILTIN_SKILLS_ROOT_ENV, str(builtin_root))

    for index in range(25):
        _write_skill(cwd / ".agents" / "skills", f"ordinary-{index:02}", "Ordinary", "Body\n")
    flagged = _write_skill(cwd / ".agents" / "skills", "flagged", "Flagged", "Body\n")
    flagged.write_text(
        flagged.read_text(encoding="utf-8").replace(
            "description: Flagged\n", "description: Flagged\ndisable-model-invocation: true\n"
        ),
        encoding="utf-8",
    )

    assert cmd_skill(build_parser().parse_args(["skill", "list"])) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["skills"][0] == {"name": "flagged", "description": "Flagged"}
    assert all(entry["name"] != "unavailable-builtin" for entry in first["skills"])
    assert first["pagination"] == {
        "page": 1,
        "returned": 25,
        "has_more": True,
        "next_page": 2,
        "next_command": "vibe skill list --page 2",
    }

    assert cmd_skill(build_parser().parse_args(["skill", "list", "--page", "2"])) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["skills"] == [{"name": "ordinary-24", "description": "Ordinary"}]


def test_skill_load_ignores_disable_model_invocation_frontmatter(monkeypatch, tmp_path, capsys):
    cwd = _isolate_catalog(monkeypatch, tmp_path)
    ordinary = _write_skill(cwd / ".agents" / "skills", "ordinary", "Ordinary", "Read me.\n")
    flagged = _write_skill(cwd / ".agents" / "skills", "flagged", "Flagged", "Read me.\n")
    flagged.write_text(
        flagged.read_text(encoding="utf-8").replace(
            "description: Flagged\n", "description: Flagged\ndisable-model-invocation: true\n"
        ),
        encoding="utf-8",
    )

    assert cmd_skill(build_parser().parse_args(["skill", "load", "--", "ordinary"])) == 0
    ordinary_out = capsys.readouterr()
    assert ordinary_out.out == _skill_content(ordinary, "Read me.\n")
    assert ordinary_out.err == ""

    assert cmd_skill(build_parser().parse_args(["skill", "load", "--", "flagged"])) == 0
    flagged_out = capsys.readouterr()
    assert flagged_out.out == _skill_content(flagged, "Read me.\n")
    assert flagged_out.err == ""
    assert "disable-model-invocation" not in flagged_out.out


def test_skill_load_prints_each_named_skill_in_order_and_fails_on_unknown_names(monkeypatch, tmp_path, capsys):
    cwd = _isolate_catalog(monkeypatch, tmp_path)
    docs = _write_skill(cwd / ".agents" / "skills", "docs", "Read project docs.", "Use references/guide.md\n")
    release = _write_skill(cwd / ".agents" / "skills", "release", "Cut a release.", "Tag it.\n")
    args = build_parser().parse_args(["skill", "load", "--", "release", "missing", "docs"])

    assert cmd_skill(args) == 1

    captured = capsys.readouterr()
    assert captured.out == _skill_content(release, "Tag it.\n") + _skill_content(docs, "Use references/guide.md\n")
    error = json.loads(captured.err)
    assert error["kind"] == "error"
    assert error["code"] == "skill_not_found"
    assert error["details"] == {"missing": ["missing"], "loaded": ["release", "docs"]}


def test_skill_load_of_known_names_succeeds_with_skill_text_only(monkeypatch, tmp_path, capsys):
    cwd = _isolate_catalog(monkeypatch, tmp_path)
    docs = _write_skill(cwd / ".agents" / "skills", "docs", "Read project docs.", "Use references/guide.md\n")

    assert cmd_skill(build_parser().parse_args(["skill", "load", "--", "docs"])) == 0

    captured = capsys.readouterr()
    assert captured.out == _skill_content(docs, "Use references/guide.md\n")
    assert captured.err == ""


def test_a_renamed_builtin_still_loads_by_its_old_name(monkeypatch, tmp_path, capsys):
    """Memories written before the rename say `choose-model`; only a person's own Skill of that name comes first."""
    cwd = _isolate_catalog(monkeypatch, tmp_path)
    shipped = managed_skills.publish_builtin_skills(
        source_root=Path(__file__).resolve().parents[1] / "skills", destination_root=tmp_path / "builtin-skills"
    )
    monkeypatch.setenv(managed_skills.BUILTIN_SKILLS_ROOT_ENV, str(shipped))
    load_old = build_parser().parse_args(["skill", "load", "--", "choose-model"])

    assert cmd_skill(load_old) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith('<skill_content name="delegate-work" ')
    assert captured.err == ""
    names = {skill.name for skill in managed_skills.resolve_skills()}
    assert "delegate-work" in names and "choose-model" not in names

    own = _write_skill(cwd / ".agents" / "skills", "choose-model", "Mine.", "My own.\n")
    assert cmd_skill(load_old) == 0
    assert capsys.readouterr().out == _skill_content(own, "My own.\n")


def test_cli_json_keeps_non_ascii_text_as_itself(monkeypatch, tmp_path, capsys):
    cwd = _isolate_catalog(monkeypatch, tmp_path)
    _write_skill(cwd / ".agents" / "skills", "docs", "阅读项目文档", "Body\n")

    assert cmd_skill(build_parser().parse_args(["skill", "list"])) == 0

    output = capsys.readouterr().out
    assert '"description": "阅读项目文档"' in output
    assert "\\u" not in output


def test_cli_json_escapes_text_a_legacy_code_page_cannot_carry(monkeypatch, tmp_path):
    import io
    import sys

    cwd = _isolate_catalog(monkeypatch, tmp_path)
    _write_skill(cwd / ".agents" / "skills", "docs", "阅读项目文档", "Body\n")
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))

    assert cmd_skill(build_parser().parse_args(["skill", "list"])) == 0

    sys.stdout.flush()
    payload = json.loads(raw.getvalue().decode("cp1252"))
    assert payload["skills"] == [{"name": "docs", "description": "阅读项目文档"}]
