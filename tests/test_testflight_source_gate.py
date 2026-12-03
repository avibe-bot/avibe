from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest

from scripts import ci_release_backstop as backstop
from scripts import testflight_source_gate as gate

ROOT = Path(__file__).resolve().parents[1]
SHA = "c" * 40
OTHER_SHA = "d" * 40
RUN = 45807662322

LEGACY_WORKFLOW = """\
name: ios-shell
on:
  workflow_call:
jobs:
  simulator:
    runs-on: xcode-27
  pr-shard:
    runs-on: xcode-27
  pr-full-inputs:
    runs-on: ubuntu-latest
  pr-full-verdict:
    runs-on: xcode-27
"""

LEGACY_ROUTE_WORKFLOW = """\
name: ios-shell
on:
  workflow_call:
jobs:
  route:
    runs-on: ubuntu-latest
  simulator:
    needs: route
    runs-on: xcode-27
"""

LEGACY_SINGLE_WORKFLOW = """\
name: ios-shell
on:
  workflow_call:
jobs:
  simulator:
    runs-on: xcode-27
"""

FOUR_SHARD_WORKFLOW = (ROOT / ".github/workflows/ios-shell.yml").read_text(encoding="utf-8")


def _content(text: str) -> dict[str, Any]:
    return {
        "type": "file",
        "encoding": "base64",
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }


def _run(run_id: int = RUN, *, status: str = "completed", conclusion: str | None = "success",
         event: str = "push", attempt: int = 1, head_sha: str = SHA) -> dict[str, Any]:
    return {
        "id": run_id, "status": status, "conclusion": conclusion, "event": event,
        "head_branch": "master", "head_sha": head_sha, "path": ".github/workflows/lint.yml",
        "run_attempt": attempt,
    }


def _job(
    name: str,
    conclusion: str | None = "success",
    status: str = "completed",
    job_id: int = 7,
    *,
    run_id: int = RUN,
    run_attempt: int = 1,
    head_sha: str = SHA,
) -> dict[str, Any]:
    return {
        "id": job_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "head_sha": head_sha,
    }


GREEN_LEGACY_JOBS = [_job("master-full-backstop", job_id=1), _job("ios-shell / simulator", job_id=2)]


def _green_four_shard_jobs(*, run_id: int = RUN, run_attempt: int = 1, head_sha: str = SHA) -> list[dict[str, Any]]:
    return [
        _job("master-full-backstop", job_id=1, run_id=run_id, run_attempt=run_attempt, head_sha=head_sha),
        _job("ios-shell / gate-build", job_id=10, run_id=run_id, run_attempt=run_attempt, head_sha=head_sha),
        *[
            _job(f"ios-shell / gate-shard ({i})", job_id=20 + i, run_id=run_id, run_attempt=run_attempt, head_sha=head_sha)
            for i in range(4)
        ],
        _job("ios-shell / gate-verdict", job_id=30, run_id=run_id, run_attempt=run_attempt, head_sha=head_sha),
        _job("ios-shell / pr-native", conclusion="skipped", job_id=40, run_id=run_id, run_attempt=run_attempt, head_sha=head_sha),
    ]


class FakeApi:
    def __init__(
        self,
        *,
        compare: Any = None,
        runs: dict[str, list[dict[str, Any]]] | None = None,
        jobs: dict[int, list[dict[str, Any]]] | None = None,
        attempt_jobs: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
        workflow: Any = None,
    ) -> None:
        self.compare = {"status": "ahead", "merge_base_commit": {"sha": SHA}} if compare is None else compare
        self.runs = {"push": [_run()], "workflow_dispatch": []} if runs is None else runs
        self.jobs = {RUN: GREEN_LEGACY_JOBS} if jobs is None else jobs
        if attempt_jobs is None:
            self.attempt_jobs = {
                (run_id, int(run.get("run_attempt", 1))): self.jobs.get(run_id, [])
                for group in self.runs.values()
                for run in group
                if isinstance(run.get("id"), int)
                for run_id in (run["id"],)
            }
        else:
            self.attempt_jobs = attempt_jobs
        self.workflow = _content(LEGACY_WORKFLOW) if workflow is None else workflow
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def get(self, path: str, *, query: dict[str, Any] | None = None) -> Any:
        self.calls.append((path, query))
        if path == f"compare/{SHA}...master":
            if isinstance(self.compare, Exception):
                raise self.compare
            return self.compare
        if path == "actions/workflows/lint.yml/runs":
            assert query is not None and query["head_sha"] == SHA and query["branch"] == "master"
            return {"workflow_runs": self.runs.get(query["event"], []) if query["page"] == 1 else []}
        if path == f"contents/{gate.IOS_SHELL_WORKFLOW}":
            assert query is not None and query["ref"] == SHA
            if isinstance(self.workflow, Exception):
                raise self.workflow
            return self.workflow
        if "/attempts/" in path and path.endswith("/jobs"):
            assert query is not None
            parts = path.split("/")
            key = (int(parts[2]), int(parts[4]))
            source = self.attempt_jobs if self.attempt_jobs is not None else {}
            return {"jobs": source.get(key, []) if query["page"] == 1 else []}
        if path.startswith("actions/runs/") and path.endswith("/jobs"):
            assert query is not None
            return {"jobs": self.jobs.get(int(path.split("/")[2]), []) if query["page"] == 1 else []}
        raise AssertionError(f"unexpected GitHub API path: {path}")


def test_real_repository_ios_shell_workflow_classifies_as_four_shard_gate():
    assert gate.classify_ios_shell_workflow(FOUR_SHARD_WORKFLOW) == "four-shard-gate"
    assert gate.classify_ios_shell_workflow(LEGACY_WORKFLOW) == "legacy"
    assert gate.classify_ios_shell_workflow(LEGACY_ROUTE_WORKFLOW) == "legacy"
    assert gate.classify_ios_shell_workflow(LEGACY_SINGLE_WORKFLOW) == "legacy"


@pytest.mark.parametrize("workflow_text", [LEGACY_WORKFLOW, LEGACY_ROUTE_WORKFLOW, LEGACY_SINGLE_WORKFLOW],
                         ids=["pr-split-legacy", "route-simulator-legacy", "single-simulator-legacy"])
def test_a_green_legacy_master_commit_is_proven_from_exact_attempt_jobs(workflow_text):
    jobs = list(GREEN_LEGACY_JOBS)
    if workflow_text == LEGACY_ROUTE_WORKFLOW:
        jobs.append(_job("ios-shell / route", job_id=3))
    api = FakeApi(jobs={RUN: jobs}, workflow=_content(workflow_text))
    proof = gate.prove(api, SHA.upper())
    assert proof == gate.SourceProof(
        source_sha=SHA, run_id=RUN, run_attempt=1, event="push", ios_job_id=2, ios_job_name=gate.LEGACY_IOS_JOB,
    )
    assert f"run {RUN} attempt 1 (event push)" in proof.line()
    assert "ios-shell / simulator job 2 succeeded" in proof.line()
    assert (f"actions/runs/{RUN}/attempts/1/jobs", {"page": 1, "per_page": 50}) in api.calls


def test_a_green_four_shard_master_commit_is_proven_from_exact_attempt_gate_verdict():
    api = FakeApi(
        runs={"push": [_run(attempt=2)], "workflow_dispatch": []},
        jobs={RUN: _green_four_shard_jobs(run_attempt=2)},
        attempt_jobs={(RUN, 2): _green_four_shard_jobs(run_attempt=2)},
        workflow=_content(FOUR_SHARD_WORKFLOW),
    )
    proof = gate.prove(api, SHA.upper())
    assert proof == gate.SourceProof(
        source_sha=SHA, run_id=RUN, run_attempt=2, event="push", ios_job_id=30, ios_job_name=gate.GATE_VERDICT_JOB,
    )
    assert f"run {RUN} attempt 2 (event push)" in proof.line()
    assert "ios-shell / gate-verdict job 30 succeeded" in proof.line()
    assert (f"actions/runs/{RUN}/attempts/2/jobs", {"page": 1, "per_page": 50}) in api.calls


@pytest.mark.parametrize("value", ["", "c" * 39, "c" * 41, "c" * 7, "g" * 40, f" {'c' * 39} ", "HEAD", "master"])
def test_anything_but_a_full_sha_fails_before_github_is_asked(value):
    api = FakeApi()
    with pytest.raises(gate.TestFlightSourceError, match="full 40-character commit SHA"):
        gate.prove(api, value)
    assert api.calls == []


@pytest.mark.parametrize("compare", [
    {"status": "diverged", "merge_base_commit": {"sha": "d" * 40}},
    {"status": "behind", "merge_base_commit": {"sha": SHA}},
    {"status": "ahead", "merge_base_commit": {"sha": "d" * 40}},
    backstop.ReleaseBackstopError("GitHub API request failed (HTTP 404)"),
], ids=["diverged", "behind", "other-merge-base", "unknown-commit"])
def test_a_commit_off_master_fails_before_any_run_is_read(compare):
    api = FakeApi(compare=compare)
    with pytest.raises(gate.TestFlightSourceError, match="is not on master"):
        gate.prove(api, SHA)
    assert [path for path, _ in api.calls] == [f"compare/{SHA}...master"]


@pytest.mark.parametrize("runs", [
    {"push": [], "workflow_dispatch": []},
    {"push": [_run(conclusion="cancelled")], "workflow_dispatch": []},
    {"push": [_run(status="in_progress", conclusion=None)], "workflow_dispatch": []},
    {"push": [_run(conclusion="failure")], "workflow_dispatch": []},
], ids=["no-run", "cancelled", "in-progress", "failed"])
def test_a_commit_without_a_green_full_run_fails(runs):
    with pytest.raises(gate.TestFlightSourceError, match="No successful full master backstop"):
        gate.prove(FakeApi(runs=runs), SHA)


@pytest.mark.parametrize("ios", [
    [],
    [_job("ios-shell / simulator", conclusion="cancelled")],
    [_job("ios-shell / simulator", conclusion="skipped")],
    [_job("ios-shell / simulator", status="in_progress", conclusion=None)],
    [_job("ios-shell / simulator"), _job("ios-shell / simulator", job_id=8)],
    [_job("ios-shell / simulator", run_attempt=2)],
    [_job("ios-shell / simulator", head_sha=OTHER_SHA)],
    [_job("ios-shell / simulator"), _job("ios-shell / gate-verdict", job_id=9)],
    [_job("ios-shell / simulator"), _job("ios-shell / gate-build", job_id=10)],
], ids=["missing", "cancelled", "skipped", "running", "twice", "wrong-attempt", "wrong-sha", "mixed-verdict", "mixed-build"])
def test_a_green_legacy_run_without_exactly_one_green_ios_simulator_job_fails(ios):
    api = FakeApi(jobs={RUN: [_job("master-full-backstop", job_id=1), *ios]}, workflow=_content(LEGACY_ROUTE_WORKFLOW))
    with pytest.raises(gate.TestFlightSourceError, match="ios-shell / simulator|job identity mismatch"):
        gate.prove(api, SHA)


@pytest.mark.parametrize("fault,match", [
    ("no-verdict", "gate-verdict"),
    ("verdict-red-with-green-shards", "gate-verdict.*failure"),
    ("verdict-cancelled", "gate-verdict.*cancelled"),
    ("verdict-skipped", "gate-verdict.*skipped"),
    ("duplicate-verdict", "2 'ios-shell / gate-verdict'"),
    ("missing-shard", "gate-shard \\(3\\)"),
    ("red-shard", "gate-shard \\(2\\).*failure"),
    ("missing-build", "gate-build"),
    ("wrong-attempt-verdict", "job identity mismatch"),
    ("wrong-attempt-shard", "job identity mismatch"),
    ("wrong-attempt-backstop", "job identity mismatch"),
    ("wrong-sha", "job identity mismatch"),
    ("wrong-run-id", "job identity mismatch"),
    ("old-name-present-skipped", "unexpectedly includes legacy"),
    ("old-name-present-success", "unexpectedly includes legacy"),
    ("extra-gate-job", "unexpected iOS gate jobs"),
])
def test_four_shard_candidate_rejects_every_invalid_verdict_or_identity(fault, match):
    jobs = _green_four_shard_jobs(run_attempt=2)
    if fault == "no-verdict":
        jobs = [j for j in jobs if j["name"] != gate.GATE_VERDICT_JOB]
    elif fault == "verdict-red-with-green-shards":
        for j in jobs:
            if j["name"] == gate.GATE_VERDICT_JOB:
                j["conclusion"] = "failure"
    elif fault == "verdict-cancelled":
        for j in jobs:
            if j["name"] == gate.GATE_VERDICT_JOB:
                j["conclusion"] = "cancelled"
    elif fault == "verdict-skipped":
        for j in jobs:
            if j["name"] == gate.GATE_VERDICT_JOB:
                j["conclusion"] = "skipped"
    elif fault == "duplicate-verdict":
        jobs.append(_job(gate.GATE_VERDICT_JOB, job_id=31, run_attempt=2))
    elif fault == "missing-shard":
        jobs = [j for j in jobs if j["name"] != "ios-shell / gate-shard (3)"]
    elif fault == "red-shard":
        for j in jobs:
            if j["name"] == "ios-shell / gate-shard (2)":
                j["conclusion"] = "failure"
    elif fault == "missing-build":
        jobs = [j for j in jobs if j["name"] != gate.GATE_BUILD_JOB]
    elif fault == "wrong-attempt-verdict":
        for j in jobs:
            if j["name"] == gate.GATE_VERDICT_JOB:
                j["run_attempt"] = 1
    elif fault == "wrong-attempt-shard":
        for j in jobs:
            if j["name"] == "ios-shell / gate-shard (1)":
                j["run_attempt"] = 1
    elif fault == "wrong-attempt-backstop":
        for j in jobs:
            if j["name"] == "master-full-backstop":
                j["run_attempt"] = 1
    elif fault == "wrong-sha":
        for j in jobs:
            if j["name"] == gate.GATE_VERDICT_JOB:
                j["head_sha"] = OTHER_SHA
    elif fault == "wrong-run-id":
        for j in jobs:
            if j["name"] == gate.GATE_VERDICT_JOB:
                j["run_id"] = RUN + 1
    elif fault == "old-name-present-skipped":
        jobs.append(_job(gate.LEGACY_IOS_JOB, conclusion="skipped", job_id=99, run_attempt=2))
    elif fault == "old-name-present-success":
        jobs.append(_job(gate.LEGACY_IOS_JOB, conclusion="success", job_id=99, run_attempt=2))
    elif fault == "extra-gate-job":
        jobs.append(_job("ios-shell / gate-shard (4)", job_id=99, run_attempt=2))
    api = FakeApi(
        runs={"push": [_run(attempt=2)], "workflow_dispatch": []},
        jobs={RUN: _green_four_shard_jobs(run_attempt=2)},
        attempt_jobs={(RUN, 2): jobs},
        workflow=_content(FOUR_SHARD_WORKFLOW),
    )
    with pytest.raises(gate.TestFlightSourceError, match=match):
        gate.prove(api, SHA)


@pytest.mark.parametrize("workflow_text", [
    FOUR_SHARD_WORKFLOW.replace("shard: [0, 1, 2, 3]", "shard: [0, 1, 2]"),
    FOUR_SHARD_WORKFLOW.replace("python3 -m ios.scripts.method_gate verdict", "true"),
    FOUR_SHARD_WORKFLOW + "\n  simulator:\n    runs-on: xcode-27\n",
    "name: ios-shell\njobs:\n  custom-ios:\n    runs-on: xcode-27\n",
    "not a workflow",
], ids=["three-shards", "no-verdict-cmd", "mixed-simulator-and-gate", "unknown-job", "empty"])
def test_unknown_workflow_version_fails_closed(workflow_text):
    api = FakeApi(
        runs={"push": [_run(attempt=1)], "workflow_dispatch": []},
        jobs={RUN: _green_four_shard_jobs(run_attempt=1)},
        attempt_jobs={(RUN, 1): _green_four_shard_jobs(run_attempt=1)},
        workflow=_content(workflow_text),
    )
    with pytest.raises(gate.TestFlightSourceError, match="unknown|parse|mixed"):
        gate.prove(api, SHA)


def test_unreadable_workflow_or_missing_attempt_fails_closed():
    unreadable = FakeApi(workflow=backstop.ReleaseBackstopError("HTTP 500"))
    with pytest.raises(gate.TestFlightSourceError, match="could not read"):
        gate.prove(unreadable, SHA)

    no_attempt = FakeApi(
        runs={"push": [_run(attempt=0)], "workflow_dispatch": []},
        jobs={RUN: _green_four_shard_jobs(run_attempt=1)},
        attempt_jobs={(RUN, 1): _green_four_shard_jobs(run_attempt=1)},
        workflow=_content(FOUR_SHARD_WORKFLOW),
    )
    with pytest.raises(gate.TestFlightSourceError, match="invalid run_attempt"):
        gate.prove(no_attempt, SHA)


def test_a_rerun_attempt_and_a_dispatched_full_run_count_as_the_backstop_reads_them():
    attempt3_jobs = [
        _job("master-full-backstop", job_id=1, run_attempt=3),
        _job("ios-shell / simulator", job_id=2, run_attempt=3),
    ]
    rerun = FakeApi(runs={"push": [_run(attempt=3)], "workflow_dispatch": []}, jobs={RUN: attempt3_jobs})
    assert gate.prove(rerun, SHA).run_attempt == 3
    dispatched = FakeApi(runs={"push": [_run(41, conclusion="cancelled")],
                               "workflow_dispatch": [_run(event="workflow_dispatch")]})
    proof = gate.prove(dispatched, SHA)
    assert (proof.run_id, proof.event) == (RUN, "workflow_dispatch")


def test_main_writes_the_proven_sha_for_the_build_job_and_fails_closed(tmp_path, monkeypatch, capsys):
    output = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(gate.backstop, "GitHubApi", lambda repository, token: FakeApi())
    assert gate.main(["--repository", "o/r", "--token", "t", "--source-sha", SHA]) == 0
    assert output.read_text() == f"source_sha={SHA}\nrun_id={RUN}\nrun_attempt=1\n"
    assert "verified" in capsys.readouterr().out

    output.write_text("")
    assert gate.main(["--repository", "o/r", "--token", "t", "--source-sha", "c" * 7]) == 1
    assert output.read_text() == ""
    assert "::error::" in capsys.readouterr().err
