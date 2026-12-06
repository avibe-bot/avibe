#!/usr/bin/env python3
"""Admit one branch build using only GitHub control-plane metadata, before downloading it."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
REPO = "avibe-bot/avibe"
WORKFLOW = ".github/workflows/desktop-package.yml"
JOB = "Unsigned Apple silicon acceptance app"
ARTIFACT = "unsigned-acceptance-app.tar"
PUSHERS = json.loads((HERE / "acceptance-pushers.json").read_bytes())
NUM = r"(?:0|[1-9][0-9]*)"


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def validate(commit: str, run_id: str, version: str) -> None:
    require(re.fullmatch(r"[0-9a-f]{40}", commit) is not None, "expected lowercase 40-hex commit")
    require(re.fullmatch(r"[1-9][0-9]{0,15}", run_id) is not None and int(run_id) < 2**53, "invalid numeric build run ID")
    require(len(version) <= 80 and re.fullmatch(rf"{NUM}\.{NUM}\.{NUM}-acceptance\.{NUM}", version) is not None,
            "expected X.Y.Z-acceptance.N")


def github(path: str):
    result = subprocess.run(["gh", "api", "--method", "GET", f"repos/{REPO}/{path}"], check=True, stdout=subprocess.PIPE)
    return json.loads(result.stdout)


def admit(commit: str, run_id: str, version: str) -> dict:
    validate(commit, run_id, version)
    run = github(f"actions/runs/{run_id}")
    require(run["id"] == int(run_id) and run["event"] == "workflow_dispatch" and run["path"] == WORKFLOW
            and run["status"] == "completed" and run["conclusion"] == "success" and run["head_sha"] == commit
            and run["run_attempt"] == 1 and run["repository"]["full_name"] == REPO
            and run["head_repository"]["id"] == run["repository"]["id"], "unexpected build run, commit, repository or attempt")
    branch = run["head_branch"]
    require(isinstance(branch, str) and re.fullmatch(r"acceptance/[A-Za-z0-9][A-Za-z0-9._/-]{0,159}", branch) is not None,
            "expected acceptance branch")
    ref = "refs/heads/" + branch
    activity = github("activity?" + urlencode(dict(ref=ref, direction="desc", per_page=1)))
    require(len(activity) == 1, "missing GitHub push activity")
    push = activity[0]
    require(push["ref"] == ref and push["after"] == commit and push["activity_type"] in {"push", "force_push", "branch_creation"}
            and datetime.fromisoformat(push["timestamp"]) <= datetime.fromisoformat(run["created_at"]),
            "branch changed, or no matching push before dispatch")
    actor = push["actor"]
    require(actor["login"] in PUSHERS and actor["id"] == PUSHERS[actor["login"]], "pusher is not on master's allowlist")
    # head_branch is a short name on the API. Bind it to a job whose GitHub-
    # evaluated condition requires refs/heads/acceptance/, not a same-named tag.
    # A job display name alone isn't evidence if the branch can rewrite the YAML.
    source = (ROOT / WORKFLOW).read_bytes()
    blob = hashlib.sha1(f"blob {len(source)}\0".encode() + source).hexdigest()
    require(github(f"contents/{WORKFLOW}?ref={quote(commit)}")["sha"] == blob, "build workflow differs from signing master")
    jobs = github(f"actions/runs/{run_id}/attempts/1/jobs?per_page=100")
    require(jobs["total_count"] == len(jobs["jobs"]) and [j["conclusion"] for j in jobs["jobs"] if j["name"] == JOB] == ["success"],
            "missing successful branch-only unsigned job")
    listing = github(f"actions/runs/{run_id}/artifacts?name={ARTIFACT}&per_page=2")
    require(listing["total_count"] == len(listing["artifacts"]) == 1, "expected exactly one unsigned app artifact")
    item = listing["artifacts"][0]
    require(item["name"] == ARTIFACT and item["expired"] is False and 0 < item["size_in_bytes"] <= 2 << 30
            and isinstance(item["id"], int) and 0 < item["id"] < 2**53
            and re.fullmatch(r"sha256:[a-f0-9]{64}", item["digest"]) is not None, "unexpected artifact metadata")
    return dict(commit=commit, branch=branch, pusher=actor["login"], build_run=run_id, version=version,
                artifact_id=item["id"], artifact_sha256=item["digest"][7:])


def main() -> None:
    result = admit(os.environ["ACCEPTANCE_COMMIT"], os.environ["BUILD_RUN_ID"], os.environ["ACCEPTANCE_VERSION"])
    (Path(os.environ["RUNNER_TEMP"]) / "acceptance-build.json").write_text(json.dumps(result, sort_keys=True) + "\n")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
        print(f"artifact_id={result['artifact_id']}\nartifact_sha256={result['artifact_sha256']}", file=out)
    print(f"Admitted {result['branch']} at {result['commit']}, pushed by {result['pusher']}; build run {result['build_run']}.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, TypeError, KeyError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"Build admission refused: {error!r}")
