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
    # Use the same cache fixtures for supervised project commands.
    async def project_command(cmd, cwd, timeout, *, writes):
        return await (await asyncio.create_subprocess_exec(*cmd, cwd=cwd)).communicate()

    monkeypatch.setattr(skills, '_project_command', project_command)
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

    # 5. Editing or deleting SKILL.md inside an agent-local (--copy) skill directory,
    # an env-configured agent skill directory, or a project agent-local directory
    # busts cache even though the parent skills/ directory mtime does not change.
    copied_dir = home / ".claude" / "skills" / "copied-skill"
    copied_dir.mkdir(parents=True)
    copied_md = copied_dir / "SKILL.md"
    copied_md.write_text("---\nname: copied-skill\ndescription: c1\n---\n", encoding="utf-8")

    codex_home = tmp_path / "custom-codex"
    codex_skill_dir = codex_home / "skills" / "codex-copy"
    codex_skill_dir.mkdir(parents=True)
    codex_md = codex_skill_dir / "SKILL.md"
    codex_md.write_text("---\nname: codex-copy\ndescription: x1\n---\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    proj_claude_dir = proj / ".claude" / "skills" / "proj-copy"
    proj_claude_dir.mkdir(parents=True)
    proj_claude_md = proj_claude_dir / "SKILL.md"
    proj_claude_md.write_text("---\nname: proj-copy\ndescription: pc1\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)

    r_agent_base = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))["generation"] == r_agent_base["generation"]

    # Edit ~/.claude/skills/copied-skill/SKILL.md in place.
    copied_md.write_text("---\nname: copied-skill\ndescription: c2\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    r_after_claude_edit = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert r_after_claude_edit["generation"] == r_agent_base["generation"] + 1

    # Delete ~/.claude/skills/copied-skill/SKILL.md (parent ~/.claude/skills untouched).
    copied_md.unlink()
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    r_after_claude_del = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert r_after_claude_del["generation"] == r_after_claude_edit["generation"] + 1

    # Edit $CODEX_HOME/skills/codex-copy/SKILL.md in place.
    codex_md.write_text("---\nname: codex-copy\ndescription: x2\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    r_after_codex_edit = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert r_after_codex_edit["generation"] == r_after_claude_del["generation"] + 1

    # Edit <proj>/.claude/skills/proj-copy/SKILL.md in place.
    proj_claude_md.write_text("---\nname: proj-copy\ndescription: pc2\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    r_after_proj_claude_edit = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert r_after_proj_claude_edit["generation"] == r_after_codex_edit["generation"] + 1

    # 6. API mutation (add_skill) explicitly invalidates cache even without disk change.
    _run(skills.add_skill(str(fake_bin), "gh:owner/repo", scope="global"))
    r_after_add = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))
    assert r_after_add["generation"] > r_after_proj_claude_edit["generation"]


def test_skills_list_cache_covers_non_standard_agent_dirs_detection_dirs_and_symlink_targets(monkeypatch, tmp_path):
    """P1-1 & P2-1: antigravity global_skills, windsurf/pi/augment/openclaw dirs, detection dirs, and symlink target appearance bust cache."""
    if os.name != "posix":
        pytest.skip("POSIX stat-validated skills cache only")
    home, proj, fake_bin = _setup_isolated_env(monkeypatch, tmp_path)

    # Pre-create a broken symlink in ~/.codex/skills pointing to a not-yet-existing target (P2-1).
    external_target = tmp_path / "external-skill-target"
    (home / ".codex" / "skills").mkdir(parents=True)
    os.symlink(external_target, home / ".codex" / "skills" / "ext-link")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)

    call_counter = {"n": 0}

    async def _counting_exec(*cmd, cwd=None, env=None, stdin=None, stdout=None, stderr=None):
        call_counter["n"] += 1
        return _FakeProc({"ok": True, "generation": call_counter["n"], "skills": [], "summary": {"global": 0, "project": 0}})

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _counting_exec)

    gen = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))["generation"]
    assert gen == 1
    assert _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))["generation"] == 1

    # 1. Antigravity global_skills (not antigravity/skills).
    ag_dir = home / ".gemini" / "antigravity" / "global_skills" / "ag-skill"
    ag_dir.mkdir(parents=True)
    (ag_dir / "SKILL.md").write_text("---\nname: ag-skill\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    gen = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))["generation"]
    assert gen == 2

    # 2. Windsurf ~/.codeium/windsurf/skills.
    ws_dir = home / ".codeium" / "windsurf" / "skills" / "ws-skill"
    ws_dir.mkdir(parents=True)
    (ws_dir / "SKILL.md").write_text("---\nname: ws-skill\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    gen = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))["generation"]
    assert gen == 3

    # 3. Parent agent detection directory creation (~/.kimi).
    (home / ".kimi").mkdir()
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    gen = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))["generation"]
    assert gen == 4

    # 4. Project-scope openclaw (proj/skills) and augment (proj/.augment/rules).
    oc_dir = proj / "skills" / "oc-skill"
    oc_dir.mkdir(parents=True)
    (oc_dir / "SKILL.md").write_text("---\nname: oc-skill\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    gen = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))["generation"]
    assert gen == 5

    aug_dir = proj / ".augment" / "rules" / "aug-skill"
    aug_dir.mkdir(parents=True)
    (aug_dir / "SKILL.md").write_text("---\nname: aug-skill\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    gen = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))["generation"]
    assert gen == 6

    # 5. P2-1: External symlink target appears without modifying ~/.codex/skills directory itself.
    external_target.mkdir()
    (external_target / "SKILL.md").write_text("---\nname: ext-link\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)
    gen = _run(skills.list_skills(str(fake_bin), scope="all", project_dir=str(proj)))["generation"]
    assert gen == 7


def test_skills_list_cache_epoch_blocks_stale_inflight_list_and_invalidates_on_timeout(monkeypatch, tmp_path):
    """P1-2: In-flight list cannot repopulate stale data across a concurrent mutation, and timed-out mutations invalidate."""
    if os.name != "posix":
        pytest.skip("POSIX stat-validated skills cache only")
    home, _proj, fake_bin = _setup_isolated_env(monkeypatch, tmp_path)
    demo_dir = home / ".agents" / "skills" / "demo"
    demo_dir.mkdir(parents=True)
    (demo_dir / "SKILL.md").write_text("---\nname: demo\n---\n", encoding="utf-8")
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)

    async def _scenario() -> None:
        list_started = asyncio.Event()
        release_list = asyncio.Event()
        list_calls = 0

        class _GateProc:
            def __init__(self, payload: dict, *, gated: bool = False, hang: bool = False) -> None:
                self._payload = payload
                self._gated = gated
                self._hang = hang
                self.killed = False

            async def communicate(self):
                if self._hang:
                    if self.killed:
                        return b"", b""
                    await asyncio.sleep(10)
                if self._gated:
                    list_started.set()
                    await release_list.wait()
                return json.dumps(self._payload).encode("utf-8"), b""

            def kill(self) -> None:
                self.killed = True

        async def _exec(*cmd, cwd=None, env=None, stdin=None, stdout=None, stderr=None):
            nonlocal list_calls
            args = list(cmd[1:])
            if args and args[0] == "list":
                list_calls += 1
                if list_calls == 1:
                    return _GateProc({"ok": True, "generation": 1, "skills": []}, gated=True)
                return _GateProc({"ok": True, "generation": list_calls, "skills": []})
            if args and args[0] == "add":
                return _GateProc(
                    {"ok": True, "action": "install", "summary": {"skills": 1}, "results": [{"skill": "demo", "success": True}]}
                )
            if args and args[0] == "update":
                return _GateProc({}, hang=True)
            raise AssertionError(f"unexpected args: {args}")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _exec)

        # 1. Start slow list; while in-flight, run add_skill; verify slow list does NOT populate cache.
        slow_list = asyncio.create_task(skills.list_skills(str(fake_bin), scope="global"))
        await list_started.wait()
        await skills.add_skill(str(fake_bin), "gh:owner/repo", scope="global")
        release_list.set()
        stale_result = await slow_list
        assert stale_result["generation"] == 1

        # Next list must miss cache and respawn askill (generation == 2).
        fresh = await skills.list_skills(str(fake_bin), scope="global")
        assert fresh["generation"] == 2
        # Confirm generation 2 is now cached.
        cached = await skills.list_skills(str(fake_bin), scope="global")
        assert cached["generation"] == 2

        # 2. Timed-out mutation must still invalidate the cache in its finally block.
        orig_timeout = skills.DEFAULT_TIMEOUT
        monkeypatch.setattr(skills, "DEFAULT_TIMEOUT", 0.02)
        try:
            with pytest.raises(skills.SkillsError) as exc_info:
                await skills._run_askill(str(fake_bin), ["update", "demo", "-g", "-y"], timeout=0.02)
            assert exc_info.value.code == "askill_timeout"
        finally:
            monkeypatch.setattr(skills, "DEFAULT_TIMEOUT", orig_timeout)

        # Next list must miss cache and respawn askill (generation == 3).
        after_timeout = await skills.list_skills(str(fake_bin), scope="global")
        assert after_timeout["generation"] == 3

    _run(_scenario())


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
