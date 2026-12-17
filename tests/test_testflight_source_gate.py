from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Any
import zipfile

import pytest

from scripts import ci_release_backstop as backstop
from scripts import ios_candidate_proof as ios_proof
from scripts import testflight_source_gate as gate

ROOT = Path(__file__).resolve().parents[1]
RC_TSV_TEXT = (ROOT / "ios/ci/rc-candidate-set.tsv").read_text(encoding="utf-8")
RC_COUNT, RC_DIGEST = ios_proof.compute_rc_set_digest(RC_TSV_TEXT)
SHA = "c" * 40
WORKFLOW_SHA = "e" * 40
OTHER_SHA = "d" * 40
RUN = 45807662322
IOS_RUN = 55807662322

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


def _content(text: str) -> dict[str, Any]:
    return {
        "type": "file",
        "encoding": "base64",
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }


def _zip_proof(payload: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(ios_proof.RC_PROOF_FILENAME, json.dumps(payload, sort_keys=True))
    return buf.getvalue()


def _proof_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": 1,
        "repository": "o/r",
        "workflow_path": ios_proof.IOS_GATE_WORKFLOW_PATH,
        "workflow_ref": ios_proof.MASTER_REF,
        "workflow_sha": WORKFLOW_SHA,
        "event": "workflow_dispatch",
        "run_id": str(IOS_RUN),
        "run_attempt": "2",
        "mode": "rc",
        "source_sha": SHA,
        "verdict_job": ios_proof.RC_VERDICT_JOB,
        "plan_sha": "a" * 64,
        "products_sha": "b" * 64,
        "products_id": "777",
        "shard_count": 4,
        "shards": [0, 1, 2, 3],
        "rc_candidate_count": RC_COUNT,
        "assigned_count": RC_COUNT,
        "passed_count": RC_COUNT,
        "rc_set_sha256": RC_DIGEST,
        "retired": [],
    }
    base.update(overrides)
    return base


def _run(run_id: int = RUN, *, status: str = "completed", conclusion: str | None = "success",
         event: str = "push", attempt: int = 1, head_sha: str = SHA) -> dict[str, Any]:
    return {
        "id": run_id, "status": status, "conclusion": conclusion, "event": event,
        "head_branch": "master", "head_sha": head_sha, "path": ".github/workflows/lint.yml",
        "run_attempt": attempt,
    }


def _ios_run(run_id: int = IOS_RUN, *, status: str = "completed", conclusion: str | None = "success",
             event: str = "workflow_dispatch", attempt: int = 2, head_sha: str = WORKFLOW_SHA,
             name: str = ios_proof.IOS_GATE_WORKFLOW_NAME, display_title: str | None = None) -> dict[str, Any]:
    return {
        "id": run_id, "name": name,
        "display_title": ios_proof.expected_rc_run_name(SHA) if display_title is None else display_title,
        "status": status, "conclusion": conclusion, "event": event,
        "head_branch": "master", "head_sha": head_sha, "path": ios_proof.IOS_GATE_WORKFLOW_PATH,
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


def _green_ios_gate_jobs(*, run_id: int = IOS_RUN, run_attempt: int = 2, head_sha: str = WORKFLOW_SHA) -> list[dict[str, Any]]:
    return [
        _job("prepare", job_id=10, run_id=run_id, run_attempt=run_attempt, head_sha=head_sha),
        _job("gate-build", job_id=11, run_id=run_id, run_attempt=run_attempt, head_sha=head_sha),
        *[
            _job(f"gate-shard ({i})", job_id=20 + i, run_id=run_id, run_attempt=run_attempt, head_sha=head_sha)
            for i in range(4)
        ],
        _job("ios-gate-verdict", job_id=30, run_id=run_id, run_attempt=run_attempt, head_sha=head_sha),
    ]


GREEN_LEGACY_JOBS = [_job("master-full-backstop", job_id=1), _job("ios-shell / simulator", job_id=2)]


class FakeApi:
    def __init__(
        self,
        *,
        repository: str = "o/r",
        compare: Any = None,
        runs: dict[str, list[dict[str, Any]]] | None = None,
        jobs: dict[int, list[dict[str, Any]]] | None = None,
        attempt_jobs: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
        workflow: Any = None,
        has_ios_gate: bool = False,
        ios_runs: list[dict[str, Any]] | None = None,
        ios_artifacts: dict[int, list[dict[str, Any]]] | None = None,
        artifact_bytes: dict[int, bytes] | None = None,
    ) -> None:
        self.repository = repository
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
        self.has_ios_gate = has_ios_gate
        self.ios_runs = list(ios_runs or [])
        self.ios_artifacts = ios_artifacts or {}
        self.artifact_bytes = artifact_bytes or {}
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def get_optional(self, path: str, *, query: dict[str, Any] | None = None) -> Any | None:
        self.calls.append((path, query))
        if path == f"contents/{ios_proof.IOS_GATE_WORKFLOW_PATH}":
            return {"type": "file"} if self.has_ios_gate else None
        return self.get(path, query=query)

    def get_bytes(self, path: str, *, query: dict[str, Any] | None = None) -> bytes:
        self.calls.append((path, query))
        art_id = int(path.split("/")[2])
        return self.artifact_bytes[art_id]

    def get(self, path: str, *, query: dict[str, Any] | None = None) -> Any:
        self.calls.append((path, query))
        if path == f"compare/{SHA}...master":
            if isinstance(self.compare, Exception):
                raise self.compare
            return self.compare
        if path == f"compare/{WORKFLOW_SHA}...master":
            return {"status": "ahead", "merge_base_commit": {"sha": WORKFLOW_SHA}}
        if path == f"contents/{ios_proof.RC_CANDIDATE_SET_PATH}":
            return _content(RC_TSV_TEXT)
        if path == "actions/workflows/lint.yml/runs":
            assert query is not None and query["head_sha"] == SHA and query["branch"] == "master"
            return {"workflow_runs": self.runs.get(query["event"], []) if query["page"] == 1 else []}
        if path == "actions/workflows/ios-gate.yml/runs":
            q = query or {}
            assert "created" not in q and "status" not in q  # TestFlight never enters ancestor discovery.
            rows = [
                r for r in self.ios_runs
                if ("head_sha" not in q or r["head_sha"] == q["head_sha"])
                and ("branch" not in q or r["head_branch"] == q["branch"])
            ]
            return {"total_count": len(rows), "workflow_runs": rows if q.get("page", 1) == 1 else []}
        if path.startswith("actions/runs/") and path.endswith("/artifacts"):
            run_id = int(path.split("/")[2])
            rows = self.ios_artifacts.get(run_id, [])
            return {"total_count": len(rows), "artifacts": rows if (query or {}).get("page", 1) == 1 else []}
        if path == f"contents/{gate.IOS_SHELL_WORKFLOW}":
            assert query is not None and query["ref"] == SHA
            if isinstance(self.workflow, Exception):
                raise self.workflow
            return self.workflow
        if "/attempts/" in path and path.endswith("/jobs"):
            assert query is not None
            parts = path.split("/")
            key = (int(parts[2]), int(parts[4]))
            rows = self.attempt_jobs.get(key, [])
            return {"total_count": len(rows), "jobs": rows if query["page"] == 1 else []}
        if path.startswith("actions/runs/") and path.endswith("/jobs"):
            assert query is not None
            return {"jobs": self.jobs.get(int(path.split("/")[2]), []) if query["page"] == 1 else []}
        raise AssertionError(f"unexpected GitHub API path: {path}")


def _post_cutover_api(
    *,
    ios_jobs: list[dict[str, Any]] | None = None,
    proof_overrides: dict[str, Any] | None = None,
    ios_run: dict[str, Any] | None = None,
    artifact_name: str = "ios-gate-rc-proof-2",
) -> FakeApi:
    run = _ios_run() if ios_run is None else ios_run
    jobs = _green_ios_gate_jobs() if ios_jobs is None else ios_jobs
    return FakeApi(
        has_ios_gate=True,
        runs={"push": [_run()], "workflow_dispatch": []},
        attempt_jobs={
            (RUN, 1): [_job("master-full-backstop", job_id=1)],
            (IOS_RUN, int(run.get("run_attempt", 2))): jobs,
        },
        ios_runs=[run],
        ios_artifacts={IOS_RUN: [{"id": 700, "name": artifact_name, "expired": False}]},
        artifact_bytes={700: _zip_proof(_proof_payload(**(proof_overrides or {})))},
    )


def test_legacy_ios_shell_workflow_classification():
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


def test_a_green_post_cutover_commit_requires_both_non_ios_backstop_and_ios_gate_rc_proof():
    api = _post_cutover_api()
    proof = gate.prove(api, SHA.upper())
    assert proof == gate.SourceProof(
        source_sha=SHA,
        run_id=RUN,
        run_attempt=1,
        event="push",
        ios_job_id=30,
        ios_job_name="ios-gate-verdict",
        ios_gate_run_id=IOS_RUN,
        ios_gate_run_attempt=2,
        ios_rc_set_sha256=RC_DIGEST,
    )
    assert f"non-iOS full master backstop run {RUN} attempt 1" in proof.line()
    assert f"trusted ios-gate RC run {IOS_RUN} attempt 2 (ios-gate-verdict, rc_set_sha256={RC_DIGEST}) succeeded" in proof.line()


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
    with pytest.raises(gate.TestFlightSourceError, match="is not on master|HTTP 404"):
        gate.prove(api, SHA)
    assert [path for path, _ in api.calls] == [f"compare/{SHA}...master"]


@pytest.mark.parametrize("runs", [
    {"push": [], "workflow_dispatch": []},
    {"push": [_run(conclusion="cancelled")], "workflow_dispatch": []},
    {"push": [_run(status="in_progress", conclusion=None)], "workflow_dispatch": []},
    {"push": [_run(conclusion="failure")], "workflow_dispatch": []},
], ids=["no-run", "cancelled", "in-progress", "failed"])
def test_a_commit_without_a_green_full_run_fails(runs):
    with pytest.raises(gate.TestFlightSourceError, match="No green full master backstop"):
        gate.prove(FakeApi(runs=runs), SHA)


@pytest.mark.parametrize("ios", [
    [],
    [_job("ios-shell / simulator", conclusion="cancelled")],
    [_job("ios-shell / simulator", conclusion="skipped")],
    [_job("ios-shell / simulator", status="in_progress", conclusion=None)],
    [_job("ios-shell / simulator"), _job("ios-shell / simulator", job_id=8)],
    [_job("ios-shell / simulator", run_attempt=2)],
    [_job("ios-shell / simulator", head_sha=OTHER_SHA)],
], ids=["missing", "cancelled", "skipped", "running", "twice", "wrong-attempt", "wrong-sha"])
def test_a_green_legacy_run_without_exactly_one_green_ios_simulator_job_fails(ios):
    api = FakeApi(jobs={RUN: [_job("master-full-backstop", job_id=1), *ios]}, workflow=_content(LEGACY_ROUTE_WORKFLOW))
    with pytest.raises(gate.TestFlightSourceError, match="ios-shell / simulator|job identity mismatch"):
        gate.prove(api, SHA)


@pytest.mark.parametrize("fault,match", [
    ("no-verdict", "missing/duplicate required RC jobs"),
    ("verdict-red", "concluded 'failure'"),
    ("verdict-cancelled", "concluded 'cancelled'"),
    ("verdict-skipped", "expected completed/success"),
    ("duplicate-verdict", "missing/duplicate required RC jobs"),
    ("missing-shard", "missing/duplicate required RC jobs"),
    ("red-shard", "concluded 'failure'"),
    ("missing-build", "missing/duplicate required RC jobs"),
    ("wrong-attempt-verdict", "job identity mismatch"),
    ("wrong-attempt-shard", "job identity mismatch"),
    ("wrong-sha-verdict", "job identity mismatch"),
    ("wrong-run-id-verdict", "job identity mismatch"),
    ("optional-pr-mode", "cannot certify an RC candidate"),
    ("optional-pr-artifact", "No passing trusted iOS RC"),
    ("wrong-source-sha", "No passing trusted iOS RC"),
])
def test_post_cutover_candidate_rejects_every_invalid_rc_proof_or_identity(fault, match):
    jobs = _green_ios_gate_jobs()
    proof_overrides: dict[str, Any] = {}
    artifact_name = "ios-gate-rc-proof-2"
    if fault == "no-verdict":
        jobs = [j for j in jobs if j["name"] != "ios-gate-verdict"]
    elif fault == "verdict-red":
        for j in jobs:
            if j["name"] == "ios-gate-verdict":
                j["conclusion"] = "failure"
    elif fault == "verdict-cancelled":
        for j in jobs:
            if j["name"] == "ios-gate-verdict":
                j["conclusion"] = "cancelled"
    elif fault == "verdict-skipped":
        for j in jobs:
            if j["name"] == "ios-gate-verdict":
                j["conclusion"] = "skipped"
    elif fault == "duplicate-verdict":
        jobs.append(_job("ios-gate-verdict", job_id=31, run_id=IOS_RUN, run_attempt=2, head_sha=WORKFLOW_SHA))
    elif fault == "missing-shard":
        jobs = [j for j in jobs if j["name"] != "gate-shard (3)"]
    elif fault == "red-shard":
        for j in jobs:
            if j["name"] == "gate-shard (2)":
                j["conclusion"] = "failure"
    elif fault == "missing-build":
        jobs = [j for j in jobs if j["name"] != "gate-build"]
    elif fault == "wrong-attempt-verdict":
        for j in jobs:
            if j["name"] == "ios-gate-verdict":
                j["run_attempt"] = 1
    elif fault == "wrong-attempt-shard":
        for j in jobs:
            if j["name"] == "gate-shard (1)":
                j["run_attempt"] = 1
    elif fault == "wrong-sha-verdict":
        for j in jobs:
            if j["name"] == "ios-gate-verdict":
                j["head_sha"] = OTHER_SHA
    elif fault == "wrong-run-id-verdict":
        for j in jobs:
            if j["name"] == "ios-gate-verdict":
                j["run_id"] = IOS_RUN + 1
    elif fault == "optional-pr-mode":
        proof_overrides["mode"] = "optional-pr"
    elif fault == "optional-pr-artifact":
        artifact_name = "ios-gate-optional-pr-proof-2"
        proof_overrides["mode"] = "optional-pr"
    elif fault == "wrong-source-sha":
        proof_overrides["source_sha"] = OTHER_SHA

    api = _post_cutover_api(ios_jobs=jobs, proof_overrides=proof_overrides, artifact_name=artifact_name)
    with pytest.raises(gate.TestFlightSourceError, match=match):
        gate.prove(api, SHA)


@pytest.mark.parametrize("workflow_text", [
    "name: ios-shell\njobs:\n  custom-ios:\n    runs-on: xcode-27\n",
    "not a workflow",
], ids=["unknown-job", "empty"])
def test_unknown_legacy_workflow_version_fails_closed(workflow_text):
    api = FakeApi(workflow=_content(workflow_text))
    with pytest.raises(gate.TestFlightSourceError, match="unknown|parse"):
        gate.prove(api, SHA)


def test_unreadable_workflow_or_missing_attempt_fails_closed():
    unreadable = FakeApi(workflow=backstop.ReleaseBackstopError("HTTP 500"))
    with pytest.raises(gate.TestFlightSourceError, match="could not read"):
        gate.prove(unreadable, SHA)

    no_attempt = FakeApi(runs={"push": [_run(attempt=0)], "workflow_dispatch": []})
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
    monkeypatch.setattr(gate.backstop, "GitHubApi", lambda repository, token: _post_cutover_api())
    assert gate.main(["--repository", "o/r", "--token", "t", "--source-sha", SHA]) == 0
    assert output.read_text() == (
        f"source_sha={SHA}\nrun_id={RUN}\nrun_attempt=1\nios_job_id=30\n"
        f"ios_job_name=ios-gate-verdict\nios_gate_run_id={IOS_RUN}\nios_gate_run_attempt=2\n"
        f"ios_rc_set_sha256={RC_DIGEST}\n"
    )
    assert "verified" in capsys.readouterr().out

    output.write_text("")
    assert gate.main(["--repository", "o/r", "--token", "t", "--source-sha", "c" * 7]) == 1
    assert output.read_text() == ""
    assert "::error::" in capsys.readouterr().err


def test_testflight_source_gate_enforces_exact_sha_only_never_ancestor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOW_ANCESTOR", "true")
    with pytest.raises(SystemExit) as rejected:
        gate.main(["--source-sha", SHA, "--allow-ancestor"])
    assert rejected.value.code == 2
    seen_kwargs: list[dict[str, Any]] = []
    real_prove = ios_proof.prove_ios_candidate

    def spy_prove(api: Any, **kwargs: Any) -> ios_proof.IosCandidateProof:
        seen_kwargs.append(kwargs)
        return real_prove(api, **kwargs)

    monkeypatch.setattr(ios_proof, "prove_ios_candidate", spy_prove)

    # Exact-SHA candidate succeeds and explicitly passes allow_ancestor=False.
    api_exact = _post_cutover_api()
    proof = gate.prove(api_exact, SHA)
    assert proof.source_sha == SHA
    assert seen_kwargs[-1]["allow_ancestor"] is False

    # Ancestor-only candidate (green ios-gate run on OTHER_SHA, none on SHA) is refused with allow_ancestor=False.
    ancestor_run = _ios_run(display_title=ios_proof.expected_rc_run_name(OTHER_SHA))
    ancestor_run["updated_at"] = "2026-12-15T12:00:00Z"
    api_ancestor_only = _post_cutover_api(ios_run=ancestor_run, proof_overrides={"source_sha": OTHER_SHA})
    with pytest.raises(gate.TestFlightSourceError, match="No passing trusted iOS RC candidate proof"):
        gate.prove(api_ancestor_only, SHA)
    assert seen_kwargs[-1]["allow_ancestor"] is False
