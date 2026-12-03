"""Positive and negative controls for the shared iOS RC candidate proof verifier and its consumers."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import pytest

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
    """Swap 40 BOUNDARY_CONFIRMED and 40 RETAIN_NOT_AUTOMATIC rows: identical count 284, different digest."""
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
    conclusion: str = "success",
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
                [{"id": 901, "name": "master-full-backstop", "status": "completed", "conclusion": "success"}]
                if self.lint_jobs is None
                else self.lint_jobs
            )
            return {"total_count": len(rows), "jobs": rows}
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
    """P2: equal-count RC set substitution (284 == 284, different digest) fails closed."""
    swapped_tsv, swapped_count, swapped_digest = _swapped_rc_tsv()
    assert swapped_count == RC_COUNT == 284 and swapped_digest != RC_DIGEST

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
    for bad_jobs in (
        [{"id": 901, "name": "master-full-backstop", "status": "completed", "conclusion": "success"}],
        [
            {"id": 901, "name": "master-full-backstop", "status": "completed", "conclusion": "success"},
            {"id": 902, "name": "ios-shell / simulator", "status": "completed", "conclusion": "skipped"},
        ],
        [
            {"id": 901, "name": "master-full-backstop", "status": "completed", "conclusion": "success"},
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
                "jobs": [{"id": 901, "name": "master-full-backstop", "status": "completed", "conclusion": "success"}],
            })
        if rel == "actions/workflows/ios-gate.yml/runs":
            runs = [_rc_run(500)] if include_ios_run else []
            return json_resp({"total_count": len(runs), "workflow_runs": runs})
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
