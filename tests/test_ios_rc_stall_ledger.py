"""Per-RC distinct-SHA stall-retry ledger tests."""

from __future__ import annotations

import io
import json
from pathlib import Path
import zipfile

import pytest
import yaml

from scripts import ios_rc_stall_ledger as ledger

ROOT = Path(__file__).resolve().parents[1]
REPO = "avibe-bot/avibe"
METHOD_A = "AvibeTests/DirectPathAppTests/testAnAutomaticLoadThatMeetsAHeldGateIsMadeOnceWhenTheGateOpens"
METHOD_B = "AvibeTests/DirectPathAppTests/testADropUnderDirectOnlyReopensTheInstanceOnceAndKeepsTheChoice"


def _proof_zip(source_sha: str, run_id: int, run_attempt: int, retried_method: str | None) -> bytes:
    payload: dict = {
        "schema_version": 1,
        "mode": "rc",
        "source_sha": source_sha,
        "run_id": str(run_id),
        "run_attempt": str(run_attempt),
        "passed_on_stall_retry": retried_method is not None,
        "stall_retry": (
            {
                "status": "passed_on_stall_retry",
                "method": retried_method,
                "first_round": {"exit": 65, "outcome": "Failed", "stalls": ["WebContent process took 38.1 s to launch"]},
                "retry": {"exit": 0, "outcome": "Passed"},
            }
            if retried_method
            else None
        ),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("candidate-proof.json", json.dumps(payload))
    return buf.getvalue()


class FakeLedgerApi:
    def __init__(self, runs: list[dict], artifacts: dict[int, list[dict]], zips: dict[int, bytes], *, fail_runs: bool = False):
        self.runs = runs
        self.artifacts = artifacts
        self.zips = zips
        self.fail_runs = fail_runs

    def get(self, path: str, *, query: dict | None = None):
        if path == "actions/workflows/ios-gate.yml/runs":
            if self.fail_runs:
                raise RuntimeError("HTTP 503")
            return {"total_count": len(self.runs), "workflow_runs": self.runs}
        if path.startswith("actions/runs/") and path.endswith("/artifacts"):
            run_id = int(path.split("/")[2])
            arts = self.artifacts.get(run_id, [])
            return {"total_count": len(arts), "artifacts": arts}
        raise AssertionError(f"Unexpected GET {path}")

    def get_bytes(self, path: str, *, query: dict | None = None) -> bytes:
        art_id = int(path.split("/")[2])
        return self.zips[art_id]


def _run(run_id: int, sha: str, *, attempt: int = 1, conclusion: str = "success", at: str = "2026-12-03T10:00:00Z") -> dict:
    return {
        "id": run_id,
        "run_attempt": attempt,
        "path": ".github/workflows/ios-gate.yml",
        "head_branch": "master",
        "head_sha": sha,
        "event": "workflow_dispatch",
        "display_title": f"ios-gate rc {sha}",
        "status": "completed",
        "conclusion": conclusion,
        "created_at": at,
        "updated_at": at,
    }


def test_same_candidate_sha_across_attempts_and_redispaches_never_counts_as_two_candidates() -> None:
    """Re-running attempt 2 or re-dispatching the same SHA collapses into ONE distinct candidate."""
    sha1 = "1" * 40
    api = FakeLedgerApi(
        runs=[
            _run(101, sha1, attempt=1, at="2026-12-03T08:00:00Z"),
            _run(101, sha1, attempt=2, at="2026-12-03T08:30:00Z"),
            _run(102, sha1, attempt=1, at="2026-12-03T09:00:00Z"),
        ],
        artifacts={
            101: [
                {"id": 1, "name": "ios-gate-rc-proof-1", "expired": False},
                {"id": 2, "name": "ios-gate-rc-proof-2", "expired": False},
            ],
            102: [{"id": 3, "name": "ios-gate-rc-proof-1", "expired": False}],
        },
        zips={
            1: _proof_zip(sha1, 101, 1, METHOD_A),
            2: _proof_zip(sha1, 101, 2, METHOD_A),
            3: _proof_zip(sha1, 102, 1, METHOD_A),
        },
    )
    candidates, err = ledger.collect_distinct_candidates(api)
    assert err is None
    doc = ledger.build_ledger(candidates, repository=REPO)
    assert doc["distinct_candidate_count"] == 1
    assert doc["flagged_recurrences"] == []
    # Single candidate has no prior distinct candidate -> explicitly unknown, NEVER no_consecutive_recurrence.
    assert doc["candidates"][0]["recurrence"]["recurrence_status"] == "unknown_no_prior_candidate"
    assert len(doc["candidates"][0]["observed_runs"]) == 3


def test_two_consecutive_distinct_candidates_same_method_flags_red_to_ios_lead(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two consecutive distinct SHAs retrying the exact same method flag red -> ses3eqbd6mtfe."""
    sha1, sha2 = "1" * 40, "2" * 40
    api = FakeLedgerApi(
        runs=[
            _run(201, sha1, attempt=1, at="2026-12-03T08:00:00Z"),
            _run(202, sha2, attempt=1, at="2026-12-03T09:00:00Z"),
        ],
        artifacts={
            201: [{"id": 11, "name": "ios-gate-rc-proof-1", "expired": False}],
            202: [{"id": 12, "name": "ios-gate-rc-proof-1", "expired": False}],
        },
        zips={
            11: _proof_zip(sha1, 201, 1, METHOD_A),
            12: _proof_zip(sha2, 202, 1, METHOD_A),
        },
    )
    candidates, err = ledger.collect_distinct_candidates(api)
    assert err is None
    doc = ledger.build_ledger(candidates, repository=REPO)
    assert doc["distinct_candidate_count"] == 2
    assert len(doc["flagged_recurrences"]) == 1
    flag = doc["flagged_recurrences"][0]
    assert flag["method"] == METHOD_A
    assert flag["previous_candidate_sha"] == sha1
    assert flag["current_candidate_sha"] == sha2
    assert flag["escalate_to"] == "ses3eqbd6mtfe"

    md = ledger.format_markdown(doc)
    assert "RED FLAG" in md
    assert "ses3eqbd6mtfe" in md
    assert METHOD_A in md
    assert "retention `90 days`" in md

    from scripts import ci_release_backstop as backstop
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api)
    assert ledger.main(["--repo", REPO, "--token", "tok", "--fail-on-flagged"]) == 2
    out = capsys.readouterr().out
    assert "ses3eqbd6mtfe" in out


def test_different_method_or_clean_predecessor_is_no_consecutive_recurrence() -> None:
    sha1, sha2, sha3 = "1" * 40, "2" * 40, "3" * 40
    api = FakeLedgerApi(
        runs=[
            _run(301, sha1, at="2026-12-03T07:00:00Z"),
            _run(302, sha2, at="2026-12-03T08:00:00Z"),
            _run(303, sha3, at="2026-12-03T09:00:00Z"),
        ],
        artifacts={
            301: [{"id": 21, "name": "ios-gate-rc-proof-1", "expired": False}],
            302: [{"id": 22, "name": "ios-gate-rc-proof-1", "expired": False}],
            303: [{"id": 23, "name": "ios-gate-rc-proof-1", "expired": False}],
        },
        zips={
            21: _proof_zip(sha1, 301, 1, None),
            22: _proof_zip(sha2, 302, 1, METHOD_A),
            23: _proof_zip(sha3, 303, 1, METHOD_B),
        },
    )
    candidates, _ = ledger.collect_distinct_candidates(api)
    doc = ledger.build_ledger(candidates, repository=REPO)
    assert doc["flagged_recurrences"] == []
    assert [c["recurrence"]["recurrence_status"] for c in doc["candidates"]] == [
        "not_applicable",
        "no_consecutive_recurrence",
        "no_consecutive_recurrence",
    ]


@pytest.mark.parametrize("gap_kind", ["expired", "missing-artifact", "api-error"])
def test_missing_or_expired_prior_history_is_marked_unknown_never_no_recurrence(gap_kind: str) -> None:
    """Missing/expired previous proof or API failure must NEVER be reported as no_consecutive_recurrence."""
    sha1, sha2 = "1" * 40, "2" * 40
    if gap_kind == "api-error":
        api = FakeLedgerApi(runs=[], artifacts={}, zips={}, fail_runs=True)
        candidates, err = ledger.collect_distinct_candidates(api)
        assert err is not None
        rec = ledger.evaluate_recurrence(
            candidates, current_sha=sha2, current_retried_method=METHOD_A, history_error=err,
        )
        assert rec["recurrence_status"] == "unknown_prior_history_missing"
        assert rec["flagged"] is False
        assert "HTTP 503" in (rec["unknown_reason"] or "")
        return

    arts_1 = (
        [{"id": 31, "name": "ios-gate-rc-proof-1", "expired": True}]
        if gap_kind == "expired"
        else []
    )
    api = FakeLedgerApi(
        runs=[
            _run(401, sha1, at="2026-12-03T08:00:00Z"),
            _run(402, sha2, at="2026-12-03T09:00:00Z"),
        ],
        artifacts={
            401: arts_1,
            402: [{"id": 32, "name": "ios-gate-rc-proof-1", "expired": False}],
        },
        zips={32: _proof_zip(sha2, 402, 1, METHOD_A)},
    )
    candidates, err = ledger.collect_distinct_candidates(api)
    assert err is None
    doc = ledger.build_ledger(candidates, repository=REPO)
    assert doc["history_complete"] is False
    assert doc["flagged_recurrences"] == []
    rec2 = doc["candidates"][1]["recurrence"]
    assert rec2["recurrence_status"] == "unknown_prior_history_missing"
    assert rec2["previous_candidate_sha"] == sha1
    assert rec2["unknown_reason"]
    md = ledger.format_markdown(doc)
    assert "Unknown / Missing History" in md


def test_ledger_does_not_expand_pr_or_write_permissions() -> None:
    """PR workflows remain unchanged; ios-gate.yml stays strictly read-only."""
    ios_gate = yaml.safe_load((ROOT / ".github/workflows/ios-gate.yml").read_text(encoding="utf-8"))
    assert ios_gate["permissions"] == {"contents": "read"}
    assert ios_gate["jobs"]["ios-gate-verdict"]["permissions"] == {"actions": "read", "contents": "read"}
    for job_name, job in ios_gate["jobs"].items():
        perms = job.get("permissions") or {}
        assert all(v == "read" for v in perms.values()), (job_name, perms)

    opt_pr = yaml.safe_load((ROOT / ".github/workflows/ios-optional-pr.yml").read_text(encoding="utf-8"))
    assert opt_pr["permissions"] == {"contents": "read"}
    for job_name, job in opt_pr["jobs"].items():
        assert "permissions" not in job, job_name


def test_verdict_ledger_snapshot_orders_current_candidate_last_and_supersedes_same_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live verdict stamps current candidate, places it last, and supersedes older same-SHA runs."""
    from ios.scripts import method_gate as gate
    from scripts import ci_release_backstop as backstop

    sha0, sha1, sha2 = "0" * 40, "1" * 40, "2" * 40
    api = FakeLedgerApi(
        runs=[
            _run(500, sha0, attempt=1, at="2026-12-03T07:00:00Z"),
            _run(501, sha1, attempt=1, at="2026-12-03T08:00:00Z"),
            # Earlier passing dispatch of current sha2 that was clean; current run 502 must supersede it.
            _run(502, sha2, attempt=1, at="2026-12-03T09:00:00Z"),
        ],
        artifacts={
            500: [{"id": 50, "name": "ios-gate-rc-proof-1", "expired": False}],
            501: [{"id": 51, "name": "ios-gate-rc-proof-1", "expired": False}],
            502: [{"id": 52, "name": "ios-gate-rc-proof-1", "expired": False}],
        },
        zips={
            50: _proof_zip(sha0, 500, 1, None),
            51: _proof_zip(sha1, 501, 1, METHOD_A),
            52: _proof_zip(sha2, 502, 1, None),
        },
    )
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api)
    monkeypatch.setenv("GH_TOKEN", "tok")

    ident = {
        "repository": REPO,
        "source_sha": sha2,
        "workflow_sha": sha2,
        "run": "503",
        "attempt": "1",
    }
    stall_payload = {"status": "passed_on_stall_retry", "method": METHOD_A}
    entry, doc = gate._build_rc_ledger_snapshot(ident=ident, stall_retry_payload=stall_payload, temp=tmp_path)

    # Chronological order must place sha2 LAST, matching stall_ledger_entry and flagging recurrence.
    assert [c["source_sha"] for c in doc["candidates"]] == [sha0, sha1, sha2]
    newest = doc["candidates"][-1]
    assert newest["completed_at"].endswith("Z") and len(newest["completed_at"]) == 20
    assert newest["latest_run_id"] == 503
    assert newest["retried_method"] == METHOD_A
    assert len(newest["observed_runs"]) == 2
    assert newest["recurrence"]["recurrence_status"] == "consecutive_recurrence_flagged"
    assert newest["recurrence"]["flagged"] is True
    assert entry["recurrence_status"] == "consecutive_recurrence_flagged"
    assert entry["flagged"] is True
    assert entry["escalate_to"] == "ses3eqbd6mtfe"
    assert len(doc["flagged_recurrences"]) == 1
    assert doc["flagged_recurrences"][0]["current_candidate_sha"] == sha2
    assert doc["flagged_recurrences"][0]["previous_candidate_sha"] == sha1
