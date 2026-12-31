from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import scripts.check_model_list_drift as drift


def test_missing_ids_are_sorted_and_unique():
    assert drift.missing_ids(["b", "a", "b", "c"], {"b"}) == ["a", "c"]


def test_official_claude_ids_read_public_models_from_bundle(tmp_path):
    cli = tmp_path / "claude"
    cli.write_bytes(b'"claude-opus-5-6"; "claude-sonnet-5-6"; "claude-opus-4"; "claude-opus-5-5"')

    assert drift.official_claude_ids(str(cli)) == ["claude-opus-5-6", "claude-opus-5-5", "claude-sonnet-5-6"]


def test_official_codex_ids_read_visible_models_only(monkeypatch):
    captured = []

    def fake_run(command, **kwargs):
        captured.append((command, kwargs))
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({
                "models": [
                    {"slug": "gpt-new", "visibility": "list"},
                    {"slug": "gpt-hidden", "visibility": "hide"},
                    {"slug": "gpt-default"},
                ]
            }),
        )

    monkeypatch.setattr(drift.subprocess, "run", fake_run)

    assert drift.official_codex_ids("codex") == ["gpt-new", "gpt-default"]
    assert captured == [(
        ["codex", "debug", "models", "--bundled", "-c", "model_catalog_json=null"],
        {"capture_output": True, "text": True, "timeout": 30, "check": False},
    )]


def test_official_codex_ids_bad_output_is_could_not_look(monkeypatch):
    monkeypatch.setattr(
        drift.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),  # noqa: ARG005
    )

    with pytest.raises(drift.CouldNotLook, match="exited 1"):
        drift.official_codex_ids("codex")


def test_tracked_catalogs_read_models_and_skip_hidden(tmp_path):
    claude_path = tmp_path / "claude_models.json"
    backend_path = tmp_path / "backend_models.json"
    claude_path.write_text(json.dumps({"models": ["claude-opus-5-6", "claude-old"]}), encoding="utf-8")
    backend_path.write_text(
        json.dumps({
            "backends": {
                "codex": {
                    "models": [
                        {"id": "gpt-new", "visibility": "list"},
                        {"id": "gpt-hidden", "visibility": "hide"},
                    ]
                }
            }
        }),
        encoding="utf-8",
    )

    assert drift.load_claude_tracked(claude_path) == {"claude-opus-5-6", "claude-old"}
    assert drift.load_codex_tracked(backend_path) == {"gpt-new"}


def test_main_reports_missing_ids_apart_from_could_not_look(monkeypatch, capsys):
    monkeypatch.setattr(drift.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(drift, "official_claude_ids", lambda _: ["claude-opus-5-6", "claude-opus-5-5"])
    monkeypatch.setattr(drift, "official_codex_ids", lambda _: ["gpt-6.3-astra", "gpt-6.2-sol"])
    monkeypatch.setattr(drift, "load_claude_tracked", lambda: {"claude-opus-5-5"})
    monkeypatch.setattr(drift, "load_codex_tracked", lambda: {"gpt-6.2-sol"})

    assert drift.main() == 1
    output = capsys.readouterr().out
    assert "ids missing from tracked catalogs" in output
    assert "claude missing from vibe/data/claude_models.json: claude-opus-5-6" in output
    assert "codex missing from vibe/data/backend_models.json: gpt-6.3-astra" in output
    assert "could not look" not in output


def test_main_reports_could_not_look(monkeypatch, capsys):
    monkeypatch.setattr(drift.shutil, "which", lambda name: f"/bin/{name}")

    def fail(_):
        raise drift.CouldNotLook("Codex model catalog export failed (TimeoutExpired)")

    monkeypatch.setattr(drift, "official_claude_ids", lambda _: ["claude-opus-5-5"])
    monkeypatch.setattr(drift, "official_codex_ids", fail)

    assert drift.main() == 2
    output = capsys.readouterr().out
    assert "model-list drift could not look: Codex model catalog export failed (TimeoutExpired)" in output
    assert "ids missing" not in output


def test_main_clean_when_lists_match(monkeypatch, capsys):
    monkeypatch.setattr(drift.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(drift, "official_claude_ids", lambda _: ["claude-opus-5-5"])
    monkeypatch.setattr(drift, "official_codex_ids", lambda _: ["gpt-6.3-astra"])
    monkeypatch.setattr(drift, "load_claude_tracked", lambda: {"claude-opus-5-5"})
    monkeypatch.setattr(drift, "load_codex_tracked", lambda: {"gpt-6.3-astra"})

    assert drift.main() == 0
    assert "model-list drift: none" in capsys.readouterr().out
