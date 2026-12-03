"""Positive and negative controls for the shared iOS RC candidate proof verifier."""

from __future__ import annotations

import io
import json
from typing import Any
import urllib.request
import zipfile

import pytest

from scripts import ci_release_backstop as backstop
from scripts import ios_candidate_proof as ios_proof
from scripts import testflight_source_gate as tf_gate

REPO = "avibe-bot/avibe"
SOURCE_SHA = "1" * 40
WORKFLOW_SHA = "2" * 40  # Distinct from SOURCE_SHA (workflow_dispatch head_sha != source_sha).
OTHER_SHA = "3" * 40
PLAN_SHA = "a" * 64
PRODUCTS_SHA = "b" * 64


def _zip_proof(payload: dict[str, Any], *, filename: str = ios_proof.RC_PROOF_FILENAME) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, json.dumps(payload, sort_keys=True))
    return buf.getvalue()


def _proof_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": 1,
        "repository": REPO,
        "workflow_path": ios_proof.IOS_GATE_WORKFLOW_PATH,
        "workflow_ref": ios_proof.MASTER_REF,
        "workflow_sha": WORKFLOW_SHA,
        "event": "workflow_dispatch",
        "run_id": "500",
        "run_attempt": "1",
        "mode": "rc",
        "source_sha": SOURCE_SHA,
        "verdict_job": ios_proof.RC_VERDICT_JOB,
        "plan_sha": PLAN_SHA,
        "products_sha": PRODUCTS_SHA,
        "products_id": "777",
        "shard_count": 4,
        "shards": [0, 1, 2, 3],
        "rc_candidate_count": 284,
        "assigned_count": 284,
        "passed_count": 284,
        "retired": [],
    }
    base.update(overrides)
    return base


def _rc_jobs(*, overrides: dict[str, tuple[str, str]] | None = None, extra: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    overrides = overrides or {}
    names = ["prepare", "gate-build", "gate-shard (0)", "gate-shard (1)", "gate-shard (2)", "gate-shard (3)", "ios-gate-verdict"]
    rows = []
    for idx, name in enumerate(names, start=1):
        status, conclusion = overrides.get(name, ("completed", "success"))
        rows.append({"id": 1000 + idx, "name": name, "status": status, "conclusion": conclusion})
    if extra:
        rows.extend(extra)
    return rows


def _rc_run(
    run_id: int = 500,
    *,
    attempt: int = 1,
    event: str = "workflow_dispatch",
    head_sha: str = WORKFLOW_SHA,
    branch: str = "master",
    path: str = ios_proof.IOS_GATE_WORKFLOW_PATH,
    status: str = "completed",
    conclusion: str = "success",
) -> dict[str, Any]:
    return {
        "id": run_id,
        "run_attempt": attempt,
        "event": event,
        "head_sha": head_sha,
        "head_branch": branch,
        "path": path,
        "status": status,
        "conclusion": conclusion,
    }


class FakeCandidateApi:
    """Fake GitHub API serving lint master-full-backstop + ios-gate runs/jobs/artifacts."""

    def __init__(
        self,
        *,
        ios_runs: list[dict[str, Any]] | None = None,
        ios_artifacts: dict[int, list[dict[str, Any]]] | None = None,
        ios_jobs: dict[tuple[int, int], list[dict[str, Any]]] | None = None,
        artifact_bytes: dict[int, bytes] | None = None,
        has_ios_gate: bool = True,
        master_lint_green: bool = True,
        tag_sha: str = SOURCE_SHA,
    ) -> None:
        self.repository = REPO
        self.ios_runs = list(ios_runs or [])
        self.ios_artifacts = ios_artifacts or {}
        self.ios_jobs = ios_jobs or {}
        self.artifact_bytes = artifact_bytes or {}
        self.has_ios_gate = has_ios_gate
        self.master_lint_green = master_lint_green
        self.tag_sha = tag_sha

    def get_optional(self, path: str, *, query: dict[str, Any] | None = None) -> Any | None:
        if path == f"contents/{ios_proof.IOS_GATE_WORKFLOW_PATH}":
            return {"type": "file"} if self.has_ios_gate else None
        return self.get(path, query=query)

    def get_bytes(self, path: str, *, query: dict[str, Any] | None = None) -> bytes:
        assert path.startswith("actions/artifacts/") and path.endswith("/zip")
        art_id = int(path.split("/")[2])
        return self.artifact_bytes[art_id]

    def get(self, path: str, *, query: dict[str, Any] | None = None) -> Any:
        if path.startswith("git/ref/tags/"):
            return {"object": {"type": "commit", "sha": self.tag_sha}}
        if path == f"compare/{SOURCE_SHA}...master":
            return {"status": "ahead", "merge_base_commit": {"sha": SOURCE_SHA}}
        if path == "actions/workflows/lint.yml/runs":
            if not self.master_lint_green:
                return {"total_count": 0, "workflow_runs": []}
            if query and query.get("event") == "push":
                return {
                    "total_count": 1,
                    "workflow_runs": [{
                        "id": 900,
                        "run_attempt": 1,
                        "event": "push",
                        "head_branch": "master",
                        "head_sha": SOURCE_SHA,
                        "path": ".github/workflows/lint.yml",
                        "status": "completed",
                        "conclusion": "success",
                    }],
                }
            return {"total_count": 0, "workflow_runs": []}
        if path == "actions/runs/900/jobs" or path == "actions/runs/900/attempts/1/jobs":
            return {
                "total_count": 1,
                "jobs": [{"id": 901, "name": "master-full-backstop", "status": "completed", "conclusion": "success"}],
            }
        if path == "actions/workflows/ios-gate.yml/runs":
            event = (query or {}).get("event")
            matched = [r for r in self.ios_runs if event is None or r.get("event") == event]
            return {"total_count": len(matched), "workflow_runs": matched}
        if path.startswith("actions/runs/") and path.endswith("/artifacts"):
            run_id = int(path.split("/")[2])
            rows = self.ios_artifacts.get(run_id, [])
            return {"total_count": len(rows), "artifacts": rows}
        if path.startswith("actions/runs/") and "/attempts/" in path and path.endswith("/jobs"):
            parts = path.split("/")
            run_id, attempt = int(parts[2]), int(parts[4])
            rows = self.ios_jobs.get((run_id, attempt), [])
            return {"total_count": len(rows), "jobs": rows}
        raise AssertionError(f"Unexpected API call: {path} query={query}")


def _valid_api(*, event: str = "workflow_dispatch", run_attempt: int = 1) -> FakeCandidateApi:
    return FakeCandidateApi(
        ios_runs=[_rc_run(500, attempt=run_attempt, event=event)],
        ios_artifacts={500: [{"id": 700, "name": f"ios-gate-rc-proof-{run_attempt}", "expired": False}]},
        ios_jobs={(500, run_attempt): _rc_jobs()},
        artifact_bytes={700: _zip_proof(_proof_payload(event=event, run_attempt=str(run_attempt)))},
    )


def test_shared_proof_accepts_trusted_rc_with_distinct_workflow_head_sha() -> None:
    api = _valid_api(event="workflow_dispatch")
    # workflow_dispatch head_sha (WORKFLOW_SHA) differs from candidate SOURCE_SHA, yet both bind strictly.
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)
    assert proof.run_id == 500
    assert proof.run_attempt == 1
    assert proof.workflow_sha == WORKFLOW_SHA
    assert proof.source_sha == SOURCE_SHA
    assert proof.mode == "rc"
    assert proof.verdict_job == "ios-gate-verdict"
    assert proof.verdict_job_id == 1007

    # Both release backstop and TestFlight accept this exact candidate.
    rel = backstop.prove_backstop_sha(api, source_sha=SOURCE_SHA)
    assert rel.run_id == 900 and rel.ios_gate == proof
    tf = tf_gate.prove_source(api, source_sha=SOURCE_SHA)
    assert tf.run_id == 900 and tf.ios_gate_run_id == 500 and tf.ios_job_id == 1007 and tf.ios_job_name == "ios-gate-verdict"


@pytest.mark.parametrize("bad_event", ["workflow_call", "schedule", "pull_request", "push"])
def test_non_dispatch_events_are_never_rc_proof(bad_event: str) -> None:
    api = _valid_api(event=bad_event)
    with pytest.raises(ios_proof.IosCandidateProofError, match="No passing trusted iOS RC candidate proof"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)


def test_green_master_backstop_without_ios_rc_proof_is_rejected_by_both_consumers() -> None:
    api = FakeCandidateApi(ios_runs=[], master_lint_green=True, has_ios_gate=True)
    with pytest.raises(backstop.ReleaseBackstopError, match="No passing trusted iOS RC candidate proof"):
        backstop.prove_backstop_sha(api, source_sha=SOURCE_SHA)
    with pytest.raises(tf_gate.TestFlightSourceError, match="No passing trusted iOS RC candidate proof"):
        tf_gate.prove_source(api, source_sha=SOURCE_SHA)


def test_optional_pr_same_sha_is_never_rc_proof() -> None:
    # Case 1: optional-pr run uploads ios-gate-optional-pr-proof-1 (not rc-proof).
    api1 = FakeCandidateApi(
        ios_runs=[_rc_run(500, attempt=1)],
        ios_artifacts={500: [{"id": 700, "name": "ios-gate-optional-pr-proof-1", "expired": False}]},
        ios_jobs={(500, 1): _rc_jobs()},
        artifact_bytes={700: _zip_proof(_proof_payload(mode="optional-pr"))},
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match="No passing trusted iOS RC candidate proof"):
        ios_proof.prove_ios_candidate(api1, repository=REPO, source_sha=SOURCE_SHA)

    # Case 2: even if artifact name were forged, mode=optional-pr inside JSON is refused.
    api2 = FakeCandidateApi(
        ios_runs=[_rc_run(500, attempt=1)],
        ios_artifacts={500: [{"id": 700, "name": "ios-gate-rc-proof-1", "expired": False}]},
        ios_jobs={(500, 1): _rc_jobs()},
        artifact_bytes={700: _zip_proof(_proof_payload(mode="optional-pr"))},
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match="cannot certify an RC candidate"):
        ios_proof.prove_ios_candidate(api2, repository=REPO, source_sha=SOURCE_SHA)


def test_nightly_is_never_rc_proof() -> None:
    # Nightly mode payload, schedule event, or nightly guard/watcher jobs present are all rejected.
    api_mode = FakeCandidateApi(
        ios_runs=[_rc_run(500)],
        ios_artifacts={500: [{"id": 700, "name": "ios-gate-rc-proof-1", "expired": False}]},
        ios_jobs={(500, 1): _rc_jobs()},
        artifact_bytes={700: _zip_proof(_proof_payload(mode="nightly"))},
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match="cannot certify an RC candidate"):
        ios_proof.prove_ios_candidate(api_mode, repository=REPO, source_sha=SOURCE_SHA)

    api_nightly_job = FakeCandidateApi(
        ios_runs=[_rc_run(500)],
        ios_artifacts={500: [{"id": 700, "name": "ios-gate-rc-proof-1", "expired": False}]},
        ios_jobs={(500, 1): _rc_jobs(extra=[{"id": 9999, "name": "guard-shards", "status": "completed", "conclusion": "success"}])},
        artifact_bytes={700: _zip_proof(_proof_payload())},
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match="nightly is not RC proof"):
        ios_proof.prove_ios_candidate(api_nightly_job, repository=REPO, source_sha=SOURCE_SHA)


@pytest.mark.parametrize(
    "case,mutate,match",
    [
        ("wrong-source-sha", lambda api: api.artifact_bytes.__setitem__(700, _zip_proof(_proof_payload(source_sha=OTHER_SHA))), "No passing trusted iOS RC"),
        ("wrong-workflow-sha", lambda api: api.artifact_bytes.__setitem__(700, _zip_proof(_proof_payload(workflow_sha=OTHER_SHA))), "workflow_sha"),
        ("wrong-run-id", lambda api: api.artifact_bytes.__setitem__(700, _zip_proof(_proof_payload(run_id="999"))), "run_id/run_attempt mismatch"),
        ("wrong-attempt", lambda api: api.artifact_bytes.__setitem__(700, _zip_proof(_proof_payload(run_attempt="2"))), "run_id/run_attempt mismatch"),
        ("cross-attempt-artifact", lambda api: api.ios_artifacts.__setitem__(500, [{"id": 700, "name": "ios-gate-rc-proof-1", "expired": False}]) or api.ios_runs[0].__setitem__("run_attempt", 2), "No passing trusted iOS RC"),
        ("red-shard", lambda api: api.ios_jobs.__setitem__((500, 1), _rc_jobs(overrides={"gate-shard (2)": ("completed", "failure")})), "concluded 'failure'"),
        ("skipped-shard", lambda api: api.ios_jobs.__setitem__((500, 1), _rc_jobs(overrides={"gate-shard (1)": ("completed", "skipped")})), "expected completed/success"),
        ("missing-shard", lambda api: api.ios_jobs.__setitem__((500, 1), [j for j in _rc_jobs() if j["name"] != "gate-shard (3)"]), "missing/duplicate required RC jobs"),
        ("unexecuted-verdict", lambda api: api.ios_jobs.__setitem__((500, 1), [j for j in _rc_jobs() if j["name"] != "ios-gate-verdict"]), "missing/duplicate required RC jobs"),
        ("untrusted-branch", lambda api: api.ios_runs[0].__setitem__("head_branch", "pr-branch"), "No passing trusted iOS RC"),
        ("untrusted-workflow-path", lambda api: api.ios_runs[0].__setitem__("path", ".github/workflows/model-hub-ui-regression.yml"), "No passing trusted iOS RC"),
        ("too-few-rc-methods", lambda api: api.artifact_bytes.__setitem__(700, _zip_proof(_proof_payload(rc_candidate_count=100, assigned_count=100, passed_count=100))), "method counts invalid"),
    ],
)
def test_negative_controls_fail_closed(case: str, mutate: Any, match: str) -> None:
    api = _valid_api()
    mutate(api)
    with pytest.raises(ios_proof.IosCandidateProofError, match=match):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)


def test_manual_unverified_override_never_substitutes_for_ios_rc_proof() -> None:
    non_ios_override = backstop.UnverifiedJob(
        job="web-fetch-macos", reason="no mac runner", go="Product go 2026-12-03"
    )
    # Without iOS RC proof, even a non-iOS manual override is refused.
    api_no_ios = FakeCandidateApi(ios_runs=[], master_lint_green=False, has_ios_gate=True)
    with pytest.raises(backstop.ReleaseBackstopError, match="No passing trusted iOS RC candidate proof"):
        backstop.prove_release(api_no_ios, tag="gh-v3.2.11rc5", unverified=non_ios_override)

    # Naming an iOS gate job in the manual override is explicitly rejected even with iOS RC proof.
    ios_override = backstop.UnverifiedJob(
        job="ios-gate-verdict", reason="no runner", go="Product go 2026-12-03"
    )
    api_with_ios = _valid_api()
    with pytest.raises(backstop.ReleaseBackstopError, match="cannot substitute for the trusted iOS RC"):
        backstop.prove_release(api_with_ios, tag="gh-v3.2.11rc5", unverified=ios_override)

    # Non-iOS override WITH a valid iOS RC proof still works for an unstarted non-iOS backstop job.
    api_with_ios.master_lint_green = False
    proof = backstop.prove_release(api_with_ios, tag="gh-v3.2.11rc5", unverified=non_ios_override)
    assert isinstance(proof, backstop.UnverifiedProof)
    assert proof.ios_gate is not None and proof.ios_gate.run_id == 500


def test_cross_host_redirect_strips_github_authorization_header() -> None:
    handler = backstop._StripAuthOnCrossHostRedirect()
    req = urllib.request.Request(
        "https://api.github.com/repos/avibe-bot/avibe/actions/artifacts/700/zip",
        headers={"Authorization": "Bearer secret-token", "X-GitHub-Api-Version": "2022-11-28"},
    )
    redirected = handler.redirect_request(
        req, None, 302, "Found", {}, "https://pipelinesghubeus.blob.core.windows.net/blob?sig=xyz"
    )
    assert redirected is not None
    assert "Authorization" not in redirected.headers
    assert "Authorization" not in redirected.unredirected_hdrs
    assert "X-GitHub-Api-Version" not in redirected.headers
