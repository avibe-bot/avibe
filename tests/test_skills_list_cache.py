"""Regression tests for stat-validated askill list caching in core/services/skills.py."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from core.services import skills
from storage import projects_service, resource_access_service
from storage.db import create_sqlite_engine
from storage.models import metadata

_WAIT_PAST_RACY_WINDOW_S = 0.06


def _run(coro):
    return asyncio.run(coro)


class _FakeProc:
    def __init__(self, payload: dict) -> None:
        self._stdout = json.dumps(payload).encode("utf-8")

    async def communicate(self):
        return self._stdout, b""

    def kill(self) -> None:
        pass


class _SubprocessStub:
    def __init__(self, payloads: list[dict]) -> None:
        self.payloads = list(payloads)
        self.calls: list[dict] = []

    async def __call__(self, *cmd, cwd=None, env=None, stdin=None, stdout=None, stderr=None):
        self.calls.append({"cmd": list(cmd), "cwd": cwd})
        payload = self.payloads.pop(0) if len(self.payloads) > 1 else self.payloads[0]
        return _FakeProc(payload)


def _setup_isolated_env(monkeypatch, tmp_path: Path) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    proj = tmp_path / "project"
    xdg = home / ".config"
    home.mkdir()
    proj.mkdir()
    xdg.mkdir()
    fake_bin = tmp_path / "fake-askill"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    skills._invalidate_skills_list_cache()
    return home, proj, fake_bin


def test_skills_list_cache_hits_and_isolates_caller_mutations_and_skips_errors(monkeypatch, tmp_path):
    """Repeated list_skills calls skip respawning askill, isolate mutations, and never cache ok=False."""
    if os.name != "posix":
        pytest.skip("POSIX stat-validated skills cache only")
    home, proj, fake_bin = _setup_isolated_env(monkeypatch, tmp_path)
    demo_dir = home / ".agents" / "skills" / "demo"
    demo_dir.mkdir(parents=True)
    (demo_dir / "SKILL.md").write_text("---\nname: demo\ndescription: v1\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)

    stub = _SubprocessStub(
        [
            {"ok": False, "error": {"code": "transient", "message": "temporary failure"}},
            {
                "ok": True,
                "summary": {"global": 1, "project": 0},
                "skills": [{"name": "demo", "scope": "global", "agents": [{"id": "codex", "name": "Codex"}]}],
            },
        ]
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", stub)

    # Error response must not be cached.
    err_out = _run(skills.list_skills(str(fake_bin), scope="global"))
    assert err_out["ok"] is False
    assert len(stub.calls) == 1

    # First ok=True populates cache; second hits cache without respawning askill.
    out1 = _run(skills.list_skills(str(fake_bin), scope="global"))
    assert out1["ok"] is True
    assert len(stub.calls) == 2

    # Mutate returned payload to verify cache returns deep copies.
    out1["skills"].append({"name": "tampered"})
    out2 = _run(skills.list_skills(str(fake_bin), scope="global"))
    assert len(stub.calls) == 2
    assert [row["name"] for row in out2["skills"]] == ["demo"]

    # Unrelated writes in HOME or project root must not falsely invalidate the cache.
    unrelated_home = home / ".avibe" / "logs"
    unrelated_home.mkdir(parents=True)
    (unrelated_home / "vibe_remote.log").write_text("tick\n", encoding="utf-8")
    (proj / "README.md").write_text("hello\n", encoding="utf-8")
    out3 = _run(skills.list_skills(str(fake_bin), scope="global"))
    assert len(stub.calls) == 2
    assert [row["name"] for row in out3["skills"]] == ["demo"]


def test_skills_list_cache_invalidates_on_disk_changes_and_mutations(monkeypatch, tmp_path):
    """Any SKILL.md edit, skill add/remove, agent link change, lockfile edit, or API mutation invalidates immediately."""
    if os.name != "posix":
        pytest.skip("POSIX stat-validated skills cache only")
    home, proj, fake_bin = _setup_isolated_env(monkeypatch, tmp_path)

    demo_dir = home / ".agents" / "skills" / "demo"
    demo_dir.mkdir(parents=True)
    skill_md = demo_dir / "SKILL.md"
    skill_md.write_text("---\nname: demo\ndescription: v1\n---\n", encoding="utf-8")
    (home / ".agents" / ".skill-lock.json").write_text('{"skills":{}}', encoding="utf-8")
    (home / ".codex" / "skills").mkdir(parents=True)
    os.symlink(demo_dir, home / ".codex" / "skills" / "demo")

    proj_skill_dir = proj / ".agents" / "skills" / "local-skill"
    proj_skill_dir.mkdir(parents=True)
    proj_skill_md = proj_skill_dir / "SKILL.md"
    proj_skill_md.write_text("---\nname: local-skill\ndescription: p1\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)

    call_counter = {"n": 0}

    async def _counting_exec(*cmd, cwd=None, env=None, stdin=None, stdout=None, stderr=None):
        call_counter["n"] += 1
        args = list(cmd[1:])
        if args and args[0] == "add":
            return _FakeProc({"ok": True, "action": "install", "summary": {"skills": 1}, "results": [{"skill": "demo", "success": True}]})
        return _FakeProc(
            {
                "ok": True,
                "generation": call_counter["n"],
                "summary": {"global": 1, "project": 1},
                "skills": [{"name": "demo", "scope": "global", "agents": [{"id": "codex", "name": "Codex"}]}],
            }
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _counting_exec)

    # Prime cache for scope=all in proj.
    r0 = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert r0["generation"] == 1
    assert _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))["generation"] == 1

    # 1. Editing global SKILL.md busts cache.
    skill_md.write_text("---\nname: demo\ndescription: v2\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    r1 = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert r1["generation"] == 2
    assert _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))["generation"] == 2

    # 2. Editing .skill-lock.json busts cache.
    (home / ".agents" / ".skill-lock.json").write_text('{"skills":{"demo":{"version":"1.2"}}}', encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    r2 = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert r2["generation"] == 3

    # 3. Creating a new third-party agent skills dir busts cache.
    (home / ".trae" / "skills").mkdir(parents=True)
    os.symlink(demo_dir, home / ".trae" / "skills" / "demo")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    r3 = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert r3["generation"] == 4

    # 4. Editing project SKILL.md busts cache.
    proj_skill_md.write_text("---\nname: local-skill\ndescription: p2\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    r4 = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert r4["generation"] == 5

    # 5. API mutation (add_skill) explicitly invalidates cache even without disk change.
    _run(skills.add_skill(str(fake_bin), "gh:owner/repo", scope="global"))
    r5 = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert r5["generation"] > r4["generation"]


def test_skills_list_cache_preserves_per_caller_authorization(monkeypatch, tmp_path):
    """Warm askill list cache must still enforce per-caller authorization and never leak to unauthorized callers."""
    if os.name != "posix":
        pytest.skip("POSIX stat-validated skills cache only")
    home, proj, fake_bin = _setup_isolated_env(monkeypatch, tmp_path)
    demo_dir = home / ".agents" / "skills" / "global-skill"
    demo_dir.mkdir(parents=True)
    (demo_dir / "SKILL.md").write_text("---\nname: global-skill\n---\n", encoding="utf-8")
    proj_skill_dir = proj / ".agents" / "skills" / "proj-skill"
    proj_skill_dir.mkdir(parents=True)
    (proj_skill_dir / "SKILL.md").write_text("---\nname: proj-skill\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)

    engine = create_sqlite_engine(tmp_path / "skills_cache_acl.sqlite")
    metadata.create_all(engine)
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: engine)

    try:
        with engine.begin() as conn:
            project = projects_service.create_project(conn, str(proj))

        stub = _SubprocessStub(
            [
                {
                    "ok": True,
                    "summary": {"global": 1, "project": 1},
                    "skills": [
                        {
                            "name": "global-skill",
                            "scope": "global",
                            "path": str(demo_dir),
                            "agents": [{"id": "codex", "name": "Codex"}],
                        },
                        {
                            "name": "proj-skill",
                            "scope": "project",
                            "path": str(proj_skill_dir),
                            "agents": [{"id": "codex", "name": "Codex"}],
                        },
                    ],
                }
            ]
        )
        monkeypatch.setattr(asyncio, "create_subprocess_exec", stub)

        owner_ctx = resource_access_service.ResourceUserContext(
            subject="owner-1",
            email="owner-1@example.com",
            organization_id="org-1",
            organization_member_id="mem-owner",
            organization_role="owner",
            instance_role="owner",
            instance_access_source="owner",
            is_remote=True,
        )
        member_ctx = resource_access_service.ResourceUserContext(
            subject="member-2",
            email="member-2@example.com",
            organization_id="org-1",
            organization_member_id="mem-2",
            organization_role="member",
            instance_role="member",
            instance_access_source="organization_group",
            is_remote=True,
        )
        viewer_ctx = resource_access_service.ResourceUserContext(
            subject="viewer-1",
            email="viewer-1@example.com",
            organization_id="org-1",
            organization_member_id="mem-3",
            organization_role="member",
            instance_role="viewer",
            instance_access_source="organization_group",
            is_remote=True,
        )

        # Instance owner primes the cache; authorized member reuses it (1 spawn total).
        owner_res = _run(
            skills.list_skills(
                str(fake_bin),
                scope="all",
                project_dir=str(proj),
                project_id=project["id"],
                user_context=owner_ctx,
            )
        )
        member_res = _run(
            skills.list_skills(
                str(fake_bin),
                scope="all",
                project_dir=str(proj),
                project_id=project["id"],
                user_context=member_ctx,
            )
        )
        # Instance viewer is still rejected even when the cache is warm.
        with pytest.raises(skills.SkillAccessError):
            _run(
                skills.list_skills(
                    str(fake_bin),
                    scope="all",
                    project_dir=str(proj),
                    project_id=project["id"],
                    user_context=viewer_ctx,
                )
            )

        assert len(stub.calls) == 1
        assert [s["name"] for s in owner_res["skills"]] == ["global-skill", "proj-skill"]
        assert [s["name"] for s in member_res["skills"]] == ["global-skill", "proj-skill"]
    finally:
        engine.dispose()
