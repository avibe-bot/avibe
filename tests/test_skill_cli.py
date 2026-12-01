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


def test_skill_list_includes_manual_skills_across_pages(monkeypatch, tmp_path, capsys):
    cwd = _isolate_catalog(monkeypatch, tmp_path)
    for index in range(25):
        _write_skill(cwd / ".agents" / "skills", f"ordinary-{index:02}", "Ordinary", "Body\n")
    manual = _write_skill(cwd / ".agents" / "skills", "manual", "Manual", "Body\n")
    manual.write_text(
        manual.read_text(encoding="utf-8").replace(
            "description: Manual\n", "description: Manual\ndisable-model-invocation: true\n"
        ),
        encoding="utf-8",
    )

    assert cmd_skill(build_parser().parse_args(["skill", "list"])) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["skills"][0] == {"name": "manual", "description": "Manual"}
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


def test_skill_load_marks_manual_skill_content(monkeypatch, tmp_path, capsys):
    cwd = _isolate_catalog(monkeypatch, tmp_path)
    manual = _write_skill(cwd / ".agents" / "skills", "manual", "Manual", "Read me.\n")
    manual.write_text(
        manual.read_text(encoding="utf-8").replace(
            "description: Manual\n", "description: Manual\ndisable-model-invocation: true\n"
        ),
        encoding="utf-8",
    )

    assert cmd_skill(build_parser().parse_args(["skill", "load", "--", "manual"])) == 0
    assert 'disable-model-invocation="true"' in capsys.readouterr().out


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
