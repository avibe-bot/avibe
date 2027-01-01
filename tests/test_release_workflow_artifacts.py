"""Artifact trust boundary: API fixtures, real ZIP bytes and filesystem writes."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import io
from pathlib import Path
import subprocess
import zipfile

import pytest

from scripts import release_workflow_artifacts as artifacts

SHA = "a" * 40
REPO = "fixture/avibe"


def zip_bytes(files=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in (files or {"index.html": b"verified UI", "assets/app.js": b"script"}).items():
            archive.writestr(name, content)
    return stream.getvalue()


def job(name="build-linux-artifacts"):
    return {"name": name, "run_id": 42, "run_attempt": 2, "status": "completed", "conclusion": "success",
            "started_at": "2026-11-11T00:01:00Z", "completed_at": "2026-11-11T00:02:00Z"}


@pytest.fixture
def producer(monkeypatch):
    data = zip_bytes()
    run = {"id": 42, "run_attempt": 2, "head_sha": SHA, "path": ".github/workflows/lint.yml",
           "head_branch": "master", "event": "push", "status": "completed", "conclusion": "success",
           "run_started_at": "2026-11-11T00:00:00Z"}
    artifact = {"id": 7, "name": "ui-dist-linux", "expired": False,
                "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                "created_at": "2026-11-11T00:01:50Z", "updated_at": "2026-11-11T00:01:51Z",
                "workflow_run": {"id": 42, "head_sha": SHA}}
    state = {"run": run, "jobs": [job(), job("master-full-backstop")], "artifacts": [artifact],
             "zip": data, "calls": []}

    def api(repository, path):
        assert repository == REPO
        state["calls"].append(path)
        if path == "actions/runs/42":
            return deepcopy(state["run"])
        if path == "actions/runs/42/attempts/2/jobs?per_page=25&page=1":
            return {"jobs": deepcopy(state["jobs"])}
        if path == "actions/runs/42/artifacts?per_page=25&page=1":
            return {"artifacts": deepcopy(state["artifacts"])}
        raise AssertionError(path)

    def transport(command, **kwargs):
        assert command == ["gh", "api", f"repos/{REPO}/actions/artifacts/7/zip"]
        kwargs["stdout"].write(state["zip"])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(artifacts, "gh_json", api)
    monkeypatch.setattr(artifacts.subprocess, "run", transport)
    return state


def test_ui_reuse_proves_run_attempt_job_window_and_actual_zip(producer, tmp_path):
    target = tmp_path / "ui/dist"
    assert artifacts.reuse_ui(REPO, "42", 2, SHA, target)
    assert (target / "index.html").read_bytes() == b"verified UI"
    assert (target / "assets/app.js").read_bytes() == b"script"
    assert producer["calls"].count("actions/runs/42") == 2


def test_ui_without_a_backstop_proof_makes_no_network_requests(producer, tmp_path):
    assert not artifacts.reuse_ui(REPO, "", 0, SHA, tmp_path / "dist")
    assert producer["calls"] == []


@pytest.mark.parametrize("change", [
    "sha", "attempt", "workflow", "event", "branch", "run-failed", "certificate",
    "job-attempt", "job-inherited", "certificate-inherited", "missing-start", "job-failed", "expired", "missing", "artifact-sha", "old-attempt", "digest", "zip",
])
def test_ui_rejects_unproven_or_corrupt_artifact_before_promoting(producer, tmp_path, change):
    if change in {"sha", "attempt", "workflow", "event", "branch", "run-failed"}:
        key, value = {"sha": ("head_sha", "b" * 40), "attempt": ("run_attempt", 3),
                      "workflow": ("path", "other.yml"), "event": ("event", "pull_request"),
                      "branch": ("head_branch", "feature"), "run-failed": ("conclusion", "failure")}[change]
        producer["run"][key] = value
    elif change == "certificate":
        producer["jobs"].pop()
    elif change == "job-attempt":
        producer["jobs"][0]["run_attempt"] = 1
    elif change == "job-inherited":
        # Real GitHub partial-rerun shape: relabelled attempt, old timestamps.
        producer["run"]["run_started_at"] = "2026-11-11T00:01:10Z"
        producer["jobs"][1]["started_at"] = "2026-11-11T00:01:10Z"
        producer["jobs"][0]["created_at"] = "2026-11-11T00:01:11Z"
    elif change == "certificate-inherited":
        producer["run"]["run_started_at"] = "2026-11-11T00:01:10Z"
        producer["jobs"][0]["started_at"] = "2026-11-11T00:01:10Z"
    elif change == "missing-start":
        producer["run"].pop("run_started_at")
    elif change == "job-failed":
        producer["jobs"][0]["conclusion"] = "failure"
    elif change == "missing":
        producer["artifacts"] = []
    elif change == "expired":
        producer["artifacts"][0]["expired"] = True
    elif change == "artifact-sha":
        producer["artifacts"][0]["workflow_run"]["head_sha"] = "b" * 40
    elif change == "old-attempt":
        producer["artifacts"][0]["created_at"] = "2026-11-10T00:01:50Z"
    elif change == "digest":
        producer["artifacts"][0]["digest"] = None
    elif change == "zip":
        producer["zip"] += b"corruption"
    target = tmp_path / "dist"
    with pytest.raises(artifacts.ArtifactError):
        artifacts.reuse_ui(REPO, "42", 2, SHA, target)
    assert not target.exists()


@pytest.mark.parametrize("member", ["../outside", "/absolute", "a/../../outside", "a\\outside", "C:/outside"])
def test_even_digest_matching_zip_cannot_escape_destination(producer, tmp_path, member):
    producer["zip"] = zip_bytes({member: b"bad"})
    producer["artifacts"][0]["digest"] = "sha256:" + hashlib.sha256(producer["zip"]).hexdigest()
    with pytest.raises(artifacts.ArtifactError, match="Unsafe"):
        artifacts.download_verified(REPO, producer["artifacts"][0], tmp_path / "dist")
    assert not (tmp_path / "outside").exists()


def release_producer(producer):
    producer["run"].update(path=".github/workflows/release_ai.yml", status="in_progress", conclusion=None)
    producer["jobs"] = [job("build-assets")]
    producer["artifacts"][0]["name"] = "release-dist-2"


def test_publish_waits_for_successful_current_attempt_before_downloading(producer, tmp_path, monkeypatch):
    release_producer(producer)
    monkeypatch.setattr(artifacts.time, "sleep", lambda _: pytest.fail("unexpected runner wait"))
    artifacts.fetch_build(REPO, "42", 2, SHA, tmp_path / "dist")
    assert (tmp_path / "dist/index.html").read_bytes() == b"verified UI"


@pytest.mark.parametrize("change", ["failed", "cancelled", "skipped", "new-attempt", "job-old-attempt", "job-inherited", "old-artifact", "run-cancelled"])
def test_publish_fails_closed_for_failure_cancel_and_rerun(producer, tmp_path, change):
    release_producer(producer)
    if change in {"failed", "cancelled", "skipped"}:
        producer["jobs"][0]["conclusion"] = change
    elif change == "new-attempt":
        producer["run"]["run_attempt"] = 3
    elif change == "job-old-attempt":
        producer["jobs"][0]["run_attempt"] = 1
    elif change == "job-inherited":
        producer["run"]["run_started_at"] = "2026-11-11T00:01:10Z"
    elif change == "old-artifact":
        producer["artifacts"][0]["name"] = "release-dist-1"
    else:
        producer["run"]["conclusion"] = "cancelled"
    with pytest.raises(artifacts.ArtifactError):
        artifacts.fetch_build(REPO, "42", 2, SHA, tmp_path / "dist")
    assert not (tmp_path / "dist").exists()


def test_transient_status_failure_retries_but_never_becomes_proof(producer, tmp_path, monkeypatch):
    release_producer(producer)
    original = artifacts.gh_json
    calls = []

    def transient(repository, path):
        calls.append(path)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(1, ["gh", "api"])
        return original(repository, path)

    sleeps = []
    monkeypatch.setattr(artifacts, "gh_json", transient)
    monkeypatch.setattr(artifacts.time, "sleep", sleeps.append)
    artifacts.fetch_build(REPO, "42", 2, SHA, tmp_path / "dist")
    assert sleeps == [1]
    assert (tmp_path / "dist/index.html").exists()


def test_persistent_status_failure_exhausts_the_wait_budget(producer, tmp_path, monkeypatch):
    release_producer(producer)

    def unavailable(repository, path):
        raise subprocess.TimeoutExpired(["gh", "api"], 60)

    monkeypatch.setattr(artifacts, "gh_json", unavailable)
    sleeps = []
    monkeypatch.setattr(artifacts.time, "sleep", sleeps.append)
    with pytest.raises(subprocess.TimeoutExpired):
        artifacts.fetch_build(REPO, "42", 2, SHA, tmp_path / "dist")
    assert sleeps == [1, 2]
    assert not (tmp_path / "dist").exists()


@pytest.mark.parametrize("jobs", [[], [dict(job("build-assets"), status="in_progress", conclusion=None)]])
def test_missing_or_unfinished_job_refuses_immediately(producer, tmp_path, monkeypatch, jobs):
    release_producer(producer)
    producer["jobs"] = jobs
    monkeypatch.setattr(artifacts.time, "sleep", lambda _: pytest.fail("unexpected runner wait"))
    with pytest.raises(artifacts.ArtifactError, match="No completed"):
        artifacts.fetch_build(REPO, "42", 2, SHA, tmp_path / "dist")


def test_ui_cli_fallback_is_nonfatal_but_publish_proof_failure_is_fatal(producer, tmp_path, monkeypatch):
    producer["run"]["run_attempt"] = 3
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    arguments = ["script", "reuse-ui", "--repository", REPO, "--run-id", "42", "--attempt", "2",
                 "--sha", SHA, "--destination", str(tmp_path / "dist")]
    monkeypatch.setattr("sys.argv", arguments)
    assert artifacts.main() == 0
    assert output.read_text() == "reused=false\n"
    arguments[1] = "fetch-build"
    assert artifacts.main() == 1


def test_a_long_list_is_read_in_pages_github_still_answers(monkeypatch):
    jobs, asked = [{"id": number} for number in range(77)], []

    def answer(_repository, path):
        page = int(path.rpartition("=")[2])
        asked.append(path)
        return {"jobs": jobs[(page - 1) * 25 : page * 25]}

    monkeypatch.setattr(artifacts, "gh_json", answer)
    assert artifacts.listed("o/r", "actions/runs/1/attempts/3/jobs", "jobs") == jobs
    assert asked == [f"actions/runs/1/attempts/3/jobs?per_page=25&page={page}" for page in (1, 2, 3, 4)]
