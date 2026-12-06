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
RUN_LIMIT = 15
NOT_RUN_NOTICE = "NOT RUN: no package for this tree — this job did NOT RUN and is not a pass."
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


def _bundle_label(tag: str, source_sha: str) -> str:
    origin = tag.strip() if isinstance(tag, str) and tag.strip() else "master"
    return f"bundle of {origin} {source_sha}"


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


def _commit_info(api: GitHubApi, commit: str, cache: dict[str, dict[str, object]]) -> dict[str, object]:
    commit = sha(commit)
    if commit not in cache:
        info = api.get(f"git/commits/{commit}")
        if info.get("sha") != commit:
            raise RuntimeError(f"Unexpected commit metadata for {commit}")
        sha(info["tree"]["sha"])
        cache[commit] = info
    return cache[commit]


def _commit_tree(api: GitHubApi, commit: str, cache: dict[str, dict[str, object]]) -> str:
    return sha(_commit_info(api, commit, cache)["tree"]["sha"])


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
                tag = ""
                package_commit = sha(run_info["head_sha"])
            else:
                tag = _tag_from_release_version(version) or ""
                package_commit = _peel_tag_commit(api, tag) if tag else None
                if not package_commit:
                    continue
            candidates.append(
                {
                    "workflow": workflow_file,
                    "tag": tag,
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


def select(
    api: GitHubApi,
    repo: str,
    requested: str,
    *,
    overlay: bool = False,
) -> dict[str, str] | None:
    commit_cache: dict[str, dict[str, object]] = {}
    candidates = _list_package_candidates(api, repo)

    if overlay:
        if not requested:
            raise RuntimeError("Overlay mode requires a full requested commit SHA")
        requested_sha = sha(requested)
        if not candidates:
            raise RuntimeError("No retained Windows Desktop package available for overlay")
        base = candidates[0]
        wheel_selection = wheel_proof.select(api, repo, requested_sha)
        if wheel_selection is None:
            raise RuntimeError("No completed lint wheel for requested commit")
        wheel_commit, wheel_run, wheel_artifact = wheel_selection
        return {
            "package_commit": str(base["commit"]),
            "package_tag": str(base["tag"]),
            "package_run": str(base["run"]),
            "package_artifact": str(base["artifact"]),
            "package_name": str(base["artifact_name"]),
            "commit": wheel_commit,
            "wheel_run": str(wheel_run),
            "wheel_artifact": wheel_artifact,
            "wheel_source": "requested",
            "overlay": "true",
        }

    if requested:
        requested_sha = sha(requested)
        requested_tree = _commit_tree(api, requested_sha, commit_cache)
        for item in candidates:
            if _commit_tree(api, str(item["commit"]), commit_cache) == requested_tree:
                return {
                    "package_commit": str(item["commit"]),
                    "package_tag": str(item["tag"]),
                    "package_run": str(item["run"]),
                    "package_artifact": str(item["artifact"]),
                    "package_name": str(item["artifact_name"]),
                    "commit": requested_sha,
                    "wheel_run": "",
                    "wheel_artifact": "",
                    "wheel_source": "",
                    "overlay": "false",
                }
        return None

    # Nightly schedule: pair the newest retained Desktop package with the newest
    # retained master lint wheel (unmodified if their trees already match,
    # otherwise overlaying master's wheel onto the newest released Desktop package).
    if not candidates:
        return None
    base = candidates[0]
    wheel_selection = wheel_proof.select(api, repo, "")
    if wheel_selection is None:
        return None
    master_commit, wheel_run, wheel_artifact = wheel_selection
    if _commit_tree(api, str(base["commit"]), commit_cache) == _commit_tree(api, master_commit, commit_cache):
        return {
            "package_commit": str(base["commit"]),
            "package_tag": str(base["tag"]),
            "package_run": str(base["run"]),
            "package_artifact": str(base["artifact"]),
            "package_name": str(base["artifact_name"]),
            "commit": master_commit,
            "wheel_run": "",
            "wheel_artifact": "",
            "wheel_source": "",
            "overlay": "false",
        }
    return {
        "package_commit": str(base["commit"]),
        "package_tag": str(base["tag"]),
        "package_run": str(base["run"]),
        "package_artifact": str(base["artifact"]),
        "package_name": str(base["artifact_name"]),
        "commit": master_commit,
        "wheel_run": str(wheel_run),
        "wheel_artifact": wheel_artifact,
        "wheel_source": "master",
        "overlay": "true",
    }


def _verify_overlay_wheel(
    api: GitHubApi,
    requested_commit: str,
    wheel_dir: Path,
    commit_cache: dict[str, dict[str, object]],
    *,
    wheel_source: str = "requested",
) -> str:
    """Verify an overlay lint wheel: exact tree OR 2-parent PR merge whose 2nd parent is requested."""
    requested = sha(requested_commit)
    producer = sha((wheel_dir / "producer-commit.txt").read_text(encoding="utf-8").strip())
    recorded_tree = sha((wheel_dir / "producer-tree.txt").read_text(encoding="utf-8").strip())

    wheels = list(wheel_dir.glob("*.whl"))
    if len(wheels) != 1 or wheels[0].is_symlink():
        raise RuntimeError(f"Expected exactly one lint wheel in {wheel_dir}")
    wheel = wheels[0]
    digest = _sha256_file(wheel)
    if (wheel_dir / "wheel.sha256").read_text(encoding="utf-8").strip() != f"{digest}  {wheel.name}":
        raise RuntimeError("Wheel does not match the producer digest")

    producer_info = _commit_info(api, producer, commit_cache)
    producer_tree = sha(producer_info["tree"]["sha"])
    if producer_tree != recorded_tree:
        raise RuntimeError("Producer commit tree does not match producer-tree.txt")

    requested_tree = _commit_tree(api, requested, commit_cache)
    if requested_tree == recorded_tree:
        label = f"wheel of master {requested}" if wheel_source == "master" else f"wheel of {requested}"
        print(
            f"Overlay wheel verified (exact tree): requested {requested}; producer {producer}; "
            f"tree {recorded_tree}; wheel SHA256 {digest}",
            flush=True,
        )
        return label

    # Pull-request lint runs build GitHub's synthetic two-parent merge commit
    # (parents = [base, pr_head]). Accept only an exact two-parent merge whose
    # second parent is the requested commit.
    parents = producer_info.get("parents") or []
    if not isinstance(parents, list) or len(parents) != 2:
        raise RuntimeError(
            f"Producer commit {producer} does not match requested tree and is not a two-parent merge commit"
        )
    first_parent = sha((parents[0] or {}).get("sha"))
    second_parent = sha((parents[1] or {}).get("sha"))
    if second_parent != requested:
        raise RuntimeError(
            f"Merge producer {producer} second parent {second_parent} does not match requested {requested}"
        )
    print(
        f"Overlay wheel verified (PR merge): requested {requested}; merge producer {producer} "
        f"(onto {first_parent}); tree {recorded_tree}; wheel SHA256 {digest}",
        flush=True,
    )
    return f"wheel of merge of {requested} onto {first_parent}"


def verify(
    api: GitHubApi,
    package_commit: str,
    requested_commit: str,
    package_dir: Path,
    *,
    overlay: bool = False,
    wheel_dir: Path | None = None,
    wheel_source: str = "requested",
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

    # Older updater packages and manual builds have only the four installer
    # entries. Signed sums also cover both final updater manifest files; the
    # Windows payload is already the .exe. This CI proof checks hashes, not trust.
    if (package_dir / f"{prefix}.SHA256SUMS.sig").exists():
        expected_names.update({f"desktop-update-{TARGET}.json", f"desktop-update-{TARGET}.json.sig"})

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
    source_tag = str(source.get("tag") or "").strip()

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

    commit_cache: dict[str, dict[str, object]] = {}
    package_tree = _commit_tree(api, package_commit, commit_cache)
    source_tree = _commit_tree(api, source_sha, commit_cache)
    if package_tree != source_tree:
        raise RuntimeError("Desktop package SOURCE.json commit does not match selected package tree")

    bundle = _bundle_label(source_tag, source_sha)
    if overlay:
        if wheel_dir is None:
            raise RuntimeError("Overlay verification requires a wheel directory")
        wheel_label = _verify_overlay_wheel(
            api,
            requested_commit,
            wheel_dir,
            commit_cache,
            wheel_source=wheel_source,
        )
        banner = f"{bundle} + {wheel_label}"
        print(banner, flush=True)
    else:
        requested_tree = _commit_tree(api, requested_commit, commit_cache)
        if requested_tree != source_tree:
            raise RuntimeError("Desktop package and requested commit do not have the same source tree")
        banner = f"{bundle}, unmodified"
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
        "tag": source_tag,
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
            print(NOT_RUN_NOTICE, flush=True)
            _append_summary(NOT_RUN_NOTICE)
            if requested or os.environ.get("GITHUB_EVENT_NAME") != "schedule":
                raise RuntimeError(NOT_RUN_NOTICE)
            return
        bundle = _bundle_label(selection["package_tag"], selection["package_commit"])
        if selection["overlay"] == "true":
            wheel_desc = (
                f"wheel of master {selection['commit']}"
                if selection["wheel_source"] == "master"
                else f"wheel of {selection['commit']}"
            )
            print(
                f"Windows Desktop bundle device-ready (overlay): {bundle} "
                f"(run {selection['package_run']}, artifact {selection['package_artifact']}) + "
                f"{wheel_desc} (run {selection['wheel_run']}, artifact {selection['wheel_artifact']})",
                flush=True,
            )
        else:
            print(
                f"Windows Desktop bundle device-ready: {bundle}, unmodified "
                f"(commit {selection['commit']}, run {selection['package_run']}, "
                f"artifact {selection['package_artifact']} {selection['package_name']})",
                flush=True,
            )
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            for key in (
                "commit",
                "package_commit",
                "package_tag",
                "package_run",
                "package_artifact",
                "wheel_run",
                "wheel_artifact",
                "wheel_source",
                "overlay",
            ):
                print(f"{key}={selection[key]}", file=out)
    elif sys.argv[1:] == ["verify"]:
        package_commit = os.environ["PACKAGE_COMMIT"].strip()
        wheel_dir = Path("wheel-dist") if overlay else None
        wheel_source = os.environ.get("WHEEL_SOURCE", "requested").strip() or "requested"
        result = verify(
            api,
            package_commit,
            requested,
            Path("desktop-pkg"),
            overlay=overlay,
            wheel_dir=wheel_dir,
            wheel_source=wheel_source,
        )
        _append_summary(result["banner"])
        output_path = os.environ.get("GITHUB_OUTPUT")
        if output_path:
            with open(output_path, "a", encoding="utf-8") as out:
                print(f"banner={result['banner']}", file=out)
    else:
        raise SystemExit("Expected select or verify")


if __name__ == "__main__":
    main()
