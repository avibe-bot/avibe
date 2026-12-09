"""Focused unit tests for Windows Desktop bundled runtime device-ready CI proof."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import yaml

import pytest

from scripts import windows_desktop_bundle_proof as proof
from tests.e2e import windows_desktop_bundle_device_ready as runner
from tests.fixtures import released_desktop_device_seed as seed
from tests.fixtures.registry_positions import installed_head

ROOT = Path(__file__).resolve().parents[1]


class FakeGitHubApi:
    def __init__(self, responses: dict[tuple[str, tuple[tuple[str, str], ...]], object]) -> None:
        self.responses = responses

    def get(self, endpoint: str, *, query: dict[str, object] | None = None) -> object:
        key = (endpoint, tuple(sorted((k, str(v)) for k, v in (query or {}).items())))
        if key in self.responses:
            return self.responses[key]
        plain = (endpoint, ())
        if plain in self.responses:
            return self.responses[plain]
        raise RuntimeError(f"Unmocked endpoint: {endpoint} query={query}")


def _write_desktop_package(
    directory: Path,
    *,
    version: str,
    source_sha: str,
    tag: str | None = None,
    installer_bytes: bytes = b"MZ-installer-bytes",
    tamper_installer: bool = False,
    final_updater: bool = False,
) -> dict[str, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    prefix = f"Avibe_{version}_x86_64-pc-windows-msvc"
    installer = directory / f"{prefix}.exe"
    manifest = directory / f"{prefix}.runtime-manifest.json"
    source = directory / f"{prefix}.SOURCE.json"
    signature = directory / f"{prefix}.SIGNATURE"
    sums = directory / f"{prefix}.SHA256SUMS"

    installer.write_bytes(installer_bytes)
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "runtime_version": version,
                "os": "windows",
                "arch": "x86_64",
                "archive": "runtime.zip",
                "archive_sha256": "a" * 64,
                "archive_size": 100,
                "unpacked_size": 200,
                "entry_count": 3,
                "tree_sha256": "b" * 64,
                "python_entrypoint": "python/python.exe",
                "node_entrypoint": "tools/bin/node.exe",
                "npm_entrypoint": "tools/node_modules/npm/bin/npm-cli.js",
            }
        ),
        encoding="utf-8",
    )
    resolved_tag = (f"gh-v{version.replace('-rc.', 'rc')}" if "-rc." in version else "") if tag is None else tag
    source.write_text(
        json.dumps(
            {
                "schema_version": 5,
                "tag": resolved_tag,
                "source_sha": source_sha,
                "version": version,
                "target": "x86_64-pc-windows-msvc",
                "package_version": version.replace("-rc.", "rc"),
            }
        ),
        encoding="utf-8",
    )
    signature.write_text("installer-unsigned\n", encoding="utf-8")

    lines = []
    entries = [installer, manifest, source, signature]
    if final_updater:
        Path(str(sums) + '.sig').write_text('fixture')  # CI bundle proof checks hashes only.
        for suffix in ('.json', '.json.sig'):
            path = directory / ('desktop-update-x86_64-pc-windows-msvc' + suffix)
            path.write_text('final updater bytes' + suffix)
            entries.append(path)
    for path in sorted(entries, key=lambda p: p.name):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.name}\n")
    sums.write_text("".join(lines), encoding="utf-8")

    if tamper_installer:
        installer.write_bytes(installer_bytes + b"tampered")

    return {"installer": installer, "manifest": manifest, "source": source, "signature": signature, "sums": sums}


def _write_lint_wheel(
    directory: Path,
    *,
    producer_commit: str,
    tree_sha: str,
    wheel_bytes: bytes = b"PK\x03\x04wheel",
    tamper_digest: bool = False,
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    wheel = directory / "avibe_os-3.2.12-py3-none-any.whl"
    wheel.write_bytes(wheel_bytes)
    digest = hashlib.sha256(wheel_bytes).hexdigest()
    if tamper_digest:
        digest = "0" * 64
    (directory / "producer-commit.txt").write_text(producer_commit + "\n", encoding="utf-8")
    (directory / "producer-tree.txt").write_text(tree_sha + "\n", encoding="utf-8")
    (directory / "wheel.sha256").write_text(f"{digest}  {wheel.name}\n", encoding="utf-8")


def test_select_matches_release_package_by_exact_tree_and_refuses_substitution():
    repo = "avibe-bot/avibe"
    rc_commit = "1" * 40
    master_commit = "2" * 40
    same_tree_commit = "3" * 40
    rc_tree = "a" * 40
    master_tree = "b" * 40

    api = FakeGitHubApi(
        {
            ("actions/workflows/desktop-package.yml", ()): {"id": 10},
            ("actions/workflows/desktop-release.yml", ()): {"id": 20},
            ("actions/workflows/lint.yml", ()): {"id": 30},
            ("actions/workflows/10/runs", (("branch", "master"), ("per_page", "15"), ("status", "completed"))): {
                "workflow_runs": []
            },
            ("actions/workflows/20/runs", (("branch", "master"), ("per_page", "15"), ("status", "completed"))): {
                "workflow_runs": [
                    {
                        "id": 900,
                        "workflow_id": 20,
                        "run_attempt": 1,
                        "status": "completed",
                        "conclusion": "success",
                        "event": "workflow_dispatch",
                        "head_branch": "master",
                        "head_sha": "9" * 40,
                        "head_repository": {"full_name": repo},
                    }
                ]
            },
            ("actions/runs/900/artifacts", (("per_page", "100"),)): {
                "artifacts": [
                    {
                        "id": 5001,
                        "name": "avibe-desktop-3.2.12-rc.1-x86_64-pc-windows-msvc",
                        "expired": False,
                        "created_at": "2026-12-04T14:02:00Z",
                    },
                    {
                        "id": 5002,
                        "name": "avibe-desktop-unsigned-3.2.12-rc.1-x86_64-pc-windows-msvc",
                        "expired": False,
                        "created_at": "2026-12-04T13:55:00Z",
                    },
                ]
            },
            ("actions/runs/900/attempts/1/jobs", (("per_page", "100"),)): {
                "jobs": [
                    {
                        "name": "finalize-inner-windows",
                        "conclusion": "success",
                        "started_at": "2026-12-04T14:00:00Z",
                        "completed_at": "2026-12-04T14:05:00Z",
                    }
                ]
            },
            ("git/ref/tags/gh-v3.2.12rc1", ()): {"object": {"type": "tag", "sha": "8" * 40}},
            ("git/tags/" + "8" * 40, ()): {"object": {"type": "commit", "sha": rc_commit}},
            (f"git/commits/{rc_commit}", ()): {"sha": rc_commit, "tree": {"sha": rc_tree}},
            (f"git/commits/{same_tree_commit}", ()): {"sha": same_tree_commit, "tree": {"sha": rc_tree}},
            (f"git/commits/{master_commit}", ()): {"sha": master_commit, "tree": {"sha": master_tree}},
            ("commits", (("per_page", "20"), ("sha", "master"))): [{"sha": master_commit}, {"sha": rc_commit}],
            (
                "actions/workflows/30/runs",
                (("branch", "master"), ("event", "push"), ("head_sha", master_commit), ("per_page", "100"), ("status", "completed")),
            ): {
                "workflow_runs": [
                    {
                        "id": 910,
                        "workflow_id": 30,
                        "run_attempt": 1,
                        "status": "completed",
                        "event": "push",
                        "head_branch": "master",
                        "head_sha": master_commit,
                        "head_repository": {"full_name": repo},
                    }
                ]
            },
            ("actions/runs/910/attempts/1/jobs", (("per_page", "100"),)): {
                "jobs": [
                    {
                        "name": "build-linux-artifacts",
                        "conclusion": "success",
                        "started_at": "2026-12-05T06:47:00Z",
                        "completed_at": "2026-12-05T06:50:00Z",
                    }
                ]
            },
            ("actions/runs/910/artifacts", (("name", "vibe-wheel-linux"), ("per_page", "100"))): {
                "artifacts": [
                    {
                        "id": 7001,
                        "name": "vibe-wheel-linux",
                        "expired": False,
                        "created_at": "2026-12-05T06:49:00Z",
                    }
                ]
            },
            ("actions/runs/910/artifacts", (("name", "vibe-wheel-linux-provenance"), ("per_page", "100"))): {
                "artifacts": [
                    {
                        "id": 7002,
                        "name": "vibe-wheel-linux-provenance",
                        "expired": False,
                        "created_at": "2026-12-05T06:49:01Z",
                    }
                ]
            },
        }
    )

    exact = proof.select(api, repo, same_tree_commit, overlay=False)
    assert exact == {
        "package_commit": rc_commit,
        "package_tag": "gh-v3.2.12rc1",
        "package_run": "900",
        "package_artifact": "5001",
        "package_name": "avibe-desktop-3.2.12-rc.1-x86_64-pc-windows-msvc",
        "commit": same_tree_commit,
        "wheel_run": "",
        "wheel_artifact": "",
        "wheel_source": "",
        "overlay": "false",
    }

    # Dispatch without overlay never substitutes another tree.
    assert proof.select(api, repo, master_commit, overlay=False) is None

    # Nightly schedule overlays master's newest lint wheel onto the newest released Desktop package.
    scheduled = proof.select(api, repo, "", overlay=False)
    assert scheduled == {
        "package_commit": rc_commit,
        "package_tag": "gh-v3.2.12rc1",
        "package_run": "900",
        "package_artifact": "5001",
        "package_name": "avibe-desktop-3.2.12-rc.1-x86_64-pc-windows-msvc",
        "commit": master_commit,
        "wheel_run": "910",
        "wheel_artifact": "7001,7002",
        "wheel_source": "master",
        "overlay": "true",
    }


def test_select_overlay_pairs_newest_package_with_requested_commit_wheel():
    repo = "avibe-bot/avibe"
    master_pkg = "1" * 40
    pr_head = "4" * 40

    api = FakeGitHubApi(
        {
            ("actions/workflows/desktop-package.yml", ()): {"id": 10},
            ("actions/workflows/desktop-release.yml", ()): {"id": 20},
            ("actions/workflows/lint.yml", ()): {"id": 30},
            ("actions/workflows/10/runs", (("branch", "master"), ("per_page", "15"), ("status", "completed"))): {
                "workflow_runs": [
                    {
                        "id": 700,
                        "workflow_id": 10,
                        "run_attempt": 1,
                        "status": "completed",
                        "conclusion": "success",
                        "event": "workflow_dispatch",
                        "head_branch": "master",
                        "head_sha": master_pkg,
                        "head_repository": {"full_name": repo},
                    }
                ]
            },
            ("actions/workflows/20/runs", (("branch", "master"), ("per_page", "15"), ("status", "completed"))): {
                "workflow_runs": []
            },
            ("actions/runs/700/artifacts", (("per_page", "100"),)): {
                "artifacts": [
                    {
                        "id": 4001,
                        "name": "avibe-desktop-0.0.0-x86_64-pc-windows-msvc",
                        "expired": False,
                        "created_at": "2026-12-05T05:10:00Z",
                    }
                ]
            },
            ("actions/runs/700/attempts/1/jobs", (("per_page", "100"),)): {
                "jobs": [
                    {
                        "name": "x86_64-pc-windows-msvc",
                        "conclusion": "success",
                        "started_at": "2026-12-05T05:00:00Z",
                        "completed_at": "2026-12-05T05:15:00Z",
                    }
                ]
            },
            ("actions/workflows/30/runs", (("head_sha", pr_head), ("per_page", "100"), ("status", "completed"))): {
                "workflow_runs": [
                    {
                        "id": 800,
                        "workflow_id": 30,
                        "run_attempt": 1,
                        "status": "completed",
                        "event": "pull_request",
                        "head_branch": "fix/device-storage-service-first",
                        "head_sha": pr_head,
                        "head_repository": {"full_name": repo},
                    }
                ]
            },
            ("actions/runs/800/attempts/1/jobs", (("per_page", "100"),)): {
                "jobs": [
                    {
                        "name": "build-linux-artifacts",
                        "conclusion": "success",
                        "started_at": "2026-12-05T06:47:00Z",
                        "completed_at": "2026-12-05T06:50:00Z",
                    }
                ]
            },
            ("actions/runs/800/artifacts", (("name", "vibe-wheel-linux"), ("per_page", "100"))): {
                "artifacts": [
                    {
                        "id": 6001,
                        "name": "vibe-wheel-linux",
                        "expired": False,
                        "created_at": "2026-12-05T06:49:00Z",
                    }
                ]
            },
            ("actions/runs/800/artifacts", (("name", "vibe-wheel-linux-provenance"), ("per_page", "100"))): {
                "artifacts": [
                    {
                        "id": 6002,
                        "name": "vibe-wheel-linux-provenance",
                        "expired": False,
                        "created_at": "2026-12-05T06:49:01Z",
                    }
                ]
            },
        }
    )

    selected = proof.select(api, repo, pr_head, overlay=True)
    assert selected == {
        "package_commit": master_pkg,
        "package_tag": "",
        "package_run": "700",
        "package_artifact": "4001",
        "package_name": "avibe-desktop-0.0.0-x86_64-pc-windows-msvc",
        "commit": pr_head,
        "wheel_run": "800",
        "wheel_artifact": "6001,6002",
        "wheel_source": "requested",
        "overlay": "true",
    }


def test_verify_truthful_labels_and_unmodified_vs_overlay(tmp_path):
    rc_commit = "1" * 40
    master_commit = "2" * 40
    pr_head = "3" * 40
    merge_base = "4" * 40
    merge_commit = "5" * 40
    rc_tree = "a" * 40
    master_tree = "b" * 40
    pr_tree = "c" * 40
    merge_tree = "d" * 40

    api = FakeGitHubApi(
        {
            (f"git/commits/{rc_commit}", ()): {"sha": rc_commit, "tree": {"sha": rc_tree}},
            (f"git/commits/{master_commit}", ()): {"sha": master_commit, "tree": {"sha": master_tree}},
            (f"git/commits/{pr_head}", ()): {"sha": pr_head, "tree": {"sha": pr_tree}},
            (f"git/commits/{merge_commit}", ()): {
                "sha": merge_commit,
                "tree": {"sha": merge_tree},
                "parents": [{"sha": merge_base}, {"sha": pr_head}],
            },
        }
    )

    # Release tag package names the tag truthfully (never "master").
    rc_dir = tmp_path / "rc-pkg"
    _write_desktop_package(rc_dir, version="3.2.12-rc.1", source_sha=rc_commit, final_updater=True)
    unmodified = proof.verify(api, rc_commit, rc_commit, rc_dir, overlay=False)
    assert unmodified["banner"] == f"bundle of gh-v3.2.12rc1 {rc_commit}, unmodified"

    # Non-tag manual master package names "master".
    master_pkg_dir = tmp_path / "master-pkg"
    _write_desktop_package(master_pkg_dir, version="0.0.0", source_sha=master_commit, tag="")
    unmodified_master = proof.verify(api, master_commit, master_commit, master_pkg_dir, overlay=False)
    assert unmodified_master["banner"] == f"bundle of master {master_commit}, unmodified"

    # Nightly overlay with master's identical-tree wheel.
    master_wheel_dir = tmp_path / "master-wheel"
    _write_lint_wheel(master_wheel_dir, producer_commit=master_commit, tree_sha=master_tree)
    nightly = proof.verify(
        api, rc_commit, master_commit, rc_dir, overlay=True, wheel_dir=master_wheel_dir, wheel_source="master"
    )
    assert nightly["banner"] == f"bundle of gh-v3.2.12rc1 {rc_commit} + wheel of master {master_commit}"

    # Overlay with a two-parent PR merge commit names both parents plainly.
    pr_wheel_dir = tmp_path / "pr-wheel"
    _write_lint_wheel(pr_wheel_dir, producer_commit=merge_commit, tree_sha=merge_tree)
    pr_overlay = proof.verify(api, rc_commit, pr_head, rc_dir, overlay=True, wheel_dir=pr_wheel_dir)
    assert pr_overlay["banner"] == (
        f"bundle of gh-v3.2.12rc1 {rc_commit} + wheel of merge of {pr_head} onto {merge_base}"
    )

    # Unmodified mode refuses mismatched tree (even for a merge commit).
    with pytest.raises(RuntimeError, match="same source tree"):
        proof.verify(api, rc_commit, pr_head, rc_dir, overlay=False)

    (rc_dir / 'desktop-update-x86_64-pc-windows-msvc.json.sig').write_bytes(b'changed')
    with pytest.raises(RuntimeError, match='digest mismatch'):
        proof.verify(api, rc_commit, rc_commit, rc_dir)

    # Tampered Desktop installer is refused.
    bad_dir = tmp_path / "tampered"
    _write_desktop_package(bad_dir, version="3.2.12-rc.1", source_sha=rc_commit, tamper_installer=True)
    with pytest.raises(RuntimeError, match="digest mismatch"):
        proof.verify(api, rc_commit, rc_commit, bad_dir, overlay=False)


@pytest.mark.parametrize(
    ("case", "parents", "recorded_tree", "tamper_digest", "error_pattern"),
    [
        (
            "wrong_second_parent",
            [{"sha": "4" * 40}, {"sha": "9" * 40}],
            "d" * 40,
            False,
            "second parent",
        ),
        (
            "three_parents",
            [{"sha": "4" * 40}, {"sha": "3" * 40}, {"sha": "8" * 40}],
            "d" * 40,
            False,
            "two-parent merge",
        ),
        (
            "tree_mismatch",
            [{"sha": "4" * 40}, {"sha": "3" * 40}],
            "e" * 40,
            False,
            "does not match producer-tree.txt",
        ),
        (
            "digest_mismatch",
            [{"sha": "4" * 40}, {"sha": "3" * 40}],
            "d" * 40,
            True,
            "producer digest",
        ),
    ],
)
def test_overlay_wheel_refusals(tmp_path, case, parents, recorded_tree, tamper_digest, error_pattern):
    rc_commit = "1" * 40
    pr_head = "3" * 40
    producer = "5" * 40
    api = FakeGitHubApi(
        {
            (f"git/commits/{rc_commit}", ()): {"sha": rc_commit, "tree": {"sha": "a" * 40}},
            (f"git/commits/{pr_head}", ()): {"sha": pr_head, "tree": {"sha": "c" * 40}},
            (f"git/commits/{producer}", ()): {
                "sha": producer,
                "tree": {"sha": "d" * 40},
                "parents": parents,
            },
        }
    )
    rc_dir = tmp_path / f"pkg-{case}"
    _write_desktop_package(rc_dir, version="3.2.12-rc.1", source_sha=rc_commit)
    wheel_dir = tmp_path / f"wheel-{case}"
    _write_lint_wheel(wheel_dir, producer_commit=producer, tree_sha=recorded_tree, tamper_digest=tamper_digest)

    with pytest.raises(RuntimeError, match=error_pattern):
        proof.verify(api, rc_commit, pr_head, rc_dir, overlay=True, wheel_dir=wheel_dir)


def test_schedule_missing_package_ends_not_run_with_success(tmp_path, monkeypatch, capsys):
    summary = tmp_path / "summary.md"
    output = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_REPOSITORY", "avibe-bot/avibe")
    monkeypatch.setenv("GH_TOKEN", "fixture")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("REQUESTED_COMMIT", "")
    monkeypatch.setenv("OVERLAY_WHEEL", "false")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(proof, "select", lambda *args, **kwargs: None)
    monkeypatch.setattr(proof.sys, "argv", ["windows_desktop_bundle_proof.py", "select"])

    proof.main()
    stdout_lines = capsys.readouterr().out.splitlines()
    assert stdout_lines and stdout_lines[0] == proof.NOT_RUN_NOTICE
    assert "NOT RUN: no package for this tree" in stdout_lines[0]
    assert "did NOT RUN" in stdout_lines[0] and "not a pass" in stdout_lines[0]
    summary_text = summary.read_text(encoding="utf-8")
    assert proof.NOT_RUN_NOTICE in summary_text
    assert not output.exists()


def test_desktop_bundle_layout_env_and_command_lines(tmp_path):
    rt = tmp_path / "runtime" / "3.2.12rc1" / ("a" * 16)
    (rt / "python" / "Lib" / "site-packages").mkdir(parents=True)
    (rt / "tools" / "bin").mkdir(parents=True)
    (rt / "tools" / "node_modules" / "npm" / "bin").mkdir(parents=True)
    (rt / "bin").mkdir(parents=True)
    (rt / "python" / "python.exe").write_bytes(b"stub")
    (rt / "tools" / "bin" / "node.exe").write_bytes(b"stub")
    (rt / "tools" / "node_modules" / "npm" / "bin" / "npm-cli.js").write_text("", encoding="utf-8")
    (rt / ".avibe-runtime.json").write_text(
        json.dumps(
            {
                "archive_sha256": "a" * 64,
                "runtime_version": "3.2.12rc1",
                "python_entrypoint": "python/python.exe",
                "node_entrypoint": "tools/bin/node.exe",
                "npm_entrypoint": "tools/node_modules/npm/bin/npm-cli.js",
            }
        ),
        encoding="utf-8",
    )

    bundle = runner.load_bundled_runtime(rt)
    assert bundle["runtime_id"] == "a" * 64
    assert bundle["python"].name == "python.exe"

    env = runner.desktop_shell_env(
        bundle,
        backends_root=tmp_path / "backends",
        avibe_home=tmp_path / "avibe-home",
        sandbox_home=tmp_path / "sandbox",
        base_env={"PATH": "/usr/bin", "PYTHONPATH": "/evil", "PYTHONHOME": "/bad", "KEEP": "1"},
    )
    assert "PYTHONPATH" not in env and "PYTHONHOME" not in env
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["AVIBE_DESKTOP_SHELL"] == "1"
    assert env["AVIBE_DESKTOP_MANAGED_RUNTIME"] == "1"
    assert env["AVIBE_DESKTOP_RUNTIME_ID"] == "a" * 64
    assert env["AVIBE_DESKTOP_RUNTIME_ROOT"] == str(rt.resolve())
    assert env["PATH"].startswith(str(rt.resolve() / "bin"))
    assert env["KEEP"] == "1"

    assert runner.desktop_start_argv(bundle["python"]) == [
        str(bundle["python"]),
        "-I",
        "-B",
        "-m",
        "vibe",
        "start",
        "--no-open-browser",
        "--desktop-receipt",
        "--desktop-receipt-version",
        "3",
        "--desktop-ready-timeout",
        "120",
        "--hand-over",
    ]
    assert runner.desktop_stop_argv(bundle["python"], "a" * 64) == [
        str(bundle["python"]),
        "-I",
        "-B",
        "-m",
        "vibe",
        "stop",
        "--expect-runtime-id",
        "a" * 64,
    ]
    assert runner.parse_start_receipt('noise\n@avibe-desktop-start:{"schema_version":3,"outcome":"ready"}\n') == {
        "schema_version": 3,
        "outcome": "ready",
    }

    # Bundled runtime must reject a pyvenv.cfg (the bug only manifests on non-venv bundled Python).
    (rt / "pyvenv.cfg").write_text("home = C:\\Python312\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="pyvenv.cfg"):
        runner.load_bundled_runtime(rt)


def test_seed_verifier_reads_pre_and_post_move_layouts_and_guards_real_home(tmp_path):
    with pytest.raises(seed.SeedError, match="real Avibe home"):
        seed._assert_not_real_avibe_home(Path.home() / ".avibe")

    home = tmp_path / "seeded-home"
    state = home / "state"
    mobile = state / "mobile"
    mobile.mkdir(parents=True)

    main_db = state / "vibe.sqlite"
    mobile_db = mobile / "mobile.sqlite3"

    with sqlite3.connect(main_db) as conn:
        conn.executescript(
            """
            CREATE TABLE alembic_version (version_num TEXT);
            INSERT INTO alembic_version VALUES ('20261201_0106');
            CREATE TABLE state_meta (key TEXT PRIMARY KEY, value_json TEXT);
            CREATE TABLE system_schedule_operations (
                operation_id TEXT, kind TEXT, title TEXT, fire_at TEXT, time_zone TEXT, bound_device_id TEXT
            );
            CREATE TABLE system_schedule_attempts (
                operation_id TEXT, request_id TEXT, action TEXT, generation INT,
                purpose TEXT, claim_state TEXT, terminal_state TEXT, deadline TEXT
            );
            CREATE TABLE device_health_links (
                mobile_id TEXT, linked_at INT, code_hash TEXT, cleanup_pending INT
            );
            INSERT INTO system_schedule_operations VALUES
                ('rehearsal-alarm-1', 'alarm', 'Alarm', '2027-01-15T07:30:00+00:00', 'UTC', 'dev1'),
                ('rehearsal-reminder-1', 'reminder', 'Reminder', '2027-01-15T09:00:00+00:00', 'UTC', 'dev1');
            INSERT INTO system_schedule_attempts VALUES
                ('rehearsal-alarm-1', 'r1', 'create', 1, 'user', 'claimed', 'scheduled', NULL),
                ('rehearsal-reminder-1', 'r2', 'create', 1, 'user', 'claimed', 'scheduled', NULL);
            INSERT INTO device_health_links VALUES ('phone-1', 1700000000, NULL, NULL);
            """
        )
    with sqlite3.connect(mobile_db) as conn:
        conn.executescript(
            """
            CREATE TABLE devices (id TEXT, name TEXT, instance_id TEXT, metrics TEXT, revoked_at INT);
            CREATE TABLE health_days (device_id TEXT, day TEXT, metric TEXT, item TEXT);
            CREATE TABLE accesses (operation TEXT);
            INSERT INTO devices VALUES ('phone-1', 'Rehearsal iPhone', 'rehearsal-instance', '["steps"]', NULL);
            INSERT INTO health_days VALUES (
                'phone-1', '2026-11-30', 'steps',
                '{"availability":"ok","timezone":"UTC","value":{"count":4321}}'
            );
            INSERT INTO accesses VALUES ('health.read');
            """
        )

    before = seed.verify_pre_move_seed(home)
    assert before["health"]["days"][0]["value"] == {"count": 4321}

    # Simulate the post-move schema rename + cutover receipt at the installed head.
    head = installed_head()
    with sqlite3.connect(main_db) as conn:
        conn.execute("UPDATE alembic_version SET version_num = ?", (head,))
        conn.executescript(
            """
            INSERT INTO state_meta VALUES ('device.storage.cut.v1', '{"phase":"paired"}');
            ALTER TABLE system_schedule_operations RENAME TO device_sealed_system_schedule_operations;
            ALTER TABLE system_schedule_attempts RENAME TO device_sealed_system_schedule_attempts;
            """
        )
    with sqlite3.connect(mobile_db) as conn:
        conn.executescript(
            """
            ALTER TABLE devices RENAME TO device_private_devices;
            ALTER TABLE health_days RENAME TO device_private_health_days;
            ALTER TABLE accesses RENAME TO device_private_accesses;
            """
        )

    after = seed.verify_post_move_summary(home, before, expected_revision=head)
    assert after == before

    # Control 1: a home still stamped at the released 3.2.11 revision must fail.
    with sqlite3.connect(main_db) as conn:
        conn.execute("UPDATE alembic_version SET version_num = ?", (seed.RELEASED_ALEMBIC_REVISION,))
    with pytest.raises(seed.SeedError, match=f"Expected moved revision {head}"):
        seed.verify_post_move_summary(home, before, expected_revision=head)

    # Control 2: two rows in alembic_version must fail even if one matches head.
    with sqlite3.connect(main_db) as conn:
        conn.execute("DELETE FROM alembic_version")
        conn.execute("INSERT INTO alembic_version VALUES (?)", (head,))
        conn.execute("INSERT INTO alembic_version VALUES (?)", (seed.RELEASED_ALEMBIC_REVISION,))
    with pytest.raises(seed.SeedError, match=f"Expected moved revision {head}"):
        seed.verify_post_move_summary(home, before, expected_revision=head)

    # Control 3: a home left at the device cut fails when the installed head is later.
    if head != seed.DEVICE_CUT_REVISION:
        with sqlite3.connect(main_db) as conn:
            conn.execute("DELETE FROM alembic_version")
            conn.execute("INSERT INTO alembic_version VALUES (?)", (seed.DEVICE_CUT_REVISION,))
        with pytest.raises(seed.SeedError, match=f"Expected moved revision {head}"):
            seed.verify_post_move_summary(home, before, expected_revision=head)


def test_post_move_verifier_rejects_cut_stamp_when_installed_head_is_later(tmp_path):
    head = installed_head()
    if head == seed.DEVICE_CUT_REVISION:
        pytest.skip("installed head is currently the device cut itself")
    assert head != seed.DEVICE_CUT_REVISION

    home = tmp_path / "home"
    state_dir = home / "state"
    state_dir.mkdir(parents=True)
    main_db = state_dir / "vibe.sqlite"
    with sqlite3.connect(main_db) as conn:
        conn.executescript(
            f"""
            CREATE TABLE alembic_version (version_num TEXT);
            INSERT INTO alembic_version VALUES ('{seed.DEVICE_CUT_REVISION}');
            CREATE TABLE state_meta (key TEXT PRIMARY KEY, value_json TEXT);
            INSERT INTO state_meta VALUES ('device.storage.cut.v1', '{{"phase":"paired"}}');
            CREATE TABLE device_sealed_system_schedule_operations (operation_id TEXT);
            CREATE TABLE device_sealed_system_schedule_attempts (operation_id TEXT);
            """
        )

    with pytest.raises(seed.SeedError, match=f"Expected moved revision {head}"):
        seed.verify_post_move_summary(home, {}, expected_revision=head)


def test_read_installed_migration_head_queries_bundled_interpreter_in_isolated_mode(tmp_path, monkeypatch):
    fake_python = tmp_path / "python" / "python.exe"
    bundle = {"python": fake_python, "root": tmp_path}
    recorded: dict[str, object] = {}
    head = installed_head()

    def _fake_run(cmd, **kwargs):
        recorded["cmd"] = cmd
        recorded["env"] = kwargs["env"]
        recorded["cwd"] = kwargs["cwd"]
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"head": head, "has_cut": True}) + "\n",
            stderr="",
        )

    monkeypatch.setenv("PYTHONPATH", "/should/be/stripped")
    monkeypatch.setattr(runner.subprocess, "run", _fake_run)
    assert runner.read_installed_migration_head(bundle) == head
    cmd = recorded["cmd"]
    assert cmd[:4] == [str(fake_python), "-I", "-B", "-c"]
    assert cmd[4] == runner._INSTALLED_HEAD_PROBE
    assert cmd[-1] == seed.DEVICE_CUT_REVISION
    assert "PYTHONPATH" not in recorded["env"]
    assert recorded["cwd"] == tmp_path

    # Reject a graph whose head does not contain the device cut.
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"head": seed.RELEASED_ALEMBIC_REVISION, "has_cut": False}), stderr=""
        ),
    )
    with pytest.raises(RuntimeError, match="does not contain device cut"):
        runner.read_installed_migration_head(bundle)

    # Reject a failing probe (e.g. multiple heads or broken runtime).
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Expected exactly one installed Alembic head"
        ),
    )
    with pytest.raises(RuntimeError, match="Expected exactly one installed Alembic head"):
        runner.read_installed_migration_head(bundle)


def test_installed_head_probe_executes_against_real_migration_graph():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    probe = subprocess.run(
        [sys.executable, "-B", "-c", runner._INSTALLED_HEAD_PROBE, seed.DEVICE_CUT_REVISION],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr or probe.stdout
    payload = json.loads(probe.stdout.strip())
    assert payload == {"head": installed_head(), "has_cut": True}


def test_nightly_workflow_keeps_contract_and_pins_actions():
    doc = yaml.safe_load((ROOT / ".github/workflows/desktop-shell-nightly.yml").read_text(encoding="utf-8"))
    triggers = doc.get(True) or doc.get("on")
    assert "pull_request" not in triggers
    assert "desktop_bundle_commit" in triggers["workflow_dispatch"]["inputs"]
    overlay_input = triggers["workflow_dispatch"]["inputs"]["desktop_bundle_overlay"]
    assert "newest released Desktop package" in overlay_input["description"]
    assert "newest master Desktop package" not in overlay_input["description"]

    job = doc["jobs"]["windows-desktop-bundle-device-ready"]
    assert job["runs-on"] == "windows-latest"
    assert job["permissions"] == {"actions": "read", "contents": "read"}
    for step in job["steps"]:
        if "uses" in step:
            ref = step["uses"].split("@", 1)[1]
            assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), step["uses"]
        if "run" in step:
            assert "uv build" not in step["run"] and "pip wheel" not in step["run"] and "-m build" not in step["run"]
