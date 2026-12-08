"""Shared GitHub Actions polling helpers for the bundled waiters."""

from __future__ import annotations

import urllib.parse
from typing import Any

from _github_wait_common import github_get

DEFAULT_SUCCESS_CONCLUSIONS = {"success", "skipped", "neutral"}
TERMINAL_STATUS = "completed"


def resolve_workflow_ids(
    repo: str,
    token: str | None,
    *,
    workflows: list[str],
    cache: Any = None,
) -> tuple[dict[str, int], int]:
    """Resolve legacy names using workflow definitions, not mutable run titles."""

    resolved: dict[str, int] = {}
    names: dict[str, set[int]] = {}
    for selector in workflows:
        workflow_id = selector.removeprefix("id:")
        if selector.startswith("id:") and workflow_id.isascii() and workflow_id.isdecimal():
            resolved[selector] = int(workflow_id)
        else:
            names[selector] = set()
    if not names:
        return resolved, 0

    encoded_repo = urllib.parse.quote(repo, safe="/")
    page = 0
    while True:
        page += 1
        url = f"https://api.github.com/repos/{encoded_repo}/actions/workflows?per_page=100&page={page}"
        payload = github_get(url, token, cache=cache)
        definitions = payload.get("workflows") if isinstance(payload, dict) else None
        if not isinstance(definitions, list):
            raise RuntimeError(f"Expected workflows list from {url}")
        for definition in definitions:
            name, definition_id = definition.get("name"), definition.get("id")
            if not isinstance(name, str) or type(definition_id) is not int:
                raise RuntimeError(f"Expected workflow name and ID from {url}")
            if name in names:
                names[name].add(definition_id)
        if len(definitions) < 100:
            break

    # Never let one of two same-named workflows stand in for the other.
    resolved.update({name: next(iter(ids)) for name, ids in names.items() if len(ids) == 1})
    return resolved, page


def fetch_workflow_runs(
    repo: str,
    token: str | None,
    *,
    branch: str | None = None,
    head_sha: str | None = None,
    max_pages: int = 3,
    cache: Any = None,
) -> tuple[list[dict[str, Any]], int]:
    encoded_repo = urllib.parse.quote(repo, safe="/")
    query: dict[str, str | int] = {"per_page": 100}
    if branch:
        query["branch"] = branch
    if head_sha:
        query["head_sha"] = head_sha

    runs: list[dict[str, Any]] = []
    request_count = 0
    for page in range(1, max(max_pages, 1) + 1):
        query["page"] = page
        url = f"https://api.github.com/repos/{encoded_repo}/actions/runs?{urllib.parse.urlencode(query)}"
        payload = github_get(url, token, cache=cache)
        request_count += 1
        if not isinstance(payload, dict):
            raise RuntimeError(f"Expected a JSON object from {url}")
        page_runs = payload.get("workflow_runs")
        if not isinstance(page_runs, list):
            raise RuntimeError(f"Expected workflow_runs list from {url}")
        runs.extend(run for run in page_runs if isinstance(run, dict))
        if len(page_runs) < 100:
            break
    return runs, request_count


def _run_sort_key(run: dict[str, Any]) -> tuple[str, int]:
    timestamp = str(run.get("run_started_at") or run.get("created_at") or "")
    run_id = int(run["id"]) if isinstance(run.get("id"), int) else 0
    return timestamp, run_id


def _run_attempt(run: dict[str, Any]) -> int:
    value = run.get("run_attempt")
    return value if type(value) is int else 0


def select_matching_runs(
    runs: list[dict[str, Any]],
    *,
    workflows: list[str],
    workflow_ids: dict[str, int],
    branch: str | None,
    head_sha: str,
) -> dict[str, list[dict[str, Any]]]:
    """Keep every distinct run ID and the latest attempt observed for each."""

    by_workflow: dict[int, dict[int, dict[str, Any]]] = {
        workflow_id: {} for workflow_id in workflow_ids.values()
    }
    normalized_sha = head_sha.casefold()

    for run in runs:
        workflow_id = run.get("workflow_id")
        run_id = run.get("id")
        if type(workflow_id) is not int or workflow_id not in by_workflow or type(run_id) is not int:
            continue
        if str(run.get("head_sha") or "").casefold() != normalized_sha:
            continue
        if branch and str(run.get("head_branch") or "") != branch:
            continue

        matching = by_workflow[workflow_id]
        if run_id not in matching or _run_attempt(run) > _run_attempt(matching[run_id]):
            matching[run_id] = run

    return {
        workflow: sorted(by_workflow.get(workflow_ids.get(workflow), {}).values(), key=_run_sort_key)
        for workflow in workflows
    }


def normalize_selected_runs(selected: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """Keep only stable gate state so timestamps do not create false events."""

    return {
        workflow: [
            {
                "id": run.get("id"),
                "status": run.get("status"),
                "conclusion": run.get("conclusion"),
                "head_sha": run.get("head_sha"),
                "head_branch": run.get("head_branch"),
                "run_attempt": run.get("run_attempt"),
            }
            # run_started_at can move during a rerun. Run ordering is not a
            # verdict change and must not affect durable snapshot equality.
            for run in sorted(runs, key=lambda item: str(item.get("id") or ""))
        ]
        for workflow, runs in selected.items()
    }


def format_run(workflow: str, run: dict[str, Any]) -> str:
    status = str(run.get("status") or "unknown")
    conclusion = str(run.get("conclusion") or "none")
    url = str(run.get("html_url") or run.get("url") or "")
    title = str(run.get("display_title") or run.get("name") or "")
    details = f" - {title}" if title and title != workflow else ""
    return f"- {workflow}: status={status} conclusion={conclusion}{details}\n  {url}"


def render_actions_result(
    *,
    repo: str,
    branch: str | None,
    head_sha: str,
    selected: dict[str, list[dict[str, Any]]],
    success_conclusions: set[str],
    fail_fast: bool = False,
) -> tuple[str | None, bool]:
    failed = [
        workflow
        for workflow, runs in selected.items()
        if any(
            str(run.get("status") or "") == TERMINAL_STATUS
            and str(run.get("conclusion") or "") not in success_conclusions
            for run in runs
        )
    ]
    missing = [workflow for workflow, runs in selected.items() if not runs]
    running = [
        workflow
        for workflow, runs in selected.items()
        if any(str(run.get("status") or "") != TERMINAL_STATUS for run in runs)
    ]
    if (missing or running) and not (fail_fast and failed):
        return None, False

    result = "failure" if failed else "success"
    short_sha = head_sha[:12]
    branch_label = f" on {branch}" if branch else ""
    lines = [f"GitHub Actions {result} for {repo}@{short_sha}{branch_label}"]
    for workflow in selected:
        for run in selected[workflow]:
            lines.append(format_run(workflow, run))
    if failed:
        lines.append(f"Failed workflow(s): {', '.join(failed)}")
    if missing or running:
        lines.append(f"Still waiting for workflow(s): {', '.join(dict.fromkeys([*missing, *running]))}")
    return "\n".join(lines), bool(failed)
