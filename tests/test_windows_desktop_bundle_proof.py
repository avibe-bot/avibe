"""Focused unit tests for Windows Desktop bundled runtime device-ready CI proof."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import yaml

import pytest

from scripts import windows_desktop_bundle_proof as proof
from tests.e2e import windows_desktop_bundle_device_ready as runner
from tests.fixtures import released_desktop_device_seed as seed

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
    installer_bytes: bytes = b"MZ-installer-bytes",
    tamper_installer: bool = False,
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
    source.write_text(
        json.dumps(
            {
                "schema_version": 5,
                "tag": f"gh-v{version.replace('-rc.', 'rc')}" if "-rc." in version else "",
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
    for path in sorted([installer, manifest, source, signature], key=lambda p: p.name):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.name}\n")
    sums.write_text("".join(lines), encoding="utf-8")

    if tamper_installer:
        installer.write_bytes(installer_bytes + b"tampered")

    return {"installer": installer, "manifest": manifest, "source": source, "signature": signature, "sums": sums}


def _write_lint_wheel(directory: Path, *, producer_commit: str, tree_sha: str, wheel_bytes: bytes = b"PK\x03\x04wheel") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    wheel = directory / "avibe_os-3.2.12-py3-none-any.whl"
    wheel.write_bytes(wheel_bytes)
    digest = hashlib.sha256(wheel_bytes).hexdigest()
    (directory / "producer-commit.txt").write_text(producer_commit + "\n", encoding="utf-8")
    (directory / "producer-tree.txt").write_text(tree_sha + "\n", encoding="utf-8")
    (directory / "wheel.sha256").write_text(f"{digest}  {wheel.name}\n", encoding="utf-8")


def test_select_matches_release_package_by_exact_tree_and_refuses_substitution():
    repo = "avibe-bot/avibe"
    rc_commit = "1" * 40
    other_commit = "2" * 40
    same_tree_commit = "3" * 40
    rc_tree = "a" * 40
    other_tree = "b" * 40

    api = FakeGitHubApi(
        {
            ("actions/workflows/desktop-package.yml", ()): {"id": 10},
            ("actions/workflows/desktop-release.yml", ()): {"id": 20},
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
            (f"git/commits/{other_commit}", ()): {"sha": other_commit, "tree": {"sha": other_tree}},
            ("commits", (("per_page", "100"), ("sha", "master"))): [{"sha": other_commit}, {"sha": rc_commit}],
        }
    )

    exact = proof.select(api, repo, same_tree_commit, overlay=False)
    assert exact == {
        "package_commit": rc_commit,
        "package_run": "900",
        "package_artifact": "5001",
        "package_name": "avibe-desktop-3.2.12-rc.1-x86_64-pc-windows-msvc",
        "commit": same_tree_commit,
        "wheel_run": "",
        "wheel_artifact": "",
        "overlay": "false",
    }

    # Dispatch for another tree never substitutes the RC package.
    assert proof.select(api, repo, other_commit, overlay=False) is None

    # Schedule selects the newest master commit that has a retained package.
    scheduled = proof.select(api, repo, "", overlay=False)
    assert scheduled is not None and scheduled["package_commit"] == rc_commit and scheduled["commit"] == rc_commit


def test_select_overlay_pairs_master_package_with_requested_commit_wheel():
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
            ("commits", (("per_page", "100"), ("sha", "master"))): [{"sha": master_pkg}],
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
        "package_run": "700",
        "package_artifact": "4001",
        "package_name": "avibe-desktop-0.0.0-x86_64-pc-windows-msvc",
        "commit": pr_head,
        "wheel_run": "800",
        "wheel_artifact": "6001,6002",
        "overlay": "true",
    }


def test_verify_accepts_unmodified_and_overlay_and_rejects_tamper(tmp_path):
    pkg_commit = "1" * 40
    pr_commit = "2" * 40
    pkg_tree = "a" * 40
    pr_tree = "b" * 40
    api = FakeGitHubApi(
        {
            (f"git/commits/{pkg_commit}", ()): {"sha": pkg_commit, "tree": {"sha": pkg_tree}},
            (f"git/commits/{pr_commit}", ()): {"sha": pr_commit, "tree": {"sha": pr_tree}},
        }
    )

    pkg_dir = tmp_path / "pkg"
    _write_desktop_package(pkg_dir, version="3.2.12-rc.1", source_sha=pkg_commit)
    unmodified = proof.verify(api, pkg_commit, pkg_commit, pkg_dir, overlay=False)
    assert unmodified["banner"] == f"bundle of master {pkg_commit}, unmodified"

    wheel_dir = tmp_path / "wheel"
    _write_lint_wheel(wheel_dir, producer_commit=pr_commit, tree_sha=pr_tree)
    overlaid = proof.verify(api, pkg_commit, pr_commit, pkg_dir, overlay=True, wheel_dir=wheel_dir)
    assert overlaid["banner"] == f"bundle of master {pkg_commit} + wheel of {pr_commit}"

    with pytest.raises(RuntimeError, match="same source tree"):
        proof.verify(api, pkg_commit, pr_commit, pkg_dir, overlay=False)

    bad_dir = tmp_path / "tampered"
    _write_desktop_package(bad_dir, version="3.2.12-rc.1", source_sha=pkg_commit, tamper_installer=True)
    with pytest.raises(RuntimeError, match="digest mismatch"):
        proof.verify(api, pkg_commit, pkg_commit, bad_dir, overlay=False)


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
    assert "NOT RUN: no package for this tree" in capsys.readouterr().out
    assert "NOT RUN: no package for this tree" in summary.read_text(encoding="utf-8")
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

    # Simulate the post-move schema rename + cutover receipt.
    with sqlite3.connect(main_db) as conn:
        conn.executescript(
            """
            UPDATE alembic_version SET version_num = '20261201_0107';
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

    after = seed.verify_post_move_summary(home, before)
    assert after == before


def test_nightly_workflow_keeps_contract_and_pins_actions():
    doc = yaml.safe_load((ROOT / ".github/workflows/desktop-shell-nightly.yml").read_text(encoding="utf-8"))
    triggers = doc.get(True) or doc.get("on")
    assert "pull_request" not in triggers
    assert "desktop_bundle_commit" in triggers["workflow_dispatch"]["inputs"]
    assert "desktop_bundle_overlay" in triggers["workflow_dispatch"]["inputs"]

    job = doc["jobs"]["windows-desktop-bundle-device-ready"]
    assert job["runs-on"] == "windows-latest"
    assert job["permissions"] == {"actions": "read", "contents": "read"}
    for step in job["steps"]:
        if "uses" in step:
            ref = step["uses"].split("@", 1)[1]
            assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), step["uses"]
        if "run" in step:
            assert "uv build" not in step["run"] and "pip wheel" not in step["run"] and "-m build" not in step["run"]
