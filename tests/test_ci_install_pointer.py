"""Installer delivery is independent of the signed Desktop asset checks."""

import hashlib
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import ci_install_pointer as proof

SHA = "a" * 40
OTHER = "b" * 40
FILES = {"install.sh": b"unix\n", "install.ps1": b"windows\r\n"}


@pytest.mark.parametrize("wrong", [None, "install.sh", "install.ps1", "ref", "network"])
def test_latest_stable_needs_lightweight_pointer_and_both_raw_bodies(monkeypatch, capsys, wrong):
    def read(command, **kwargs):
        if command[0] == "git":
            return (f"{OTHER}\trefs/tags/v3.2.9\n{OTHER}\trefs/tags/v3.2.11rc1\n"
                    f"{OTHER}\trefs/tags/v3.2.10\n{SHA}\trefs/tags/v3.2.10^{{}}\n"
                    f"{OTHER if wrong == 'ref' else SHA}\trefs/tags/install-stable\n").encode()
        url = command[-1]
        name = url.rsplit("/", 1)[1]
        if url == f"https://avibe.bot/{name}":
            if wrong == "network":
                raise subprocess.TimeoutExpired(command, 15)
            return (b"stale" if name == wrong else FILES[name]) + b"200"
        assert url == f"https://raw.githubusercontent.com/avibe-bot/avibe/{SHA}/{name}"
        return FILES[name] + b"200"

    monkeypatch.setattr(subprocess, "check_output", read)
    assert proof.main(["--latest"]) == (0 if wrong is None else 1)
    log = capsys.readouterr().out
    if wrong != "network":
        for name, body in FILES.items():
            assert hashlib.sha256(body).hexdigest() in log
            assert hashlib.sha256(b"stale" if name == wrong else body).hexdigest() in log


def test_rehearsal_checks_candidate_raw_bytes_without_touching_pointer(monkeypatch):
    def read(command, **kwargs):
        if command[0] == "git":
            assert command[1] == "show" and command[-1].startswith(SHA + ":")
            return FILES[command[-1].split(":")[1]]
        assert command[-1].startswith(f"https://raw.githubusercontent.com/avibe-bot/avibe/{SHA}/")
        return FILES[command[-1].split("/")[-1]].replace(b"\r", b"") + b"200"

    monkeypatch.setattr(subprocess, "check_output", read)
    assert proof.main(["--rehearse", SHA]) == 1


@pytest.mark.parametrize("propagates", [False, True])
def test_stable_wait_rechecks_both_files_and_times_out(monkeypatch, propagates):
    now = 0
    seen = []

    def sleep(seconds):
        nonlocal now
        now += seconds
        assert now <= 1800

    def download(url):
        if url.startswith("https://avibe.bot/"):
            seen.append(url)
            if url.endswith(".ps1") and not (propagates and now):
                return b"stale"
        return FILES[url.split("/")[-1]]

    monkeypatch.setattr(proof, "live_refs", lambda latest: {"refs/tags/install-stable": SHA})
    monkeypatch.setattr(proof, "download", download)
    monkeypatch.setattr(proof.time, "monotonic", lambda: now)
    monkeypatch.setattr(proof.time, "sleep", sleep)
    assert proof.main(["--stable", SHA, "--wait"]) == (0 if propagates else 1)
    assert now == (60 if propagates else 1740)
    assert seen == ["https://avibe.bot/install.sh", "https://avibe.bot/install.ps1"] * (now // 60 + 1)


def test_daily_guard_uses_public_one_liners_and_checks_installed_version():
    path = Path(__file__).resolve().parents[1] / ".github/workflows/installer-guard.yml"
    workflow = yaml.safe_load(path.read_text())
    assert set(workflow[True]) == {"schedule", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["install"]
    assert job["strategy"] == {"fail-fast": False, "matrix": {"os": ["ubuntu-latest", "macos-15", "windows-latest"]}}
    assert job["timeout-minutes"] == 15
    for command in ("curl -fsSL https://avibe.bot/install.sh | bash", "irm https://avibe.bot/install.ps1 | iex"):
        runs = [step.get("run", "") for step in job["steps"]]
        first, second = [i for i, run in enumerate(runs) if command in run]
        assert runs[first] == runs[second]
        assert any("vibe" in run and "version" in run for run in runs[first + 1:second])
