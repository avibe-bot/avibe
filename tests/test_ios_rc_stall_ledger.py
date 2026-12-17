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
    def __init__(
        self,
        runs: list[dict],
        artifacts: dict[int, list[dict]],
        zips: dict[int, bytes],
        *,
        fail_runs: bool = False,
        runs_by_id: dict[int, dict] | None = None,
        jobs: dict[tuple[int, int], list[dict]] | None = None,
    ):
        self.calls: list[str] = []
        self.runs = runs
        self.artifacts = artifacts
        self.zips = zips
        self.fail_runs = fail_runs
        self.runs_by_id = dict(runs_by_id or {})
        self.jobs = dict(jobs or {})
        for r in runs:
            self.runs_by_id.setdefault(r["id"], r)

    def get(self, path: str, *, query: dict | None = None):
        self.calls.append(path)
        if path == "actions/workflows/ios-gate.yml/runs":
            if self.fail_runs:
                raise RuntimeError("HTTP 503")
            rows = [r for r in self.runs if not (query or {}).get("event") or r["event"] == query["event"]]
            page_size = query["per_page"]
            start = (query["page"] - 1) * page_size
            return {"total_count": len(rows), "workflow_runs": rows[start:start + page_size]}
        if path.startswith("actions/runs/") and path.endswith("/artifacts"):
            run_id = int(path.split("/")[2])
            arts = self.artifacts.get(run_id, [])
            return {"total_count": len(arts), "artifacts": arts}
        if path.startswith("actions/runs/") and path.endswith("/jobs"):
            parts = path.split("/")
            run_id, att = int(parts[2]), int(parts[4])
            items = self.jobs.get((run_id, att), [])
            return {"total_count": len(items), "jobs": items}
        if path.startswith("actions/runs/") and path.count("/") == 2:
            run_id = int(path.split("/")[2])
            if run_id not in self.runs_by_id:
                raise RuntimeError(f"HTTP 404 run {run_id}")
            return self.runs_by_id[run_id]
        raise AssertionError(f"Unexpected GET {path}")

    def get_bytes(self, path: str, *, query: dict | None = None) -> bytes:
        self.calls.append(path)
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


@pytest.mark.parametrize(("yielded", "count"), [(False, 250), (True, 17), (True, 250)])
@pytest.mark.parametrize("predecessor", ["before-gap", "after-gap", "missing"])
def test_push_burst_only_breaks_recurrence_if_gap_can_hide_predecessor(yielded, count, predecessor) -> None:
    sha, current = "a" * 40, "b" * 40
    burst = [
        {**_run(i, f"{i:040x}", conclusion="success" if yielded else "cancelled"), "event": "push"}
        for i in range(100 + count, 100, -1)
    ]
    runs = list(burst)
    if predecessor != "missing":
        day = "04" if predecessor == "after-gap" else "02"
        runs.append(_run(100, sha, at=f"2026-12-{day}T08:00:00Z"))
    api = FakeLedgerApi(
        runs=runs,
        artifacts={100: [{"id": 500, "name": "ios-gate-rc-proof-1"}]},
        zips={500: _proof_zip(sha, 100, 1, METHOD_A)},
        jobs={(run["id"], 1): [
            {"name": name, "status": "completed", "conclusion": "success" if name == "prepare" else "skipped"}
            for name in ("prepare", "gate-build", "gate-shard", "ios-gate-verdict")
        ] for run in burst if yielded},
    )
    candidates, err = ledger.collect_distinct_candidates(api, current_source_sha=current, limit=10)
    assert [c["source_sha"] for c in candidates] == ([] if predecessor == "missing" else [sha])
    probes = [p for p in api.calls if p.startswith("actions/runs/")]
    assert len(probes) == (32 if yielded else 0) + int(predecessor != "missing")
    for method in (METHOD_A, METHOD_B):
        result = ledger.evaluate_recurrence(candidates, current_sha=current, current_retried_method=method,
                                            history_error=err)
        if predecessor == "after-gap":
            assert err is None
            assert result["previous_candidate_sha"] == sha
            assert result["flagged"] is (method == METHOD_A)
            assert result["recurrence_status"] == (
                "consecutive_recurrence_flagged" if method == METHOD_A else "no_consecutive_recurrence"
            )
        else:
            assert err and "push" in err and "truncated" in err
            assert not result["flagged"] and result["recurrence_status"] == "unknown_prior_history_missing"


def test_ledger_stops_at_latest_distinct_candidates_but_retains_current_sha_and_all_their_retries() -> None:
    # A later yield on an old dispatch must not move that candidate to the front.
    a, b, current = "a" * 40, "b" * 40, "c" * 40
    runs = [
        {**_run(400, "d" * 40), "event": "push"},
        {**_run(300, b), "event": "push"}, _run(250, a), _run(200, a),
        *[_run(i, f"{i:040x}") for i in range(180, 100, -1)],
        _run(50, "d" * 40), _run(25, current),
    ]
    api = FakeLedgerApi(
        runs=runs,
        artifacts={r["id"]: [{"id": r["id"], "name": "ios-gate-rc-proof-1"}] for r in runs[1:]},
        zips={i: _proof_zip(sha, i, 1, retry) for i, sha, retry in [
            (25, current, METHOD_B), (50, "d" * 40, None), (200, a, METHOD_A), (250, a, None), (300, b, METHOD_A),
        ]},
        jobs={(400, 1): [
            {"name": name, "status": "completed", "conclusion": "success" if name == "prepare" else "skipped"}
            for name in ("prepare", "gate-build", "gate-shard", "ios-gate-verdict")
        ]},
    )
    candidates, err = ledger.collect_distinct_candidates(api, current_source_sha=current, limit=2)
    assert err is None
    assert [c["source_sha"] for c in candidates] == [current, a, b]
    assert candidates[1]["retried_methods"] == [METHOD_A]
    assert candidates[0]["retried_methods"] == [METHOD_B]
    assert len([p for p in api.calls if p.startswith("actions/runs/")]) == 7
    assert len([p for p in api.calls if p.endswith("/zip")]) == 5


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
    assert opt_pr["jobs"]["ios-optional-pr-verdict"]["permissions"] == {"actions": "read", "contents": "read"}
    assert opt_pr["jobs"]["design-frames"]["permissions"] == {"contents": "read"}
    for job_name, job in opt_pr["jobs"].items():
        if job_name in {"ios-optional-pr-verdict", "design-frames"}:
            continue
        assert "permissions" not in job, job_name
    for job_name, job in opt_pr["jobs"].items():
        perms = job.get("permissions") or {}
        assert all(v == "read" for v in perms.values()), (job_name, perms)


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


def test_later_clean_run_on_same_sha_never_erases_earlier_stall_retry_recurrence() -> None:
    """P2: A:101 retries X -> A:102 clean -> B retries X MUST still flag consecutive recurrence."""
    sha_a, sha_b = "a" * 40, "b" * 40
    api = FakeLedgerApi(
        runs=[
            _run(101, sha_a, attempt=1, at="2026-12-03T08:00:00Z"),
            _run(102, sha_a, attempt=1, at="2026-12-03T09:00:00Z"),
            _run(103, sha_b, attempt=1, at="2026-12-03T10:00:00Z"),
        ],
        artifacts={
            101: [{"id": 1011, "name": "ios-gate-rc-proof-1", "expired": False}],
            102: [{"id": 1021, "name": "ios-gate-rc-proof-1", "expired": False}],
            103: [{"id": 1031, "name": "ios-gate-rc-proof-1", "expired": False}],
        },
        zips={
            1011: _proof_zip(sha_a, 101, 1, METHOD_A),
            1021: _proof_zip(sha_a, 102, 1, None),
            1031: _proof_zip(sha_b, 103, 1, METHOD_A),
        },
    )
    candidates, err = ledger.collect_distinct_candidates(api)
    assert err is None
    doc = ledger.build_ledger(candidates, repository=REPO)

    assert doc["distinct_candidate_count"] == 2
    entry_a, entry_b = doc["candidates"]
    assert entry_a["source_sha"] == sha_a
    assert entry_a["verdict_outcome"] == "passed_on_stall_retry"
    assert entry_a["retried_methods"] == [METHOD_A]
    assert entry_a["recurrence"]["flagged"] is False  # Same SHA never self-flags!

    assert entry_b["source_sha"] == sha_b
    assert entry_b["recurrence"]["recurrence_status"] == "consecutive_recurrence_flagged"
    assert entry_b["recurrence"]["flagged"] is True
    assert entry_b["recurrence"]["flagged_method"] == METHOD_A
    assert entry_b["recurrence"]["escalate_to"] == "ses3eqbd6mtfe"
    assert entry_b["recurrence"]["previous_candidate_sha"] == sha_a


def test_same_run_earlier_attempt_retry_survives_later_clean_attempt() -> None:
    """P2: A:101 attempt 1 retries X -> A:101 attempt 2 clean -> B retries X MUST flag recurrence."""
    sha_a, sha_b = "a" * 40, "b" * 40
    api = FakeLedgerApi(
        runs=[
            _run(101, sha_a, attempt=2, at="2026-12-03T08:00:00Z"),
            _run(102, sha_b, attempt=1, at="2026-12-03T10:00:00Z"),
        ],
        artifacts={
            101: [
                {"id": 1011, "name": "ios-gate-rc-proof-1", "expired": False},
                {"id": 1012, "name": "ios-gate-rc-proof-2", "expired": False},
            ],
            102: [{"id": 1021, "name": "ios-gate-rc-proof-1", "expired": False}],
        },
        zips={
            1011: _proof_zip(sha_a, 101, 1, METHOD_A),
            1012: _proof_zip(sha_a, 101, 2, None),
            1021: _proof_zip(sha_b, 102, 1, METHOD_A),
        },
    )
    candidates, err = ledger.collect_distinct_candidates(api)
    assert err is None
    doc = ledger.build_ledger(candidates, repository=REPO)

    assert doc["distinct_candidate_count"] == 2
    assert doc["candidates"][0]["retried_methods"] == [METHOD_A]
    assert doc["candidates"][0]["verdict_outcome"] == "passed_on_stall_retry"
    rec_b = doc["candidates"][1]["recurrence"]
    assert rec_b["recurrence_status"] == "consecutive_recurrence_flagged"
    assert rec_b["flagged"] is True
    assert rec_b["escalate_to"] == "ses3eqbd6mtfe"


@pytest.mark.parametrize("gap_mode", ["earlier-run-expired", "earlier-attempt-expired"])
def test_earlier_passing_run_or_attempt_missing_proof_marks_unknown_not_clean(gap_mode: str) -> None:
    """P2: if an earlier passing run/attempt proof on SHA A expired while A's latest pass is clean, B retrying X is UNKNOWN."""
    sha_a, sha_b = "a" * 40, "b" * 40
    if gap_mode == "earlier-run-expired":
        runs = [
            _run(201, sha_a, attempt=1, at="2026-12-03T08:00:00Z"),
            _run(202, sha_a, attempt=1, at="2026-12-03T09:00:00Z"),
            _run(203, sha_b, attempt=1, at="2026-12-03T10:00:00Z"),
        ]
        artifacts = {
            201: [{"id": 2011, "name": "ios-gate-rc-proof-1", "expired": True}],
            202: [{"id": 2021, "name": "ios-gate-rc-proof-1", "expired": False}],
            203: [{"id": 2031, "name": "ios-gate-rc-proof-1", "expired": False}],
        }
        zips = {
            2021: _proof_zip(sha_a, 202, 1, None),
            2031: _proof_zip(sha_b, 203, 1, METHOD_A),
        }
    else:
        runs = [
            _run(201, sha_a, attempt=2, at="2026-12-03T08:00:00Z"),
            _run(203, sha_b, attempt=1, at="2026-12-03T10:00:00Z"),
        ]
        artifacts = {
            201: [
                {"id": 2011, "name": "ios-gate-rc-proof-1", "expired": True},
                {"id": 2012, "name": "ios-gate-rc-proof-2", "expired": False},
            ],
            203: [{"id": 2031, "name": "ios-gate-rc-proof-1", "expired": False}],
        }
        zips = {
            2012: _proof_zip(sha_a, 201, 2, None),
            2031: _proof_zip(sha_b, 203, 1, METHOD_A),
        }

    api = FakeLedgerApi(runs=runs, artifacts=artifacts, zips=zips)
    candidates, err = ledger.collect_distinct_candidates(api)
    assert err is None
    doc = ledger.build_ledger(candidates, repository=REPO)

    assert doc["candidates"][0]["proof_readable"] is False
    rec_b = doc["candidates"][1]["recurrence"]
    assert rec_b["recurrence_status"] == "unknown_prior_history_missing"
    assert rec_b["flagged"] is False
    assert rec_b["previous_candidate_sha"] == sha_a


def test_same_sha_multiple_runs_and_attempts_never_manufacture_self_recurrence() -> None:
    """P2: repeating retries on the same SHA across runs and attempts still collapses to 1 candidate with zero self-flagging."""
    sha_a = "a" * 40
    api = FakeLedgerApi(
        runs=[
            _run(301, sha_a, attempt=2, at="2026-12-03T08:00:00Z"),
            _run(302, sha_a, attempt=1, at="2026-12-03T09:00:00Z"),
        ],
        artifacts={
            301: [
                {"id": 3011, "name": "ios-gate-rc-proof-1", "expired": False},
                {"id": 3012, "name": "ios-gate-rc-proof-2", "expired": False},
            ],
            302: [{"id": 3021, "name": "ios-gate-rc-proof-1", "expired": False}],
        },
        zips={
            3011: _proof_zip(sha_a, 301, 1, METHOD_A),
            3012: _proof_zip(sha_a, 301, 2, METHOD_A),
            3021: _proof_zip(sha_a, 302, 1, METHOD_A),
        },
    )
    candidates, err = ledger.collect_distinct_candidates(api)
    assert err is None
    doc = ledger.build_ledger(candidates, repository=REPO)

    assert doc["distinct_candidate_count"] == 1
    assert doc["flagged_recurrences"] == []
    assert doc["candidates"][0]["retried_methods"] == [METHOD_A]
    assert doc["candidates"][0]["recurrence"]["recurrence_status"] == "unknown_no_prior_candidate"
    assert doc["candidates"][0]["recurrence"]["flagged"] is False


def test_live_verdict_rerun_recovers_earlier_attempt_when_active_run_is_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2: A:attempt1 retries X -> A:attempt2 in_progress & clean retains X in A's ledger -> next B retrying X flags red."""
    from ios.scripts import method_gate as gate
    from scripts import ci_release_backstop as backstop

    sha_a, sha_b = "a" * 40, "b" * 40
    in_progress_a = {
        **_run(601, sha_a, attempt=2, conclusion="", at="2026-12-03T08:00:00Z"),
        "status": "in_progress",
        "conclusion": None,
    }
    # GitHub's status=completed query excludes run 601 because attempt 2 is still in_progress.
    api_live_a = FakeLedgerApi(
        runs=[],
        runs_by_id={601: in_progress_a},
        artifacts={
            601: [{"id": 6011, "name": "ios-gate-rc-proof-1", "expired": False}],
        },
        zips={
            6011: _proof_zip(sha_a, 601, 1, METHOD_A),
        },
    )
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api_live_a)
    monkeypatch.setenv("GH_TOKEN", "tok")

    ident_a = {
        "repository": REPO,
        "source_sha": sha_a,
        "workflow_sha": sha_a,
        "run": "601",
        "attempt": "2",
    }
    entry_a, doc_a = gate._build_rc_ledger_snapshot(ident=ident_a, stall_retry_payload=None, temp=tmp_path)

    # A's attempt 2 is clean, yet A's ledger MUST retain attempt 1's retried METHOD_A.
    assert doc_a["distinct_candidate_count"] == 1
    assert doc_a["candidates"][0]["source_sha"] == sha_a
    assert doc_a["candidates"][0]["verdict_outcome"] == "passed_on_stall_retry"
    assert doc_a["candidates"][0]["retried_methods"] == [METHOD_A]
    assert entry_a["retried_methods"] == [METHOD_A]
    assert entry_a["flagged"] is False

    # Now A finishes attempt 2 (clean), and next distinct candidate B (run 602) retries METHOD_A -> MUST FLAG RED.
    api_live_b = FakeLedgerApi(
        runs=[_run(601, sha_a, attempt=2, at="2026-12-03T08:00:00Z")],
        artifacts={
            601: [
                {"id": 6011, "name": "ios-gate-rc-proof-1", "expired": False},
                {"id": 6012, "name": "ios-gate-rc-proof-2", "expired": False},
            ],
        },
        zips={
            6011: _proof_zip(sha_a, 601, 1, METHOD_A),
            6012: _proof_zip(sha_a, 601, 2, None),
        },
    )
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api_live_b)
    b_dir = tmp_path / "b"
    b_dir.mkdir()
    ident_b = {
        "repository": REPO,
        "source_sha": sha_b,
        "workflow_sha": sha_b,
        "run": "602",
        "attempt": "1",
    }
    entry_b, doc_b = gate._build_rc_ledger_snapshot(
        ident=ident_b,
        stall_retry_payload={"status": "passed_on_stall_retry", "method": METHOD_A},
        temp=b_dir,
    )
    assert doc_b["distinct_candidate_count"] == 2
    assert doc_b["candidates"][0]["retried_methods"] == [METHOD_A]
    assert entry_b["recurrence_status"] == "consecutive_recurrence_flagged"
    assert entry_b["flagged"] is True
    assert entry_b["flagged_method"] == METHOD_A
    assert entry_b["escalate_to"] == "ses3eqbd6mtfe"

    # Negative identity check on active run: mismatched display_title fails closed (proof_readable=False).
    bad_active = {**in_progress_a, "id": 604, "display_title": f"ios-gate rc {'f' * 40}"}
    api_bad = FakeLedgerApi(runs=[], runs_by_id={604: bad_active}, artifacts={604: []}, zips={})
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api_bad)
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    _e_bad, doc_bad = gate._build_rc_ledger_snapshot(
        ident={**ident_a, "run": "604"},
        stall_retry_payload=None,
        temp=bad_dir,
    )
    assert doc_bad["candidates"][-1]["proof_readable"] is False
    assert "identity verification" in (doc_bad["candidates"][-1]["proof_error"] or "")

    # When attempt 1 of run 603 failed (no ios-gate-rc-proof-1 uploaded), attempt 2 clean stays clean_first_round.
    in_progress_603 = {**in_progress_a, "id": 603}
    api_clean = FakeLedgerApi(
        runs=[],
        runs_by_id={603: in_progress_603},
        artifacts={603: []},
        zips={},
    )
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api_clean)
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    entry_clean, doc_clean = gate._build_rc_ledger_snapshot(
        ident={**ident_a, "run": "603"},
        stall_retry_payload=None,
        temp=clean_dir,
    )
    assert doc_clean["candidates"][-1]["verdict_outcome"] == "clean_first_round"
    assert doc_clean["candidates"][-1]["retried_methods"] == []
    assert doc_clean["candidates"][-1]["proof_readable"] is True
    assert entry_clean["flagged"] is False


def test_current_candidate_unreadable_earlier_proof_returns_unknown_unless_overlap_proven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3: A readable retries X; B has an earlier passing run with unreadable proof + current retries Y -> unknown;
    same unreadable earlier run + current retries X -> proven overlap STILL flags consecutive_recurrence_flagged."""
    from ios.scripts import method_gate as gate
    from scripts import ci_release_backstop as backstop

    sha_a, sha_b = "a" * 40, "b" * 40
    api = FakeLedgerApi(
        runs=[
            _run(701, sha_a, attempt=1, at="2026-12-03T08:00:00Z"),
            # B's earlier passing run 702 has an expired proof artifact.
            _run(702, sha_b, attempt=1, at="2026-12-03T09:00:00Z"),
        ],
        artifacts={
            701: [{"id": 7011, "name": "ios-gate-rc-proof-1", "expired": False}],
            702: [{"id": 7021, "name": "ios-gate-rc-proof-1", "expired": True}],
        },
        zips={
            7011: _proof_zip(sha_a, 701, 1, METHOD_A),
        },
    )
    monkeypatch.setattr(backstop, "GitHubApi", lambda repo, token: api)
    monkeypatch.setenv("GH_TOKEN", "tok")

    ident_b = {
        "repository": REPO,
        "source_sha": sha_b,
        "workflow_sha": sha_b,
        "run": "703",
        "attempt": "1",
    }

    # Case 1: B retries Y (METHOD_B != METHOD_A) while B's earlier run 702 proof is unreadable -> UNKNOWN (never no_consecutive_recurrence).
    dir_y = tmp_path / "retry_y"
    dir_y.mkdir()
    entry_y, doc_y = gate._build_rc_ledger_snapshot(
        ident=ident_b,
        stall_retry_payload={"status": "passed_on_stall_retry", "method": METHOD_B},
        temp=dir_y,
    )
    assert entry_y["recurrence_status"] == "unknown_current_history_incomplete"
    assert entry_y["flagged"] is False
    assert "expired" in (entry_y["unknown_reason"] or "")
    assert doc_y["candidates"][-1]["proof_readable"] is False
    assert doc_y["candidates"][-1]["recurrence"]["recurrence_status"] == "unknown_current_history_incomplete"

    # Case 2: B retries X (METHOD_A == A's METHOD_A) with the same unreadable earlier run 702 -> proven overlap STILL flags RED.
    dir_x = tmp_path / "retry_x"
    dir_x.mkdir()
    entry_x, doc_x = gate._build_rc_ledger_snapshot(
        ident=ident_b,
        stall_retry_payload={"status": "passed_on_stall_retry", "method": METHOD_A},
        temp=dir_x,
    )
    assert entry_x["recurrence_status"] == "consecutive_recurrence_flagged"
    assert entry_x["flagged"] is True
    assert entry_x["flagged_method"] == METHOD_A
    assert entry_x["escalate_to"] == "ses3eqbd6mtfe"
    assert doc_x["candidates"][-1]["recurrence"]["recurrence_status"] == "consecutive_recurrence_flagged"


def test_ledger_reads_v2_multi_method_retries_flags_2_consecutive_candidates_and_ignores_drill_runs() -> None:
    """v2 in_shard_retry + shard_rerun collapse by distinct SHA, flag 2 consecutive candidates, and ignore drill runs."""
    sha_a, sha_b, sha_drill = "1" * 40, "2" * 40, "3" * 40

    def _v2_zip(sha: str, run_id: int, attempt: int, records: list[dict], *, publishable: bool = True) -> bytes:
        payload = {
            "schema_version": 2,
            "publishable_rc_proof": publishable,
            "mode": "rc" if publishable else "rc-drill",
            "source_sha": sha,
            "run_id": str(run_id),
            "run_attempt": str(attempt),
            "retried_methods": sorted({r["method"] for r in records}),
            "retry_records": records,
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("candidate-proof.json", json.dumps(payload))
        return buf.getvalue()

    rec_a1 = {
        "kind": "in_shard_retry",
        "method": METHOD_A,
        "first_pass": {"first_failure_reason": "XCTAssertTrue failed"},
    }
    rec_a2 = {
        "kind": "shard_rerun",
        "method": METHOD_B,
        "first_failure_reason": "attempt-1 timeout",
    }
    rec_b1 = {
        "kind": "in_shard_retry",
        "method": METHOD_A,
        "first_pass": {"first_failure_reason": "second consecutive failure"},
    }

    drill_run = {
        "id": 903,
        "path": ".github/workflows/ios-gate.yml",
        "head_branch": "master",
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 2,
        "head_sha": sha_drill,
        "display_title": f"ios-gate drill {sha_drill}",
        "created_at": "2026-12-04T10:30:00Z",
        "updated_at": "2026-12-04T10:35:00Z",
    }
    api = FakeLedgerApi(
        runs=[
            {**_run(901, sha_a, attempt=2, at="2026-12-04T08:00:00Z"), "event": "push"},
            # Same-SHA redispatch on sha_a that is clean must NOT erase sha_a's earlier retries or count as 2nd candidate!
            _run(902, sha_a, attempt=1, at="2026-12-04T09:00:00Z"),
            drill_run,
            {**_run(905, "4" * 40, at="2026-12-04T10:00:00Z"), "event": "push"},
            {**_run(906, "5" * 40), "event": "push", "head_sha": sha_drill},
            _run(904, sha_b, attempt=1, at="2026-12-04T11:00:00Z"),
        ],
        jobs={(905, 1): [
            {"name": name, "status": "completed", "conclusion": "success" if name == "prepare" else "skipped"}
            for name in ("prepare", "gate-build", "gate-shard", "ios-gate-verdict")
        ]},
        artifacts={
            901: [{"id": 9011, "name": "ios-gate-rc-proof-2", "expired": False}],
            902: [{"id": 9021, "name": "ios-gate-rc-proof-1", "expired": False}],
            903: [{"id": 9031, "name": "ios-gate-rc-proof-2", "expired": False}],
            904: [{"id": 9041, "name": "ios-gate-rc-proof-1", "expired": False}],
        },
        zips={
            9011: _v2_zip(sha_a, 901, 2, [rec_a1, rec_a2]),
            9021: _v2_zip(sha_a, 902, 1, []),
            9031: _v2_zip(sha_drill, 903, 2, [rec_b1], publishable=False),
            9041: _v2_zip(sha_b, 904, 1, [rec_b1]),
        },
    )
    candidates, err = ledger.collect_distinct_candidates(api)
    assert err is None
    assert [c["source_sha"] for c in candidates] == [sha_a, sha_b]
    doc = ledger.build_ledger(candidates, repository=REPO)
    assert doc["distinct_candidate_count"] == 2
    assert doc["candidates"][0]["retried_methods"] == sorted([METHOD_A, METHOD_B])
    assert doc["candidates"][1]["recurrence"]["flagged"] is True
    assert doc["candidates"][1]["recurrence"]["flagged_methods"] == [METHOD_A]
    md = ledger.format_markdown(doc)
    assert "before the 3rd candidate ships" in md
    assert sha_drill[:12] not in md


def test_ledger_preserves_unattributed_prior_shard_failure_and_same_sha_red_run_redispatch() -> None:
    """P1-1 & P2-2: unattributed shard reruns and same-SHA v2 red-run redispatches are never reset to clean_first_round."""
    sha_a, sha_b, sha_c = "4" * 40, "5" * 40, "6" * 40

    def _v2_proof(sha: str, run_id: int, attempt: int, *, unattributed: list[dict] | None = None) -> bytes:
        payload = {
            "schema_version": 2,
            "publishable_rc_proof": True,
            "mode": "rc",
            "source_sha": sha,
            "run_id": str(run_id),
            "run_attempt": str(attempt),
            "retried_methods": [],
            "retry_records": [],
            "unattributed_prior_failures": unattributed or [],
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("candidate-proof.json", json.dumps(payload))
        return buf.getvalue()

    def _v2_red_evidence_zip(method: str | None, *, include_build_attempt: bool = True) -> bytes:
        receipt: dict = {"index": 3, "identity": {"mode": "rc"}}
        if include_build_attempt:
            receipt["build_attempt"] = "1"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("receipt.json", json.dumps(receipt))
            if method is not None:
                target, cls, meth = method.split("/")
                zf.writestr(f"{target}.json", json.dumps({
                    "testNodes": [{
                        "nodeType": "Unit test bundle",
                        "name": target,
                        "children": [{"nodeType": "Test Case", "nodeIdentifier": f"{cls}/{meth}()", "result": "Failed"}],
                    }]
                }))
        return buf.getvalue()

    # sha_a: red v2 run 1001 failed METHOD_A, then clean redispatch run 1002 passed -> METHOD_A stays in sha_a!
    # sha_b: red v2 run 1003 failed METHOD_A, then clean redispatch run 1004 passed -> 2 consecutive candidates FLAG METHOD_A!
    # sha_c: attempt-1 shard hung without evidence, attempt-2 passed -> passed_on_shard_rerun_unattributed + unknown_unattributed_shard_rerun!
    # Also include a pre-v2 #4817 red run 1005 on sha_c (no build_attempt in receipt) to confirm #4817 runs stay excluded.
    api = FakeLedgerApi(
        runs=[
            _run(1001, sha_a, attempt=1, conclusion="failure", at="2026-12-04T08:00:00Z"),
            _run(1002, sha_a, attempt=1, conclusion="success", at="2026-12-04T08:30:00Z"),
            _run(1003, sha_b, attempt=1, conclusion="failure", at="2026-12-04T09:00:00Z"),
            _run(1004, sha_b, attempt=1, conclusion="success", at="2026-12-04T09:30:00Z"),
            _run(1005, sha_c, attempt=1, conclusion="failure", at="2026-12-04T10:00:00Z"),
            _run(1006, sha_c, attempt=2, conclusion="success", at="2026-12-04T10:30:00Z"),
        ],
        artifacts={
            1001: [{"id": 10013, "name": "ios-gate-evidence-1-3", "expired": False}],
            1002: [{"id": 10020, "name": "ios-gate-rc-proof-1", "expired": False}],
            1003: [{"id": 10033, "name": "ios-gate-evidence-1-3", "expired": False}],
            1004: [{"id": 10040, "name": "ios-gate-rc-proof-1", "expired": False}],
            1005: [{"id": 10053, "name": "ios-gate-evidence-1-3", "expired": False}],
            1006: [{"id": 10060, "name": "ios-gate-rc-proof-2", "expired": False}],
        },
        zips={
            10013: _v2_red_evidence_zip(METHOD_A, include_build_attempt=True),
            10020: _v2_proof(sha_a, 1002, 1),
            10033: _v2_red_evidence_zip(METHOD_A, include_build_attempt=True),
            10040: _v2_proof(sha_b, 1004, 1),
            10053: _v2_red_evidence_zip(METHOD_B, include_build_attempt=False),  # pre-v2 #4817 -> NOT counted!
            10060: _v2_proof(
                sha_c, 1006, 2,
                unattributed=[{
                    "kind": "shard_rerun_unattributed",
                    "shard_index": 1,
                    "first_failed_attempt": 1,
                    "recovered_attempt": 2,
                    "reason": "shard 1 attempt 1 timed out without evidence",
                }],
            ),
        },
    )
    candidates, err = ledger.collect_distinct_candidates(api)
    assert err is None
    doc = ledger.build_ledger(candidates, repository=REPO)
    by_sha = {c["source_sha"]: c for c in doc["candidates"]}
    assert by_sha[sha_a]["retried_methods"] == [METHOD_A]
    assert by_sha[sha_b]["retried_methods"] == [METHOD_A]
    assert by_sha[sha_b]["recurrence"]["flagged"] is True
    assert by_sha[sha_b]["recurrence"]["flagged_methods"] == [METHOD_A]
    # sha_c ignored pre-v2 METHOD_B, and kept unattributed shard rerun non-clean & unknown_*!
    assert by_sha[sha_c]["retried_methods"] == []
    assert by_sha[sha_c]["verdict_outcome"] == "passed_on_shard_rerun_unattributed"
    assert by_sha[sha_c]["recurrence"]["recurrence_status"] == "unknown_unattributed_shard_rerun"
    assert any(g["source_sha"] == sha_c for g in doc["unknown_gaps"])

    # If the previous distinct candidate had an unattributed shard/run failure and the next candidate
    # retries a named method, recurrence MUST be unknown_prior_unattributed_failure (never clean).
    next_rec = ledger.evaluate_recurrence(
        [by_sha[sha_c]],
        current_sha="7" * 40,
        current_retried_methods=[METHOD_A],
    )
    assert next_rec["recurrence_status"] == "unknown_prior_unattributed_failure"
    assert next_rec["flagged"] is False
    assert next_rec["previous_candidate_sha"] == sha_c
    assert "shard 1 attempt 1 timed out" in (next_rec["unknown_reason"] or "")

    # Multi-shard red run where shard 3 uploaded METHOD_A while shard 1 timed out without uploading evidence:
    # MUST keep BOTH METHOD_A AND an unattributed record so another method on the next candidate is unknown_*!
    sha_d, sha_e = "8" * 40, "9" * 40
    api_mixed_red = FakeLedgerApi(
        runs=[
            _run(1101, sha_d, attempt=1, conclusion="failure", at="2026-12-04T11:00:00Z"),
            _run(1102, sha_d, attempt=1, conclusion="success", at="2026-12-04T11:30:00Z"),
            _run(1103, sha_e, attempt=1, conclusion="success", at="2026-12-04T12:00:00Z"),
        ],
        artifacts={
            1101: [{"id": 11013, "name": "ios-gate-evidence-1-3", "expired": False}],
            1102: [{"id": 11020, "name": "ios-gate-rc-proof-1", "expired": False}],
            1103: [{"id": 11030, "name": "ios-gate-rc-proof-1", "expired": False}],
        },
        zips={
            11013: _v2_red_evidence_zip(METHOD_A, include_build_attempt=True),
            11020: _v2_proof(sha_d, 1102, 1),
            11030: _proof_zip(sha_e, 1103, 1, METHOD_B),
        },
        jobs={
            (1101, 1): [
                {"id": 1, "name": "gate-shard (0)", "conclusion": "success"},
                {"id": 2, "name": "gate-shard (1)", "conclusion": "timed_out"},
                {"id": 3, "name": "gate-shard (2)", "conclusion": "success"},
                {"id": 4, "name": "gate-shard (3)", "conclusion": "failure"},
            ],
        },
    )
    mixed_cands, mixed_err = ledger.collect_distinct_candidates(api_mixed_red)
    assert mixed_err is None
    mixed_doc = ledger.build_ledger(mixed_cands, repository=REPO)
    mixed_by_sha = {c["source_sha"]: c for c in mixed_doc["candidates"]}
    assert mixed_by_sha[sha_d]["retried_methods"] == [METHOD_A]
    assert len(mixed_by_sha[sha_d]["unattributed_prior_failures"]) == 1
    assert "shard 1 (timed_out)" in mixed_by_sha[sha_d]["unattributed_prior_failures"][0]["reason"]
    assert mixed_by_sha[sha_e]["recurrence"]["recurrence_status"] == "unknown_prior_unattributed_failure"
