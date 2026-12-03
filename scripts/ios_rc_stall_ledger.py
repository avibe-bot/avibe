#!/usr/bin/env python3
"""Small, durable, read-only per-RC stall-retry ledger keyed by distinct candidate SHA.

Storage & permissions:
- Lives in trusted ``master`` ``.github/workflows/ios-gate.yml`` GitHub Actions
  artifacts: ``ios-gate-rc-proof-<attempt>`` (``candidate-proof.json``) and
  ``ios-gate-rc-stall-ledger-<attempt>`` (``rc-stall-ledger.json``), both with
  ``retention-days: 90``.
- Requires ONLY read access (``permissions: contents: read`` on ``ios-gate.yml``);
  it never pushes commits, writes repository variables, or expands PR permissions.

Keying & recurrence policy:
- Keyed strictly by distinct 40-hex candidate ``source_sha``. Re-running a new
  ``run_attempt`` or re-dispatching ``ios-gate.yml`` for the same ``source_sha``
  collapses into ONE candidate record and never counts as two consecutive RCs.
- If the same method requires a stall-retry in two consecutive distinct RC
  candidates, that method is flagged red (``consecutive_recurrence_flagged``)
  for escalation to the iOS lead (``ses3eqbd6mtfe``) to bound or make
  deterministic, and surfaced in Product's daily check.
- Missing previous candidates, expired/missing/unreadable proof artifacts, or
  incomplete API reads are explicitly marked ``unknown_*`` and NEVER counted as
  ``no_consecutive_recurrence``.

Read command (for Product daily check & iOS lead):
    python3 scripts/ios_rc_stall_ledger.py --repo avibe-bot/avibe
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import urllib.parse
import zipfile
from typing import Any

IOS_GATE_WORKFLOW = "ios-gate.yml"
IOS_GATE_WORKFLOW_PATH = ".github/workflows/ios-gate.yml"
MASTER_BRANCH = "master"
RC_RUN_NAME_RE = re.compile(r"^ios-gate rc ([0-9a-f]{40})$")
RC_PROOF_ARTIFACT_PREFIX = "ios-gate-rc-proof-"
RC_PROOF_FILENAME = "candidate-proof.json"
LEDGER_ARTIFACT_PREFIX = "ios-gate-rc-stall-ledger-"
LEDGER_FILENAME = "rc-stall-ledger.json"
LEDGER_SCHEMA_VERSION = 1
LEDGER_RETENTION_DAYS = 90
IOS_LEAD_SESSION = "ses3eqbd6mtfe"
MAX_LEDGER_CANDIDATES = 100
MAX_RUNS_SCANNED = 200
MAX_PROOF_ZIP_BYTES = 2 * 1024 * 1024
READ_COMMAND = "python3 scripts/ios_rc_stall_ledger.py --repo avibe-bot/avibe"


def _parse_proof_zip(raw_zip: bytes) -> dict[str, Any]:
    if not raw_zip or len(raw_zip) > MAX_PROOF_ZIP_BYTES:
        raise ValueError("RC proof archive empty or exceeds size bound")
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as archive:
        if archive.namelist() != [RC_PROOF_FILENAME]:
            raise ValueError(f"Unexpected RC proof archive members: {archive.namelist()!r}")
        info = archive.getinfo(RC_PROOF_FILENAME)
        if info.file_size > MAX_PROOF_ZIP_BYTES:
            raise ValueError("RC proof JSON exceeds size bound")
        parsed = json.loads(archive.read(RC_PROOF_FILENAME).decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("RC proof payload must be a JSON object")
    return parsed


def _extract_rc_sha(run: dict[str, Any]) -> str | None:
    if (
        run.get("path") != IOS_GATE_WORKFLOW_PATH
        or run.get("head_branch") != MASTER_BRANCH
        or run.get("event") != "workflow_dispatch"
        or run.get("status") != "completed"
    ):
        return None
    title = run.get("display_title")
    if not isinstance(title, str):
        return None
    match = RC_RUN_NAME_RE.fullmatch(title)
    return match.group(1) if match else None


def _paged(api: Any, path: str, *, query: dict[str, str], page_size: int = 50) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        payload = api.get(path, query={**query, "page": page, "per_page": page_size})
        page_items = payload
        if isinstance(payload, dict):
            page_items = next(
                (payload[k] for k in ("workflow_runs", "artifacts") if k in payload),
                None,
            )
        if not isinstance(page_items, list):
            raise ValueError("Invalid GitHub list response")
        for item in page_items:
            if isinstance(item, dict):
                items.append(item)
        if len(page_items) < page_size or len(items) >= MAX_RUNS_SCANNED:
            return items[:MAX_RUNS_SCANNED]
        page += 1


def _read_run_proof(api: Any, run_id: int, run_attempt: int, source_sha: str) -> tuple[dict[str, Any] | None, str | None]:
    expected_name = f"{RC_PROOF_ARTIFACT_PREFIX}{run_attempt}"
    try:
        artifacts = _paged(api, f"actions/runs/{run_id}/artifacts", query={})
    except Exception as exc:
        return None, f"could not list artifacts for run {run_id} attempt {run_attempt}: {exc}"
    matching = [art for art in artifacts if art.get("name") == expected_name]
    if not matching:
        return None, f"missing {expected_name} on run {run_id} attempt {run_attempt}"
    if len(matching) != 1 or type(matching[0].get("id")) is not int:
        return None, f"ambiguous {expected_name} on run {run_id} attempt {run_attempt}"
    art = matching[0]
    if art.get("expired", False):
        return None, f"expired {expected_name} on run {run_id} attempt {run_attempt} (beyond {LEDGER_RETENTION_DAYS}d retention)"
    try:
        raw_zip = api.get_bytes(f"actions/artifacts/{art['id']}/zip")
        proof = _parse_proof_zip(raw_zip)
    except Exception as exc:
        return None, f"unreadable {expected_name} on run {run_id} attempt {run_attempt}: {exc}"
    if (
        str(proof.get("source_sha", "")).lower() != source_sha
        or str(proof.get("run_id")) != str(run_id)
        or str(proof.get("run_attempt")) != str(run_attempt)
        or proof.get("mode") != "rc"
    ):
        return None, f"mismatched proof identity in {expected_name} on run {run_id} attempt {run_attempt}"
    return proof, None


def _summarize_stall_retry(stall_retry: Any) -> tuple[str | None, dict[str, Any] | None]:
    if stall_retry is None:
        return None, None
    if not isinstance(stall_retry, dict):
        return None, None
    method = stall_retry.get("method")
    if not isinstance(method, str) or not method:
        return None, None
    return method, stall_retry


def _candidate_entry_from_proof(
    *,
    source_sha: str,
    run_id: int,
    run_attempt: int,
    workflow_sha: str,
    completed_at: str,
    proof: dict[str, Any] | None,
    proof_error: str | None,
    observed_runs: list[dict[str, Any]],
) -> dict[str, Any]:
    if proof is None:
        return {
            "source_sha": source_sha,
            "latest_run_id": run_id,
            "latest_run_attempt": run_attempt,
            "workflow_sha": workflow_sha,
            "completed_at": completed_at,
            "proof_readable": False,
            "proof_error": proof_error or "missing proof artifact",
            "verdict_outcome": "unknown_missing_proof",
            "retried_method": None,
            "stall_retry": None,
            "observed_runs": observed_runs,
        }
    method, stall_detail = _summarize_stall_retry(proof.get("stall_retry"))
    return {
        "source_sha": source_sha,
        "latest_run_id": run_id,
        "latest_run_attempt": run_attempt,
        "workflow_sha": workflow_sha,
        "completed_at": completed_at,
        "proof_readable": True,
        "proof_error": None,
        "verdict_outcome": "passed_on_stall_retry" if method else "clean_first_round",
        "retried_method": method,
        "stall_retry": stall_detail,
        "observed_runs": observed_runs,
    }


def collect_distinct_candidates(
    api: Any,
    *,
    exclude_run_id: int | None = None,
    limit: int = MAX_LEDGER_CANDIDATES,
) -> tuple[list[dict[str, Any]], str | None]:
    """Read completed passing ``ios-gate.yml`` RC runs, deduplicated by distinct ``source_sha``.

    Returns ``(chronological_entries, history_error)``. Multiple attempts or
    multiple dispatches of the same ``source_sha`` collapse into ONE candidate
    entry so re-dispatching the same SHA never counts as two consecutive RCs.
    """
    workflow_runs_path = f"actions/workflows/{urllib.parse.quote(IOS_GATE_WORKFLOW, safe='')}/runs"
    try:
        runs = _paged(
            api,
            workflow_runs_path,
            query={"event": "workflow_dispatch", "branch": MASTER_BRANCH, "status": "completed"},
        )
    except Exception as exc:
        return [], f"failed to query {IOS_GATE_WORKFLOW} run history: {exc}"

    grouped: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        run_id = run.get("id")
        if type(run_id) is not int or run_id < 1:
            continue
        if exclude_run_id is not None and run_id == exclude_run_id:
            continue
        source_sha = _extract_rc_sha(run)
        if source_sha is None:
            continue
        grouped.setdefault(source_sha, []).append(run)

    entries: list[dict[str, Any]] = []
    for source_sha, sha_runs in grouped.items():
        passing = [
            r for r in sha_runs
            if r.get("conclusion") == "success"
            and type(r.get("run_attempt")) is int
            and r["run_attempt"] >= 1
        ]
        if not passing:
            continue
        # Latest passing run/attempt for this distinct candidate SHA.
        passing.sort(key=lambda r: (str(r.get("created_at") or ""), r["id"], r["run_attempt"]))
        latest = passing[-1]
        observed = [
            {
                "run_id": r["id"],
                "run_attempt": r.get("run_attempt", 0),
                "conclusion": r.get("conclusion") or "unknown",
                "created_at": str(r.get("created_at") or ""),
            }
            for r in sorted(sha_runs, key=lambda r: (str(r.get("created_at") or ""), r["id"], r.get("run_attempt", 0)))
        ]
        proof, proof_error = _read_run_proof(api, latest["id"], latest["run_attempt"], source_sha)
        entries.append(
            _candidate_entry_from_proof(
                source_sha=source_sha,
                run_id=latest["id"],
                run_attempt=latest["run_attempt"],
                workflow_sha=str(latest.get("head_sha") or "").lower(),
                completed_at=str(latest.get("updated_at") or latest.get("created_at") or ""),
                proof=proof,
                proof_error=proof_error,
                observed_runs=observed,
            )
        )

    entries.sort(key=lambda e: (e["completed_at"], e["latest_run_id"], e["latest_run_attempt"], e["source_sha"]))
    return entries[-limit:], None


def evaluate_recurrence(
    prior_candidates: list[dict[str, Any]],
    *,
    current_sha: str,
    current_retried_method: str | None,
    history_error: str | None = None,
) -> dict[str, Any]:
    """Evaluate consecutive-candidate recurrence for ``current_sha``.

    Never treats missing history, no prior candidate, or an unreadable/expired
    previous proof artifact as ``no_consecutive_recurrence``.
    """
    current_sha = current_sha.lower()
    if current_retried_method is None:
        return {
            "recurrence_status": "not_applicable",
            "flagged": False,
            "flagged_method": None,
            "escalate_to": None,
            "previous_candidate_sha": None,
            "previous_retried_method": None,
            "unknown_reason": None,
        }
    if history_error is not None:
        return {
            "recurrence_status": "unknown_prior_history_missing",
            "flagged": False,
            "flagged_method": None,
            "escalate_to": None,
            "previous_candidate_sha": None,
            "previous_retried_method": None,
            "unknown_reason": history_error,
        }
    # Strictly exclude the current candidate SHA: same SHA across attempts or
    # dispatches never counts as a second consecutive candidate.
    distinct_prior = [c for c in prior_candidates if str(c.get("source_sha", "")).lower() != current_sha]
    if not distinct_prior:
        return {
            "recurrence_status": "unknown_no_prior_candidate",
            "flagged": False,
            "flagged_method": None,
            "escalate_to": None,
            "previous_candidate_sha": None,
            "previous_retried_method": None,
            "unknown_reason": "no prior distinct RC candidate on record",
        }
    prev = distinct_prior[-1]
    prev_sha = str(prev["source_sha"]).lower()
    if not prev.get("proof_readable", False):
        return {
            "recurrence_status": "unknown_prior_history_missing",
            "flagged": False,
            "flagged_method": None,
            "escalate_to": None,
            "previous_candidate_sha": prev_sha,
            "previous_retried_method": None,
            "unknown_reason": str(prev.get("proof_error") or f"previous RC candidate {prev_sha[:12]} proof missing or unreadable"),
        }
    prev_method = prev.get("retried_method")
    if prev_method == current_retried_method:
        return {
            "recurrence_status": "consecutive_recurrence_flagged",
            "flagged": True,
            "flagged_method": current_retried_method,
            "escalate_to": IOS_LEAD_SESSION,
            "previous_candidate_sha": prev_sha,
            "previous_retried_method": prev_method,
            "unknown_reason": None,
        }
    return {
        "recurrence_status": "no_consecutive_recurrence",
        "flagged": False,
        "flagged_method": None,
        "escalate_to": None,
        "previous_candidate_sha": prev_sha,
        "previous_retried_method": prev_method,
        "unknown_reason": None,
    }


def build_ledger(
    candidates: list[dict[str, Any]],
    *,
    repository: str,
    history_error: str | None = None,
    current_candidate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the canonical rolling per-RC ledger document keyed by distinct ``source_sha``.

    When ``current_candidate`` is supplied (during live ``ios-gate-verdict``),
    it always supersedes any older run for the same ``source_sha`` and is
    guaranteed to sort last so the uploaded ledger and Job Summary match
    ``stall_ledger_entry`` in ``candidate-proof.json`` even under clock skew.
    """
    current_sha = str(current_candidate["source_sha"]).lower() if current_candidate is not None else None

    def _merge_runs(existing_runs: list[dict[str, Any]], new_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen_keys: set[tuple[Any, Any]] = set()
        dedup_runs: list[dict[str, Any]] = []
        for row in [*existing_runs, *new_runs]:
            key = (row.get("run_id"), row.get("run_attempt"))
            if key not in seen_keys:
                seen_keys.add(key)
                dedup_runs.append(row)
        return dedup_runs

    # Deduplicate prior candidates by distinct source_sha preserving latest chronological order.
    by_sha: dict[str, dict[str, Any]] = {}
    for item in candidates:
        sha = str(item["source_sha"]).lower()
        existing = by_sha.get(sha)
        if existing is None:
            by_sha[sha] = dict(item, source_sha=sha)
            continue
        dedup_runs = _merge_runs(list(existing.get("observed_runs", [])), list(item.get("observed_runs", [])))
        newer = item if (
            str(item.get("completed_at") or ""),
            int(item.get("latest_run_id") or 0),
            int(item.get("latest_run_attempt") or 0),
        ) >= (
            str(existing.get("completed_at") or ""),
            int(existing.get("latest_run_id") or 0),
            int(existing.get("latest_run_attempt") or 0),
        ) else existing
        by_sha[sha] = dict(newer, source_sha=sha, observed_runs=dedup_runs)

    current_merged: dict[str, Any] | None = None
    if current_candidate is not None and current_sha is not None:
        existing = by_sha.pop(current_sha, None)
        merged_runs = _merge_runs(
            list(existing.get("observed_runs", [])) if existing is not None else [],
            list(current_candidate.get("observed_runs", [])),
        )
        current_merged = dict(current_candidate, source_sha=current_sha, observed_runs=merged_runs)

    ordered = sorted(
        by_sha.values(),
        key=lambda e: (str(e.get("completed_at") or ""), int(e.get("latest_run_id") or 0), int(e.get("latest_run_attempt") or 0), e["source_sha"]),
    )
    if current_merged is not None:
        ordered = [*ordered[-(MAX_LEDGER_CANDIDATES - 1):], current_merged]
    else:
        ordered = ordered[-MAX_LEDGER_CANDIDATES:]

    flagged_recurrences: list[dict[str, Any]] = []
    unknown_gaps: list[dict[str, Any]] = []
    annotated: list[dict[str, Any]] = []
    for idx, entry in enumerate(ordered):
        recurrence = evaluate_recurrence(
            ordered[:idx],
            current_sha=entry["source_sha"],
            current_retried_method=entry.get("retried_method"),
            history_error=history_error if idx == len(ordered) - 1 else None,
        )
        enriched = {**entry, "recurrence": recurrence}
        annotated.append(enriched)
        if not entry.get("proof_readable", False):
            unknown_gaps.append({
                "source_sha": entry["source_sha"],
                "run_id": entry.get("latest_run_id"),
                "run_attempt": entry.get("latest_run_attempt"),
                "reason": entry.get("proof_error") or "proof artifact missing or unreadable",
            })
        elif recurrence["recurrence_status"].startswith("unknown_"):
            unknown_gaps.append({
                "source_sha": entry["source_sha"],
                "retried_method": entry.get("retried_method"),
                "status": recurrence["recurrence_status"],
                "reason": recurrence["unknown_reason"],
            })
        if recurrence["flagged"]:
            flagged_recurrences.append({
                "method": recurrence["flagged_method"],
                "current_candidate_sha": entry["source_sha"],
                "previous_candidate_sha": recurrence["previous_candidate_sha"],
                "current_run_id": entry.get("latest_run_id"),
                "current_run_attempt": entry.get("latest_run_attempt"),
                "escalate_to": IOS_LEAD_SESSION,
            })

    return {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "repository": repository,
        "key_semantics": "distinct_candidate_source_sha",
        "storage": {
            "workflow": IOS_GATE_WORKFLOW_PATH,
            "proof_artifact_prefix": RC_PROOF_ARTIFACT_PREFIX,
            "ledger_artifact_prefix": LEDGER_ARTIFACT_PREFIX,
            "retention_days": LEDGER_RETENTION_DAYS,
            "read_command": READ_COMMAND,
            "permissions_required": "contents: read",
        },
        "history_complete": history_error is None and not any(not c.get("proof_readable", False) for c in ordered),
        "history_error": history_error,
        "distinct_candidate_count": len(annotated),
        "stall_retried_candidate_count": sum(1 for c in annotated if c.get("retried_method")),
        "flagged_recurrences": flagged_recurrences,
        "unknown_gaps": unknown_gaps,
        "candidates": annotated,
    }


def format_markdown(ledger: dict[str, Any]) -> str:
    lines = [
        "### iOS RC Stall-Retry Ledger (distinct candidate SHA)",
        "",
        f"- **Storage**: `{ledger['storage']['workflow']}` artifacts (`{ledger['storage']['proof_artifact_prefix']}<attempt>`, `{ledger['storage']['ledger_artifact_prefix']}<attempt>`, retention `{ledger['storage']['retention_days']} days`, permissions `{ledger['storage']['permissions_required']}`)",
        f"- **Read command**: `{ledger['storage']['read_command']}`",
        f"- **Distinct RC candidates**: {ledger['distinct_candidate_count']} (stall-retried: {ledger['stall_retried_candidate_count']})",
    ]
    if ledger.get("history_error"):
        lines.append(f"- **History status**: UNKNOWN (`{ledger['history_error']}` — never treated as no recurrence)")
    flagged = ledger.get("flagged_recurrences") or []
    if flagged:
        lines.append("")
        lines.append("#### FLAGGED: Consecutive-RC Stall-Retry Recurrence (Escalate to iOS lead `ses3eqbd6mtfe`)")
        for item in flagged:
            lines.append(
                f"- **RED FLAG** `{item['method']}`: retried in two consecutive RC candidates "
                f"`{item['previous_candidate_sha'][:12]}` -> `{item['current_candidate_sha'][:12]}` "
                f"(run {item['current_run_id']} attempt {item['current_run_attempt']}) -> escalate to `{item['escalate_to']}`"
            )
    gaps = ledger.get("unknown_gaps") or []
    if gaps:
        lines.append("")
        lines.append("#### Unknown / Missing History (never treated as no recurrence)")
        for gap in gaps:
            sha = str(gap.get("source_sha", ""))[:12]
            lines.append(f"- `{sha}`: {gap.get('reason')}")
    lines.append("")
    lines.append("| Candidate SHA | Run / Attempt | Verdict | Retried Method | Recurrence |")
    lines.append("| --- | --- | --- | --- | --- |")
    for cand in reversed(ledger.get("candidates") or []):
        rec = cand.get("recurrence") or {}
        status = rec.get("recurrence_status", "unknown")
        if rec.get("flagged"):
            status = f"**FLAGGED -> {rec.get('escalate_to')}**"
        elif status.startswith("unknown_") and rec.get("unknown_reason"):
            status = f"`{status}` ({rec['unknown_reason']})"
        method = f"`{cand['retried_method']}`" if cand.get("retried_method") else "—"
        lines.append(
            f"| `{cand['source_sha'][:12]}` | {cand.get('latest_run_id')}/{cand.get('latest_run_attempt')} "
            f"| `{cand.get('verdict_outcome')}` | {method} | {status} |"
        )
    return "\n".join(lines) + "\n"


def _resolve_token(explicit: str) -> str:
    if explicit:
        return explicit
    try:
        out = subprocess.check_output(["gh", "auth", "token"], text=True, stderr=subprocess.DEVNULL).strip()
        if out:
            return out
    except (OSError, subprocess.CalledProcessError):
        pass
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "avibe-bot/avibe"))
    parser.add_argument("--token", default=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", ""))
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--fail-on-flagged", action="store_true")
    args = parser.parse_args(argv)

    try:
        from scripts.ci_release_backstop import GitHubApi
    except ImportError:
        from ci_release_backstop import GitHubApi  # type: ignore[no-redef]

    token = _resolve_token(args.token)
    api = GitHubApi(args.repo, token)
    candidates, history_error = collect_distinct_candidates(api, limit=args.limit)
    ledger = build_ledger(candidates, repository=args.repo, history_error=history_error)
    if args.format == "json":
        print(json.dumps(ledger, indent=2, sort_keys=True))
    else:
        print(format_markdown(ledger), end="")
    if args.fail_on_flagged and ledger["flagged_recurrences"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
