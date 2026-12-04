"""Select a lint-built wheel; never substitute another commit on a dispatch."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import sys

if __package__:
    from .ci_release_backstop import GitHubApi
else:
    from ci_release_backstop import GitHubApi


LIMIT = 20


def sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("Expected a full lowercase Git commit or tree ID")
    return value


def select(api, repo, requested):
    commits = (
        [sha(requested)]
        if requested
        else [sha(c["sha"]) for c in api.get("commits", query={"sha": "master", "per_page": LIMIT})]
    )
    workflow = api.get("actions/workflows/lint.yml")["id"]
    retained_wheel_without_proof = False
    for commit in commits:
        q = {"head_sha": commit, "status": "completed", "per_page": 100}
        if not requested:
            q.update(branch="master", event="push")
        runs = api.get(f"actions/workflows/{workflow}/runs", query=q)["workflow_runs"]
        for r in runs:
            if not (
                r["workflow_id"] == workflow
                and r["head_sha"] == commit
                and r["status"] == "completed"
                and (r.get("head_repository") or {}).get("full_name") == repo
            ):
                continue
            if not (
                r["event"] == "push" and r["head_branch"] == "master" or requested and r["event"] == "pull_request"
            ):
                continue
            run = int(r["id"])
            attempt = int(r["run_attempt"])
            jobs = api.get(f"actions/runs/{run}/attempts/{attempt}/jobs", query={"per_page": 100})["jobs"]
            builds = [j for j in jobs if j["name"] == "build-linux-artifacts" and j["conclusion"] == "success"]
            if len(builds) != 1:
                continue
            ids = []
            for name in ("vibe-wheel-linux", "vibe-wheel-linux-provenance"):
                artifacts = api.get(f"actions/runs/{run}/artifacts", query={"name": name, "per_page": 100})["artifacts"]
                matches = [
                    a
                    for a in artifacts
                    if a["name"] == name
                    and not a["expired"]
                    and builds[0]["started_at"] <= a["created_at"] <= builds[0]["completed_at"]
                ]
                if name == 'vibe-wheel-linux' and matches:
                    retained_wheel_without_proof = True
                if len(matches) != 1:
                    break
                ids.append(str(int(matches[0]["id"])))
            if len(ids) == 2:
                return commit, run, ",".join(ids)
    if requested:
        raise RuntimeError('No completed lint wheel for requested commit')
    if retained_wheel_without_proof:
        raise RuntimeError('Retained lint wheel has no unique attempt-matched proof')
    return None


def verify(api, requested, dist):
    requested = sha(requested)
    producer = sha((dist / "producer-commit.txt").read_text().strip())
    tree = sha((dist / "producer-tree.txt").read_text().strip())
    for commit in {requested, producer}:
        info = api.get(f"git/commits/{commit}")
        if info["sha"] != commit or info["tree"]["sha"] != tree:
            raise RuntimeError("Producer and requested commit do not have the same source tree")
    (wheel,) = dist.glob("*.whl")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    if (dist / "wheel.sha256").read_text().strip() != f"{digest}  {wheel.name}":
        raise RuntimeError("Wheel does not match the producer digest")
    print(f"Requested commit {requested}; producer checkout {producer}; common tree {tree}; wheel SHA256 {digest}")


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    api = GitHubApi(repo, os.environ["GH_TOKEN"])
    requested = os.environ["REQUESTED_COMMIT"]
    if sys.argv[1:] == ["select"]:
        selection = select(api, repo, requested)
        if selection is None:
            if requested or os.environ['GITHUB_EVENT_NAME'] != 'schedule':
                raise RuntimeError('No completed lint wheel for dispatch')
            notice = 'NOT RUN: no lint wheel within retention'
            print(notice)
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
                print(notice, file=summary)
            return
        commit, run, artifact = selection
        print(f"Windows install-command start: commit {commit}; lint run {run}; artifact {artifact}")
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            print(f"commit={commit}\nrun={run}\nartifact={artifact}", file=out)
    elif sys.argv[1:] == ["verify"]:
        verify(api, requested, Path("dist"))
    else:
        raise SystemExit("Expected select or verify")


if __name__ == "__main__":
    main()
