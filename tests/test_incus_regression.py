from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

import pytest


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "incus_regression.py"
SPEC = importlib.util.spec_from_file_location("incus_regression", SCRIPT_PATH)
incus_regression = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = incus_regression
SPEC.loader.exec_module(incus_regression)

MASTER_NAMES = ("avr-master", "avibe-master")


def daemon_listing(*names: str, config: dict | None = None):
    """Build ``Runner.names`` and ``Runner.records`` stand-ins that answer from a fixed inventory.

    Stubs describe what the daemon enumerated rather than a bare yes/no, because
    the runner has to tell "absent" apart from "could not ask": a stub that can
    only say True or False cannot express the difference the code now depends on.
    ``config`` is every listed object's Incus config.
    """

    def listing(self, command, *, what):
        return list(names)

    def records(self, command, *, what):
        return [{"name": name, "config": dict(config or {})} for name in names]

    return listing, records


def stub_incus_result(returncode: int, *, stdout: str = "", stderr: str = ""):
    """Stand in for `subprocess.run` so the real `Runner` sees a given incus result."""

    def run(command, **kwargs):
        return subprocess.CompletedProcess(list(command), returncode, stdout=stdout, stderr=stderr)

    return run


def test_master_target_uses_stable_project_instance_and_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REGRESSION_PORT", raising=False)
    target = incus_regression.resolve_target(
        argparse.Namespace(
            target="master",
            slug=None,
            host_port=None,
            ui_host="127.0.0.1",
            ui_port=5123,
            worktree_port_start=15200,
            worktree_port_end=15399,
        ),
        Path("/tmp/repo"),
        dry_run=True,
    )

    assert target.project == "avr-master"
    assert target.instance == "avibe-master"
    assert target.host_port == 15130


def test_master_target_uses_env_host_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REGRESSION_PORT", "15131")

    target = incus_regression.resolve_target(
        argparse.Namespace(
            target="master",
            slug=None,
            host_port=None,
            ui_host="127.0.0.1",
            ui_port=5123,
            worktree_port_start=15200,
            worktree_port_end=15399,
        ),
        Path("/tmp/repo"),
        dry_run=True,
    )

    assert target.host_port == 15131


def test_master_target_ignores_legacy_env_host_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REGRESSION_PORT", raising=False)
    monkeypatch.setenv("THREE_REGRESSION_PORT", "15132")

    target = incus_regression.resolve_target(
        argparse.Namespace(
            target="master",
            slug=None,
            host_port=None,
            ui_host="127.0.0.1",
            ui_port=5123,
            worktree_port_start=15200,
            worktree_port_end=15399,
        ),
        Path("/tmp/repo"),
        dry_run=True,
    )

    assert target.host_port == 15130


def test_master_target_uses_env_bind_host_after_env_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REGRESSION_PORT_BIND_HOST", "0.0.0.0")

    target = incus_regression.resolve_target(
        argparse.Namespace(
            target="master",
            slug=None,
            host_port=None,
            ui_host=None,
            ui_port=5123,
            worktree_port_start=15200,
            worktree_port_end=15399,
        ),
        Path("/tmp/repo"),
        dry_run=True,
    )

    assert target.ui_host == "0.0.0.0"


def test_master_target_prefers_port_bind_host_over_container_ui_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REGRESSION_UI_HOST", "127.0.0.1")
    monkeypatch.setenv("REGRESSION_PORT_BIND_HOST", "0.0.0.0")

    target = incus_regression.resolve_target(
        argparse.Namespace(
            target="master",
            slug=None,
            host_port=None,
            ui_host=None,
            ui_port=5123,
            worktree_port_start=15200,
            worktree_port_end=15399,
        ),
        Path("/tmp/repo"),
        dry_run=True,
    )

    assert target.ui_host == "0.0.0.0"


def test_master_target_accepts_legacy_ui_host_as_bind_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REGRESSION_PORT_BIND_HOST", raising=False)
    monkeypatch.setenv("REGRESSION_UI_HOST", "0.0.0.0")

    target = incus_regression.resolve_target(
        argparse.Namespace(
            target="master",
            slug=None,
            host_port=None,
            ui_host=None,
            ui_port=5123,
            worktree_port_start=15200,
            worktree_port_end=15399,
        ),
        Path("/tmp/repo"),
        dry_run=True,
    )

    assert target.ui_host == "0.0.0.0"


def test_worktree_target_slug_includes_path_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(incus_regression, "branch_name", lambda repo_root: "feature/Show Runtime")
    target = incus_regression.resolve_target(
        argparse.Namespace(
            target="worktree",
            slug=None,
            host_port=15234,
            ui_host="127.0.0.1",
            ui_port=5123,
            remote=None,
            worktree_port_start=15200,
            worktree_port_end=15399,
        ),
        Path("/tmp/repo-a"),
        dry_run=True,
    )

    assert target.project.startswith("avr-wt-feature-show-runtime-")
    assert target.instance.startswith("avibe-wt-feature-show-runtime-")
    assert target.host_port == 15234


def test_explicit_worktree_slug_round_trips_generated_slug(monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path("/tmp/regression-source-identity")
    monkeypatch.setattr(incus_regression, "branch_name", lambda _repo_root: "fix/regression-source-identity")

    generated = incus_regression.worktree_slug(repo_root)

    assert len(generated) == 33
    assert incus_regression.worktree_slug(repo_root, generated) == generated


def test_remote_worktree_target_requires_an_explicit_host_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(incus_regression, "branch_name", lambda repo_root: "feature/demo")
    monkeypatch.setattr(
        incus_regression,
        "ensure_host_port_available",
        lambda host, port: (_ for _ in ()).throw(AssertionError("should not preflight remote ports")),
    )

    with pytest.raises(incus_regression.RegressionError) as excinfo:
        incus_regression.resolve_target(
            argparse.Namespace(
                target="worktree",
                slug=None,
                host_port=None,
                ui_host="127.0.0.1",
                ui_port=5123,
                remote="lab",
                worktree_port_start=15200,
                worktree_port_end=15200,
            ),
            Path("/tmp/repo-a"),
            dry_run=False,
        )

    assert "--host-port is required" in str(excinfo.value)


def test_remote_worktree_target_uses_the_explicit_host_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit port is the only port a remote worktree gets, local row or not."""
    runtime = tmp_path / ".runtime" / "incus-regression"
    runtime.mkdir(parents=True)
    (runtime / "worktrees.json").write_text(
        json.dumps({"schema_version": 1, "worktrees": {"demo-branch": {"host_port": 15234}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)

    target = incus_regression.resolve_target(
        argparse.Namespace(
            target="worktree",
            slug="demo-branch",
            host_port=15300,
            ui_host="127.0.0.1",
            ui_port=5123,
            remote="lab",
            worktree_port_start=15200,
            worktree_port_end=15399,
        ),
        tmp_path,
        dry_run=False,
    )

    assert target.host_port == 15300


def test_remote_worktree_maintenance_target_does_not_inherit_a_local_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`status --remote` on a slug this machine also uses reports no port, not the local one."""
    runtime = tmp_path / ".runtime" / "incus-regression"
    runtime.mkdir(parents=True)
    (runtime / "worktrees.json").write_text(
        json.dumps({"schema_version": 1, "worktrees": {"demo-branch": {"host_port": 15234}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)

    target = incus_regression.resolve_target(
        argparse.Namespace(
            target="worktree",
            slug="demo-branch",
            host_port=None,
            ui_host="127.0.0.1",
            ui_port=5123,
            remote="lab",
            worktree_port_start=15200,
            worktree_port_end=15399,
        ),
        tmp_path,
        dry_run=False,
        allocate_port=False,
    )

    assert target.host_port == 0


def test_worktree_target_reuses_mapped_port_without_allocation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = tmp_path / ".runtime" / "incus-regression"
    runtime.mkdir(parents=True)
    (runtime / "worktrees.json").write_text(
        json.dumps({"schema_version": 1, "worktrees": {"demo-branch": {"host_port": 15234}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    monkeypatch.setattr(incus_regression, "allocate_worktree_port", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should reuse mapped port")))

    target = incus_regression.resolve_target(
        argparse.Namespace(
            target="worktree",
            slug="demo-branch",
            host_port=None,
            ui_host="127.0.0.1",
            ui_port=5123,
            remote=None,
            worktree_port_start=15200,
            worktree_port_end=15399,
        ),
        tmp_path,
        dry_run=False,
    )

    assert target.host_port == 15234


def test_worktree_maintenance_target_does_not_allocate_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(incus_regression, "allocate_worktree_port", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not allocate for maintenance")))

    target = incus_regression.resolve_target(
        argparse.Namespace(
            target="worktree",
            slug="missing-branch",
            host_port=None,
            ui_host="127.0.0.1",
            ui_port=5123,
            remote=None,
            worktree_port_start=15200,
            worktree_port_end=15399,
        ),
        tmp_path,
        dry_run=False,
        allocate_port=False,
    )

    assert target.host_port == 0


def test_cloud_init_configures_systemd_service_without_source_code() -> None:
    data = incus_regression.cloud_init_user_data()

    assert "#cloud-config" in data
    assert "name: avibe" in data
    assert "Description=Avibe regression service" in data
    assert "Environment=VIBE_DEPLOYMENT_ENV=regression" in data
    assert "Environment=VIBE_BUILD_METADATA_PATH=/var/lib/avibe-regression/metadata.json" in data
    assert "Environment=AVIBE_ALLOW_DEV_STATE_MIGRATION=1" in data
    assert "EnvironmentFile=-/etc/avibe-regression.env" in data
    assert "ExecStart=/opt/avibe/venv/bin/python scripts/incus_regression_supervisor.py" in data
    assert "Delegate=yes" in data
    assert "TasksMax=infinity" in data
    assert "MemoryAccounting=yes" in data
    assert "KillMode=process" in data
    assert "/opt/avibe/source" in data
    assert "/home/avibe/.vibe_remote" in data
    assert "libreoffice-nogui" not in data
    assert json.dumps(incus_regression.legacy_image_ownership_command()) in data


def test_service_directory_preparation_preserves_existing_descendants(tmp_path: Path) -> None:
    roots = (tmp_path / "home", tmp_path / "install", tmp_path / "metadata")
    script = incus_regression.prepare_service_directories_command()
    for original, replacement in zip(
        (incus_regression.SERVICE_HOME, "/opt/avibe", incus_regression.METADATA_DIR), roots,
    ):
        script = script.replace(original, shlex.quote(str(replacement)))
    script = script.replace("avibe:avibe", f"{os.getuid()}:{os.getgid()}")
    subprocess.run(["bash", "-c", script], check=True)
    owned_roots = {path for root in roots for path in (root, *root.rglob("*"))}
    for root in owned_roots:
        nested = root / "existing" / "future-runtime"
        nested.mkdir(parents=True)
        private = nested / "private"
        private.write_text("preserved", encoding="utf-8")
        private.chmod(0o600)
        (nested / "link").symlink_to(private)
    roots[0].chmod(0o700)
    descendants = {path for root in roots for path in root.rglob("*")} - owned_roots

    def metadata(path: Path) -> tuple[int, int, int, int]:
        value = path.lstat()
        return value.st_uid, value.st_gid, value.st_mode, value.st_ctime_ns

    before = {path: metadata(path) for path in descendants}
    subprocess.run(["bash", "-c", script], check=True)

    assert {path: metadata(path) for path in descendants} == before
    assert stat.S_IMODE(roots[0].stat().st_mode) == 0o700
    assert all(path.stat().st_uid == os.getuid() for path in owned_roots)


def test_legacy_image_repair_only_visits_root_owned_backend_installs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    files = {}
    for name in (".local/bin", ".npm-global", ".npm", ".avibe/runtime", ".local/share/future-runtime"):
        directory = home / name
        directory.mkdir(parents=True)
        files[name] = directory / "existing"
        files[name].write_text("preserved", encoding="utf-8")
    (home / ".npmrc").write_text("prefix=preserved", encoding="utf-8")
    (home / ".opencode").symlink_to(home / ".avibe/runtime", target_is_directory=True)
    (home / ".npm-global/link").symlink_to(files[".avibe/runtime"])
    script = incus_regression.legacy_image_ownership_command().replace(
        incus_regression.SERVICE_HOME, str(home),
    ).replace("avibe:avibe", f"{os.getuid()}:{os.getgid()}")
    # Emulate legacy image ownership without requiring root on the test host.
    stat = 'stat() { case "$3" in */.npm-global|*/.npmrc|*/.opencode) echo 0;; *) echo 1;; esac; };\n'
    before = {name: path.stat().st_ctime_ns for name, path in files.items()}
    subprocess.run(["bash", "-c", stat + script], check=True)

    assert files[".npm-global"].stat().st_ctime_ns != before[".npm-global"]
    assert {name: path.stat().st_ctime_ns for name, path in files.items() if name != ".npm-global"} == {
        name: value for name, value in before.items() if name != ".npm-global"
    }
    assert all(path.read_text(encoding="utf-8") == "preserved" for path in files.values())
    assert (home / ".opencode").is_symlink()
    migrated = files[".npm-global"].stat().st_ctime_ns
    subprocess.run(["bash", "-c", "stat() { echo 1; };\n" + script], check=True)
    assert files[".npm-global"].stat().st_ctime_ns == migrated


def test_project_config_marks_regression_target() -> None:
    target = incus_regression.RegressionTarget(
        target="worktree",
        slug="demo-branch",
        project="avr-wt-demo-branch",
        instance="avibe-wt-demo-branch",
        host_port=15200,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    config = incus_regression.project_create_config(target)

    assert "restricted=true" in config
    assert "restricted.devices.proxy=allow" in config
    assert "user.avibe_regression.target=worktree" in config
    assert "user.avibe_regression.host_port=15200" in config


def test_tenant_exec_exports_regression_guard_override() -> None:
    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    command = " ".join(incus_regression.tenant_exec(target, "/opt/avibe/venv/bin/vibe status"))

    assert "[ ! -f /etc/avibe-regression.env ] || . /etc/avibe-regression.env" in command
    assert "VIBE_DEPLOYMENT_ENV=regression" in command
    assert "AVIBE_ALLOW_DEV_STATE_MIGRATION=1" in command
    assert "VIBE_INTERNAL_DISPATCH_SOCKET=/tmp/vibe_remote/dispatch.sock" in command


def test_remote_ref_prefixes_resource_names_only() -> None:
    assert incus_regression.remote_ref("lab", "demo") == "lab:demo"
    assert incus_regression.remote_ref(None, "demo") == "demo"
    assert incus_regression.remote_ref("lab") == "lab:"
    assert incus_regression.optional_remote_ref(None) == []
    assert incus_regression.optional_remote_ref("lab") == ["lab:"]


def test_incus_command_can_be_overridden(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INCUS_CMD", "sudo incus")

    assert incus_regression.incus("info") == ["sudo", "incus", "info"]


def test_require_incus_uses_command_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INCUS_CMD", "/custom/incus --debug")
    monkeypatch.setattr(incus_regression.shutil, "which", lambda executable: executable if executable == "/custom/incus" else None)

    incus_regression.require_incus()


def test_require_incus_reports_missing_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INCUS_CMD", "/missing/incus")
    monkeypatch.setattr(incus_regression.shutil, "which", lambda executable: None)

    with pytest.raises(incus_regression.RegressionError, match="/missing/incus"):
        incus_regression.require_incus()


def test_runner_reports_command_timeout(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    command = ["incus", "exec", "avibe-master"]

    def time_out(actual_command, **kwargs):
        assert kwargs["timeout"] == incus_regression.SHOW_RUNTIME_BUILD_TIMEOUT_SECONDS
        raise subprocess.TimeoutExpired(actual_command, kwargs["timeout"])

    monkeypatch.setattr(incus_regression.subprocess, "run", time_out)

    with pytest.raises(incus_regression.RegressionError, match="timed out after 300 seconds"):
        incus_regression.Runner().run(
            command,
            timeout=incus_regression.SHOW_RUNTIME_BUILD_TIMEOUT_SECONDS,
        )

    assert "Command timed out after 300 seconds" in capsys.readouterr().err


@pytest.mark.parametrize(("interactive", "expected"), [(False, ""), (True, "typed by the user\n")])
def test_only_an_interactive_command_reads_the_callers_stdin(interactive: bool, expected: str) -> None:
    # A background caller holds stdin open as a pipe it never closes. A batch
    # command that inherited it (`incus init` reads YAML from it) would wait
    # for an EOF that never comes.
    read_end, write_end = os.pipe()
    saved_stdin = os.dup(0)
    try:
        os.dup2(read_end, 0)
        os.write(write_end, b"typed by the user\n")
        if interactive:
            os.close(write_end)
            write_end = -1
        result = incus_regression.Runner().run(["cat"], capture=True, timeout=10, interactive=interactive)
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)
        os.close(read_end)
        if write_end >= 0:
            os.close(write_end)

    assert result.stdout == expected


def test_existence_comes_from_the_names_the_daemon_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = json.dumps([{"name": "avr-master"}, {"name": "avr-wt-demo-branch"}])
    monkeypatch.setattr(incus_regression.subprocess, "run", stub_incus_result(0, stdout=listing))

    names = incus_regression.Runner().names(incus_regression.incus("project", "list"), what="Incus projects")

    assert names == ["avr-master", "avr-wt-demo-branch"]


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param({"other": "ignored"}, id="no-name"),
        pytest.param({"name": None}, id="null-name"),
        pytest.param({"name": 7}, id="non-string-name"),
        pytest.param("avr-master", id="not-an-object"),
    ],
)
def test_an_entry_the_runner_cannot_read_makes_the_whole_listing_unanswerable(
    monkeypatch: pytest.MonkeyPatch, entry
) -> None:
    """An unparseable entry is a listing nobody enumerated, not one entry fewer.

    Dropping it leaves an inventory that looks complete and happens to be
    missing whatever the runner could not read -- which reads as a confirmed
    absence, and `reconcile --yes` acts on a confirmed absence by releasing host
    ports that are still in use.
    """
    listing = json.dumps([{"name": "avr-master"}, entry])
    monkeypatch.setattr(incus_regression.subprocess, "run", stub_incus_result(0, stdout=listing))

    with pytest.raises(incus_regression.RegressionError, match="Unreadable entry"):
        incus_regression.Runner().names(incus_regression.incus("project", "list"), what="Incus projects")


@pytest.mark.parametrize(
    "result",
    [
        pytest.param({"returncode": 1, "stderr": "Error: unix.socket: connect: connection refused\n"}, id="daemon-down"),
        pytest.param({"returncode": 1, "stderr": "Error: Failed to begin transaction: context deadline exceeded\n"}, id="daemon-stalled"),
        pytest.param({"returncode": 1, "stdout": "boom on stdout\n"}, id="detail-on-stdout"),
        pytest.param({"returncode": 1}, id="silent-failure"),
        pytest.param({"returncode": 0, "stdout": "not json"}, id="unparseable"),
        pytest.param({"returncode": 0, "stdout": '{"name": "avr-master"}'}, id="not-a-listing"),
    ],
)
@pytest.mark.parametrize(
    "ask",
    [
        pytest.param(lambda runner: incus_regression.project_exists(runner, None, "avr-master"), id="project"),
        pytest.param(
            lambda runner: incus_regression.instance_exists(runner, None, "avr-master", "avibe-master"), id="instance"
        ),
    ],
)
def test_unanswerable_existence_question_raises_instead_of_reporting_absence(
    monkeypatch: pytest.MonkeyPatch, result: dict, ask
) -> None:
    """Whatever keeps the daemon from producing a listing, the answer is an error.

    `incus` exits non-zero both when an object is genuinely absent and when the
    daemon is unreachable or stalled, so a boolean answer derived from exit
    status silently turns "cannot tell" into "not there" — and every caller then
    sets out to create what already exists.
    """
    monkeypatch.setattr(incus_regression.subprocess, "run", stub_incus_result(**result))

    with pytest.raises(incus_regression.RegressionError):
        ask(incus_regression.Runner())


def test_unanswerable_existence_question_reports_the_daemon_detail_and_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        incus_regression.subprocess,
        "run",
        stub_incus_result(1, stderr="Error: Failed to begin transaction: context deadline exceeded\n"),
    )

    with pytest.raises(incus_regression.RegressionError) as excinfo:
        incus_regression.project_exists(incus_regression.Runner(), None, "avr-master")

    message = str(excinfo.value)
    assert "context deadline exceeded" in message
    assert "INCUS_CMD" in message


def test_absent_project_answers_without_listing_inside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = []

    def run(command, **kwargs):
        commands.append(list(command))
        return subprocess.CompletedProcess(list(command), 0, stdout=json.dumps([{"name": "avr-other"}]))

    monkeypatch.setattr(incus_regression.subprocess, "run", run)

    assert incus_regression.instance_exists(incus_regression.Runner(), None, "avr-master", "avibe-master") is False
    assert commands == [incus_regression.incus("project", "list", "--format", "json")]


def test_default_base_image_alias_is_not_remote_syntax() -> None:
    assert ":" not in incus_regression.DEFAULT_IMAGE


def test_proxy_device_uses_remote_instance_ref() -> None:
    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    args = incus_regression.proxy_device_args(target, remote="lab")

    assert args[3] == "lab:avibe-master"
    assert "listen=tcp:127.0.0.1:15130" in args
    assert "connect=tcp:127.0.0.1:5123" in args


def proxy_device_runner(observed: dict[str, str] | None, *, listable: bool = True):
    """A runner that answers device queries the way Incus does.

    `config device list` is the observation that can distinguish an absent
    device from an unreachable daemon: `listable=False` fails it the way a
    daemon that cannot be reached does, while `observed=None` is a listing the
    daemon completed which simply has no `ui` device in it. `config device get`
    answers from `observed`.
    """

    commands = []

    class RecordingRunner:
        names, records = daemon_listing(*MASTER_NAMES)

        def run(self, command, *, check=True, capture=False, **kwargs):
            commands.append((command, check))
            if "list" in command and "device" in command:
                if not listable:
                    return subprocess.CompletedProcess(
                        command, 1, stdout="", stderr="Error: Failed to fetch instance: Instance not found"
                    )
                return subprocess.CompletedProcess(command, 0, stdout="root\n" if observed is None else "root\nui\n")
            if "get" in command and "ui" in command:
                if observed is None or command[-1] not in observed:
                    return subprocess.CompletedProcess(command, 1, stdout="", stderr="Error: Device doesn't exist")
                return subprocess.CompletedProcess(command, 0, stdout=f"{observed[command[-1]]}\n")
            return subprocess.CompletedProcess(command, 0, stdout="")

    return RecordingRunner(), commands


def test_matching_proxy_device_is_left_alone() -> None:
    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )
    runner, commands = proxy_device_runner(
        {"listen": "tcp:127.0.0.1:15130", "connect": "tcp:127.0.0.1:5123"}
    )

    incus_regression.ensure_proxy_device(runner, target, remote=None)

    # A device that already forwards the wanted endpoints must not be touched:
    # removing it drops the port forward, and every `up` used to do exactly that.
    mutations = [command for command, _ in commands if {"add", "remove", "set"} & set(command)]
    assert mutations == []


def test_mismatched_proxy_device_is_updated_in_place() -> None:
    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15131,
        ui_host="127.0.0.1",
        ui_port=5123,
    )
    runner, commands = proxy_device_runner(
        {"listen": "tcp:127.0.0.1:15130", "connect": "tcp:127.0.0.1:5123"}
    )

    incus_regression.ensure_proxy_device(runner, target, remote=None)

    rendered = [" ".join(command) for command, _ in commands]
    assert (
        "incus --project avr-master config device set avibe-master ui"
        " listen=tcp:127.0.0.1:15131 connect=tcp:127.0.0.1:5123" in rendered
    )
    # An in-place set leaves no window in which the instance has no ui device,
    # so a repointed port never needs the device removed first.
    assert not any("remove" in command for command, _ in commands)


def test_absent_proxy_device_is_added_without_a_removal() -> None:
    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15131,
        ui_host="127.0.0.1",
        ui_port=5123,
    )
    runner, commands = proxy_device_runner(None)

    incus_regression.ensure_proxy_device(runner, target, remote=None)

    rendered = [" ".join(command) for command, _ in commands]
    assert any(
        "incus --project avr-master config device add avibe-master ui proxy"
        " listen=tcp:127.0.0.1:15131" in command
        for command in rendered
    )
    # There is nothing to remove: the daemon listed this instance's devices and
    # `ui` was not among them.
    assert not any("remove" in command for command, _ in commands)


def test_unlistable_devices_abort_before_anything_is_mutated() -> None:
    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15131,
        ui_host="127.0.0.1",
        ui_port=5123,
    )
    runner, commands = proxy_device_runner(
        {"listen": "tcp:127.0.0.1:15130", "connect": "tcp:127.0.0.1:5123"}, listable=False
    )

    with pytest.raises(incus_regression.RegressionError) as excinfo:
        incus_regression.ensure_proxy_device(runner, target, remote=None)

    # A daemon that will not answer is the one case where acting is worst: the
    # instance may well have a working `ui` device that nobody can see.
    assert "Instance not found" in str(excinfo.value)
    assert [command for command, _ in commands if {"add", "remove", "set"} & set(command)] == []


def test_listed_device_with_unreadable_endpoints_aborts() -> None:
    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15131,
        ui_host="127.0.0.1",
        ui_port=5123,
    )
    runner, commands = proxy_device_runner({"listen": "tcp:127.0.0.1:15130"})

    with pytest.raises(incus_regression.RegressionError) as excinfo:
        incus_regression.ensure_proxy_device(runner, target, remote=None)

    assert "would not report its connect" in str(excinfo.value)
    assert [command for command, _ in commands if {"add", "remove", "set"} & set(command)] == []


def test_existing_instance_is_not_reinitialised() -> None:
    commands = []

    class RecordingRunner:
        names, records = daemon_listing(*MASTER_NAMES)

        def run(self, command, *, check=True, **kwargs):
            commands.append((command, check))
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15131,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.ensure_project_and_instance(
        RecordingRunner(),
        target,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        seed="regression",
        remote=None,
    )

    rendered = [" ".join(command) for command, _ in commands]
    assert not any(" init " in f" {command} " for command in rendered)
    assert not any("soffice" in command or "libreoffice" in command for command in rendered)
    assert not any("chown -hR" in command or "chown -R" in command for command in rendered)
    assert not any("bootcmd:" in command or "unattended-upgrades" in command for command in rendered)


def test_first_boot_masks_automatic_apt_before_package_provisioning() -> None:
    data = incus_regression.cloud_init_user_data()
    assert data.index("bootcmd:") < data.index("packages:")
    command = json.loads(data.split("bootcmd:\n  - ", 1)[1].splitlines()[0])
    assert command == [
        "systemctl", "mask", "--now",
        "unattended-upgrades.service", "apt-daily.service", "apt-daily-upgrade.service",
        "apt-daily.timer", "apt-daily-upgrade.timer",
    ]
    # Explicit provisioning still installs dependencies; only background jobs stop.
    assert "package_update: true" in data


def test_build_base_uses_publishable_temp_instance() -> None:
    commands = []

    class RecordingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        def run(self, command, *, check=True, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0)

    args = argparse.Namespace(
        dry_run=True,
        remote=None,
        source_image="images:ubuntu/24.04/cloud",
        temp_instance="avibe-regression-base-build",
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
    )

    original_runner = incus_regression.Runner
    try:
        incus_regression.Runner = RecordingRunner
        assert incus_regression.cmd_build_base(args) == 0
    finally:
        incus_regression.Runner = original_runner

    joined = "\n".join(" ".join(command) for command in commands)
    assert "--ephemeral" not in joined
    launch = next(command for command in commands if "launch" in command)
    user_data = launch[launch.index("--config") + 1]
    assert user_data == "cloud-init.user-data=#cloud-config\n" + "\n".join(
        incus_regression.unattended_apt_boot_config()
    )
    assert "incus --project default launch images:ubuntu/24.04/cloud avibe-regression-base-build --storage default --network incusbr0" in joined
    assert "https://deb.nodesource.com/setup_22.x" in joined
    node_install = joined.split("apt-get install -y nodejs\n", 1)[1]
    assert node_install.splitlines()[0].startswith("node -e ")
    assert node_install.splitlines()[0].endswith(f" {incus_regression.REGRESSION_NODE_MIN_VERSION}")
    assert "useradd --create-home --shell /bin/bash --groups sudo avibe" in joined
    backend_install = joined.split("sudo -H -u avibe -- bash -s <<'AVIBE_BACKENDS'\n", 1)[1].split("\nAVIBE_BACKENDS", 1)[0]
    assert 'avibe_home="$HOME"' in backend_install
    assert 'npm install -g @anthropic-ai/claude-code @openai/codex' in backend_install
    assert "https://askill.sh | sh -s -- -b /usr/local/bin" in joined
    assert ".npm-global" in joined
    assert 'ln -sf "$avibe_home/.npm-global/bin/claude" "$avibe_home/.local/bin/claude"' in joined
    assert 'ln -sf "$avibe_home/.npm-global/bin/codex" "$avibe_home/.local/bin/codex"' in joined
    assert incus_regression.OPENCODE_INSTALL_SH in backend_install
    assert 'ln -sf "$avibe_home/.opencode/bin/opencode" "$avibe_home/.local/bin/opencode"' in joined
    # Backends must not be root-global: the non-root avibe user owns them and self-updates.
    assert "/usr/local/bin/opencode" not in joined
    assert "cloud-init clean --logs || true" in joined
    assert "incus --project default publish avibe-regression-base-build --alias avibe-regression-base-current" in joined
    subprocess.run(["bash", "-n"], input=next(command[-1] for command in commands if "apt-get update" in command[-1]), text=True, check=True)


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "real"])
def test_build_base_pins_every_incus_call_to_the_image_store_project(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """#2235: a target project holds one instance and reads images from `default`,
    so build-base must not inherit whichever project the client has selected."""
    generated: list[list[str]] = []
    executed: list[list[str]] = []

    class RecordingRunner(incus_regression.Runner):
        def run(self, command, **kwargs):
            generated.append(list(command))
            return super().run(command, **kwargs)

    def incus_boundary(command, **kwargs):
        executed.append(list(command))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setenv("INCUS_CMD", "test-incus")
    monkeypatch.setattr(incus_regression, "Runner", RecordingRunner)
    monkeypatch.setattr(incus_regression.subprocess, "run", incus_boundary)
    args = argparse.Namespace(
        dry_run=dry_run,
        remote=None,
        source_image="images:ubuntu/24.04/cloud",
        temp_instance="test-temp",
        image="test-image",
        storage_pool="default",
        network="incusbr0",
    )

    assert incus_regression.build_base_image(args) == 0

    assert all(command[:3] == ["test-incus", "--project", "default"] for command in generated)
    assert [command[3] for command in generated] == [
        "delete", "launch", "exec", "exec", "stop", "image", "publish", "delete",
    ]
    assert executed == ([] if dry_run else generated)


def _build_base_script_and_runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, fail_stage: str = ""):
    """INCUS-BOOTSTRAP-001: execute the recipe without Incus or real installers."""
    bin_dir = tmp_path / "bin"
    service_home = tmp_path / "service home 测试"
    outer_home = tmp_path / "outer-home"
    for path in (bin_dir, service_home, outer_home):
        path.mkdir()
    # Restrict PATH to stubs and these filesystem/shell utilities. An unexpected
    # command must fail rather than fall through to a host package manager.
    for name in ("bash", "sh", "mkdir", "ln", "chmod", "cat"):
        executable = shutil.which(name)
        assert executable is not None, f"{name} is required for the bootstrap recipe test"
        (bin_dir / name).symlink_to(executable)
    bash_path = str((bin_dir / "bash").resolve())

    def write_stub(name: str, body: str) -> None:
        path = bin_dir / name
        path.write_text(
            '#!/bin/sh\nset -eu\nprintf "%s|%s\\n" "${0##*/}" "$HOME" >> "$TEST_TRACE"\n' + body,
            encoding="utf-8",
        )
        path.chmod(0o755)

    for name in ("apt-get", "useradd", "node", "askill"):
        write_stub(name, 'printf "%s complete\\n" "${0##*/}"\n')
    # Both the first-boot wait and the final clean go through cloud-init; record which.
    write_stub("cloud-init", 'printf "cloud-init %s\\n" "$*" >> "$TEST_TRACE"\n')
    write_stub("id", "exit 1\n")
    write_stub(
        "sudo",
        r'''
[ "$*" = '-H -u avibe -- bash -s' ] || exit 99
shift 4
export HOME="${TEST_SERVICE_HOME:?}"
exec "$@"
''',
    )
    write_stub(
        "npm",
        r'''
if [ "${1:-}" = install ]; then
    [ "$TEST_FAIL_STAGE" != npm ] || exit 17
    mkdir -p "$HOME/.npm-global/bin"
    for name in claude codex; do
        cat > "$HOME/.npm-global/bin/$name" <<'BACKEND'
#!/bin/sh
printf '%s|%s\n' "${0##*/}" "$HOME" >> "$TEST_TRACE"
BACKEND
        chmod +x "$HOME/.npm-global/bin/$name"
    done
fi
''',
    )
    write_stub(
        "curl",
        r'''
case "$*" in
    *' https://opencode.ai/install')
        [ "$TEST_FAIL_STAGE" != opencode-download ] || exit 23
        cat <<'INSTALLER'
mkdir -p "$HOME/.opencode/bin"
cat > "$HOME/.opencode/bin/opencode" <<'BACKEND'
#!/bin/sh
printf '%s|%s\n' "${0##*/}" "$HOME" >> "$TEST_TRACE"
BACKEND
chmod +x "$HOME/.opencode/bin/opencode"
INSTALLER
        ;;
    '-fsSL https://deb.nodesource.com/setup_22.x'|'-fsSL https://askill.sh')
        printf 'exit 0\n' ;;
    *) exit 98 ;;
esac
''',
    )
    commands = []
    execution_results = []
    real_run = subprocess.run

    def run(command, *, check=False, **kwargs):
        assert command[0] == "test-incus", "Only the Incus boundary is stubbed"
        commands.append(command)
        if command[3] == "exec":
            # Execute the captured body, never a login shell: profiles may reset
            # PATH/HOME and escape the stubs. Inherit no credentials or BASH_ENV.
            result = real_run(
                [bash_path, "--noprofile", "--norc", "-c", command[-1]],
                cwd=tmp_path,
                env={
                    "PATH": str(bin_dir),
                    "HOME": str(outer_home),
                    "TEST_SERVICE_HOME": str(service_home),
                    "TEST_FAIL_STAGE": fail_stage,
                    "TEST_TRACE": str(tmp_path / "trace"),
                },
                capture_output=True,
                text=True,
                timeout=10,
            )
            execution_results.append(result)
        else:
            result = subprocess.CompletedProcess(command, 0, "", "")
        if check:
            result.check_returncode()
        return result

    monkeypatch.setattr(incus_regression.subprocess, "run", run)
    monkeypatch.setenv("INCUS_CMD", "test-incus")
    args = argparse.Namespace(
        dry_run=False,
        remote=None,
        source_image="ubuntu",
        temp_instance="test-temp",
        image="test-image",
        storage_pool="default",
        network="incusbr0",
    )
    return args, commands, service_home, outer_home, execution_results


def test_build_base_executes_backend_heredoc_and_post_bootstrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args, commands, service_home, outer_home, results = _build_base_script_and_runner(monkeypatch, tmp_path)

    assert incus_regression.build_base_image(args) == 0

    assert (service_home / ".npmrc").read_bytes() == f"prefix={service_home}/.npm-global\n".encode()
    assert not (outer_home / ".npmrc").exists()
    events = (tmp_path / "trace").read_text(encoding="utf-8").splitlines()
    # #2235: a freshly launched container has no network until first boot finishes.
    assert events[:3] == [f"cloud-init|{outer_home}", "cloud-init status --wait", f"apt-get|{outer_home}"]
    assert events[events.index(f"sudo|{outer_home}") + 1:] == [
        # OpenCode installs the pinned 1.x version directly through opencode.ai/install.
        f"npm|{service_home}", f"curl|{service_home}",
        f"claude|{service_home}", f"codex|{service_home}", f"opencode|{service_home}",
        f"curl|{outer_home}", f"askill|{outer_home}", f"node|{outer_home}", f"npm|{outer_home}",
        f"cloud-init|{outer_home}", "cloud-init clean --logs",
    ]
    assert "askill complete\n" in results[0].stdout
    assert results[0].stderr == ""
    assert sum(command[3] == "publish" for command in commands) == 1
    for name in ("claude", "codex", "opencode"):
        assert (service_home / ".local/bin" / name).is_file()


@pytest.mark.parametrize(("fail_stage", "exit_code"), [("npm", 17), ("opencode-download", 23)])
def test_build_base_backend_failure_prevents_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_stage: str, exit_code: int
) -> None:
    args, commands, _, outer_home, _ = _build_base_script_and_runner(monkeypatch, tmp_path, fail_stage=fail_stage)

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        incus_regression.build_base_image(args)

    assert excinfo.value.returncode == exit_code
    events = (tmp_path / "trace").read_text(encoding="utf-8").splitlines()
    assert f"askill|{outer_home}" not in events
    assert [command[3] for command in commands] == ["delete", "launch", "exec"]


def test_source_exclude_drops_runtime_and_dependency_dirs() -> None:
    assert incus_regression.should_exclude(".runtime/state.json")
    assert incus_regression.should_exclude("ui/node_modules/pkg/index.js")
    assert incus_regression.should_exclude("ui/dist/assets/app.js")
    assert not incus_regression.should_exclude("ui/dist/assets/app.js", include_ui_dist=True)
    assert incus_regression.should_exclude("pkg/__pycache__/x.pyc")
    assert incus_regression.should_exclude(".env")
    assert incus_regression.should_exclude(".env.regression")
    assert incus_regression.should_exclude(".env.three-regression")
    assert incus_regression.should_exclude(".env.e2e")
    assert incus_regression.should_exclude("ui/.env.local")
    assert incus_regression.should_exclude("api/.env.preview.local")
    assert not incus_regression.should_exclude("vibe/ui_server.py")


def test_root_build_output_is_excluded_without_capturing_ui_dist() -> None:
    """``/dist`` is anchored so it cannot decide ``ui/dist``'s fate.

    ``ui/dist`` is the front-end bundle that ``--no-build-ui`` ships on
    purpose; the Python wheel output at the repository root never is.
    """
    assert incus_regression.should_exclude("dist/avibe-3.0.12.tar.gz")
    assert incus_regression.should_exclude("dist")
    assert not incus_regression.should_exclude("ui/dist/assets/app.js", include_ui_dist=True)
    assert not incus_regression.should_exclude("vibe/dist_helpers.py")


def test_source_sync_drops_a_virtualenv_whatever_it_is_named(tmp_path: Path, monkeypatch) -> None:
    """Virtualenvs are recognised by ``pyvenv.cfg``, not by a list of names.

    They hold host-native binaries that are useless inside the container, and
    the repository has carried both ``venv`` and ``.venv`` at the same time.
    """
    for name in ("venv", ".venv", "env", "tools/sandbox", "tools/[virtual]*env"):
        root = tmp_path / name
        (root / "lib").mkdir(parents=True)
        (root / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
        (root / "lib" / "libpython.dylib").write_text("mach-o\n", encoding="utf-8")
    (tmp_path / "vibe").mkdir()
    (tmp_path / "vibe" / "cli.py").write_text("print('ok')\n", encoding="utf-8")

    names = copied_source_names(monkeypatch, tmp_path)

    assert "vibe/cli.py" in names
    assert not [name for name in names if "pyvenv.cfg" in name or "libpython" in name]


def test_source_sync_keeps_a_plain_directory_that_merely_looks_like_a_virtualenv(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "env").mkdir()
    (tmp_path / "env" / "settings.py").write_text("DEBUG = False\n", encoding="utf-8")

    assert "env/settings.py" in copied_source_names(monkeypatch, tmp_path)


def write_ui_builder_stage(root: Path, *, external: Sequence[str] = ()) -> None:
    """Give a fixture repo root the Dockerfile stage the UI fingerprint reads.

    ``compute_fingerprints`` takes the build inputs living outside ``ui/`` from
    the ``ui-builder`` stage's ``COPY`` lines, so a fixture without that stage is
    not a checkout the runner could be pointed at.
    """
    copies = "".join(f"COPY {relative} /app/{relative}\n" for relative in external)
    (root / "Dockerfile").write_text(
        "FROM node:22-slim AS ui-builder\n"
        "WORKDIR /app/ui\n"
        "COPY ui/package.json ui/package-lock.json ./\n"
        f"{copies}"
        "COPY ui/ .\n"
        "RUN npm run build\n"
        "\nFROM python:3.12-slim AS base\n"
        "COPY pyproject.toml /app/pyproject.toml\n",
        encoding="utf-8",
    )


def test_ui_source_fingerprint_covers_every_ui_input_and_no_output(tmp_path: Path) -> None:
    """State the property: sources count, outputs and dependencies do not.

    Listing the config files that matter is how ``postcss.config.js`` and
    ``ui/scripts/`` were left out, which lets an unchanged fingerprint ship a
    stale bundle now that the UI is no longer rebuilt unconditionally.
    """
    write_ui_builder_stage(tmp_path)
    ui = tmp_path / "ui"
    (ui / "src").mkdir(parents=True)
    (ui / "src" / "main.tsx").write_text("export {}\n", encoding="utf-8")
    baseline = incus_regression.compute_fingerprints(tmp_path)["ui_source"]

    for relative in ("postcss.config.js", "eslint.config.js", "agentation.d.ts", "scripts/build.mjs"):
        path = ui / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// one\n", encoding="utf-8")
        added = incus_regression.compute_fingerprints(tmp_path)["ui_source"]
        assert added != baseline, f"{relative} is a build input but is outside the fingerprint"
        baseline = added

    for produced in incus_regression.UI_NON_SOURCE_DIRS:
        (ui / produced).mkdir(parents=True, exist_ok=True)
        (ui / produced / "generated").write_text("noise\n", encoding="utf-8")
    assert incus_regression.compute_fingerprints(tmp_path)["ui_source"] == baseline


def test_ui_fingerprint_covers_the_build_inputs_that_live_outside_ui(tmp_path: Path) -> None:
    """The UI build's input set is the files it reads, not the directory they sit in.

    ``ui/src/lib/messageTypes.ts`` imports the repository-root message-type
    catalog and Vite inlines it into the browser bundle, so a commit touching
    only that catalog changes the artifact. A ``ui/``-only hash reads identical
    and skips the rebuild, leaving the environment with a backend on the new
    message-type policy and a front end still applying the old one.
    """
    (tmp_path / "ui" / "src").mkdir(parents=True)
    (tmp_path / "ui" / "src" / "messageTypes.ts").write_text(
        "import catalog from '../../vibe/message_types.json';\n",
        encoding="utf-8",
    )
    catalog = tmp_path / "vibe" / "message_types.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text('{"version": 1}\n', encoding="utf-8")
    write_ui_builder_stage(tmp_path, external=["vibe/message_types.json"])

    before = incus_regression.compute_fingerprints(tmp_path)["ui_source"]
    catalog.write_text('{"version": 2}\n', encoding="utf-8")

    assert incus_regression.compute_fingerprints(tmp_path)["ui_source"] != before


def test_this_checkout_declares_the_message_type_catalog_as_a_ui_build_input() -> None:
    """The fixture above proves the mechanism; this proves the answer is real.

    Read against this repository rather than a synthetic tree, so the one import
    that actually escapes ``ui/`` today has to be in the set.
    """
    repo_root = Path(incus_regression.__file__).resolve().parent.parent

    assert "vibe/message_types.json" in incus_regression.ui_external_build_inputs(repo_root)


def test_declaring_nothing_outside_ui_is_an_answer_but_an_unreadable_stage_is_not(tmp_path: Path) -> None:
    """An empty set is a real answer here, and a missing declaration must not be.

    The escaping inputs are read from a declaration the repository maintains --
    the ``ui-builder`` stage builds from a context holding only ``ui/``, and
    ``npm run build`` fails when its ``COPY`` lines and the real imports
    disagree -- so "the stage declares nothing outside ``ui/``" is a state that
    can legitimately hold. A Dockerfile that no longer has the stage is
    different in kind: answering "nothing" there would narrow the input set to a
    hash that keeps matching, and the UI would never be rebuilt again.
    """
    write_ui_builder_stage(tmp_path)
    assert incus_regression.ui_external_build_inputs(tmp_path) == []

    (tmp_path / "Dockerfile").write_text(
        "FROM python:3.12-slim AS base\nCOPY pyproject.toml /app/pyproject.toml\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError):
        incus_regression.ui_external_build_inputs(tmp_path)


def test_source_sync_excludes_regression_secret_file(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / ".env.regression").write_text("OPENAI_API_KEY=secret\n", encoding="utf-8")
    (tmp_path / "vibe").mkdir()
    (tmp_path / "vibe" / "ui_server.py").write_text("print('ok')\n", encoding="utf-8")

    names = copied_source_names(monkeypatch, tmp_path)

    assert ".env.regression" not in names
    assert "vibe/ui_server.py" in names


def test_source_sync_excludes_all_local_env_files(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / ".env.e2e").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / ".env.preview.local").write_text("SECRET=2\n", encoding="utf-8")
    (tmp_path / "ui").mkdir()
    (tmp_path / "ui" / ".env.local").write_text("SECRET=3\n", encoding="utf-8")
    (tmp_path / "vibe").mkdir()
    (tmp_path / "vibe" / "ui_server.py").write_text("print('ok')\n", encoding="utf-8")

    names = copied_source_names(monkeypatch, tmp_path)

    assert ".env.e2e" not in names
    assert ".env.preview.local" not in names
    assert "ui/.env.local" not in names


@pytest.mark.parametrize("shape", ["file", "directory", "symlink"])
def test_source_sync_removes_host_artifacts_but_preserves_runtime_trees(tmp_path, monkeypatch, shape):
    source, deployed, outside = (tmp_path / name for name in ("source", "deployed", "outside"))
    for root in (source, deployed, outside):
        root.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_text("not deployed source")
    obsolete = [
        ".env", "ui/.env.local", "nested/source/.env.preview.local",
        ".DS_Store", "ui/src/.DS_Store", ".bot.pid", ".gstack", ".tmp",
        "vibe/_version.py", "vibe/show_runtime_manifest.json",
    ]
    hosts = []
    for relative in obsolete:
        host = source / relative
        host.parent.mkdir(parents=True, exist_ok=True)
        if relative in {".gstack", ".tmp"}:
            host.mkdir()
            host = host / "tool-state"
        host.write_text("host-only fixture secret")
        hosts.append(host)
        receiver = deployed / relative
        receiver.parent.mkdir(parents=True, exist_ok=True)
        if shape == "directory":
            receiver.mkdir()
            (receiver / "old-secret").write_text("old fixture secret")
        elif shape == "symlink":
            receiver.symlink_to(outside, target_is_directory=True)
        else:
            receiver.write_text("old fixture secret")
    protected = [
        deployed / "ui/node_modules/pkg/.env",
        deployed / "ui/node_modules/pkg/.DS_Store",
        deployed / ".runtime/.env.local",
        deployed / ".runtime/.bot.pid",
    ]
    for path in protected:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("runtime-owned fixture")
    before = {path: path.stat().st_ctime_ns for path in [sentinel, *protected, *hosts]}

    local_source_sync(monkeypatch, source, deployed)

    assert all(incus_regression.should_exclude(relative) for relative in obsolete)
    assert all(not os.path.lexists(deployed / relative) for relative in obsolete)
    assert all(host.read_text() == "host-only fixture secret" for host in hosts)
    assert all(path.stat().st_ctime_ns == timestamp for path, timestamp in before.items())
    assert sentinel.read_text() == "not deployed source"


def test_source_sync_keeps_uncommitted_inputs_and_nested_artifact_fixtures(tmp_path, monkeypatch):
    """Do not turn the host-artifact policy into gitignore or basename filtering."""
    source, deployed = (tmp_path / name for name in ("source", "deployed"))
    source.mkdir()
    deployed.mkdir()
    inputs = [
        "draft.py", "新目录/未提交.py",
        "fixtures/vibe/_version.py", "fixtures/vibe/show_runtime_manifest.json",
        "fixtures/.bot.pid", "fixtures/.gstack/example", "fixtures/.tmp/example",
        "fixtures/desktop/target/example", "desktop/src/main.rs",
    ]
    (source / ".gitignore").write_text("draft.py\n")
    for relative in inputs:
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("source fixture")

    local_source_sync(monkeypatch, source, deployed)

    assert all(not incus_regression.should_exclude(relative) for relative in inputs)
    assert all((deployed / relative).read_text() == "source fixture" for relative in inputs)


@pytest.mark.parametrize("shape", ["directory", "symlink", "dangling-symlink"])
def test_source_sync_omits_desktop_builds_and_removes_stale_copies(tmp_path, monkeypatch, shape):
    """Build output is host-only, including links to external or missing trees."""
    source, deployed, outside = (tmp_path / name for name in ("source", "deployed", "outside"))
    for root in (source, deployed, outside):
        root.mkdir()
    sentinel = outside / "artifact"
    sentinel.write_text("external build output")
    host = source / "desktop/target"
    receiver = deployed / "desktop/target"
    for entry in (host, receiver):
        entry.parent.mkdir()
        if shape == "directory":
            entry.mkdir()
            (entry / "artifact").write_text("local build output")
        else:
            entry.symlink_to(outside if shape == "symlink" else outside / "missing", target_is_directory=True)
    host_before = host.lstat()
    sentinel_before = sentinel.stat()

    local_source_sync(monkeypatch, source, deployed)

    assert not os.path.lexists(receiver)
    assert incus_regression.should_exclude("desktop/target")
    assert incus_regression.should_exclude("desktop/target/debug/artifact")
    assert host.lstat().st_ino == host_before.st_ino
    assert host.lstat().st_ctime_ns == host_before.st_ctime_ns
    if shape == "directory":
        assert (host / "artifact").read_text() == "local build output"
    else:
        assert host.readlink() == (outside if shape == "symlink" else outside / "missing")
    assert sentinel.read_text() == "external build output"
    assert sentinel.stat().st_ctime_ns == sentinel_before.st_ctime_ns


def test_source_sync_leaves_only_empty_parents_of_excluded_caches(tmp_path, monkeypatch):
    source, deployed = (tmp_path / name for name in ("source", "deployed"))
    source.mkdir()
    deployed.mkdir()
    (source / "empty").mkdir()
    cache = source / "retired/nested/__pycache__/old.pyc"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"host bytecode")
    target_cache = deployed / "ui/node_modules/pkg/cache"
    target_cache.parent.mkdir(parents=True)
    target_cache.write_bytes(b"target dependency")
    before = target_cache.stat().st_ctime_ns
    (source / "app.py").write_text("source")

    local_source_sync(monkeypatch, source, deployed)

    # Empty directories have no versioned content; compare files and links,
    # without changing rsync's deletion traversal or target-cache protection.
    entries = {
        path.relative_to(deployed).as_posix()
        for path in deployed.rglob("*") if path.is_symlink() or not path.is_dir()
    }
    assert entries == {"app.py", "ui/node_modules/pkg/cache"}
    assert (deployed / "app.py").read_text() == "source"
    assert target_cache.read_bytes() == b"target dependency"
    assert target_cache.stat().st_ctime_ns == before
    assert cache.read_bytes() == b"host bytecode"
    assert (source / "empty").is_dir()


def test_synced_source_imports_without_host_generated_version(tmp_path, monkeypatch):
    source, deployed = (tmp_path / name for name in ("source", "deployed"))
    (source / "vibe").mkdir(parents=True)
    deployed.mkdir()
    shutil.copyfile(SCRIPT_PATH.parent.parent / "vibe/__init__.py", source / "vibe/__init__.py")
    (source / "vibe/_version.py").write_text("raise RuntimeError('host build must not be imported')\n")

    local_source_sync(monkeypatch, source, deployed)
    result = subprocess.run(
        [
            sys.executable, "-I", "-B", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import vibe; print(vibe.__version__)",
            str(deployed),
        ],
        check=True, capture_output=True, text=True,
    )

    assert not (deployed / "vibe/_version.py").exists()
    assert result.stdout.strip() == "0.0.0.dev0"


def test_source_sync_can_include_existing_ui_dist_when_build_is_skipped(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "ui" / "dist" / "assets").mkdir(parents=True)
    (tmp_path / "ui" / "dist" / "index.html").write_text("<html></html>\n", encoding="utf-8")
    (tmp_path / "ui" / "dist" / "assets" / "app.js").write_text("console.log('ok')\n", encoding="utf-8")

    names = copied_source_names(monkeypatch, tmp_path, include_ui_dist=True)

    assert "ui/dist/index.html" in names
    assert "ui/dist/assets/app.js" in names


def test_sync_source_clears_stale_files_even_without_clean(tmp_path: Path) -> None:
    commands = []

    class RecordingRunner:
        dry_run = True

        def run(self, command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.sync_source(RecordingRunner(), target, tmp_path, remote=None, clean=False)

    joined = "\n".join(" ".join(command) for command in commands)
    assert "rsync -rltp --delete --stats" in joined
    assert "rm -rf" not in joined
    assert "--checksum" not in joined
    for kept in incus_regression.UI_NON_SOURCE_DIRS:
        assert f"--exclude=ui/{kept}" in joined or f"--exclude={kept}" in joined


def test_source_sync_writes_as_service_user_and_preserves_unshipped_trees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    deployed = tmp_path / "deployed"
    source.mkdir()
    deployed.mkdir()
    (source / "ui").mkdir()
    (source / "ui" / "entry.js").write_text("new source", encoding="utf-8")
    (source / "tool").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (source / "tool").chmod(0o755)
    (source / "tool-link").symlink_to("tool")
    seed_source_tree(deployed)
    preserved = {
        path: path.lstat()
        for name in incus_regression.UI_NON_SOURCE_DIRS
        for path in (deployed / "ui" / name).rglob("*")
    }
    transport = local_source_sync(monkeypatch, source, deployed)

    assert ["sudo", "-H", "-u", "avibe"] == list(transport[transport.index("sudo"):][:4])
    assert transport[transport.index("--mode") + 1] == "non-interactive"
    assert "-T" not in transport  # Incus rejects -T together with --mode.
    assert (deployed / "ui" / "entry.js").read_text() == "new source"
    assert stat.S_IMODE((deployed / "tool").stat().st_mode) == 0o755
    assert (deployed / "tool-link").readlink() == Path("tool")
    assert (deployed / "tool").stat().st_uid == os.getuid()
    assert not (deployed / "stale.py").exists()
    assert all(path.lstat().st_ctime_ns == before.st_ctime_ns for path, before in preserved.items())


def test_sync_source_without_clean_keeps_every_ui_non_source_dir(tmp_path: Path, monkeypatch) -> None:
    """A sync must leave ui/node_modules and ui/dist for the fingerprints to judge.

    Deleting them makes ``npm ci`` and ``npm run build`` unconditional, which is
    the single largest cost of an update whose front end did not change.
    """
    source = tmp_path / "source"
    deployed = tmp_path / "deployed"
    source.mkdir()
    seed_source_tree(deployed)
    local_source_sync(monkeypatch, source, deployed)

    assert sorted(p.name for p in (deployed / "ui").iterdir()) == sorted(incus_regression.UI_NON_SOURCE_DIRS)
    assert not (deployed / "stale.py").exists()
    assert not (deployed / "stale-dir").exists()
    assert not (deployed / "ui" / "src").exists()


def test_sync_source_with_clean_wipes_the_ui_dirs_too(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    deployed = tmp_path / "deployed"
    source.mkdir()
    seed_source_tree(deployed)
    local_source_sync(monkeypatch, source, deployed, clean=True)

    assert list(deployed.iterdir()) == []


@pytest.mark.parametrize("include_ui_dist", [False, True])
def test_a_sync_only_preserves_what_it_does_not_ship(tmp_path: Path, include_ui_dist: bool, monkeypatch) -> None:
    """Preservation is for what the sync does not carry; equality is for what it does."""
    source = tmp_path / "source"
    deployed = tmp_path / "deployed"
    seed_source_tree(source)
    seed_source_tree(deployed)
    names = copied_source_names(monkeypatch, source, include_ui_dist=include_ui_dist)
    shipped = {name for name in incus_regression.UI_NON_SOURCE_DIRS if f"ui/{name}" in names}

    for name in incus_regression.UI_NON_SOURCE_DIRS:
        (source / "ui" / name / "marker").unlink()
    local_source_sync(monkeypatch, source, deployed, include_ui_dist=include_ui_dist)
    preserved = {name for name in incus_regression.UI_NON_SOURCE_DIRS if (deployed / "ui" / name / "marker").exists()}

    assert preserved == set(incus_regression.UI_NON_SOURCE_DIRS) - shipped
    assert shipped or not include_ui_dist
    for name in shipped:
        assert not (deployed / "ui" / name / "marker").exists(), f"ui/{name} kept stale source"
    for name in preserved:
        assert (deployed / "ui" / name / "marker").exists(), f"ui/{name} was wiped for the build to recreate"


def seed_source_tree(source_root: Path) -> None:
    """A deployed source tree holding stale files, sources, and the UI's non-source dirs."""
    for relative in ("stale.py", "stale-dir/old.txt", "ui/src/App.tsx"):
        path = source_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    for name in incus_regression.UI_NON_SOURCE_DIRS:
        (source_root / "ui" / name).mkdir(parents=True, exist_ok=True)
        (source_root / "ui" / name / "marker").write_text("x", encoding="utf-8")


def copied_source_names(monkeypatch, source: Path, **options) -> set[str]:
    deployed = source.with_name(source.name + "-copy")
    deployed.mkdir()
    local_source_sync(monkeypatch, source, deployed, **options)
    return {path.relative_to(deployed).as_posix() for path in deployed.rglob("*")}


def local_source_sync(monkeypatch, source: Path, deployed: Path, **options) -> tuple[str, ...]:
    """Exercise real rsync and its argv transport, replacing only Incus itself."""
    transports = []

    def local_transport(*args, **kwargs):
        transports.append(args)
        return ["env"]

    with monkeypatch.context() as patch:
        patch.setattr(incus_regression, "SOURCE_DIR", str(deployed))
        patch.setattr(incus_regression, "incus", local_transport)
        patch.setattr(incus_regression, "root_exec", lambda target, command, **kw: ["bash", "-c", command])
        target = incus_regression.RegressionTarget("master", "master", "avr-master", "avibe-master", 15130, "127.0.0.1", 5123)
        incus_regression.sync_source(
            incus_regression.Runner(), target, source, remote=None,
            clean=options.pop("clean", False), **options,
        )
    return transports[0]


def test_repeated_source_sync_leaves_unchanged_files_untouched(tmp_path, monkeypatch):
    source, deployed = tmp_path / "source", tmp_path / "deployed"
    source.mkdir()
    deployed.mkdir()
    (source / "unchanged.py").write_text("same source\n")
    (source / "changed.py").write_text("before\n")
    local_source_sync(monkeypatch, source, deployed)
    def file_identity(path):
        value = path.stat()
        return value.st_ino, value.st_mtime_ns, value.st_size

    before = {path.name: file_identity(path) for path in deployed.iterdir()}
    local_source_sync(monkeypatch, source, deployed)
    assert all(file_identity(path) == before[path.name] for path in deployed.iterdir())
    (source / "changed.py").write_text("after, with new contents\n")
    local_source_sync(monkeypatch, source, deployed)
    assert (deployed / "changed.py").read_text() == "after, with new contents\n"
    assert file_identity(deployed / "unchanged.py") == before["unchanged.py"]


def test_source_sync_prunes_virtualenv_and_protects_symlink_targets(tmp_path, monkeypatch):
    source, deployed, outside = (tmp_path / name for name in ("source", "deployed", "outside"))
    for directory in (source, deployed, outside):
        directory.mkdir()
    (outside / "sentinel").write_text("do not change")
    (deployed / "package").symlink_to(outside, target_is_directory=True)
    (source / "package").mkdir()
    (source / "package" / "new.py").write_text("new")
    (source / "custom-env").mkdir()
    (source / "custom-env" / "pyvenv.cfg").write_text("home = test")
    (source / "custom-env" / "private").write_text("not source")
    (source / ".env.regression").write_text("not source")
    local_source_sync(monkeypatch, source, deployed)
    assert (deployed / "package" / "new.py").read_text() == "new"
    assert not (deployed / "package").is_symlink()
    assert list(outside.iterdir()) == [outside / "sentinel"]
    assert (outside / "sentinel").read_text() == "do not change"
    assert not (deployed / "custom-env").exists()
    assert not (deployed / ".env.regression").exists()


@pytest.mark.parametrize("initial,updated", [("file", "directory"), ("directory", "file"), ("file", "link"), ("link", "file")])
def test_source_sync_converges_type_changes(tmp_path, monkeypatch, initial, updated):
    source, deployed = tmp_path / "source", tmp_path / "deployed"
    source.mkdir()
    deployed.mkdir()

    def make(kind):
        entry = source / "entry"
        if kind == "file":
            entry.write_text("source contents")
        elif kind == "directory":
            entry.mkdir()
            (entry / "child").write_text("child contents")
        else:
            entry.symlink_to("link-target")

    make(initial)
    local_source_sync(monkeypatch, source, deployed)
    if initial == "directory":
        shutil.rmtree(source / "entry")
    else:
        (source / "entry").unlink()
    make(updated)
    local_source_sync(monkeypatch, source, deployed)
    entry = deployed / "entry"
    if updated == "file":
        assert not entry.is_symlink()
        assert entry.read_text() == "source contents"
    elif updated == "directory":
        assert (entry / "child").read_text() == "child contents"
    else:
        assert entry.readlink() == Path("link-target")


def test_io_slot_serializes_environments_and_releases_after_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(incus_regression, "git_common_root", lambda root: tmp_path)
    with pytest.raises(RuntimeError, match="update failed"):
        with incus_regression.regression_io_lock(tmp_path / "branch-a", None, dry_run=False):
            with pytest.raises(incus_regression.RegressionError, match="Another run holds"):
                with incus_regression.target_update_lock(
                    tmp_path / "branch-b", None, "shared-io", dry_run=False, blocking=False,
                ):
                    pytest.fail("overlapping heavy update")
            # Independent daemon slots do not contend.
            with incus_regression.regression_io_lock(tmp_path, "other-daemon", dry_run=False):
                pass
            raise RuntimeError("update failed")
    with incus_regression.target_update_lock(tmp_path, None, "shared-io", dry_run=False, blocking=False):
        pass


def test_io_slot_dry_run_has_no_lock_file(tmp_path, monkeypatch):
    monkeypatch.setattr(incus_regression, "git_common_root", lambda root: tmp_path)
    with incus_regression.regression_io_lock(tmp_path, None, dry_run=True):
        pass
    assert not (tmp_path / ".runtime").exists()


def test_ui_public_assets_are_part_of_source_fingerprint(tmp_path: Path) -> None:
    write_ui_builder_stage(tmp_path)
    (tmp_path / "ui" / "src").mkdir(parents=True)
    (tmp_path / "ui" / "public").mkdir(parents=True)
    (tmp_path / "ui" / "public" / "push-sw.js").write_text("one\n", encoding="utf-8")

    before = incus_regression.compute_fingerprints(tmp_path)["ui_source"]
    (tmp_path / "ui" / "public" / "push-sw.js").write_text("two\n", encoding="utf-8")
    after = incus_regression.compute_fingerprints(tmp_path)["ui_source"]

    assert before != after


def test_legacy_voice_realtime_build_flag_does_not_change_ui_fingerprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_ui_builder_stage(tmp_path)
    monkeypatch.setenv("REGRESSION_VOICE_REALTIME_ENABLED", "false")
    before = incus_regression.compute_fingerprints(tmp_path)["ui_source"]

    monkeypatch.setenv("REGRESSION_VOICE_REALTIME_ENABLED", "true")
    after = incus_regression.compute_fingerprints(tmp_path)["ui_source"]

    assert before == after


def test_runtime_env_payload_maps_show_runtime_and_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REGRESSION_SHOW_RUNTIME_ARCHIVE_PATH", "/tmp/show-runtime.tgz")
    monkeypatch.setenv("REGRESSION_SLACK_CHANNEL", "C123")
    monkeypatch.setenv("REGRESSION_VOICE_REALTIME_ENABLED", "false")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    runner_env, operator_env = incus_regression.runtime_env(None, seed="regression")
    payload = {**runner_env, **operator_env}

    assert payload["SETUPTOOLS_SCM_PRETEND_VERSION"] == "0.0.0.dev0"
    assert payload["SETUPTOOLS_SCM_PRETEND_VERSION_FOR_AVIBE_OS"] == "0.0.0.dev0"
    assert payload["AVIBE_ALLOW_DEV_STATE_MIGRATION"] == "1"
    assert payload["VIBE_SHOW_RUNTIME_SOURCE"] == "archive"
    assert payload["VIBE_SHOW_RUNTIME_ARCHIVE_PATH"] == "/home/avibe/.cache/avibe-regression/vibe-show-runtime-node.tgz"
    assert payload["REGRESSION_SLACK_CHANNEL"] == "C123"
    assert "VITE_VOICE_REALTIME_ENABLED" not in payload
    assert "REGRESSION_VOICE_REALTIME_ENABLED" not in payload
    assert payload["OPENAI_API_KEY"] == "sk-test"


@pytest.mark.parametrize("legacy_source", ["github", "github-source"])
def test_runtime_env_payload_migrates_legacy_github_source(
    monkeypatch: pytest.MonkeyPatch,
    legacy_source: str,
) -> None:
    monkeypatch.setenv("REGRESSION_SHOW_RUNTIME_SOURCE", legacy_source)

    runner_env, _operator_env = incus_regression.runtime_env(None, seed="regression")

    assert runner_env["VIBE_SHOW_RUNTIME_SOURCE"] == "archive"


def test_runtime_env_payload_ignores_legacy_regression_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REGRESSION_SHOW_RUNTIME_ARCHIVE_PATH", raising=False)
    monkeypatch.delenv("REGRESSION_SLACK_CHANNEL", raising=False)
    monkeypatch.setenv("THREE_REGRESSION_SHOW_RUNTIME_ARCHIVE_PATH", "/tmp/legacy.tgz")
    monkeypatch.setenv("THREE_REGRESSION_SLACK_CHANNEL", "CLEGACY")

    runner_env, operator_env = incus_regression.runtime_env(None, seed="regression")
    payload = {**runner_env, **operator_env}

    assert payload["VIBE_SHOW_RUNTIME_ARCHIVE_PATH"] == "/home/avibe/.cache/avibe-regression/vibe-show-runtime-node.tgz"
    assert "REGRESSION_SLACK_CHANNEL" not in payload
    assert "THREE_REGRESSION_SLACK_CHANNEL" not in payload


def test_runtime_env_payload_forces_container_ui_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REGRESSION_UI_HOST", "192.168.2.3")
    monkeypatch.setenv("THREE_REGRESSION_UI_HOST", "10.1.2.3")

    runner_env, operator_env = incus_regression.runtime_env(None, seed="regression")

    assert runner_env["REGRESSION_UI_HOST"] == "127.0.0.1"
    assert "REGRESSION_UI_HOST" not in operator_env


def test_load_env_file_accepts_export_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env.regression"
    env_file.write_text("export REGRESSION_SLACK_CHANNEL=C123\n", encoding="utf-8")
    monkeypatch.delenv("REGRESSION_SLACK_CHANNEL", raising=False)

    loaded = incus_regression.load_env_file(tmp_path, env_file)

    assert loaded.path == env_file
    assert incus_regression.os.environ["REGRESSION_SLACK_CHANNEL"] == "C123"


def test_load_env_file_ignores_legacy_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env.three-regression"
    env_file.write_text("export THREE_REGRESSION_SLACK_CHANNEL=C123\n", encoding="utf-8")
    monkeypatch.delenv("REGRESSION_SLACK_CHANNEL", raising=False)
    monkeypatch.delenv("THREE_REGRESSION_SLACK_CHANNEL", raising=False)

    loaded = incus_regression.load_env_file(tmp_path, None)

    assert loaded is None
    assert "THREE_REGRESSION_SLACK_CHANNEL" not in incus_regression.os.environ


def test_require_runtime_seed_env_fails_fast_for_blank_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "  ")

    with pytest.raises(SystemExit) as excinfo:
        incus_regression.require_runtime_seed_env()

    assert "ANTHROPIC_API_KEY" in str(excinfo.value)
    assert "OPENAI_API_KEY" in str(excinfo.value)


def test_require_runtime_seed_env_checks_platform_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "REGRESSION_SLACK_BOT_TOKEN",
        "REGRESSION_SLACK_APP_TOKEN",
        "REGRESSION_DISCORD_BOT_TOKEN",
        "REGRESSION_FEISHU_APP_ID",
        "REGRESSION_FEISHU_APP_SECRET",
    ):
        monkeypatch.setenv(key, "set")
    monkeypatch.setenv("REGRESSION_FEISHU_APP_SECRET", "")

    with pytest.raises(SystemExit) as excinfo:
        incus_regression.require_runtime_seed_env()

    assert "REGRESSION_FEISHU_APP_SECRET" in str(excinfo.value)


def test_require_runtime_seed_env_rejects_legacy_platform_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "set")
    monkeypatch.setenv("OPENAI_API_KEY", "set")
    for key in incus_regression.required_platform_seed_envs():
        monkeypatch.delenv(key, raising=False)
        legacy_key = "THREE_" + key
        monkeypatch.setenv(legacy_key, "legacy")

    with pytest.raises(SystemExit) as excinfo:
        incus_regression.require_runtime_seed_env()

    assert "REGRESSION_SLACK_BOT_TOKEN" in str(excinfo.value)


def test_env_file_replaces_shell_values_for_the_keys_it_defines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The env file, not whatever the operator's shell exported, decides the keys it defines.

    An agent session exports its own ANTHROPIC_* and OPENAI_*; when those won, the
    instance received credentials nobody had declared for it. A key the file
    leaves empty is defined too, and a key it does not mention stays the shell's.
    """
    env_file = tmp_path / ".env.regression"
    env_file.write_text(
        "ANTHROPIC_API_KEY=file-key\nANTHROPIC_BASE_URL=\nOPENAI_API_KEY=sk-equal\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "shell-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://shell.example")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-equal")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://shell-only.example")

    loaded = incus_regression.load_env_file(tmp_path, env_file)

    assert incus_regression.os.environ["ANTHROPIC_API_KEY"] == "file-key"
    assert incus_regression.os.environ["ANTHROPIC_BASE_URL"] == ""
    assert incus_regression.os.environ["OPENAI_BASE_URL"] == "https://shell-only.example"
    assert loaded.keys == {"ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY"}
    report = capsys.readouterr().err
    assert str(env_file) in report
    assert "for: ANTHROPIC_API_KEY, ANTHROPIC_BASE_URL\n" in report
    for value in ("file-key", "shell-key", "shell.example", "sk-equal"):
        assert value not in report


def test_runtime_env_report_names_the_source_of_each_key_without_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every key written into the instance is attributed to the env file, the shell, or the runner."""
    for key in incus_regression.LLM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "file-key")
    monkeypatch.setenv("OPENAI_API_KEY", "shell-key")
    env_file = incus_regression.EnvFile(tmp_path / ".env.regression", frozenset({"ANTHROPIC_API_KEY"}))

    class RecordingRunner:
        dry_run = False

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="worktree",
        slug="demo",
        project="avr-wt-demo",
        instance="avibe-wt-demo",
        host_port=15200,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.write_runtime_env(RecordingRunner(), target, seed="regression", env_file=env_file, remote=None)

    report = capsys.readouterr().err
    assert f"from {env_file.path}: ANTHROPIC_API_KEY\n" in report
    assert "from shell: OPENAI_API_KEY" in report
    assert "from runner: AVIBE_ALLOW_DEV_STATE_MIGRATION, REGRESSION_UI_HOST, SETUPTOOLS_SCM_PRETEND_VERSION" in report
    assert "file-key" not in report
    assert "shell-key" not in report


@pytest.mark.parametrize(
    ("target_name", "requested", "recorded", "reset_mode", "expected"),
    [
        ("worktree", None, None, "none", "regression"),
        ("worktree", "none", None, "none", "none"),
        ("worktree", None, "none", "none", "none"),
        ("worktree", None, "absent", "none", "regression"),
        ("worktree", "none", "regression", "all", "none"),
        ("worktree", "regression", "none", "all", "regression"),
        ("worktree", "none", "absent", "config", "needs --reset-mode all"),
        ("worktree", "regression", "none", "none", "needs --reset-mode all"),
        ("master", "none", None, "none", "for worktree environments"),
        ("worktree", None, "switching", "none", "did not finish switching"),
        ("worktree", None, "switching", "all", "did not finish switching"),
        ("worktree", "none", "switching", "config", "did not finish switching"),
        ("worktree", "none", "switching", "all", "none"),
        ("worktree", "regression", "switching", "all", "regression"),
    ],
)
def test_seed_mode_belongs_to_the_environment(
    target_name: str, requested: str | None, recorded: str | None, reset_mode: str, expected: str
) -> None:
    """An environment keeps the seed mode it was built with until a full reset replaces its home.

    An update that forgot `--seed none` would otherwise seed CLI logins and
    credentials under the first-run wizard's state, and `--seed none` over a
    seeded home would leave that home's logins behind while claiming a fresh one.
    """
    target = incus_regression.RegressionTarget(
        target=target_name,
        slug="demo",
        project="avr-wt-demo",
        instance="avibe-wt-demo",
        host_port=15200,
        ui_host="127.0.0.1",
        ui_port=5123,
    )
    record = None
    if recorded == "absent":
        record = {"name": target.instance, "config": {}}
    elif recorded is not None:
        record = {"name": target.instance, "config": {incus_regression.SEED_CONFIG_KEY: recorded}}

    if expected in incus_regression.SEED_MODES:
        assert incus_regression.resolve_seed(target, requested=requested, record=record, reset_mode=reset_mode) == expected
    else:
        with pytest.raises(incus_regression.RegressionError, match=expected):
            incus_regression.resolve_seed(target, requested=requested, record=record, reset_mode=reset_mode)


def run_fresh_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: list[str],
    inputs: dict[str, str],
    *,
    requested: str | None,
    recorded: str | None,
    reset_mode: str,
    fail_on: str | None = None,
) -> int:
    """Run `up` for worktree slug `fresh` against a daemon whose instance records `recorded`.

    The operator's credentials are loaded and the platform tokens are absent.
    Every command `up` issues lands in `commands`, and the stdin it writes in
    `inputs` keyed by that command. A command containing `fail_on` fails.
    """
    write_ui_builder_stage(tmp_path)
    inventory = () if recorded is None else ("avr-wt-fresh", "avibe-wt-fresh")
    config = {} if recorded in (None, "regression") else {incus_regression.SEED_CONFIG_KEY: recorded}

    class RecordingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing(*inventory, config=config)

        def run(self, command, *, input_bytes=None, **kwargs):
            commands.append(" ".join(command))
            if input_bytes is not None:
                inputs[commands[-1]] = input_bytes.decode()
            if fail_on is not None and fail_on in commands[-1]:
                raise subprocess.CalledProcessError(1, command)
            if "systemctl show" in commands[-1]:
                return subprocess.CompletedProcess(
                    command, 0, stdout="LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n"
                )
            return subprocess.CompletedProcess(command, 0, stdout="")

    for key in incus_regression.required_platform_seed_envs():
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-operator")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-operator")
    monkeypatch.setenv("REGRESSION_SLACK_BOT_TOKEN", "xoxb-operator")
    env_file = incus_regression.EnvFile(
        tmp_path / ".env.regression",
        frozenset({"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "REGRESSION_SLACK_BOT_TOKEN"}),
    )
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file_arg: env_file)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", RecordingRunner)
    monkeypatch.setattr(incus_regression, "ensure_host_port_available", lambda host, port: None)
    monkeypatch.setattr(incus_regression, "sync_source", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "compute_fingerprints", lambda repo_root: {})
    monkeypatch.setattr(incus_regression, "update_dependencies_and_build", lambda *args, **kwargs: set())
    monkeypatch.setattr(incus_regression, "prepare_show_runtime", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "restart_and_verify", lambda *args, **kwargs: None)

    args = argparse.Namespace(
        target="worktree",
        slug="fresh",
        host_port=15210,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode=reset_mode,
        seed=requested,
    )
    return incus_regression.cmd_up(args)


FRESH_SEED_SET = "config set avibe-wt-fresh user.avibe-regression.seed="
FRESH_HOME_WIPE = "rm -rf /home/avibe/.avibe /home/avibe/.vibe_remote /home/avibe/.claude"


@pytest.mark.parametrize(
    ("case", "requested", "recorded", "reset_mode"),
    [
        ("create", "none", None, "none"),
        ("update", None, "none", "none"),
        ("switch", "none", "regression", "all"),
        ("rerun an unfinished switch", "none", "switching", "all"),
    ],
)
def test_fresh_install_environment_gets_no_seed_and_no_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    requested: str | None,
    recorded: str | None,
    reset_mode: str,
) -> None:
    """`--seed none` builds a home the first-run wizard has never seen.

    No platform tokens are asked for, `prepare_regression.py` never runs, and the
    instance's runtime env carries none of the operator's credentials although
    the loaded env file has them -- on creation, on a later update that does not
    repeat the flag, and when an environment is switched by a full reset.
    """
    commands: list[str] = []
    inputs: dict[str, str] = {}

    assert run_fresh_up(
        tmp_path, monkeypatch, commands, inputs, requested=requested, recorded=recorded, reset_mode=reset_mode
    ) == 0

    joined = "\n".join(commands)
    assert "prepare_regression.py --output-root" not in joined
    (runtime_env,) = [payload for command, payload in inputs.items() if "/etc/avibe-regression.env" in command]
    assert "VIBE_SHOW_RUNTIME_SOURCE=archive" in runtime_env
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "REGRESSION_SLACK_BOT_TOKEN"):
        assert name not in runtime_env
    if case == "create":
        assert "--config user.avibe-regression.seed=none" in joined
    marks = [(i, command.rsplit("=", 1)[1]) for i, command in enumerate(commands) if FRESH_SEED_SET in command]
    if reset_mode == "all":
        wipe = next(i for i, command in enumerate(commands) if FRESH_HOME_WIPE in command)
        # The new mode is recorded only once the reset has rebuilt the home.
        assert [mode for _, mode in marks] == ["switching", "none"]
        assert marks[0][0] < wipe < marks[1][0]
        assert "rm -rf /home/avibe/.regression-seed" in joined
    else:
        assert marks == []
        assert FRESH_HOME_WIPE not in joined


def test_an_interrupted_seed_switch_is_never_read_as_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A switch that stops before its reset rebuilt the home leaves no mode for the next `up` to trust.

    Recording the new mode up front let a later plain `up` skip the reset it
    still owed: seeded logins kept under a fresh-install mode, or a fresh home
    under a seeded one. The instance stays marked as switching instead, and
    only the switch itself may run on it.
    """
    commands: list[str] = []

    with pytest.raises(subprocess.CalledProcessError):
        run_fresh_up(
            tmp_path,
            monkeypatch,
            commands,
            {},
            requested="none",
            recorded="regression",
            reset_mode="all",
            fail_on=FRESH_HOME_WIPE,
        )

    assert [command.rsplit("=", 1)[1] for command in commands if FRESH_SEED_SET in command] == ["switching"]


def test_prepare_state_skips_existing_state_without_reset() -> None:
    commands = []

    class RecordingRunner:
        dry_run = False

        def run(self, command, *, check=True, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.run_prepare_state(RecordingRunner(), target, reset_mode="none", seed="regression", remote=None)

    joined = "\n".join(" ".join(command) for command in commands)
    assert "test -f /home/avibe/.avibe/config/config.json" in joined
    assert "prepare_regression.py" not in joined


def test_prepare_state_reseeds_when_reset_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", "openai")

    class RecordingRunner:
        dry_run = False

        def run(self, command, *, check=True, **kwargs):
            commands.append(command)
            if "systemctl show" in " ".join(command):
                return subprocess.CompletedProcess(
                    command, 0, stdout="LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n"
                )
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.run_prepare_state(RecordingRunner(), target, reset_mode="config", seed="regression", remote=None)

    joined = "\n".join(" ".join(command) for command in commands)
    assert "rm -rf /home/avibe/.avibe/config /home/avibe/.avibe/state /home/avibe/.avibe/runtime" in joined
    assert "rm -rf /home/avibe/.regression-seed" in joined
    assert "prepare_regression.py" in joined
    copy_command = next(command for command in commands if "cp -a" in " ".join(command))
    assert "sudo -H -u avibe" in " ".join(copy_command)
    assert "--no-preserve=ownership" in " ".join(copy_command)
    assert "chown" not in " ".join(copy_command)


def test_prepare_state_reset_all_deletes_target_home_before_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", "openai")

    class RecordingRunner:
        dry_run = False

        def run(self, command, *, check=True, **kwargs):
            commands.append(command)
            if "systemctl show" in " ".join(command):
                return subprocess.CompletedProcess(
                    command, 0, stdout="LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n"
                )
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.run_prepare_state(RecordingRunner(), target, reset_mode="all", seed="regression", remote=None)

    joined = "\n".join(" ".join(command) for command in commands)
    assert "rm -rf /home/avibe/.avibe /home/avibe/.vibe_remote" in joined
    assert "/home/avibe/.codex" in joined
    assert "ln -sfn /home/avibe/.avibe /home/avibe/.vibe_remote" in joined


def test_guard_paired_master_reset_rejects_remote_access_state() -> None:
    commands = []

    class PairingRunner:
        dry_run = False

        def run(self, command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout='{"state": "paired"}')

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    with pytest.raises(incus_regression.RegressionError, match="pairing state is present"):
        incus_regression.guard_paired_master_reset(
            PairingRunner(),
            target,
            reset_mode="config",
            allow_reset_paired_master=False,
            remote=None,
        )

    joined = "\n".join(" ".join(command) for command in commands)
    assert "/home/avibe/.avibe/config/config.json" in joined


def test_remote_pairing_probe_detects_nested_vibe_cloud_config(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "remote_access": {
                    "provider": "vibe_cloud",
                    "vibe_cloud": {
                        "enabled": True,
                        "public_url": "https://test-app.avibe.bot",
                        "instance_id": "inst_123",
                        "tunnel_token": "token_123",
                    },
                }
            }
        )
    )

    result = subprocess.run(
        [sys.executable, "-c", incus_regression.remote_pairing_probe_script()],
        check=True,
        capture_output=True,
        env={**os.environ, "AVIBE_REMOTE_PAIRING_CONFIG_PATH": str(config_path)},
        text=True,
    )

    assert json.loads(result.stdout)["state"] == "paired"


def test_remote_pairing_probe_detects_legacy_only_config(tmp_path: Path) -> None:
    missing_new_config = tmp_path / ".avibe" / "config" / "config.json"
    legacy_config = tmp_path / ".vibe_remote" / "config" / "config.json"
    legacy_config.parent.mkdir(parents=True)
    legacy_config.write_text(
        json.dumps(
            {
                "remote_access": {
                    "provider": "vibe_cloud",
                    "vibe_cloud": {
                        "public_url": "https://test-app.avibe.bot",
                    },
                }
            }
        )
    )

    result = subprocess.run(
        [sys.executable, "-c", incus_regression.remote_pairing_probe_script()],
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "AVIBE_REMOTE_PAIRING_CONFIG_PATHS": os.pathsep.join([str(missing_new_config), str(legacy_config)]),
        },
        text=True,
    )

    assert json.loads(result.stdout)["state"] == "paired"


def test_guard_paired_master_reset_fails_closed_when_probe_fails() -> None:
    class BrokenProbeRunner:
        dry_run = False

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="venv missing")

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    with pytest.raises(incus_regression.RegressionError, match="could not be verified safely"):
        incus_regression.guard_paired_master_reset(
            BrokenProbeRunner(),
            target,
            reset_mode="config",
            allow_reset_paired_master=False,
            remote=None,
        )


def test_guard_paired_master_reset_fails_closed_when_probe_json_is_invalid() -> None:
    class InvalidJsonRunner:
        dry_run = False

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="not json")

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    with pytest.raises(incus_regression.RegressionError, match="could not be verified safely"):
        incus_regression.guard_paired_master_reset(
            InvalidJsonRunner(),
            target,
            reset_mode="all",
            allow_reset_paired_master=False,
            remote=None,
        )


def test_guard_paired_master_reset_fails_closed_when_config_is_unreadable() -> None:
    class UnreadableConfigRunner:
        dry_run = False

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout='{"state": "unknown"}')

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    with pytest.raises(incus_regression.RegressionError, match="could not be verified safely"):
        incus_regression.guard_paired_master_reset(
            UnreadableConfigRunner(),
            target,
            reset_mode="config",
            allow_reset_paired_master=False,
            remote=None,
        )


def test_guard_paired_master_reset_allows_verified_unpaired_config() -> None:
    class UnpairedRunner:
        dry_run = False

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout='{"state": "unpaired"}')

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.guard_paired_master_reset(
        UnpairedRunner(),
        target,
        reset_mode="config",
        allow_reset_paired_master=False,
        remote=None,
    )


def test_guard_paired_master_reset_allows_explicit_override() -> None:
    class FailingRunner:
        dry_run = False

        def run(self, command, **kwargs):
            raise AssertionError("override should skip remote status probing")

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.guard_paired_master_reset(
        FailingRunner(),
        target,
        reset_mode="all",
        allow_reset_paired_master=True,
        remote=None,
    )


def test_guard_paired_master_reset_ignores_worktree_targets() -> None:
    class FailingRunner:
        dry_run = False

        def run(self, command, **kwargs):
            raise AssertionError("worktree resets are not protected by master pairing guard")

    target = incus_regression.RegressionTarget(
        target="worktree",
        slug="feature",
        project="avr-wt-feature",
        instance="avibe-wt-feature",
        host_port=15200,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.guard_paired_master_reset(
        FailingRunner(),
        target,
        reset_mode="all",
        allow_reset_paired_master=False,
        remote=None,
    )


def test_write_runtime_env_uses_stdin_not_command_line() -> None:
    commands = []
    inputs = []

    class RecordingRunner:
        dry_run = False

        def run(self, command, *, input_bytes=None, **kwargs):
            commands.append(command)
            inputs.append(input_bytes)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.write_runtime_env(RecordingRunner(), target, seed="regression", env_file=None, remote="lab")

    joined_command = " ".join(commands[0])
    assert commands[0][:5] == ["incus", "--project", "avr-master", "exec", "lab:avibe-master"]
    assert "chown root:avibe /etc/avibe-regression.env" in joined_command
    assert "chmod 0640 /etc/avibe-regression.env" in joined_command
    assert b"VIBE_SHOW_RUNTIME_SOURCE" in inputs[0]
    assert "OPENAI_API_KEY" not in joined_command


def reconcile_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    entries: dict,
    projects: tuple[str, ...],
    instances: tuple[dict, ...],
) -> tuple[Path, list]:
    """Point `reconcile` at a repo with `entries` recorded and `projects` in Incus.

    A record in `instances` may omit `project`, in which case it is placed in the
    project its name implies -- `incus list` always reports one, and only a test
    about misplacement needs to say which. That default substitutes one prefix
    for the other rather than minting a name, so a fixture is free to describe an
    environment whose name the runner would have refused to create: that is
    precisely the environment enumerating from Incus exists to find.
    """

    repo = tmp_path / "repo"
    runtime = repo / ".runtime" / "incus-regression"
    runtime.mkdir(parents=True)
    (runtime / "worktrees.json").write_text(
        json.dumps({"schema_version": 1, "worktrees": entries}), encoding="utf-8"
    )

    commands = []

    class RecordingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        def run(self, command, *, check=True, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0)

        def names(self, command, *, what):
            commands.append(command)
            return list(projects)

        def records(self, command, *, what):
            commands.append(command)
            return [
                {
                    "project": incus_regression.WORKTREE_PROJECT_PREFIX
                    + str(item["name"]).removeprefix(incus_regression.WORKTREE_INSTANCE_PREFIX),
                    **dict(item),
                }
                for item in instances
            ]

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: repo)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", RecordingRunner)
    return runtime / "worktrees.json", commands


def hold_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str = "worktree"):
    """Fake Incus config storage; run the real CLI without any host environment."""
    project, instance = ("avr-master", "avibe-master") if target == "master" else ("avr-wt-eval", "avibe-wt-eval")
    config = {"user.avibe-regression.seed": "regression"}
    commands = []
    _, listing = daemon_listing(project, instance, config=config)

    class RecordingRunner(incus_regression.Runner):
        def records(self, command, *, what):
            return [] if self.dry_run else listing(self, command, what=what)

        def run(self, command, **kwargs):
            if self.dry_run:
                return super().run(command, **kwargs)
            commands.append(command)
            if command[3:5] == ["config", "set"]:
                for setting in command[6:]:
                    key, value = setting.split("=", 1)
                    config[key] = value
            return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setenv("INCUS_CMD", "incus")
    monkeypatch.setattr(incus_regression, "Runner", RecordingRunner)
    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda root: root)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda *args: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    return config, commands


@pytest.mark.parametrize("target", ["worktree", "master"])
@pytest.mark.parametrize("dry_run", [False, True], ids=["apply", "dry-run"])
def test_hold_then_status_and_release_preserve_unrelated_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], target: str, dry_run: bool
) -> None:
    """The CLI persists/shows/releases one instance hold; existing seed tests never cover this marker."""
    config, commands = hold_fixture(tmp_path, monkeypatch, target)
    original = dict(config)
    flags = ["--target", target, "--slug", "eval"] + (["--dry-run"] if dry_run else [])
    before = datetime.now(timezone.utc)
    assert incus_regression.main(["hold", *flags, "--owner", "session-one", "--reason", "Evaluation in progress"]) == 0
    after = datetime.now(timezone.utc)
    capsys.readouterr()
    assert incus_regression.main(["status", *flags]) == 0
    out = capsys.readouterr().out
    if dry_run:
        assert config == original
        assert commands == []
    else:
        since = config["user.avibe-regression.hold.since"]
        assert before <= datetime.fromisoformat(since) <= after
        assert since.endswith("+00:00")
        assert config == {
            **original,
            "user.avibe-regression.hold.owner": "session-one",
            "user.avibe-regression.hold.reason": "Evaluation in progress",
            "user.avibe-regression.hold.since": since,
        }
        assert f"HELD: owner=session-one; reason=Evaluation in progress; since={since}" in out
        assert len([command for command in commands if "set" in command]) == 1
    assert incus_regression.main(["release", *flags]) == 0
    assert {key: value for key, value in config.items() if value} == original
    capsys.readouterr()
    assert incus_regression.main(["status", *flags]) == 0
    assert "HELD:" not in capsys.readouterr().out


@pytest.mark.parametrize("target", ["worktree", "master"])
@pytest.mark.parametrize("dry_run", [False, True], ids=["apply", "dry-run"])
def test_hold_refuses_another_live_owner_unless_taken_over(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
    dry_run: bool,
) -> None:
    """A second owner cannot silently replace a live hold; the same owner may refresh it."""
    config, commands = hold_fixture(tmp_path, monkeypatch, target)
    flags = ["--target", target, "--slug", "eval"]
    assert incus_regression.main(["hold", *flags, "--owner", "smoke-lane", "--reason", "Post-merge smoke"]) == 0
    held = dict(config)
    sets = len([command for command in commands if "set" in command])
    preview = ["--dry-run"] if dry_run else []

    capsys.readouterr()
    assert (
        incus_regression.main(["hold", *flags, *preview, "--owner", "release-lane", "--reason", "RC hand pass"])
        == 1
    )
    assert "already held by smoke-lane" in capsys.readouterr().err
    assert config == held
    assert len([command for command in commands if "set" in command]) == sets

    # The current owner refreshes its own hold without --take-over.
    assert incus_regression.main(["hold", *flags, *preview, "--owner", "smoke-lane", "--reason", "Still smoking"]) == 0
    assert incus_regression.main(
        ["hold", *flags, *preview, "--owner", "release-lane", "--reason", "Agreed handover", "--take-over"]
    ) == 0
    if dry_run:
        assert config == held
    else:
        assert config["user.avibe-regression.hold.owner"] == "release-lane"
        assert config["user.avibe-regression.hold.reason"] == "Agreed handover"


@pytest.mark.parametrize("mode", ["up", "down"])
def test_compatibility_wrapper_passes_hold_owner(tmp_path, mode):
    python = tmp_path / "fake-python"
    python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    python.chmod(0o700)
    flags = [] if mode == "up" else ["--down"]
    result = subprocess.run(
        ["bash", str(SCRIPT_PATH.with_name("run_regression.sh")), "--master", *flags, "--hold-owner", "session-one"],
        env={"PATH": os.defpath, "HOME": str(tmp_path), "PYTHON_BIN": str(python)},
        capture_output=True, text=True, check=True,
    )
    assert result.stdout.splitlines()[1:] == [mode, "--target", "master", "--hold-owner", "session-one"]


@pytest.mark.parametrize("command", ["up", "down"])
@pytest.mark.parametrize("target", ["master", "worktree"])
@pytest.mark.parametrize("dry_run", [False, True], ids=["apply", "dry-run"])
@pytest.mark.parametrize(
    ("held_owner", "supplied_owner"),
    [(None, None), (None, "session-one"), ("session-one", None),
     ("session-one", "session-two"), ("session-one", "session-one"), ("", "unknown")],
    ids=["no-hold", "owner-without-hold", "missing-owner", "different-owner", "matching-owner", "partial-hold"],
)
def test_target_mutations_require_the_hold_owner(
    tmp_path, monkeypatch, capsys, command, target, dry_run, held_owner, supplied_owner
):
    config, commands = hold_fixture(tmp_path, monkeypatch, target)
    if held_owner is not None:
        config.update({
            incus_regression.HOLD_CONFIG_KEYS[0]: held_owner,
            incus_regression.HOLD_CONFIG_KEYS[1]: "Evaluation in progress",
        })
    original = dict(config)
    mutations = []

    def mutate(name):
        def record(*args, **kwargs):
            if not dry_run:
                project = "avr-master" if target == "master" else "avr-wt-eval"
                assert incus_regression.target_run_in_flight(tmp_path, None, project)
            mutations.append(name)
            return set() if name == "update_dependencies_and_build" else None
        return record

    monkeypatch.setattr(incus_regression, "require_source_sync", lambda: None)
    monkeypatch.setattr(incus_regression, "should_seed_state", lambda *a, **kw: False)
    monkeypatch.setattr(incus_regression, "compute_fingerprints", lambda *a: {})
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *a, **kw: {})
    for name in (
        "ensure_project_and_instance", "stop_service_for_update", "write_runtime_env",
        "migrate_legacy_backend_runtimes", "sync_source", "invalidate_fingerprints",
        "update_dependencies_and_build", "run_prepare_state", "normalize_runtime_config",
        "write_metadata", "prepare_show_runtime", "restart_and_verify",
    ):
        monkeypatch.setattr(incus_regression, name, mutate(name))
    flags = [command, "--target", target, "--slug", "eval", "--host-port", "15210"]
    if dry_run:
        flags.append("--dry-run")
    if supplied_owner is not None:
        flags.extend(["--hold-owner", supplied_owner])
    allowed = (held_owner is None and target == "worktree") or (
        bool(held_owner) and held_owner == supplied_owner
    )
    assert incus_regression.main(flags) == (0 if allowed else 1)
    captured = capsys.readouterr()
    assert config == original
    if not allowed:
        assert mutations == [] and commands == []
        assert "+ incus" not in captured.out
        assert not incus_regression.mapping_path(tmp_path).exists()
        if held_owner is None:
            assert "master requires holding it first: hold --target master --owner <you>" in captured.err
        else:
            assert f"is held by {held_owner or 'unknown'}" in captured.err
            assert "Evaluation in progress" in captured.err
    elif command == "up":
        assert "sync_source" in mutations and "restart_and_verify" in mutations
    elif dry_run:
        assert " stop " in captured.out and commands == []
    else:
        assert len(commands) == 1 and "stop" in commands[0]


@pytest.mark.parametrize("dry_run", [False, True])
def test_up_bootstraps_master_only_when_live_inventory_proves_absence(tmp_path, monkeypatch, dry_run):
    _, commands = hold_fixture(tmp_path, monkeypatch, "master")
    reads = []

    def absent(runner, *args):
        reads.append(runner.dry_run)
        return None

    def reached_bootstrap(*args, **kwargs):
        raise RuntimeError("authorized bootstrap")

    monkeypatch.setattr(incus_regression, "instance_record", absent)
    monkeypatch.setattr(incus_regression, "require_source_sync", lambda: None)
    monkeypatch.setattr(incus_regression, "require_runtime_seed_env", lambda: None)
    monkeypatch.setattr(incus_regression, "ensure_host_port_available", lambda *args: None)
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", reached_bootstrap)
    flags = ["up", "--target", "master"] + (["--dry-run"] if dry_run else [])
    with pytest.raises(RuntimeError, match="authorized bootstrap"):
        incus_regression.main(flags)
    assert reads == [False]
    assert commands == []


def test_down_cannot_race_an_in_flight_update(tmp_path, monkeypatch):
    config, commands = hold_fixture(tmp_path, monkeypatch, "master")
    config[incus_regression.HOLD_CONFIG_KEYS[0]] = "mine"
    with incus_regression.target_update_lock(tmp_path, None, "avr-master", dry_run=False):
        args = incus_regression.build_parser().parse_args(["down", "--target", "master", "--hold-owner", "mine"])
        with pytest.raises(incus_regression.RegressionError, match="Another run holds"):
            incus_regression.cmd_down(args)
    assert commands == []


@pytest.mark.parametrize("command", ["up", "down"])
def test_mutation_preview_requires_readable_live_inventory(tmp_path, monkeypatch, capsys, command):
    hold_fixture(tmp_path, monkeypatch, "master")

    def unavailable(*args, **kwargs):
        raise incus_regression.RegressionError("Incus inventory unavailable")

    monkeypatch.setattr(incus_regression, "instance_record", unavailable)
    assert incus_regression.main([command, "--target", "master", "--dry-run", "--hold-owner", "mine"]) == 1
    captured = capsys.readouterr()
    assert "Incus inventory unavailable" in captured.err
    assert "+ incus" not in captured.out


@pytest.mark.parametrize("target", ["worktree", "master"])
@pytest.mark.parametrize("dry_run", [False, True], ids=["apply", "dry-run"])
def test_delete_held_environment_refuses_before_mutation_unless_explicitly_overridden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], target: str, dry_run: bool
) -> None:
    """A persistent hold protects running work, including previews that must not offer its deletion."""
    config, commands = hold_fixture(tmp_path, monkeypatch, target)
    config.update({
        "user.avibe-regression.hold.owner": "session-one",
        "user.avibe-regression.hold.reason": "Evaluation in progress",
        "user.avibe-regression.hold.since": "2026-10-20T12:00:00+00:00",
    })
    original = dict(config)
    flags = ["delete", "--target", target, "--slug", "eval", "--yes"] + (["--dry-run"] if dry_run else [])
    assert incus_regression.main(flags) == 1
    captured = capsys.readouterr()
    assert "session-one" in captured.err and "Evaluation in progress" in captured.err
    assert "--ignore-hold" in captured.err
    assert "+ incus" not in captured.out
    assert commands == []
    assert config == original
    if target == "worktree":
        assert not incus_regression.mapping_path(tmp_path).exists()
    flags.append("--ignore-hold")
    assert incus_regression.main(flags) == 0
    project, instance = ("avr-master", "avibe-master") if target == "master" else ("avr-wt-eval", "avibe-wt-eval")
    expected = [
        ["incus", "--project", project, "delete", instance, "--force"],
        ["incus", "project", "delete", project],
    ]
    if dry_run:
        out = capsys.readouterr().out
        assert all("+ " + shlex.join(command) in out for command in expected)
        assert commands == []
        assert config == original
    else:
        assert commands == expected


@pytest.mark.parametrize(("dry_run", "ignore_hold"), [(False, False), (True, False), (True, True)])
def test_delete_requires_incus_for_live_reads_as_well_as_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], dry_run: bool, ignore_hold: bool
) -> None:
    """A dry-run live read must validate its executable; only an overridden preview is fully offline."""
    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda root: root)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda *args: None)
    monkeypatch.setenv("INCUS_CMD", "/missing/incus")
    monkeypatch.setattr(incus_regression.shutil, "which", lambda executable: None)
    attempted = []

    def missing_executable(command, **kwargs):
        attempted.append(command)
        raise FileNotFoundError(2, "No such file or directory", command[0])

    monkeypatch.setattr(incus_regression.subprocess, "run", missing_executable)
    flags = ["delete", "--target", "worktree", "--slug", "eval", "--yes"]
    if dry_run:
        flags.append("--dry-run")
    if ignore_hold:
        flags.append("--ignore-hold")
    assert incus_regression.main(flags) == (0 if dry_run and ignore_hold else 1)
    assert attempted == []
    err = capsys.readouterr().err
    if not (dry_run and ignore_hold):
        assert "The Incus CLI executable was not found: /missing/incus" in err


def test_reconcile_reports_holds_on_every_observed_instance_without_an_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Untracked and misplaced instances must retain their holds in the inventory report."""
    mapping_path, commands = reconcile_fixture(
        tmp_path, monkeypatch, entries={}, projects=("avr-wt-eval",),
        instances=tuple(
            {
                "name": "avibe-wt-eval", "project": project, "status": "Running",
                "config": {
                    "user.avibe-regression.hold.owner": owner,
                    "user.avibe-regression.hold.reason": "Long evaluation",
                    "user.avibe-regression.hold.since": "2026-10-20T12:00:00+00:00",
                },
            }
            for project, owner in (("avr-wt-eval", "session-one"), ("default", "session-two"))
        ),
    )
    before = mapping_path.read_bytes()
    assert incus_regression.main(["reconcile", "--yes"]) == 0
    out = capsys.readouterr().out
    for project, owner in (("avr-wt-eval", "session-one"), ("default", "session-two")):
        assert (
            f"{project}/avibe-wt-eval: HELD: owner={owner}; "
            "reason=Long evaluation; since=2026-10-20T12:00:00+00:00"
        ) in out
    assert "delete --target worktree --slug eval --yes" in out
    assert "--ignore-hold" not in out
    assert not any("delete" in command for command in commands)
    assert mapping_path.read_bytes() == before


def test_reconcile_reports_environments_incus_holds_without_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mapping_path, commands = reconcile_fixture(
        tmp_path,
        monkeypatch,
        entries={"tracked": {"path": str(tmp_path / "checkout"), "host_port": 52900, "branch": "fix/one"}},
        projects=("default", "avr-master", "avr-wt-tracked", "avr-wt-orphan"),
        instances=(
            {"name": "avibe-master", "status": "Running"},
            {"name": "avibe-wt-orphan", "status": "Running"},
            {"name": "avibe-wt-tracked", "status": "Stopped"},
        ),
    )

    exit_code = incus_regression.cmd_reconcile(
        argparse.Namespace(yes=False, dry_run=False, remote=None)
    )
    out = capsys.readouterr().out

    assert exit_code == 0
    # Enumerating from Incus is the point: an environment created outside the
    # runner has no metadata row, so walking the mapping cannot see it at all.
    assert "orphan  [project, Running]  no runner metadata" in out
    assert "delete --target worktree --slug orphan --yes" in out
    assert "tracked  [project, Stopped]" in out
    assert "delete --target worktree --slug tracked --yes" in out
    # The master environment is not a worktree environment and is never listed.
    assert "2 worktree regression environment(s)" in out
    assert not any(line.startswith("  master ") for line in out.splitlines())
    # Reporting must never delete an environment.
    assert not any("delete" in command for command in commands)
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert set(payload["worktrees"]) == {"tracked"}


def test_reconcile_forgets_metadata_for_environments_incus_no_longer_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # `gone` records a path that still exists, which is exactly the case the old
    # staleness criterion could not see: the path is the checkout the runner was
    # invoked from, not the environment. Incus is what settles it.
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    mapping_path, commands = reconcile_fixture(
        tmp_path,
        monkeypatch,
        entries={
            "gone": {"path": str(checkout), "host_port": 52901, "commit": "b69d287d32f6aaaa"},
            "kept": {"path": str(checkout), "host_port": 52902, "branch": "fix/two"},
        },
        projects=("avr-wt-kept",),
        instances=({"name": "avibe-wt-kept", "status": "Running"},),
    )

    exit_code = incus_regression.cmd_reconcile(
        argparse.Namespace(yes=True, dry_run=False, remote=None)
    )
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "gone  port 52901, detached at b69d287d32f6" in out
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert set(payload["worktrees"]) == {"kept"}
    # Only metadata changes. The environment Incus still holds keeps running.
    assert not any("delete" in command for command in commands)


def test_reconcile_dry_run_keeps_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mapping_path, _ = reconcile_fixture(
        tmp_path,
        monkeypatch,
        entries={"gone": {"path": str(tmp_path / "checkout"), "host_port": 52903}},
        projects=(),
        instances=(),
    )

    exit_code = incus_regression.cmd_reconcile(
        argparse.Namespace(yes=False, dry_run=True, remote=None)
    )
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "needs --yes" in out
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert set(payload["worktrees"]) == {"gone"}


@pytest.mark.parametrize(
    ("yes", "dry_run"),
    [(yes, dry_run) for yes in (False, True) for dry_run in (False, True) if not (yes and not dry_run)],
    ids=lambda value: f"{value}",
)
def test_reconcile_reports_stale_metadata_without_writing_or_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], yes: bool, dry_run: bool
) -> None:
    """Having something to report is what this command is for, not a failure.

    Asserted over every combination that withholds the write -- the whole product
    of the two flags minus the one that asks for it, so a mode cannot be left out
    of the enumeration. `reconcile` used to raise here, which made the documented
    plain command exit non-zero for exactly the case it exists to show: a `&&`
    chain, a CI step, or anyone reading `$?` cannot tell that from the command
    breaking, while the report it just printed says the run went fine. The one
    writing combination is `test_reconcile_forgets_metadata_for_environments…`.
    """
    mapping_path, _ = reconcile_fixture(
        tmp_path,
        monkeypatch,
        entries={"gone": {"path": str(tmp_path / "checkout"), "host_port": 52904}},
        projects=(),
        instances=(),
    )
    before = mapping_path.read_bytes()

    exit_code = incus_regression.cmd_reconcile(
        argparse.Namespace(yes=yes, dry_run=dry_run, remote=None)
    )

    assert exit_code == 0
    assert "gone  port 52904" in capsys.readouterr().out
    assert mapping_path.read_bytes() == before


def test_reconcile_enumerates_through_a_real_listing_under_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # `Runner.names` answers [] for a dry run by contract. If reconcile enumerated
    # through a dry-run runner it would read every recorded environment as gone
    # and offer to forget all of it, so it must build its own real runner.
    seen = []

    class RecordingRunner:
        def __init__(self, *, dry_run=False):
            seen.append(dry_run)
            self.dry_run = dry_run

        def names(self, command, *, what):
            return ["avr-wt-kept"]

        def records(self, command, *, what):
            return [{"name": "avibe-wt-kept", "status": "Running", "project": "avr-wt-kept"}]

    repo = tmp_path / "repo"
    (repo / ".runtime" / "incus-regression").mkdir(parents=True)
    (repo / ".runtime" / "incus-regression" / "worktrees.json").write_text(
        json.dumps({"schema_version": 1, "worktrees": {}}), encoding="utf-8"
    )
    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: repo)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", RecordingRunner)

    exit_code = incus_regression.cmd_reconcile(
        argparse.Namespace(yes=False, dry_run=True, remote=None)
    )

    assert exit_code == 0
    assert seen == [False]
    assert "kept  [project, Running]" in capsys.readouterr().out


def test_reconcile_keeps_a_project_whose_instance_is_already_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Half a footprint is still a footprint. The project owns the slug and has to
    # be reclaimed, and its row still holds the host port, so neither the listing
    # nor the metadata may treat this as an environment Incus no longer has.
    mapping_path, _ = reconcile_fixture(
        tmp_path,
        monkeypatch,
        entries={"half": {"path": str(tmp_path / "checkout"), "host_port": 52905, "branch": "fix/half"}},
        projects=("avr-wt-half",),
        instances=(),
    )

    exit_code = incus_regression.cmd_reconcile(
        argparse.Namespace(yes=True, dry_run=False, remote=None)
    )
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "half  [project, no instance]" in out
    assert "delete --target worktree --slug half --yes" in out
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert set(payload["worktrees"]) == {"half"}


def test_reconcile_does_not_offer_to_delete_a_misplaced_instance_by_slug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # `delete --slug` derives the project from the slug, so an instance living
    # somewhere else is not reachable by it. Printing the command anyway promises
    # a removal that would report success and leave the instance running.
    mapping_path, _ = reconcile_fixture(
        tmp_path,
        monkeypatch,
        entries={},
        projects=(),
        instances=({"name": "avibe-wt-misplaced", "status": "Running", "project": "default"},),
    )

    exit_code = incus_regression.cmd_reconcile(
        argparse.Namespace(yes=True, dry_run=False, remote=None)
    )
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "misplaced  [no project, Running in default]" in out
    assert "delete --target worktree --slug misplaced" not in out
    assert "reclaim it by hand" in out
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert payload["worktrees"] == {}


def test_reconcile_reports_every_instance_sharing_one_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Incus scopes instance names per project, so one name can be two instances.

    A single observation slot keeps whichever the listing mentioned last. If that
    is the convention-project one, the report offers a delete command and says
    nothing about the instance it cannot reach -- the disk stays occupied by
    something the operator was told had been enumerated.
    """
    mapping_path, _ = reconcile_fixture(
        tmp_path,
        monkeypatch,
        entries={},
        projects=("avr-wt-doubled",),
        instances=(
            {"name": "avibe-wt-doubled", "status": "Stopped", "project": "default"},
            {"name": "avibe-wt-doubled", "status": "Running", "project": "avr-wt-doubled"},
        ),
    )

    exit_code = incus_regression.cmd_reconcile(argparse.Namespace(yes=True, dry_run=False, remote=None))
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "doubled  [project, Stopped in default, Running]" in out
    # Both statements are true of this environment at once, so it earns both: the
    # command that reclaims what the convention covers, and the warning about what
    # it does not.
    assert "delete --target worktree --slug doubled" in out
    assert "instance lives in project default, not avr-wt-doubled" in out
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert payload["worktrees"] == {}


def test_reconcile_lists_names_the_runner_would_not_mint_and_offers_only_runnable_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every command the report prints is one the runner accepts, whatever Incus holds.

    An environment the runner did not create had nothing constraining its name,
    so the names below are ones Incus accepts and `--slug` does not. Deriving
    those names from the slug a second time ran them back through the validating
    minter, and `reconcile` raised before printing anything at all -- blinding the
    one command whose purpose is finding environments nobody tracked.

    The command assertion is a property over the whole report rather than a list
    of rejected shapes: too short, too long, a trailing hyphen, and whatever else
    Incus permits form an open set, and the member a list omits is the one that
    ships. Parsing the commands back out of the output also covers report lines
    that do not exist yet.
    """
    too_long = "l" * 41
    mapping_path, _ = reconcile_fixture(
        tmp_path,
        monkeypatch,
        entries={},
        projects=("avr-wt-ab", f"avr-wt-{too_long}", "avr-wt-fine"),
        instances=(
            {"name": "avibe-wt-ab", "status": "Running"},
            {"name": "avibe-wt-fine", "status": "Stopped"},
        ),
    )

    exit_code = incus_regression.cmd_reconcile(argparse.Namespace(yes=True, dry_run=False, remote=None))
    out = capsys.readouterr().out

    assert exit_code == 0
    # Reported at all, which is the regression: three environments exist and the
    # command used to raise on the first one it could not have created.
    assert "3 worktree regression environment(s)" in out
    for slug in ("ab", too_long, "fine"):
        assert f"  {slug}  [" in out

    offered = []
    for line in out.splitlines():
        printed = line.strip()
        if not printed.startswith("python3 scripts/incus_regression.py"):
            continue
        argv = shlex.split(printed)
        if "--slug" in argv:
            offered.append(argv[argv.index("--slug") + 1])
    assert offered == ["fine"]
    for slug in offered:
        # Raises if the report offered a command `delete` would reject.
        incus_regression.validate_slug(slug)

    # What the runner cannot name, it names the objects for instead. A command
    # that exits on its own argument is not a reclamation path.
    assert "  ab: not a slug this runner accepts" in out
    assert "Reclaim by hand: avr-wt-ab, avr-wt-ab/avibe-wt-ab." in out
    assert f"Reclaim by hand: avr-wt-{too_long}." in out
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert payload["worktrees"] == {}


def test_a_prune_keeps_a_row_exactly_while_a_run_holds_its_slug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row survives a `--yes` prune exactly while its slug's lock is held.

    `up` records the slug and its port before it creates the project and the
    instance, so a row in that state has no footprint yet and never had one:
    reading "no footprint" as "stale" releases a port a live `up` is about to
    bind. What identifies such a row is not in the row. It is the update lock the
    run holds from before it writes the row until the environment is built, which
    the kernel drops however that run ends.

    So every recorded shape is seeded against both answers, and only the lock is
    allowed to move the outcome. Seeding rather than listing the exempt shapes is
    the point: each rule that read the row was wrong about a shape its author had
    not thought of. Comparing the two stamps was wrong for a re-reserved slug,
    because `reserve` merges and the previous run's `updated_at` survives, so any
    clock that put it after the new `reserved_at` read a live reservation as
    finished. Requiring a claim was wrong for the reservation v3.0.12 writes,
    which has no claim at all -- seeded here, since a released runner's rows are
    a shipped shape this code has to live with.
    """
    shapes = {
        "no stamps at all": {},
        "reserved, never completed": {"reserved_at": "2026-08-20T05:32:29.994595+00:00"},
        "reserved by a released runner": {
            "reserved_at": "2026-08-20T05:32:29.994595+00:00",
            "branch": "fix/built-by-v3-0-12",
        },
        "completed after reserving": {
            "reserved_at": "2026-08-20T05:32:29.994595+00:00",
            "updated_at": "2026-08-20T05:41:11.000000+00:00",
        },
        "completion older than the reservation over it": {
            "reserved_at": "2026-08-20T05:41:11.000000+00:00",
            "updated_at": "2026-08-20T05:32:29.994595+00:00",
        },
        "completion dated in the future": {
            "reserved_at": "2026-08-20T05:32:29.994595+00:00",
            "updated_at": "2099-01-01T00:00:00.000000+00:00",
        },
        "stamps nothing can parse": {"reserved_at": "yesterday", "updated_at": "soon"},
        "completed, no reservation left": {"updated_at": "2026-08-20T05:41:11.000000+00:00"},
    }

    entries: dict[str, dict] = {}
    building: set[str] = set()
    port = 53000
    for index, (_shape, recorded) in enumerate(sorted(shapes.items())):
        for claimed in (True, False):
            for locked in (True, False):
                slug = f"{'busy' if locked else 'idle'}-{index}-{'claimed' if claimed else 'bare'}"
                entries[slug] = {"path": str(tmp_path / "checkout"), "host_port": port, **recorded}
                port += 1
                if claimed:
                    entries[slug]["claim"] = f"claim-of-{slug}"
                if locked:
                    building.add(slug)
    assert len(entries) == 4 * len(shapes) and len(building) == 2 * len(shapes)

    mapping_path, _ = reconcile_fixture(
        tmp_path, monkeypatch, entries=entries, projects=(), instances=()
    )

    with contextlib.ExitStack() as stack:
        for slug in sorted(building):
            # Held from this process on purpose: `flock` belongs to the open file
            # description, not the process, so the probe's own descriptor
            # conflicts with these exactly as another run's would. A test that
            # had to fork to hold a lock would be testing the fork.
            lock_path = incus_regression.target_lock_path(
                tmp_path / "repo", None, f"{incus_regression.WORKTREE_PROJECT_PREFIX}{slug}"
            )
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = stack.enter_context(lock_path.open("w", encoding="utf-8"))
            incus_regression.fcntl.flock(handle.fileno(), incus_regression.fcntl.LOCK_EX)
        exit_code = incus_regression.cmd_reconcile(argparse.Namespace(yes=True, dry_run=False, remote=None))
        out = capsys.readouterr().out
        payload = json.loads(mapping_path.read_text(encoding="utf-8"))

    assert exit_code == 0
    assert set(payload["worktrees"]) == building
    # And each row is reported under what happened to it, so a kept one is not
    # silence and a dropped one is not a surprise. Read out of the report by
    # section rather than asserted line by line: the sections are what the
    # operator acts on, and every seeded row has to appear in exactly one.
    reported: dict[str, set[str]] = {"kept": set(), "dropped": set()}
    section = None
    for line in out.splitlines():
        if line.endswith("is still holding:"):
            section = "kept"
        elif line.endswith("no longer has:"):
            section = "dropped"
        elif not line.strip():
            section = None
        elif section and line.startswith("  "):
            slug = line.strip().split()[0]
            if slug in entries:
                reported[section].add(slug)
    assert reported == {"kept": building, "dropped": set(entries) - building}


def test_a_slug_is_in_flight_whenever_the_kernel_cannot_say_it_is_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a lock this probe took itself answers "nobody holds this slug".

    A missing lock file is the one real absence: nothing has ever locked that
    slug. Reading it must not create it, or the absence would be spent by the act
    of asking. Everything else -- a lock somebody holds, a file this user cannot
    open, a platform with no `flock` -- is a question left unanswered, and those
    answer "held" for the same reason every unanswered question in `reconcile`
    keeps the row.
    """
    repo = tmp_path / "repo"
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    lock_path = incus_regression.target_lock_path(repo, None, "avr-wt-demo")

    assert incus_regression.target_run_in_flight(repo, None, "avr-wt-demo") is False
    assert not lock_path.exists()

    lock_path.parent.mkdir(parents=True)
    with lock_path.open("w", encoding="utf-8") as handle:
        # An `up` that ended left its lock file behind; the file is not the claim.
        assert incus_regression.target_run_in_flight(repo, None, "avr-wt-demo") is False
        incus_regression.fcntl.flock(handle.fileno(), incus_regression.fcntl.LOCK_EX)
        assert incus_regression.target_run_in_flight(repo, None, "avr-wt-demo") is True
    assert incus_regression.target_run_in_flight(repo, None, "avr-wt-demo") is False

    real_open = os.open

    def refuse(path, flags, *rest):
        if str(path) == str(lock_path):
            raise PermissionError(13, "Permission denied")
        return real_open(path, flags, *rest)

    with monkeypatch.context() as unreadable:
        unreadable.setattr(incus_regression.os, "open", refuse)
        assert incus_regression.target_run_in_flight(repo, None, "avr-wt-demo") is True

    monkeypatch.setattr(incus_regression, "fcntl", None)
    assert incus_regression.target_run_in_flight(repo, None, "avr-wt-demo") is True


def test_a_lock_answers_for_one_daemon_and_local_runs_keep_the_released_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An environment is a daemon and a project -- for locks as much as for rows.

    Project names are per-daemon and every remote has the same ones, so a lock
    keyed on the project alone leaves a `--remote` run indistinguishable from a
    local one holding that slug, and a local `reconcile` reads it as a reason to
    keep a stale row and its port. Asserted over every ordered pair of
    authorities rather than over the one crossing that was reported: a lock held
    under one authority is never evidence under another, and a lock held under
    the same one always is.

    The local path is a cross-version contract on top of that. Every released
    runner locks at `locks/<project>.lock`, and sharing that exact file is the
    whole reason a lock can answer for a run this code did not start, so no
    authority may be spelled into it.
    """
    repo = tmp_path / "repo"
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)

    assert incus_regression.target_lock_path(repo, None, "avr-wt-demo") == (
        incus_regression.runtime_root(repo) / "locks" / "avr-wt-demo.lock"
    )

    authorities = (None, "lab", "other")
    for holder in authorities:
        # Held from this process: `flock` belongs to the open file description, so
        # the probe's own descriptor conflicts exactly as another run's would.
        with incus_regression.target_update_lock(repo, holder, "avr-wt-demo", dry_run=False):
            for asker in authorities:
                assert incus_regression.target_run_in_flight(repo, asker, "avr-wt-demo") is (
                    asker == holder
                )


def test_a_remote_that_is_not_one_name_cannot_leave_the_locks_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--remote` is spelled into a daemon reference and into a lock filename.

    Each holds exactly one name, so the invariant is about what survives the
    parser rather than about which spellings are listed here: whatever it accepts
    puts its lock inside the locks directory. Refused at the normalizer because
    that is the one point both readers are downstream of, and refused as an
    argparse error because `main` catches `RegressionError` only after the parser
    has already run.
    """
    repo = tmp_path / "repo"
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    locks = incus_regression.runtime_root(repo) / "locks"

    # Not vacuous: an ordinary name still gets through, whitespace and all.
    assert incus_regression.normalized_remote("  lab  ") == "lab"
    assert incus_regression.normalized_remote("   ") is None

    for value in ("lab", "lab-2", "lab.local", "a/b", "../evil", "a\\b", "lab:extra", ".", ".."):
        try:
            name = incus_regression.normalized_remote(value)
        except argparse.ArgumentTypeError:
            continue
        assert incus_regression.target_lock_path(repo, name, "avr-wt-demo").parent == locks


def test_reconcile_decides_under_the_mapping_lock_even_when_writing_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The listing, the classification and the write are one decision. A dry run
    # still takes the real lock: every read it makes is real, and its report is
    # what the next `--yes` acts on.
    held = []
    mapping_path, _ = reconcile_fixture(
        tmp_path,
        monkeypatch,
        entries={"gone": {"path": str(tmp_path / "checkout"), "host_port": 52908}},
        projects=(),
        instances=(),
    )

    @contextlib.contextmanager
    def recording_lock(repo_root, *, dry_run):
        held.append(dry_run)
        yield

    monkeypatch.setattr(incus_regression, "worktree_mapping_lock", recording_lock)
    incus_regression.cmd_reconcile(argparse.Namespace(yes=False, dry_run=True, remote=None))

    assert held == [False]
    assert set(json.loads(mapping_path.read_text(encoding="utf-8"))["worktrees"]) == {"gone"}


def test_a_command_takes_the_mapping_lock_only_for_the_daemon_it_describes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock on `worktrees.json` is a claim about one authority, like its rows.

    The commands had learned that about the rows without learning it about the
    lock. `reconcile --remote` held it across two listings of another daemon,
    where this file exposes no rows and writes none, so a slow or unreachable
    remote blocked every local `up` from reserving a port for as long as the
    listing took -- protecting nothing, since nothing of this file's was in the
    span. `up --remote` holds the same span for the same reason.

    Asserted for both commands, in both authorities, and from inside the span
    rather than at the call that opens it: what matters is whether the lock is
    really held while the command is waiting on a daemon.
    """
    held: list[bool] = []
    reconcile_fixture(tmp_path, monkeypatch, entries={}, projects=(), instances=())

    def record_and_report_nothing(runner, metadata):
        held.append(bool(incus_regression._held_mapping_locks))
        return []

    def record_and_stop(*call_args, **kwargs):
        held.append(bool(incus_regression._held_mapping_locks))
        raise RuntimeError("far enough")

    monkeypatch.setattr(incus_regression, "worktree_environments", record_and_report_nothing)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "resolve_target", record_and_stop)

    for remote in (None, "lab"):
        incus_regression.cmd_reconcile(argparse.Namespace(yes=False, dry_run=False, remote=remote))
        with pytest.raises(RuntimeError):
            # `up` names its update lock from the arguments alone, so the stub
            # carries the identity even though the mapping is never reached.
            incus_regression.cmd_up(
                argparse.Namespace(env_file=None, dry_run=False, remote=remote, target="worktree", slug="demo")
            )

    assert held == [True, True, False, False]


def test_reconcile_against_a_remote_reports_one_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A report about one daemon annotates nothing from a file about another.

    `worktrees.json` reserves ports on this machine and records what this
    machine's daemon holds, so a remote inventory and these rows are two
    authorities. Reading them into one report attributes a local row's port,
    branch, and commit to whatever remote environment happens to share its slug,
    and lists local-only rows as environments the remote has lost. So the rows
    are absent from a remote report entirely -- said once, rather than implied by
    every line reading "no runner metadata" -- and `--yes` has nothing to drop.

    The `delete` commands it prints carry `--remote`, or they would name the same
    slug on the wrong daemon.
    """
    mapping_path, _ = reconcile_fixture(
        tmp_path,
        monkeypatch,
        entries={
            # Same slug on both daemons: the case where lending provenance across
            # authorities produces a plausible, wrong line rather than a visible
            # mismatch.
            "elsewhere": {"path": str(tmp_path / "checkout"), "host_port": 52909, "branch": "local/work"},
            "local-only": {"path": str(tmp_path / "checkout"), "host_port": 52910},
        },
        projects=("avr-wt-elsewhere",),
        instances=({"name": "avibe-wt-elsewhere", "status": "Running"},),
    )

    exit_code = incus_regression.cmd_reconcile(
        argparse.Namespace(yes=True, dry_run=False, remote="lab")
    )
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "--slug elsewhere --yes --remote lab" in out
    assert "Runner metadata is not shown: it describes the local Incus daemon, not remote lab." in out
    assert "52909" not in out
    assert "local/work" not in out
    assert "local-only" not in out
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert set(payload["worktrees"]) == {"elsewhere", "local-only"}


def test_delete_round_trips_generated_worktree_slug(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runtime = repo / ".runtime" / "incus-regression"
    runtime.mkdir(parents=True)
    slug = "fix-regression-source-id-3200ccd6"
    project = f"avr-wt-{slug}"
    instance = f"avibe-wt-{slug}"
    mapping_path = runtime / "worktrees.json"
    mapping_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "worktrees": {
                    slug: {
                        "path": str(tmp_path / "missing"),
                        "project": project,
                        "instance": instance,
                        "host_port": 15205,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    commands = []
    listings = []

    class RecordingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        def run(self, command, *, check=True, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0)

        def records(self, command, *, what):
            listings.append((command, what))
            return []

        def names(self, command, *, what):
            return [item["name"] for item in self.records(command, what=what)]

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: repo)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda _repo_root: repo)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda _repo_root, _env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", RecordingRunner)

    exit_code = incus_regression.cmd_delete(
        argparse.Namespace(
            target="worktree",
            slug=slug,
            env_file=None,
            host_port=None,
            ui_host="127.0.0.1",
            ui_port=5123,
            worktree_port_start=15200,
            worktree_port_end=15399,
            dry_run=False,
            remote=None,
            yes=True,
            ignore_hold=False,
        )
    )

    assert exit_code == 0
    assert commands == [
        ["incus", "--project", project, "delete", instance, "--force"],
        ["incus", "project", "delete", project],
    ]
    assert listings == [
        (["incus", "project", "list", "--format", "json"], "Incus projects"),
        (["incus", "project", "list", "--format", "json"], "Incus projects"),
        (["incus", "list", "--all-projects", "--format", "json"], "Incus instances"),
    ]
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert payload["worktrees"] == {}


@pytest.mark.parametrize(
    "delete_codes", [(0, 0), (1, 0), (0, 1), (1, 1)],
    ids=["deleted", "instance-delete-fails", "project-delete-fails", "both-deletes-fail"],
)
@pytest.mark.parametrize(
    "inventory",
    [
        "absent", "project", "instance", "project-and-instance",
        "project-list-fails", "instance-list-fails",
        "unreadable-project-list", "unreadable-instance-list",
    ],
)
def test_delete_keeps_worktree_metadata_until_absence_is_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    delete_codes: tuple[int, int], inventory: str,
) -> None:
    repo = tmp_path / "repo"
    runtime = repo / ".runtime" / "incus-regression"
    runtime.mkdir(parents=True)
    slug = "delete-failed"
    row = {"path": str(repo), "project": f"avr-wt-{slug}", "instance": f"avibe-wt-{slug}", "host_port": 15206}
    other_row = {"host_port": 15207, "claim": "unrelated-reservation"}
    rows = {slug: row, "another-worktree": other_row}
    mapping_path = runtime / "worktrees.json"
    mapping_path.write_text(json.dumps({"schema_version": 1, "worktrees": rows}), encoding="utf-8")
    delete_commands = [
        ["incus", "--project", row["project"], "delete", row["instance"], "--force"],
        ["incus", "project", "delete", row["project"]],
    ]
    listing_commands = [
        ["incus", "project", "list", "--format", "json"],
        ["incus", "list", "--all-projects", "--format", "json"],
    ]
    commands = []
    preflight = [
        listing_commands[0],
        ["incus", "--project", row["project"], "list", "--format", "json"],
    ]

    def run(command, **kwargs):
        assert incus_regression.target_run_in_flight(repo, None, row["project"])
        if len(commands) < len(preflight):
            assert command == preflight[len(commands)]
            objects = [{"name": row["project"]}] if not commands else [{"name": row["instance"], "config": {}}]
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(objects))
        commands.append(command)
        if command in delete_commands:
            assert kwargs["check"] is False
            return subprocess.CompletedProcess(command, delete_codes[delete_commands.index(command)])
        assert command in listing_commands
        kind = "project" if command == listing_commands[0] else "instance"
        if inventory == f"{kind}-list-fails":
            return subprocess.CompletedProcess(command, 1, stderr="daemon unavailable")
        if inventory == f"unreadable-{kind}-list":
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps([{"unexpected": "schema"}]))
        objects = []
        if inventory in {kind, "project-and-instance"}:
            objects.append(
                {"name": row["project"]} if kind == "project"
                else {"name": row["instance"], "project": row["project"], "status": "Running"}
            )
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(objects))

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: repo)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda _repo_root: repo)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda _repo_root, _env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setenv("INCUS_CMD", "incus")
    monkeypatch.setattr(incus_regression.subprocess, "run", run)

    if "list" in inventory:
        with pytest.raises(incus_regression.RegressionError):
            incus_regression.cmd_delete(_delete_args(slug))
    else:
        assert incus_regression.cmd_delete(_delete_args(slug)) == int(any(delete_codes) or inventory != "absent")

    expected_listings = (
        listing_commands[:1] if inventory in {"project-list-fails", "unreadable-project-list"}
        else listing_commands
    )
    assert commands == preflight + delete_commands + expected_listings
    assert not incus_regression.target_run_in_flight(repo, None, row["project"])
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert payload["worktrees"] == ({"another-worktree": other_row} if inventory == "absent" else rows)
    err = capsys.readouterr().err
    if any(delete_codes):
        assert "exited" in err
    if inventory == "absent":
        assert "kept its metadata" not in err


def test_delete_against_a_remote_keeps_the_local_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A removal somewhere else is no evidence about the row describing this machine.

    `worktrees.json` reserves host ports here and records what this machine's
    daemon holds. The same slug can be in use on both daemons, so dropping the
    local row because the remote copy was deleted releases a port a live local
    environment is bound to.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    runtime = repo / ".runtime" / "incus-regression"
    runtime.mkdir(parents=True)
    slug = "shared-slug"
    row = {"path": str(repo), "project": f"avr-wt-{slug}", "instance": f"avibe-wt-{slug}", "host_port": 15207}
    mapping_path = runtime / "worktrees.json"
    mapping_path.write_text(json.dumps({"schema_version": 1, "worktrees": {slug: row}}), encoding="utf-8")

    class RecordingRunner:
        names, records = daemon_listing(row["project"], row["instance"])

        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        def run(self, command, *, check=True, **kwargs):
            return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: repo)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda _repo_root: repo)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda _repo_root, _env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", RecordingRunner)

    exit_code = incus_regression.cmd_delete(
        argparse.Namespace(
            target="worktree",
            slug=slug,
            env_file=None,
            host_port=None,
            ui_host="127.0.0.1",
            ui_port=5123,
            worktree_port_start=15200,
            worktree_port_end=15399,
            dry_run=False,
            remote="lab",
            yes=True,
            ignore_hold=False,
        )
    )

    assert exit_code == 0
    assert "Kept the local metadata" in capsys.readouterr().out
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert payload["worktrees"] == {slug: row}


def _delete_args(slug: str, **overrides) -> argparse.Namespace:
    fields = {
        "target": "worktree",
        "slug": slug,
        "env_file": None,
        "host_port": None,
        "ui_host": "127.0.0.1",
        "ui_port": 5123,
        "worktree_port_start": 15200,
        "worktree_port_end": 15399,
        "dry_run": False,
        "remote": None,
        "yes": True,
        "ignore_hold": False,
    }
    fields.update(overrides)
    return argparse.Namespace(**fields)


def test_deleting_a_slug_another_run_holds_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live run owns its slug, so a delete of it stops instead of taking half of it.

    The half is what makes this worth refusing rather than racing. An `up`
    reserves under this lock and builds for minutes inside it, so a delete
    arriving in that window finds no objects to remove and would remove the row
    anyway -- and `complete` will not restore a row that is no longer the one its
    run reserved, so the environment would finish built, untracked, with its host
    port free for the next slug to take.
    """
    repo = tmp_path / "repo"
    (repo / ".runtime" / "incus-regression").mkdir(parents=True)
    slug = "held-by-someone-else"
    row = {"path": str(repo), "project": f"avr-wt-{slug}", "instance": f"avibe-wt-{slug}", "host_port": 15211}
    mapping_path = repo / ".runtime" / "incus-regression" / "worktrees.json"
    mapping_path.write_text(json.dumps({"schema_version": 1, "worktrees": {slug: row}}), encoding="utf-8")
    commands = []

    class RecordingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        def run(self, command, *, check=True, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: repo)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda _repo_root: repo)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda _repo_root, _env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", RecordingRunner)

    with incus_regression.target_update_lock(repo, None, f"avr-wt-{slug}", dry_run=False):
        with pytest.raises(incus_regression.RegressionError) as excinfo:
            incus_regression.cmd_delete(_delete_args(slug))

    assert "Another run holds the regression update lock" in str(excinfo.value)
    assert commands == []
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert payload["worktrees"] == {slug: row}


def test_delete_holds_the_slug_lock_across_the_objects_and_the_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stated as "the lock is held while each half changes", not as where the `with` sits.

    Both halves are one change to what the slug names, so an interruption between
    them is what has to be impossible -- an environment removed with its row kept
    strands a port, and a row removed with the environment kept hides one. The
    probe is the same one `reconcile` uses, which cannot be satisfied by holding
    the lock somewhere nearby: `flock` conflicts with this process too, so it
    answers for the moment it is asked.
    """
    repo = tmp_path / "repo"
    (repo / ".runtime" / "incus-regression").mkdir(parents=True)
    slug = "deleted-under-lock"
    project = f"avr-wt-{slug}"
    row = {"path": str(repo), "project": project, "instance": f"avibe-wt-{slug}", "host_port": 15212}
    mapping_path = repo / ".runtime" / "incus-regression" / "worktrees.json"
    mapping_path.write_text(json.dumps({"schema_version": 1, "worktrees": {slug: row}}), encoding="utf-8")
    observed = []

    def held() -> bool:
        return incus_regression.target_run_in_flight(repo, None, project)

    class ProbingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        def run(self, command, *, check=True, **kwargs):
            observed.append(("objects", held()))
            return subprocess.CompletedProcess(command, 0)

        def records(self, command, *, what):
            return []

        def names(self, command, *, what):
            return []

    forget = incus_regression.WorktreeMetadata.forget

    def probing_forget(self, slugs):
        observed.append(("row", held()))
        return forget(self, slugs)

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: repo)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda _repo_root: repo)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda _repo_root, _env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", ProbingRunner)
    monkeypatch.setattr(incus_regression.WorktreeMetadata, "forget", probing_forget)

    assert incus_regression.cmd_delete(_delete_args(slug)) == 0

    assert observed == [("objects", True), ("objects", True), ("row", True)]
    # Not vacuous: the same probe is False once the command has released it.
    assert held() is False
    payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert payload["worktrees"] == {}


def test_metadata_about_another_daemon_neither_reads_nor_writes_the_local_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every accessor is bound to the daemon it describes, so `--remote` reaches nothing.

    Stated over the accessor rather than over the commands that use it. A
    predicate each command was expected to consult came first, and being a
    question is what made it forgettable: `up --remote` never asked, and so it
    reserved a host port on this machine, overwrote whatever live local row shared
    its slug, and left that reservation behind for good. Asserting it here covers
    every present and future caller, because the file has no other way in.
    """
    repo = tmp_path / "repo"
    runtime = repo / ".runtime" / "incus-regression"
    runtime.mkdir(parents=True)
    mapping_path = runtime / "worktrees.json"
    recorded = {
        "schema_version": 1,
        "worktrees": {"demo": {"host_port": 15234, "branch": "local/work", "claim": "seeded"}},
    }
    mapping_path.write_text(json.dumps(recorded), encoding="utf-8")
    monkeypatch.setattr(incus_regression, "git_common_root", lambda _repo_root: repo)
    before = mapping_path.read_bytes()

    metadata = incus_regression.WorktreeMetadata(repo, "lab")
    target = incus_regression.RegressionTarget(
        target="worktree",
        slug="demo",
        project="avr-wt-demo",
        instance="avibe-wt-demo",
        host_port=15234,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    assert metadata.owned is False
    assert metadata.rows() == {}
    assert metadata.allocated_ports() == set()
    assert metadata.port_for("demo") is None

    # The seeded row carries the claim these writes name, so each of them would
    # land if authority were ignored -- the file is unchanged because of who the
    # accessor is bound to, not because the writes had nothing to match.
    metadata.reserve(target)
    metadata.complete(target, "seeded", incus_regression.SourceIdentity(branch="demo", commit="a" * 40, dirty=False))
    metadata.release(target, "seeded")
    metadata.forget(["demo"])
    metadata.mutate(lambda worktrees: worktrees.clear())

    assert mapping_path.read_bytes() == before

    # The mirror: the same calls through the owning accessor do reach the file,
    # so the reads and writes above are scoped by authority rather than broken.
    owner = incus_regression.WorktreeMetadata(repo)
    assert owner.port_for("demo") == 15234
    owner.forget(["demo"])
    assert json.loads(mapping_path.read_text(encoding="utf-8"))["worktrees"] == {}


def test_the_mapping_file_has_exactly_one_way_in() -> None:
    """`worktrees.json` is reachable only through the accessor bound to its daemon.

    The enumeration is asserted rather than described, so a sixth access point
    added outside the owner fails here instead of costing a review round. This is
    the whole reason the authority check cannot be forgotten: a caller has no name
    for the file, only for an accessor that already knows which daemon it is
    evidence about.
    """
    import ast

    tree = ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))
    owner = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "WorktreeMetadata"
    )
    inside = {id(node) for node in ast.walk(owner)}
    readers = {"_load_worktree_mapping", "_write_worktree_mapping"}
    strays = sorted(
        {
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and node.id in readers and id(node) not in inside
        }
    )

    assert strays == [], f"reached outside WorktreeMetadata: {strays}"


def test_the_mapping_lock_nests_without_deadlocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`flock` is owned by an open file description, not by a process.

    A writer that takes the lock itself is nested inside every command that
    already holds it across a decision, so a second `open` plus `flock` would
    block forever on a lock this very process holds -- and a deadlocked runner
    looks like a hung daemon, not like a bug here.
    """
    repo = tmp_path / "repo"
    (repo / ".runtime" / "incus-regression").mkdir(parents=True)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda _repo_root: repo)
    written = []

    with incus_regression.worktree_mapping_lock(repo, dry_run=False):
        incus_regression.WorktreeMetadata(repo).mutate(lambda worktrees: worktrees.update({"nested": {"host_port": 1}}))
        written.append(json.loads((repo / ".runtime" / "incus-regression" / "worktrees.json").read_text(encoding="utf-8")))

    assert written == [{"schema_version": 1, "worktrees": {"nested": {"host_port": 1}}}]
    # The outer span released the lock on the way out, so the next acquisition is
    # a real one rather than a leaked no-op.
    with incus_regression.worktree_mapping_lock(repo, dry_run=False):
        pass


def test_up_skips_host_port_preflight_for_existing_instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_ui_builder_stage(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    (tmp_path / "ui").mkdir()
    (tmp_path / "ui" / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "ui" / "package-lock.json").write_text("{}", encoding="utf-8")
    (tmp_path / "ui" / "src").mkdir()

    class ExistingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing(*MASTER_NAMES, config={incus_regression.HOLD_CONFIG_KEYS[0]: "test-owner"})

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", ExistingRunner)
    monkeypatch.setattr(incus_regression, "ensure_host_port_available", lambda host, port: (_ for _ in ()).throw(AssertionError("should not preflight existing instance")))
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "stop_service_for_update", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "write_runtime_env", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "sync_source", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *args, **kwargs: {})
    monkeypatch.setattr(incus_regression, "update_dependencies_and_build", lambda *args, **kwargs: set())
    monkeypatch.setattr(incus_regression, "run_prepare_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "write_metadata", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "restart_and_verify", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "prepare_show_runtime", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression.WorktreeMetadata, "complete", lambda *args, **kwargs: None)

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    assert incus_regression.cmd_up(args) == 0


def test_up_defers_master_port_preflight_until_after_instance_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_ui_builder_stage(tmp_path)

    class ExistingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing(*MASTER_NAMES, config={incus_regression.HOLD_CONFIG_KEYS[0]: "test-owner"})

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    def fail_if_resolve_target_preflights(repo_root, ui_host, start, end, *, dry_run, preflight):
        if preflight:
            raise AssertionError("master target resolution must not preflight ports")
        return start

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", ExistingRunner)
    monkeypatch.setattr(incus_regression, "allocate_worktree_port", fail_if_resolve_target_preflights)
    monkeypatch.setattr(
        incus_regression,
        "ensure_host_port_available",
        lambda host, port: (_ for _ in ()).throw(AssertionError("should not preflight existing master instance")),
    )
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "stop_service_for_update", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "write_runtime_env", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "sync_source", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *args, **kwargs: {})
    monkeypatch.setattr(incus_regression, "update_dependencies_and_build", lambda *args, **kwargs: set())
    monkeypatch.setattr(incus_regression, "run_prepare_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "write_metadata", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "restart_and_verify", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "prepare_show_runtime", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression.WorktreeMetadata, "complete", lambda *args, **kwargs: None)

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    assert incus_regression.cmd_up(args) == 0


def test_up_checks_host_port_preflight_for_new_local_instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class NewRemoteRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing()

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", NewRemoteRunner)
    preflight_calls = []
    monkeypatch.setattr(incus_regression, "ensure_host_port_available", lambda host, port: preflight_calls.append((host, port)))
    monkeypatch.setattr(incus_regression, "require_runtime_seed_env", lambda: None)
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "stop_service_for_update", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "write_runtime_env", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "should_seed_state", lambda *args, **kwargs: False)
    monkeypatch.setattr(incus_regression, "sync_source", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "compute_fingerprints", lambda repo_root: {})
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *args, **kwargs: {})
    monkeypatch.setattr(incus_regression, "update_dependencies_and_build", lambda *args, **kwargs: set())
    monkeypatch.setattr(incus_regression, "run_prepare_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "write_metadata", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "restart_and_verify", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "prepare_show_runtime", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression.WorktreeMetadata, "complete", lambda *args, **kwargs: None)

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    assert incus_regression.cmd_up(args) == 0
    assert preflight_calls == [("127.0.0.1", 15130)]


def test_up_stops_when_the_daemon_cannot_say_whether_the_target_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreachable or stalled daemon aborts `up` before it touches anything.

    This is the shape that broke a real run: a starved daemon failed the instance
    lookup, the runner read that as "instance absent", and the host-port preflight
    then tripped over the port the still-live instance's own proxy device holds.
    The port was never the problem — the unanswered question was.
    """
    touched = []

    def refuse(name):
        def wrapper(*args, **kwargs):
            touched.append(name)
            raise AssertionError(f"{name} ran while the daemon's answer was unknown")

        return wrapper

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(
        incus_regression.subprocess,
        "run",
        stub_incus_result(1, stderr="Error: Failed to begin transaction: context deadline exceeded\n"),
    )
    monkeypatch.setattr(incus_regression, "ensure_host_port_available", refuse("ensure_host_port_available"))
    monkeypatch.setattr(incus_regression, "require_runtime_seed_env", refuse("require_runtime_seed_env"))
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", refuse("ensure_project_and_instance"))
    monkeypatch.setattr(incus_regression, "stop_service_for_update", refuse("stop_service_for_update"))

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    with pytest.raises(incus_regression.RegressionError, match="context deadline exceeded"):
        incus_regression.cmd_up(args)

    assert touched == []


def test_up_checks_seed_env_before_target_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    class NewRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing()

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 1, stdout="")

    def record(name):
        def wrapper(*args, **kwargs):
            calls.append(name)
            if name == "update_dependencies_and_build":
                return set()
            if name == "require_runtime_seed_env":
                raise SystemExit("missing")

        return wrapper

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "ensure_host_port_available", lambda *args, **kwargs: None)
    monkeypatch.setattr(incus_regression, "Runner", NewRunner)
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", record("ensure_project_and_instance"))
    monkeypatch.setattr(incus_regression, "stop_service_for_update", record("stop_service_for_update"))
    monkeypatch.setattr(incus_regression, "write_runtime_env", record("write_runtime_env"))
    monkeypatch.setattr(incus_regression, "require_runtime_seed_env", record("require_runtime_seed_env"))
    monkeypatch.setattr(incus_regression, "sync_source", record("sync_source"))

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    with pytest.raises(SystemExit):
        incus_regression.cmd_up(args)

    assert calls == ["require_runtime_seed_env"]


def test_up_checks_platform_seed_env_before_existing_reset_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    class ExistingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing(*MASTER_NAMES, config={incus_regression.HOLD_CONFIG_KEYS[0]: "test-owner"})

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="")

    def record(name):
        def wrapper(*args, **kwargs):
            calls.append(name)
            if name == "update_dependencies_and_build":
                return set()
            if name == "require_runtime_seed_env":
                raise SystemExit("missing platform")

        return wrapper

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", ExistingRunner)
    monkeypatch.setattr(incus_regression, "require_runtime_seed_env", record("require_runtime_seed_env"))
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", record("ensure_project_and_instance"))
    monkeypatch.setattr(incus_regression, "stop_service_for_update", record("stop_service_for_update"))

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="config",
        seed=None,
    )

    with pytest.raises(SystemExit):
        incus_regression.cmd_up(args)

    assert calls == ["require_runtime_seed_env"]


def test_up_rejects_paired_master_reset_before_instance_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    class ExistingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing(*MASTER_NAMES, config={incus_regression.HOLD_CONFIG_KEYS[0]: "test-owner"})

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout='{"state": "paired"}')

    def record(name):
        def wrapper(*args, **kwargs):
            calls.append(name)
            if name == "update_dependencies_and_build":
                return set()

        return wrapper

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "require_runtime_seed_env", record("require_runtime_seed_env"))
    monkeypatch.setattr(incus_regression, "Runner", ExistingRunner)
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", record("ensure_project_and_instance"))
    monkeypatch.setattr(incus_regression, "stop_service_for_update", record("stop_service_for_update"))

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="config",
        seed=None,
        allow_reset_paired_master=False,
    )

    with pytest.raises(incus_regression.RegressionError, match="pairing state is present"):
        incus_regression.cmd_up(args)

    assert calls == ["require_runtime_seed_env"]


def test_up_dry_run_does_not_require_seed_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    class DryRunRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing()

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    def record(name):
        def wrapper(*args, **kwargs):
            calls.append(name)
            if name == "update_dependencies_and_build":
                return set()
            if name == "require_runtime_seed_env":
                raise AssertionError("dry-run should not require seed secrets")

        return wrapper

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "Runner", DryRunRunner)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", record("ensure_project_and_instance"))
    monkeypatch.setattr(incus_regression, "stop_service_for_update", record("stop_service_for_update"))
    monkeypatch.setattr(incus_regression, "write_runtime_env", record("write_runtime_env"))
    monkeypatch.setattr(incus_regression, "require_runtime_seed_env", record("require_runtime_seed_env"))
    monkeypatch.setattr(incus_regression, "sync_source", record("sync_source"))
    monkeypatch.setattr(incus_regression, "compute_fingerprints", lambda repo_root: {})
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *args, **kwargs: {})
    monkeypatch.setattr(incus_regression, "update_dependencies_and_build", record("update_dependencies_and_build"))
    monkeypatch.setattr(incus_regression, "run_prepare_state", record("run_prepare_state"))
    monkeypatch.setattr(incus_regression, "normalize_runtime_config", record("normalize_runtime_config"))
    monkeypatch.setattr(incus_regression, "write_metadata", record("write_metadata"))
    monkeypatch.setattr(incus_regression, "restart_and_verify", record("restart_and_verify"))
    monkeypatch.setattr(incus_regression, "prepare_show_runtime", record("prepare_show_runtime"))
    monkeypatch.setattr(incus_regression.WorktreeMetadata, "complete", record("complete_worktree_metadata"))

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=True,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    assert incus_regression.cmd_up(args) == 0
    assert "require_runtime_seed_env" not in calls
    assert not (tmp_path / ".runtime" / "incus-regression" / "worktrees.json").exists()


def test_up_stops_old_service_before_mutating_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    env_file = tmp_path / ".env.regression"
    env_file.write_text("OPENAI_API_KEY=set\n", encoding="utf-8")

    @contextlib.contextmanager
    def io_slot(*args, **kwargs):
        calls.append("io_slot_acquired")
        try:
            yield
        finally:
            calls.append("io_slot_released")

    monkeypatch.setattr(incus_regression, "regression_io_lock", io_slot)

    class ExistingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing(*MASTER_NAMES, config={incus_regression.HOLD_CONFIG_KEYS[0]: "test-owner"})

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    def record(name):
        def wrapper(*args, **kwargs):
            calls.append(name)
            if name == "update_dependencies_and_build":
                return set()

        return wrapper

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", ExistingRunner)
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", record("ensure_project_and_instance"))
    monkeypatch.setattr(incus_regression, "stop_service_for_update", record("stop_service_for_update"))
    monkeypatch.setattr(incus_regression, "write_runtime_env", record("write_runtime_env"))
    monkeypatch.setattr(incus_regression, "migrate_legacy_backend_runtimes", record("migrate_legacy_backend_runtimes"))
    monkeypatch.setattr(incus_regression, "should_seed_state", lambda *args, **kwargs: False)
    monkeypatch.setattr(incus_regression, "sync_source", record("sync_source"))
    monkeypatch.setattr(incus_regression, "compute_fingerprints", lambda repo_root: {})
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *args, **kwargs: {})
    monkeypatch.setattr(incus_regression, "update_dependencies_and_build", record("update_dependencies_and_build"))
    monkeypatch.setattr(incus_regression, "run_prepare_state", record("run_prepare_state"))
    monkeypatch.setattr(incus_regression, "normalize_runtime_config", record("normalize_runtime_config"))
    monkeypatch.setattr(incus_regression, "write_metadata", record("write_metadata"))
    monkeypatch.setattr(incus_regression, "restart_and_verify", record("restart_and_verify"))
    monkeypatch.setattr(incus_regression, "prepare_show_runtime", record("prepare_show_runtime"))
    monkeypatch.setattr(incus_regression.WorktreeMetadata, "complete", record("complete_worktree_metadata"))

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    assert incus_regression.cmd_up(args) == 0
    assert calls[:5] == [
        "io_slot_acquired",
        "ensure_project_and_instance",
        "stop_service_for_update",
        "write_runtime_env",
        "migrate_legacy_backend_runtimes",
    ]
    assert calls.index("stop_service_for_update") < calls.index("migrate_legacy_backend_runtimes")
    assert calls.index("migrate_legacy_backend_runtimes") < calls.index("sync_source")
    assert calls.index("sync_source") < calls.index("update_dependencies_and_build")
    assert calls.index("normalize_runtime_config") < calls.index("restart_and_verify")
    assert calls.index("prepare_show_runtime") < calls.index("restart_and_verify")
    assert calls[-1] == "io_slot_released"


def test_up_preserves_runtime_env_when_existing_target_has_no_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    class ExistingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing(*MASTER_NAMES, config={incus_regression.HOLD_CONFIG_KEYS[0]: "test-owner"})

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    def record(name):
        def wrapper(*args, **kwargs):
            calls.append(name)
            if name == "update_dependencies_and_build":
                return set()

        return wrapper

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", ExistingRunner)
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", record("ensure_project_and_instance"))
    monkeypatch.setattr(incus_regression, "stop_service_for_update", record("stop_service_for_update"))
    monkeypatch.setattr(incus_regression, "write_runtime_env", record("write_runtime_env"))
    monkeypatch.setattr(incus_regression, "should_seed_state", lambda *args, **kwargs: False)
    monkeypatch.setattr(incus_regression, "sync_source", record("sync_source"))
    monkeypatch.setattr(incus_regression, "compute_fingerprints", lambda repo_root: {})
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *args, **kwargs: {})
    monkeypatch.setattr(incus_regression, "update_dependencies_and_build", record("update_dependencies_and_build"))
    monkeypatch.setattr(incus_regression, "run_prepare_state", record("run_prepare_state"))
    monkeypatch.setattr(incus_regression, "normalize_runtime_config", record("normalize_runtime_config"))
    monkeypatch.setattr(incus_regression, "write_metadata", record("write_metadata"))
    monkeypatch.setattr(incus_regression, "restart_and_verify", record("restart_and_verify"))
    monkeypatch.setattr(incus_regression, "prepare_show_runtime", record("prepare_show_runtime"))
    monkeypatch.setattr(incus_regression.WorktreeMetadata, "complete", record("complete_worktree_metadata"))

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    assert incus_regression.cmd_up(args) == 0
    assert "write_runtime_env" not in calls
    assert calls.index("stop_service_for_update") < calls.index("sync_source")


def test_up_rewrites_runtime_env_when_env_file_is_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    env_file = tmp_path / ".env.regression"
    env_file.write_text("OPENAI_API_KEY=set\n", encoding="utf-8")

    class ExistingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing(*MASTER_NAMES, config={incus_regression.HOLD_CONFIG_KEYS[0]: "test-owner"})

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    def record(name):
        def wrapper(*args, **kwargs):
            calls.append(name)
            if name == "update_dependencies_and_build":
                return set()

        return wrapper

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", ExistingRunner)
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", record("ensure_project_and_instance"))
    monkeypatch.setattr(incus_regression, "stop_service_for_update", record("stop_service_for_update"))
    monkeypatch.setattr(incus_regression, "write_runtime_env", record("write_runtime_env"))
    monkeypatch.setattr(incus_regression, "should_seed_state", lambda *args, **kwargs: False)
    monkeypatch.setattr(incus_regression, "sync_source", record("sync_source"))
    monkeypatch.setattr(incus_regression, "compute_fingerprints", lambda repo_root: {})
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *args, **kwargs: {})
    monkeypatch.setattr(incus_regression, "update_dependencies_and_build", record("update_dependencies_and_build"))
    monkeypatch.setattr(incus_regression, "run_prepare_state", record("run_prepare_state"))
    monkeypatch.setattr(incus_regression, "normalize_runtime_config", record("normalize_runtime_config"))
    monkeypatch.setattr(incus_regression, "write_metadata", record("write_metadata"))
    monkeypatch.setattr(incus_regression, "restart_and_verify", record("restart_and_verify"))
    monkeypatch.setattr(incus_regression, "prepare_show_runtime", record("prepare_show_runtime"))
    monkeypatch.setattr(incus_regression.WorktreeMetadata, "complete", record("complete_worktree_metadata"))

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    assert incus_regression.cmd_up(args) == 0
    assert "write_runtime_env" in calls


def test_up_reserves_worktree_port_under_both_locks_that_protect_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every row `up` writes is written under the mapping lock and its slug's lock.

    Two locks, two properties. The mapping lock makes a read-modify-write of
    `worktrees.json` atomic. The slug's update lock is what tells `reconcile` this
    run exists at all, so a row written outside it is a row a concurrent
    `reconcile --yes` may prune while this run is still building against it -- and
    a second `up` on the same slug could merge its own port over this one's before
    either had finished. Recording the depth each write saw states that as one
    property over all writers, rather than naming the two that exist today.
    """
    calls = []
    held = []
    building = []
    locked = []
    writes = []

    class ExistingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing("avr-wt-demo-branch", "avibe-wt-demo-branch")

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    def mapping_lock(repo_root, *, dry_run):
        class Lock:
            def __enter__(self):
                calls.append("mapping_lock_enter")
                held.append("lock")

            def __exit__(self, exc_type, exc, tb):
                held.pop()
                calls.append("mapping_lock_exit")

        return Lock()

    # Records the depth every write sees rather than naming the writers, so a
    # write added later is covered without editing this test.
    original_write = incus_regression._write_worktree_mapping

    def recording_write(repo_root, payload):
        writes.append((len(held), len(building)))
        original_write(repo_root, payload)

    monkeypatch.setattr(incus_regression, "_write_worktree_mapping", recording_write)

    def target_lock(repo_root, remote, project, *, dry_run):
        class Lock:
            def __enter__(self):
                calls.append("target_lock_enter")
                locked.append(project)
                building.append(project)

            def __exit__(self, exc_type, exc, tb):
                building.pop()
                calls.append("target_lock_exit")

        return Lock()

    def record(name):
        def wrapper(*args, **kwargs):
            calls.append(name)
            if name == "update_dependencies_and_build":
                return set()

        return wrapper

    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", ExistingRunner)
    # Port allocation probes real host ports, so pin the preflight: this test is
    # about reserving the mapping under the lock, not about which ports happen to
    # be free on the machine running it.
    monkeypatch.setattr(incus_regression, "ensure_host_port_available", lambda host, port: None)
    monkeypatch.setattr(incus_regression, "worktree_mapping_lock", mapping_lock)
    original_reserve = incus_regression.WorktreeMetadata.reserve

    def reserve(self, target, **kwargs):
        calls.append("reserve_worktree_metadata")
        return original_reserve(self, target, **kwargs)

    monkeypatch.setattr(incus_regression, "target_update_lock", target_lock)
    monkeypatch.setattr(incus_regression.WorktreeMetadata, "reserve", reserve)
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", record("ensure_project_and_instance"))
    monkeypatch.setattr(incus_regression, "stop_service_for_update", record("stop_service_for_update"))
    monkeypatch.setattr(incus_regression, "should_seed_state", lambda *args, **kwargs: False)
    monkeypatch.setattr(incus_regression, "write_runtime_env", record("write_runtime_env"))
    monkeypatch.setattr(incus_regression, "sync_source", record("sync_source"))
    monkeypatch.setattr(incus_regression, "compute_fingerprints", lambda repo_root: {})
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *args, **kwargs: {})
    monkeypatch.setattr(incus_regression, "update_dependencies_and_build", record("update_dependencies_and_build"))
    monkeypatch.setattr(incus_regression, "run_prepare_state", record("run_prepare_state"))
    monkeypatch.setattr(incus_regression, "normalize_runtime_config", record("normalize_runtime_config"))
    monkeypatch.setattr(incus_regression, "write_metadata", record("write_metadata"))
    monkeypatch.setattr(incus_regression, "restart_and_verify", record("restart_and_verify"))
    monkeypatch.setattr(incus_regression, "prepare_show_runtime", record("prepare_show_runtime"))

    args = argparse.Namespace(
        target="worktree",
        slug="demo-branch",
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    assert incus_regression.cmd_up(args) == 0

    assert calls[:4] == ["target_lock_enter", "target_lock_enter", "mapping_lock_enter", "reserve_worktree_metadata"]
    # The reservation and the completion stamp are two writes, and `up` releases
    # the mapping lock between them, so the mapping's own writer has to take it.
    # Both depths are asserted for every write: whoever performs it, no write to
    # `worktrees.json` happens outside the mapping lock, and none happens outside
    # the lock that proves this run is the one holding the slug.
    assert len(writes) == 2
    assert all(mapping_depth >= 1 and slug_depth >= 1 for mapping_depth, slug_depth in writes)
    payload = json.loads((tmp_path / ".runtime" / "incus-regression" / "worktrees.json").read_text(encoding="utf-8"))
    mapping = payload["worktrees"]["demo-branch"]
    assert mapping["host_port"] == 15200
    assert mapping["project"] == "avr-wt-demo-branch"
    assert "updated_at" in mapping
    # The lock is named before the row exists, so it is asserted against the row:
    # a lock on any other name would be held while a different environment built.
    assert locked == [mapping["project"], "shared-io"]


@pytest.mark.parametrize("holds_project", [False, True], ids=["daemon-empty", "daemon-holds-project"])
@pytest.mark.parametrize("recorded", [False, True], ids=["new-row", "existing-row"])
@pytest.mark.parametrize(
    ("failure_type", "recovery_error"),
    [
        (RuntimeError, None),
        (KeyboardInterrupt, None),
        (RuntimeError, OSError),
        (RuntimeError, KeyboardInterrupt),
        (RuntimeError, subprocess.CalledProcessError),
    ],
)
@pytest.mark.parametrize(
    "fail_at",
    [
        "require_runtime_seed_env",
        "ensure_project_and_instance",
        "stop_service_for_update",
        "sync_source",
        "prepare_show_runtime",
        "restart_and_verify",
        "health_check",
    ],
)
def test_up_gives_its_row_back_only_when_the_daemon_says_nothing_came_of_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fail_at: str,
    recorded: bool,
    holds_project: bool,
    failure_type: type[BaseException],
    recovery_error: type[BaseException] | None,
) -> None:
    """A failed `up` drops its row exactly when the daemon holds no project for it.

    The expectation is derived from what the daemon reports, not from a table of
    steps, because that is the whole rule: releasing is safe while nothing binds
    this port, and only the daemon knows. Asserting the step instead would be
    asserting a prediction -- a run that fails inside
    `ensure_project_and_instance` may have created the project or may have
    failed on the listing that decides whether to, and those are opposite
    answers from one step.

    The row's own age is on the same assertion for the same reason. It used to
    decide the outcome, on the theory that a pre-existing row is a claim older
    than the run -- but "older" was standing in for "something exists", and here
    those come apart: a row whose environment was deleted behind the runner's
    back is not a claim about anything, while a project the daemon holds must
    keep its port whether this run recorded it or not.

    Left behind, an abandoned reservation reads as one still in flight, which
    `reconcile` refuses to prune by design, so its port stayed reserved until
    someone deleted the slug by hand.
    """
    calls = []
    recovery_locks = []
    service_commands = []
    restart_and_verify = incus_regression.restart_and_verify
    original_error = failure_type(f"{fail_at} failed")
    inventory = ("avr-wt-demo-branch",) if holds_project else ()

    class NewRunner(incus_regression.Runner):
        names, records = daemon_listing(*inventory)

    host_run = subprocess.run

    def run_command(command, **kwargs):
        if command[0] == "git":
            # The checkout's revision is read on the host, not through the daemon.
            return host_run(command, **kwargs)
        script = command[-1]
        service_commands.append(script)
        if "/health" in script:
            raise original_error
        if script in {
            "systemctl daemon-reload",
            f"systemctl enable --now {incus_regression.SERVICE_NAME}",
            f"systemctl restart {incus_regression.SERVICE_NAME}",
        }:
            return subprocess.CompletedProcess(command, 0)
        calls.append("restart_service_after_failed_update")
        recovery_locks.append(incus_regression.target_run_in_flight(tmp_path, None, "avr-wt-demo-branch"))
        assert command[-1] == f"systemctl start {incus_regression.SERVICE_NAME}"
        assert kwargs["check"] is True
        if recovery_error is subprocess.CalledProcessError:
            raise subprocess.CalledProcessError(1, command)
        if recovery_error is not None:
            raise recovery_error("recovery failed")
        return subprocess.CompletedProcess(command, 0, stdout="{}")

    def record(name):
        def wrapper(*args, **kwargs):
            calls.append(name)
            if name == "restart_and_verify" and fail_at == "health_check":
                calls.append("health_check")
                return restart_and_verify(*args, **kwargs)
            if name == fail_at:
                raise original_error
            if name == "update_dependencies_and_build":
                return set()

        return wrapper

    mapping_path = tmp_path / ".runtime" / "incus-regression" / "worktrees.json"
    if recorded:
        mapping_path.parent.mkdir(parents=True)
        mapping_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "worktrees": {
                        "demo-branch": {
                            "path": str(tmp_path),
                            "project": "avr-wt-demo-branch",
                            "instance": "avibe-wt-demo-branch",
                            "host_port": 15200,
                            "updated_at": "2026-08-01T00:00:00+00:00",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "ensure_host_port_available", lambda host, port: None)
    monkeypatch.setattr(incus_regression, "Runner", NewRunner)
    monkeypatch.setattr(incus_regression.subprocess, "run", run_command)
    monkeypatch.setattr(incus_regression, "should_seed_state", lambda *args, **kwargs: False)
    monkeypatch.setattr(incus_regression, "compute_fingerprints", lambda repo_root: {})
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *args, **kwargs: {})
    for name in (
        "require_runtime_seed_env",
        "guard_paired_master_reset",
        "ensure_project_and_instance",
        "stop_service_for_update",
        "write_runtime_env",
        "migrate_legacy_backend_runtimes",
        "sync_source",
        "invalidate_fingerprints",
        "update_dependencies_and_build",
        "run_prepare_state",
        "normalize_runtime_config",
        "write_metadata",
        "prepare_show_runtime",
        "restart_and_verify",
    ):
        monkeypatch.setattr(incus_regression, name, record(name))

    args = argparse.Namespace(
        target="worktree",
        slug="demo-branch",
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    with pytest.raises(failure_type) as raised:
        incus_regression.cmd_up(args)

    assert raised.value is original_error
    assert fail_at in calls
    recovery_calls = calls.count("restart_service_after_failed_update")
    assert recovery_calls == int("stop_service_for_update" in calls)
    if fail_at == "health_check":
        assert service_commands.count(f"systemctl restart {incus_regression.SERVICE_NAME}") == 1
        assert sum("/health" in script for script in service_commands) == 1
    if incus_regression.fcntl is not None:
        assert recovery_locks == [True] * recovery_calls
    assert not incus_regression.target_run_in_flight(tmp_path, None, "avr-wt-demo-branch")
    stderr = capsys.readouterr().err
    if recovery_calls and recovery_error is not None:
        assert "Could not restart avibe-regression.service after failed update" in stderr
        assert recovery_error.__name__ in stderr
    else:
        assert not stderr
    mapping = json.loads(mapping_path.read_text(encoding="utf-8"))["worktrees"]
    assert ("demo-branch" in mapping) == holds_project
    if holds_project:
        # A project the daemon holds keeps its port, and `--host-port`-free
        # reuse of a recorded one is the reason the row exists at all.
        assert mapping["demo-branch"]["host_port"] == 15200


def test_up_leaves_behind_a_row_another_run_has_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing `up` must not release a row a concurrent `up` now owns.

    `reserve` merges over whatever row it finds, so two `up` commands on one slug
    are ordered by the mapping lock and not excluded by it: the second takes the
    row while the first is still between its reserve and its failure. Everything
    else here says release -- the daemon reports nothing, so nothing binds the
    port, and the first run is the one that brought the row into existence. Only
    the claim recorded in the row says otherwise, which is why it is the row and
    not the run that gets asked.
    """
    claims = []

    class NewRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing()

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    def take_over(*call_args, **kwargs):
        other = incus_regression.resolve_target(args, tmp_path, dry_run=False)
        claims.append(incus_regression.WorktreeMetadata(tmp_path, None).reserve(other).claim)
        raise RuntimeError("taken over")

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "ensure_host_port_available", lambda host, port: None)
    monkeypatch.setattr(incus_regression, "Runner", NewRunner)
    monkeypatch.setattr(incus_regression, "require_runtime_seed_env", take_over)

    args = argparse.Namespace(
        target="worktree",
        slug="demo-branch",
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    with pytest.raises(RuntimeError):
        incus_regression.cmd_up(args)

    mapping = json.loads(
        (tmp_path / ".runtime" / "incus-regression" / "worktrees.json").read_text(encoding="utf-8")
    )["worktrees"]
    assert mapping["demo-branch"]["claim"] == claims[0]
    assert mapping["demo-branch"]["host_port"] == 15200


def test_no_end_of_a_reservation_writes_over_a_row_another_run_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every write a reservation performs stops at a row that is not its own.

    Enumerated from the class rather than listed, because listing is how this got
    in: the comparison was added to the release while completion kept writing
    unconditionally, so an `up` that finished first replaced a newer run's row --
    and with it that run's port and its claim, leaving the port allocated to a
    row that no longer records it. A write added to the class later is covered
    here without editing this test, and one needing an argument this test cannot
    supply fails it instead of being skipped in silence.
    """
    import inspect

    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    mapping_path = tmp_path / ".runtime" / "incus-regression" / "worktrees.json"
    mapping_path.parent.mkdir(parents=True)

    def target_on(port: int) -> incus_regression.RegressionTarget:
        return incus_regression.RegressionTarget(
            target="worktree",
            slug="demo",
            project="avr-wt-demo",
            instance="avibe-wt-demo",
            host_port=port,
            ui_host="127.0.0.1",
            ui_port=5123,
        )

    class NewRunner:
        # The daemon holds nothing, so nothing but the claim can stop a write.
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing()

    mine = incus_regression.WorktreeMetadata(tmp_path, None).reserve(target_on(15200))
    theirs = incus_regression.WorktreeMetadata(tmp_path, None).reserve(target_on(15201))
    assert mine.claim and theirs.claim and mine.claim != theirs.claim

    writes = sorted(
        name
        for name, value in vars(incus_regression.WorktreeReservation).items()
        if callable(value) and not name.startswith("_")
    )
    assert writes, "the reservation performs no writes, so this test proves nothing"
    for name in writes:
        method = getattr(mine, name)
        parameters = set(inspect.signature(method).parameters)
        supplied = {
            "runner": NewRunner(),
            "identity": incus_regression.SourceIdentity(branch="demo", commit="a" * 40, dirty=False),
        }
        unknown = parameters - set(supplied)
        assert not unknown, f"{name} takes {sorted(unknown)}: teach this test how to call it"
        method(**{parameter: supplied[parameter] for parameter in parameters})

    rows = json.loads(mapping_path.read_text(encoding="utf-8"))["worktrees"]
    assert rows["demo"]["claim"] == theirs.claim
    assert rows["demo"]["host_port"] == 15201


def test_a_reserved_row_still_reports_the_environment_that_is_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taking a slug over does not restate what is built there.

    `reserve` merges into whatever row it finds, so every field it writes lands
    beside the previous run's. Build identity is therefore written only by
    `complete`, the end of the reservation that has one: a reservation that wrote
    its own branch produced a row naming the new branch next to the old commit --
    an environment that never existed -- and the report that row feeds is what an
    operator reads before deciding whether the environment is still wanted.
    """
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    (tmp_path / ".runtime" / "incus-regression").mkdir(parents=True)
    target = incus_regression.RegressionTarget(
        target="worktree",
        slug="demo",
        project="avr-wt-demo",
        instance="avibe-wt-demo",
        host_port=15300,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    metadata = incus_regression.WorktreeMetadata(tmp_path, None)
    built = metadata.reserve(target)
    metadata.complete(
        target, built.claim, incus_regression.SourceIdentity(branch="fix/installed", commit="aaaaaaaaaaaa", dirty=False)
    )

    monkeypatch.setattr(incus_regression, "branch_name", lambda repo_root: "fix/arriving")
    monkeypatch.setattr(incus_regression, "commit_sha", lambda repo_root: "bbbbbbbbbbbb")
    taking_over = metadata.reserve(target)

    row = metadata.rows()["demo"]
    assert row["claim"] == taking_over.claim
    assert row["commit"] == "aaaaaaaaaaaa"
    described = incus_regression.describe_worktree_entry(row)
    assert "fix/installed" in described
    assert "fix/arriving" not in described


@pytest.mark.parametrize("moved_during", ["build", "sync"])
def test_an_update_records_the_revision_its_sync_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moved_during: str
) -> None:
    """The revision an environment is recorded as is the one its sync copied.

    The checkout is shared with other sessions, which move it while an update is
    building. Both records -- the build identity the environment serves and the
    row the report reads -- were read from the checkout when they were written, so
    a fast-forward during the build stamped the environment with a revision whose
    code was never synced. A move after the sync still leaves the synced revision
    to record; a move during it leaves the synced tree attributable to neither
    revision, so the update stops before recording anything.
    """
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*command: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com", *command],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    git("init", "--initial-branch=fix/synced")
    (tmp_path / ".gitignore").write_text(".runtime/\n", encoding="utf-8")
    git("add", ".gitignore")
    git("commit", "-m", "synced")
    synced = git("rev-parse", "HEAD")

    def move_checkout(*args, **kwargs):
        (tmp_path / "moved.txt").write_text("moved\n", encoding="utf-8")
        git("add", "moved.txt")
        git("commit", "-m", "moved")
        return set()

    commands: list[list[str]] = []

    class NewRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing()

        def run(self, command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    calls: list[str] = []

    def record(name):
        def wrapper(*args, **kwargs):
            calls.append(name)
            if name == "build":
                assert kwargs["source_commit"] == synced
            if name == moved_during:
                return move_checkout()
            return set()

        return wrapper

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "require_source_sync", lambda: None)
    monkeypatch.setattr(incus_regression, "ensure_host_port_available", lambda host, port: None)
    monkeypatch.setattr(incus_regression, "Runner", NewRunner)
    monkeypatch.setattr(incus_regression, "should_seed_state", lambda *args, **kwargs: False)
    monkeypatch.setattr(incus_regression, "compute_fingerprints", lambda repo_root: {})
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *args, **kwargs: {})
    monkeypatch.setattr(incus_regression, "sync_source", record("sync"))
    monkeypatch.setattr(incus_regression, "update_dependencies_and_build", record("build"))
    for name in (
        "require_runtime_seed_env",
        "ensure_project_and_instance",
        "stop_service_for_update",
        "write_runtime_env",
        "migrate_legacy_backend_runtimes",
        "invalidate_fingerprints",
        "run_prepare_state",
        "normalize_runtime_config",
        "prepare_show_runtime",
        "restart_and_verify",
        "restart_service_after_failed_update",
    ):
        monkeypatch.setattr(incus_regression, name, record(name))

    args = argparse.Namespace(
        target="worktree",
        slug="demo",
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    def served_builds() -> list[dict]:
        marker = f"cat > {incus_regression.METADATA_PATH} <<'EOF'\n"
        return [
            json.loads(part.split(marker, 1)[1].split("\nEOF", 1)[0])
            for command in commands
            for part in command
            if marker in part
        ]

    mapping_path = tmp_path / ".runtime" / "incus-regression" / "worktrees.json"

    if moved_during == "sync":
        with pytest.raises(incus_regression.RegressionError, match="while its source was being synced"):
            incus_regression.cmd_up(args)
        assert served_builds() == []
        # The previous fingerprints still describe what the instance holds.
        assert "invalidate_fingerprints" not in calls
        assert "restart_service_after_failed_update" in calls
        assert "commit" not in json.loads(mapping_path.read_text(encoding="utf-8"))["worktrees"].get("demo", {})
        return

    assert incus_regression.cmd_up(args) == 0
    assert git("rev-parse", "HEAD") != synced
    assert [(build["branch"], build["commit"], build["dirty"]) for build in served_builds()] == [
        ("fix/synced", synced, False)
    ]
    row = json.loads(mapping_path.read_text(encoding="utf-8"))["worktrees"]["demo"]
    assert (row["branch"], row["commit"]) == ("fix/synced", synced)


def test_an_empty_remote_names_the_local_daemon_for_every_command() -> None:
    """`--remote ""` is this machine's daemon everywhere, not two authorities at once.

    `remote_ref` has always read an empty name as local, while the metadata
    accessor read the argument itself and called it another daemon, so an
    unexpanded `--remote "$INCUS_REMOTE"` created the environment here and
    recorded nothing about it: the host port allocated with no row naming it.
    Either reader could have been taught the other's rule, which is why the value
    is normalized once where it is defined, and why the property is asserted over
    every command discovered from the parser rather than over a list written here.
    """
    parser = incus_regression.build_parser()
    subcommands = parser._subparsers._group_actions[0].choices
    checked = [
        name
        for name, sub in subcommands.items()
        if any("--remote" in action.option_strings for action in sub._actions)
    ]
    assert checked, "no subcommand accepts --remote"

    for name in checked:
        required = ["--owner", "session", "--reason", "evaluation"] if name == "hold" else []
        for spelling in ("", "   "):
            assert parser.parse_args([name, *required, "--remote", spelling]).remote is None, name
        assert parser.parse_args([name, *required, "--remote", " lab "]).remote == "lab", name

    # The consequence, at the reader that used to disagree with `remote_ref`.
    empty = parser.parse_args(["up", "--remote", ""])
    assert incus_regression.WorktreeMetadata(Path("/nonexistent"), empty.remote).owned is True


def test_up_releases_its_reservation_when_the_run_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ctrl-C is how an `up` is abandoned in practice, and a KeyboardInterrupt is
    # not an Exception -- catching only that class would leave exactly the row
    # this release exists for.
    class NewRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing()

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    monkeypatch.setattr(incus_regression, "load_env_file", lambda repo_root, env_file: None)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "ensure_host_port_available", lambda host, port: None)
    monkeypatch.setattr(incus_regression, "Runner", NewRunner)
    monkeypatch.setattr(incus_regression, "require_runtime_seed_env", interrupt)

    args = argparse.Namespace(
        target="worktree",
        slug="demo-branch",
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    with pytest.raises(KeyboardInterrupt):
        incus_regression.cmd_up(args)

    mapping = json.loads(
        (tmp_path / ".runtime" / "incus-regression" / "worktrees.json").read_text(encoding="utf-8")
    )["worktrees"]
    assert mapping == {}


def test_normalize_runtime_config_updates_preserved_backend_paths_host_and_port() -> None:
    commands = []

    class RecordingRunner:
        def run(self, command, **kwargs):
            commands.append(" ".join(command))
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=6123,
    )

    incus_regression.normalize_runtime_config(RecordingRunner(), target, remote=None)

    joined = "\n".join(commands)
    assert "sudo -H -u avibe" in joined
    assert (
        "/opt/avibe/venv/bin/python scripts/prepare_regression.py "
        "--normalize-config /home/avibe/.avibe/config/config.json"
    ) in joined
    assert "ui.get(\"setup_host\") != '127.0.0.1'" in joined
    assert 'ui.get("setup_port") != 6123' in joined
    assert 'ui["setup_port"] = 6123' in joined


def test_stop_service_for_update_accepts_missing_service_when_confirmed_not_found() -> None:
    commands = []

    class RecordingRunner:
        dry_run = False

        def run(self, command, *, check=True, **kwargs):
            commands.append((command, check))
            joined = " ".join(command)
            if "systemctl stop" in joined:
                return subprocess.CompletedProcess(command, 5, stdout="", stderr="Unit avibe-regression.service not loaded.")
            if "systemctl show" in joined:
                return subprocess.CompletedProcess(
                    command, 0, stdout="LoadState=not-found\nActiveState=inactive\nSubState=dead\nMainPID=0\n"
                )
            return subprocess.CompletedProcess(command, 0, stdout="")

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.stop_service_for_update(RecordingRunner(), target, remote=None)

    stop_cmd = " ".join(commands[0][0])
    assert "systemctl stop avibe-regression.service" in stop_cmd
    assert "|| true" not in stop_cmd
    assert "systemctl show" in " ".join(commands[1][0])


@pytest.mark.parametrize(
    ("stop_rc", "show_rc", "show_stdout"),
    [
        (1, 0, "LoadState=loaded\nActiveState=inactive\nMainPID=0\n"),
        (5, 0, "LoadState=loaded\nActiveState=active\nMainPID=42\n"),
        (0, 0, "LoadState=loaded\nActiveState=deactivating\nMainPID=42\n"),
        (0, 1, ""),
    ],
    ids=["stop-failed", "exit5-still-loaded", "still-deactivating", "show-failed"],
)
def test_stop_service_for_update_fails_closed(stop_rc: int, show_rc: int, show_stdout: str) -> None:
    class FailingRunner:
        dry_run = False

        def run(self, command, *, check=True, **kwargs):
            joined = " ".join(command)
            if "systemctl stop" in joined:
                return subprocess.CompletedProcess(command, stop_rc, stdout="", stderr="stop failed")
            if "systemctl show" in joined:
                return subprocess.CompletedProcess(command, show_rc, stdout=show_stdout, stderr="show failed")
            raise AssertionError(f"unexpected command: {joined}")

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    with pytest.raises(incus_regression.RegressionError, match=r"avibe-regression\.service.*avibe-master"):
        incus_regression.stop_service_for_update(FailingRunner(), target, remote=None)


@pytest.mark.parametrize("reset_mode", ["config", "all"])
def test_reset_state_refuses_when_service_not_confirmed_stopped(reset_mode: str) -> None:
    commands: list[str] = []

    class ActiveServiceRunner:
        dry_run = False

        def run(self, command, *, check=True, **kwargs):
            joined = " ".join(command)
            commands.append(joined)
            if "systemctl show" in joined:
                return subprocess.CompletedProcess(
                    command, 0, stdout="LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=123\n"
                )
            raise AssertionError(f"destructive command must not run: {joined}")

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    with pytest.raises(incus_regression.RegressionError, match=r"avibe-regression\.service.*avibe-master"):
        incus_regression.reset_state(ActiveServiceRunner(), target, reset_mode=reset_mode, remote=None)

    assert len(commands) == 1
    assert "systemctl show" in commands[0]
    assert not any("rm -rf" in cmd for cmd in commands)


def test_migrate_legacy_backend_runtimes_uses_user_owned_layout() -> None:
    commands = []

    class RecordingRunner:
        def run(self, command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.migrate_legacy_backend_runtimes(RecordingRunner(), target, remote=None)

    joined = " ".join(commands[0])
    assert "sudo -H -u avibe" in joined
    assert '[ ! -x "$user_bin/claude" ]' in joined
    assert '[ ! -x "$user_bin/codex" ]' in joined
    assert '[ ! -x "$user_bin/opencode" ]' in joined
    assert 'npm config set prefix "$npm_prefix" --location=user' in joined
    assert 'npm install --global --prefix "$npm_prefix" "${npm_packages[@]}"' in joined
    assert "opencode_home=/home/avibe" in joined
    assert incus_regression.OPENCODE_INSTALL_SH in joined
    assert "/home/avibe/.npm-global/bin/claude" not in joined
    assert "/home/avibe/.npm-global/bin/codex" not in joined


def test_update_builds_ui_before_editable_install() -> None:
    commands = []

    class RecordingRunner:
        def run(self, command, **kwargs):
            commands.append(" ".join(command))
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.update_dependencies_and_build(
        RecordingRunner(),
        target,
        previous_fingerprints={},
        next_fingerprints={"python": "p", "ui_deps": "d", "ui_source": "s"},
        force_deps=False,
        build_ui=True,
        force_ui=False,
        remote=None,
    )

    install_index = next(i for i, command in enumerate(commands) if "/bin/uv sync --locked" in command)
    build_index = next(i for i, command in enumerate(commands) if "npm run build" in command)
    assert build_index < install_index
    lock_index = next(i for i, command in enumerate(commands) if "/bin/uv lock --check" in command)
    assert lock_index < next(i for i, command in enumerate(commands) if "npm ci" in command)


def test_regression_installer_uses_its_declared_tool_environment() -> None:
    """Exact app synchronization must not own or prune its running installer."""
    commands = []

    class RecordingRunner:
        def run(self, command, **kwargs):
            commands.append(" ".join(command))
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget("master", "master", "avr-master", "avibe-master", 15130, "127.0.0.1", 5123)
    uv = incus_regression.ensure_regression_uv(RecordingRunner(), target, remote=None)
    assert uv == "/opt/avibe/regression-tools/bin/uv"
    assert len(commands) == 1
    command = commands[0]
    assert "sudo -H -u avibe" in command
    assert "python3 -m venv /opt/avibe/regression-tools" in command
    assert "/opt/avibe/regression-tools/bin/python -m pip install" in command
    assert "--only-binary=:all: --no-deps -r /opt/avibe/source/scripts/requirements-regression.txt" in command
    assert "/opt/avibe/venv" not in command
    requirements = Path(incus_regression.__file__).with_name("requirements-regression.txt").read_text()
    pins = [line for line in requirements.splitlines() if line and not line.startswith("#")]
    assert len(pins) == 1 and re.fullmatch(r"uv==\d+\.\d+\.\d+", pins[0])


@pytest.mark.parametrize("venv_exists", [False, True])
@pytest.mark.parametrize("force_deps", [False, True])
def test_python_environment_is_owned_and_lock_synced_on_every_update(venv_exists: bool, force_deps: bool) -> None:
    commands = []

    class RecordingRunner:
        def run(self, command, **kwargs):
            commands.append(" ".join(command))
            result = 0 if venv_exists else 1
            return subprocess.CompletedProcess(command, result if "pyvenv.cfg" in commands[-1] else 0)

    target = incus_regression.RegressionTarget("master", "master", "avr-master", "avibe-master", 15130, "127.0.0.1", 5123)
    fingerprints = {"python": "p", "ui_deps": "d", "ui_source": "s"}
    incus_regression.update_dependencies_and_build(
        RecordingRunner(), target, previous_fingerprints=fingerprints, next_fingerprints=fingerprints,
        force_deps=force_deps, build_ui=True, force_ui=False, remote=None,
        source_commit="123456789abcdef0123456789abcdef0123456789a",
    )

    creation = [command for command in commands if "python3 -m venv --without-pip /opt/avibe/venv" in command]
    assert len(creation) == (0 if venv_exists else 1)
    assert all("sudo -H -u avibe" in command for command in commands)
    lock_check = next(command for command in commands if "/bin/uv lock --check" in command)
    python = "/opt/avibe/venv/bin/python" if venv_exists else "python3"
    assert f"--python {python} --no-python-downloads" in lock_check
    if creation:
        assert commands.index(lock_check) < commands.index(creation[0])
    sync = next(command for command in commands if "/bin/uv sync --locked" in command)
    assert "--no-default-groups --python /opt/avibe/venv/bin/python --no-python-downloads" in sync
    assert ("--reinstall" in sync) is force_deps
    for command in (lock_check, sync):
        assert "UV_PROJECT_ENVIRONMENT=/opt/avibe/venv" in command
        assert "SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0.dev0+123456789abc" in command
        assert "SETUPTOOLS_SCM_PRETEND_VERSION_FOR_AVIBE_OS=0.0.0.dev0+123456789abc" in command
    assert all("chown" not in command and "> /etc/avibe-regression.env" not in command for command in commands)


def test_python_environment_creation_failure_stops_deployment() -> None:
    commands = []

    class FailingRunner:
        def run(self, command, **kwargs):
            joined = " ".join(command)
            commands.append(joined)
            if "pyvenv.cfg" in joined:
                return subprocess.CompletedProcess(command, 1)
            if "python3 -m venv --without-pip /opt/avibe/venv" in joined:
                assert "|| true" not in joined
                raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget("master", "master", "avr-master", "avibe-master", 15130, "127.0.0.1", 5123)
    with pytest.raises(subprocess.CalledProcessError):
        incus_regression.update_dependencies_and_build(
            FailingRunner(), target, previous_fingerprints={}, next_fingerprints={},
            force_deps=False, build_ui=True, force_ui=False, remote=None,
        )
    assert "python3 -m venv --without-pip /opt/avibe/venv" in commands[-1]
    assert not any("uv sync" in command or "npm" in command for command in commands)


def test_force_ui_rebuilds_with_realtime_enabled_by_default() -> None:
    commands = []

    class RecordingRunner:
        def run(self, command, **kwargs):
            commands.append(" ".join(command))
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.update_dependencies_and_build(
        RecordingRunner(),
        target,
        previous_fingerprints={"python": "p", "ui_deps": "d", "ui_source": "s"},
        next_fingerprints={"python": "p", "ui_deps": "d", "ui_source": "s"},
        force_deps=False,
        build_ui=True,
        force_ui=True,
        remote=None,
    )

    joined = "\n".join(commands)
    assert "cd ui && npm ci" in joined
    assert "cd ui && npm run build" in joined
    assert "/bin/uv sync --locked" in joined
    assert "--reinstall" not in joined


def run_ui_update(
    *,
    present: set[str],
    force_ui: bool = False,
    previous_fingerprints: dict | None = None,
    next_fingerprints: dict | None = None,
) -> str:
    """Drive update_dependencies_and_build with a chosen instance state.

    ``present`` names the artifacts a sync left behind: ``node_modules`` and/or
    ``dist``. Every other command succeeds. The fingerprints default to a pair
    that matches, so a caller that cares only about instance state gets the
    "nothing changed" case.
    """
    commands: list[str] = []

    class RecordingRunner:
        def run(self, command, **kwargs):
            joined = " ".join(command)
            commands.append(joined)
            if "ui/node_modules/.package-lock.json" in joined:
                return subprocess.CompletedProcess(command, 0 if "node_modules" in present else 1)
            if "test -d ui/dist" in joined:
                return subprocess.CompletedProcess(command, 0 if "dist" in present else 1)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )
    fingerprints = {"python": "p", "ui_deps": "d", "ui_source": "s"}
    incus_regression.update_dependencies_and_build(
        RecordingRunner(),
        target,
        previous_fingerprints=dict(previous_fingerprints if previous_fingerprints is not None else fingerprints),
        next_fingerprints=dict(next_fingerprints if next_fingerprints is not None else fingerprints),
        force_deps=False,
        build_ui=True,
        force_ui=force_ui,
        remote=None,
    )
    return "\n".join(commands)


def test_unchanged_ui_reuses_the_dependency_tree_and_bundle_a_sync_kept() -> None:
    joined = run_ui_update(present={"node_modules", "dist"})

    assert "cd ui && npm ci" not in joined
    assert "cd ui && npm run build" not in joined


def test_npm_ci_runs_when_the_dependency_tree_is_absent_however_the_fingerprint_reads() -> None:
    """``npm run build`` must never be asked to run without its dependencies.

    An unchanged ``ui_deps`` fingerprint describes a lockfile, not the tree
    installed from it; ``--clean`` and a fresh instance both leave the second
    missing while the first still matches.
    """
    joined = run_ui_update(present={"dist"})

    assert "cd ui && npm ci" in joined
    assert joined.index("cd ui && npm ci") < joined.index("cd ui && npm run build")


def test_missing_ui_dist_overrides_no_build_ui_before_editable_install() -> None:
    commands = []

    class RecordingRunner:
        def run(self, command, **kwargs):
            commands.append(" ".join(command))
            if "test -d ui/dist" in commands[-1]:
                return subprocess.CompletedProcess(command, 1)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.update_dependencies_and_build(
        RecordingRunner(),
        target,
        previous_fingerprints={},
        next_fingerprints={"python": "p", "ui_deps": "d", "ui_source": "s"},
        force_deps=False,
        build_ui=False,
        force_ui=False,
        remote=None,
    )

    joined = "\n".join(commands)
    install_index = next(i for i, command in enumerate(commands) if "/bin/uv sync --locked" in command)
    build_index = next(i for i, command in enumerate(commands) if "npm run build" in command)
    assert "test -d ui/dist && test -f ui/dist/index.html" in joined
    assert "cd ui && npm ci" in joined
    assert build_index < install_index


def reconcile_update(*, build_ui: bool, present: set[str]) -> set[str]:
    """The keys ``update_dependencies_and_build`` reports it reconciled."""

    class RecordingRunner:
        def run(self, command, **kwargs):
            joined = " ".join(command)
            if "ui/node_modules/.package-lock.json" in joined:
                return subprocess.CompletedProcess(command, 0 if "node_modules" in present else 1)
            if "test -d ui/dist" in joined:
                return subprocess.CompletedProcess(command, 0 if "dist" in present else 1)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )
    return incus_regression.update_dependencies_and_build(
        RecordingRunner(),
        target,
        previous_fingerprints={"python": "p", "ui_deps": "old", "ui_source": "old"},
        next_fingerprints={"python": "p", "ui_deps": "new", "ui_source": "new"},
        force_deps=False,
        build_ui=build_ui,
        force_ui=False,
        remote=None,
    )


def test_a_normal_update_reconciles_every_fingerprint_it_records(tmp_path: Path) -> None:
    """Seeded from the real key set, so a fingerprint added later is covered.

    Listing the keys here instead would pass forever while the new one silently
    went unreconciled.
    """
    write_ui_builder_stage(tmp_path)
    (tmp_path / "ui").mkdir()
    every_key = set(incus_regression.compute_fingerprints(tmp_path))

    reconciled = reconcile_update(build_ui=True, present={"node_modules", "dist"})

    # ``show_runtime`` belongs to prepare_show_runtime, which cmd_up runs
    # unconditionally; everything else is this function's to reconcile.
    assert reconciled | {"show_runtime"} == every_key


def test_no_build_ui_does_not_claim_the_ui_artifacts_it_never_touched() -> None:
    reconciled = reconcile_update(build_ui=False, present={"node_modules", "dist"})

    assert reconciled == {"python"}


def test_no_build_ui_still_claims_a_ui_it_had_to_build_anyway() -> None:
    """A missing dist overrides --no-build-ui, and then the record is honest."""
    reconciled = reconcile_update(build_ui=False, present={"node_modules"})

    assert reconciled == {"python", "ui_deps", "ui_source"}


def test_an_unreconciled_fingerprint_keeps_the_value_that_described_the_artifact() -> None:
    """The recorded fingerprint describes the artifact, not the synced source.

    Blessing the new source here is what would let the next update skip
    ``npm ci`` against a dependency tree installed from a different lockfile.
    """
    recorded = incus_regression.reconciled_fingerprints(
        {"python": "p1", "ui_deps": "d1", "ui_source": "s1"},
        {"python": "p2", "ui_deps": "d2", "ui_source": "s2"},
        {"python"},
    )

    assert recorded == {"python": "p2", "ui_deps": "d1", "ui_source": "s1"}


def test_an_unreconciled_fingerprint_with_no_history_stays_absent() -> None:
    """Absent reads as "rebuild", which is the safe answer for a first run."""
    recorded = incus_regression.reconciled_fingerprints(
        {},
        {"python": "p", "ui_deps": "d", "ui_source": "s"},
        {"python"},
    )

    assert recorded == {"python": "p"}


def test_a_no_build_ui_update_leaves_the_next_update_rebuilding_the_ui() -> None:
    """The whole point, end to end across two updates.

    A sync now keeps ``ui/node_modules``, so a stale tree survives a
    ``--no-build-ui`` update. Only the fingerprint the first update recorded
    decides whether the second one notices.
    """
    changed_lockfile = {"python": "p", "ui_deps": "new", "ui_source": "new"}
    first = reconcile_update(build_ui=False, present={"node_modules", "dist"})
    carried = incus_regression.reconciled_fingerprints(
        {"python": "p", "ui_deps": "old", "ui_source": "old"},
        changed_lockfile,
        first,
    )

    joined = run_ui_update(
        present={"node_modules", "dist"},
        previous_fingerprints=carried,
        next_fingerprints=changed_lockfile,
    )

    assert "cd ui && npm ci" in joined
    assert "cd ui && npm run build" in joined


def test_invalidating_the_record_reads_back_as_rebuild_everything(tmp_path: Path) -> None:
    """Executed rather than pattern-matched, so it proves the file really empties.

    ``read_existing_fingerprints`` turns whatever is on disk into the previous
    values every skip decision compares against, and "no keys" is the only
    shape that reads as "rebuild everything".
    """
    metadata_dir = tmp_path / "metadata"
    record = metadata_dir / "fingerprints.json"
    metadata_dir.mkdir()
    record.write_text(json.dumps({"python": "p", "ui_deps": "d", "ui_source": "s"}), encoding="utf-8")

    commands: list[list[str]] = []

    class RecordingRunner:
        def run(self, command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.invalidate_fingerprints(RecordingRunner(), target, remote=None)

    script = (
        commands[0][-1]
        .replace(incus_regression.FINGERPRINT_PATH, str(record))
        .replace(incus_regression.METADATA_DIR, str(metadata_dir))
    )
    subprocess.run(["bash", "-lc", script], check=True)

    assert json.loads(record.read_text(encoding="utf-8")) == {}


def test_a_run_that_dies_mid_build_leaves_nothing_licensing_a_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other half of what a recorded fingerprint means.

    Recording only what was rebuilt is not enough on its own: a rebuild also
    destroys the artifact the previous record described, so a run that dies
    part way through leaves a claim about something that no longer exists. If
    the next update syncs the same inputs -- a rollback, or a rerun after
    fixing the environment rather than the source -- that claim licenses
    skipping the rebuild that just failed.
    """
    calls = []

    class ExistingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        names, records = daemon_listing(*MASTER_NAMES, config={incus_regression.HOLD_CONFIG_KEYS[0]: "test-owner"})

        def run(self, command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout="{}")

    def record(name):
        def wrapper(*args, **kwargs):
            calls.append(name)

        return wrapper

    def die_mid_build(*args, **kwargs):
        calls.append("update_dependencies_and_build")
        raise RuntimeError("npm run build failed")

    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "require_incus", lambda: None)
    monkeypatch.setattr(incus_regression, "Runner", ExistingRunner)
    monkeypatch.setattr(incus_regression, "ensure_project_and_instance", record("ensure_project_and_instance"))
    monkeypatch.setattr(incus_regression, "stop_service_for_update", record("stop_service_for_update"))
    monkeypatch.setattr(incus_regression, "write_runtime_env", record("write_runtime_env"))
    monkeypatch.setattr(incus_regression, "migrate_legacy_backend_runtimes", record("migrate_legacy_backend_runtimes"))
    monkeypatch.setattr(incus_regression, "should_seed_state", lambda *args, **kwargs: False)
    monkeypatch.setattr(incus_regression, "sync_source", record("sync_source"))
    monkeypatch.setattr(incus_regression, "compute_fingerprints", lambda repo_root: {"python": "new"})
    monkeypatch.setattr(incus_regression, "read_existing_fingerprints", lambda *args, **kwargs: {"python": "old"})
    monkeypatch.setattr(incus_regression, "invalidate_fingerprints", record("invalidate_fingerprints"))
    monkeypatch.setattr(incus_regression, "update_dependencies_and_build", die_mid_build)
    monkeypatch.setattr(incus_regression, "write_metadata", record("write_metadata"))

    args = argparse.Namespace(
        target="master",
        hold_owner="test-owner",
        slug=None,
        host_port=None,
        ui_host="127.0.0.1",
        ui_port=5123,
        worktree_port_start=15200,
        worktree_port_end=15399,
        env_file=None,
        dry_run=False,
        image="avibe-regression-base-current",
        storage_pool="default",
        network="incusbr0",
        cpus="2",
        memory="4GiB",
        disk="20GiB",
        processes="4096",
        remote=None,
        clean=False,
        force_deps=False,
        no_build_ui=True,
        force_ui=False,
        reset_mode="none",
        seed=None,
    )

    with pytest.raises(RuntimeError):
        incus_regression.cmd_up(args)

    assert calls.index("invalidate_fingerprints") < calls.index("update_dependencies_and_build")
    assert "write_metadata" not in calls


def test_missing_ui_dist_rebuilds_even_when_python_is_unchanged() -> None:
    commands = []

    class RecordingRunner:
        def run(self, command, **kwargs):
            commands.append(" ".join(command))
            if "test -d ui/dist" in commands[-1]:
                return subprocess.CompletedProcess(command, 1)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.update_dependencies_and_build(
        RecordingRunner(),
        target,
        previous_fingerprints={"python": "p", "ui_deps": "d", "ui_source": "s"},
        next_fingerprints={"python": "p", "ui_deps": "d", "ui_source": "s"},
        force_deps=False,
        build_ui=False,
        force_ui=False,
        remote=None,
    )

    joined = "\n".join(commands)
    assert "test -d ui/dist && test -f ui/dist/index.html" in joined
    assert "cd ui && npm run build" in joined
    assert "/bin/uv sync --locked" in joined
    assert "--reinstall" not in joined


@pytest.mark.parametrize("invalid_timeout", ["-1", "0", "not-an-integer", "0.5"])
@pytest.mark.parametrize("from_env_file", [False, True])
def test_up_rejects_invalid_build_timeout_before_incus_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_timeout: str, from_env_file: bool
) -> None:
    name = "REGRESSION_SHOW_RUNTIME_BUILD_TIMEOUT_SECONDS"
    monkeypatch.setenv(name, invalid_timeout)
    monkeypatch.setattr(incus_regression, "current_repo_root", lambda: tmp_path)
    monkeypatch.setattr(incus_regression, "git_common_root", lambda repo_root: repo_root)
    if from_env_file:
        monkeypatch.delenv(name)
        (tmp_path / incus_regression.ENV_FILE_NAME).write_text(f"{name}={invalid_timeout}\n", encoding="utf-8")

    def unexpected_incus_access(*args, **kwargs):
        pytest.fail("Invalid configuration must fail before Incus access")

    monkeypatch.setattr(incus_regression, "require_incus", unexpected_incus_access)
    monkeypatch.setattr(incus_regression.subprocess, "run", unexpected_incus_access)
    args = incus_regression.build_parser().parse_args(["up", "--target", "master"])

    with pytest.raises(incus_regression.RegressionError, match=f"{name} must be .*integer"):
        incus_regression.cmd_up(args)

    assert not (tmp_path / ".runtime").exists()


@pytest.mark.parametrize(
    ("timeout_env", "expected_timeout"),
    [(None, incus_regression.SHOW_RUNTIME_BUILD_TIMEOUT_SECONDS), ("", 300), ("1", 1), (" 900 ", 900)],
)
def test_prepare_show_runtime_builds_archive_and_retries_from_fresh_install(
    monkeypatch: pytest.MonkeyPatch, timeout_env: str | None, expected_timeout: int
) -> None:
    commands = []
    build_timeouts = []

    class RecordingRunner:
        def __init__(self) -> None:
            self.prepare_attempts = 0

        def run(self, command, **kwargs):
            joined = " ".join(command)
            commands.append(joined)
            if "git fetch --depth 1" in joined:
                build_timeouts.append(kwargs.get("timeout"))
            if "vibe runtime prepare --strict" in joined:
                self.prepare_attempts += 1
                return subprocess.CompletedProcess(command, 1 if self.prepare_attempts == 1 else 0)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )
    monkeypatch.delenv("REGRESSION_SHOW_RUNTIME_BUILD_TIMEOUT_SECONDS", raising=False)
    if timeout_env is not None:
        monkeypatch.setenv("REGRESSION_SHOW_RUNTIME_BUILD_TIMEOUT_SECONDS", timeout_env)

    incus_regression.prepare_show_runtime(RecordingRunner(), target, remote=None)

    joined = "\n".join(commands)
    assert "git ls-remote --exit-code" in joined
    assert 'git fetch --depth 1 origin "$revision"' in joined
    assert "npm run bundle:vibe-remote" in joined
    assert 'install -m 0644 "$1" "$archive_temp"' in joined
    assert build_timeouts == [expected_timeout]
    build_command = next(command for command in commands if "git fetch --depth 1" in command)
    assert build_command.index("VIBE_SHOW_RUNTIME_ARCHIVE_PATH is required") < build_command.index("git fetch")
    assert joined.count("vibe runtime prepare --strict") == 2
    assert "rm -rf ~/.avibe/runtime/show-runtime/prebuilt/current" in joined
    assert "vibe runtime status --json" in joined


def test_prepare_show_runtime_retry_keeps_the_npm_cache() -> None:
    commands = []

    class RecordingRunner:
        def __init__(self) -> None:
            self.prepare_attempts = 0

        def run(self, command, **kwargs):
            joined = " ".join(command)
            commands.append(joined)
            if "vibe runtime prepare --strict" in joined:
                self.prepare_attempts += 1
                return subprocess.CompletedProcess(command, 1 if self.prepare_attempts == 1 else 0)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.prepare_show_runtime(RecordingRunner(), target, remote=None)

    joined = "\n".join(commands)
    assert "_cacache" not in joined
    assert "npm cache clean" not in joined


@pytest.fixture
def show_archive_builder(tmp_path, monkeypatch):
    """Use a real local Git upstream and hermetic build tools, without network."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git = shutil.which("git")
    assert git

    def commit(contents):
        (upstream / "source").write_text(contents)
        subprocess.run([git, "-C", str(upstream), "add", "source"], check=True, capture_output=True)
        subprocess.run([
            git, "-C", str(upstream), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "fixture",
        ], check=True, capture_output=True)

    subprocess.run([git, "init", "--quiet", str(upstream)], check=True)
    commit("first version")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    build_log = tmp_path / "build.log"
    monkeypatch.setenv("PATH", str(binaries) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("BUILD_LOG", str(build_log))
    monkeypatch.setenv("NODE_ID", "node-platform-arch-version")
    monkeypatch.setenv("NPM_ID", "10.0.0")
    monkeypatch.setenv("VIBE_SHOW_RUNTIME_SOURCE", "archive")
    archive = tmp_path / "cache" / "runtime.tgz"
    monkeypatch.setenv("VIBE_SHOW_RUNTIME_ARCHIVE_PATH", str(archive))
    (binaries / "node").write_text('#!/bin/sh\nprintf "%s\\n" "$NODE_ID"\n')
    (binaries / "npm").write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, subprocess, sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print(os.environ['NPM_ID']); sys.exit(0)\n"
        "with open(os.environ['BUILD_LOG'], 'a') as log: log.write(' '.join(sys.argv[1:]) + '\\n')\n"
        "if os.environ.get('FAIL_BUILD'): sys.exit(19)\n"
        "if sys.argv[1:] == ['run', 'bundle:vibe-remote']:\n"
        "    pathlib.Path('dist').mkdir(exist_ok=True)\n"
        "    pathlib.Path('dist/vibe-show-runtime-node-test.tgz').write_bytes(\n"
        f"        subprocess.check_output([{git!r}, 'rev-parse', 'HEAD']))\n"
    )
    for binary in binaries.iterdir():
        binary.chmod(0o700)
    script = incus_regression.show_runtime_archive_script().replace(
        "upstream=https://github.com/avibe-bot/vibe-show-runtime.git", "upstream=" + shlex.quote(str(upstream)),
    )

    def run(recipe=None, *, check=True, login=False):
        options = ["--noprofile", "--norc", "--login"] if login else []
        return subprocess.run(["bash", *options, "-c", recipe or script], check=check, capture_output=True, text=True)

    return run, commit, archive, build_log, script


def test_show_archive_reuses_verified_artifact_without_rewriting(show_archive_builder):
    run, _commit, archive, log, _script = show_archive_builder
    run()
    receipt = Path(str(archive) + ".build-key")

    def write_identity(path):
        value = path.stat()
        return (value.st_dev, value.st_ino, value.st_mode, value.st_uid, value.st_gid,
                value.st_size, value.st_mtime_ns, value.st_ctime_ns)

    # Reading to verify a cache hit may advance atime on Linux relatime mounts.
    # Make that eligible even when the two builds run in the same clock tick.
    for path in (archive, receipt):
        value = path.stat()
        os.utime(path, ns=(value.st_mtime_ns - 172_800_000_000_000, value.st_mtime_ns))
    before = {path: write_identity(path) for path in (archive, receipt)}
    result = run()
    assert "reusing verified build" in result.stdout
    assert all(write_identity(path) == identity for path, identity in before.items())
    assert log.read_text().splitlines() == ["ci", "run build", "run bundle:vibe-remote"]


@pytest.mark.parametrize("outcome", ["cache-hit", "non-archive", "build-failure"])
def test_show_archive_recipe_does_not_exit_the_login_shell(show_archive_builder, tmp_path, monkeypatch, outcome):
    run, commit, _archive, _log, _script = show_archive_builder
    run()
    home = tmp_path / "login-home"
    home.mkdir()
    logout_log = tmp_path / "logout.log"
    (home / ".bash_logout").write_text('printf "logout\\n" >> "$LOGOUT_LOG"\nfalse\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LOGOUT_LOG", str(logout_log))
    # Reproduce Ubuntu's failing noninteractive clear_console logout hook.
    assert run("set -euo pipefail; exit 0", check=False, login=True).returncode != 0
    assert logout_log.read_text() == "logout\n"
    logout_log.unlink()
    if outcome == "non-archive":
        monkeypatch.setenv("VIBE_SHOW_RUNTIME_SOURCE", "manifest-cache")
    elif outcome == "build-failure":
        commit("revision whose build fails")
        monkeypatch.setenv("FAIL_BUILD", "1")

    result = run(check=False, login=True)

    assert result.returncode == (19 if outcome == "build-failure" else 0)
    assert not logout_log.exists()
    if outcome == "cache-hit":
        assert "reusing verified build" in result.stdout


@pytest.mark.parametrize("change", ["revision", "node", "npm", "recipe", "missing", "corrupt", "receipt"])
def test_show_archive_rebuilds_when_reuse_proof_changes(show_archive_builder, monkeypatch, change):
    run, commit, archive, log, script = show_archive_builder
    run()
    if change == "revision":
        commit("second version")
    elif change == "node":
        monkeypatch.setenv("NODE_ID", "different-node-platform")
    elif change == "npm":
        monkeypatch.setenv("NPM_ID", "11.0.0")
    elif change == "recipe":
        script = script.replace("show-build-v1", "show-build-v2")
    elif change == "missing":
        archive.unlink()
    elif change == "corrupt":
        archive.write_bytes(b"corrupt artifact")
    else:
        Path(str(archive) + ".build-key").write_text("invalid receipt")
    result = run(script)
    assert "archive built from" in result.stdout
    assert log.read_text().splitlines().count("ci") == 2
    assert "reusing verified build" in run(script).stdout


def test_show_archive_failed_build_keeps_previous_artifact_and_receipt(show_archive_builder, monkeypatch):
    run, commit, archive, _log, _script = show_archive_builder
    run()
    receipt = Path(str(archive) + ".build-key")
    before = archive.read_bytes(), receipt.read_bytes()
    commit("new version which fails to build")
    monkeypatch.setenv("FAIL_BUILD", "1")
    assert run(check=False).returncode != 0
    assert (archive.read_bytes(), receipt.read_bytes()) == before
    monkeypatch.delenv("FAIL_BUILD")
    assert "archive built from" in run().stdout


def test_show_archive_builds_resolved_commit_when_upstream_head_moves(show_archive_builder):
    run, commit, archive, _log, script = show_archive_builder
    run()
    resolved_revision = archive.read_text().strip()
    commit("head moved after resolution")
    archive.unlink()
    script = script.replace(
        'revision=$(git ls-remote --exit-code "$upstream" HEAD | cut -f1)',
        "revision=" + resolved_revision,
    )
    assert "archive built from" in run(script).stdout
    assert archive.read_text().strip() == resolved_revision
    assert "archive built from" in run().stdout
    assert archive.read_text().strip() != resolved_revision


@pytest.mark.parametrize("probe", ["revision", "node_identity", "npm_version"])
def test_show_archive_does_not_reuse_when_an_input_cannot_be_resolved(show_archive_builder, probe):
    run, _commit, archive, _log, script = show_archive_builder
    run()
    before = archive.read_bytes()
    lines = script.splitlines()
    script = "\n".join(f"{probe}=$(false)" if line.startswith(probe + "=") else line for line in lines)
    assert run(script, check=False).returncode != 0
    assert archive.read_bytes() == before


@pytest.mark.parametrize("legacy_source", ["github", "github-source", "GitHub-Source"])
def test_retired_runtime_source_is_recognized_by_product_and_regression(
    legacy_source: str,
) -> None:
    from core.show_runtime import _normalize_runtime_source

    assert incus_regression.regression_show_runtime_source(legacy_source) == "archive"
    assert _normalize_runtime_source(legacy_source) == "manifest-cache"

    commands = []

    class RecordingRunner:
        def __init__(self) -> None:
            self.prepare_attempts = 0

        def run(self, command, **kwargs):
            joined = " ".join(command)
            commands.append(joined)
            if 'printf "%s" "${VIBE_SHOW_RUNTIME_SOURCE:-}"' in joined:
                return subprocess.CompletedProcess(command, 0, stdout=legacy_source)
            if "vibe runtime prepare --strict" in joined:
                self.prepare_attempts += 1
                return subprocess.CompletedProcess(command, 1 if self.prepare_attempts == 1 else 0)
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.prepare_show_runtime(RecordingRunner(), target, remote=None)

    joined = "\n".join(commands)
    assert "cat > /etc/avibe-regression.env" not in joined
    assert 'git fetch --depth 1 origin "$revision"' in joined
    assert joined.count("VIBE_SHOW_RUNTIME_SOURCE=archive") == 4
    archive_path = f"{incus_regression.SERVICE_HOME}/.cache/avibe-regression/vibe-show-runtime-node.tgz"
    assert joined.count(f"VIBE_SHOW_RUNTIME_ARCHIVE_PATH={archive_path}") == 4
    assert f"VIBE_SHOW_RUNTIME_SOURCE={legacy_source}" not in joined


def test_restart_waits_for_service_and_status_running() -> None:
    commands = []

    class RecordingRunner:
        def run(self, command, **kwargs):
            commands.append(" ".join(command))
            return subprocess.CompletedProcess(command, 0)

    target = incus_regression.RegressionTarget(
        target="master",
        slug="master",
        project="avr-master",
        instance="avibe-master",
        host_port=15130,
        ui_host="127.0.0.1",
        ui_port=5123,
    )

    incus_regression.restart_and_verify(RecordingRunner(), target, remote=None)

    joined = "\n".join(commands)
    assert "systemctl is-active --quiet avibe-regression.service" in joined
    assert "http://127.0.0.1:5123/status" in joined
    assert "'\"state\":\"running\"'" in joined


# opencode.ai/install as released: it only installs OpenCode 1.x (refusing 2+
# with "not an OpenCode 1 release"), and without --version it may fall back to
# the unauthenticated GitHub REST API.
_OPENCODE_INSTALLER = r"""
version=""
while [ $# -gt 0 ]; do
  case "$1" in --version) version="$2"; shift 2 ;; *) shift ;; esac
done
version="${version#v}"
if [[ "$version" =~ ^([0-9]+)\. ]] && [ "${BASH_REMATCH[1]}" -ge 2 ]; then
  echo "Error: OpenCode ${version} is not an OpenCode 1 release, so this installer can't install it." >&2
  exit 1
fi
if [ -z "$version" ]; then
  version=$(curl -s https://api.github.com/repos/anomalyco/opencode/releases/latest | sed -n 's/.*"tag_name": *"v\([^"]*\)".*/\1/p')
  [ -n "$version" ] || { echo "Failed to fetch version information"; exit 1; }
fi
echo "$version" > "$INSTALLED"
"""
# GitHub as a shared egress address sees it once its REST budget is spent and
# upstream /releases/latest has moved to OpenCode 2.x.
_RATE_LIMITED_CURL = r"""#!/bin/sh
case "$*" in
  *api.github.com*) echo '{"message":"API rate limit exceeded"}' ;;
  *releases/latest*) echo "https://github.com/anomalyco/opencode/releases/tag/v2.4.4" ;;
  *opencode.ai/install*) cat "$INSTALLER" ;;
  *) exit 22 ;;
esac
"""


def _opencode_install_steps(script: str) -> str:
    """The lines of a generated script that install OpenCode, continuations joined."""
    joined = script.replace("\\\n", " ")
    lines = [line.strip() for line in joined.splitlines()]
    return "\n".join(line for line in lines if line.startswith("opencode_home=") or "opencode.ai/install" in line)


def _generated_opencode_install(source: str) -> str:
    commands = []

    class RecordingRunner:
        def __init__(self, *, dry_run=False):
            self.dry_run = dry_run

        def run(self, command, *, check=True, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0)

    if source == "build-base":
        args = argparse.Namespace(
            dry_run=True, remote=None, source_image="images:ubuntu/24.04/cloud",
            temp_instance="avibe-regression-base-build", image="avibe-regression-base-current",
            storage_pool="default", network="incusbr0",
        )
        original_runner = incus_regression.Runner
        try:
            incus_regression.Runner = RecordingRunner
            assert incus_regression.cmd_build_base(args) == 0
        finally:
            incus_regression.Runner = original_runner
    else:
        target = incus_regression.RegressionTarget(
            target="worktree", slug="demo", project="avr-wt-demo", instance="avibe-wt-demo",
            host_port=15200, ui_host="127.0.0.1", ui_port=5123,
        )
        incus_regression.migrate_legacy_backend_runtimes(RecordingRunner(), target, remote=None)
    script = next(part for command in commands for part in command if "opencode.ai/install" in part)
    return _opencode_install_steps(script)


@pytest.mark.parametrize("source", ["build-base", "legacy-migration"])
def test_opencode_installs_when_the_github_rest_api_is_rate_limited(tmp_path: Path, source: str) -> None:
    # A fresh regression instance must install the pinned OpenCode 1.x release
    # even when the GitHub REST API is rate-limited and /releases/latest points
    # to OpenCode 2.x (which opencode.ai/install refuses).
    steps = _generated_opencode_install(source)
    assert steps
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    curl = fake_bin / "curl"
    curl.write_text(_RATE_LIMITED_CURL, encoding="utf-8")
    curl.chmod(0o755)
    installer = tmp_path / "install.sh"
    installer.write_text(_OPENCODE_INSTALLER, encoding="utf-8")
    installed = tmp_path / "installed"
    env = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "INSTALLER": str(installer),
        "INSTALLED": str(installed),
        "HOME": str(tmp_path),
        "avibe_home": str(tmp_path),
    }

    result = subprocess.run(["bash", "-euo", "pipefail", "-c", steps], env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert installed.read_text(encoding="utf-8").strip() == incus_regression.REGRESSION_OPENCODE_VERSION


@pytest.mark.parametrize("bad_version", ["2.4.4", "v2.0.0", "0.9.1", "latest", "", "1.19"])
def test_build_opencode_install_sh_rejects_unsupported_versions(bad_version: str) -> None:
    with pytest.raises(ValueError, match="only supports OpenCode 1.x"):
        incus_regression.build_opencode_install_sh(bad_version)


def test_build_opencode_install_sh_reports_clear_error_on_installer_failure(tmp_path: Path) -> None:
    steps = f"opencode_home={shlex.quote(str(tmp_path))}\n{incus_regression.build_opencode_install_sh('v1.19.6')}"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    curl = fake_bin / "curl"
    curl.write_text("#!/bin/sh\nprintf 'exit 7\\n'\n", encoding="utf-8")
    curl.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
    }

    result = subprocess.run(["bash", "-euo", "pipefail", "-c", steps], env=env, capture_output=True, text=True)

    assert result.returncode == 7
    assert "Failed to install OpenCode 1.19.6 via https://opencode.ai/install (exit 7)" in result.stderr
