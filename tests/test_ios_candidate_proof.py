"""Positive and negative controls for the shared iOS RC candidate proof verifier and its consumers."""

from __future__ import annotations

import ast
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import posixpath
import re
import subprocess
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import pytest

from scripts import ci_manifest_guard
from scripts import ci_release_backstop as backstop
from scripts import direct_transport_release as dt_release
from scripts import ios_candidate_proof as ios_proof
from scripts import testflight_source_gate as tf_gate

ROOT = Path(__file__).resolve().parents[1]
RC_TSV_TEXT = (ROOT / "ios/ci/rc-candidate-set.tsv").read_text(encoding="utf-8")
RC_COUNT, RC_DIGEST = ios_proof.compute_rc_set_digest(RC_TSV_TEXT)

REPO = "avibe-bot/avibe"
SOURCE_SHA = "a1" * 20
WORKFLOW_SHA = "b2" * 20  # Distinct from SOURCE_SHA (workflow_dispatch head_sha != source_sha).
OTHER_SHA = "c3" * 20
PLAN_SHA = "a" * 64
PRODUCTS_SHA = "b" * 64

LEGACY_IOS_SHELL_YAML = (
    "name: ios-shell\n"
    "on:\n"
    "  workflow_call:\n"
    "jobs:\n"
    "  simulator:\n"
    "    runs-on: xcode-27\n"
)


def _gh_file(text: str) -> dict[str, Any]:
    return {
        "type": "file",
        "encoding": "base64",
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }


def _zip_proof(payload: dict[str, Any], *, filename: str = ios_proof.RC_PROOF_FILENAME) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, json.dumps(payload, sort_keys=True))
    return buf.getvalue()


def _swapped_rc_tsv() -> tuple[str, int, str]:
    """Swap 40 BOUNDARY_CONFIRMED and 40 RETAIN_NOT_AUTOMATIC rows: identical count 329, different digest."""
    lines = RC_TSV_TEXT.splitlines()
    out = [lines[0]]
    demoted = promoted = 0
    for line in lines[1:]:
        cols = line.split("\t")
        if cols[3] == "BOUNDARY_CONFIRMED" and demoted < 40:
            cols[3] = "RETAIN_NOT_AUTOMATIC"
            demoted += 1
        elif cols[3] == "RETAIN_NOT_AUTOMATIC" and promoted < 40:
            cols[3] = "BOUNDARY_CONFIRMED"
            promoted += 1
        out.append("\t".join(cols))
    assert demoted == 40 and promoted == 40
    text = "\n".join(out) + "\n"
    count, digest = ios_proof.compute_rc_set_digest(text)
    assert count == RC_COUNT and digest != RC_DIGEST
    return text, count, digest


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
        "rc_candidate_count": RC_COUNT,
        "assigned_count": RC_COUNT,
        "passed_count": RC_COUNT,
        "rc_set_sha256": RC_DIGEST,
        "retired": [],
    }
    base.update(overrides)
    return base


def _rc_jobs(
    *,
    overrides: dict[str, tuple[str, str]] | None = None,
    extra: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    overrides = overrides or {}
    names = [
        "prepare",
        "gate-build",
        "gate-shard (0)",
        "gate-shard (1)",
        "gate-shard (2)",
        "gate-shard (3)",
        "ios-gate-verdict",
    ]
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
    conclusion: str | None = "success",
    name: str = ios_proof.IOS_GATE_WORKFLOW_NAME,
    display_title: str | None = None,
) -> dict[str, Any]:
    return {
        "id": run_id,
        "name": name,
        "display_title": ios_proof.expected_rc_run_name(SOURCE_SHA) if display_title is None else display_title,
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
        has_legacy_ios_shell: bool = False,
        master_lint_green: bool = True,
        lint_jobs: list[dict[str, Any]] | None = None,
        tag_sha: str = SOURCE_SHA,
        source_compare: dict[str, Any] | None = None,
        workflow_compare: dict[str, Any] | None = None,
        rc_tsv_text: str = RC_TSV_TEXT,
        pulls: list[dict[str, Any]] | None = None,
        rules: list[dict[str, Any]] | None = None,
        check_runs: list[dict[str, Any]] | None = None,
    ) -> None:
        self.repository = REPO
        self.ios_runs = list(ios_runs or [])
        self.ios_artifacts = ios_artifacts or {}
        self.ios_jobs = ios_jobs or {}
        self.artifact_bytes = artifact_bytes or {}
        self.has_ios_gate = has_ios_gate
        self.has_legacy_ios_shell = has_legacy_ios_shell
        self.master_lint_green = master_lint_green
        self.lint_jobs = lint_jobs
        self.tag_sha = tag_sha
        self.source_compare = (
            {"status": "ahead", "merge_base_commit": {"sha": SOURCE_SHA}}
            if source_compare is None
            else source_compare
        )
        self.workflow_compare = (
            {"status": "ahead", "merge_base_commit": {"sha": WORKFLOW_SHA}}
            if workflow_compare is None
            else workflow_compare
        )
        self.rc_tsv_text = rc_tsv_text
        self.pulls = pulls
        self.rules = rules
        self.check_runs = check_runs

    def get_optional(self, path: str, *, query: dict[str, Any] | None = None) -> Any | None:
        if path == f"contents/{ios_proof.IOS_GATE_WORKFLOW_PATH}":
            return {"type": "file"} if self.has_ios_gate else None
        if path == f"contents/{ios_proof.IOS_SHELL_WORKFLOW_PATH}":
            return _gh_file(LEGACY_IOS_SHELL_YAML) if self.has_legacy_ios_shell else None
        return self.get(path, query=query)

    def get_bytes(self, path: str, *, query: dict[str, Any] | None = None) -> bytes:
        assert path.startswith("actions/artifacts/") and path.endswith("/zip")
        art_id = int(path.split("/")[2])
        return self.artifact_bytes[art_id]

    def get(self, path: str, *, query: dict[str, Any] | None = None) -> Any:
        if path.startswith("git/ref/tags/"):
            return {"object": {"type": "commit", "sha": self.tag_sha}}
        if path == f"compare/{SOURCE_SHA}...master":
            return self.source_compare
        if path == f"compare/{WORKFLOW_SHA}...master":
            return self.workflow_compare
        if path == f"contents/{ios_proof.RC_CANDIDATE_SET_PATH}":
            return _gh_file(self.rc_tsv_text)
        if path == f"commits/{SOURCE_SHA}/pulls" and self.pulls is not None:
            return self.pulls
        if path == "rules/branches/master" and self.rules is not None:
            return self.rules
        if path.startswith("commits/") and path.endswith("/check-runs") and self.check_runs is not None:
            return {"total_count": len(self.check_runs), "check_runs": self.check_runs}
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
            rows = (
                [{
                    "id": 901, "name": "master-full-backstop", "status": "completed", "conclusion": "success",
                    "run_id": 900, "run_attempt": 1, "head_sha": SOURCE_SHA,
                }]
                if self.lint_jobs is None
                else self.lint_jobs
            )
            return {"total_count": len(rows), "jobs": rows}
        if path == "actions/workflows/ios-gate.yml/runs":
            return _workflow_runs_page(self.ios_runs, query or {})
        if match := re.fullmatch(r"actions/runs/(\d+)", path):
            return next(dict(run) for run in self.ios_runs if run["id"] == int(match[1]))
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
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)
    assert proof.run_id == 500
    assert proof.run_attempt == 1
    assert proof.workflow_sha == WORKFLOW_SHA
    assert proof.source_sha == SOURCE_SHA
    assert proof.mode == "rc"
    assert proof.verdict_job == "ios-gate-verdict"
    assert proof.verdict_job_id == 1007
    assert proof.rc_set_sha256 == RC_DIGEST
    assert proof.prior_non_green_runs == ()
    assert f"rc_set_sha256={RC_DIGEST}" in proof.summary_fragment()

    rel = backstop.prove_backstop_sha(api, source_sha=SOURCE_SHA)
    assert rel.run_id == 900 and rel.ios_gate == proof
    tf = tf_gate.prove_source(api, source_sha=SOURCE_SHA)
    assert (
        tf.run_id == 900
        and tf.ios_gate_run_id == 500
        and tf.ios_job_id == 1007
        and tf.ios_job_name == "ios-gate-verdict"
        and tf.ios_rc_set_sha256 == RC_DIGEST
    )
    assert f"rc_set_sha256={RC_DIGEST}" in tf.line()


@pytest.mark.parametrize("bad_event", ["workflow_call", "schedule", "pull_request"])
def test_unauthorized_events_are_never_rc_proof(bad_event: str) -> None:
    api = _valid_api(event=bad_event)
    with pytest.raises(ios_proof.IosCandidateProofError, match="No passing trusted iOS RC candidate proof"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)


def test_green_master_backstop_without_ios_rc_proof_is_rejected_by_both_consumers() -> None:
    api = FakeCandidateApi(ios_runs=[], master_lint_green=True, has_ios_gate=True)
    with pytest.raises(backstop.ReleaseBackstopError, match="No passing trusted iOS RC candidate proof"):
        backstop.prove_backstop_sha(api, source_sha=SOURCE_SHA)
    with pytest.raises(tf_gate.TestFlightSourceError, match="No passing trusted iOS RC candidate proof"):
        tf_gate.prove_source(api, source_sha=SOURCE_SHA)


def test_optional_pr_workflow_run_with_forged_rc_artifact_is_rejected() -> None:
    """P1 static synthetic negative control: optional-pr run carrying forged RC-compliant fields is rejected."""
    # Even if an optional-pr workflow run were somehow listed and carried a forged ios-gate-rc-proof-1
    # artifact with mode='rc', valid rc_set_sha256, and matching job names, server-side workflow path refuses it.
    forged_optional_run = _rc_run(
        500,
        attempt=1,
        path=ios_proof.IOS_OPTIONAL_PR_WORKFLOW_PATH,
        name="ios-optional-pr",
        display_title=ios_proof.expected_rc_run_name(SOURCE_SHA),
    )
    api_forged_workflow = FakeCandidateApi(
        ios_runs=[forged_optional_run],
        ios_artifacts={500: [{"id": 700, "name": "ios-gate-rc-proof-1", "expired": False}]},
        ios_jobs={(500, 1): _rc_jobs()},
        artifact_bytes={700: _zip_proof(_proof_payload(mode="rc"))},
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match="No passing trusted iOS RC candidate proof"):
        ios_proof.prove_ios_candidate(api_forged_workflow, repository=REPO, source_sha=SOURCE_SHA)

    # Server-side display_title (GitHub's evaluated run-name) must exactly equal 'ios-gate rc <lowercase-sha>'.
    # Positive controls: works both when GitHub puts workflow name ('ios-gate') in `name` AND when GitHub
    # puts the expanded run-name in both `name` and `display_title` (observed on real run 47011376865).
    api_wf_name = _valid_api()
    api_wf_name.ios_runs[0]["name"] = "ios-gate"
    api_wf_name.ios_runs[0]["display_title"] = ios_proof.expected_rc_run_name(SOURCE_SHA)
    assert ios_proof.prove_ios_candidate(api_wf_name, repository=REPO, source_sha=SOURCE_SHA).run_id == 500

    api_expanded_both = _valid_api()
    api_expanded_both.ios_runs[0]["name"] = ios_proof.expected_rc_run_name(SOURCE_SHA)
    api_expanded_both.ios_runs[0]["display_title"] = ios_proof.expected_rc_run_name(SOURCE_SHA)
    assert ios_proof.prove_ios_candidate(api_expanded_both, repository=REPO, source_sha=SOURCE_SHA).run_id == 500

    # Negative controls: wrong display_title, uppercase SHA, extra text, reversed name/display_title, or missing display_title.
    for bad_title in (
        f"ios-optional-pr {SOURCE_SHA}",
        ios_proof.expected_rc_run_name(OTHER_SHA),
        f"ios-gate rc {SOURCE_SHA.upper()}",
        "ios-gate",
        f"ios-gate rc {SOURCE_SHA} extra",
        f" ios-gate rc {SOURCE_SHA}",
        "",
    ):
        api_bad_title = _valid_api()
        api_bad_title.ios_runs[0]["display_title"] = bad_title
        with pytest.raises(ios_proof.IosCandidateProofError, match="No passing trusted iOS RC candidate proof"):
            ios_proof.prove_ios_candidate(api_bad_title, repository=REPO, source_sha=SOURCE_SHA)

    # Reversed fields (`name` has expanded title, `display_title` only has 'ios-gate') -> rejected.
    api_swapped_fields = _valid_api()
    api_swapped_fields.ios_runs[0]["name"] = ios_proof.expected_rc_run_name(SOURCE_SHA)
    api_swapped_fields.ios_runs[0]["display_title"] = "ios-gate"
    with pytest.raises(ios_proof.IosCandidateProofError, match="No passing trusted iOS RC candidate proof"):
        ios_proof.prove_ios_candidate(api_swapped_fields, repository=REPO, source_sha=SOURCE_SHA)

    # Missing display_title must never fall back to `name` (even if `name` carries the expanded title).
    for name_val in ("ios-gate", ios_proof.expected_rc_run_name(SOURCE_SHA)):
        api_missing_title = _valid_api()
        api_missing_title.ios_runs[0]["name"] = name_val
        del api_missing_title.ios_runs[0]["display_title"]
        with pytest.raises(ios_proof.IosCandidateProofError, match="No passing trusted iOS RC candidate proof"):
            ios_proof.prove_ios_candidate(api_missing_title, repository=REPO, source_sha=SOURCE_SHA)

    # Artifact naming / payload mode mismatch on ios-gate.yml is also rejected.
    api_bad_mode = _valid_api()
    api_bad_mode.artifact_bytes[700] = _zip_proof(_proof_payload(mode="optional-pr"))
    with pytest.raises(ios_proof.IosCandidateProofError, match="cannot certify an RC candidate"):
        ios_proof.prove_ios_candidate(api_bad_mode, repository=REPO, source_sha=SOURCE_SHA)


def test_nightly_is_never_rc_proof() -> None:
    api_mode = _valid_api()
    api_mode.artifact_bytes[700] = _zip_proof(_proof_payload(mode="nightly"))
    with pytest.raises(ios_proof.IosCandidateProofError, match="cannot certify an RC candidate"):
        ios_proof.prove_ios_candidate(api_mode, repository=REPO, source_sha=SOURCE_SHA)

    api_nightly_job = _valid_api()
    api_nightly_job.ios_jobs[(500, 1)] = _rc_jobs(
        extra=[{"id": 9999, "name": "guard-shards", "status": "completed", "conclusion": "success"}]
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match="nightly is not RC proof"):
        ios_proof.prove_ios_candidate(api_nightly_job, repository=REPO, source_sha=SOURCE_SHA)


def test_rc_set_digest_rejects_equal_count_swap_and_missing_digest() -> None:
    """P2: equal-count RC set substitution (329 == 329, different digest) fails closed."""
    swapped_tsv, swapped_count, swapped_digest = _swapped_rc_tsv()
    assert swapped_count == RC_COUNT == 329 and swapped_digest != RC_DIGEST

    # Artifact certifies the original digest, but candidate source_sha manifest has the swapped 284 methods.
    api_swapped_manifest = _valid_api()
    api_swapped_manifest.rc_tsv_text = swapped_tsv
    with pytest.raises(ios_proof.IosCandidateProofError, match="rc_set_sha256 .* does not match"):
        ios_proof.prove_ios_candidate(api_swapped_manifest, repository=REPO, source_sha=SOURCE_SHA)

    # Artifact certifies the swapped digest against the real candidate manifest.
    api_swapped_proof = _valid_api()
    api_swapped_proof.artifact_bytes[700] = _zip_proof(_proof_payload(rc_set_sha256=swapped_digest))
    with pytest.raises(ios_proof.IosCandidateProofError, match="rc_set_sha256 .* does not match"):
        ios_proof.prove_ios_candidate(api_swapped_proof, repository=REPO, source_sha=SOURCE_SHA)

    # Missing/malformed rc_set_sha256 fails closed.
    api_no_digest = _valid_api()
    api_no_digest.artifact_bytes[700] = _zip_proof(_proof_payload(rc_set_sha256=""))
    with pytest.raises(ios_proof.IosCandidateProofError, match="invalid plan/products/rc_set digest"):
        ios_proof.prove_ios_candidate(api_no_digest, repository=REPO, source_sha=SOURCE_SHA)


def test_workflow_sha_and_source_sha_independently_require_master_ancestry() -> None:
    """P3: both workflow_sha and source_sha must prove protected master ancestry independently."""
    # workflow_sha off master (even when head_branch claims 'master' and source_sha is on master) -> rejected.
    api_bad_workflow = _valid_api()
    api_bad_workflow.workflow_compare = {"status": "diverged", "merge_base_commit": {"sha": OTHER_SHA}}
    with pytest.raises(ios_proof.IosCandidateProofError, match="workflow_sha.*not on master"):
        ios_proof.prove_ios_candidate(api_bad_workflow, repository=REPO, source_sha=SOURCE_SHA)

    # source_sha off master (even when workflow_sha is on master) -> rejected.
    api_bad_source = _valid_api()
    api_bad_source.source_compare = {"status": "behind", "merge_base_commit": {"sha": OTHER_SHA}}
    with pytest.raises(ios_proof.IosCandidateProofError, match="source_sha.*not on master"):
        ios_proof.prove_ios_candidate(api_bad_source, repository=REPO, source_sha=SOURCE_SHA)


def test_fail_closed_on_missing_workflows_missing_api_capability_and_unproven_legacy() -> None:
    """P2: deleted/renamed ios-gate.yml, missing get_optional, or missing legacy simulator job all fail closed."""
    # 1. Commit with neither ios-gate.yml nor legacy ios-shell.yml fails closed everywhere.
    api_neither = FakeCandidateApi(has_ios_gate=False, has_legacy_ios_shell=False, master_lint_green=True)
    with pytest.raises(backstop.ReleaseBackstopError, match="carries neither"):
        backstop.prove_backstop_sha(api_neither, source_sha=SOURCE_SHA)
    with pytest.raises(tf_gate.TestFlightSourceError, match="carries neither"):
        tf_gate.prove_source(api_neither, source_sha=SOURCE_SHA)
    override = backstop.UnverifiedJob(job="web-fetch-macos", reason="no mac runner", go="Product go")
    with pytest.raises(backstop.ReleaseBackstopError, match="carries neither"):
        backstop.prove_release(api_neither, tag="gh-v3.2.11rc5", unverified=override)

    # 2. API client lacking get_optional fails closed (never silently skips iOS).
    class MinimalApi:
        repository = REPO

    with pytest.raises(ios_proof.IosCandidateProofError, match="lacks contents inspection capability"):
        ios_proof.classify_commit_ios_gate(MinimalApi(), SOURCE_SHA)

    # 3. Legacy commit with green master-full-backstop but missing/failed/skipped ios-shell / simulator fails closed.
    backstop_job = {
        "id": 901, "name": "master-full-backstop", "status": "completed", "conclusion": "success",
        "run_id": 900, "run_attempt": 1, "head_sha": SOURCE_SHA,
    }
    for bad_jobs in (
        [backstop_job],
        [
            backstop_job,
            {"id": 902, "name": "ios-shell / simulator", "status": "completed", "conclusion": "skipped"},
        ],
        [
            backstop_job,
            {"id": 902, "name": "ios-shell / simulator", "status": "completed", "conclusion": "failure"},
        ],
    ):
        api_legacy_bad = FakeCandidateApi(
            has_ios_gate=False,
            has_legacy_ios_shell=True,
            master_lint_green=True,
            lint_jobs=bad_jobs,
        )
        with pytest.raises(backstop.ReleaseBackstopError, match="ios-shell / simulator"):
            backstop.prove_backstop_sha(api_legacy_bad, source_sha=SOURCE_SHA)


def test_earlier_non_green_rc_runs_are_surfaced_on_release_and_testflight_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """P3: earlier red/cancelled RC runs on the exact same SHA remain visible on record."""
    api = FakeCandidateApi(
        ios_runs=[
            _rc_run(501, attempt=1, status="completed", conclusion="success"),
            _rc_run(499, attempt=1, status="completed", conclusion="failure"),
            _rc_run(498, attempt=2, status="completed", conclusion="cancelled"),
            # Different SHA or missing display_title (even with expanded name) must not pollute this candidate's history.
            _rc_run(497, attempt=1, status="completed", conclusion="failure", display_title=ios_proof.expected_rc_run_name(OTHER_SHA)),
            {
                k: v
                for k, v in _rc_run(496, attempt=1, status="completed", conclusion="failure", name=ios_proof.expected_rc_run_name(SOURCE_SHA)).items()
                if k != "display_title"
            },
        ],
        ios_artifacts={501: [{"id": 701, "name": "ios-gate-rc-proof-1", "expired": False}]},
        ios_jobs={(501, 1): _rc_jobs()},
        artifact_bytes={701: _zip_proof(_proof_payload(run_id="501", run_attempt="1"))},
    )
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)
    assert proof.prior_non_green_runs == ("run 499 attempt 1 (failure)", "run 498 attempt 2 (cancelled)")
    assert "earlier non-green RC runs on record: run 499 attempt 1 (failure), run 498 attempt 2 (cancelled)" in proof.summary_fragment()

    # Release backstop CLI prints rc_set_sha256 and earlier non-green RC runs, and exports ios_rc_set_sha256.
    gh_out = tmp_path / "release-out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    monkeypatch.setattr(backstop, "GitHubApi", lambda *_args: api)
    assert backstop.main(["--repository", REPO, "--token", "t", "--source-sha", SOURCE_SHA]) == 0
    stdout = capsys.readouterr().out
    assert f"rc_set_sha256={RC_DIGEST}" in stdout
    assert "earlier non-green RC runs on record: run 499 attempt 1 (failure), run 498 attempt 2 (cancelled)" in stdout
    assert f"ios_rc_set_sha256={RC_DIGEST}\n" in gh_out.read_text(encoding="utf-8")

    # TestFlight source gate also surfaces rc_set_sha256 and earlier non-green RC runs.
    tf = tf_gate.prove_source(api, source_sha=SOURCE_SHA)
    assert tf.prior_non_green_runs == ("run 499 attempt 1 (failure)", "run 498 attempt 2 (cancelled)")
    assert f"rc_set_sha256={RC_DIGEST}" in tf.line()
    assert "earlier non-green RC runs on record: run 499 attempt 1 (failure), run 498 attempt 2 (cancelled)" in tf.line()


def test_rc_pull_request_gate_still_requires_ios_rc_proof_post_cutover() -> None:
    """P3: --rc-pull-request-gate (manual diagnostic path) cannot bypass ios-gate RC proof post-cutover."""
    head_sha = "4" * 40
    pulls = [{
        "number": 99,
        "merged_at": "2026-12-03T10:00:00Z",
        "merge_commit_sha": SOURCE_SHA,
        "base": {"ref": "master"},
        "head": {"sha": head_sha},
    }]
    rules = [
        {"type": "required_linear_history"},
        {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "fast-gate", "integration_id": 15368}]}},
    ]
    checks = [{
        "id": 1,
        "name": "fast-gate",
        "status": "completed",
        "conclusion": "success",
        "app": {"id": 15368},
        "completed_at": "2026-12-03T09:59:00Z",
    }]

    # Without iOS RC proof -> refused even with green PR checks.
    api_no_ios = FakeCandidateApi(
        ios_runs=[], master_lint_green=False, has_ios_gate=True,
        pulls=pulls, rules=rules, check_runs=checks,
    )
    with pytest.raises(backstop.ReleaseBackstopError, match="No passing trusted iOS RC candidate proof"):
        backstop.prove_release(api_no_ios, tag="gh-v3.2.11rc5", rc_pull_request_gate=True)

    # With valid iOS RC proof -> accepted and carries ios_gate proof.
    api_with_ios = _valid_api()
    api_with_ios.master_lint_green = False
    api_with_ios.pulls = pulls
    api_with_ios.rules = rules
    api_with_ios.check_runs = checks
    pr_proof = backstop.prove_release(api_with_ios, tag="gh-v3.2.11rc5", rc_pull_request_gate=True)
    assert isinstance(pr_proof, backstop.PullRequestProof)
    assert pr_proof.ios_gate is not None and pr_proof.ios_gate.run_id == 500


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
    api_no_ios = FakeCandidateApi(ios_runs=[], master_lint_green=False, has_ios_gate=True)
    with pytest.raises(backstop.ReleaseBackstopError, match="No passing trusted iOS RC candidate proof"):
        backstop.prove_release(api_no_ios, tag="gh-v3.2.11rc5", unverified=non_ios_override)

    ios_override = backstop.UnverifiedJob(
        job="ios-gate-verdict", reason="no runner", go="Product go 2026-12-03"
    )
    api_with_ios = _valid_api()
    with pytest.raises(backstop.ReleaseBackstopError, match="cannot substitute for the trusted iOS RC"):
        backstop.prove_release(api_with_ios, tag="gh-v3.2.11rc5", unverified=ios_override)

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


def test_end_to_end_consumers_verify_real_github_api_http_redirect_and_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3: exercise real GitHubApi + HTTP redirect + zip parsing across all three consumers without mocking backstop."""
    blob_url = "https://pipelinesghubeus.blob.core.windows.net/blob-700?sig=signed"
    zip_bytes = _zip_proof(_proof_payload())
    redirect_handler = backstop._StripAuthOnCrossHostRedirect()
    seen_blob_headers: list[dict[str, str]] = []
    include_ios_run = True

    def fake_opener(request: urllib.request.Request, timeout: int = 30) -> io.BytesIO:
        url = request.full_url
        if url == blob_url:
            headers = {k.lower(): v for k, v in request.header_items()}
            seen_blob_headers.append(headers)
            assert "authorization" not in headers
            assert "x-github-api-version" not in headers
            return io.BytesIO(zip_bytes)
        parsed = urllib.parse.urlparse(url)
        prefix = f"/repos/{REPO}/"
        assert parsed.path.startswith(prefix), url
        rel = parsed.path[len(prefix):]
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        if rel == "actions/artifacts/700/zip":
            redirected = redirect_handler.redirect_request(request, None, 302, "Found", {}, blob_url)
            assert redirected is not None
            return fake_opener(redirected, timeout=timeout)

        def json_resp(obj: Any) -> io.BytesIO:
            return io.BytesIO(json.dumps(obj).encode("utf-8"))

        if rel == f"contents/{ios_proof.IOS_GATE_WORKFLOW_PATH}":
            return json_resp({"type": "file"})
        if rel == f"contents/{ios_proof.RC_CANDIDATE_SET_PATH}":
            return json_resp(_gh_file(RC_TSV_TEXT))
        if rel == f"compare/{SOURCE_SHA}...master":
            return json_resp({"status": "ahead", "merge_base_commit": {"sha": SOURCE_SHA}})
        if rel == f"compare/{WORKFLOW_SHA}...master":
            return json_resp({"status": "ahead", "merge_base_commit": {"sha": WORKFLOW_SHA}})
        if rel == "actions/workflows/lint.yml/runs":
            if query.get("event") == "push":
                return json_resp({
                    "total_count": 1,
                    "workflow_runs": [{
                        "id": 900, "run_attempt": 1, "event": "push", "head_branch": "master",
                        "head_sha": SOURCE_SHA, "path": ".github/workflows/lint.yml",
                        "status": "completed", "conclusion": "success",
                    }],
                })
            return json_resp({"total_count": 0, "workflow_runs": []})
        if rel in ("actions/runs/900/jobs", "actions/runs/900/attempts/1/jobs"):
            return json_resp({
                "total_count": 1,
                "jobs": [{
                    "id": 901, "name": "master-full-backstop", "status": "completed", "conclusion": "success",
                    "run_id": 900, "run_attempt": 1, "head_sha": SOURCE_SHA,
                }],
            })
        if rel == "actions/workflows/ios-gate.yml/runs":
            runs = [_rc_run(500)] if include_ios_run else []
            return json_resp(_workflow_runs_page(runs, query))
        if rel == "actions/runs/500/artifacts":
            return json_resp({"total_count": 1, "artifacts": [{"id": 700, "name": "ios-gate-rc-proof-1", "expired": False}]})
        if rel == "actions/runs/500/attempts/1/jobs":
            return json_resp({"total_count": 7, "jobs": _rc_jobs()})
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    real_github_api = backstop.GitHubApi
    gh = real_github_api(REPO, "secret-token", opener=fake_opener)

    # 1. Release backstop consumer (API + CLI) via real GitHubApi.
    rel_proof = backstop.prove_backstop_sha(gh, source_sha=SOURCE_SHA)
    assert rel_proof.ios_gate is not None
    assert rel_proof.ios_gate.run_id == 500
    assert rel_proof.ios_gate.rc_set_sha256 == RC_DIGEST
    assert seen_blob_headers, "cross-host artifact redirect was not exercised"
    rel_out = tmp_path / "rel-out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(rel_out))
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: real_github_api(repo, token, opener=fake_opener))
    assert backstop.main(["--repository", REPO, "--token", "secret-token", "--source-sha", SOURCE_SHA]) == 0
    assert f"ios_rc_set_sha256={RC_DIGEST}\n" in rel_out.read_text(encoding="utf-8")

    # 2. TestFlight source gate consumer (API + CLI) via real GitHubApi.
    tf_proof = tf_gate.prove_source(gh, source_sha=SOURCE_SHA)
    assert tf_proof.ios_gate_run_id == 500
    assert tf_proof.ios_rc_set_sha256 == RC_DIGEST
    tf_out = tmp_path / "tf-out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(tf_out))
    assert tf_gate.main(["--repository", REPO, "--token", "secret-token", "--source-sha", SOURCE_SHA]) == 0
    assert f"ios_rc_set_sha256={RC_DIGEST}\n" in tf_out.read_text(encoding="utf-8")

    # 3. Direct-transport release consumer (uses real backstop.prove_backstop_sha without mocking backstop!).
    reached_qualified_run: list[str] = []

    def stop_after_backstop(source: str, run_id: int, attempt: int):
        reached_qualified_run.append(source)
        raise RuntimeError("reached-after-real-ios-rc-proof")

    monkeypatch.setattr(dt_release.subprocess, "check_output", lambda *args, **kwargs: SOURCE_SHA + "\n")
    monkeypatch.setattr(dt_release, "qualified_run", stop_after_backstop)
    monkeypatch.setenv("GH_TOKEN", "secret-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/master")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_SHA", SOURCE_SHA)
    import tomllib

    crate_version = tomllib.loads((ROOT / "direct-transport/Cargo.toml").read_text())["package"]["version"]
    dt_tag = f"direct-transport-v{crate_version}-1"
    with pytest.raises(RuntimeError, match="reached-after-real-ios-rc-proof"):
        dt_release.prepare(dt_tag, SOURCE_SHA, 12345, 1, tmp_path / "dt-out")
    assert reached_qualified_run == [SOURCE_SHA]

    # Negative check on direct-transport consumer: removing ios-gate run makes prepare() fail closed BEFORE qualified_run.
    reached_qualified_run.clear()
    include_ios_run = False
    with pytest.raises(backstop.ReleaseBackstopError, match="No passing trusted iOS RC candidate proof"):
        dt_release.prepare(dt_tag, SOURCE_SHA, 12345, 1, tmp_path / "dt-out-fail")
    assert reached_qualified_run == []


def _stall_retry_artifacts_and_payload(
    *,
    method: str = "AvibeTests/DirectPathAppTests/testAnAutomaticLoadThatMeetsAHeldGateIsMadeOnceWhenTheGateOpens",
    run_id: int = 500,
    run_attempt: int = 1,
    source_sha: str = SOURCE_SHA,
    workflow_sha: str = WORKFLOW_SHA,
    retry_outcome: str = "Passed",
    retry_exit: int = 0,
    flagged: bool = False,
) -> tuple[dict[str, Any], bytes, list[dict[str, Any]]]:
    import hashlib as _hashlib

    target, cls, meth = method.split("/")
    retry_report = {
        "testNodes": [
            {
                "nodeType": "Unit test bundle",
                "name": target,
                "children": [
                    {"nodeType": "Test Case", "nodeIdentifier": f"{cls}/{meth}()", "result": retry_outcome}
                ],
            }
        ]
    }
    retry_report_bytes = (json.dumps(retry_report, sort_keys=True) + "\n").encode("utf-8")
    retry_log_bytes = f"Test Case '-[{target}.{cls} {meth}]' passed (1.500 seconds).\n".encode("utf-8")
    retry_report_sha = _hashlib.sha256(retry_report_bytes).hexdigest()
    retry_log_sha = _hashlib.sha256(retry_log_bytes).hexdigest()
    retry_plan_sha = "e" * 64

    retry_receipt = {
        "shard_index": 1,
        "identity": {
            "repository": REPO,
            "workflow_path": ios_proof.IOS_GATE_WORKFLOW_PATH,
            "workflow_ref": ios_proof.MASTER_REF,
            "workflow_sha": workflow_sha,
            "source_sha": source_sha,
            "run": str(run_id),
            "attempt": str(run_attempt),
            "event": "workflow_dispatch",
            "mode": "rc",
        },
        "toolchain": {"arch": "arm64", "developer": "/xcode", "xcode": "Xcode 27.2", "sdk": "27.2", "sdk_build": "27B"},
        "plan": PLAN_SHA,
        "retry_plan_sha": retry_plan_sha,
        "products": PRODUCTS_SHA,
        "products_id": "777",
        "target": target,
        "method": method,
        "exit": retry_exit,
        "report": retry_report_sha,
        "log": retry_log_sha,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("retry-receipt.json", json.dumps(retry_receipt, sort_keys=True) + "\n")
        zf.writestr("retry.json", retry_report_bytes)
        zf.writestr("retry.log", retry_log_bytes)
    retry_zip = buf.getvalue()

    raw_line = (
        "2026-12-03 04:35:17.571116+0000 Avibe[32324:89349] [Process] "
        "WebContent process (0x115110c40) took 38.135499 seconds to launch"
    )
    first_failure_msg = "failed - The condition did not become true within 30.0 seconds."
    payload = _proof_payload(run_id=str(run_id), run_attempt=str(run_attempt), source_sha=source_sha, workflow_sha=workflow_sha)
    payload["skipped_count"] = 0
    payload["passed_on_stall_retry"] = True
    payload["stall_retry"] = {
        "status": "passed_on_stall_retry",
        "method": method,
        "display_name": f"{cls}.{meth}",
        "shard_index": 1,
        "target": target,
        "first_round": {
            "exit": 65,
            "outcome": "Failed",
            "skipped_count": 0,
            "report_sha256": "1" * 64,
            "log_sha256": "2" * 64,
            "timing_sha256": "3" * 64,
            "timing_evidence": {
                "clock": "utc_wall_clock",
                "test_start": "2026-12-03T04:34:39.448+0000",
                "test_start_source": "xcresult:ActivityLogUnitTestSection.startTime",
                "first_failure_time": "2026-12-03T04:35:09.764+0000",
                "first_failure_source": "xcresult:ActionTestSummary.failureSummaries[0].timestamp",
                "first_failure_message": first_failure_msg,
                "host_process": "Avibe[32324]",
            },
            "first_error": f"/Users/runner/work/avibe/avibe/ios/{target}/{cls}.swift:4418: error: -[{target}.{cls} {meth}] : {first_failure_msg}",
            "stalls": ["WebContent process took 38.1 s to launch"],
            "evidence_lines": [raw_line],
            "launch_durations_s": [
                {
                    "process": "WebContent",
                    "seconds": 38.135499,
                    "timing": "after_error",
                    "host": "Avibe[32324]",
                    "launch_start": "2026-12-03T04:34:39.435617+0000",
                    "launch_end": "2026-12-03T04:35:17.571116+0000",
                    "line": raw_line,
                    "delay_after_failure_s": 7.807116,
                }
            ],
        },
        "retry": {
            "method": method,
            "exit": 0,
            "outcome": "Passed",
            "skipped_count": 0,
            "report_sha256": retry_report_sha,
            "log_sha256": retry_log_sha,
            "retry_plan_sha256": retry_plan_sha,
        },
    }
    payload["stall_ledger_entry"] = {
        "distinct_candidate_sha": source_sha,
        "retried_method": method,
        "recurrence_status": "consecutive_recurrence_flagged" if flagged else "no_consecutive_recurrence",
        "flagged": flagged,
        "flagged_method": method if flagged else None,
        "escalate_to": "ses3eqbd6mtfe" if flagged else None,
        "previous_candidate_sha": "f" * 40,
        "previous_retried_method": method if flagged else None,
        "unknown_reason": None,
    }
    jobs = _rc_jobs(
        extra=[
            {
                "id": 910,
                "name": ios_proof.RC_ADJUDICATE_JOB,
                "status": "completed",
                "conclusion": "success",
                "run_id": run_id,
                "run_attempt": run_attempt,
                "head_sha": workflow_sha,
            },
            {
                "id": 911,
                "name": ios_proof.RC_RETRY_JOB,
                "status": "completed",
                "conclusion": "success",
                "run_id": run_id,
                "run_attempt": run_attempt,
                "head_sha": workflow_sha,
            },
        ]
    )
    return payload, retry_zip, jobs


def test_consumer_verifies_stall_retry_evidence_and_names_it_only_on_rc_and_testflight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Consumer verifies first-round red + raw retry evidence; RC/TestFlight are loud, stable omits it."""
    payload, retry_zip, jobs = _stall_retry_artifacts_and_payload(flagged=True)
    api = FakeCandidateApi(
        ios_runs=[_rc_run()],
        ios_artifacts={
            500: [
                {"id": 700, "name": "ios-gate-rc-proof-1", "expired": False},
                {"id": 701, "name": "ios-gate-stall-retry-plan-1", "expired": False},
                {"id": 702, "name": "ios-gate-stall-retry-evidence-1", "expired": False},
            ]
        },
        ios_jobs={(500, 1): jobs},
        artifact_bytes={700: _zip_proof(payload), 702: retry_zip},
    )

    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)
    assert proof.stall_retry is not None
    assert proof.stall_retry.first_round_exit == 65
    assert proof.stall_retry.first_round_outcome == "Failed"
    assert proof.stall_retry.retry_exit == 0
    assert proof.stall_retry.retry_outcome == "Passed"
    assert proof.stall_retry.flagged is True

    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api)

    # 1. RC tag release line: LOUD 'passed on a stall-retry' + method + duration + raw log line + recurrence flag.
    rc_summary = tmp_path / "rc-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(rc_summary))
    assert backstop.main(["--repository", REPO, "--token", "tok", "--tag", "gh-v3.2.12rc1"]) == 0
    rc_out = capsys.readouterr().out
    assert "passed on a stall-retry" in rc_out
    assert "testAnAutomaticLoadThatMeetsAHeldGateIsMadeOnceWhenTheGateOpens" in rc_out
    assert "WebContent 38.1s (after_error, +7.8s)" in rc_out
    assert "took 38.135499 seconds to launch" in rc_out
    assert "FLAGGED 2 consecutive RC candidates" in rc_out
    assert "ses3eqbd6mtfe" in rc_out
    assert "passed on a stall-retry" in rc_summary.read_text(encoding="utf-8")

    # 2. Stable tag release line: verifies exact passed RC commit, does NOT emit 'passed on a stall-retry'.
    stable_summary = tmp_path / "stable-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(stable_summary))
    assert backstop.main(["--repository", REPO, "--token", "tok", "--tag", "v3.2.12"]) == 0
    stable_out = capsys.readouterr().out
    assert "passed on a stall-retry" not in stable_out
    assert f"rc_set_sha256={RC_DIGEST}" in stable_out
    assert not stable_summary.exists()

    # 3. TestFlight RC line: LOUD 'passed on a stall-retry' + method + raw log line.
    assert tf_gate.main(["--repository", REPO, "--token", "tok", "--source-sha", SOURCE_SHA]) == 0
    tf_out = capsys.readouterr().out
    assert "passed on a stall-retry" in tf_out
    assert "testAnAutomaticLoadThatMeetsAHeldGateIsMadeOnceWhenTheGateOpens" in tf_out
    assert "took 38.135499 seconds to launch" in tf_out

    # 4. P3: when current candidate's own union has an unreadable earlier proof and no proven overlap,
    #    both RC tag and TestFlight lines explicitly surface unknown_current_history_incomplete (stable still omits).
    payload_unk, retry_zip_unk, jobs_unk = _stall_retry_artifacts_and_payload(flagged=False)
    payload_unk["stall_ledger_entry"]["recurrence_status"] = "unknown_current_history_incomplete"
    payload_unk["stall_ledger_entry"]["unknown_reason"] = "expired ios-gate-rc-proof-1 on run 702 attempt 1"
    api_unk = FakeCandidateApi(
        ios_runs=[_rc_run()],
        ios_artifacts={
            500: [
                {"id": 700, "name": "ios-gate-rc-proof-1", "expired": False},
                {"id": 701, "name": "ios-gate-stall-retry-plan-1", "expired": False},
                {"id": 702, "name": "ios-gate-stall-retry-evidence-1", "expired": False},
            ]
        },
        ios_jobs={(500, 1): jobs_unk},
        artifact_bytes={700: _zip_proof(payload_unk), 702: retry_zip_unk},
    )
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api_unk)
    assert backstop.main(["--repository", REPO, "--token", "tok", "--tag", "gh-v3.2.12rc2"]) == 0
    rc_unk_out = capsys.readouterr().out
    assert "ledger recurrence unknown_current_history_incomplete" in rc_unk_out
    assert "expired ios-gate-rc-proof-1 on run 702 attempt 1" in rc_unk_out
    assert tf_gate.main(["--repository", REPO, "--token", "tok", "--source-sha", SOURCE_SHA]) == 0
    tf_unk_out = capsys.readouterr().out
    assert "ledger recurrence unknown_current_history_incomplete" in tf_unk_out
    assert backstop.main(["--repository", REPO, "--token", "tok", "--tag", "v3.2.12"]) == 0
    stable_unk_out = capsys.readouterr().out
    assert "unknown_current_history_incomplete" not in stable_unk_out
    assert "passed on a stall-retry" not in stable_unk_out


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("boolean-only-no-evidence", "passed_on_stall_retry without first-round and retry evidence"),
        ("assertion-first-error", "first_round receipt is invalid"),
        ("missing-timing-evidence", "first_round receipt is invalid"),
        ("empty-launch-durations", "first_round receipt is invalid"),
        ("networking-launch-disallowed", "launch_durations_s entry is invalid"),
        ("spliced-header-spoofed-launch-end", "does not match a complete OSLog launch record"),
        ("spoofed-oslog-test-start-source", "lacks valid same-clock xcresult start/failure event timing"),
        ("launch-started-after-failure", "fails the exact 4-condition stall timing conjunction"),
        ("launch-ended-before-test-start", "fails the exact 4-condition stall timing conjunction"),
        ("launch-over-60s-after-failure", "fails the exact 4-condition stall timing conjunction"),
        ("launch-host-mismatch", "host does not match xcresult test host process"),
        ("retry-skipped-in-zip", "contains non-passing node"),
        ("retry-job-missing", "requires unique completed/success 'gate-stall-retry'"),
        ("retry-evidence-artifact-missing", "requires exact-attempt ios-gate-stall-retry-plan-1 and ios-gate-stall-retry-evidence-1"),
        ("hidden-retry-job-ran-with-clean-proof", "without declaring stall_retry evidence"),
        ("hidden-retry-artifact-with-clean-proof", "without declaring stall_retry in candidate-proof.json"),
        ("skipped-count-nonzero", "method counts invalid"),
    ],
)
def test_consumer_rejects_forged_boolean_and_tampered_stall_retry_evidence(case: str, expected: str) -> None:
    payload, retry_zip, jobs = _stall_retry_artifacts_and_payload()
    artifacts = [
        {"id": 700, "name": "ios-gate-rc-proof-1", "expired": False},
        {"id": 701, "name": "ios-gate-stall-retry-plan-1", "expired": False},
        {"id": 702, "name": "ios-gate-stall-retry-evidence-1", "expired": False},
    ]
    zips = {700: _zip_proof(payload), 702: retry_zip}

    if case == "boolean-only-no-evidence":
        payload["stall_retry"] = None
        zips[700] = _zip_proof(payload)
    elif case == "assertion-first-error":
        payload["stall_retry"]["first_round"]["first_error"] = "T.swift:1: error: -[AvibeTests.DirectPathAppTests testX] : XCTAssertTrue failed"
        zips[700] = _zip_proof(payload)
    elif case == "missing-timing-evidence":
        payload["stall_retry"]["first_round"].pop("timing_evidence")
        zips[700] = _zip_proof(payload)
    elif case == "empty-launch-durations":
        payload["stall_retry"]["first_round"]["launch_durations_s"] = []
        zips[700] = _zip_proof(payload)
    elif case == "networking-launch-disallowed":
        net_line = (
            "2026-12-03 04:35:17.571116+0000 Avibe[32324:89349] [Process] "
            "Networking process (0x115110c40) took 38.135499 seconds to launch"
        )
        payload["stall_retry"]["first_round"]["evidence_lines"] = [net_line]
        payload["stall_retry"]["first_round"]["launch_durations_s"][0].update({
            "process": "Networking",
            "line": net_line,
        })
        zips[700] = _zip_proof(payload)
    elif case == "spliced-header-spoofed-launch-end":
        spliced = (
            "2026-12-03 04:35:17.571116+0000 Avibe[32324:11111] [Proc"
            "2026-12-03 04:36:19.764000+0000 Avibe[32324:89349] [Process] "
            "WebContent process (0x115110c40) took 75.000000 seconds to launch"
        )
        payload["stall_retry"]["first_round"]["evidence_lines"] = [spliced]
        payload["stall_retry"]["first_round"]["launch_durations_s"][0].update({
            "seconds": 75.0,
            "line": spliced,
            "launch_start": "2026-12-03T04:34:02.571116+0000",
            "launch_end": "2026-12-03T04:35:17.571116+0000",
            "delay_after_failure_s": 7.807116,
        })
        zips[700] = _zip_proof(payload)
    elif case == "spoofed-oslog-test-start-source":
        payload["stall_retry"]["first_round"]["timing_evidence"]["test_start_source"] = "oslog:first_line"
        zips[700] = _zip_proof(payload)
    elif case == "launch-started-after-failure":
        bad_line = (
            "2026-12-03 04:35:35.000000+0000 Avibe[32324:89349] [Process] "
            "WebContent process (0x115110c40) took 25.000000 seconds to launch"
        )
        payload["stall_retry"]["first_round"]["evidence_lines"] = [bad_line]
        payload["stall_retry"]["first_round"]["launch_durations_s"][0].update({
            "seconds": 25.0,
            "line": bad_line,
            "launch_start": "2026-12-03T04:35:10.000000+0000",
            "launch_end": "2026-12-03T04:35:35.000000+0000",
            "delay_after_failure_s": 25.236,
        })
        zips[700] = _zip_proof(payload)
    elif case == "launch-ended-before-test-start":
        bad_line = (
            "2026-12-03 04:34:39.448000+0000 Avibe[32324:89349] [Process] "
            "WebContent process (0x115110c40) took 25.000000 seconds to launch"
        )
        payload["stall_retry"]["first_round"]["evidence_lines"] = [bad_line]
        payload["stall_retry"]["first_round"]["launch_durations_s"][0].update({
            "seconds": 25.0,
            "timing": "before_error",
            "line": bad_line,
            "launch_start": "2026-12-03T04:34:14.448000+0000",
            "launch_end": "2026-12-03T04:34:39.448000+0000",
            "delay_after_failure_s": None,
        })
        zips[700] = _zip_proof(payload)
    elif case == "launch-over-60s-after-failure":
        bad_line = (
            "2026-12-03 04:36:09.764001+0000 Avibe[32324:89349] [Process] "
            "WebContent process (0x115110c40) took 80.000000 seconds to launch"
        )
        payload["stall_retry"]["first_round"]["evidence_lines"] = [bad_line]
        payload["stall_retry"]["first_round"]["launch_durations_s"][0].update({
            "seconds": 80.0,
            "line": bad_line,
            "launch_start": "2026-12-03T04:34:49.764001+0000",
            "launch_end": "2026-12-03T04:36:09.764001+0000",
            "delay_after_failure_s": 60.000001,
        })
        zips[700] = _zip_proof(payload)
    elif case == "launch-host-mismatch":
        bad_line = (
            "2026-12-03 04:35:17.571116+0000 Avibe[99999:89349] [Process] "
            "WebContent process (0x115110c40) took 38.135499 seconds to launch"
        )
        payload["stall_retry"]["first_round"]["evidence_lines"] = [bad_line]
        payload["stall_retry"]["first_round"]["launch_durations_s"][0].update({
            "host": "Avibe[99999]",
            "line": bad_line,
        })
        zips[700] = _zip_proof(payload)
    elif case == "retry-skipped-in-zip":
        payload_bad, bad_zip, _ = _stall_retry_artifacts_and_payload(retry_outcome="Skipped")
        zips[700] = _zip_proof(payload_bad)
        zips[702] = bad_zip
    elif case == "retry-job-missing":
        jobs = [j for j in jobs if j["name"] != ios_proof.RC_RETRY_JOB]
    elif case == "retry-evidence-artifact-missing":
        artifacts = [a for a in artifacts if a["id"] != 702]
    elif case == "hidden-retry-job-ran-with-clean-proof":
        clean = _proof_payload()
        zips[700] = _zip_proof(clean)
        artifacts = [{"id": 700, "name": "ios-gate-rc-proof-1", "expired": False}]
    elif case == "hidden-retry-artifact-with-clean-proof":
        clean = _proof_payload()
        zips[700] = _zip_proof(clean)
        jobs = _rc_jobs()
    elif case == "skipped-count-nonzero":
        payload["skipped_count"] = 1
        zips[700] = _zip_proof(payload)

    api = FakeCandidateApi(
        ios_runs=[_rc_run()],
        ios_artifacts={500: artifacts},
        ios_jobs={(500, 1): jobs},
        artifact_bytes=zips,
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match=expected):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)


def _v2_mixed_attempt_fixture(
    *,
    run_id: int = 500,
    flagged: bool = True,
    mode: str = "rc",
    publishable: bool = True,
    with_shard0_retry: bool = True,
    with_prior_shard3_evidence: bool = True,
) -> tuple[dict, list[dict], dict[tuple[int, int], list[dict]], dict[int, bytes]]:
    """Build a complete schema-v2 mixed-attempt fixture: build_attempt=1, shards 0..2 at a1 (cloned), shard 3 at a2."""
    rc_entries, rc_digest = ios_proof.parse_rc_candidate_set(RC_TSV_TEXT)
    rc_sorted = sorted(rc_entries)
    shard_methods = [rc_sorted[i::4] for i in range(4)]
    retry_method = shard_methods[0][0]
    r_target, r_cls, r_meth = retry_method.split("/")
    prior_failed_method = shard_methods[3][0]
    p_target, p_cls, p_meth = prior_failed_method.split("/")

    def _job(
        jid: int,
        name: str,
        att: int,
        *,
        status: str = "completed",
        conclusion: str = "success",
        start: str = "2026-12-04T08:52:48Z",
        end: str = "2026-12-04T09:05:13Z",
        runner_id: int = 57,
        runner_name: str = "Mac-mini-4",
    ) -> dict:
        return {
            "id": jid,
            "name": name,
            "run_id": run_id,
            "run_attempt": att,
            "head_sha": WORKFLOW_SHA,
            "status": status,
            "conclusion": conclusion,
            "started_at": start,
            "completed_at": end,
            "runner_id": runner_id,
            "runner_name": runner_name,
        }

    jobs_a1 = [
        _job(1001, "gate-build", 1, start="2026-12-04T08:40:00Z", end="2026-12-04T08:52:00Z", runner_id=55, runner_name="Mac-mini-2"),
        _job(1010, "gate-shard (0)", 1, runner_id=57, runner_name="Mac-mini-4"),
        _job(1011, "gate-shard (1)", 1, runner_id=58, runner_name="Mac-mini-5"),
        _job(1012, "gate-shard (2)", 1, runner_id=59, runner_name="Mac-mini-6"),
        _job(1013, "gate-shard (3)", 1, conclusion="failure", end="2026-12-04T09:13:57Z", runner_id=56, runner_name="Mac-mini-3"),
        _job(1099, "ios-gate-verdict", 1, conclusion="failure", runner_id=10, runner_name="ubuntu-1"),
    ]
    jobs_a2 = [
        _job(2001, "gate-build", 2, start="2026-12-04T08:40:00Z", end="2026-12-04T08:52:00Z", runner_id=55, runner_name="Mac-mini-2"),
        _job(2010, "gate-shard (0)", 2, runner_id=57, runner_name="Mac-mini-4"),
        _job(2011, "gate-shard (1)", 2, runner_id=58, runner_name="Mac-mini-5"),
        _job(2012, "gate-shard (2)", 2, runner_id=59, runner_name="Mac-mini-6"),
        _job(2013, "gate-shard (3)", 2, start="2026-12-04T09:19:35Z", end="2026-12-04T09:24:00Z", runner_id=55, runner_name="Mac-mini-2"),
        _job(2099, "ios-gate-verdict", 2, start="2026-12-04T09:24:05Z", end="2026-12-04T09:25:00Z", runner_id=11, runner_name="ubuntu-2"),
    ]

    def _make_shard_zip(shard_idx: int, att: int, *, retry_first: bool = False) -> tuple[bytes, list[dict]]:
        methods = shard_methods[shard_idx]
        by_target: dict[str, list[str]] = {}
        for m in methods:
            by_target.setdefault(m.split("/", 1)[0], []).append(m)
        members: dict[str, bytes] = {}
        executions: dict[str, dict] = {}
        records: list[dict] = []
        for target, t_methods in by_target.items():
            btype = "UI test bundle" if target == "AvibeSheetFixtureTests" else "Unit test bundle"
            if retry_first and target == r_target:
                children = []
                log_lines = []
                for m in t_methods:
                    _, c, meth = m.split("/")
                    if m == retry_method:
                        children.append({"nodeType": "Test Case", "nodeIdentifier": f"{c}/{meth}()", "result": "Failed"})
                        log_lines.extend([
                            f"Test Case '-[{target}.{c} {meth}]' started.",
                            f"/tmp/{c}.swift:12: error: -[{target}.{c} {meth}] : XCTAssertTrue failed - transient timing",
                            f"Test Case '-[{target}.{c} {meth}]' failed (1.200 seconds).",
                        ])
                    else:
                        children.append({"nodeType": "Test Case", "nodeIdentifier": f"{c}/{meth}()", "result": "Passed"})
                        log_lines.extend([
                            f"Test Case '-[{target}.{c} {meth}]' started.",
                            f"Test Case '-[{target}.{c} {meth}]' passed (0.100 seconds).",
                        ])
                log_lines.extend([
                    "Test Suite 'Selected tests' failed at 2026-12-04 08:59:00.000.",
                    "** TEST EXECUTE FAILED **",
                ])
                fp_report_bytes = (json.dumps({"testNodes": [{"nodeType": btype, "name": target, "children": children}]}) + "\n").encode()
                fp_log_bytes = ("\n".join(log_lines) + "\n").encode()
                fp_timing_bytes = (json.dumps({
                    "schema_version": 1,
                    "clock": "utc_wall_clock",
                    "target": target,
                    "failed_cases": {
                        retry_method: {
                            "clock": "utc_wall_clock",
                            "test_start": "2026-12-04T08:55:00.000+0000",
                            "test_start_source": "xcresult:ActivityLogUnitTestSection.startTime",
                            "first_failure_time": "2026-12-04T08:55:01.200+0000",
                            "first_failure_source": "xcresult:ActionTestSummary.failureSummaries[0].timestamp",
                            "first_failure_message": "XCTAssertTrue failed - transient timing",
                        }
                    },
                }) + "\n").encode()
                r_report_bytes = (json.dumps({"testNodes": [{"nodeType": btype, "name": target, "children": [
                    {"nodeType": "Test Case", "nodeIdentifier": f"{r_cls}/{r_meth}()", "result": "Passed"},
                ]}]}) + "\n").encode()
                r_log_bytes = f"Test Case '-[{target}.{r_cls} {r_meth}]' passed (0.400 seconds).\n".encode()
                members[f"{target}.json"] = fp_report_bytes
                members[f"{target}.log"] = fp_log_bytes
                members[f"{target}-timing.json"] = fp_timing_bytes
                members[f"{target}-retry-0.json"] = r_report_bytes
                members[f"{target}-retry-0.log"] = r_log_bytes
                fp_sha = hashlib.sha256(fp_report_bytes).hexdigest()
                fp_log_sha = hashlib.sha256(fp_log_bytes).hexdigest()
                fp_timing_sha = hashlib.sha256(fp_timing_bytes).hexdigest()
                r_sha = hashlib.sha256(r_report_bytes).hexdigest()
                r_log_sha = hashlib.sha256(r_log_bytes).hexdigest()
                executions[target] = {
                    "exit": 65,
                    "report": fp_sha,
                    "log": fp_log_sha,
                    "timing": fp_timing_sha,
                    "retries": [{
                        "method": retry_method,
                        "exit": 0,
                        "report": r_sha,
                        "log": r_log_sha,
                        "report_file": f"{target}-retry-0.json",
                        "log_file": f"{target}-retry-0.log",
                    }],
                }
                records.append({
                    "kind": "in_shard_retry",
                    "shard_index": shard_idx,
                    "shard_attempt": str(att),
                    "target": target,
                    "method": retry_method,
                    "first_pass": {
                        "exit": 65,
                        "outcome": "Failed",
                        "skipped_count": 0,
                        "report_sha256": fp_sha,
                        "log_sha256": fp_log_sha,
                        "timing_sha256": fp_timing_sha,
                        "first_failure_reason": "XCTAssertTrue failed - transient timing",
                    },
                    "retry": {
                        "exit": 0,
                        "outcome": "Passed",
                        "skipped_count": 0,
                        "report_sha256": r_sha,
                        "log_sha256": r_log_sha,
                    },
                })
            else:
                children = [
                    {"nodeType": "Test Case", "nodeIdentifier": m.split("/", 1)[1] + "()", "result": "Passed"}
                    for m in t_methods
                ]
                rep_bytes = (json.dumps({"testNodes": [{"nodeType": btype, "name": target, "children": children}]}) + "\n").encode()
                members[f"{target}.json"] = rep_bytes
                executions[target] = {"exit": 0, "report": hashlib.sha256(rep_bytes).hexdigest()}
        receipt = {
            "index": shard_idx,
            "identity": {
                "repository": REPO,
                "workflow_path": ios_proof.IOS_GATE_WORKFLOW_PATH,
                "workflow_ref": ios_proof.MASTER_REF,
                "workflow_sha": WORKFLOW_SHA,
                "source_sha": SOURCE_SHA,
                "run": str(run_id),
                "attempt": str(att),
                "event": "workflow_dispatch",
                "mode": mode,
            },
            "toolchain": {"arch": "arm64", "developer": "/xcode", "xcode": "Xcode 27.2", "sdk": "27.2", "sdk_build": "27B"},
            "plan": PLAN_SHA,
            "products": PRODUCTS_SHA,
            "products_id": "777",
            "build_attempt": "1",
            "executions": executions,
        }
        members["receipt.json"] = (json.dumps(receipt, sort_keys=True) + "\n").encode()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, raw in members.items():
                zf.writestr(name, raw)
        return buf.getvalue(), records

    zips: dict[int, bytes] = {}
    retry_records: list[dict] = []
    for idx, (att, art_id) in ((0, (1, 910)), (1, (1, 911)), (2, (1, 912)), (3, (2, 923))):
        z_bytes, recs = _make_shard_zip(idx, att, retry_first=(idx == 0 and with_shard0_retry))
        zips[art_id] = z_bytes
        retry_records.extend(recs)

    prior_failed_list: list[dict] = []
    if with_prior_shard3_evidence:
        prior_buf = io.BytesIO()
        with zipfile.ZipFile(prior_buf, "w") as zf:
            zf.writestr(f"{p_target}.json", json.dumps({
                "testNodes": [{"nodeType": "UI test bundle" if p_target == "AvibeSheetFixtureTests" else "Unit test bundle",
                               "name": p_target,
                               "children": [{"nodeType": "Test Case", "nodeIdentifier": f"{p_cls}/{p_meth}()", "result": "Failed"}]}]
            }))
            zf.writestr(f"{p_target}-timing.json", json.dumps({
                "schema_version": 1,
                "clock": "utc_wall_clock",
                "target": p_target,
                "failed_cases": {
                    prior_failed_method: {
                        "clock": "utc_wall_clock",
                        "test_start": "2026-12-04T08:55:00.000+0000",
                        "test_start_source": "xcresult:ActivityLogUnitTestSection.startTime",
                        "first_failure_time": "2026-12-04T08:57:00.000+0000",
                        "first_failure_source": "xcresult:ActionTestSummary.failureSummaries[0].timestamp",
                        "first_failure_message": "attempt-1 shard-3 failure",
                    }
                },
            }))
        zips[913] = prior_buf.getvalue()
        prior_failed_list = [{"method": prior_failed_method, "first_failure_reason": "attempt-1 shard-3 failure"}]
        retry_records.append({
            "kind": "shard_rerun",
            "shard_index": 3,
            "shard_attempt": "2",
            "first_failed_attempt": 1,
            "recovered_attempt": 2,
            "target": p_target,
            "method": prior_failed_method,
            "first_failure_reason": "attempt-1 shard-3 failure",
        })

    retried_methods = sorted({r["method"] for r in retry_records})
    shard_provenance = [
        {
            "shard_index": idx,
            "producing_attempt": 1 if idx < 3 else 2,
            "producing_job_id": [1010, 1011, 1012, 2013][idx],
            "cloned_from_attempt": 1 if idx < 3 else None,
            "evidence_artifact_id": [910, 911, 912, 923][idx],
            "evidence_artifact_name": f"ios-gate-evidence-{1 if idx < 3 else 2}-{idx}",
            "methods": sorted(shard_methods[idx]),
            "outcomes": {m: "Passed" for m in sorted(shard_methods[idx])},
            "prior_attempts": (
                [{
                    "attempt": 1,
                    "job_id": 1013,
                    "status": "completed",
                    "conclusion": "failure",
                    "evidence_artifact_id": 913 if with_prior_shard3_evidence else None,
                    "evidence_available": with_prior_shard3_evidence,
                    "failed_methods": prior_failed_list,
                }]
                if idx == 3
                else []
            ),
        }
        for idx in range(4)
    ]

    payload = {
        "schema_version": 2,
        "publishable_rc_proof": publishable,
        "repository": REPO,
        "workflow_path": ios_proof.IOS_GATE_WORKFLOW_PATH,
        "workflow_ref": ios_proof.MASTER_REF,
        "workflow_sha": WORKFLOW_SHA,
        "event": "workflow_dispatch",
        "run_id": str(run_id),
        "run_attempt": "2",
        "build_attempt": "1",
        "build_job_id": 1001,
        "mode": mode,
        "source_sha": SOURCE_SHA,
        "verdict_job": ios_proof.RC_VERDICT_JOB,
        "plan_sha": PLAN_SHA,
        "products_sha": PRODUCTS_SHA,
        "products_id": "777",
        "shard_count": 4,
        "shards": [0, 1, 2, 3],
        "shard_provenance": shard_provenance,
        "mixed_attempt": True,
        "had_prior_attempt_failures": True,
        "rc_candidate_count": len(rc_sorted),
        "rc_set_sha256": rc_digest,
        "dormant_set_sha256": "e" * 64,
        "assigned_count": len(rc_sorted),
        "passed_count": len(rc_sorted),
        "skipped_count": 0,
        "retired": [],
        "passed_on_retry": bool(retry_records),
        "retried_methods": retried_methods,
        "retry_records": retry_records,
        "stall_ledger_entry": {
            "distinct_candidate_sha": SOURCE_SHA,
            "retried_method": retried_methods[0] if retried_methods else None,
            "retried_methods": retried_methods,
            "recurrence_status": "consecutive_recurrence_flagged" if flagged else "no_consecutive_recurrence",
            "flagged": flagged,
            "flagged_method": retried_methods[0] if (flagged and retried_methods) else None,
            "flagged_methods": retried_methods[:1] if flagged else [],
            "escalate_to": "ses3eqbd6mtfe" if flagged else None,
            "previous_candidate_sha": "f" * 40,
            "previous_retried_method": retried_methods[0] if (flagged and retried_methods) else None,
            "unknown_reason": None,
        },
    }
    artifacts = [
        {"id": 777, "name": "ios-gate-input-1", "expired": True},  # 3d binary cache expired; ID record still verifies!
        {"id": 700, "name": "ios-gate-rc-proof-2", "expired": False},
        {"id": 910, "name": "ios-gate-evidence-1-0", "expired": False},
        {"id": 911, "name": "ios-gate-evidence-1-1", "expired": False},
        {"id": 912, "name": "ios-gate-evidence-1-2", "expired": False},
        {"id": 923, "name": "ios-gate-evidence-2-3", "expired": False},
    ]
    if with_prior_shard3_evidence:
        artifacts.append({"id": 913, "name": "ios-gate-evidence-1-3", "expired": False})
    zips[700] = _zip_proof(payload)
    return payload, artifacts, {(run_id, 1): jobs_a1, (run_id, 2): jobs_a2}, zips


def test_consumer_verifies_v2_mixed_attempt_proof_end_to_end_across_backstop_and_testflight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Both ci_release_backstop and testflight_source_gate independently verify v2 multi-attempt jobs & all 4 shard zips."""
    payload, artifacts, jobs_map, zips = _v2_mixed_attempt_fixture(flagged=True)
    api = FakeCandidateApi(
        ios_runs=[_rc_run(500, attempt=2)],
        ios_artifacts={500: artifacts},
        ios_jobs=jobs_map,
        artifact_bytes=zips,
    )
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)
    assert proof.schema_version == 2
    assert proof.build_attempt == 1
    assert [sp.producing_attempt for sp in proof.shard_provenance] == [1, 1, 1, 2]
    assert len(proof.retry_records) == 2
    assert proof.recurrence_flagged is True

    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api)

    # RC tag: loud mixed-attempt + both retried methods + first-failure reasons + 2-consecutive-RC red flag.
    rc_summary = tmp_path / "rc-v2-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(rc_summary))
    assert backstop.main(["--repository", REPO, "--token", "tok", "--tag", "gh-v3.2.15rc1"]) == 0
    rc_out = capsys.readouterr().out
    assert "mixed-attempt shards (build=a1; s0=a1, s1=a1, s2=a1, s3=a2" in rc_out
    assert "2 methods passed on retry" in rc_out
    assert "XCTAssertTrue failed - transient timing" in rc_out
    assert "attempt-1 shard-3 failure" in rc_out
    assert "fix or explicitly bound with verification before 3rd candidate" in rc_out

    # Stable tag: quiet on retry AND mixed-attempt notices, still verifies v2 proof cleanly.
    stable_summary = tmp_path / "stable-v2-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(stable_summary))
    assert backstop.main(["--repository", REPO, "--token", "tok", "--tag", "v3.2.15"]) == 0
    stable_out = capsys.readouterr().out
    assert "methods passed on retry" not in stable_out
    assert "mixed-attempt shards" not in stable_out
    assert "XCTAssertTrue failed - transient timing" not in stable_out
    assert not stable_summary.exists()

    # P2-1: After 3 days, GitHub drops expired ios-gate-input-1 from the artifact list; v2 proof still verifies for 90 days!
    artifacts_after_72h = [a for a in artifacts if a["name"] != "ios-gate-input-1"]
    api_after_72h = FakeCandidateApi(
        ios_runs=[_rc_run(500, attempt=2)],
        ios_artifacts={500: artifacts_after_72h},
        ios_jobs=jobs_map,
        artifact_bytes=zips,
    )
    proof_72h = ios_proof.prove_ios_candidate(api_after_72h, repository=REPO, source_sha=SOURCE_SHA)
    assert proof_72h.schema_version == 2 and proof_72h.products_id == "777"

    # P1-1: Prior shard failure without attributable Failed method (e.g. timeout/runner loss) is NEVER reset to clean green
    # and ALWAYS fires the loud RC warning in ci_release_backstop and testflight_source_gate!
    u_payload, u_artifacts, u_jobs, u_zips = _v2_mixed_attempt_fixture(
        flagged=False, with_shard0_retry=False, with_prior_shard3_evidence=False,
    )
    u_payload["passed_on_retry"] = True
    u_payload["unattributed_prior_failures"] = [{
        "kind": "shard_rerun_unattributed",
        "shard_index": 3,
        "first_failed_attempt": 1,
        "recovered_attempt": 2,
        "job_id": 1013,
        "conclusion": "failure",
        "evidence_available": False,
        "reason": "shard 3 attempt 1 concluded failure without attributable Failed test-case evidence",
    }]
    u_payload["stall_ledger_entry"]["recurrence_status"] = "unknown_unattributed_shard_rerun"
    u_payload["stall_ledger_entry"]["unknown_reason"] = (
        "shard 3 attempt 1 concluded failure without attributable Failed test-case evidence"
    )
    u_zips[700] = _zip_proof(u_payload)
    api_u = FakeCandidateApi(
        ios_runs=[_rc_run(500, attempt=2)],
        ios_artifacts={500: u_artifacts},
        ios_jobs=u_jobs,
        artifact_bytes=u_zips,
    )
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api_u)
    assert backstop.main(["--repository", REPO, "--token", "tok", "--tag", "gh-v3.2.15rc2"]) == 0
    u_rc_out = capsys.readouterr().out
    assert "::warning title=iOS RC passed on retry::" in u_rc_out
    assert "unattributed prior shard failure rerun" in u_rc_out
    assert "unknown_unattributed_shard_rerun" in u_rc_out
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api)

    # Clean redispatch on the same SHA after an earlier red run: current run has empty retry_records and
    # empty unattributed_prior_failures, but stall_ledger_entry flags consecutive recurrence -> MUST warn on RC & TestFlight!
    clean_flagged_payload, cf_artifacts, cf_jobs, cf_zips = _v2_mixed_attempt_fixture(
        flagged=False, with_shard0_retry=False, with_prior_shard3_evidence=False,
    )
    # Make attempt 2 a clean single-attempt run (attempt 1) with stall_ledger_entry flagged from an earlier red run of same SHA.
    clean_flagged_payload["run_attempt"] = "1"
    clean_flagged_payload["mixed_attempt"] = False
    clean_flagged_payload["had_prior_attempt_failures"] = False
    clean_flagged_payload["passed_on_retry"] = False
    clean_flagged_payload["retried_methods"] = []
    clean_flagged_payload["retry_records"] = []
    clean_flagged_payload["unattributed_prior_failures"] = []
    for sp in clean_flagged_payload["shard_provenance"]:
        sp["producing_attempt"] = 1
        sp["cloned_from_attempt"] = None
        sp["prior_attempts"] = []
        if sp["shard_index"] == 3:
            sp["producing_job_id"] = 1013
            sp["evidence_artifact_id"] = 913
            sp["evidence_artifact_name"] = "ios-gate-evidence-1-3"
    clean_flagged_payload["stall_ledger_entry"] = {
        "distinct_candidate_sha": SOURCE_SHA,
        "retried_method": "AvibeTests/AppLockMachineTests/testReturnLocksExactlyAtTheThreshold",
        "retried_methods": ["AvibeTests/AppLockMachineTests/testReturnLocksExactlyAtTheThreshold"],
        "recurrence_status": "consecutive_recurrence_flagged",
        "flagged": True,
        "flagged_method": "AvibeTests/AppLockMachineTests/testReturnLocksExactlyAtTheThreshold",
        "flagged_methods": ["AvibeTests/AppLockMachineTests/testReturnLocksExactlyAtTheThreshold"],
        "escalate_to": "ses3eqbd6mtfe",
        "previous_candidate_sha": "f" * 40,
        "previous_retried_method": "AvibeTests/AppLockMachineTests/testReturnLocksExactlyAtTheThreshold",
        "unknown_reason": None,
    }
    cf_jobs_a1 = [dict(j, conclusion="success") for j in cf_jobs[(500, 1)]]
    # Re-create shard 3 zip with attempt=1 receipt.
    s3_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(cf_zips[923]), "r") as zin, zipfile.ZipFile(s3_buf, "w") as zout:
        for name in zin.namelist():
            raw = zin.read(name)
            if name == "receipt.json":
                rec = json.loads(raw.decode("utf-8"))
                rec["identity"]["attempt"] = "1"
                raw = (json.dumps(rec, sort_keys=True) + "\n").encode()
            zout.writestr(name, raw)
    cf_zips[913] = s3_buf.getvalue()
    cf_zips[700] = _zip_proof(clean_flagged_payload)
    cf_artifacts_a1 = [
        {"id": 777, "name": "ios-gate-input-1", "expired": False},
        {"id": 700, "name": "ios-gate-rc-proof-1", "expired": False},
        {"id": 910, "name": "ios-gate-evidence-1-0", "expired": False},
        {"id": 911, "name": "ios-gate-evidence-1-1", "expired": False},
        {"id": 912, "name": "ios-gate-evidence-1-2", "expired": False},
        {"id": 913, "name": "ios-gate-evidence-1-3", "expired": False},
    ]
    api_cf = FakeCandidateApi(
        ios_runs=[_rc_run(500, attempt=1)],
        ios_artifacts={500: cf_artifacts_a1},
        ios_jobs={(500, 1): cf_jobs_a1},
        artifact_bytes=cf_zips,
    )
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api_cf)
    assert backstop.main(["--repository", REPO, "--token", "tok", "--tag", "gh-v3.2.15rc3"]) == 0
    cf_rc_out = capsys.readouterr().out
    assert "::warning title=iOS RC passed on retry::" in cf_rc_out
    assert "FLAGGED 2 consecutive RC candidates" in cf_rc_out
    assert "testReturnLocksExactlyAtTheThreshold" in cf_rc_out
    assert tf_gate.main(["--repository", REPO, "--token", "tok", "--source-sha", SOURCE_SHA]) == 0
    cf_tf_out = capsys.readouterr().out
    assert "::warning title=iOS RC passed on retry::" in cf_tf_out
    assert "FLAGGED 2 consecutive RC candidates" in cf_tf_out
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api)

    # TestFlight: loud mixed-attempt + retry notice + first-failure reasons.
    assert tf_gate.main(["--repository", REPO, "--token", "tok", "--source-sha", SOURCE_SHA]) == 0
    tf_out = capsys.readouterr().out
    assert "mixed-attempt shards" in tf_out
    assert "XCTAssertTrue failed - transient timing" in tf_out
    assert "attempt-1 shard-3 failure" in tf_out


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("newer-shard-red", "concluded 'failure'"),
        ("newer-shard-cancelled", "concluded 'cancelled'"),
        ("newer-shard-queued", "is queued/None"),
        ("newer-shard-missing-evidence", "evidence artifact ios-gate-evidence-2-3 missing"),
        ("build-reran-after-shard", "resolved build_attempt=2 != expected 1"),
        ("wrong-products-id", "ios-gate-input-1 artifact identity does not match"),
        ("erased-in-shard-retry", "retry_records do not match raw shard evidence zips"),
        ("erased-prior-attempt-failure", "erased prior-attempt failed method"),
        ("corrupt-prior-evidence-zip", "Prior shard evidence artifact is not a valid zip archive"),
        ("omitted-unattributed-prior-failure", "unattributed_prior_failures"),
        ("drill-run-title", "No passing trusted iOS RC candidate proof"),
        ("drill-renamed-artifact", "Diagnostic/non-publishable iOS gate proof"),
        ("drill-artifact-alongside-rc", "carries non-publishable drill proof artifact"),
        ("v1-downgrade-on-cloned-attempt", "Schema v1 proof cannot span cloned cross-attempt job"),
    ],
)
def test_consumer_rejects_v2_invalid_attempts_tampered_zips_drills_and_v1_downgrade(
    case: str, expected: str,
) -> None:
    payload, artifacts, jobs_map, zips = _v2_mixed_attempt_fixture(flagged=False)
    runs = [_rc_run(500, attempt=2)]

    if case == "newer-shard-red":
        jobs_map[(500, 2)][4]["conclusion"] = "failure"
    elif case == "newer-shard-cancelled":
        jobs_map[(500, 2)][4]["conclusion"] = "cancelled"
    elif case == "newer-shard-queued":
        jobs_map[(500, 2)][4]["status"] = "queued"
        jobs_map[(500, 2)][4]["conclusion"] = None
    elif case == "newer-shard-missing-evidence":
        artifacts = [a for a in artifacts if a["name"] != "ios-gate-evidence-2-3"]
    elif case == "build-reran-after-shard":
        # gate-build actually re-executed on attempt 2 (different started_at), invalidating build_attempt=1!
        jobs_map[(500, 2)][0]["started_at"] = "2026-12-04T09:15:00Z"
        jobs_map[(500, 2)][0]["completed_at"] = "2026-12-04T09:19:00Z"
    elif case == "wrong-products-id":
        artifacts[0]["id"] = 888
    elif case == "erased-in-shard-retry":
        payload["retry_records"] = [r for r in payload["retry_records"] if r["kind"] != "in_shard_retry"]
        payload["retried_methods"] = sorted({r["method"] for r in payload["retry_records"]})
        zips[700] = _zip_proof(payload)
    elif case == "erased-prior-attempt-failure":
        payload["retry_records"] = [r for r in payload["retry_records"] if r["kind"] != "shard_rerun"]
        payload["retried_methods"] = sorted({r["method"] for r in payload["retry_records"]})
        zips[700] = _zip_proof(payload)
    elif case == "corrupt-prior-evidence-zip":
        zips[913] = b"not-a-valid-zip"
    elif case == "omitted-unattributed-prior-failure":
        payload, artifacts, jobs_map, zips = _v2_mixed_attempt_fixture(
            flagged=False, with_shard0_retry=False, with_prior_shard3_evidence=False,
        )
        payload["unattributed_prior_failures"] = []
        zips[700] = _zip_proof(payload)
    elif case == "drill-run-title":
        runs = [_rc_run(500, attempt=2, display_title=ios_proof.expected_drill_run_name(SOURCE_SHA))]
    elif case == "drill-renamed-artifact":
        payload["publishable_rc_proof"] = False
        payload["mode"] = "rc-drill"
        zips[700] = _zip_proof(payload)
    elif case == "drill-artifact-alongside-rc":
        artifacts.append({"id": 799, "name": "ios-gate-drill-proof-2", "expired": False})
    elif case == "v1-downgrade-on-cloned-attempt":
        v1 = _proof_payload(run_id="500", run_attempt="2")
        zips[700] = _zip_proof(v1)

    api = FakeCandidateApi(
        ios_runs=runs,
        ios_artifacts={500: artifacts},
        ios_jobs=jobs_map,
        artifact_bytes=zips,
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match=expected):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)


# ---------------------------------------------------------------------------
# Phase 2 Fail-Closed Ancestor Proof Tests (Scheme A1 Threat Matrix + AST Guard)
# ---------------------------------------------------------------------------

ANCESTOR_SHA = "11" * 20
ANCESTOR_OLDER_SHA = "22" * 20
MID_SHA = "33" * 20
AHEAD_SHA = "44" * 20
WF_BLOB_SHA = "55" * 20
WF_BLOB_OTHER_SHA = "66" * 20
DORMANT_BLOB_SHA = "77" * 20
DORMANT_BLOB_OTHER_SHA = "88" * 20
NOW_UTC = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
IOS_GATE_REAL_YAML = (ROOT / ios_proof.IOS_GATE_WORKFLOW_PATH).read_text(encoding="utf-8")
DORMANT_REAL_TSV = (ROOT / ios_proof.DORMANT_FEATURE_RC_PATH).read_text(encoding="utf-8")
PINNED_TOOLCHAIN = {
    "arch": "arm64",
    "developer": "/Applications/Xcode_27.2.app/Contents/Developer",
    "xcode": "Xcode 27.2\nBuild version 27B100",
    "sdk": "27.2",
    "sdk_build": "27B100",
}


def _gh_file_with_sha(text: str, *, blob_sha: str) -> dict[str, Any]:
    return {
        "type": "file",
        "encoding": "base64",
        "sha": blob_sha,
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }


def _v2_clean_ancestor_run(
    *,
    run_id: int = 800,
    proof_sha: str = ANCESTOR_SHA,
    workflow_sha: str = WORKFLOW_SHA,
    created_at: str = "2026-12-15T11:25:00Z",
    updated_at: str = "2026-12-15T12:00:00Z",
    verdict_completed_at: str | None = "2026-12-15T12:00:00Z",
    shard_toolchains: dict[int, dict[str, Any]] | None = None,
    rc_tsv_text: str = RC_TSV_TEXT,
    schema_version: int = 2,
    display_title: str | None = None,
    path: str = ios_proof.IOS_GATE_WORKFLOW_PATH,
    event: str = "workflow_dispatch",
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[tuple[int, int], list[dict[str, Any]]], dict[int, bytes]]:
    rc_entries, rc_digest = ios_proof.parse_rc_candidate_set(rc_tsv_text)
    rc_sorted = sorted(rc_entries)
    shard_methods = [rc_sorted[i::4] for i in range(4)]

    run = _rc_run(
        run_id,
        attempt=1,
        event=event,
        head_sha=workflow_sha,
        path=path,
        display_title=ios_proof.expected_rc_run_name(proof_sha) if display_title is None else display_title,
    )
    run["created_at"] = created_at
    run["updated_at"] = updated_at

    jobs_a1: list[dict[str, Any]] = [
        {
            "id": run_id * 10 + 1, "name": "gate-build", "status": "completed", "conclusion": "success",
            "run_id": run_id, "run_attempt": 1, "head_sha": workflow_sha,
            "started_at": "2026-12-15T11:30:00Z", "completed_at": "2026-12-15T11:38:00Z",
            "runner_id": 10, "runner_name": "mac-build",
        },
        *[
            {
                "id": run_id * 10 + 2 + i, "name": f"gate-shard ({i})", "status": "completed", "conclusion": "success",
                "run_id": run_id, "run_attempt": 1, "head_sha": workflow_sha,
                "started_at": "2026-12-15T11:39:00Z", "completed_at": "2026-12-15T11:58:00Z",
                "runner_id": 20 + i, "runner_name": f"mac-s{i}",
            }
            for i in range(4)
        ],
        {
            "id": run_id * 10 + 9, "name": ios_proof.RC_VERDICT_JOB, "status": "completed", "conclusion": "success",
            "run_id": run_id, "run_attempt": 1, "head_sha": workflow_sha,
            "started_at": "2026-12-15T11:59:00Z",
            **({"completed_at": verdict_completed_at} if verdict_completed_at is not None else {}),
            "runner_id": 99, "runner_name": "linux-verdict",
        },
    ]

    zips: dict[int, bytes] = {}
    artifacts: list[dict[str, Any]] = [
        {"id": run_id * 100 + 1, "name": "ios-gate-input-1", "expired": False},
        {"id": run_id * 100 + 2, "name": "ios-gate-rc-proof-1", "expired": False},
    ]
    shard_provenance = []
    for idx in range(4):
        by_target: dict[str, list[str]] = {}
        for m in shard_methods[idx]:
            by_target.setdefault(m.split("/", 1)[0], []).append(m)
        members: dict[str, bytes] = {}
        executions: dict[str, dict[str, Any]] = {}
        for target, t_methods in by_target.items():
            btype = "UI test bundle" if target == "AvibeSheetFixtureTests" else "Unit test bundle"
            children = [
                {"nodeType": "Test Case", "nodeIdentifier": m.split("/", 1)[1] + "()", "result": "Passed"}
                for m in t_methods
            ]
            rep_bytes = (json.dumps({"testNodes": [{"nodeType": btype, "name": target, "children": children}]}) + "\n").encode()
            members[f"{target}.json"] = rep_bytes
            executions[target] = {"exit": 0, "report": hashlib.sha256(rep_bytes).hexdigest()}
        tc = dict(PINNED_TOOLCHAIN) if shard_toolchains is None else shard_toolchains.get(idx, dict(PINNED_TOOLCHAIN))
        receipt = {
            "index": idx,
            "identity": {
                "repository": REPO,
                "workflow_path": ios_proof.IOS_GATE_WORKFLOW_PATH,
                "workflow_ref": ios_proof.MASTER_REF,
                "workflow_sha": workflow_sha,
                "source_sha": proof_sha,
                "run": str(run_id),
                "attempt": "1",
                "event": event,
                "mode": "rc",
            },
            "toolchain": tc,
            "plan": PLAN_SHA,
            "products": PRODUCTS_SHA,
            "products_id": str(run_id * 100 + 1),
            "build_attempt": "1",
            "executions": executions,
        }
        members["receipt.json"] = (json.dumps(receipt, sort_keys=True) + "\n").encode()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, raw in members.items():
                zf.writestr(name, raw)
        ev_art_id = run_id * 100 + 10 + idx
        zips[ev_art_id] = buf.getvalue()
        artifacts.append({"id": ev_art_id, "name": f"ios-gate-evidence-1-{idx}", "expired": False})
        shard_provenance.append({
            "shard_index": idx,
            "producing_attempt": 1,
            "producing_job_id": run_id * 10 + 2 + idx,
            "cloned_from_attempt": None,
            "evidence_artifact_id": ev_art_id,
            "evidence_artifact_name": f"ios-gate-evidence-1-{idx}",
            "methods": sorted(shard_methods[idx]),
            "outcomes": {m: "Passed" for m in sorted(shard_methods[idx])},
            "prior_attempts": [],
        })

    if schema_version == 1:
        payload = _proof_payload(
            schema_version=1,
            event=event,
            run_id=str(run_id),
            run_attempt="1",
            workflow_sha=workflow_sha,
            source_sha=proof_sha,
            products_id=str(run_id * 100 + 1),
            rc_candidate_count=len(rc_sorted),
            assigned_count=len(rc_sorted),
            passed_count=len(rc_sorted),
            rc_set_sha256=rc_digest,
        )
    else:
        payload = {
            "schema_version": 2,
            "publishable_rc_proof": True,
            "repository": REPO,
            "workflow_path": ios_proof.IOS_GATE_WORKFLOW_PATH,
            "workflow_ref": ios_proof.MASTER_REF,
            "workflow_sha": workflow_sha,
            "event": event,
            "run_id": str(run_id),
            "run_attempt": "1",
            "build_attempt": "1",
            "build_job_id": run_id * 10 + 1,
            "mode": "rc",
            "source_sha": proof_sha,
            "verdict_job": ios_proof.RC_VERDICT_JOB,
            "plan_sha": PLAN_SHA,
            "products_sha": PRODUCTS_SHA,
            "products_id": str(run_id * 100 + 1),
            "shard_count": 4,
            "shards": [0, 1, 2, 3],
            "shard_provenance": shard_provenance,
            "mixed_attempt": False,
            "had_prior_attempt_failures": False,
            "rc_candidate_count": len(rc_sorted),
            "rc_set_sha256": rc_digest,
            "dormant_set_sha256": "e" * 64,
            "assigned_count": len(rc_sorted),
            "passed_count": len(rc_sorted),
            "skipped_count": 0,
            "retired": [],
            "passed_on_retry": False,
            "retried_methods": [],
            "retry_records": [],
            "unattributed_prior_failures": [],
        }
    zips[run_id * 100 + 2] = _zip_proof(payload)
    return run, artifacts, {(run_id, 1): jobs_a1}, zips


# Documented GitHub REST API 2022-11-28 `status` query enum for List workflow runs for a workflow
# (notably does NOT include `startup_failure`).
GITHUB_WORKFLOW_RUN_STATUS_ENUM = frozenset({
    "completed",
    "action_required",
    "cancelled",
    "failure",
    "neutral",
    "skipped",
    "stale",
    "success",
    "timed_out",
    "in_progress",
    "queued",
    "requested",
    "waiting",
    "pending",
})


def _workflow_runs_page(runs: list[dict[str, Any]], query: dict[str, Any]) -> dict[str, Any]:
    """Model Actions search on workflow head (not the candidate in display_title)."""
    status = query.get("status")
    assert status is None or status in GITHUB_WORKFLOW_RUN_STATUS_ENUM
    created = query.get("created")
    cutoff = None
    if created is not None:
        assert created.startswith(">=")
        cutoff = datetime.fromisoformat(created[2:]).replace(tzinfo=timezone.utc)
    matched = []
    for run in runs:
        if any(key in query and query[key] != run.get(field) for key, field in (
            ("head_sha", "head_sha"), ("event", "event"), ("branch", "head_branch"),
        )):
            continue
        if status is not None and status not in (run.get("status"), run.get("conclusion")):
            continue
        if cutoff and (not run.get("created_at") or datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")) < cutoff):
            continue
        matched.append(run)
    size = int(query.get("per_page", 50))
    start = (int(query.get("page", 1)) - 1) * size
    visible = matched[:1000]
    return {"total_count": len(matched), "workflow_runs": visible[start:start + size]}


class AncestorFakeApi(FakeCandidateApi):
    """Fake GitHub API supporting strict GitHub REST status enum, created filter, paginated compare, and ref-scoped blobs."""

    def __init__(
        self,
        *,
        compare_pages: dict[tuple[str, str], dict[int, dict[str, Any]]] | None = None,
        master_shas: set[str] | None = None,
        workflow_files: dict[str, dict[str, Any]] | None = None,
        dormant_files: dict[str, dict[str, Any]] | None = None,
        rc_tsv_by_ref: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.compare_pages = compare_pages or {}
        self.master_shas = set(master_shas or {SOURCE_SHA, WORKFLOW_SHA, ANCESTOR_SHA, ANCESTOR_OLDER_SHA, MID_SHA, AHEAD_SHA})
        self.workflow_files = workflow_files or {}
        self.dormant_files = dormant_files or {}
        self.rc_tsv_by_ref = rc_tsv_by_ref or {}
        self.recorded_queries: list[tuple[str, dict[str, Any] | None]] = []

    def get_optional(self, path: str, *, query: dict[str, Any] | None = None) -> Any | None:
        self.recorded_queries.append((path, query))
        if path == f"contents/{ios_proof.IOS_GATE_WORKFLOW_PATH}":
            ref = (query or {}).get("ref", SOURCE_SHA)
            if ref in self.workflow_files:
                return self.workflow_files[ref]
            return _gh_file_with_sha(IOS_GATE_REAL_YAML, blob_sha=WF_BLOB_SHA) if self.has_ios_gate else None
        return super().get_optional(path, query=query)

    def get(self, path: str, *, query: dict[str, Any] | None = None) -> Any:
        self.recorded_queries.append((path, query))
        if path.startswith("compare/") and path.endswith("...master"):
            sha = path[len("compare/"):-len("...master")]
            if sha in self.master_shas:
                return {"status": "ahead", "merge_base_commit": {"sha": sha}}
            return {"status": "diverged", "merge_base_commit": {"sha": "0" * 40}}
        if path.startswith("compare/") and "..." in path:
            base, head = path[len("compare/"):].split("...", 1)
            pages = self.compare_pages.get((base, head))
            if pages is None:
                raise AssertionError(f"Unexpected compare call: {path}")
            page_num = int((query or {}).get("page", 1))
            return pages[page_num]
        if path == f"contents/{ios_proof.IOS_GATE_WORKFLOW_PATH}":
            ref = (query or {}).get("ref", SOURCE_SHA)
            if ref in self.workflow_files:
                return self.workflow_files[ref]
            return _gh_file_with_sha(IOS_GATE_REAL_YAML, blob_sha=WF_BLOB_SHA)
        if path == f"contents/{ios_proof.DORMANT_FEATURE_RC_PATH}":
            ref = (query or {}).get("ref", SOURCE_SHA)
            if ref in self.dormant_files:
                return self.dormant_files[ref]
            return _gh_file_with_sha(DORMANT_REAL_TSV, blob_sha=DORMANT_BLOB_SHA)
        if path == f"contents/{ios_proof.RC_CANDIDATE_SET_PATH}":
            ref = (query or {}).get("ref", SOURCE_SHA)
            return _gh_file(self.rc_tsv_by_ref.get(ref, self.rc_tsv_text))
        return super().get(path, query=query)


def _make_ancestor_api(
    *,
    files: list[dict[str, Any]] | None = None,
    commits: list[dict[str, Any]] | None = None,
    total_commits: int | None = None,
    extra_runs: list[dict[str, Any]] | None = None,
    compare_override: dict[int, dict[str, Any]] | None = None,
    run_kwargs: dict[str, Any] | None = None,
    api_kwargs: dict[str, Any] | None = None,
) -> AncestorFakeApi:
    run, artifacts, jobs_map, zips = _v2_clean_ancestor_run(**(run_kwargs or {}))
    proof_sha = (run_kwargs or {}).get("proof_sha", ANCESTOR_SHA)
    default_commits = [{"sha": MID_SHA}, {"sha": SOURCE_SHA}] if commits is None else commits
    default_files = (
        [{"filename": "docs/non_trigger_example.md", "status": "modified"}, {"filename": "vibe/backend.py", "status": "modified"}]
        if files is None
        else files
    )
    pages = (
        compare_override
        if compare_override is not None
        else {
            1: {
                "status": "ahead",
                "behind_by": 0,
                "merge_base_commit": {"sha": proof_sha},
                "ahead_by": len(default_commits) if total_commits is None else total_commits,
                "total_commits": len(default_commits) if total_commits is None else total_commits,
                "commits": default_commits,
                "files": default_files,
            }
        }
    )
    extra = list(extra_runs or [])
    all_runs = [run, *extra]
    all_runs.sort(key=lambda r: r["id"], reverse=True)
    return AncestorFakeApi(
        ios_runs=all_runs,
        ios_artifacts={run["id"]: artifacts},
        ios_jobs=jobs_map,
        artifact_bytes=zips,
        compare_pages={(proof_sha, SOURCE_SHA): pages},
        **(api_kwargs or {}),
    )


def test_master_push_trigger_is_exactly_the_canonical_a1_contract() -> None:
    workflow = ci_manifest_guard.read_yaml(ROOT / ios_proof.IOS_GATE_WORKFLOW_PATH)
    assert len(ios_proof.IOS_GATE_TRIGGER_PATHS) == 31
    assert workflow["on"]["push"] == {"branches": ["master"], "paths": list(ios_proof.IOS_GATE_TRIGGER_PATHS)}


@pytest.mark.parametrize("ancestor", [False, True])
def test_push_certifies_only_its_master_head_with_v2_evidence(ancestor: bool) -> None:
    sha = ANCESTOR_SHA if ancestor else SOURCE_SHA

    def prove(api):
        return ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA,
                                             allow_ancestor=ancestor, now_utc=NOW_UTC)

    kwargs = {"event": "push", "proof_sha": sha, "workflow_sha": sha}
    api = _make_ancestor_api(run_kwargs=kwargs)
    proof = prove(api)
    assert proof.event == "push" and proof.schema_version == 2
    assert proof.proof_sha == proof.workflow_sha == sha
    assert proof.proof_mode == ("ancestor" if ancestor else "exact")
    if not ancestor:
        assert backstop.prove_backstop_sha(api, source_sha=sha).ios_gate == proof
        assert tf_gate.prove_source(api, source_sha=sha).ios_gate_run_id == proof.run_id
    api.ios_jobs[(800, 1)][-1]["conclusion"] = "skipped"
    with pytest.raises(ios_proof.IosCandidateProofError, match="verdict"):
        prove(api)
    api.ios_runs[0]["head_branch"] = "feature"
    with pytest.raises(ios_proof.IosCandidateProofError, match="No passing trusted"):
        prove(api)
    with pytest.raises(ios_proof.IosCandidateProofError, match="head_sha"):
        prove(_make_ancestor_api(run_kwargs={**kwargs, "display_title": ios_proof.expected_rc_run_name(OTHER_SHA)}))
    with pytest.raises(ios_proof.IosCandidateProofError, match="schema_version=2"):
        prove(_make_ancestor_api(run_kwargs={**kwargs, "schema_version": 1}))


@pytest.mark.parametrize("fault", ["ambiguous", "corrupt", "schema-v1", "verdict-skipped", "missing-evidence", "drill"])
def test_broken_push_cannot_fall_back_to_older_manual_proof(fault: str) -> None:
    api = _make_ancestor_api(run_kwargs={"proof_sha": SOURCE_SHA})
    assert ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA).run_id == 800
    push, artifacts, jobs, zips = _v2_clean_ancestor_run(
        run_id=801, event="push", proof_sha=SOURCE_SHA, workflow_sha=SOURCE_SHA,
        schema_version=1 if fault == "schema-v1" else 2,
    )
    if fault == "ambiguous":
        artifacts.append({"id": 999, "name": "ios-gate-rc-proof-1"})
    elif fault == "corrupt":
        zips[80102] = b"broken zip"
    elif fault == "verdict-skipped":
        jobs[801, 1][-1]["conclusion"] = "skipped"
    elif fault == "missing-evidence":
        artifacts.pop()
    elif fault == "drill":
        artifacts.append({"id": 999, "name": "ios-gate-drill-proof-1"})
    api.ios_runs.insert(0, push)
    api.ios_artifacts[801] = artifacts
    api.ios_jobs.update(jobs)
    api.artifact_bytes.update(zips)
    api.recorded_queries.clear()
    with pytest.raises(ios_proof.IosCandidateProofError, match="rejected: run 801"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True)
    assert not any(path == "actions/runs/800/artifacts" for path, _ in api.recorded_queries)


@pytest.mark.parametrize("run_id", [799, 801])
@pytest.mark.parametrize("ancestor", [False, True])
def test_prepare_only_push_never_certifies_or_displaces_manual_proof(run_id: int, ancestor: bool) -> None:
    sha = ANCESTOR_SHA if ancestor else SOURCE_SHA
    warmup = _rc_run(run_id, event="push", head_sha=sha, display_title=ios_proof.expected_rc_run_name(sha))
    warmup.update(created_at="2026-12-15T11:00:00Z", updated_at="2026-12-15T11:01:00Z")
    api = _make_ancestor_api(run_kwargs={"proof_sha": sha}, extra_runs=[warmup])
    api.ios_jobs[(run_id, 1)] = [
        {"name": name, "status": "completed", "conclusion": "success" if name == "prepare" else "skipped"}
        for name in ("prepare", "gate-build", "gate-shard", "ios-gate-verdict")
    ]
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA,
                                          allow_ancestor=True, now_utc=NOW_UTC)
    assert proof.run_id == 800 and proof.event == "workflow_dispatch" and not proof.prior_non_green_runs
    if run_id == 801:
        # Work actually ran: missing proof is not a yield, even if the overall status is success.
        build = api.ios_jobs[(run_id, 1)][1]
        build["conclusion"] = "success"
        with pytest.raises(ios_proof.IosCandidateProofError, match="missing"):
            ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
        build["conclusion"] = "skipped"
    api.ios_runs = [warmup]
    with pytest.raises(ios_proof.IosCandidateProofError, match="yielded|missing or ambiguous"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "cancelled", None])
def test_push_non_green_blocks_older_exact_until_new_manual_proof(conclusion: str | None) -> None:
    warmup = _rc_run(801, event="push", head_sha=SOURCE_SHA, conclusion=conclusion,
                     status="completed" if conclusion else "in_progress")
    warmup["updated_at"] = "2026-12-15T11:00:00Z"
    api = _make_ancestor_api(run_kwargs={"proof_sha": SOURCE_SHA}, extra_runs=[warmup])
    with pytest.raises(ios_proof.IosCandidateProofError, match="non-green.*run 801"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)
    if conclusion:
        api = _make_ancestor_api(run_kwargs={"proof_sha": SOURCE_SHA, "run_id": 802}, extra_runs=[warmup])
        proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)
        assert proof.prior_non_green_runs == (f"run 801 attempt 1 ({conclusion})",)


def test_ancestor_proof_succeeds_for_clean_non_a1_diff_and_records_provenance() -> None:
    api = _make_ancestor_api()
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    assert proof.proof_mode == "ancestor"
    assert proof.source_sha == SOURCE_SHA
    assert proof.proof_sha == ANCESTOR_SHA
    assert proof.workflow_sha == WORKFLOW_SHA
    assert proof.run_id == 800
    assert proof.schema_version == 2
    assert proof.compared_files_count == 2
    assert proof.compared_commits_count == 2
    assert proof.trigger_list_sha256 == ios_proof.trigger_list_sha256()
    assert proof.toolchain_sdk_build == "27B100"
    summary = proof.summary_fragment()
    assert "proof_mode=ancestor" in summary
    assert f"proof_sha={ANCESTOR_SHA[:12]}" in summary
    assert "compared_files=2" in summary
    assert "compared_commits=2" in summary
    assert f"trigger_list_sha256={ios_proof.trigger_list_sha256()[:12]}" in summary


def test_ancestor_range_is_bounded_and_every_commit_checked_without_age_or_status_filters() -> None:
    shas = [f"{i:040x}" for i in range(1, 50)] + [SOURCE_SHA]
    api = _make_ancestor_api(commits=[{"sha": sha} for sha in shas])
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    assert proof.compared_commits_count == 50
    queries = [q for path, q in api.recorded_queries if path.endswith("/runs") and q]
    assert queries[0]["head_sha"] == SOURCE_SHA
    assert {q["head_sha"] for q in queries if "head_sha" in q} == {ANCESTOR_SHA, *shas}
    assert all("status" not in q and "created" not in q for q in queries if "head_sha" in q)
    assert all("status" not in q for q in queries)
    assert {(q["event"], q["created"]) for q in queries if "created" in q} == {
        ("workflow_dispatch", ">=2026-11-15"), ("push", ">=2026-12-08"),
    }

    api = _make_ancestor_api(commits=[{"sha": sha} for sha in [MID_SHA, *shas]])
    with pytest.raises(ios_proof.IosCandidateProofError, match="ahead_by=51"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


def test_short_push_window_still_finds_old_reruns_and_stops_at_unbeatable_parent() -> None:
    # Once a distance-one proof wins, older run IDs cannot beat it even on a tie.
    older, *_ = _v2_clean_ancestor_run(run_id=700, event="push", proof_sha=ANCESTOR_OLDER_SHA,
                                       workflow_sha=ANCESTOR_OLDER_SHA)
    api = _make_ancestor_api(commits=[{"sha": SOURCE_SHA}], extra_runs=[older])
    kwargs = dict(repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC, max_ancestor_age_days=2)
    proof = ios_proof.prove_ios_candidate(api, **kwargs)
    assert proof.run_id == 800
    assert {q["event"]: q["created"] for _, q in api.recorded_queries if q and "created" in q} == {
        "push": ">=2026-12-13", "workflow_dispatch": ">=2026-11-15",
    }
    assert [path for path, _ in api.recorded_queries if path.endswith(f"...{SOURCE_SHA}")] == [
        f"compare/{ANCESTOR_SHA}...{SOURCE_SHA}"
    ]
    old_rerun = _rc_run(750, event="push", head_sha=ANCESTOR_SHA, attempt=2, status="in_progress", conclusion=None,
                        display_title=ios_proof.expected_rc_run_name(ANCESTOR_SHA))
    old_rerun["created_at"] = "2026-12-01T00:00:00Z"
    api.ios_runs.append(old_rerun)
    with pytest.raises(ios_proof.IosCandidateProofError, match="non-green.*run 750"):
        ios_proof.prove_ios_candidate(api, **kwargs)


def test_exact_sha_proof_always_takes_priority_over_ancestor_and_allow_ancestor_false_refuses() -> None:
    anc_run, anc_arts, anc_jobs, anc_zips = _v2_clean_ancestor_run(run_id=800, proof_sha=ANCESTOR_SHA)
    exact_run, exact_arts, exact_jobs, exact_zips = _v2_clean_ancestor_run(run_id=801, proof_sha=SOURCE_SHA)
    api = AncestorFakeApi(
        ios_runs=[exact_run, anc_run],
        ios_artifacts={800: anc_arts, 801: exact_arts},
        ios_jobs={**anc_jobs, **exact_jobs},
        artifact_bytes={**anc_zips, **exact_zips},
        compare_pages={
            (ANCESTOR_SHA, SOURCE_SHA): {
                1: {
                    "status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": ANCESTOR_SHA},
                    "ahead_by": 1, "total_commits": 1, "commits": [{"sha": SOURCE_SHA}],
                    "files": [{"filename": "docs/x.md", "status": "modified"}],
                }
            }
        },
    )
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    assert proof.proof_mode == "exact"
    assert proof.proof_sha == SOURCE_SHA
    assert proof.run_id == 801

    anc_only_api = _make_ancestor_api()
    with pytest.raises(ios_proof.IosCandidateProofError, match="No passing trusted iOS RC candidate proof"):
        ios_proof.prove_ios_candidate(anc_only_api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=False, now_utc=NOW_UTC)


def test_ancestor_requires_explicit_opt_in_at_both_boundaries(monkeypatch, tmp_path) -> None:
    # Previously both consumers silently accepted the only available (ancestor) proof.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW_UTC.astimezone(tz)

    monkeypatch.setattr(ios_proof, "datetime", Clock)
    api = _make_ancestor_api()
    with pytest.raises(ios_proof.IosCandidateProofError, match="exact source SHA"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA)
    with pytest.raises(backstop.ReleaseBackstopError, match="exact source SHA"):
        backstop.prove_backstop_sha(api, source_sha=SOURCE_SHA)
    assert not any(q and "created" in q for _, q in api.recorded_queries)
    opted_in = backstop.prove_backstop_sha(api, source_sha=SOURCE_SHA, allow_ancestor=True)
    assert opted_in.ios_gate is not None and opted_in.ios_gate.proof_mode == "ancestor"
    monkeypatch.setattr(backstop, "GitHubApi", lambda *_: api)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("ALLOW_ANCESTOR", "true")
    args = ["--source-sha", SOURCE_SHA]
    assert backstop.main(args) == 1
    for tag in ("v3.2.14", "gh-v3.2.14rc2"):
        assert backstop.main(["--tag", tag]) == 1
    assert backstop.main([*args, "--allow-ancestor"]) == 0
    optional = api.get_optional

    def unused_tag(path, *, query=None):
        if path.startswith(("git/ref/tags/", "releases/tags/")):
            return None
        return optional(path, query=query)

    monkeypatch.setattr(api, "get_optional", unused_tag)
    dry_run = [*args, "--unpublished-tag", "gh-v3.2.14rc3"]
    assert backstop.main(dry_run) == 1
    assert backstop.main([*dry_run, "--allow-ancestor"]) == 0
    assert "ios_gate_proof_mode=ancestor" in (tmp_path / "outputs").read_text()


@pytest.mark.parametrize("sha", [SOURCE_SHA, MID_SHA, ANCESTOR_SHA])
@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting", "pending", "requested", "completed"])
@pytest.mark.parametrize("event", ["workflow_dispatch", "push"])
def test_reruns_block_reuse_across_inclusive_range(sha: str, status: str, event: str) -> None:
    # A failing run disappears from completed-only searches while it is being rerun.
    run = _rc_run(850, event=event, head_sha=sha, display_title=ios_proof.expected_rc_run_name(sha), attempt=2,
                  status=status, conclusion="failure" if status == "completed" else None)
    api = _make_ancestor_api(extra_runs=[run])
    with pytest.raises(ios_proof.IosCandidateProofError, match="non-green.*run 850"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


def test_proof_sha_prior_failures_are_retained_but_an_older_run_rerun_today_blocks() -> None:
    title = ios_proof.expected_rc_run_name(ANCESTOR_SHA)
    prior = {**_rc_run(799, conclusion="failure", display_title=title), "updated_at": "2026-12-14T12:00:00Z"}
    api = _make_ancestor_api(extra_runs=[prior])
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    assert proof.prior_non_green_runs == ("run 799 attempt 1 (failure)",)
    assert "run 799 attempt 1 (failure)" in proof.summary_fragment()
    prior.update(run_attempt=2, status="in_progress", conclusion=None)
    with pytest.raises(ios_proof.IosCandidateProofError, match="non-green.*run 799"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    prior.update(status="completed", conclusion="failure", updated_at="2026-12-16T14:00:00Z")
    with pytest.raises(ios_proof.IosCandidateProofError, match="non-green.*run 799"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


@pytest.mark.parametrize("change", [
    {"run_attempt": 2}, {"run_attempt": True}, {"status": "queued"},
    {"conclusion": "failure"}, {"head_sha": OTHER_SHA},
])
def test_ancestor_run_must_still_match_after_verifying_evidence(change, monkeypatch) -> None:
    api = _make_ancestor_api()
    get = api.get
    downloaded = []
    get_bytes = api.get_bytes

    def download(path):
        downloaded.append(path)
        return get_bytes(path)

    def changed_run(path, *, query=None):
        result = get(path, query=query)
        if path == "actions/runs/800":
            assert "actions/artifacts/80013/zip" in downloaded  # Last producing shard.
            return {**result, **change}
        return result

    monkeypatch.setattr(api, "get_bytes", download)
    monkeypatch.setattr(api, "get", changed_run)
    with pytest.raises(ios_proof.IosCandidateProofError, match="run 800 changed"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


@pytest.mark.parametrize("conclusion, updated", [
    ("failure", None), (None, None), ("failure", "invalid"), ("failure", "2026-12-15T12:00:00Z"),
    (None, "2026-12-14T12:00:00Z"), ("", "2026-12-14T12:00:00Z"), ("  ", "2026-12-14T12:00:00Z"),
])
def test_proof_sha_requires_explicit_prior_conclusion_and_earlier_timestamp(conclusion, updated) -> None:
    prior = _rc_run(799, conclusion=conclusion, display_title=ios_proof.expected_rc_run_name(ANCESTOR_SHA))
    if updated is not None:
        prior["updated_at"] = updated
    api = _make_ancestor_api(extra_runs=[prior])
    with pytest.raises(ios_proof.IosCandidateProofError, match="run 799"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


@pytest.mark.parametrize("override", [
    {}, {"behind_by": -1}, {"behind_by": False}, {"status": "unknown", "behind_by": 0},
    {"merge_base_commit": None, "behind_by": 0}, {"merge_base_commit": {"sha": "abc"}, "behind_by": 0},
])
def test_malformed_nearer_compare_cannot_fall_back_to_clean_farther_proof(override) -> None:
    nearer, *_ = _v2_clean_ancestor_run(run_id=900, proof_sha=MID_SHA)
    api = _make_ancestor_api(extra_runs=[nearer])
    comparison = {
        "status": "ahead", "merge_base_commit": {"sha": MID_SHA}, "ahead_by": 1, "total_commits": 1,
        "commits": [{"sha": SOURCE_SHA}], "files": [{"filename": "ios/Avibe/App.swift", "status": "modified"}],
    }
    api.compare_pages[MID_SHA, SOURCE_SHA] = {1: {**comparison, **override}}
    with pytest.raises(ios_proof.IosCandidateProofError, match="[Ii]nvalid compare"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    if not override:
        api.compare_pages[MID_SHA, SOURCE_SHA][1]["behind_by"] = 0
        with pytest.raises(ios_proof.IosCandidateProofError, match="modifies iOS-gate input path"):
            ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


@pytest.mark.parametrize("distance", [2, 3])
def test_ancestor_order_uses_distance_then_run_id(distance: int) -> None:
    # A shadow run dispatched later behind an iOS change must not hide a nearer proof.
    # For equal distance the later dispatch wins, so its own dirty diff must block reuse.
    shadow, *_ = _v2_clean_ancestor_run(run_id=900, proof_sha=ANCESTOR_OLDER_SHA)
    api = _make_ancestor_api(extra_runs=[shadow])
    api.compare_pages[ANCESTOR_OLDER_SHA, SOURCE_SHA] = {1: {
        "status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": ANCESTOR_OLDER_SHA},
        "ahead_by": distance, "total_commits": distance,
        "commits": [{"sha": s} for s in (ANCESTOR_SHA, MID_SHA, SOURCE_SHA)[-distance:]],
        "files": [{"filename": "ios/Avibe/App.swift", "status": "modified"}],
    }}
    if distance == 2:
        with pytest.raises(ios_proof.IosCandidateProofError, match="modifies iOS-gate input path"):
            ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
        return
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    assert proof.proof_sha == ANCESTOR_SHA and proof.run_id == 800


def test_ancestor_created_before_window_is_ineligible_even_if_rerun_today() -> None:
    api = _make_ancestor_api(run_kwargs={"created_at": "2026-12-09T14:59:59Z"})
    with pytest.raises(ios_proof.IosCandidateProofError, match="expired"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


def test_threat_8_cancelled_runs_do_not_evict_green_ancestor_and_ahead_commit_is_skipped() -> None:
    # 250 cancelled runs on unrelated commits ahead of the green ancestor run must not evict it,
    # and a newer green run on AHEAD_SHA (ahead of SOURCE_SHA on master) is skipped cleanly.
    ahead_run = _rc_run(900, display_title=ios_proof.expected_rc_run_name(AHEAD_SHA))
    ahead_run["created_at"] = "2026-12-16T13:00:00Z"
    ahead_run["updated_at"] = "2026-12-16T14:00:00Z"
    cancelled_runs = [
        {
            **_rc_run(
                1000 + i,
                conclusion="cancelled",
                display_title=ios_proof.expected_rc_run_name(f"{9000 + i:040x}"),
            ),
            "updated_at": "2026-12-16T14:30:00Z",
        }
        for i in range(250)
    ]
    api = _make_ancestor_api(extra_runs=[ahead_run, *cancelled_runs])
    api.compare_pages[(AHEAD_SHA, SOURCE_SHA)] = {
        1: {"status": "behind", "behind_by": 2, "merge_base_commit": {"sha": SOURCE_SHA}, "total_commits": 0, "commits": [], "files": []}
    }
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    assert proof.proof_mode == "ancestor"
    assert proof.proof_sha == ANCESTOR_SHA


@pytest.mark.parametrize(
    ("files", "match"),
    [
        ([{"filename": "ios/Avibe/App.swift", "status": "modified"}], "modifies iOS-gate input path"),
        ([{"filename": "ui/src/synthetic_trigger_probe.tsx", "status": "modified"}], "modifies iOS-gate input path"),
        ([{"filename": "Dockerfile", "status": "modified"}], "modifies iOS-gate input path"),
        ([{"filename": "vibe/message_types.json", "status": "modified"}], "modifies iOS-gate input path"),
        ([{"filename": "scripts/ios_candidate_proof.py", "status": "modified"}], "modifies iOS-gate input path"),
        ([{"filename": "tests/fixtures/push/sample.json", "status": "added"}], "modifies iOS-gate input path"),
        ([{"filename": "assets/mascot/new.png", "status": "added"}], "modifies iOS-gate input path"),
        ([{"filename": "packaging/iroh-apple/release.json", "status": "modified"}], "modifies iOS-gate input path"),
        ([{"filename": "UI/src/x.ts", "status": "added"}], "modifies iOS-gate input path"),
        ([{"filename": "IOS/Avibe/App.swift", "status": "modified"}], "modifies iOS-gate input path"),
        ([{"filename": "docs/x", "previous_filename": "IOS/Old.swift", "status": "renamed"}], "renames iOS-gate input path"),
        # Threat #1: rename OUT of ios/, rename INTO ui/, missing previous_filename, directory replacement, malformed paths.
        ([{"filename": "docs/Old.swift", "previous_filename": "ios/Old.swift", "status": "renamed"}], "renames iOS-gate input path"),
        ([{"filename": "ui/src/New.ts", "previous_filename": "docs/New.ts", "status": "renamed"}], "modifies iOS-gate input path"),
        ([{"filename": "docs/Moved.md", "status": "renamed"}], "Invalid empty or non-string compare renamed previous_filename"),
        ([{"filename": "docs/Moved.md", "previous_filename": "", "status": "renamed"}], "Invalid empty or non-string compare renamed previous_filename"),
        ([{"filename": "ios", "status": "added"}], "modifies iOS-gate input path"),
        ([{"filename": "../ios/Foo.swift", "status": "modified"}], "Invalid path segment"),
        ([{"filename": "/docs/a.md", "status": "modified"}], "Invalid non-normalized"),
        ([{"filename": "docs\\a.md", "status": "modified"}], "Invalid non-normalized"),
        ([{"filename": "docs/a\x00.md", "status": "modified"}], "Invalid non-normalized"),
        ([{"filename": "", "status": "modified"}], "Invalid empty or non-string"),
    ],
    ids=[
        "ios", "ui", "dockerfile", "message-types", "proof-script", "push-fixture", "mascot", "iroh-apple",
        "case-ui", "case-ios", "case-rename",
        "rename-out-of-ios", "rename-into-ui", "rename-missing-prev", "rename-empty-prev", "dir-to-file-ios",
        "dotdot-path", "leading-slash", "backslash", "nul-byte", "empty-filename",
    ],
)
def test_threat_1_trigger_paths_renames_and_malformed_paths_fail_closed(files: list[dict[str, Any]], match: str) -> None:
    api = _make_ancestor_api(files=files)
    with pytest.raises(ios_proof.IosCandidateProofError, match=match):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


@pytest.mark.parametrize(
    ("compare_override", "match"),
    [
        (
            {
                1: {
                    "status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": ANCESTOR_SHA},
                    "ahead_by": 1, "total_commits": 1, "commits": [{"sha": SOURCE_SHA}],
                    "files": [{"filename": f"docs/f{i}.md", "status": "modified"} for i in range(300)],
                }
            },
            "files list invalid or truncated",
        ),
        (
            {
                1: {
                    "status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": ANCESTOR_SHA},
                    "ahead_by": 250, "total_commits": 250, "commits": [{"sha": SOURCE_SHA}],
                    "files": [{"filename": "docs/a.md", "status": "modified"}],
                }
            },
            "total_commits=250",
        ),
        (
            {
                1: {
                    "status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": ANCESTOR_SHA},
                    "ahead_by": 3, "total_commits": 3, "commits": [{"sha": MID_SHA}, {"sha": SOURCE_SHA}],
                    "files": [],
                },
            },
            "returned 2 commits != total_commits 3",
        ),
        (
            {
                1: {
                    "status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": ANCESTOR_SHA},
                    "ahead_by": 1, "total_commits": 1, "commits": [{"sha": MID_SHA}],
                    "files": [{"filename": "docs/a.md", "status": "modified"}],
                }
            },
            "commits omit source_sha",
        ),
        (
            {
                1: {
                    "status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": ANCESTOR_SHA},
                    "ahead_by": 2, "total_commits": 2, "commits": [{"sha": SOURCE_SHA}, {"sha": SOURCE_SHA}],
                    "files": [{"filename": "docs/a.md", "status": "modified"}],
                }
            },
            "returned duplicate commit",
        ),
    ],
    ids=["files-300", "commits-250", "short-page", "missing-source-sha", "duplicate-commit"],
)
def test_threat_2_compare_truncation_and_commit_integrity_fail_closed(
    compare_override: dict[int, dict[str, Any]], match: str,
) -> None:
    api = _make_ancestor_api(compare_override=compare_override)
    with pytest.raises(ios_proof.IosCandidateProofError, match=match):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


@pytest.mark.parametrize(
    "compare_entry",
    [
        {"status": "ahead", "behind_by": 1, "merge_base_commit": {"sha": ANCESTOR_SHA}, "ahead_by": 1, "total_commits": 1, "commits": [{"sha": SOURCE_SHA}], "files": []},
        {"status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": OTHER_SHA}, "ahead_by": 1, "total_commits": 1, "commits": [{"sha": SOURCE_SHA}], "files": []},
        {"status": "diverged", "behind_by": 1, "merge_base_commit": {"sha": OTHER_SHA}, "ahead_by": 1, "total_commits": 1, "commits": [{"sha": SOURCE_SHA}], "files": []},
    ],
    ids=["behind-by-1", "wrong-merge-base", "diverged"],
)
def test_threat_3_non_ancestors_are_rejected(compare_entry: dict[str, Any]) -> None:
    api = _make_ancestor_api(compare_override={1: compare_entry})
    with pytest.raises(ios_proof.IosCandidateProofError, match="no qualifying <=7d ancestor RC proof"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


def test_threat_5_and_7_workflow_blob_toolchain_and_freshness_gates() -> None:
    # Threat #7: workflow_sha != proof_sha with mismatched ios-gate.yml blob -> fail closed
    # (even if proof_sha's own ios-gate.yml blob matched source_sha!).
    api_wf_mismatch = _make_ancestor_api(
        api_kwargs={
            "workflow_files": {
                SOURCE_SHA: _gh_file_with_sha(IOS_GATE_REAL_YAML, blob_sha=WF_BLOB_SHA),
                ANCESTOR_SHA: _gh_file_with_sha(IOS_GATE_REAL_YAML, blob_sha=WF_BLOB_SHA),
                WORKFLOW_SHA: _gh_file_with_sha(IOS_GATE_REAL_YAML + "\n# edited\n", blob_sha=WF_BLOB_OTHER_SHA),
            }
        }
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match=r"ios-gate\.yml blob differs"):
        ios_proof.prove_ios_candidate(api_wf_mismatch, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Threat #5a: developer dir mismatch
    bad_dev = {i: {**PINNED_TOOLCHAIN, "developer": "/xcode"} for i in range(4)}
    api_bad_dev = _make_ancestor_api(run_kwargs={"shard_toolchains": bad_dev})
    with pytest.raises(ios_proof.IosCandidateProofError, match="toolchain developer"):
        ios_proof.prove_ios_candidate(api_bad_dev, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Threat #5b: Xcode version mismatch
    bad_xcode = {i: {**PINNED_TOOLCHAIN, "xcode": "Xcode 27.3\nBuild version 27C1"} for i in range(4)}
    api_bad_xcode = _make_ancestor_api(run_kwargs={"shard_toolchains": bad_xcode})
    with pytest.raises(ios_proof.IosCandidateProofError, match="toolchain xcode"):
        ios_proof.prove_ios_candidate(api_bad_xcode, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Threat #5c: SDK version mismatch
    bad_sdk = {i: {**PINNED_TOOLCHAIN, "sdk": "27.3"} for i in range(4)}
    api_bad_sdk = _make_ancestor_api(run_kwargs={"shard_toolchains": bad_sdk})
    with pytest.raises(ios_proof.IosCandidateProofError, match="toolchain sdk"):
        ios_proof.prove_ios_candidate(api_bad_sdk, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Threat #5d: cross-shard toolchain disagreement
    split_tc = {i: dict(PINNED_TOOLCHAIN) for i in range(4)}
    split_tc[3]["sdk_build"] = "27B999"
    api_split_tc = _make_ancestor_api(run_kwargs={"shard_toolchains": split_tc})
    with pytest.raises(ios_proof.IosCandidateProofError, match="does not match shard 0 toolchain"):
        ios_proof.prove_ios_candidate(api_split_tc, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Threat #5e: run updated_at expired (> 7 days)
    expired_ts = (NOW_UTC - timedelta(days=7, seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    api_expired_run = _make_ancestor_api(run_kwargs={"updated_at": expired_ts, "verdict_completed_at": expired_ts})
    with pytest.raises(ios_proof.IosCandidateProofError, match="expired"):
        ios_proof.prove_ios_candidate(api_expired_run, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Threat #5f: verdict completed_at expired (> 7 days) even when run.updated_at is fresh
    api_expired_verdict = _make_ancestor_api(run_kwargs={"verdict_completed_at": expired_ts})
    with pytest.raises(ios_proof.IosCandidateProofError, match="verdict completed_at .* exceeds 7-day freshness"):
        ios_proof.prove_ios_candidate(api_expired_verdict, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Threat #5g: gate-build or producing shard completed_at expired (> 7 days) even when verdict & updated_at are fresh
    api_expired_build = _make_ancestor_api()
    api_expired_build.ios_jobs[(800, 1)][0]["completed_at"] = expired_ts
    with pytest.raises(ios_proof.IosCandidateProofError, match="gate-build completed_at .* exceeds 7-day freshness"):
        ios_proof.prove_ios_candidate(api_expired_build, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Missing verdict completed_at fails closed
    api_no_verdict_ts = _make_ancestor_api(run_kwargs={"verdict_completed_at": None})
    with pytest.raises(ios_proof.IosCandidateProofError, match="Missing or invalid UTC timestamp"):
        ios_proof.prove_ios_candidate(api_no_verdict_ts, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "startup_failure"])
def test_threat_6_non_green_runs_on_source_or_intermediate_and_truncation_fail_closed(conclusion: str) -> None:
    # Non-green on source_sha itself -> fails closed immediately (never queries status=startup_failure)!
    bad_source_run = {
        **_rc_run(850, conclusion=conclusion, display_title=ios_proof.expected_rc_run_name(SOURCE_SHA)),
        "created_at": "2026-12-16T09:50:00Z",
        "updated_at": "2026-12-16T10:00:00Z",
    }
    api_bad_src = _make_ancestor_api(extra_runs=[bad_source_run])
    with pytest.raises(ios_proof.IosCandidateProofError, match="non-green"):
        ios_proof.prove_ios_candidate(api_bad_src, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Non-green on intermediate commit MID_SHA in (ANCESTOR_SHA, SOURCE_SHA] -> fails closed!
    bad_mid_run = {
        **_rc_run(851, conclusion=conclusion, display_title=ios_proof.expected_rc_run_name(MID_SHA)),
        "created_at": "2026-12-16T09:50:00Z",
        "updated_at": "2026-12-16T10:00:00Z",
    }
    api_bad_mid = _make_ancestor_api(extra_runs=[bad_mid_run])
    with pytest.raises(ios_proof.IosCandidateProofError, match=f"non-green iOS RC run.*{MID_SHA[:12]}"):
        ios_proof.prove_ios_candidate(api_bad_mid, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    assert all(
        (q or {}).get("status") != "startup_failure"
        for p, q in api_bad_mid.recorded_queries
        if p == "actions/workflows/ios-gate.yml/runs"
    )


def test_evicted_exact_sha_runs_and_older_created_reruns_are_never_bypassed() -> None:
    # Regression (Codex P1 #1a): An exact-SHA green run with a missing/invalid proof artifact pushed past
    # Phase 1's 200-run window by 250 cancelled runs MUST fail closed and NEVER fall back to an ancestor!
    anc_run, anc_arts, anc_jobs, anc_zips = _v2_clean_ancestor_run(run_id=700, proof_sha=ANCESTOR_SHA)
    broken_exact_run, _exact_arts, exact_jobs, _exact_zips = _v2_clean_ancestor_run(run_id=701, proof_sha=SOURCE_SHA)
    evicting_cancelled = [
        {
            **_rc_run(1000 + i, conclusion="cancelled", display_title=ios_proof.expected_rc_run_name(f"{9000 + i:040x}")),
            "created_at": "2026-12-16T13:00:00Z",
            "updated_at": "2026-12-16T13:10:00Z",
        }
        for i in range(250)
    ]
    compare_pages = {
        (ANCESTOR_SHA, SOURCE_SHA): {
            1: {
                "status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": ANCESTOR_SHA},
                "ahead_by": 2, "total_commits": 2, "commits": [{"sha": MID_SHA}, {"sha": SOURCE_SHA}],
                "files": [{"filename": "docs/non_trigger_example.md", "status": "modified"}],
            }
        }
    }
    api_broken_evicted = AncestorFakeApi(
        ios_runs=[*evicting_cancelled, broken_exact_run, anc_run],
        ios_artifacts={700: anc_arts, 701: []},  # Missing ios-gate-rc-proof-1 on exact-SHA run 701!
        ios_jobs={**anc_jobs, **exact_jobs},
        artifact_bytes=dict(anc_zips),
        compare_pages=compare_pages,
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match="missing ios-gate-rc-proof-1.*refusing ancestor fallback"):
        ios_proof.prove_ios_candidate(api_broken_evicted, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Regression (Codex P1 #1b): A VALID exact-SHA green run pushed past Phase 1's 200-run window by 250
    # cancelled runs is rediscovered in the bounded all-status window and returns proof_mode="exact"!
    valid_exact_run, valid_exact_arts, valid_exact_jobs, valid_exact_zips = _v2_clean_ancestor_run(
        run_id=702, proof_sha=SOURCE_SHA
    )
    api_valid_evicted = AncestorFakeApi(
        ios_runs=[*evicting_cancelled, valid_exact_run, anc_run],
        ios_artifacts={700: anc_arts, 702: valid_exact_arts},
        ios_jobs={**anc_jobs, **valid_exact_jobs},
        artifact_bytes={**anc_zips, **valid_exact_zips},
        compare_pages=compare_pages,
    )
    proof_exact = ios_proof.prove_ios_candidate(api_valid_evicted, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    assert proof_exact.proof_mode == "exact"
    assert proof_exact.proof_sha == SOURCE_SHA
    assert proof_exact.run_id == 702

    # Regression (Codex P1 #2 + GPT P2 #1): A failed RC run created 15 days ago (e.g. rerun failing today)
    # on an intermediate commit in (proof_sha, source_sha] MUST be caught (no created>=... filter)!
    old_created_ts = (NOW_UTC - timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    today_updated_ts = (NOW_UTC - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_rerun_failed = {
        **_rc_run(860, attempt=2, conclusion="failure", display_title=ios_proof.expected_rc_run_name(MID_SHA)),
        "created_at": old_created_ts,
        "updated_at": today_updated_ts,
    }
    api_old_rerun = _make_ancestor_api(extra_runs=[*evicting_cancelled, {**old_rerun_failed, "head_sha": MID_SHA}])
    with pytest.raises(ios_proof.IosCandidateProofError, match=f"non-green iOS RC run.*{MID_SHA[:12]}"):
        ios_proof.prove_ios_candidate(api_old_rerun, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    assert any(
        q and q.get("head_sha") == MID_SHA and "created" not in q and "status" not in q
        for p, q in api_old_rerun.recorded_queries if p.endswith("/runs")
    )

    # Successful drill runs also push an exact-SHA green run beyond the 200-run sample.
    # Valid exact run MUST be rediscovered as proof_mode="exact"; broken exact run MUST fail closed!
    newer_success_drills = [
        {
            **_rc_run(
                3000 + i,
                conclusion="success",
                display_title=ios_proof.expected_drill_run_name(f"{8000 + i:040x}"),
            ),
            "created_at": "2026-12-16T13:00:00Z",
            "updated_at": "2026-12-16T13:10:00Z",
        }
        for i in range(205)
    ]
    api_page3_valid = AncestorFakeApi(
        ios_runs=[*newer_success_drills, valid_exact_run],
        ios_artifacts={702: valid_exact_arts},
        ios_jobs=dict(valid_exact_jobs),
        artifact_bytes=dict(valid_exact_zips),
        compare_pages={},
    )
    proof_page3 = ios_proof.prove_ios_candidate(api_page3_valid, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    assert proof_page3.proof_mode == "exact"
    assert proof_page3.proof_sha == SOURCE_SHA
    assert proof_page3.run_id == 702

    api_page3_broken = AncestorFakeApi(
        ios_runs=[*newer_success_drills, broken_exact_run, anc_run],
        ios_artifacts={700: anc_arts, 701: []},
        ios_jobs={**anc_jobs, **exact_jobs},
        artifact_bytes=dict(anc_zips),
        compare_pages=compare_pages,
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match="missing ios-gate-rc-proof-1.*refusing ancestor fallback"):
        ios_proof.prove_ios_candidate(api_page3_broken, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


def test_exact_rediscovery_during_per_head_checks_cannot_be_bypassed() -> None:
    # An old exact dispatch on the proof head can be outside both master searches.
    drills = [_rc_run(2000 + i, display_title=ios_proof.expected_drill_run_name(OTHER_SHA)) for i in range(205)]
    exact = {**_rc_run(701, head_sha=ANCESTOR_SHA), "created_at": "2026-11-10T12:00:00Z"}
    api = _make_ancestor_api(extra_runs=[*drills, exact])
    with pytest.raises(ios_proof.IosCandidateProofError, match="run 701.*missing ios-gate-rc-proof-1.*refusing ancestor"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


def test_old_history_does_not_exhaust_search_or_hide_same_head_reruns() -> None:
    # More than 1,000 older dispatches outside the bounded discovery window must
    # not mask a much older failed run being re-run on an intermediate head.
    history = [
        {**_rc_run(2000 + i, display_title=ios_proof.expected_drill_run_name(OTHER_SHA)),
         "created_at": "2026-11-12T10:00:00Z"}
        for i in range(1005)
    ]
    api = _make_ancestor_api(extra_runs=history)
    proof = ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)
    assert proof.proof_sha == ANCESTOR_SHA
    assert max(q["page"] for p, q in api.recorded_queries if p.endswith("/runs") and q) <= 2
    api.ios_runs.append({
        **_rc_run(100, head_sha=MID_SHA, attempt=2, status="in_progress", conclusion=None,
                  display_title=ios_proof.expected_rc_run_name(MID_SHA)),
        "created_at": "2026-11-01T10:00:00Z", "updated_at": "2026-11-16T14:00:00Z",
    })
    with pytest.raises(ios_proof.IosCandidateProofError, match="non-green.*run 100"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


@pytest.mark.parametrize("sha", [SOURCE_SHA, MID_SHA, ANCESTOR_SHA])
@pytest.mark.parametrize("status", ["queued", "in_progress", "completed"])
def test_bounded_scan_catches_distinct_head_reruns_beyond_recent_sample(sha: str, status: str) -> None:
    recent = [{**_rc_run(2000 + i, display_title=ios_proof.expected_drill_run_name(OTHER_SHA)),
               "created_at": "2026-12-16T10:00:00Z"} for i in range(205)]
    rerun = {
        **_rc_run(799, head_sha=OTHER_SHA, attempt=2, status=status,
                  conclusion="failure" if status == "completed" else None,
                  display_title=ios_proof.expected_rc_run_name(sha)),
        "created_at": "2026-12-01T13:00:00Z", "updated_at": "2026-12-16T14:00:00Z",
    }
    api = _make_ancestor_api(extra_runs=[*recent, rerun])
    with pytest.raises(ios_proof.IosCandidateProofError, match="non-green.*run 799"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


def test_push_burst_does_not_evict_distinct_head_manual_proof() -> None:
    pushes = [_rc_run(1000 + i, event="push", head_sha=MID_SHA, conclusion="cancelled",
                      display_title=ios_proof.expected_rc_run_name(MID_SHA)) for i in range(205)]
    api = _make_ancestor_api(run_kwargs={"proof_sha": SOURCE_SHA}, extra_runs=pushes)
    assert ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA).run_id == 800


def test_truncated_discovery_window_fails_closed() -> None:
    recent = [{**_rc_run(2000 + i, display_title=ios_proof.expected_drill_run_name(OTHER_SHA)),
               "created_at": "2026-12-01T10:00:00Z"} for i in range(1000)]
    api = _make_ancestor_api(extra_runs=recent)
    with pytest.raises(ios_proof.IosCandidateProofError, match="invalid list response|1,000-result limit"):
        ios_proof.prove_ios_candidate(api, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


def test_threat_6_no_skip_past_invalidated_nearest_ancestor() -> None:
    # Newest true ancestor (ANCESTOR_SHA) fails Gate (c) -> MUST fail closed, NEVER skip to older ANCESTOR_OLDER_SHA!
    old_run, old_arts, old_jobs, old_zips = _v2_clean_ancestor_run(run_id=700, proof_sha=ANCESTOR_OLDER_SHA)
    new_run, new_arts, new_jobs, new_zips = _v2_clean_ancestor_run(run_id=800, proof_sha=ANCESTOR_SHA)
    bad_mid = {
        **_rc_run(850, conclusion="failure", display_title=ios_proof.expected_rc_run_name(MID_SHA)),
        "updated_at": "2026-12-16T10:00:00Z",
    }
    api_two = AncestorFakeApi(
        ios_runs=[bad_mid, new_run, old_run],
        ios_artifacts={700: old_arts, 800: new_arts},
        ios_jobs={**old_jobs, **new_jobs},
        artifact_bytes={**old_zips, **new_zips},
        compare_pages={
            (ANCESTOR_SHA, SOURCE_SHA): {
                1: {
                    "status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": ANCESTOR_SHA},
                    "ahead_by": 2, "total_commits": 2, "commits": [{"sha": MID_SHA}, {"sha": SOURCE_SHA}],
                    "files": [{"filename": "docs/a.md", "status": "modified"}],
                }
            },
            (ANCESTOR_OLDER_SHA, SOURCE_SHA): {
                1: {
                    "status": "ahead", "behind_by": 0, "merge_base_commit": {"sha": ANCESTOR_OLDER_SHA},
                    "ahead_by": 3, "total_commits": 3, "commits": [{"sha": ANCESTOR_SHA}, {"sha": MID_SHA}, {"sha": SOURCE_SHA}],
                    "files": [{"filename": "docs/a.md", "status": "modified"}],
                }
            },
        },
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match=f"non-green iOS RC run.*{MID_SHA[:12]}"):
        ios_proof.prove_ios_candidate(api_two, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


def test_threat_9_10_12_drill_optional_pr_rc_set_dormant_and_v1_rejected_in_ancestor_mode() -> None:
    # Threat #9: drill run title or optional-pr workflow path never qualifies as ancestor
    api_drill = _make_ancestor_api(run_kwargs={"display_title": ios_proof.expected_drill_run_name(ANCESTOR_SHA)})
    with pytest.raises(ios_proof.IosCandidateProofError, match="no qualifying <=7d ancestor RC proof"):
        ios_proof.prove_ios_candidate(api_drill, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    api_opt_pr = _make_ancestor_api(run_kwargs={"path": ios_proof.IOS_OPTIONAL_PR_WORKFLOW_PATH})
    with pytest.raises(ios_proof.IosCandidateProofError, match="no qualifying <=7d ancestor RC proof"):
        ios_proof.prove_ios_candidate(api_opt_pr, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Threat #10a: rc-candidate-set.tsv digest at source_sha != ancestor proof's rc_set_sha256
    swapped_tsv, _c, _d = _swapped_rc_tsv()
    api_rc_drift = _make_ancestor_api(api_kwargs={"rc_tsv_by_ref": {SOURCE_SHA: swapped_tsv}})
    with pytest.raises(ios_proof.IosCandidateProofError, match="rc_set_sha256"):
        ios_proof.prove_ios_candidate(api_rc_drift, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Threat #10b: dormant-feature-rc.tsv blob differs between source_sha and proof_sha
    api_dormant_drift = _make_ancestor_api(
        api_kwargs={
            "dormant_files": {
                SOURCE_SHA: _gh_file_with_sha(DORMANT_REAL_TSV, blob_sha=DORMANT_BLOB_SHA),
                ANCESTOR_SHA: _gh_file_with_sha(DORMANT_REAL_TSV + "\n# changed\n", blob_sha=DORMANT_BLOB_OTHER_SHA),
            }
        }
    )
    with pytest.raises(ios_proof.IosCandidateProofError, match="dormant-feature-rc.tsv blob differs"):
        ios_proof.prove_ios_candidate(api_dormant_drift, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)

    # Threat #12: schema v1 proof is strictly rejected in ancestor mode
    api_v1 = _make_ancestor_api(run_kwargs={"schema_version": 1})
    with pytest.raises(ios_proof.IosCandidateProofError, match="schema_version=2 is strictly required"):
        ios_proof.prove_ios_candidate(api_v1, repository=REPO, source_sha=SOURCE_SHA, allow_ancestor=True, now_utc=NOW_UTC)


def test_a1_inputs_have_no_tracked_symlinks_or_submodules() -> None:
    entries = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=ROOT, text=True)
    for entry in entries.rstrip("\0").split("\0"):
        metadata, path = entry.split("\t", 1)
        if ios_proof._path_matches_trigger(path):
            assert not metadata.startswith(("120000 ", "160000 ")) and Path(path).name != ".gitmodules", path
    assert not (ROOT / ".gitmodules").exists()


def test_ios_gate_trigger_paths_ast_pbxproj_and_ui_out_of_tree_drift_guard() -> None:
    """Fail CI if any external dependency of ios-gate scripts, Xcode project, or mobile UI escapes IOS_GATE_TRIGGER_PATHS."""
    patterns = ios_proof.IOS_GATE_TRIGGER_PATHS
    assert len(patterns) == 31
    assert list(patterns) == sorted(set(patterns)), "IOS_GATE_TRIGGER_PATHS must be strictly sorted and deduplicated"
    assert len(ios_proof.trigger_list_sha256()) == 64

    # 1. Python AST import & ROOT / "..." closure for ios-gate entrypoints
    ios_entries = (
        "ios/scripts/method_gate.py",
        "ios/scripts/prepare_iroh_app.py",
        "ios/scripts/app_licenses.py",
    )

    def _top_level_imports(module: ast.Module) -> list[ast.AST]:
        out: list[ast.AST] = []

        def _walk(stmts: list[ast.stmt]) -> None:
            for stmt in stmts:
                if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                    out.append(stmt)
                elif isinstance(stmt, ast.If):
                    _walk(stmt.body)
                    _walk(stmt.orelse)
                elif isinstance(stmt, ast.Try):
                    _walk(stmt.body)
                    for handler in stmt.handlers:
                        _walk(handler.body)
                    _walk(stmt.orelse)
                    _walk(stmt.finalbody)

        _walk(module.body)
        return out

    visited: set[str] = set()
    py_deps: set[str] = set()
    queue: list[str] = list(ios_entries)
    while queue:
        rel = queue.pop()
        if rel in visited:
            continue
        visited.add(rel)
        path = ROOT / rel
        assert path.is_file(), f"Missing ios-gate dependency file: {rel}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        is_ios_script = rel.startswith("ios/")
        nodes = list(ast.walk(tree)) if is_ios_script else _top_level_imports(tree)
        rel_dir = posixpath.dirname(rel)
        for node in nodes:
            if isinstance(node, ast.ImportFrom) and node.module:
                mod_parts = node.module.split(".")
                if mod_parts[0] in {"scripts", "ios", "vibe"}:
                    for alias in node.names:
                        cand = "/".join([*mod_parts, alias.name]) + ".py"
                        if (ROOT / cand).is_file():
                            py_deps.add(cand)
                            queue.append(cand)
                    cand_mod = "/".join(mod_parts) + ".py"
                    if (ROOT / cand_mod).is_file():
                        py_deps.add(cand_mod)
                        queue.append(cand_mod)
                elif rel_dir == "scripts" and len(mod_parts) == 1:
                    sibling = f"scripts/{mod_parts[0]}.py"
                    if (ROOT / sibling).is_file():
                        py_deps.add(sibling)
                        queue.append(sibling)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    mod_parts = alias.name.split(".")
                    if mod_parts[0] in {"scripts", "ios", "vibe"}:
                        cand_mod = "/".join(mod_parts) + ".py"
                        if (ROOT / cand_mod).is_file():
                            py_deps.add(cand_mod)
                            queue.append(cand_mod)
                    elif rel_dir == "scripts" and len(mod_parts) == 1:
                        sibling = f"scripts/{mod_parts[0]}.py"
                        if (ROOT / sibling).is_file():
                            py_deps.add(sibling)
                            queue.append(sibling)
            elif is_ios_script and isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                if (
                    isinstance(node.left, ast.Name)
                    and node.left.id == "ROOT"
                    and isinstance(node.right, ast.Constant)
                    and isinstance(node.right.value, str)
                ):
                    target = node.right.value.rstrip("/")
                    if (ROOT / target).exists():
                        py_deps.add(target)
                        if target.endswith(".py"):
                            queue.append(target)

    assert "scripts/ios_candidate_proof.py" in py_deps
    assert "scripts/release_asset_download.py" in py_deps
    assert "scripts/cargo_notices.py" in py_deps
    for dep in sorted(py_deps):
        assert ios_proof._path_matches_trigger(dep), f"ios-gate Python dependency not covered by IOS_GATE_TRIGGER_PATHS: {dep}"

    # 2. Xcode project.pbxproj external ../ references
    pbxproj = (ROOT / "ios/Avibe.xcodeproj/project.pbxproj").read_text(encoding="utf-8")
    pbx_refs: set[str] = set()
    for match in re.finditer(r'(?:path\s*=\s*"?|\$\(SRCROOT\)/)(\.\./[^";\s]+)', pbxproj):
        norm = posixpath.normpath(posixpath.join("ios", match.group(1)))
        if norm.startswith("Avibe/"):
            # Internal group-relative path inside ios/Avibe/
            continue
        assert not norm.startswith(".."), f"Unexpected repo-escaping pbxproj ref: {norm}"
        pbx_refs.add(norm)
    assert pbx_refs, "Expected external ../ references in project.pbxproj"
    for ref in sorted(pbx_refs):
        assert ios_proof._path_matches_trigger(ref), f"project.pbxproj external ref not covered by IOS_GATE_TRIGGER_PATHS: {ref}"

    # 3. Mobile UI out-of-tree imports (matching ui/scripts/validate-out-of-tree-imports.mjs) + Dockerfile
    assert ios_proof._path_matches_trigger("Dockerfile")
    ui_root = ROOT / "ui"
    rel_import_re = re.compile(r"""(?:from|import)\s*\(?\s*['"](\.[^'"]+)['"]""")
    ui_escaping: set[str] = set()
    for ts_file in (ui_root / "src").rglob("*"):
        if ts_file.suffix in {".ts", ".tsx"} and ts_file.is_file():
            for match in rel_import_re.finditer(ts_file.read_text(encoding="utf-8")):
                resolved = (ts_file.parent / match.group(1)).resolve()
                if not str(resolved).startswith(str(ui_root) + "/"):
                    ui_escaping.add(resolved.relative_to(ROOT).as_posix())
    assert ui_escaping, "Expected out-of-tree imports from ui/src"
    for target in sorted(ui_escaping):
        assert ios_proof._path_matches_trigger(target), f"UI out-of-tree import not covered by IOS_GATE_TRIGGER_PATHS: {target}"
