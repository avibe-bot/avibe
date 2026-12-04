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
- Across ALL passing runs and ALL passing attempts of a distinct ``source_sha``,
  every retried method is merged (union) into ``retried_methods``. A later clean
  passing run or attempt on the same ``source_sha`` NEVER erases an earlier
  stall-retry on that SHA.
- If the same method requires a stall-retry in two consecutive distinct RC
  candidates, that method is flagged red (``consecutive_recurrence_flagged``)
  for escalation to the iOS lead (``ses3eqbd6mtfe``) to bound or make
  deterministic, and surfaced in Product's daily check.
- Missing previous candidates, expired/missing/unreadable proof artifacts on
  any passing run or attempt, or incomplete API reads are explicitly marked
  ``unknown_*`` and NEVER counted as ``no_consecutive_recurrence``.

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
RC_PROOF_ARTIFACT_RE = re.compile(r"^ios-gate-rc-proof-([1-9][0-9]*)$")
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


def _extract_rc_sha(run: dict[str, Any], *, allow_in_progress: bool = False) -> str | None:
    allowed_statuses = {"completed", "in_progress", "queued"} if allow_in_progress else {"completed"}
    if (
        run.get("path") != IOS_GATE_WORKFLOW_PATH
        or run.get("head_branch") != MASTER_BRANCH
        or run.get("event") != "workflow_dispatch"
        or run.get("status") not in allowed_statuses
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


def _read_run_all_attempt_proofs(
    api: Any,
    run_id: int,
    latest_attempt: int,
    source_sha: str,
    *,
    require_latest_attempt: bool = True,
    exclude_attempt: int | None = None,
) -> tuple[list[tuple[int, dict[str, Any]]], list[str]]:
    """Read EVERY ``ios-gate-rc-proof-<attempt>`` artifact uploaded on ``run_id``.

    Earlier passing attempts of the same run retain their own proof artifact
    name (``ios-gate-rc-proof-1``, ``ios-gate-rc-proof-2``, ...). Reading all
    of them guarantees that a later clean attempt never erases an earlier
    attempt's stall-retry, and an expired/unreadable attempt artifact marks
    prior history explicitly incomplete.
    """
    try:
        artifacts = _paged(api, f"actions/runs/{run_id}/artifacts", query={})
    except Exception as exc:
        return [], [f"could not list artifacts for run {run_id} attempt {latest_attempt}: {exc}"]

    by_attempt: dict[int, list[dict[str, Any]]] = {}
    for art in artifacts:
        name = art.get("name")
        if not isinstance(name, str):
            continue
        match = RC_PROOF_ARTIFACT_RE.fullmatch(name)
        if not match:
            continue
        attempt_num = int(match.group(1))
        if exclude_attempt is not None and attempt_num == exclude_attempt:
            continue
        by_attempt.setdefault(attempt_num, []).append(art)

    errors: list[str] = []
    if require_latest_attempt and latest_attempt not in by_attempt:
        errors.append(
            f"missing {RC_PROOF_ARTIFACT_PREFIX}{latest_attempt} on run {run_id} attempt {latest_attempt}"
        )

    proofs: list[tuple[int, dict[str, Any]]] = []
    for attempt_num in sorted(by_attempt):
        matching = by_attempt[attempt_num]
        expected_name = f"{RC_PROOF_ARTIFACT_PREFIX}{attempt_num}"
        if len(matching) != 1 or type(matching[0].get("id")) is not int:
            errors.append(f"ambiguous {expected_name} on run {run_id} attempt {attempt_num}")
            continue
        art = matching[0]
        if art.get("expired", False):
            errors.append(
                f"expired {expected_name} on run {run_id} attempt {attempt_num} (beyond {LEDGER_RETENTION_DAYS}d retention)"
            )
            continue
        try:
            raw_zip = api.get_bytes(f"actions/artifacts/{art['id']}/zip")
            proof = _parse_proof_zip(raw_zip)
        except Exception as exc:
            errors.append(f"unreadable {expected_name} on run {run_id} attempt {attempt_num}: {exc}")
            continue
        if (
            str(proof.get("source_sha", "")).lower() != source_sha
            or str(proof.get("run_id")) != str(run_id)
            or str(proof.get("run_attempt")) != str(attempt_num)
            or proof.get("mode") != "rc"
            or proof.get("publishable_rc_proof") is False
        ):
            errors.append(f"mismatched proof identity in {expected_name} on run {run_id} attempt {attempt_num}")
            continue
        proofs.append((attempt_num, proof))

    return proofs, errors


def _summarize_stall_retry(stall_retry: Any) -> tuple[str | None, dict[str, Any] | None]:
    if stall_retry is None or not isinstance(stall_retry, dict):
        return None, None
    method = stall_retry.get("method")
    if not isinstance(method, str) or not method:
        return None, None
    return method, stall_retry


def _extract_retried_methods(entry: dict[str, Any]) -> list[str]:
    methods: set[str] = set()
    raw_list = entry.get("retried_methods")
    if isinstance(raw_list, list):
        for item in raw_list:
            if isinstance(item, str) and item:
                methods.add(item)
    single = entry.get("retried_method")
    if isinstance(single, str) and single:
        methods.add(single)
    return sorted(methods)


def _merge_stall_retries(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    seen: set[tuple[Any, Any, Any]] = set()
    merged: list[dict[str, Any]] = []
    for item in [*existing, *incoming]:
        if not isinstance(item, dict):
            continue
        key = (item.get("run_id"), item.get("run_attempt"), item.get("method"), item.get("kind"))
        if key not in seen:
            seen.add(key)
            merged.append(item)
    return merged


def _candidate_entry_from_proofs(
    *,
    source_sha: str,
    run_id: int,
    run_attempt: int,
    workflow_sha: str,
    completed_at: str,
    proofs: list[tuple[int, int, dict[str, Any]]],
    proof_errors: list[str],
    observed_runs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build ONE distinct-SHA candidate entry by unioning all passing runs & attempts."""
    retried_methods_set: set[str] = set()
    latest_retried_method: str | None = None
    latest_stall_retry: dict[str, Any] | None = None
    stall_retries: list[dict[str, Any]] = []

    for p_run_id, p_attempt, proof in proofs:
        method, detail = _summarize_stall_retry(proof.get("stall_retry"))
        if method is not None and detail is not None:
            retried_methods_set.add(method)
            latest_retried_method = method
            latest_stall_retry = detail
            stall_retries.append({
                "run_id": p_run_id,
                "run_attempt": p_attempt,
                "method": method,
                "kind": "stall_retry",
                "stall_retry": detail,
            })
        raw_records = proof.get("retry_records")
        if isinstance(raw_records, list):
            for rec in raw_records:
                if not isinstance(rec, dict):
                    continue
                rec_method = rec.get("method")
                if not isinstance(rec_method, str) or not rec_method:
                    continue
                retried_methods_set.add(rec_method)
                latest_retried_method = rec_method
                latest_stall_retry = rec
                fp = rec.get("first_pass")
                reason = (
                    fp.get("first_failure_reason")
                    if isinstance(fp, dict) and isinstance(fp.get("first_failure_reason"), str)
                    else rec.get("first_failure_reason")
                )
                stall_retries.append({
                    "run_id": p_run_id,
                    "run_attempt": p_attempt,
                    "method": rec_method,
                    "kind": str(rec.get("kind") or "in_shard_retry"),
                    "first_failure_reason": reason if isinstance(reason, str) else "",
                    "stall_retry": rec,
                })
        raw_methods = proof.get("retried_methods")
        if isinstance(raw_methods, list):
            for rm in raw_methods:
                if isinstance(rm, str) and rm:
                    retried_methods_set.add(rm)
                    if latest_retried_method is None:
                        latest_retried_method = rm

    retried_methods = sorted(retried_methods_set)
    proof_readable = bool(proofs) and not proof_errors
    proof_error = "; ".join(proof_errors) if proof_errors else (None if proofs else "missing proof artifact")
    if retried_methods:
        verdict_outcome = "passed_on_stall_retry"
    elif not proof_readable:
        verdict_outcome = "unknown_missing_proof"
    else:
        verdict_outcome = "clean_first_round"

    return {
        "source_sha": source_sha,
        "latest_run_id": run_id,
        "latest_run_attempt": run_attempt,
        "workflow_sha": workflow_sha,
        "completed_at": completed_at,
        "proof_readable": proof_readable,
        "proof_error": proof_error,
        "verdict_outcome": verdict_outcome,
        "retried_method": latest_retried_method,
        "retried_methods": retried_methods,
        "stall_retry": latest_stall_retry,
        "stall_retries": stall_retries,
        "observed_runs": observed_runs,
    }


def collect_distinct_candidates(
    api: Any,
    *,
    exclude_run_id: int | None = None,
    exclude_run_attempt: int | None = None,
    current_source_sha: str | None = None,
    limit: int = MAX_LEDGER_CANDIDATES,
) -> tuple[list[dict[str, Any]], str | None]:
    """Read completed passing ``ios-gate.yml`` RC runs, deduplicated by distinct ``source_sha``.

    Returns ``(chronological_entries, history_error)``. Multiple attempts or
    multiple dispatches of the same ``source_sha`` collapse into ONE candidate
    entry whose ``retried_methods`` is the union across ALL passing runs and
    passing attempts for that SHA. A later clean green pass on the same SHA
    never erases an earlier stall-retry.

    When called during a live rerun (``exclude_run_id`` with
    ``exclude_run_attempt > 1`` and ``current_source_sha``), the active run is
    still ``in_progress`` and absent from the ``status=completed`` runs list, so
    its earlier attempt proof artifacts (``attempt < exclude_run_attempt``) are
    queried directly via ``actions/runs/{exclude_run_id}/artifacts``.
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
        if exclude_run_id is not None and run_id == exclude_run_id and exclude_run_attempt is None:
            continue
        source_sha = _extract_rc_sha(run)
        if source_sha is None:
            continue
        grouped.setdefault(source_sha, []).append(run)

    # During a live rerun (attempt > 1), the active run is still `in_progress` and
    # absent from the `status=completed` runs list. Fetch that exact run by ID,
    # verify its trusted RC candidate identity, and inspect all earlier passing
    # attempts (`attempt != exclude_run_attempt`). Fail closed if fetching or
    # identity verification fails so earlier attempts are never silently dropped.
    active_run_fetch_errors: dict[str, list[str]] = {}
    if (
        exclude_run_id is not None
        and exclude_run_attempt is not None
        and exclude_run_attempt > 1
    ):
        already_listed = any(
            r.get("id") == exclude_run_id
            for sha_runs in grouped.values()
            for r in sha_runs
        )
        if not already_listed:
            expected_sha = (
                current_source_sha.lower()
                if isinstance(current_source_sha, str) and re.fullmatch(r"[0-9a-f]{40}", current_source_sha.lower())
                else None
            )
            try:
                active_run = api.get(f"actions/runs/{exclude_run_id}")
            except Exception as exc:
                if expected_sha is not None:
                    active_run_fetch_errors.setdefault(expected_sha, []).append(
                        f"could not fetch active run {exclude_run_id} for earlier attempt inspection: {exc}"
                    )
                else:
                    return [], f"could not fetch active run {exclude_run_id} for earlier attempt inspection: {exc}"
            else:
                active_sha = _extract_rc_sha(active_run, allow_in_progress=True) if isinstance(active_run, dict) else None
                if (
                    not isinstance(active_run, dict)
                    or active_run.get("id") != exclude_run_id
                    or active_sha is None
                    or (expected_sha is not None and active_sha != expected_sha)
                ):
                    err_msg = f"active run {exclude_run_id} failed RC candidate identity verification"
                    if expected_sha is not None:
                        active_run_fetch_errors.setdefault(expected_sha, []).append(err_msg)
                    else:
                        return [], err_msg
                else:
                    grouped.setdefault(active_sha, []).append({
                        **active_run,
                        "run_attempt": exclude_run_attempt,
                        "_live_in_progress_rerun": True,
                    })

    for err_sha in active_run_fetch_errors:
        grouped.setdefault(err_sha, [])

    entries: list[dict[str, Any]] = []
    for source_sha, sha_runs in grouped.items():
        passing = [
            r for r in sha_runs
            if r.get("conclusion") == "success"
            and type(r.get("run_attempt")) is int
            and r["run_attempt"] >= 1
            and not (
                exclude_run_id is not None
                and r["id"] == exclude_run_id
                and exclude_run_attempt is not None
                and r["run_attempt"] == exclude_run_attempt
            )
        ]
        # Also include prior attempts (< run_attempt) of an in-progress current run OR a
        # multi-attempt run whose latest attempt failed after an earlier attempt had passed.
        earlier_attempt_runs = [
            r for r in sha_runs
            if type(r.get("run_attempt")) is int
            and r["run_attempt"] > 1
            and not any(p["id"] == r["id"] for p in passing)
            and (
                (exclude_run_id is not None and r["id"] == exclude_run_id and exclude_run_attempt is not None and exclude_run_attempt > 1)
                or (r.get("conclusion") != "success")
            )
        ]
        fetch_errors = list(active_run_fetch_errors.get(source_sha, ()))
        if not passing and not earlier_attempt_runs and not fetch_errors:
            continue

        passing.sort(key=lambda r: (str(r.get("created_at") or ""), r["id"], r["run_attempt"]))
        all_proofs: list[tuple[int, int, dict[str, Any]]] = []
        all_errors: list[str] = list(fetch_errors)

        for r in passing:
            r_proofs, r_errors = _read_run_all_attempt_proofs(
                api,
                r["id"],
                r["run_attempt"],
                source_sha,
                require_latest_attempt=True,
                exclude_attempt=(exclude_run_attempt if exclude_run_id == r["id"] else None),
            )
            for att, proof in r_proofs:
                all_proofs.append((r["id"], att, proof))
            all_errors.extend(r_errors)

        for r in earlier_attempt_runs:
            exc_att = exclude_run_attempt if (exclude_run_id == r["id"] and exclude_run_attempt is not None) else r["run_attempt"]
            r_proofs, r_errors = _read_run_all_attempt_proofs(
                api,
                r["id"],
                int(r.get("run_attempt") or exc_att),
                source_sha,
                require_latest_attempt=False,
                exclude_attempt=exc_att,
            )
            for att, proof in r_proofs:
                all_proofs.append((r["id"], att, proof))
            all_errors.extend(r_errors)

        if not passing and not all_proofs and not all_errors:
            continue

        latest = passing[-1] if passing else (earlier_attempt_runs[-1] if earlier_attempt_runs else {
            "id": exclude_run_id or 0,
            "run_attempt": exclude_run_attempt or 1,
            "head_sha": "",
            "created_at": "",
            "updated_at": "",
        })
        observed = [
            {
                "run_id": r["id"],
                "run_attempt": r.get("run_attempt", 0),
                "conclusion": r.get("conclusion") or "unknown",
                "created_at": str(r.get("created_at") or ""),
            }
            for r in sorted(sha_runs, key=lambda r: (str(r.get("created_at") or ""), r["id"], r.get("run_attempt", 0)))
            if not r.get("_live_in_progress_rerun")
        ]
        entries.append(
            _candidate_entry_from_proofs(
                source_sha=source_sha,
                run_id=latest["id"],
                run_attempt=int(latest.get("run_attempt") or 1),
                workflow_sha=str(latest.get("head_sha") or "").lower(),
                completed_at=str(latest.get("updated_at") or latest.get("created_at") or ""),
                proofs=all_proofs,
                proof_errors=all_errors,
                observed_runs=observed,
            )
        )

    entries.sort(key=lambda e: (e["completed_at"], e["latest_run_id"], e["latest_run_attempt"], e["source_sha"]))
    return entries[-limit:], None


def evaluate_recurrence(
    prior_candidates: list[dict[str, Any]],
    *,
    current_sha: str,
    current_retried_method: str | None = None,
    current_retried_methods: list[str] | None = None,
    current_proof_readable: bool = True,
    current_proof_error: str | None = None,
    history_error: str | None = None,
) -> dict[str, Any]:
    """Evaluate consecutive-candidate recurrence for ``current_sha``.

    Never treats missing history, no prior candidate, or an unreadable/expired
    proof artifact on any passing run/attempt of either the previous OR the
    current candidate as ``no_consecutive_recurrence``. Proven overlap still
    takes priority and flags ``consecutive_recurrence_flagged``. Same-SHA
    runs/attempts never manufacture a recurrence against themselves.
    """
    current_sha = current_sha.lower()
    cur_methods = sorted({
        m
        for m in [*(current_retried_methods or []), current_retried_method]
        if isinstance(m, str) and m
    })
    if not cur_methods:
        return {
            "recurrence_status": "not_applicable",
            "flagged": False,
            "flagged_method": None,
            "flagged_methods": [],
            "escalate_to": None,
            "previous_candidate_sha": None,
            "previous_retried_method": None,
            "previous_retried_methods": [],
            "unknown_reason": None,
        }
    if history_error is not None:
        return {
            "recurrence_status": "unknown_prior_history_missing",
            "flagged": False,
            "flagged_method": None,
            "flagged_methods": [],
            "escalate_to": None,
            "previous_candidate_sha": None,
            "previous_retried_method": None,
            "previous_retried_methods": [],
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
            "flagged_methods": [],
            "escalate_to": None,
            "previous_candidate_sha": None,
            "previous_retried_method": None,
            "previous_retried_methods": [],
            "unknown_reason": "no prior distinct RC candidate on record",
        }
    prev = distinct_prior[-1]
    prev_sha = str(prev["source_sha"]).lower()
    prev_methods = _extract_retried_methods(prev)
    overlap = sorted(set(cur_methods) & set(prev_methods))
    if overlap:
        return {
            "recurrence_status": "consecutive_recurrence_flagged",
            "flagged": True,
            "flagged_method": overlap[0],
            "flagged_methods": overlap,
            "escalate_to": IOS_LEAD_SESSION,
            "previous_candidate_sha": prev_sha,
            "previous_retried_method": overlap[0],
            "previous_retried_methods": prev_methods,
            "unknown_reason": None,
        }
    if not prev.get("proof_readable", False):
        return {
            "recurrence_status": "unknown_prior_history_missing",
            "flagged": False,
            "flagged_method": None,
            "flagged_methods": [],
            "escalate_to": None,
            "previous_candidate_sha": prev_sha,
            "previous_retried_method": prev.get("retried_method"),
            "previous_retried_methods": prev_methods,
            "unknown_reason": str(
                prev.get("proof_error") or f"previous RC candidate {prev_sha[:12]} proof missing or unreadable"
            ),
        }
    if not current_proof_readable:
        return {
            "recurrence_status": "unknown_current_history_incomplete",
            "flagged": False,
            "flagged_method": None,
            "flagged_methods": [],
            "escalate_to": None,
            "previous_candidate_sha": prev_sha,
            "previous_retried_method": prev.get("retried_method"),
            "previous_retried_methods": prev_methods,
            "unknown_reason": str(
                current_proof_error
                or f"current RC candidate {current_sha[:12]} has unreadable earlier passing proof"
            ),
        }
    return {
        "recurrence_status": "no_consecutive_recurrence",
        "flagged": False,
        "flagged_method": None,
        "flagged_methods": [],
        "escalate_to": None,
        "previous_candidate_sha": prev_sha,
        "previous_retried_method": prev.get("retried_method"),
        "previous_retried_methods": prev_methods,
        "unknown_reason": None,
    }


def _merge_candidate_records(existing: dict[str, Any], incoming: dict[str, Any], *, prefer_incoming: bool = False) -> dict[str, Any]:
    """Merge two records for the same ``source_sha`` without ever erasing an earlier stall-retry."""
    sha = str(incoming["source_sha"]).lower()
    seen_keys: set[tuple[Any, Any]] = set()
    dedup_runs: list[dict[str, Any]] = []
    for row in [*list(existing.get("observed_runs", [])), *list(incoming.get("observed_runs", []))]:
        key = (row.get("run_id"), row.get("run_attempt"))
        if key not in seen_keys:
            seen_keys.add(key)
            dedup_runs.append(row)

    incoming_is_newer = prefer_incoming or (
        str(incoming.get("completed_at") or ""),
        int(incoming.get("latest_run_id") or 0),
        int(incoming.get("latest_run_attempt") or 0),
    ) >= (
        str(existing.get("completed_at") or ""),
        int(existing.get("latest_run_id") or 0),
        int(existing.get("latest_run_attempt") or 0),
    )
    newer = incoming if incoming_is_newer else existing
    older = existing if incoming_is_newer else incoming

    merged_methods = sorted(set(_extract_retried_methods(existing)) | set(_extract_retried_methods(incoming)))
    merged_stall_retries = _merge_stall_retries(
        list(older.get("stall_retries", []))
        or ([{"run_id": older.get("latest_run_id"), "run_attempt": older.get("latest_run_attempt"),
              "method": older.get("retried_method"), "stall_retry": older.get("stall_retry")}]
            if older.get("retried_method") else []),
        list(newer.get("stall_retries", []))
        or ([{"run_id": newer.get("latest_run_id"), "run_attempt": newer.get("latest_run_attempt"),
              "method": newer.get("retried_method"), "stall_retry": newer.get("stall_retry")}]
            if newer.get("retried_method") else []),
    )
    merged_readable = bool(existing.get("proof_readable", False)) and bool(incoming.get("proof_readable", False))
    errors = [
        err for err in (existing.get("proof_error"), incoming.get("proof_error"))
        if isinstance(err, str) and err
    ]
    merged_error = "; ".join(dict.fromkeys(errors)) if errors else None
    latest_retried = newer.get("retried_method") or older.get("retried_method") or (merged_methods[-1] if merged_methods else None)
    latest_stall = newer.get("stall_retry") or older.get("stall_retry")
    if merged_methods:
        outcome = "passed_on_stall_retry"
    elif not merged_readable:
        outcome = "unknown_missing_proof"
    else:
        outcome = "clean_first_round"

    return {
        **newer,
        "source_sha": sha,
        "proof_readable": merged_readable,
        "proof_error": merged_error,
        "verdict_outcome": outcome,
        "retried_method": latest_retried,
        "retried_methods": merged_methods,
        "stall_retry": latest_stall,
        "stall_retries": merged_stall_retries,
        "observed_runs": dedup_runs,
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
    it merges with any earlier passing run/attempt for the same ``source_sha``
    (preserving all retried methods so a later clean pass never erases an
    earlier stall-retry) and sorts last.
    """
    current_sha = str(current_candidate["source_sha"]).lower() if current_candidate is not None else None

    by_sha: dict[str, dict[str, Any]] = {}
    for item in candidates:
        sha = str(item["source_sha"]).lower()
        normalized = {
            **item,
            "source_sha": sha,
            "retried_methods": _extract_retried_methods(item),
        }
        existing = by_sha.get(sha)
        if existing is None:
            by_sha[sha] = normalized
        else:
            by_sha[sha] = _merge_candidate_records(existing, normalized)

    current_merged: dict[str, Any] | None = None
    if current_candidate is not None and current_sha is not None:
        normalized_cur = {
            **current_candidate,
            "source_sha": current_sha,
            "retried_methods": _extract_retried_methods(current_candidate),
        }
        existing = by_sha.pop(current_sha, None)
        if existing is None:
            current_merged = normalized_cur
        else:
            current_merged = _merge_candidate_records(existing, normalized_cur, prefer_incoming=True)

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
        entry_methods = _extract_retried_methods(entry)
        recurrence = evaluate_recurrence(
            ordered[:idx],
            current_sha=entry["source_sha"],
            current_retried_method=entry.get("retried_method"),
            current_retried_methods=entry_methods,
            current_proof_readable=bool(entry.get("proof_readable", True)),
            current_proof_error=entry.get("proof_error"),
            history_error=history_error if idx == len(ordered) - 1 else None,
        )
        enriched = {**entry, "retried_methods": entry_methods, "recurrence": recurrence}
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
                "retried_methods": entry_methods,
                "status": recurrence["recurrence_status"],
                "reason": recurrence["unknown_reason"],
            })
        if recurrence["flagged"]:
            for flagged_m in recurrence.get("flagged_methods") or [recurrence["flagged_method"]]:
                flagged_recurrences.append({
                    "method": flagged_m,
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
        "stall_retried_candidate_count": sum(1 for c in annotated if c.get("retried_methods")),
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
        lines.append("#### FLAGGED: Consecutive-RC Retry Recurrence (Fix or explicitly bound with verification before 3rd candidate)")
        for item in flagged:
            lines.append(
                f"- **RED FLAG** `{item['method']}`: retried in two consecutive RC candidates "
                f"`{item['previous_candidate_sha'][:12]}` -> `{item['current_candidate_sha'][:12]}` "
                f"(run {item['current_run_id']} attempt {item['current_run_attempt']}) -> escalate to iOS lead `{item['escalate_to']}` "
                "(must fix or explicitly bound with documented scope and verification before the 3rd candidate ships)"
            )
    gaps = ledger.get("unknown_gaps") or []
    if gaps:
        lines.append("")
        lines.append("#### Unknown / Missing History (never treated as no recurrence)")
        for gap in gaps:
            sha = str(gap.get("source_sha", ""))[:12]
            lines.append(f"- `{sha}`: {gap.get('reason')}")
    lines.append("")
    lines.append("| Candidate SHA | Run / Attempt | Verdict | Retried Methods | Recurrence |")
    lines.append("| --- | --- | --- | --- | --- |")
    for cand in reversed(ledger.get("candidates") or []):
        rec = cand.get("recurrence") or {}
        status = rec.get("recurrence_status", "unknown")
        if rec.get("flagged"):
            status = f"**FLAGGED -> {rec.get('escalate_to')}**"
        elif status.startswith("unknown_") and rec.get("unknown_reason"):
            status = f"`{status}` ({rec['unknown_reason']})"
        methods = _extract_retried_methods(cand)
        method_cell = ", ".join(f"`{m}`" for m in methods) if methods else "—"
        lines.append(
            f"| `{cand['source_sha'][:12]}` | {cand.get('latest_run_id')}/{cand.get('latest_run_attempt')} "
            f"| `{cand.get('verdict_outcome')}` | {method_cell} | {status} |"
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
