"""Select and verify a Windows Desktop package (and optional lint wheel overlay).

Consumes the existing desktop-package.yml / desktop-release.yml Windows x64
artifact (`avibe-desktop-<version>-x86_64-pc-windows-msvc`) and verifies its
SHA-256 sums and Git source tree before installation. Never substitutes another
commit silently on dispatch.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys

if __package__:
    from .ci_release_backstop import GitHubApi
    from . import windows_install_wheel_proof as wheel_proof
else:
    from ci_release_backstop import GitHubApi
    import windows_install_wheel_proof as wheel_proof


TARGET = "x86_64-pc-windows-msvc"
MASTER_COMMIT_LIMIT = 100
RUN_LIMIT = 15
ARTIFACT_RE = re.compile(
    r"^avibe-desktop-(?P<version>\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)-x86_64-pc-windows-msvc$"
)
RC_VERSION_RE = re.compile(r"^(?P<base>\d+\.\d+\.\d+)-rc\.(?P<rc>\d+)$")
STABLE_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
PACKAGE_JOBS = {
    "desktop-package.yml": ("x86_64-pc-windows-msvc",),
    "desktop-release.yml": ("finalize-inner-windows", "windows-updater-finalize", "certum-windows-sign"),
}


def sha(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("Expected a full lowercase Git commit or tree ID")
    return value


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tag_from_release_version(version: str) -> str | None:
    if match := RC_VERSION_RE.fullmatch(version):
        return f"gh-v{match.group('base')}rc{match.group('rc')}"
    if STABLE_VERSION_RE.fullmatch(version):
        return f"v{version}"
    return None


def _peel_tag_commit(api: GitHubApi, tag: str) -> str | None:
    try:
        ref = api.get(f"git/ref/tags/{tag}")
    except RuntimeError:
        return None
    obj = ref.get("object") or {}
    obj_type = obj.get("type")
    obj_sha = obj.get("sha")
    for _ in range(5):
        if obj_type == "commit" and isinstance(obj_sha, str) and re.fullmatch(r"[0-9a-f]{40}", obj_sha):
            return obj_sha
        if obj_type != "tag" or not isinstance(obj_sha, str):
            return None
        try:
            tag_obj = api.get(f"git/tags/{obj_sha}")
        except RuntimeError:
            return None
        obj = tag_obj.get("object") or {}
        obj_type = obj.get("type")
        obj_sha = obj.get("sha")
    return None


def _commit_tree(api: GitHubApi, commit: str, cache: dict[str, str]) -> str:
    commit = sha(commit)
    if commit not in cache:
        info = api.get(f"git/commits/{commit}")
        if info.get("sha") != commit:
            raise RuntimeError(f"Unexpected commit metadata for {commit}")
        cache[commit] = sha(info["tree"]["sha"])
    return cache[commit]


def _list_package_candidates(api: GitHubApi, repo: str) -> list[dict[str, object]]:
    """Return newest-first retained Windows Desktop packages built from master."""
    candidates: list[dict[str, object]] = []
    for workflow_file, allowed_jobs in PACKAGE_JOBS.items():
        workflow_id = api.get(f"actions/workflows/{workflow_file}")["id"]
        runs = api.get(
            f"actions/workflows/{workflow_id}/runs",
            query={"branch": "master", "status": "completed", "per_page": RUN_LIMIT},
        )["workflow_runs"]
        for run_info in runs:
            if not (
                run_info.get("workflow_id") == workflow_id
                and run_info.get("status") == "completed"
                and run_info.get("conclusion") == "success"
                and run_info.get("head_branch") == "master"
                and (run_info.get("head_repository") or {}).get("full_name") == repo
            ):
                continue
            if workflow_file == "desktop-package.yml" and run_info.get("event") != "workflow_dispatch":
                continue
            run_id = int(run_info["id"])
            attempt = int(run_info["run_attempt"])
            artifacts = api.get(f"actions/runs/{run_id}/artifacts", query={"per_page": 100})["artifacts"]
            live = [
                art
                for art in artifacts
                if not art.get("expired") and ARTIFACT_RE.fullmatch(str(art.get("name", "")))
            ]
            if not live:
                continue
            jobs = api.get(f"actions/runs/{run_id}/attempts/{attempt}/jobs", query={"per_page": 100})["jobs"]
            matching_jobs = [
                job
                for job in jobs
                if job.get("name") in allowed_jobs and job.get("conclusion") == "success"
            ]
            matched: list[tuple[dict[str, object], dict[str, object]]] = []
            for job in matching_jobs:
                started = job.get("started_at")
                completed = job.get("completed_at")
                if not started or not completed:
                    continue
                for art in live:
                    created = art.get("created_at")
                    if created and started <= created <= completed:
                        matched.append((job, art))
            if len(matched) != 1:
                continue
            _, art = matched[0]
            version = ARTIFACT_RE.fullmatch(str(art["name"])).group("version")
            if workflow_file == "desktop-package.yml":
                package_commit = sha(run_info["head_sha"])
            else:
                tag = _tag_from_release_version(version)
                package_commit = _peel_tag_commit(api, tag) if tag else None
                if not package_commit:
                    continue
            candidates.append(
                {
                    "workflow": workflow_file,
                    "run": run_id,
                    "artifact": str(int(art["id"])),
                    "artifact_name": str(art["name"]),
                    "version": version,
                    "commit": package_commit,
                    "created_at": str(art["created_at"]),
                }
            )
    candidates.sort(key=lambda item: str(item["created_at"]), reverse=True)
    return candidates


def _master_commits(api: GitHubApi, cache: dict[str, str]) -> list[str]:
    rows = api.get("commits", query={"sha": "master", "per_page": MASTER_COMMIT_LIMIT})
    commits: list[str] = []
    for row in rows:
        commit_sha = sha(row["sha"])
        tree = ((row.get("commit") or {}).get("tree") or {}).get("sha")
        if isinstance(tree, str) and re.fullmatch(r"[0-9a-f]{40}", tree):
            cache[commit_sha] = tree
        commits.append(commit_sha)
    return commits


def select(
    api: GitHubApi,
    repo: str,
    requested: str,
    *,
    overlay: bool = False,
) -> dict[str, str] | None:
    tree_cache: dict[str, str] = {}
    candidates = _list_package_candidates(api, repo)

    if overlay:
        if not requested:
            raise RuntimeError("Overlay mode requires a full requested commit SHA")
        requested_sha = sha(requested)
        master_commits = set(_master_commits(api, tree_cache))
        base = next((item for item in candidates if item["commit"] in master_commits), None)
        if base is None:
            raise RuntimeError("No retained master Windows Desktop package available for overlay")
        wheel_selection = wheel_proof.select(api, repo, requested_sha)
        if wheel_selection is None:
            raise RuntimeError("No completed lint wheel for requested commit")
        wheel_commit, wheel_run, wheel_artifact = wheel_selection
        return {
            "package_commit": str(base["commit"]),
            "package_run": str(base["run"]),
            "package_artifact": str(base["artifact"]),
            "package_name": str(base["artifact_name"]),
            "commit": wheel_commit,
            "wheel_run": str(wheel_run),
            "wheel_artifact": wheel_artifact,
            "overlay": "true",
        }

    if requested:
        requested_sha = sha(requested)
        requested_tree = _commit_tree(api, requested_sha, tree_cache)
        for item in candidates:
            if _commit_tree(api, str(item["commit"]), tree_cache) == requested_tree:
                return {
                    "package_commit": str(item["commit"]),
                    "package_run": str(item["run"]),
                    "package_artifact": str(item["artifact"]),
                    "package_name": str(item["artifact_name"]),
                    "commit": requested_sha,
                    "wheel_run": "",
                    "wheel_artifact": "",
                    "overlay": "false",
                }
        return None

    master_commits = _master_commits(api, tree_cache)
    by_tree: dict[str, dict[str, object]] = {}
    for item in candidates:
        tree = _commit_tree(api, str(item["commit"]), tree_cache)
        by_tree.setdefault(tree, item)
    for master_commit in master_commits:
        tree = _commit_tree(api, master_commit, tree_cache)
        if tree in by_tree:
            item = by_tree[tree]
            return {
                "package_commit": str(item["commit"]),
                "package_run": str(item["run"]),
                "package_artifact": str(item["artifact"]),
                "package_name": str(item["artifact_name"]),
                "commit": master_commit,
                "wheel_run": "",
                "wheel_artifact": "",
                "overlay": "false",
            }
    return None


def verify(
    api: GitHubApi,
    package_commit: str,
    requested_commit: str,
    package_dir: Path,
    *,
    overlay: bool = False,
    wheel_dir: Path | None = None,
) -> dict[str, str]:
    package_commit = sha(package_commit)
    requested_commit = sha(requested_commit)

    sums_files = sorted(package_dir.glob(f"Avibe_*_{TARGET}.SHA256SUMS"))
    if len(sums_files) != 1 or sums_files[0].is_symlink():
        raise RuntimeError(f"Expected exactly one {TARGET} SHA256SUMS file in {package_dir}")
    sums_path = sums_files[0]
    prefix = sums_path.name.removesuffix(".SHA256SUMS")
    expected_names = {
        f"{prefix}.exe",
        f"{prefix}.runtime-manifest.json",
        f"{prefix}.SOURCE.json",
        f"{prefix}.SIGNATURE",
    }

    parsed_sums: dict[str, str] = {}
    for raw_line in sums_path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        parts = raw_line.split("  ", 1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            raise RuntimeError("Malformed Desktop package SHA256SUMS line")
        digest_hex, name = parts
        if name in parsed_sums:
            raise RuntimeError(f"Duplicate SHA256SUMS entry: {name}")
        parsed_sums[name] = digest_hex
    if set(parsed_sums) != expected_names:
        raise RuntimeError("Desktop package SHA256SUMS does not match the expected asset set")

    for name, expected_digest in sorted(parsed_sums.items()):
        path = package_dir / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(f"Missing, empty, or non-regular Desktop package asset: {name}")
        actual_digest = _sha256_file(path)
        if actual_digest != expected_digest:
            raise RuntimeError(f"Desktop package digest mismatch for {name}")

    source = json.loads((package_dir / f"{prefix}.SOURCE.json").read_text(encoding="utf-8"))
    if not isinstance(source, dict) or source.get("target") != TARGET:
        raise RuntimeError("Desktop package SOURCE.json target mismatch")
    source_sha = sha(source.get("source_sha"))

    manifest = json.loads((package_dir / f"{prefix}.runtime-manifest.json").read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or manifest.get("os") != "windows"
        or manifest.get("arch") != "x86_64"
        or not isinstance(manifest.get("runtime_version"), str)
        or not manifest["runtime_version"]
        or not re.fullmatch(r"[0-9a-f]{64}", str(manifest.get("archive_sha256")))
    ):
        raise RuntimeError("Desktop package runtime-manifest.json is invalid")

    tree_cache: dict[str, str] = {}
    package_tree = _commit_tree(api, package_commit, tree_cache)
    source_tree = _commit_tree(api, source_sha, tree_cache)
    if package_tree != source_tree:
        raise RuntimeError("Desktop package SOURCE.json commit does not match selected package tree")

    if overlay:
        if wheel_dir is None:
            raise RuntimeError("Overlay verification requires a wheel directory")
        wheel_proof.verify(api, requested_commit, wheel_dir)
        banner = f"bundle of master {source_sha} + wheel of {requested_commit}"
        print(banner, flush=True)
    else:
        requested_tree = _commit_tree(api, requested_commit, tree_cache)
        if requested_tree != source_tree:
            raise RuntimeError("Desktop package and requested commit do not have the same source tree")
        banner = f"bundle of master {source_sha}, unmodified"
        print(banner, flush=True)
        print(
            f"Requested commit {requested_commit}; package source {source_sha}; "
            f"common tree {source_tree}; installer SHA256 {parsed_sums[f'{prefix}.exe']}",
            flush=True,
        )

    return {
        "banner": banner,
        "installer": str((package_dir / f"{prefix}.exe").resolve()),
        "manifest": str((package_dir / f"{prefix}.runtime-manifest.json").resolve()),
        "runtime_version": str(manifest["runtime_version"]),
        "archive_sha256": str(manifest["archive_sha256"]),
        "source_sha": source_sha,
    }


def _append_summary(text: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            print(text, file=summary)


def main() -> None:
    repo = os.environ["GITHUB_REPOSITORY"]
    api = GitHubApi(repo, os.environ["GH_TOKEN"])
    requested = os.environ.get("REQUESTED_COMMIT", "").strip()
    overlay = os.environ.get("OVERLAY_WHEEL", "").strip().lower() == "true"

    if sys.argv[1:] == ["select"]:
        selection = select(api, repo, requested, overlay=overlay)
        if selection is None:
            notice = "NOT RUN: no package for this tree"
            print(notice, flush=True)
            _append_summary(notice)
            if requested or os.environ.get("GITHUB_EVENT_NAME") != "schedule":
                raise RuntimeError(notice)
            return
        if selection["overlay"] == "true":
            print(
                f"Windows Desktop bundle device-ready (overlay): bundle of master "
                f"{selection['package_commit']} (run {selection['package_run']}, artifact {selection['package_artifact']}) "
                f"+ wheel of {selection['commit']} (run {selection['wheel_run']}, artifact {selection['wheel_artifact']})",
                flush=True,
            )
        else:
            print(
                f"Windows Desktop bundle device-ready: commit {selection['commit']}; "
                f"package commit {selection['package_commit']} (run {selection['package_run']}, "
                f"artifact {selection['package_artifact']} {selection['package_name']})",
                flush=True,
            )
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            for key in (
                "commit",
                "package_commit",
                "package_run",
                "package_artifact",
                "wheel_run",
                "wheel_artifact",
                "overlay",
            ):
                print(f"{key}={selection[key]}", file=out)
    elif sys.argv[1:] == ["verify"]:
        package_commit = os.environ["PACKAGE_COMMIT"].strip()
        wheel_dir = Path("wheel-dist") if overlay else None
        result = verify(
            api,
            package_commit,
            requested,
            Path("desktop-pkg"),
            overlay=overlay,
            wheel_dir=wheel_dir,
        )
        _append_summary(result["banner"])
    else:
        raise SystemExit("Expected select or verify")


if __name__ == "__main__":
    main()
