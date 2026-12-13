from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ("release_ai.yml", "publish.yml")


def _workflow(name: str) -> dict:
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def test_workflows_never_resolve_show_runtime_from_a_branch() -> None:
    repo = "avibe-bot/vibe-show-runtime"
    for path in (ROOT / ".github/workflows").iterdir():
        if path.suffix not in {".yml", ".yaml"}:
            continue
        if "vibe-show-runtime" not in path.read_text(encoding="utf-8").lower() and path.name not in WORKFLOWS:
            continue
        workflow = _workflow(path.name)
        # Only checkout may name the source repository. Ignore YAML comments
        # and the similarly named vibe-show-runtime-node-* archive files.
        references = re.findall(r"\bvibe-show-runtime\b(?!-node-)", str(workflow), re.IGNORECASE)
        checkouts = [
            step["with"] for job in workflow["jobs"].values()
            for step in job.get("steps", []) if step.get("uses", "").startswith("actions/checkout@")
            and step.get("with", {}).get("repository", "").lower() == repo
        ]
        assert len(references) == len(checkouts), path.name
        if path.name in WORKFLOWS:
            assert len(checkouts) == 1
            assert checkouts[0]["ref"] == "${{ needs.resolve-show-runtime-ref.outputs.ref }}"
        else:
            # The lint router fixture has its own fixed producer commit.
            for checkout in checkouts:
                assert re.fullmatch(r"[0-9a-f]{40}", checkout["ref"]), path.name


@pytest.mark.parametrize("workflow_name", WORKFLOWS)
def test_release_resolves_pin_from_verified_source(workflow_name: str) -> None:
    pin_path = "scripts/show_runtime_source_pin.json"
    pin = json.loads((ROOT / pin_path).read_text(encoding="utf-8"))
    assert re.fullmatch(r"[0-9a-f]{40}", pin["commit"])
    assert re.fullmatch(r"[0-9a-f]{64}", pin["lock_sha256"])
    resolver = _workflow(workflow_name)["jobs"]["resolve-show-runtime-ref"]
    checkout, resolve = resolver["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["ref"] == "${{ needs.release-backstop.outputs.source_sha }}"
    assert {pin_path, "scripts/show_runtime_canonical.py"} <= set(checkout["with"]["sparse-checkout"].splitlines())
    assert resolve["run"] == 'python3 -I scripts/show_runtime_canonical.py resolve-pin --output "$GITHUB_OUTPUT"'
    for key in ("ref", "lock_sha"):
        assert resolver["outputs"][key] == "${{ steps." + resolve["id"] + ".outputs." + key + " }}"


@pytest.mark.parametrize("workflow_name", WORKFLOWS)
def test_release_bundle_keeps_native_shell_separate_from_router_export(workflow_name: str) -> None:
    workflow = _workflow(workflow_name)
    job = workflow["jobs"]["show-runtime-bundles"]
    steps = job["steps"]
    build, = [step for step in steps if step.get("name") == "Build Show Runtime bundle"]
    export, = [step for step in steps if step.get("name") == "Export Show Runtime router"]
    upload, = [step for step in steps if step.get("name") == "Upload Show Runtime bundle"]

    # Bash prepends Git for Windows' GNU tar, which reads C:/D: as remote hosts.
    # Windows must keep its default pwsh environment for the existing bundler.
    for owner in (workflow, job):
        assert "shell" not in owner.get("defaults", {}).get("run", {})
    if workflow_name == "publish.yml":
        assert build["if"] == "steps.canonical.outputs.reused != 'true'"
    else:
        assert job["if"] == "needs.resolve-show-runtime-canonical.outputs.reused != 'true'"
        assert "if" not in build
    assert build["run"].splitlines() == [
        "npm ci",
        "npm run build",
        "npm run bundle:vibe-remote",
        "cp dist/vibe-show-runtime-node-*.tgz .",
        "git rev-parse HEAD > show-runtime-ref-${{ matrix.artifact }}.txt",
    ]
    assert export["shell"] == "bash"
    assert "npm" not in export["run"] and "tar " not in export["run"]
    assert steps.index(build) < steps.index(export) < steps.index(upload)
    assert all(not step.get("continue-on-error") for step in (build, export, upload))
    assert set(upload["with"]["path"].splitlines()) == {
        "vibe-show-runtime-node-*.tgz",
        "show-runtime-ref-${{ matrix.artifact }}.txt",
        "show-router-${{ matrix.artifact }}.tsx",
        "show-runtime-identity-${{ matrix.artifact }}.json",
    }
    canonical, = [step for step in steps if step.get("name") == "Upload fresh canonical Show Runtime bundle"]
    if workflow_name == "publish.yml":
        reuse = next(step for step in steps if step.get("name") == "Reuse trusted canonical Show Runtime bundle when identity matches")
        assert reuse["id"] == "canonical"
        assert "show_runtime_canonical.py verify" in reuse["run"]
        assert "gh run download" in reuse["run"]
        assert canonical["if"] == "steps.canonical.outputs.reused != 'true'"
    else:
        assert "if" not in canonical
        lookup = workflow["jobs"]["resolve-show-runtime-canonical"]
        assert lookup["runs-on"] == "ubuntu-latest"
        assert lookup["steps"][0]["with"]["ref"] == "${{ github.sha }}"
        tooling = next(step for step in steps if step.get("name") == "Checkout Avibe release tooling")
        assert tooling["with"]["ref"] == "${{ github.sha }}"
        reuse = next(step for step in lookup["steps"] if step.get("id") == "reuse")
        assert "show_runtime_canonical.py reuse-set" in reuse["run"]
        assert "--node-version \"v$SHOW_RUNTIME_NODE_VERSION\"" in reuse["run"]
        assert "$(node" not in reuse["run"] and "$(npm" not in reuse["run"]
    assert canonical["with"]["retention-days"] == 30
    assert {entry["artifact"] for entry in job["strategy"]["matrix"]["include"]} == {
        "linux-x64", "linux-arm64", "darwin-x64", "darwin-arm64", "win32-x64", "win32-arm64",
    }


@pytest.mark.parametrize(("gate", "canonical", "reused", "native", "cancelled", "allowed"), [
    ("success", "success", "true", "skipped", False, True),
    ("success", "success", "false", "success", False, True),
    ("success", "success", "false", "skipped", False, False),
    ("success", "success", "false", "failure", False, False),
    ("success", "success", "true", "success", False, False),
    ("success", "success", "", "success", False, False),
    ("success", "failure", "true", "skipped", False, False),
    ("failure", "success", "true", "skipped", False, False),
    ("success", "success", "true", "skipped", True, False),
])
def test_core_packaging_requires_exactly_one_complete_runtime_path(gate, canonical, reused, native, cancelled, allowed):
    # Execute the actual DAG condition. An Actions skipped matrix is success
    # only on the proven reuse path, never a substitute for failed native work.
    expression = _workflow("release_ai.yml")["jobs"]["build-assets"]["if"]
    values = {
        "needs.release-backstop.result": gate,
        "needs.resolve-show-runtime-canonical.result": canonical,
        "needs.resolve-show-runtime-canonical.outputs.reused": reused,
        "needs.show-runtime-bundles.result": native,
    }
    expression = expression.strip().removeprefix("${{").removesuffix("}}")
    for key, value in values.items():
        expression = expression.replace(key, repr(value))
    expression = expression.replace("always()", "True").replace("!cancelled()", repr(not cancelled))
    expression = expression.replace("&&", "and").replace("||", "or")
    assert eval(" ".join(expression.split()), {"__builtins__": {}}, {}) is allowed


#: GitHub-hosted runner labels that build each Show Runtime platform natively, by OS and architecture. Retired
#: images (``macos-13``; ``macos-14``, browned out from 2026-10 and removed on 2026-11-02 per
#: actions/runner-images#13518) are absent: a release matrix entry on one is cancelled and the release fails.
SUPPORTED_RUNNERS = {
    "linux-x64": {"ubuntu-latest", "ubuntu-24.04"},
    "linux-arm64": {"ubuntu-24.04-arm"},
    "darwin-x64": {"macos-15-intel"},
    "darwin-arm64": {"macos-15", "macos-26"},
    "win32-x64": {"windows-latest", "windows-2025"},
    "win32-arm64": {"windows-11-arm"},
}


@pytest.mark.parametrize("workflow_name", WORKFLOWS)
def test_each_show_runtime_bundle_builds_on_a_supported_runner_of_its_own_platform(workflow_name: str) -> None:
    """A bundle installs its platform's native packages (esbuild, Rollup, Tailwind's oxide) on the runner that
    builds it, so each platform needs a live runner of that OS and architecture."""

    matrix = _workflow(workflow_name)["jobs"]["show-runtime-bundles"]["strategy"]["matrix"]["include"]

    for entry in matrix:
        assert entry["os"] in SUPPORTED_RUNNERS[entry["artifact"]], entry


@pytest.mark.parametrize("workflow_name", WORKFLOWS)
@pytest.mark.parametrize("template_failure", [False, True])
def test_release_router_export_preserves_bytes_cleanup_and_failure(
    tmp_path: Path, workflow_name: str, template_failure: bool,
) -> None:
    export, = [
        step for step in _workflow(workflow_name)["jobs"]["show-runtime-bundles"]["steps"]
        if step.get("name") == "Export Show Runtime router"
    ]
    assert shutil.which("node"), "Node is required to exercise the release export command"
    temporary = tmp_path / "temporary space 中文"
    temporary.mkdir()
    runtime = tmp_path / "runtime space 中文"
    templates = runtime / "packages/runtime/dist/templates.js"
    templates.parent.mkdir(parents=True)
    (runtime / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    router = "// router 中文\nexport const path = '/nested';\n"
    (runtime / "router-source.tsx").write_text(router, encoding="utf-8")
    templates.write_text(
        'import { mkdir, copyFile } from "node:fs/promises";\n'
        'import { join } from "node:path";\n'
        'export async function ensureSessionTemplate(workspace) {\n'
        '  await mkdir(join(workspace, "src"));\n'
        + ('  throw new Error("fixture template failure");\n' if template_failure else
           '  await copyFile("router-source.tsx", join(workspace, "src/router.tsx"));\n')
        + '}\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c",
         export["run"].replace("${{ matrix.artifact }}", "win32-x64")],
        cwd=runtime,
        env={**os.environ, "TMPDIR": str(temporary), "TEMP": str(temporary), "TMP": str(temporary)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    output = runtime / "show-router-win32-x64.tsx"
    if template_failure:
        assert result.returncode != 0
        assert "fixture template failure" in result.stderr
        assert not output.exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert output.read_bytes() == router.encode()
    assert list(temporary.iterdir()) == []
