from __future__ import annotations

import hashlib
import importlib.util
import json
from http.server import BaseHTTPRequestHandler
import os
from pathlib import Path
import subprocess
import sys
import shutil
import threading
import re

import pytest
import yaml

from tests.e2e.github_release_fixture import create_certificate, make_server


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = (
    ("release_ai.yml", "build-assets", "Checkout release verification", "${{ github.sha }}"),
    ("publish.yml", "build", "Checkout release automation", "${{ needs.resolve-tag.outputs.workflow_sha }}"),
)


ANNOUNCE = "<!-- avibe:update-notification=default -->"


@pytest.mark.parametrize(
    ("annotation", "existing_body", "silent"),
    [
        ("说明\n<!-- avibe:update-notification=none -->", "", True),
        ("vibe-remote:update-notification=none", "", True),
        ("Ordinary annotated release", "", False),
        (None, "", False),
        (None, "<!-- vibe-remote:update-notification=none -->", True),
        (None, "Document `avibe:update-notification=none` in prose.", False),
    ],
)
@pytest.mark.parametrize("rewritten", [False, True])
@pytest.mark.parametrize("kind", ["stable", "rc-announced", "rc-default"])
def test_notes_shell_reads_remote_annotation_not_checkout_ref(
    tmp_path, annotation, existing_body, silent, rewritten, kind,
):
    # A stable tag follows its annotation. An RC tag is silent by default and
    # announces only with the explicit flag in its annotation (never in a
    # lightweight tag), unless it also asks to be silent.
    tag = "v3.1.0" if kind == "stable" else "gh-v3.1.0rc1"
    if kind == "rc-announced" and annotation is not None:
        annotation = f"{annotation}\n{ANNOUNCE}"
    if kind == "rc-default":
        silent = True
    elif kind == "rc-announced" and annotation is None:
        silent = True
    remote, workspace, env, tag, source, command = _notes_git_fixture(
        tmp_path, annotation=annotation, existing_body=existing_body, tag=tag,
    )
    if rewritten:
        _fixture_git(workspace, "update-ref", f"refs/tags/{tag}", source)
    local_object = _fixture_git(workspace, "rev-parse", f"refs/tags/{tag}")
    remote_object = _fixture_git(remote, "rev-parse", f"refs/tags/{tag}")
    notes = workspace / "release.md"
    notes.write_text("# Release 发布说明\n\nChanges and changes in Chinese.\n", encoding="utf-8")
    for _ in range(2):
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
            cwd=workspace, env=env, capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    text = notes.read_text(encoding="utf-8")
    for brand in ("avibe", "vibe-remote"):
        assert text.count(f"<!-- {brand}:update-notification=none -->") == int(silent)
    assert text.count(f"<!-- avibe:release-notes=ready source={source} run=42 -->") == 1
    assert "# Release 发布说明" in text
    assert _fixture_git(workspace, "rev-parse", f"refs/tags/{tag}") == local_object
    assert _fixture_git(remote, "rev-parse", f"refs/tags/{tag}") == remote_object


def test_notes_shell_appends_the_rc_override_line_once_before_the_ready_marker(tmp_path):
    _remote, workspace, env, _tag, source, command = _notes_git_fixture(
        tmp_path, annotation="Ordinary annotated release", existing_body="",
    )
    line = "not verified in this RC: `web-fetch-macos` \u2014 `no runner $(touch pwned) \\n %s` (go: `ok`)"
    notes = workspace / "release.md"
    # Generated Markdown can end inside an open comment or fence, and can quote a marker.
    notes.write_text(
        "<!-- avibe:update-notification=none -->\n<!-- avibe:update-notification=none, still open\n# Release\n\n"
        "<!-- avibe:rc-unverified source=x sha256=y -->\n\n<!-- unclosed\n```\n",
        encoding="utf-8",
    )
    for _ in range(2):
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
            cwd=workspace, env={**env, "UNVERIFIED_LINE": line}, capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    text = notes.read_text(encoding="utf-8")
    assert text.count(line) == 1
    digest = hashlib.sha256(line.encode()).hexdigest()
    assert f"{line}\n<!-- avibe:rc-unverified source={source} sha256={digest} -->\n" in text
    assert text.count("<!-- avibe:rc-unverified ") == 1
    # A complete silent marker may stay first; an incomplete marker-prefixed comment may not.
    assert text.index("<!-- avibe:update-notification=none -->\n") < text.index(line)
    assert text.index(line) < text.index("still open") < text.index("# Release") < text.index("<!-- unclosed")
    assert text.rstrip().endswith(f"<!-- avibe:release-notes=ready source={source} run=42 -->")
    assert not (workspace / "pwned").exists()


@pytest.mark.parametrize("failure", ["missing-tag", "source-mismatch"])
def test_notes_shell_does_not_mutate_notes_when_remote_tag_cannot_be_bound(tmp_path, failure):
    remote, workspace, env, tag, source, command = _notes_git_fixture(
        tmp_path, annotation="<!-- avibe:update-notification=none -->",
        existing_body="<!-- vibe-remote:update-notification=none -->",
    )
    _fixture_git(remote, "update-ref", "-d", f"refs/tags/{tag}")
    if failure == "source-mismatch":
        _fixture_git(remote, "commit", "--allow-empty", "-m", "Different release source")
        _fixture_git(remote, "tag", "-a", tag, "-m", "Replacement annotation")
    notes = workspace / "release.md"
    before = b"# Untouched release notes\n"
    notes.write_bytes(before)
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
        cwd=workspace, env=env, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert notes.read_bytes() == before
    assert _fixture_git(workspace, "rev-parse", f"refs/tags/{tag}^{{commit}}") == source


@pytest.mark.parametrize("moved", [False, True])
def test_publisher_rechecks_remote_tag_after_the_parallel_build_wait(tmp_path, moved):
    remote, workspace, env, tag, source, _ = _notes_git_fixture(tmp_path, annotation=None, existing_body="")
    if moved:
        _fixture_git(remote, "commit", "--allow-empty", "-m", "Different source")
        _fixture_git(remote, "tag", "-f", tag)
    command = _step(_job("release_ai.yml", "release"), "Recheck tag after build wait")["run"]
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", command], cwd=workspace,
                            env=env, capture_output=True, text=True, timeout=15)
    assert (result.returncode != 0) is moved, result.stdout + result.stderr
    assert _fixture_git(workspace, "rev-parse", "HEAD") == source


def _fixture_git(directory, *arguments):
    return subprocess.run(
        ["git", "-C", str(directory), "-c", "user.name=Release test",
         "-c", "user.email=release-test@example.invalid", "-c", "commit.gpgsign=false",
         "-c", "tag.gpgsign=false", *arguments],
        check=True, capture_output=True, text=True, timeout=15,
    ).stdout.strip()


def _notes_git_fixture(tmp_path, *, annotation, existing_body, tag="gh-v3.1.0rc1"):
    remote = tmp_path / "remote 中文"
    remote.mkdir()
    _fixture_git(remote, "init")
    # Lightweight commit-message prose is not an annotation. Annotated cases
    # use an ordinary commit, reproducing checkout losing actual silent intent.
    message = (
        "Document avibe:update-notification=none without selecting that policy"
        if annotation is None else "Release source"
    )
    _fixture_git(remote, "commit", "--allow-empty", "-m", message)
    source = _fixture_git(remote, "rev-parse", "HEAD")
    if annotation is None:
        _fixture_git(remote, "tag", tag)
    else:
        # From a file: a long annotation would exceed the per-argument exec limit.
        annotation_file = tmp_path / "annotation.txt"
        annotation_file.write_text(annotation, encoding="utf-8")
        _fixture_git(remote, "tag", "-a", tag, "-F", str(annotation_file))
    workspace = tmp_path / "checkout 中文"
    _fixture_git(tmp_path, "clone", "--no-hardlinks", str(remote), str(workspace))
    binaries = tmp_path / "bin"
    binaries.mkdir()
    gh = binaries / "gh"
    gh.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"assert sys.argv[1:] == {['release', 'view', tag, '--repo', 'avibe-bot/avibe', '--json', 'body', '--jq', '.body']!r}\n"
        f"print({existing_body!r})\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    sleep = binaries / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleep.chmod(0o755)
    env = {
        **os.environ, "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
        "TAG": tag, "GITHUB_RUN_ID": "42", "GITHUB_REPOSITORY": "avibe-bot/avibe",
    }
    command = _step(
        _job("release_ai.yml", "release"),
        "Preserve silent-update marker (tag annotation or existing release body)",
    )["run"]
    return remote, workspace, env, tag, source, command


@pytest.mark.parametrize(("workflow_name", "job_name", "checkout_name", "workflow_ref"), WORKFLOWS)
@pytest.mark.parametrize("tag", ["v3.2.0-rc1", "v03.02.00"])
def test_noncanonical_official_tags_fail_before_artifact_construction(
    tmp_path, workflow_name, job_name, checkout_name, workflow_ref, tag,
):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(ROOT / "scripts/release_package_version.py", scripts)
    binaries = tmp_path / "bin"
    binaries.mkdir()
    (binaries / "python").symlink_to(sys.executable)
    command = _step(_job(workflow_name, job_name), "Pin package version to release tag")["run"]
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", command + "\ntouch artifact-construction-reached"],
        cwd=tmp_path, env={**os.environ, "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
                          "RELEASE_TAG": tag, "GITHUB_ENV": str(tmp_path / "github-env")},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert "canonical spelling" in result.stderr
    assert not (tmp_path / "artifact-construction-reached").exists()
    assert not (tmp_path / "github-env").exists()


@pytest.mark.parametrize(("workflow_name", "job_name", "checkout_name", "workflow_ref"), WORKFLOWS)
def test_workflow_owned_checkout_supplies_the_executed_contract(tmp_path, monkeypatch, workflow_name, job_name, checkout_name, workflow_ref):
    job = _job(workflow_name, job_name)
    checkout = _step(job, checkout_name)
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["ref"] == workflow_ref
    assert checkout["with"]["path"] == "release-automation"
    assert checkout["with"]["sparse-checkout-cone-mode"] is False
    files = checkout["with"]["sparse-checkout"].splitlines()
    assert "tests/test_distribution_artifacts.py" in files
    verification_name = (
        "Verify built distribution contracts and release regressions"
        if workflow_name == "release_ai.yml"
        else "Verify built distribution contracts"
    )
    verification = _step(job, verification_name)
    assert "release-automation/tests/test_distribution_artifacts.py" in verification["run"]
    assert "AVIBE_CORE_WHEEL=" in verification["run"] and "AVIBE_CORE_SDIST=" in verification["run"]
    assert "working-directory" not in verification
    assert job["steps"].index(checkout) < job["steps"].index(verification)
    # Replay the path/ref contract: release source lacks the automation, while
    # the workflow commit supplies it via the declared sparse checkout.
    remote = tmp_path / "remote"
    remote.mkdir()
    _fixture_git(remote, "init")
    source_skill = remote / "skills" / "use-avibe" / "SKILL.md"
    source_skill.parent.mkdir(parents=True)
    source_skill.write_text("Released skill content\n", encoding="utf-8")
    (remote / "pyproject.toml").write_text("[build-system]\n", encoding="utf-8")
    _fixture_git(remote, "add", ".")
    _fixture_git(remote, "commit", "-m", "release source")
    release = _fixture_git(remote, "rev-parse", "HEAD")
    source_skill.write_text("Workflow-only revision\n", encoding="utf-8")
    for name in files:
        target = remote / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if name == "tests/test_distribution_artifacts.py":
            shutil.copy2(ROOT / name, target)
        else:
            target.write_text("print('workflow-owned automation')\n", encoding="utf-8")
    _fixture_git(remote, "add", ".")
    _fixture_git(remote, "commit", "-m", "workflow automation")
    workflow = _fixture_git(remote, "rev-parse", "HEAD")
    destination = tmp_path / checkout["with"]["path"]
    _fixture_git(tmp_path, "clone", "--no-checkout", str(remote), str(destination))
    _fixture_git(destination, "sparse-checkout", "set", "--no-cone", *files)
    _fixture_git(destination, "checkout", workflow)
    assert _fixture_git(destination, "rev-parse", "HEAD") != release
    for name in files:
        assert (destination / name).is_file()
    assert not (destination / "skills").exists()
    source_checkout = tmp_path / "build-source"
    _fixture_git(tmp_path, "clone", "--no-checkout", str(remote), str(source_checkout))
    _fixture_git(source_checkout, "checkout", release)
    contract = destination / "tests/test_distribution_artifacts.py"
    spec = importlib.util.spec_from_file_location("sparse_distribution_contract", contract)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with monkeypatch.context() as scoped:
        scoped.chdir(source_checkout)
        expected = module._expected_builtin_skills_snapshot()
    assert expected["use-avibe/SKILL.md"]["sha256"] == hashlib.sha256(
        b"Released skill content\n"
    ).hexdigest()
    if workflow_name == "publish.yml":
        assert _step(job, "Checkout")["with"]["ref"] == "${{ needs.resolve-tag.outputs.source_sha }}"
        resolve = _step(_job("publish.yml", "resolve-tag"), "Resolve tag")["run"]
        assert 'if [ "${{ github.event_name }}" = "push" ]; then' in resolve
        assert 'WORKFLOW_SHA="$SOURCE_SHA"' in resolve
        wait = _step(job, "Wait for exact-source release notes")
        assert job["steps"].index(wait) < job["steps"].index(_step(job, "Upload GitHub release assets"))
        assert wait["working-directory"] == checkout["with"]["path"]
        script = "scripts/github_release.py"
        assert f"{script} wait-notes" in wait["run"]
        result = subprocess.run([sys.executable, script, "wait-notes"],
                                cwd=destination, capture_output=True, text=True)
        assert result.returncode == 0 and "workflow-owned automation" in result.stdout


@pytest.mark.parametrize(("workflow_name", "job_name", "checkout_name", "workflow_ref"), WORKFLOWS)
def test_workflow_owned_checkout_loads_its_scripts_alone(tmp_path, workflow_name, job_name, checkout_name, workflow_ref):
    # Load each checked-out script from a tree holding only the declared files,
    # so a helper it reads beside itself must be declared too (#3472 dropped one).
    files = _step(_job(workflow_name, job_name), checkout_name)["with"]["sparse-checkout"].splitlines()
    for name in files:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    for name in files:
        if name.startswith("scripts/") and name.endswith(".py"):
            result = subprocess.run(
                [sys.executable, "-I", "-c", "import runpy, sys; runpy.run_path(sys.argv[1], run_name='sparse_probe')",
                 str(tmp_path / name)],
                cwd=tmp_path, capture_output=True, text=True, timeout=60,
            )
            assert result.returncode == 0, f"{name}: {result.stderr[-800:]}"


def test_preview_python_assets_build_from_the_desktop_source_sha():
    # The desktop packages are built from the resolved TEST source; the Python
    # assets published beside them must come from that same commit.
    checkout = _step(_job("release_ai.yml", "build-assets"), "Checkout")
    # A skipped backstop must not make checkout resolve an empty ref to the default branch.
    for source in ("abcdef0123" * 4, ""):
        assert _workflow_value(checkout["with"]["ref"], {
            "needs.release-backstop.outputs.source_sha": source,
        }) == (source or "0" * 40)


@pytest.mark.parametrize("workflow", ["publish.yml", "release_ai.yml", "desktop-release.yml"])
def test_release_shell_steps_parse(workflow):
    document = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())
    for job in document["jobs"].values():
        for step in job.get("steps", []):
            if "run" not in step or step.get("shell", "bash") not in {"bash", "sh"}:
                continue
            command = re.sub(r"\$\{\{.*?\}\}", "fixture", step["run"])
            result = subprocess.run(["bash", "-n"], input=command, capture_output=True, text=True)
            assert result.returncode == 0, f"{step.get('name')}: {result.stderr}"


@pytest.mark.parametrize("existing", ["none", "same", "different"])
def test_preview_upload_validates_all_existing_bytes_before_runtime_then_packages(tmp_path, existing):
    dist = tmp_path / "dist"
    dist.mkdir()
    names = ["vibe-show-runtime-node-linux-arm64.tgz", "show-runtime-manifest.json", "dependency-constraints.txt",
             "avibe_os-1.0.0-py3-none-any.whl", "avibe_os-1.0.0.tar.gz"]
    for name in names:
        (dist / name).write_bytes(b"immutable asset")
    (tmp_path / "desktop-dist").mkdir()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    log = tmp_path / "calls.jsonl"
    fake = f'''#!{sys.executable}
import json, pathlib, sys
args = sys.argv[1:]
with open({str(log)!r}, "a") as stream: stream.write(json.dumps([pathlib.Path(sys.argv[0]).name, *args]) + "\\n")
if args[:2] == ["release", "view"]:
    print({names[-1] if existing != 'none' else ''!r})
elif args[:2] == ["release", "download"]:
    target = pathlib.Path(args[args.index("--dir") + 1]) / args[args.index("--pattern") + 1]
    target.write_bytes({b'immutable asset' if existing == 'same' else b'changed bytes'!r})
'''
    for name in ("gh", "python"):
        path = binaries / name
        path.write_text(fake)
        path.chmod(0o755)
    job = _job("release_ai.yml", "release")
    command = _step(job, "Create GitHub-only Release")["run"] + "\n" + _step(job, "Publish GitHub-only Release")["run"]
    result = subprocess.run(["bash", "-ec", command], cwd=tmp_path,
                            env={**os.environ, "PATH": f"{binaries}:{os.environ['PATH']}",
                                 "GITHUB_REPOSITORY": "fixture/repo", "SOURCE_SHA": "0" * 40,
                                 "TAG": "gh-v1.0.0rc1", "PRERELEASE": "true"},
                            capture_output=True, text=True)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    uploads = [call for call in calls if call[1:3] == ["release", "upload"]]
    if existing == "different":
        assert result.returncode != 0 and "differs" in result.stderr
        assert uploads == []
        assert not any("finalize" in call for call in calls)
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert len(uploads) == 2
        assert uploads[0][-3:] == [f"dist/{name}" for name in names[:3]]
        assert uploads[1][6:] == [
            *(f"dist/{name}" for name in names[3:] if existing == "none" or name != names[-1]),
        ]
        assert "finalize" in calls[-1]


def test_release_workflows_gate_predecessor_contract_before_python_packaging():
    action_path = ".github/actions/sqlite-predecessor-contract"
    expected_tags = {
        ("publish.yml", "build"): "${{ needs.resolve-tag.outputs.tag }}",
        ("release_ai.yml", "build-assets"): "${{ needs.release-backstop.outputs.tag }}",
    }
    builders = set()
    for path in (ROOT / ".github/workflows").glob("*.y*ml"):
        # lint builds CI-only artifacts; every other wheel-producing workflow
        # must use the release gate, including future release entry points.
        if path.name == "lint.yml":
            continue
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in workflow["jobs"].items():
            steps = job.get("steps", [])
            builds = [step for step in steps if re.search(
                r"\b(?:python(?:3)? -m build|uv build|pip wheel)\b", step.get("run", ""),
            )]
            if not builds:
                continue
            builders.add((path.name, job_name))
            gate, = [step for step in steps if step.get("uses") == f"./release-automation/{action_path}"]
            assert not gate.get("if") and not gate.get("continue-on-error")
            assert not job.get("continue-on-error")
            assert gate["with"]["release-tag"] == expected_tags[(path.name, job_name)]
            checkout, = [step for step in steps if step.get("with", {}).get("path") == "release-automation"]
            sparse = set(checkout["with"]["sparse-checkout"].splitlines())
            assert f"{action_path}/action.yml" in sparse
            if path.name == 'release_ai.yml':
                assert gate["with"]["releases-token"] == "${{ github.token }}"
                assert job["permissions"]["contents"] == "read"
                assert "scripts/sqlite_predecessor_contract.py" in sparse
            else:
                assert 'releases-token' not in gate['with'], 'The classic uploader job has contents: write'
            assert all(s["with"]["persist-credentials"] is False for s in steps
                       if s.get("uses", "").startswith("actions/checkout@"))
            dependencies = _step(job, "Install build and test dependencies")
            uv = _step(job, "Install pinned uv")
            if path.name == "publish.yml":
                assert "uv pip install --system --require-hashes" in dependencies["run"]
                assert dependencies["run"].strip().endswith("uv pip install --system --no-deps --no-build-isolation -e .")
                assert len(builds) == 2  # core (sdist then wheel) and the 3.0 legacy shim
                for build in builds:
                    assert "python -m build --no-isolation" in build["run"]
                    assert "--skip-dependency-check" not in build["run"]
            else:
                assert re.search(r"\b(?:uv )?pip install (?:\S+ )*-e \. build pytest\b", dependencies["run"])
            if "uv pip install" in dependencies["run"]:
                assert steps.index(uv) < steps.index(dependencies)
            assert not uv.get("if") and not uv.get("continue-on-error")
            assert steps.index(checkout) < steps.index(gate)
            assert steps.index(dependencies) < steps.index(gate)
            assert steps.index(uv) < steps.index(gate)
            for build in builds:
                assert steps.index(gate) < steps.index(build)
                assert not build.get("if")
    assert builders == set(expected_tags)


@pytest.mark.parametrize('activate,observe', [('true', 'false'), ('false', 'false'), ('false', 'true')])
@pytest.mark.parametrize('outcome, status', [('pass', 0), ('proof-fail', 42), ('metadata-changed', 1), ('legacy', 0), ('no-token', 0)])
def test_shared_predecessor_action_propagates_contract_failure(tmp_path, outcome, status, activate, observe):
    action = yaml.safe_load(
        (ROOT / ".github/actions/sqlite-predecessor-contract/action.yml").read_text(encoding="utf-8")
    )
    assert action["inputs"]["release-tag"]["required"] is False
    assert action["inputs"]["activate"]["default"] == "true"
    assert action["runs"]["using"] == "composite"
    step, = action["runs"]["steps"]
    assert step["shell"] == "bash" and not step.get("continue-on-error")
    assert not step.get('if'), 'Missing proof prerequisites must fail, not skip'
    assert action['inputs']['observe-no-shm']['default'] == 'false'
    assert action['inputs']['releases-token']['required'] is False
    assert step['env'] == {'RELEASE_TAG': '${{ inputs.release-tag }}', 'ACTIVATE': '${{ inputs.activate }}',
                           'OBSERVE_NO_SHM': '${{ inputs.observe-no-shm }}',
                           'AVIBE_SQLITE_RELEASES_TOKEN': '${{ inputs.releases-token }}'}
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    planted = dict.fromkeys(("GH_TOKEN", "GITHUB_TOKEN", "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
                            "ACTIONS_ID_TOKEN_REQUEST_URL", "OIDC_TOKEN", "UNRELATED_SECRET",
                            "AVIBE_SQLITE_RELEASES_TOKEN"), "planted-negative-control")
    snapshot_used = outcome not in ('legacy', 'no-token')
    handoff = 'echo "SQLite release metadata handoff supported"; ' if outcome != 'legacy' else ''
    if outcome == 'no-token':
        planted['AVIBE_SQLITE_RELEASES_TOKEN'] = ''
    (scripts / "run_sqlite_predecessor_contract.sh").write_text(
        "set -eu\n" + "\n".join(f'test -z "${{{key}+present}}"' for key in planted) + "\n"
        f'if [[ "$1" == --check-env ]]; then {handoff}exit 0; fi\n'
        'printf "%s\\n" "$@" > arguments.txt\n'
        + ('test -z "$AVIBE_SQLITE_RELEASE_METADATA"\n' if not snapshot_used else
           'test -f "$AVIBE_SQLITE_RELEASE_METADATA/initial.json"\n'
           'touch proof-returned\n'
           'printf "{}" > "$AVIBE_SQLITE_RELEASE_METADATA/verified.json"\n')
        + f"exit {42 if outcome == 'proof-fail' else 0}\n"
    )
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    python = bin_dir / 'python'
    python.write_text(
        f'#!{sys.executable}\n'
        'import os, pathlib, sys\n'
        'assert sys.argv[1] == "-ISB"\n'
        'assert pathlib.Path(sys.argv[2]).resolve() == pathlib.Path("scripts/sqlite_predecessor_contract.py").resolve()\n'
        'if sys.argv[-1] == "--snapshot-releases":\n'
        '    assert os.environ["AVIBE_SQLITE_RELEASES_TOKEN"] == "planted-negative-control"\n'
        '    assert sys.argv[3:-1] == ["--repo", "fixture/repo", "--release-tag", "gh-v3.2.13rc1"]\n'
        '    with open("snapshots.txt", "a") as calls: calls.write("lookup\\n")\n'
        f'    print("changed" if {outcome == "metadata-changed"!r} and pathlib.Path("proof-returned").is_file() else "snapshot")\n'
        'else:\n'
        '    assert "AVIBE_SQLITE_RELEASES_TOKEN" not in os.environ\n'
        '    assert sys.argv[-2] == "--activate-result" and pathlib.Path(sys.argv[-1]).is_file()\n'
        '    assert pathlib.Path("snapshots.txt").read_text().splitlines() == ["lookup", "lookup"]\n'
        '    pathlib.Path("stamp").touch()\n'
    )
    python.chmod(0o755)
    action_path = tmp_path / '.github/actions/sqlite-predecessor-contract'
    action_path.mkdir(parents=True)
    result = subprocess.run(
        ["bash", "-c", step["run"] + "\ntouch packaging-reached"], cwd=tmp_path,
        env={"PATH": f'{bin_dir}:{os.defpath}', "GITHUB_REPOSITORY": "fixture/repo", "RUNNER_TEMP": str(tmp_path),
             "GITHUB_ACTION_PATH": str(action_path), 'RELEASE_TAG': 'gh-v3.2.13rc1', 'ACTIVATE': activate,
             'OBSERVE_NO_SHM': observe, **planted}, capture_output=True, text=True,
    )
    assert result.returncode == status, result.stdout + result.stderr
    args = ["--repo", "fixture/repo", "--release-tag", "gh-v3.2.13rc1"]
    if activate == 'true':
        args.append('--activate')
    if observe == 'true':
        args.append('--observe-no-shm')
    assert (tmp_path / 'arguments.txt').read_text().splitlines() == args
    if snapshot_used:
        lookups = (tmp_path / 'snapshots.txt').read_text().splitlines()
        assert len(lookups) == (1 if outcome == 'proof-fail' else 2)
        assert (tmp_path / 'packaging-reached').exists() == (status == 0)
    else:
        assert not (tmp_path / 'snapshots.txt').exists()
    assert (tmp_path / 'stamp').exists() == (activate == 'true' and outcome == 'pass')
    assert not list(tmp_path.glob('sqlite-releases.*'))
    (scripts / "run_sqlite_predecessor_contract.sh").unlink()
    missing = subprocess.run(["bash", "-c", step["run"]], cwd=tmp_path,
                             env={"PATH": os.defpath, "GITHUB_REPOSITORY": "fixture/repo", "RUNNER_TEMP": str(tmp_path),
                                  'RELEASE_TAG': 'gh-v3.2.13rc1', 'ACTIVATE': activate, 'OBSERVE_NO_SHM': observe}, capture_output=True)
    assert missing.returncode != 0


def test_manifest_lookup_steps_supply_their_own_job_token():
    for path in (ROOT / '.github/workflows').glob('*'):
        if path.suffix not in {'.yml', '.yaml'}:
            continue
        workflow = yaml.safe_load(path.read_text(encoding='utf-8'))
        for job in workflow['jobs'].values():
            for step in job.get('steps', []):
                if 'scripts/prepare_local_show_runtime_manifest.py' in step.get('run', ''):
                    assert step.get('env', {}).get('GITHUB_TOKEN') == '${{ github.token }}', (path, step['name'])


def test_predecessor_rehearsal_has_no_publish_authority():
    path = ROOT / '.github/workflows/sqlite-predecessor-rehearsal.yml'
    text = path.read_text(encoding='utf-8')
    workflow = yaml.safe_load(text)
    job, = workflow['jobs'].values()
    assert set(workflow[True]) == {'pull_request', 'workflow_dispatch'}
    assert {'storage/alembic/versions/**', 'storage/migrations.py', 'storage/alembic/env.py'} <= set(
        workflow[True]['pull_request']['paths'])
    assert workflow['permissions'] == {'contents': 'read'}
    assert 'concurrency' in workflow and job.get('timeout-minutes')
    assert 'permissions' not in job and 'environment' not in job and 'secrets.' not in text
    assert "github.event.pull_request.head.repo.full_name == github.repository" in job['if']
    checkout = job['steps'][0]
    assert checkout['uses'] == _step(_job('publish.yml', 'build'), 'Checkout')['uses'].split()[0]
    assert checkout['with'] == {'ref': '${{ github.event.pull_request.head.sha || github.sha }}', 'persist-credentials': False}
    prepare = _step(job, 'Prepare verified Show Runtime manifest')
    assert 'scripts/prepare_local_show_runtime_manifest.py' in prepare['run']
    assert 'GH_TOKEN' not in prepare['env']
    for scope in (workflow, job, *(step for step in job['steps'] if step is not prepare)):
        assert {'GH_TOKEN', 'GITHUB_TOKEN'}.isdisjoint(scope.get('env', {}))
    gate, report, artifact = job['steps'][-3:]
    assert report['name'] == 'Compact forms fall-back on the last published epoch-4 build'
    assert report['if'] == '${{ !cancelled() }}' and not report.get('continue-on-error')
    assert report['env'] == {'RELEASE_TAG': '${{ inputs.release-tag }}'} and report['shell'] == 'bash'
    assert 'scripts.sqlite_compact_roundtrip' in report['run'] and 'git rev-parse HEAD' in report['run']
    subprocess.run(['bash', '-n'], input=report['run'], text=True, check=True)
    assert gate['with']['observe-no-shm'] == 'true'
    assert not gate.get('continue-on-error')
    assert artifact['if'] == '${{ !cancelled() }}' and artifact['continue-on-error'] is True
    assert artifact['with']['path'] == '${{ runner.temp }}/sqlite-proof-no-shm.json'
    assert gate['uses'] == './.github/actions/sqlite-predecessor-contract' and gate['with']['activate'] == 'false'
    assert gate['with']['release-tag'] == '${{ inputs.release-tag }}'
    assert gate['with']['releases-token'] == '${{ github.token }}'
    assert workflow[True]['workflow_dispatch']['inputs']['release-tag']['required'] is False
    assert not re.search(r'\b(?:git push|gh release|python -m build|--activate)\b', text)


def _job(workflow_name: str, job_name: str) -> dict:
    workflow = yaml.safe_load((ROOT / ".github/workflows" / workflow_name).read_text(encoding="utf-8"))
    return workflow["jobs"][job_name]


def _step(job: dict, name: str) -> dict:
    step, = [step for step in job["steps"] if step.get("name") == name]
    return step


def _evaluate_release_ai_if(
    expression: str,
    *,
    tag: str,
    event: str = "push",
    ref: str | None = None,
    build_result: str = "success",
    desktop_result: str = "success",
    desktop_macos_result: str | None = None,
    desktop_windows_result: str | None = None,
    resolve_result: str = "success",
    desktop_enabled: bool = True,
    updater_enabled: bool = False,
    certum_result: str = "success",
    updater_result: str = "skipped",
    inner_signing: bool = False,
    bundle_result: str = "skipped",
    finalize_result: str = "skipped",
    stage_result: str = "success",
    uia_result: str = "success",
    mac_stage: str = "success",
    rc_mac_stage: str = "skipped",
    pointer_result: str = "success",
    deferred_announcement: str = "",
    ancestors_succeeded: bool = True,
    backstop_result: str = "success",
    cancelled: bool = False,
    fields: dict | None = None,
) -> bool:
    """Evaluate the small GitHub expression subset used by release_ai jobs."""
    input_tag = tag if event == "workflow_dispatch" else ""
    ref = ref or ("master" if event == "workflow_dispatch" else tag)
    if "inputs.tag" in expression.replace("github.event.inputs.tag", ""):
        input_tag = tag
    expression = expression.strip().removeprefix("${{").removesuffix("}}").strip()
    # GitHub adds success() to a job condition with no status function.
    if not ancestors_succeeded and not re.search(r"\b(?:success|failure|always|cancelled)\s*\(", expression):
        return False
    replacements = {
        "needs.windows-uia.result": "uia_result",
        "needs.stage-macos.result": "mac_stage",
        "needs.stage-rc-macos.result": "rc_mac_stage",
        "needs.stage-desktop.result": "stage_result",
        "needs.verify-install-pointer.result": "pointer_result",
        "needs.resolve-desktop-release.outputs.deferred_announcement": "deferred_announcement",
        "needs.release-backstop.result": "backstop_result",
        "needs.build-assets.result": "build_result",
        "needs.desktop-packages-macos.result": "desktop_macos_result",
        "needs.desktop-packages-windows.result": "desktop_windows_result",
        "needs.desktop-packages.result": "desktop_result",
        "needs.resolve-desktop-release.result": "resolve_result",
        "needs.resolve-desktop-release.outputs.enabled": "desktop_enabled",
        "needs.resolve-desktop-release.outputs.updater_enabled": "updater_enabled",
        "needs.certum-windows-sign.result": "certum_result",
        "needs.finalize-inner-windows.result": "finalize_result",
        "needs.bundle-windows.result": "bundle_result",
        "needs.resolve-desktop-release.outputs.inner_signing": "inner_signing",
        "needs.windows-updater-finalize.result": "updater_result",
        "github.event.inputs.tag": "input_tag",
        "inputs.tag": "input_tag",
        "github.ref_name": "ref",
        "inputs.dry_run_sha": "dry_run_sha",
        "inputs.windows_gate_dry_run": "windows_gate_dry_run",
        "inputs.notes_range": "notes_range",
    }
    for source, target in replacements.items():
        expression = expression.replace(source, target)
    return bool(_workflow_value(expression, fields or {}, {
        "always": lambda: True,
        "dry_run_sha": "",
        "notes_range": "",
        "backstop_result": backstop_result,
        "build_result": build_result,
        "desktop_result": desktop_result,
        "desktop_macos_result": desktop_result if desktop_macos_result is None else desktop_macos_result,
        "desktop_windows_result": desktop_result if desktop_windows_result is None else desktop_windows_result,
        "resolve_result": resolve_result,
        "desktop_enabled": "true" if desktop_enabled else "false",
        "updater_enabled": "true" if updater_enabled else "false",
        "certum_result": certum_result,
        "updater_result": updater_result,
        "inner_signing": "true" if inner_signing else "false",
        "bundle_result": bundle_result,
        "finalize_result": finalize_result,
        "uia_result": uia_result,
        "mac_stage": mac_stage,
        "rc_mac_stage": rc_mac_stage,
        "stage_result": stage_result,
        "windows_gate_dry_run": False,
        "pointer_result": pointer_result,
        "deferred_announcement": deferred_announcement,
        "input_tag": input_tag,
        "ref": ref,
        "cancelled": lambda: cancelled,
        "startsWith": lambda value, prefix: value.startswith(prefix),
        "contains": lambda value, part: part in value,
    }))


def _workflow_value(expression, fields, names=None):
    """Evaluate the boolean/string subset used here, not the hosted scheduler."""
    expression = expression.strip().removeprefix("${{").removesuffix("}}").strip()
    for field, value in fields.items():
        expression = expression.replace(field, repr(value))
    expression = re.sub(r"!(?!=)", " not ", expression.replace("&&", " and ").replace("||", " or "))
    return eval(" ".join(expression.split()), {"__builtins__": {}}, names or {})


def test_only_serialized_notes_job_can_create_a_draft():
    notes = _job("release_ai.yml", "release")
    lock = notes["concurrency"]
    assert not lock["cancel-in-progress"]
    for tag in ("v3.2.14", "v3.2.15"):
        for ref, input_tag in ((tag, ""), ("master", tag)):
            assert _workflow_value(lock["group"].split("${{", 1)[1], {
                "github.event.inputs.tag": input_tag, "github.ref_name": ref,
            }) == tag
    assert "update-notes" in _step(notes, "Update official release notes")["run"]
    build = _job("publish.yml", "build")
    wait = _step(build, "Wait for exact-source release notes")
    finalize = _step(_job("publish.yml", "finalize-github-release"), wait["name"])
    assert wait["run"] == finalize["run"] and wait["env"] == finalize["env"]


def test_official_finalization_serializes_cross_version_decision_and_publication():
    workflow = yaml.safe_load((ROOT / ".github/workflows/publish.yml").read_text())
    job = workflow["jobs"]["finalize-github-release"]
    # A literal group is shared by every tag, branch and event. Keep only the
    # critical finalization job serialized; builds must remain independent.
    assert job["concurrency"] == {
        "group": "avibe-official-release-finalization",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert "concurrency" not in workflow
    assert "concurrency" not in workflow["jobs"]["build"]
    assert "wait-notes" in _step(job, "Wait for exact-source release notes")["run"]
    finalize = _step(job, "Publish GitHub Release")["run"]
    assert 'LATEST_MODE="auto"' in finalize
    assert "python scripts/github_release.py finalize" in finalize
    assert not job.get("continue-on-error")


@pytest.mark.parametrize("workflow_name", ["lint.yml", "publish.yml", "release_ai.yml", "desktop-shell.yml", "model-hub-e2e.yml"])
def test_workflow_uv_pins_match_regression_tooling(workflow_name):
    """A tool-only bump must also reach every CI installer and its cache key."""
    requirements = (ROOT / "scripts/requirements-regression.txt").read_text()
    expected, = re.findall(r"^uv==([^\s]+)$", requirements, re.MULTILINE)
    workflow = (ROOT / ".github/workflows" / workflow_name).read_text()
    installs = re.findall(r"\buv==([\w.]+)", workflow)
    assert installs and set(installs) == {expected}
    for cached_version in re.findall(r"\bci-uv-([\w.]+)-py", workflow):
        assert cached_version == expected


def test_windows_uia_uses_reviewed_setup_uv_pin():
    job = _job("desktop-release.yml", "windows-uia")
    installs = [s["uses"] for s in job["steps"] if s.get("uses", "").startswith("astral-sh/setup-uv@")]
    assert installs == ["astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951"]


def test_release_installer_job_provisions_the_same_uv_as_its_ci_consumer():
    job = _job("publish.yml", "build")
    lint = _job("lint.yml", "install-upgrade-shards")
    setup = _step(job, "Install pinned uv")
    ci_setup = _step(lint, "Install pinned uv")
    consumer = _step(job, "Run release install and upgrade regressions")
    pin, = re.findall(r"uv==[\d.]+", ci_setup["run"])
    assert "--only-binary=:all: --no-deps" in setup["run"]
    assert "--require-hashes" in setup["run"] and "--force-reinstall" in setup["run"]
    assert re.search(rf"(?m)^{re.escape(pin)} --hash=sha256:[0-9a-f]{{64}}$", setup["run"])
    assert job["steps"].index(setup) < job["steps"].index(consumer)
    assert job["steps"].index(consumer) < job["steps"].index(_step(job, "Upload GitHub release assets"))
    for contract in (
        "tests/test_upgrade_flow.py", "tests/test_install_script.py",
        "tests/e2e/test_install_command.py", "VIBE_INSTALL_TEST_WHEEL=", "docker info",
    ):
        assert contract in consumer["run"]
    assert "build" in _job("publish.yml", "publish-avibe-os")["needs"]
    assert "finalize-github-release" in _job("publish.yml", "publish-avibe-os")["needs"]
    assert not setup.get("if") and not setup.get("continue-on-error")
    assert not consumer.get("if") and not consumer.get("continue-on-error")


@pytest.mark.parametrize("workflow_name", ["publish.yml", "release_ai.yml"])
@pytest.mark.parametrize(
    "state",
    ["empty", "identical", "partial", "core-mismatch", "core-sdist-mismatch",
     "runtime-mismatch", "constraints-mismatch", "retired-bridge", "missing-wheel", "missing-constraints", "empty-sdist", "read-failure"],
)
def test_upload_protects_all_existing_bytes_before_any_write(tmp_path, workflow_name, state):
    workspace = tmp_path / "release source 中文"
    dist = workspace / "dist"
    runtime = workspace / ("runtime-artifacts" if workflow_name == "publish.yml" else "dist")
    binaries = tmp_path / "bin"
    temporary = tmp_path / "temp"
    for path in {workspace, dist, runtime, binaries, temporary}:
        path.mkdir(parents=True, exist_ok=True)
    packages = {
        f"{package}-3.1.0{suffix}": f"{package}{suffix}".encode()
        for package in ("avibe_os",)
        for suffix in ("-py3-none-any.whl", ".tar.gz")
    }
    if workflow_name == "publish.yml":
        # Preserve the optional legacy package upload path too.
        packages["vibe_remote-3.0.14-py3-none-any.whl"] = b"legacy shim"
    runtimes = {
        **{f"vibe-show-runtime-node-{platform}.tgz": platform.encode()
           for platform in ("linux-x64", "linux-arm64", "darwin-x64", "darwin-arm64", "win32-x64", "win32-arm64")},
        "show-runtime-manifest.json": b"show manifest",
        "dependency-constraints.txt": b"example==1.0.0\n",
    }
    for directory, assets in ((dist, packages), (runtime, runtimes)):
        for name, data in assets.items():
            (directory / name).write_bytes(data)
    desktop = {}
    all_assets = {**packages, **runtimes}
    existing = dict(all_assets) if state == "identical" else {}
    if state not in {"empty", "identical"}:
        existing = {name: all_assets[name] for name in (
            "avibe_os-3.1.0-py3-none-any.whl", "avibe_os-3.1.0.tar.gz", "show-runtime-manifest.json",
        )}
    if state == "retired-bridge":
        # A leftover local wheel is not published, and a historical bridge is
        # never fetched, overwritten or deleted, even if its bytes differ.
        name = "avibe_memory-3.1.0-py3-none-any.whl"
        (dist / name).write_bytes(b"leftover local bridge")
        existing[name] = b"published historical bridge"
    mismatch = {
        "core-mismatch": "avibe_os-3.1.0-py3-none-any.whl",
        "core-sdist-mismatch": "avibe_os-3.1.0.tar.gz",
        "runtime-mismatch": "show-runtime-manifest.json",
        "constraints-mismatch": "dependency-constraints.txt",
    }.get(state)
    if mismatch:
        existing[mismatch] = b"already published different bytes"
    if state == "missing-wheel":
        (dist / "avibe_os-3.1.0-py3-none-any.whl").unlink()
    if state == "missing-constraints":
        (runtime / "dependency-constraints.txt").unlink()
    if state == "empty-sdist":
        (dist / "avibe_os-3.1.0.tar.gz").write_bytes(b"")

    # Only gh and the metadata helper are simulated; run the complete upload
    # shell, including real file comparisons, globs, temp cleanup and ordering.
    gh = binaries / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        f"existing = {existing!r}\n"
        "with pathlib.Path('events.jsonl').open('a') as stream:\n"
        "    stream.write(json.dumps(args) + '\\n')\n"
        "if args[1] == 'view':\n"
        f"    sys.exit(1) if {state == 'read-failure'!r} else None\n"
        "    print('\\n'.join(existing))\n"
        "elif args[1] == 'download':\n"
        "    name = args[args.index('--pattern') + 1]\n"
        "    (pathlib.Path(args[args.index('--dir') + 1]) / name).write_bytes(existing[name])\n"
        "elif args[1] == 'upload':\n"
        "    assert '--clobber' not in args\n"
        "    for path in args[args.index('--repo') + 2:]:\n"
        "        assert pathlib.Path(path).name not in existing\n"
        "        assert pathlib.Path(path).is_file()\n"
        "else: raise AssertionError(args)\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    python = binaries / "python"
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o755)
    if workflow_name == "publish.yml":
        command = _step(_job(workflow_name, "build"), "Upload GitHub release assets")["run"]
        step_env = {"TAG": "v3.1.0"}
    else:
        command = _step(_job(workflow_name, "release"), "Create GitHub-only Release")["run"]
        step_env = {"TAG": "gh-v3.1.0", "PRERELEASE": "true"}
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
        cwd=workspace, env={**os.environ, "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
                            "TMPDIR": str(temporary), "GITHUB_REPOSITORY": "avibe-bot/avibe",
                            "SOURCE_SHA": "a" * 40, **step_env},
        capture_output=True, text=True, timeout=20,
    )
    success = state in {"empty", "identical", "partial", "retired-bridge"}
    assert (result.returncode == 0) is success, result.stdout + result.stderr
    events = [json.loads(line) for line in (workspace / "events.jsonl").read_text().splitlines()]
    uploads = [event for event in events if event[1] == "upload"]
    assert not any("avibe_memory-" in argument for event in events for argument in event)
    if not success:
        assert not uploads
    else:
        uploaded = [Path(path).name for event in uploads for path in event[event.index("--repo") + 2:]]
        assert len(uploaded) == len(set(uploaded))
        assert set(uploaded) == set(all_assets) - set(existing)
        if uploads:
            first_upload = events.index(uploads[0])
            assert all(event[1] != "download" for event in events[first_upload:])
        kinds = [name in packages or name in desktop for name in uploaded]
        assert kinds == sorted(kinds), "Runtime uploads must complete before package uploads"
    assert not list(temporary.iterdir())


@pytest.mark.parametrize(
    ("tag", "event", "ref", "expected"),
    [
        ("gh-v3.2.6rc1", "push", "gh-v3.2.6rc1", True),
        ("v3.2.5", "push", "v3.2.5", True),
        ("", "workflow_dispatch", "master", False),
        ("", "push", "feature/certum-signing", False),
    ],
)
def test_certum_job_condition_covers_rc_and_stable_only(tag, event, ref, expected):
    condition = _job("desktop-release.yml", "certum-windows-sign")["if"]
    assert _evaluate_release_ai_if(
        condition,
        tag=tag,
        event=event,
        ref=ref,
        desktop_enabled=True,
    ) is expected


@pytest.mark.parametrize(("tag", "supported", "expected"), [
    ("gh-v3.2.10rc2", "", None), ("gh-v3.2.10rc3", "false", None), ("v3.2.10", "true", None),
    ("gh-v3.2.11rc1", "", False), ("v3.2.11", "false", False), ("v3.2.11", "true", True),
])
def test_workflow_revision_admits_tag_capability_not_tag_selected_policy(tmp_path, tag, supported, expected):
    jobs = yaml.safe_load((ROOT / ".github/workflows/desktop-release.yml").read_text())["jobs"]
    gate, resolver = jobs["release-backstop"], jobs["resolve-desktop-release"]
    assert _step(gate, "Checkout release gate")["with"]["ref"] == "${{ github.workflow_sha }}"
    assert resolver["outputs"]["inner_signing"] == "${{ needs.release-backstop.outputs.inner_signing }}"
    output = tmp_path / "outputs"
    policy = next(step for step in gate["steps"] if step.get("id") == "policy")
    subprocess.run(["bash", "-ec", policy["run"]], cwd=ROOT, check=True,
                   env={**os.environ, "RELEASE_TAG": tag, "GITHUB_OUTPUT": str(output)})
    required = output.read_text().strip().removeprefix("inner_signing=")
    admit = _step(resolver, "Require tag tooling that implements the admitted policy")
    assert admit["if"] == "steps.resolve.outputs.enabled == 'true' && needs.release-backstop.outputs.inner_signing == 'true'"
    assert admit["env"] == {"SUPPORTED": "${{ steps.resolve.outputs.inner_signing }}"}
    if expected is None:  # The step is skipped; the source output cannot veto an outer-only release.
        assert required == "false"
        return
    assert required == "true"
    result = subprocess.run(["bash", "-ec", admit["run"]], env={"SUPPORTED": supported})
    assert (result.returncode == 0) is expected


def test_legacy_outer_sign_does_not_depend_on_or_run_the_new_pipeline():
    legacy = _job("desktop-release.yml", "certum-windows-sign")
    assert set(legacy["needs"]) == {"release-backstop", "resolve-desktop-release", "desktop-packages-windows"}
    assert not _evaluate_release_ai_if(legacy["if"], tag="v3.2.11", inner_signing=True)
    steps = legacy["steps"]
    sign = _step(legacy, "Sign installer with Certum SimplySign")
    verify = _step(legacy, "Verify publisher, code-signing EKU, timestamp, and tamper rejection")
    assert steps[steps.index(sign) + 1] is verify
    assert not any("checkout@" in step.get("uses", "") for step in steps[steps.index(sign):])


def test_windows_bundle_can_consume_but_never_mint_a_signature():
    jobs = yaml.safe_load((ROOT / ".github/workflows/desktop-release.yml").read_text())["jobs"]
    inner, bundle = jobs["sign-inner"], jobs["bundle-windows"]
    assert set(bundle["needs"]) == {"resolve-desktop-release", "desktop-packages-windows", "sign-inner"}
    assert "environment" not in bundle and "secrets." not in str(bundle)
    assert set(bundle["permissions"].values()) == {"read"}
    for signer in (inner, jobs["sign-outer"], jobs["certum-windows-sign"]):
        assert signer["environment"] == "windows-signing"
        assert set(signer["permissions"].values()) == {"read"}
        assert not any(item.get("continue-on-error") for item in signer["steps"])
    downloads = [item["with"] for item in inner["steps"]
                 if item.get("uses", "").startswith("actions/download-artifact@")]
    assert len(downloads) == 1 and downloads[0]["skip-decompress"] is True
    assert "needs.desktop-packages-windows.outputs.inner_input_id" in downloads[0]["artifact-ids"]
    for job in (inner, bundle, jobs["sign-outer"], jobs["finalize-inner-windows"]):
        for step in job["steps"]:
            if step.get("uses", "").startswith("actions/download-artifact@"):
                producer, output = re.fullmatch(r"\$\{\{ needs\.([\w-]+)\.outputs\.(\w+) \|\| 'missing-id' \}\}",
                                                step["with"]["artifact-ids"]).groups()
                assert producer in job["needs"]
                if producer != "desktop-packages-windows":
                    assert jobs[producer]["outputs"][output].endswith(".outputs.artifact-id }}")
    sign = _step(inner, "Sign exactly the two compiled payloads")
    for key in ("shell_sha256", "driver_sha256"):
        assert sign["env"][key.upper()] == "${{ needs.desktop-packages-windows.outputs." + key + " }}"
        assert bundle["env"][key.upper()] == "${{ needs.sign-inner.outputs." + key + " }}"
    final = jobs["finalize-inner-windows"]
    assert final["env"]["INSTALLER_SHA256"] == "${{ needs.sign-outer.outputs.installer_sha256 }}"
    assert final["env"]["RECEIPT_SHA256"] == "${{ needs.bundle-windows.outputs.receipt_sha256 }}"
    assert final["env"]["SHELL_SHA256"] == "${{ needs.sign-inner.outputs.shell_sha256 }}"
    verify = _step(final, "Verify the exact recorded installer immediately before updater signing")
    assert final["steps"][final["steps"].index(verify) + 1] == _step(final, "Sign final Windows updater artifact")


def test_protected_signers_only_call_admitted_tools(tmp_path):
    # Inspect the program PowerShell parses, not substrings (which may occur
    # in comments). Never execute these scripts or load signing credentials.
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell parser required")
    jobs = yaml.safe_load((ROOT / ".github/workflows/desktop-release.yml").read_text())["jobs"]
    scripts = []
    for job in (j for j in jobs.values() if j.get("environment") == "windows-signing"):
        for item in job["steps"]:
            if "uses" in item:
                assert item["uses"].partition("@")[0] in {
                    "actions/checkout", "actions/download-artifact", "actions/setup-python", "actions/upload-artifact"}
            else:
                assert item.get("shell", "pwsh") == "pwsh"
                scripts.append(item["run"])
    parser = r"""
    $errors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseInput([Console]::In.ReadToEnd(), [ref]$null, [ref]$errors)
    if ($errors.Count) { throw $errors[0].Message }
    foreach ($call in $ast.FindAll({ param($node) $node -is [System.Management.Automation.Language.CommandAst] }, $true)) {
        $name = $call.GetCommandName()
        if (!$name) { throw 'dynamic call inside protected signing job' }
        if ($name -eq 'python') { $name = "$name $($call.CommandElements[1].Value) $($call.CommandElements[2].Value)" }
        $name
    }
    """
    observed = subprocess.check_output([pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", parser],
                                       input="\n".join(scripts), text=True, cwd=tmp_path, timeout=30,
                                       env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "POWERSHELL_TELEMETRY_OPTOUT": "1"})
    allowed = {"Get-ChildItem", "Get-FileHash", "Copy-Item", "Split-Path", "Join-Path", "Where-Object", "Select-Object",
               "Get-AuthenticodeSignature", "./scripts/verify-certum.ps1", "python scripts/desktop_release.py record"}
    allowed.update(f"python scripts/certum_signing.py {cmd}" for cmd in ("download", "sign", "unpack-inner", "sign-inner", "sign-outer"))
    commands = set(observed.splitlines())
    assert {"python scripts/certum_signing.py sign", "python scripts/certum_signing.py sign-inner",
            "python scripts/certum_signing.py sign-outer"} <= commands <= allowed


@pytest.mark.parametrize("substituted", [False, True])
def test_final_updater_handoff_refuses_a_replaced_recorded_installer(tmp_path, substituted):
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell required for the final updater handoff")
    final = _job("desktop-release.yml", "finalize-inner-windows")
    gate = _step(final, "Verify the exact recorded installer immediately before updater signing")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copyfile(ROOT / "scripts/windows_bundle_receipt.py", scripts / "windows_bundle_receipt.py")
    installer = tmp_path / "desktop-package/Avibe_3.2.11_x86_64-pc-windows-msvc.exe"
    installer.parent.mkdir()
    approved = b"final, outer-signed fixture bytes"
    installer.write_bytes(approved + (b"changed" if substituted else b""))
    receipt = tmp_path / "installed-evidence/receipt.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps({"source_sha": "a" * 40, "target": "x86_64-pc-windows-msvc",
                                  "installed_sha256": {"avibe-desktop.exe": "b" * 64, "computer-use/cua-driver.exe": "c" * 64}}))
    result = subprocess.run([pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", gate["run"]],
                            env={"PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"], "HOME": str(tmp_path),
                                 "POWERSHELL_TELEMETRY_OPTOUT": "1", "RELEASE_VERSION": "3.2.11", "SOURCE_SHA": "a" * 40,
                                 "SHELL_SHA256": "b" * 64, "DRIVER_SHA256": "c" * 64,
                                 "INSTALLER_SHA256": hashlib.sha256(approved).hexdigest(),
                                 "RECEIPT_SHA256": hashlib.sha256(receipt.read_bytes()).hexdigest()},
                            cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert (result.returncode != 0) is substituted, result.stderr
    if substituted:
        assert "installer does not match outer signer digest" in result.stderr


def test_windows_bundle_invokes_tauri_on_the_existing_signed_shell(tmp_path):
    # Observe the CLI below npm: changing the wrapper is harmless, invoking a
    # build or dropping either byte-preservation flag is not.
    item = _step(_job("desktop-release.yml", "bundle-windows"), "Bundle without rebuilding or patching the signed shell")
    desktop = tmp_path / "desktop"
    bin_dir = desktop / "node_modules/.bin"
    bin_dir.mkdir(parents=True)
    package = json.loads((ROOT / "desktop/package.json").read_text())
    (desktop / "package.json").write_text(json.dumps({"name": "fixture", "scripts": package["scripts"]}))
    log = tmp_path / "calls.jsonl"
    tauri = bin_dir / "tauri"
    tauri.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                     "with open(os.environ['CALLS'], 'a') as f: print(json.dumps(sys.argv[1:]), file=f)\n")
    tauri.chmod(0o755)
    subprocess.run(["bash", "-ec", item["run"]], cwd=tmp_path / item["working-directory"], check=True, timeout=20,
                   env={"PATH": os.environ["PATH"], "CALLS": str(log), "HOME": str(tmp_path),
                        "npm_config_offline": "true", "npm_config_userconfig": os.devnull})
    call, = map(json.loads, log.read_text().splitlines())
    assert call[0] == "bundle"
    assert "--no-sign" in call and "--no-binary-patching" in call
    for flag, expected in (("--config", "tauri.release.conf.json"), ("--bundles", "nsis"), ("--features", "bundled-runtime")):
        assert call[call.index(flag) + 1] == expected


@pytest.mark.parametrize("status", [0, 1])
def test_nsis_readback_records_outputs_only_after_verifying_actual_installer(tmp_path, status):
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell is required to execute the Windows workflow step")
    item = _step(_job("desktop-release.yml", "bundle-windows"), "Read back the signed resources from the actual NSIS installer")
    installer = tmp_path / "desktop/target/release/bundle/nsis/fixture-setup.exe"
    installer.parent.mkdir(parents=True)
    installer.write_bytes(b"opaque installer")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "windows_bundle_receipt.py").write_text(
        "import json, os, sys\nfrom pathlib import Path\na = sys.argv[1:]\n"
        "Path('calls.json').write_text(json.dumps(a))\n"
        "if os.environ['RESULT'] != '0': sys.exit(1)\n"
        "out = Path(a[a.index('--output-directory') + 1]); out.mkdir(); (out/'receipt.json').write_bytes(b'verified')\n"
    )
    env = {"SOURCE_SHA": "a" * 40, "SHELL_SHA256": "b" * 64, "DRIVER_SHA256": "c" * 64,
           "BUNDLE_RECEIPT_SHA256": "d" * 64, "PREPARED_SHA256": "e" * 64}
    output = tmp_path / "outputs"
    output.touch()
    # The hosted cmdlet's trust verdict is not available on Unix. Exercise the
    # workflow's actual filesystem/glob, argument binding, exit handling and hashes.
    command = "function Get-AuthenticodeSignature { @{Status='NotSigned'} }\n" + item["run"]
    result = subprocess.run([pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
                            env={**env, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
                                 "HOME": str(tmp_path), "POWERSHELL_TELEMETRY_OPTOUT": "1", "GITHUB_OUTPUT": str(output),
                                 "RESULT": str(status)}, cwd=tmp_path, capture_output=True, text=True, timeout=30)
    args = json.loads((tmp_path / "calls.json").read_text())
    flags = dict(zip(args[::2], args[1::2], strict=True))
    assert flags == {"--installer": str(installer), "--source-sha": env["SOURCE_SHA"], "--target": "x86_64-pc-windows-msvc",
                     "--shell-sha256": env["SHELL_SHA256"], "--driver-sha256": env["DRIVER_SHA256"],
                     "--resources": "desktop/src-tauri", "--output-directory": "installed-evidence",
                     "--input-receipt": "bundle-input/bundle-receipt.json", "--input-receipt-sha256": env["BUNDLE_RECEIPT_SHA256"],
                     "--prepared-driver-sha256": env["PREPARED_SHA256"]}
    assert (result.returncode == 0) is (status == 0), result.stderr
    assert set(output.read_text().splitlines()) == (set() if status else {
        "installer_sha256=" + hashlib.sha256(installer.read_bytes()).hexdigest(),
        "receipt_sha256=" + hashlib.sha256(b"verified").hexdigest(),
    })


def test_release_workflows_split_core_publication_from_desktop_stage():
    stage1 = yaml.safe_load((ROOT / ".github/workflows/release_ai.yml").read_text())["jobs"]
    stage2 = yaml.safe_load((ROOT / ".github/workflows/desktop-release.yml").read_text())["jobs"]
    assert set(stage1) == {
        "windows-gate-fixture", "windows-gate-rehearsal",
        "release-backstop", "resolve-show-runtime-ref", "resolve-show-runtime-canonical",
        "show-runtime-bundles", "build-assets", "release",
    }
    assert stage1["release"]["needs"] == ["release-backstop", "build-assets"]
    condition = stage1["release"]["if"]
    for event in ("push", "workflow_dispatch"):
        for tag, expected_build in (("gh-v3.2.6rc1", "success"), ("v3.2.6", "skipped")):
            for build in ("success", "skipped", "cancelled", "failure"):
                assert _evaluate_release_ai_if(condition, tag=tag, event=event, build_result=build) == (build == expected_build)
            assert not _evaluate_release_ai_if(condition, tag=tag, event=event, build_result=expected_build, cancelled=True)
            assert not _evaluate_release_ai_if(condition, tag=tag, event=event, build_result=expected_build, backstop_result="failure")
    release_steps = stage1["release"]["steps"]
    download = _step(stage1["release"], "Download release artifacts")
    assert "fetch-build" in download["run"]
    assert '--attempt "$GITHUB_RUN_ATTEMPT"' in download["run"]
    assert release_steps.index(download) < release_steps.index(_step(stage1["release"], "Create GitHub-only Release"))
    workflow = yaml.safe_load((ROOT / ".github/workflows/release_ai.yml").read_text())
    assert workflow["permissions"]["contents"] == "read"
    for name, job in stage1.items():
        permissions = job.get("permissions", workflow["permissions"])
        assert ("write" in permissions.values()) == (name == "release")
    # RCs publish the Show manifest in release_ai; stable notes can finish before
    # publish.yml has even uploaded it. Exactly its producer may start Stage 2.
    assert _step(stage1["release"], "Dispatch desktop Stage 2")["if"] == "startsWith(steps.tag.outputs.tag, 'gh-v')"
    stable = _job("publish.yml", "dispatch-stable-desktop")
    assert "finalize-github-release" in stable["needs"]
    assert stable["if"] == "needs.resolve-tag.outputs.prerelease == 'false'"
    dispatch = _step(stable, "Dispatch desktop Stage 2")
    assert dispatch["env"]["RELEASE_TAG"] == "${{ needs.resolve-tag.outputs.tag }}"
    assert dispatch["env"]["SOURCE_SHA"] == "${{ needs.resolve-tag.outputs.source_sha }}"
    # npm's launcher installs Avibe from PyPI, so it follows that publication, for stable tags only.
    launcher = _job("publish.yml", "dispatch-npm-launcher")
    assert "publish-avibe-os" in launcher["needs"]
    assert launcher["if"] == stable["if"]
    dispatch = _step(launcher, "Dispatch @avibe/cli")["run"]
    for status in (0, 1):
        result = subprocess.run(["bash", "-e", "-c", f'gh() {{ echo "$*"; return {status}; }}\n{dispatch}'],
                                env={"PATH": "/usr/bin:/bin", "GITHUB_REPOSITORY": "o/r"}, capture_output=True, text=True, timeout=5)
        assert result.returncode == 0 and "workflow run publish_npm.yml --repo o/r --ref master" in result.stdout
        assert ("::warning::" in result.stdout) == bool(status)
    assert set(stage2) == {
        "stage-macos", "stage-rc-macos", "windows-uia", "windows-withheld",
        "release-backstop", "resolve-desktop-release", "desktop-packages-macos", "desktop-packages-windows",
        "sign-inner", "bundle-windows", "sign-outer", "finalize-inner-windows",
        "verify-install-pointer", "announce-stable", "dispatch-mirror", "stage-desktop",
        "certum-windows-sign", "windows-updater-finalize",
    }
    assert stage2["stage-desktop"]["needs"] == [
        "release-backstop", "resolve-desktop-release", "desktop-packages-macos", "desktop-packages-windows",
        "certum-windows-sign", "windows-updater-finalize", "finalize-inner-windows", "stage-macos", "stage-rc-macos", "windows-uia",
    ]
    attach = next(step for step in stage2["stage-desktop"]["steps"]
                  if step.get("name") == "Attach verified desktop assets to the same release")
    assert "desktop_release.py stage" in attach["run"]
    assert "--repo \"$GITHUB_REPOSITORY\"" in attach["run"]


@pytest.mark.parametrize("inner", [True, False])
def test_rc_mac_attachment_waits_for_the_selected_updater_approval_not_uia(inner):
    jobs = yaml.safe_load((ROOT / ".github/workflows/desktop-release.yml").read_text())["jobs"]
    early, rc, full = (jobs[key] for key in ("stage-macos", "stage-rc-macos", "stage-desktop"))
    assert set(rc["needs"]) == {*early["needs"], "finalize-inner-windows", "windows-updater-finalize"}
    assert rc["steps"] == early["steps"] and rc["permissions"] == early["permissions"]
    assert "environment" not in rc
    for key in ("finalize-inner-windows", "windows-updater-finalize"):
        assert jobs[key]["environment"] == "desktop-updater"
    tag = "gh-v3.3.0rc2" if inner else "gh-v3.2.10rc1"
    assert not _evaluate_release_ai_if(early["if"], tag=tag)
    assert not _evaluate_release_ai_if(early["if"], tag="v3.3.0rc2")
    assert _evaluate_release_ai_if(early["if"], tag="v3.3.0")
    args = dict(tag=tag, inner_signing=inner, updater_enabled=True, ancestors_succeeded=False,
                finalize_result="success" if inner else "skipped", updater_result="skipped" if inner else "success",
                certum_result="skipped" if inner else "success", mac_stage="skipped", rc_mac_stage="success")
    assert _evaluate_release_ai_if(rc["if"], **args, uia_result="failure")
    assert not _evaluate_release_ai_if(rc["if"], **{**args, "tag": "v3.3.0"})
    assert _evaluate_release_ai_if(full["if"], **args)
    selected, other = ("finalize_result", "updater_result") if inner else ("updater_result", "finalize_result")
    for bad in ("failure", "skipped", "cancelled", ""):
        assert not _evaluate_release_ai_if(rc["if"], **{**args, selected: bad})
        assert not _evaluate_release_ai_if(rc["if"], **{**args, selected: bad, other: "success"})
        assert not _evaluate_release_ai_if(full["if"], **{**args, "rc_mac_stage": bad, "mac_stage": "success"})
    for failed in ({"cancelled": True}, {"backstop_result": "failure"}, {"resolve_result": "failure"},
                   {"desktop_enabled": False}, {"desktop_macos_result": "failure"}):
        assert not _evaluate_release_ai_if(rc["if"], **args, **failed)


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", ""])
def test_signed_windows_uia_blocks_only_windows_and_reports_withholding(result):
    jobs = yaml.safe_load((ROOT / ".github/workflows/desktop-release.yml").read_text())["jobs"]
    mac, uia, stage = (jobs[key] for key in ("stage-macos", "windows-uia", "stage-desktop"))
    assert set(mac["needs"]) == {"release-backstop", "resolve-desktop-release", "desktop-packages-macos"}
    assert "--macos-only" in mac["steps"][-1]["run"]
    assert uia["permissions"] == {"contents": "read"} and uia["runs-on"] == "windows-latest"
    assert "environment" not in uia and "secrets." not in str(uia) and "upload-artifact" not in str(uia)
    assert "windows-uia" in stage["needs"]
    for tag, inner in [("v3.2.10", False), ("gh-v3.2.15rc9", True)]:
        args = dict(tag=tag, inner_signing=inner, finalize_result="success" if inner else "skipped",
                    certum_result="skipped" if inner else "success", ancestors_succeeded=False)
        assert _evaluate_release_ai_if(uia["if"], **args)
        channel = dict(mac_stage="skipped", rc_mac_stage="success") if inner else {}
        assert not _evaluate_release_ai_if(stage["if"], **args, **channel, uia_result=result)
        assert not _evaluate_release_ai_if(stage["if"], **args, mac_stage=result, rc_mac_stage=result)
        assert _evaluate_release_ai_if(jobs["windows-withheld"]["if"], **args, stage_result="skipped")
    assert "windows_gate_dry_run" not in str(jobs)


def test_windows_fixture_is_dispatch_only_and_cannot_acquire_release_permissions():
    jobs = yaml.safe_load((ROOT / ".github/workflows/release_ai.yml").read_text())["jobs"]
    for name in ("windows-gate-fixture", "windows-gate-rehearsal"):
        assert jobs[name]["permissions"] == {"contents": "read"}
        for event, ref, sha, expected in [("workflow_dispatch", "branch", "a", True),
                                          ("push", "tag", "a", False), ("workflow_dispatch", "tag", "a", False),
                                          ("workflow_dispatch", "branch", "", False)]:
            fields = {"inputs.windows_gate_dry_run": True, "github.event_name": event, "github.ref_type": ref,
                      "inputs.dry_run_sha": sha, "github.sha": "a"}
            assert _workflow_value(jobs[name]["if"], fields) == expected
            assert not _workflow_value(jobs["release-backstop"]["if"], fields)


@pytest.mark.parametrize("dispatch_exit", [0, 1])
def test_desktop_attachment_dispatches_live_mirror_last(tmp_path, dispatch_exit):
    # RC3 attached desktop assets without a follow-up mirror run. Checking
    # workflow_run names alone cannot prove the token-dispatched chain works.
    job = _job("desktop-release.yml", "stage-desktop")
    dispatch = _job("desktop-release.yml", "dispatch-mirror")
    step = _step(dispatch, "Dispatch release mirror")
    attach = _step(job, "Attach verified desktop assets to the same release")
    announce = _job("desktop-release.yml", "announce-stable")
    assert "github_release.py announce" in announce["steps"][-1]["run"]
    assert announce["needs"] == ["resolve-desktop-release", "stage-desktop", "verify-install-pointer"]
    # The dedicated graph test exercises the announcement with skipped ancestors.
    assert not attach.get("continue-on-error", False)
    for failed in [
        {"desktop_macos_result": "failure"},
        {"desktop_windows_result": "failure"},
        {"certum_result": "failure"},
        {"cancelled": True},
    ]:
        assert not _evaluate_release_ai_if(job["if"], tag="v3.2.11", **failed)
    assert dispatch["needs"] == ["stage-desktop", "announce-stable"]
    # Even a failed announcement must dispatch the verified (still silent) asset set.
    assert dispatch["if"] == "${{ !cancelled() && needs.stage-desktop.result == 'success' }}"
    assert announce["permissions"] == job["permissions"] == {"actions": "read", "contents": "write"}
    assert dispatch["permissions"] == {"actions": "write"}
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert step["shell"] == "bash"

    # Execute the workflow's actual shell with only gh replaced: prove the
    # destination, ref, write-mode input, and visible warning on dispatch failure.
    binary = tmp_path / "gh"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path('dispatch.json').write_text(json.dumps(sys.argv[1:]))\n"
        "sys.exit(int(os.environ['DISPATCH_EXIT']))\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
             "GITHUB_REPOSITORY": "fixture/release", "GH_TOKEN": "test-token",
             "DISPATCH_EXIT": str(dispatch_exit)},
        capture_output=True, text=True, timeout=15,
    )
    assert json.loads((tmp_path / "dispatch.json").read_text()) == [
        "workflow", "run", "release-mirror.yml", "--repo", "fixture/release",
        "--ref", "master", "-f", "dry_run=false",
    ]
    assert result.returncode == 0, result.stdout + result.stderr
    assert ("::warning::" in result.stdout) == bool(dispatch_exit)


@pytest.mark.parametrize("tag", ["v3.1.0", "gh-v3.2.0rc1"])
@pytest.mark.parametrize("desktop_enabled", [False, True])
def test_desktop_stage_requires_complete_signed_build(tag, desktop_enabled):
    jobs = yaml.safe_load((ROOT / ".github/workflows/desktop-release.yml").read_text())["jobs"]
    # Legacy updater-off RCs have no final approval. A skipped job cannot authorize attachment.
    args = dict(tag=tag, desktop_enabled=desktop_enabled, updater_enabled=False, updater_result="skipped")
    assert not _evaluate_release_ai_if(jobs["stage-rc-macos"]["if"], **args)
    assert _evaluate_release_ai_if(jobs["stage-desktop"]["if"], **args) is (desktop_enabled and tag.startswith("v"))


@pytest.mark.parametrize(("inner", "finalize", "readback", "deferred", "cancelled", "expected_stage", "expected_announce"), [
    (True, "success", "success", "true", False, True, True),
    (False, "skipped", "success", "true", False, True, True),
    (True, "failure", "success", "true", False, False, False),
    (True, "skipped", "success", "true", False, False, False),
    (True, "cancelled", "success", "true", False, False, False),
    (True, "success", "failure", "true", False, True, False),
    (True, "success", "cancelled", "true", False, True, False),
    (True, "success", "success", "true", True, False, False),
    (True, "success", "success", "", False, True, False),
])
def test_stable_announcement_follows_readback_across_skipped_signing_branch(
    inner, finalize, readback, deferred, cancelled, expected_stage, expected_announce,
):
    jobs = yaml.safe_load((ROOT / ".github/workflows/desktop-release.yml").read_text())["jobs"]
    stage, announce = jobs["stage-desktop"], jobs["announce-stable"]
    assert {"certum-windows-sign", "windows-updater-finalize", "finalize-inner-windows"} <= set(stage["needs"])
    assert set(announce["needs"]) == {"resolve-desktop-release", "stage-desktop", "verify-install-pointer"}
    tag = "v3.2.11" if inner else "v3.2.10"
    stage_runs = _evaluate_release_ai_if(
        stage["if"], tag=tag, inner_signing=inner, updater_enabled=True, finalize_result=finalize,
        certum_result="skipped" if inner else "success", updater_result="skipped" if inner else "success",
        cancelled=cancelled, ancestors_succeeded=False,
    )
    assert stage_runs is expected_stage
    assert _evaluate_release_ai_if(
        announce["if"], tag=tag, stage_result=readback if stage_runs else "skipped",
        deferred_announcement=deferred, cancelled=cancelled, ancestors_succeeded=False,
    ) is expected_announce


def test_install_pointer_blocks_announcement_even_with_signed_desktop():
    announce = _job("desktop-release.yml", "announce-stable")
    for result in ("failure", "cancelled", "skipped", ""):
        assert not _evaluate_release_ai_if(
            announce["if"], tag="v3.2.14", deferred_announcement="true", pointer_result=result,
            ancestors_succeeded=False,
        )
    proof = _job("desktop-release.yml", "verify-install-pointer")
    assert proof["needs"] == "release-backstop"
    assert proof["permissions"] == {"contents": "read"}
    for tag in ("v3.2.14", "gh-v3.2.14rc1", "v3.2.14rc1"):
        assert _evaluate_release_ai_if(proof["if"], tag=tag) == (tag == "v3.2.14")
    for job, source in ((proof, "release-backstop"), (announce, "resolve-desktop-release")):
        step, = [s for s in job["steps"] if "ci_install_pointer.py" in s.get("run", "")]
        assert not step.get("if") and not step.get("continue-on-error")
        assert step["env"]["SOURCE_SHA"] == "${{ needs." + source + ".outputs.source_sha }}"
        assert step["run"].endswith('--stable "$SOURCE_SHA"' + (" --wait" if job is proof else ""))


@pytest.mark.parametrize("substituted", [False, True])
def test_outer_signer_admits_only_installer_verified_by_nsis_readback(tmp_path, substituted):
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell required for the outer signer handoff")
    job = _job("desktop-release.yml", "sign-outer")
    step = _step(job, "Resolve unsigned installer path")
    assert step["env"]["EXPECTED_HASH"] == "${{ needs.bundle-windows.outputs.installer_sha256 }}"
    assert job["steps"].index(step) < job["steps"].index(_step(job, "Sign installer with Certum SimplySign"))
    installer = tmp_path / "windows-input/fixture-setup.exe"
    installer.parent.mkdir()
    approved = b"installer checked by readback"
    installer.write_bytes(approved + (b"changed" if substituted else b""))
    output = tmp_path / "env"
    output.touch()
    result = subprocess.run([pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", step["run"]],
                            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "POWERSHELL_TELEMETRY_OPTOUT": "1",
                                 "GITHUB_ENV": str(output), "EXPECTED_HASH": hashlib.sha256(approved).hexdigest()},
                            cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert (result.returncode != 0) is substituted, result.stderr
    assert output.read_text().splitlines() == ([] if substituted else [f"CERTUM_INSTALLER={installer}"])


@pytest.mark.parametrize(("sha", "tag", "error"), [
    ("A" * 40, "gh-v4.2.0rc1", None), ("a" * 39, "gh-v4.2.0rc1", "40-hex"),
    ("g" * 40, "gh-v4.2.0rc1", "40-hex"), ("b" * 40, "gh-v4.2.0rc1", "tip is the candidate"),
    ("a" * 40, "v4.2.0", "would prove nothing"), ("a" * 40, "not-a-tag", "invalid release tag"),
])
def test_release_build_dry_run_admission(tmp_path, sha, tag, error):
    workflow = yaml.safe_load((ROOT / ".github/workflows/release_ai.yml").read_text())
    assert workflow[True]["workflow_dispatch"]["inputs"]["dry_run_sha"]["default"] == ""
    steps = workflow["jobs"]["release-backstop"]["steps"]
    assert steps[0]["env"]["DRY_RUN_SHA"] == "${{ inputs.dry_run_sha }}"
    output, summary = tmp_path / "output", tmp_path / "summary"
    env = {"EVENT_NAME": "workflow_dispatch", "INPUT_TAG": tag, "DRY_RUN_SHA": sha, "GITHUB_SHA": "a" * 40,
           "OPENAI_MODEL": "", "MAX_COMMITS": "", "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)}
    result = subprocess.run(["bash", "-ec", steps[0]["run"]], env=env, cwd=tmp_path, capture_output=True, text=True)
    assert summary.read_text().splitlines()[0] == "DRY RUN: nothing published."
    if error:
        assert result.returncode and error in result.stderr and not output.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert output.read_text().splitlines() == [f"tag={tag}"]


@pytest.mark.parametrize(("event", "sha", "notes_range"), [
    ("push", "", ""), ("workflow_dispatch", "", ""), ("workflow_dispatch", "a" * 40, ""),
    ("workflow_dispatch", "a" * 40, "v3.2.11..v3.2.12"),
])
@pytest.mark.parametrize("reused", [False, True])
def test_release_build_jobs_and_write_boundaries(event, sha, notes_range, reused):
    workflow = yaml.safe_load((ROOT / ".github/workflows/release_ai.yml").read_text())
    jobs = workflow["jobs"]
    dry = bool(sha)
    inputs = {"inputs.dry_run_sha": sha, "inputs.notes_range": notes_range, "github.event_name": event}
    fields = {"dry_run_sha": sha, "notes_range": notes_range,
              "needs.resolve-show-runtime-ref.result": "skipped" if notes_range else "success",
              "needs.resolve-show-runtime-canonical.result": "skipped" if notes_range else "success",
              "needs.resolve-show-runtime-canonical.outputs.reused": str(reused).lower(),
              "needs.show-runtime-bundles.result": "skipped" if reused else "success"}
    enabled = {name for name, job in jobs.items() if _evaluate_release_ai_if(
        job.get("if", "True"), tag="gh-v4.2.0rc1", event=event, fields=fields,
        ancestors_succeeded=not ((reused and name == "build-assets") or (notes_range and name == "show-runtime-bundles")),
    )}
    expected = {"release-backstop"}
    if not notes_range:
        expected |= {"resolve-show-runtime-ref", "resolve-show-runtime-canonical", "build-assets"}
        if not reused:
            expected.add("show-runtime-bundles")
    if not dry:
        expected.add("release")
    assert enabled == expected
    writers = {name for name, job in jobs.items()
               if set(job.get("permissions", workflow["permissions"]).values()) - {"read", "none"}}
    assert writers == {"release"} and (not dry or writers.isdisjoint(enabled))
    pointer = _step(jobs["release-backstop"], "Rehearse installer proof against candidate bytes")
    assert _workflow_value(pointer["if"], inputs) == bool(dry and not notes_range)
    assert pointer["env"] == {"SOURCE_SHA": "${{ steps.verify.outputs.source_sha }}"}
    assert pointer["run"].endswith('ci_install_pointer.py --rehearse "$SOURCE_SHA"')
    probe = _step(jobs["release-backstop"], "Probe release notes provider (no publish)")
    assert _workflow_value(probe["if"], inputs) == dry
    assert {name: step for name, step in probe["env"].items() if "secrets." in step} == {
        "OPENAI_API_KEY": "${{ secrets.OPENAI_API_KEY }}",
    }
    rehearsal = _step(jobs["release-backstop"], "Rehearse release notes generation (no publish)")
    history_checkout = _step(jobs["release-backstop"], "Checkout full notes rehearsal history")
    assert _workflow_value(rehearsal["if"], inputs) == bool(dry and notes_range)
    assert rehearsal["if"] == history_checkout["if"]
    assert history_checkout["with"] == {
        "ref": "${{ steps.verify.outputs.source_sha }}", "fetch-depth": 0, "persist-credentials": False,
    }
    assert set(rehearsal["env"]) == set(probe["env"]) | {"NOTES_RANGE", "DRY_RUN_SHA"}
    assert all(rehearsal["env"][key] == value for key, value in probe["env"].items())
    assert rehearsal["env"]["DRY_RUN_SHA"] == "${{ steps.verify.outputs.source_sha }}"
    assert rehearsal["run"] == "python3 -I scripts/release_notes.py rehearse"
    notes_upload = _step(jobs["release-backstop"], "Upload rehearsal release notes")
    assert notes_upload["uses"] == _step(jobs["build-assets"], "Upload release artifacts")["uses"]
    assert "env" not in notes_upload
    assert not re.search(r"\b(?:always|failure|cancelled)\s*\(", notes_upload["if"])
    assert _workflow_value(notes_upload["if"], {**inputs, "github.ref_type": "branch"}) == (
        event == "workflow_dispatch" and bool(dry and notes_range)
    )
    assert not _workflow_value(notes_upload["if"], {**inputs, "github.ref_type": "tag"})
    assert not _workflow_value(notes_upload["if"], {
        "github.event_name": "push", "github.ref_type": "branch",
        "inputs.dry_run_sha": "a" * 40, "inputs.notes_range": "v3.2.11..v3.2.12",
    })
    assert notes_upload["with"] == {
        "name": "${{ env.ARTIFACT_PREFIX }}notes-rehearsal-${{ github.run_attempt }}",
        "path": "${{ runner.temp }}/rehearsal-notes.txt",
        "retention-days": 3,
        "if-no-files-found": "error",
    }
    assert all("secrets." not in str(step) for name, job in jobs.items() if name != "release"
               for step in job["steps"] if step is not probe and step is not rehearsal)
    assert probe["run"] == "python3 -I scripts/release_notes.py probe"
    # Real artifact names remain compatible with Stage 2 and reuse across runs;
    # rehearsals may consume real sets but must never become their producers.
    prefix = _workflow_value(workflow["env"]["ARTIFACT_PREFIX"], inputs)
    assert prefix == ("dry-run-" if dry else "")
    steps = [s for name in jobs if name != "release" for s in jobs[name]["steps"]]
    uploads = [s["with"]["name"] for s in steps if s.get("uses", "").startswith("actions/upload-artifact@")]
    assert set(uploads) == {"${{ env.ARTIFACT_PREFIX }}" + name for name in (
        "notes-rehearsal-${{ github.run_attempt }}",
        "show-runtime-reused-${{ github.run_attempt }}", "show-runtime-${{ matrix.artifact }}-${{ github.run_attempt }}",
        "canonical-show-runtime-${{ needs.resolve-show-runtime-ref.outputs.ref }}-${{ matrix.artifact }}",
        "release-dist-${{ github.run_attempt }}", "windows-placeholder-${{ github.run_attempt }}")}
    assert _step(jobs["build-assets"], "Download Show Runtime bundles")["with"]["pattern"] == (
        "${{ env.ARTIFACT_PREFIX }}show-runtime-*-${{ github.run_attempt }}")
    for step in steps:
        uses = step.get("uses", "")
        assert not uses.startswith("actions/cache")
        if uses.startswith("actions/setup-node@"):
            assert _workflow_value(step["with"]["cache"], inputs) == ("" if dry else "npm")
            assert _workflow_value(step["with"]["package-manager-cache"], inputs) == (not dry)
        if uses.startswith("actions/setup-python@"):
            assert "cache" not in step["with"]
    gate = jobs["release-backstop"]["steps"]
    assert gate[1]["with"]["ref"] == "${{ github.workflow_sha }}"
    proof = _step(jobs["release-backstop"], "Require the full master backstop at the tag's exact SHA")
    assert gate[1]["with"]["persist-credentials"] is False
    assert (
        gate.index(proof) < gate.index(probe) < gate.index(history_checkout)
        < gate.index(rehearsal) < gate.index(notes_upload)
    )
    assert proof["env"]["DRY_RUN_SHA"] == "${{ inputs.dry_run_sha }}"
    args = subprocess.check_output(["bash", "-ec", 'python() { printf "%s\\n" "$@"; }\n' + proof["run"]],
                                   env={"DRY_RUN_SHA": sha, "GITHUB_REPOSITORY": "o/r", "RELEASE_TAG": "gh-v4.2.0rc1"}, text=True)
    expected = ["--source-sha", sha, "--unpublished-tag"] if dry else ["--tag"]
    assert args.splitlines()[3:] == expected + ["gh-v4.2.0rc1", "--allow-ancestor"]
    notes_tooling = _step(jobs["release"], "Checkout release notes tooling for older tags")["with"]
    assert notes_tooling["sparse-checkout"].split() == [
        "scripts/release_notes.py",
        "scripts/release_notes_terms.json",
    ]
    assert notes_tooling["sparse-checkout-cone-mode"] is False


@pytest.mark.parametrize(("event", "sha", "conclusion", "signal"), [
    ("push", "", "success", True), ("push", "", "failure", True), ("push", "", "cancelled", True),
    ("workflow_dispatch", "", "success", True), ("workflow_dispatch", "", "failure", True),
    ("workflow_dispatch", "a" * 40, "success", True), ("workflow_dispatch", "a" * 40, "failure", True),
    ("workflow_dispatch", "a" * 40, "cancelled", True), ("workflow_dispatch", "a" * 40, "success", False),
])
def test_mirror_recognises_only_dispatches_with_the_release_dry_run_title(event, sha, conclusion, signal):
    workflow = yaml.safe_load((ROOT / ".github/workflows/release_ai.yml").read_text())
    title = _workflow_value(workflow["run-name"], {"inputs.dry_run_sha": sha, "github.event_name": event})
    if not sha:
        assert not title.strip()  # GitHub supplies the original event-specific title.
    fields = {"github.repository": "avibe-bot/avibe", "github.event_name": "workflow_run",
              "github.event.workflow.path": ".github/workflows/release_ai.yml", "github.event.workflow_run.event": event,
              "github.event.workflow_run.conclusion": conclusion, "github.event.workflow_run.display_title": title if signal else ""}
    mirror = yaml.safe_load((ROOT / ".github/workflows/release-mirror.yml").read_text())
    job = mirror["jobs"]["mirror"]
    assert "concurrency" not in mirror and job["concurrency"] == {"group": "release-mirror", "cancel-in-progress": False}
    condition = job["if"]
    assert _workflow_value(condition, fields) == (not sha or not signal)
    # A push commit title can be arbitrary, including the reserved dispatch title.
    assert _workflow_value(condition, {**fields, "github.event.workflow_run.event": "push"})
    assert _workflow_value(condition, {**fields, "github.event.workflow.path": ""})


def test_release_condition_rejects_failed_backstop():
    jobs = yaml.safe_load((ROOT / ".github/workflows/release_ai.yml").read_text())["jobs"]
    assert not _evaluate_release_ai_if(jobs["release"]["if"], tag="v4.2.0", backstop_result="failure")


def test_stable_regressions_take_only_test_files_from_the_workflow_commit():
    # The tag's commit is built, installed and published; the stable-only regression
    # step overlays exactly its three test files from the workflow's commit, after the
    # distributions exist, and proves the distribution set did not change at all.
    build = _job("publish.yml", "build")
    assert _step(build, "Checkout")["with"]["ref"] == "${{ needs.resolve-tag.outputs.source_sha }}"
    tests = ["tests/test_upgrade_flow.py", "tests/test_install_script.py", "tests/e2e/test_install_command.py"]
    assert _step(build, "Checkout release automation")["with"]["sparse-checkout"].split() == [
        "scripts/github_release.py",
        "scripts/show_runtime_manifest_asset.py",
        "scripts/release_asset_download.py",
        "scripts/release_package_version.py",
        "scripts/release_dist_manifest.py",
        ".github/actions/sqlite-predecessor-contract/action.yml",
        "tests/test_distribution_artifacts.py",
        *tests,
    ]
    names = [step.get("name") for step in build["steps"]]
    regression = names.index("Run release install and upgrade regressions")
    assert names.index("Verify built distribution contracts") < regression < names.index("Upload GitHub release assets")
    run = _step(build, "Run release install and upgrade regressions")["run"]
    loop = re.search(r"for test_file in \\\n(.*?); do\n\s*cp \"release-automation/\$test_file\" \"\$test_file\"\n\s*done", run, re.S)
    assert loop is not None
    assert [item.strip(" \\") for item in loop.group(1).split("\n") if item.strip(" \\")] == tests
    assert run.count("cp ") == 1
    before = run.index("release_dist_manifest.py dist > \"$RUNNER_TEMP/dist-before.sha256\"")
    assert before < loop.start() < run.index("pytest") < run.index('cmp "$RUNNER_TEMP/dist-before.sha256" "$RUNNER_TEMP/dist-after.sha256"')


def _dist_manifest(directory):
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/release_dist_manifest.py"), str(directory)],
        capture_output=True, text=True,
    )


def test_dist_manifest_refuses_symlinks_and_tells_added_files_apart(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "avibe_os-3.2.8-py3-none-any.whl").write_bytes(b"wheel")
    (dist / "avibe_os-3.2.8.tar.gz").write_bytes(b"sdist")
    before = _dist_manifest(dist)
    assert before.returncode == 0 and before.stdout.count("\n") == 2

    (dist / "avibe_os-9.9.9-py3-none-any.whl").write_bytes(b"extra")
    added = _dist_manifest(dist)
    assert added.returncode == 0 and added.stdout != before.stdout
    (dist / "avibe_os-9.9.9-py3-none-any.whl").unlink()

    outside = tmp_path / "outside.whl"
    outside.write_bytes(b"elsewhere")
    (dist / "avibe_os-9.9.9-py3-none-any.whl").symlink_to(outside)
    assert _dist_manifest(dist).returncode != 0
    (dist / "avibe_os-9.9.9-py3-none-any.whl").unlink()

    (dist / "nested").mkdir()
    assert _dist_manifest(dist).returncode != 0
    (dist / "nested").rmdir()

    linked = tmp_path / "linked-dist"
    linked.symlink_to(dist)
    assert _dist_manifest(linked).returncode != 0
    assert _dist_manifest(dist).stdout == before.stdout


def test_every_rc_runs_the_stable_release_regressions_on_its_package():
    # A stable must never be the first build to run these: Stage 1 of every RC runs
    # the same three files against its real package build, before anything publishes.
    def pytest_files(run):
        files = []
        for match in re.finditer(r"(?m)^\s*pytest\b(.*?)\s-v\b", run, re.S):
            files.extend(part.strip(" \\\n") for part in match.group(1).split() if part.startswith("tests/"))
        return files

    stable = _step(_job("publish.yml", "build"), "Run release install and upgrade regressions")["run"]
    rc_job = _job("release_ai.yml", "build-assets")
    rc_step_name = "Verify built distribution contracts and release regressions"
    rc_step = _step(rc_job, rc_step_name)
    rc = rc_step["run"]
    cleanup = rc.split("cleanup_verify_lanes() {\n", 1)[1].split("\n}", 1)[0]
    assert cleanup.index('chmod -R u+rwX -- "$lanes"') < cleanup.index('rm -rf -- "$lanes"')
    assert rc.rstrip().endswith("\ncleanup_verify_lanes\ntrap - EXIT")
    assert pytest_files(rc) == pytest_files(stable) == [
        "tests/test_upgrade_flow.py", "tests/test_install_script.py", "tests/e2e/test_install_command.py",
    ]
    assert 'AVIBE_CORE_WHEEL="$(ls dist/avibe_os-*.whl)"' in rc
    assert 'VIBE_INSTALL_TEST_WHEEL="$AVIBE_CORE_WHEEL"' in rc
    assert rc.index('> "$RUNNER_TEMP/dist-before.sha256"') < rc.index("pytest") < rc.index(
        'cmp "$RUNNER_TEMP/dist-before.sha256" "$RUNNER_TEMP/dist-after.sha256"'
    )
    # The same overlay of the workflow revision's test files as the stable step.
    def overlaid(run):
        loop = re.search(r"for test_file in \\\n(.*?); do\n\s*cp \"release-automation/\$test_file\" \"\$test_file\"\n\s*done", run, re.S)
        assert loop is not None and run.count("cp ") == 1
        return [item.strip(" \\") for item in loop.group(1).split("\n") if item.strip(" \\")]

    assert overlaid(rc) == overlaid(stable) == pytest_files(rc)
    checkout = _step(rc_job, "Checkout release verification")["with"]["sparse-checkout"].split()
    assert "scripts/release_dist_manifest.py" in checkout
    assert all(path in checkout for path in pytest_files(rc))
    # Not skippable and not advisory: it must run and pass for build-assets to succeed.
    for step in (rc_step,
                 _step(_job("publish.yml", "build"), "Run release install and upgrade regressions")):
        assert "if" not in step and not step.get("continue-on-error", False)
        assert step["run"].lstrip().startswith("set -euo pipefail\n") and "docker info" in step["run"]
    names = [step.get("name") for step in rc_job["steps"]]
    position = names.index(rc_step_name)
    assert names.index("Build Python distributions") < position < names.index("Upload release artifacts")
    # The RC's release job publishes only after this job succeeded.
    assert "build-assets" in _job("release_ai.yml", "release")["needs"]


@pytest.mark.parametrize(
    "annotation",
    [
        "Avibe 3.1.0rc1\n\nannounce: avibe:update-notification=default in prose",
        "Avibe 3.1.0rc1\n<!-- avibe:update-notification=default -->\n<!-- avibe:update-notification=none -->",
        "Avibe 3.1.0rc1\n<!-- vibe-remote:update-notification=default -->",
        "Avibe 3.1.0rc1\n<!--avibe:update-notification = default-->",
        "Avibe 3.1.0rc1\nWe add `<!-- avibe:update-notification=default -->` to announce.",
    ],
    ids=["prose-is-not-the-flag", "silent-wins-over-announce", "legacy-brand", "loose-spacing", "quoted-in-a-sentence"],
)
def test_an_rc_needs_the_exact_announce_comment_and_silent_still_wins(tmp_path, annotation):
    _remote, workspace, env, _tag, _source, command = _notes_git_fixture(
        tmp_path, annotation=annotation, existing_body="",
    )
    notes = workspace / "release.md"
    notes.write_text("# Release\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
        cwd=workspace, env=env, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert notes.read_text(encoding="utf-8").count("<!-- avibe:update-notification=none -->") == 1


def _run_notes(tmp_path, *, annotation, notes_text, tag="gh-v3.1.0rc1"):
    _remote, workspace, env, _tag, _source, command = _notes_git_fixture(
        tmp_path, annotation=annotation, existing_body="", tag=tag,
    )
    notes = workspace / "release.md"
    notes.write_text(notes_text, encoding="utf-8")
    for _ in range(2):
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
            cwd=workspace, env=env, capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    return notes.read_text(encoding="utf-8")


SILENT_PAIR = "<!-- avibe:update-notification=none -->\n<!-- vibe-remote:update-notification=none -->\n\n"


def test_the_silent_pair_leads_notes_that_quote_other_markers(tmp_path):
    quoted = (
        "# Notes\n\n<!-- avibe:update-notification=default -->\n\n"
        "```\n<!-- avibe:update-notification=none -->\n```\n"
    )
    text = _run_notes(tmp_path, annotation=None, notes_text=quoted)
    # Leads the body, once across replays, and leaves the text below untouched.
    assert text.startswith(SILENT_PAIR + quoted)


@pytest.mark.parametrize("where", ["annotation", "existing-body"])
def test_a_long_silent_input_beats_the_announce_flag(tmp_path, where):
    filler = "filler line\n" * 20000
    if where == "annotation":
        annotation = "<!-- avibe:update-notification=none -->\n<!-- avibe:update-notification=default -->\n" + filler
        existing = ""
    else:
        annotation = "Avibe 3.1.0rc1\n<!-- avibe:update-notification=default -->"
        existing = "<!-- avibe:update-notification=none -->\n" + filler
    _remote, workspace, env, _tag, _source, command = _notes_git_fixture(
        tmp_path, annotation=annotation, existing_body=existing,
    )
    notes = workspace / "release.md"
    notes.write_text("# Release\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
        cwd=workspace, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert notes.read_text(encoding="utf-8").startswith(SILENT_PAIR)


def test_a_long_flagged_annotation_still_announces(tmp_path):
    annotation = "Avibe 3.1.0rc1\n<!-- avibe:update-notification=default -->\n" + ("filler line\n" * 20000)
    text = _run_notes(tmp_path, annotation=annotation, notes_text="# Release\n")
    assert "update-notification=none" not in text


@pytest.mark.parametrize(("tag", "silent"), [("gh-v01.2.3rc04", False), ("gh-v3.1.0rc1", True)], ids=["noncanonical", "canonical"])
def test_only_canonical_rc_tags_default_to_silent(tmp_path, tag, silent):
    text = _run_notes(tmp_path, annotation="Plain annotation", notes_text="# Release\n", tag=tag)
    assert ("<!-- avibe:update-notification=none -->" in text) is silent


def test_release_notes_fallback_through_collect_generate_and_stage_1_markers(tmp_path):
    from scripts import ci_release_backstop, github_release, release_mirror

    unverified_line = "not verified in this RC: `web-fetch-macos` \u2014 `no runner` (go: `ok`)"
    _, workspace, env, tag, _, preserve_cmd = _notes_git_fixture(
        tmp_path, annotation="Plain annotation", existing_body="", tag="gh-v3.2.12rc3",
    )
    prev = "gh-v3.2.12rc2"
    subject = "test: exercise <!-- avibe:update-notification=default --> safely (#4945)"

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=workspace, env=env, text=True).strip()

    git("tag", prev, "HEAD")
    git("switch", "-c", "side")
    git("-c", "user.name=fixture", "-c", "user.email=fixture@example.test", "commit", "--allow-empty", "-m", subject)
    side = git("rev-parse", "HEAD")
    git("switch", "--detach", prev)
    git("-c", "user.name=fixture", "-c", "user.email=fixture@example.test", "merge", "--no-ff", "side", "-m", "merge side")
    source = git("rev-parse", "HEAD")
    git("tag", "-f", tag, source)
    git("push", "--force", "origin", f"refs/tags/{tag}")  # only the fixture's local bare remote

    step_env = {
        **env, "TAG": tag, "PREV": prev, "REPO": "avibe-bot/avibe",
        "OPENAI_API_KEY": "", "NOTES_SCRIPT": str(ROOT / "scripts" / "release_notes.py"),
        "RELEASE_NOTES_API_BASE_URL": "", "RELEASE_NOTES_MODEL": "", "RELEASE_NOTES_MANUAL_MODEL": "",
        "MAX_COMMITS": "1", "UNVERIFIED_LINE": unverified_line,
    }
    job = _job("release_ai.yml", "release")
    for command in [_step(job, "Collect commits")["run"], _step(job, "Generate release notes (OpenAI)")["run"], preserve_cmd]:
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
            cwd=workspace, env=step_env, capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    final = (workspace / "release.md").read_text(encoding="utf-8")
    assert final.startswith(SILENT_PAIR)
    assert "Fallback release notes:" in final
    assert f"- {side} {subject.replace('<!--', '&lt;!--')}" in final
    assert f"- {source} merge side" in final
    assert f"Full Changelog: https://github.com/avibe-bot/avibe/compare/{prev}...{tag}" in final
    assert github_release._ready_run_id(final, source) == 42
    assert release_mirror.silent_release_notes(final)

    class FixtureApi:
        def get(self, path):
            assert path == f"releases/tags/{tag}"
            return {"body": final}

    override = ci_release_backstop.unverified_from_notes(FixtureApi(), tag, source)
    assert override is not None and override.line() == unverified_line


@pytest.mark.parametrize(
    "workflow_name",
    ["release_ai.yml", "desktop-release.yml", "publish.yml", "release-mirror.yml", "android-release.yml"],
)
def test_release_workflows_never_interpolate_dispatch_inputs_or_tags_into_shell_run(workflow_name):
    workflow = yaml.safe_load((ROOT / ".github/workflows" / workflow_name).read_text(encoding="utf-8"))
    for job_name, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            run = step.get("run")
            if not run:
                continue
            for expr in re.findall(r"\$\{\{[^}]+\}\}", run):
                assert "inputs." not in expr, f"{workflow_name}:{job_name}/{step.get('name')} interpolates {expr}"
                assert "ref_name" not in expr, f"{workflow_name}:{job_name}/{step.get('name')} interpolates {expr}"
                assert ".outputs.tag" not in expr, f"{workflow_name}:{job_name}/{step.get('name')} interpolates {expr}"


@pytest.mark.parametrize(
    ("workflow_name", "step_name"),
    [
        ("release_ai.yml", "Validate release inputs"),
        ("publish.yml", "Validate release tag"),
        ("desktop-release.yml", "Validate release inputs"),
    ],
)
@pytest.mark.parametrize("tag", ["v3.2.12", "gh-v3.2.12rc3", "gh-v3.2.10rc4", "v3.0.13rc1"])
def test_release_backstop_accepts_valid_release_tag_shapes(tmp_path, workflow_name, step_name, tag):
    job = _job(workflow_name, "release-backstop")
    assert job["steps"][0]["name"] == step_name
    command = job["steps"][0]["run"]
    output = tmp_path / "github-output"
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REF_NAME": "master",
        "EVENT_NAME": "workflow_dispatch",
        "INPUT_TAG": tag,
        "RELEASE_TAG": tag,
        "OPENAI_MODEL": "gpt-5.6-sol",
        "MAX_COMMITS": "200",
        "EXPECTED_SOURCE_SHA": "a" * 40,
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    if workflow_name != "desktop-release.yml":
        assert f"tag={tag}" in output.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("workflow_name", "step_name"),
    [
        ("release_ai.yml", "Validate release inputs"),
        ("publish.yml", "Validate release tag"),
        ("desktop-release.yml", "Validate release inputs"),
    ],
)
@pytest.mark.parametrize(
    "bad_tag",
    [
        "",
        "gh-v3.2.12rc3; touch pwned",
        "$(touch pwned)",
        "`touch pwned`",
        "gh-v3.2.12rc3\nevil",
        "v3.2.12-rc1",
        "model-hub-engine-v1.0.0",
        "gh-v3.2.12rc3 ",
        "../heads/master",
    ],
    ids=[
        "empty",
        "semicolon-shell",
        "command-subst",
        "backtick-subst",
        "newline-injection",
        "hyphen-rc",
        "non-release-tag",
        "trailing-space",
        "path-traversal",
    ],
)
def test_release_backstop_refuses_malicious_tag_before_any_build(tmp_path, workflow_name, step_name, bad_tag):
    job = _job(workflow_name, "release-backstop")
    assert job["steps"][0]["name"] == step_name
    command = job["steps"][0]["run"]
    output = tmp_path / "github-output"
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REF_NAME": "master",
        "EVENT_NAME": "workflow_dispatch",
        "INPUT_TAG": bad_tag,
        "RELEASE_TAG": bad_tag,
        "OPENAI_MODEL": "gpt-5.6-sol",
        "MAX_COMMITS": "200",
        "EXPECTED_SOURCE_SHA": "",
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "::error::" in result.stderr
    assert not (tmp_path / "pwned").exists()
    assert not output.exists() or not output.read_text(encoding="utf-8").strip()


@pytest.mark.parametrize(("model", "max_commits", "expected"), [
    ("gpt-5.6 $(touch pwned)", "", "model ID"), (" ", "", "model ID"),
    ("", "200; touch pwned", "max_commits"), ("", "-5", "max_commits"), ("", "000", "max_commits"),
    ("", "", ""), ("vendor/model:free", "700", ""),
])
def test_release_ai_refuses_invalid_model_and_max_commits_inputs(tmp_path, model, max_commits, expected):
    gate = _job("release_ai.yml", "release-backstop")
    step = _step(gate, "Validate release notes inputs")
    proof = _step(gate, "Require the full master backstop at the tag's exact SHA")
    assert gate["steps"].index(step) < gate["steps"].index(proof)
    assert "if" not in step  # Applies to dry runs as well as real releases.
    assert step["env"] == {"RELEASE_NOTES_MANUAL_MODEL": "${{ inputs.model }}", "MAX_COMMITS": "${{ inputs.max_commits }}",
                           "NOTES_RANGE": "${{ inputs.notes_range }}", "DRY_RUN_SHA": "${{ inputs.dry_run_sha }}"}
    result = subprocess.run(["bash", "-ec", step["run"]], cwd=ROOT, capture_output=True, text=True,
                            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path),
                                 "RELEASE_NOTES_MANUAL_MODEL": model, "MAX_COMMITS": max_commits})
    assert bool(result.returncode) == bool(expected)
    assert expected in result.stderr


def test_release_resolve_tag_steps_refuse_malicious_inputs(tmp_path):
    for workflow_name, job_name in (("release_ai.yml", "release"), ("publish.yml", "resolve-tag")):
        command = _step(_job(workflow_name, job_name), "Resolve tag")["run"]
        command = command.replace("${{ github.event_name }}", "workflow_dispatch")
        env = {
            **os.environ,
            "GITHUB_OUTPUT": str(tmp_path / "github-output"),
            "GITHUB_REF_NAME": "master",
            "EVENT_NAME": "workflow_dispatch",
            "INPUT_TAG": "gh-v3.2.12rc3; touch pwned",
            "SOURCE_SHA": "a" * 40,
        }
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode != 0, f"{workflow_name}: {result.stdout + result.stderr}"
        assert "::error::" in result.stderr
        assert not (tmp_path / "pwned").exists()


def test_desktop_release_refuses_invalid_source_sha_input(tmp_path):
    command = _step(_job("desktop-release.yml", "release-backstop"), "Validate release inputs")["run"]
    env = {
        **os.environ,
        "RELEASE_TAG": "gh-v3.2.12rc3",
        "EXPECTED_SOURCE_SHA": "$(touch pwned)",
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "::error::" in result.stderr
    assert not (tmp_path / "pwned").exists()


@pytest.fixture
def windows_receipt_inputs(tmp_path):
    import zipfile

    target = "x86_64-pc-windows-msvc"
    resources = tmp_path / "desktop/src-tauri"
    runtime = resources / "resources/runtime"
    runtime.mkdir(parents=True)
    archive = runtime / "runtime.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for prefix, names in [
            ("tools/bin/", ["node"]), ("python/", ["python", "pythonw"]),
            ("python/Lib/venv/scripts/nt/", ["python", "pythonw"]),
            ("python/Lib/site-packages/pythonwin/", ["Pythonwin"]),
            ("python/Lib/site-packages/win32/", ["pythonservice"]),
            ("python/Lib/site-packages/pip/_vendor/distlib/", ["t32", "t64", "t64-arm", "w32", "w64", "w64-arm"]),
        ]:
            for name in names:
                z.writestr(prefix + name + ".exe", ("MZ inert " + name).encode())
        z.writestr("python/library.dll", b"MZ inert DLL")
        for name in ("avibe", "npm", "node"):
            z.writestr(f"licenses/{name}-LICENSE", b"notice")
    shell, driver = b"MZ signed shell", b"MZ signed driver"
    payload = {"avibe-desktop.exe": shell, "computer-use/cua-driver.exe": driver,
               "runtime/runtime.zip": archive.read_bytes(), "runtime/.keep": b"keep",
               "runtime/runtime-manifest.json": json.dumps({"archive": "runtime.zip",
                   "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}).encode(),
               "computer-use/driver-provenance.json": b'{"origin":"prepared"}'}
    for name in ("policy.yaml", "sources.json", "LICENSE.md", "tools-windows-v0.31.0.json",
                 "legacy/policy.yaml", "legacy/tools-windows-v0.31.0.json",
                 "desktop-control/policy.yaml", "desktop-control/tools-windows-v0.31.0.json"):
        payload["computer-use/" + name] = ("tracked " + name).encode()
    # Use the build's source slots; the fixture's installed paths are a separate namespace.
    slots = {"avibe-desktop.exe": resources.parent / "target/release/avibe-desktop.exe",
             "computer-use/cua-driver.exe": resources / f"binaries/cua-driver-{target}.exe",
             "computer-use/desktop-control/policy.yaml": resources.parent / "cua-driver/desktop-control/policy-windows.yaml",
             "computer-use/driver-provenance.json": resources / f"binaries/cua-driver-{target}.exe.provenance.json"}
    for name, data in payload.items():
        path = slots.get(name, (resources / "resources" / name if name.startswith("runtime/")
                                else resources.parent / "cua-driver" / name.removeprefix("computer-use/")))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    args = dict(installer=tmp_path / "opaque setup.exe", source_sha="b" * 40, target=target,
                shell_sha256=hashlib.sha256(shell).hexdigest(), driver_sha256=hashlib.sha256(driver).hexdigest(),
                resources=resources, output_directory=tmp_path / "evidence")
    return args, payload


@pytest.mark.parametrize("damage", [None, "avibe-desktop.exe", "computer-use/cua-driver.exe", "runtime/runtime.zip",
                                    "runtime/runtime-manifest.json", "computer-use/driver-provenance.json",
                                    "computer-use/LICENSE.md", "computer-use/legacy/policy.yaml",
                                    "computer-use/legacy/tools-windows-v0.31.0.json", "computer-use/desktop-control/policy.yaml",
                                    "computer-use/desktop-control/tools-windows-v0.31.0.json", "signer-shell", "signer-driver"])
def test_windows_receipt_binds_measured_bytes_to_staging_and_signer(windows_receipt_inputs, monkeypatch, damage):
    from scripts import windows_bundle_receipt as receipt

    args, payload = windows_receipt_inputs
    if damage and damage.startswith("signer-"):
        args[damage[7:] + "_sha256"] = "0" * 64
    elif damage:
        original = payload[damage]
        payload[damage] = bytes([original[0] ^ 1]) + original[1:]

    def unpack(_installer, dest, _staged):
        for name, data in payload.items():
            path = dest / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    monkeypatch.setattr(receipt, "read_nsis", unpack)
    if damage is None:
        receipt.produce(**args)
        output = args["output_directory"]
        assert (output / "cua-driver.exe").read_bytes() == payload["computer-use/cua-driver.exe"]
        assert json.loads((output / "receipt.json").read_bytes())["installed_sha256"] == {
            "avibe-desktop.exe": args["shell_sha256"], "computer-use/cua-driver.exe": args["driver_sha256"],
        }
        return
    with pytest.raises(ValueError, match="trusted signed outputs" if damage.startswith("signer-") else "installed hash mismatch"):
        receipt.produce(**args)
    assert not args["output_directory"].exists()


@pytest.mark.parametrize("path", [r"other\cua-driver.exe", r"$PLUGINSDIR\cua-driver.exe", r"..\computer-use\cua-driver.exe",
                                  r"computer-use\CUA-DRIVER.EXE", r"computer-use\cua-driver.exe", "unclassified.exe"])
def test_windows_receipt_refuses_extra_or_alias_before_nsis_extraction(tmp_path, monkeypatch, path):
    from scripts import windows_bundle_receipt as receipt

    installer = tmp_path / "setup.exe"
    installer.write_bytes(b"input")
    records = [r"computer-use\cua-driver.exe", path]
    listing = "\n\n".join(f"Path = {name}\nSize = 5" for name in records)

    def list_only(cmd, **kwargs):
        assert cmd[1] == "l" and "-tNsis" in cmd
        return subprocess.CompletedProcess(cmd, 0, stdout=listing)

    monkeypatch.setattr(receipt, "seven_zip", lambda: "7z")
    monkeypatch.setattr(subprocess, "run", list_only)
    with pytest.raises(ValueError, match="duplicate or unexpected NSIS path"):
        receipt.read_nsis(installer, tmp_path / "extracted", {"computer-use/cua-driver.exe": installer})


@pytest.mark.parametrize("added", ["tools/bin/new.exe", "python/Lib/surprise.dat", "python/PYTHON.EXE"])
def test_windows_receipt_requires_review_of_new_nested_executable(windows_receipt_inputs, added):
    import zipfile
    from scripts import windows_bundle_receipt as receipt

    args, _ = windows_receipt_inputs
    archive = args["resources"] / "resources/runtime/runtime.zip"
    with zipfile.ZipFile(archive, "a") as z:
        z.writestr(added, b"MZ unclassified")
    with pytest.raises(ValueError, match="unclassified|ambiguous"):
        receipt.vendor_hashes(archive)


def test_windows_receipt_cli_extracts_solid_nsis_without_running_setup(windows_receipt_inputs, tmp_path):
    # The real reader's path semantics (SetOutPath, not basename) are not a property
    # of a directory/ZIP fixture. Use the native compiler only, never execute a PE.
    compiler = shutil.which("makensis")
    if not compiler or not (shutil.which("7zz") or shutil.which("7z")):
        pytest.skip("native makensis and 7-Zip required for the actual NSIS fixture")
    args, payload = windows_receipt_inputs
    script = ["Unicode true", "SetCompressor /SOLID lzma", 'Name "inert"', 'OutFile "opaque setup.exe"', "Section"]
    for i, (name, data) in enumerate(payload.items()):
        (tmp_path / f"member{i}").write_bytes(data)
        folder, _, basename = name.rpartition("/")
        location = "$INSTDIR" + ("\\" + folder if folder else "")
        script.extend([f'SetOutPath "{location}"', f'File /oname={basename} "member{i}"'])
    script.extend(['WriteUninstaller "$INSTDIR\\uninstall.exe"', "SectionEnd", 'Section "Uninstall"', "SectionEnd"])
    (tmp_path / "fixture.nsi").write_text("\n".join(script), encoding="utf-8")
    subprocess.run([compiler, "fixture.nsi"], cwd=tmp_path, capture_output=True, check=True, timeout=30)
    cmd = [sys.executable, str(ROOT / "scripts/windows_bundle_receipt.py")]
    for key, value in args.items():
        cmd.extend(["--" + key.replace("_", "-"), str(value)])
    ran = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert ran.returncode == 0, ran.stderr
    output = args["output_directory"]
    assert {p.name for p in output.iterdir()} == {"receipt.json", "cua-driver.exe"}
    assert (output / "cua-driver.exe").read_bytes() == payload["computer-use/cua-driver.exe"]
    assert json.loads((output / "receipt.json").read_bytes()) == {
        "source_sha": args["source_sha"], "target": args["target"],
        "installed_sha256": {"avibe-desktop.exe": args["shell_sha256"], "computer-use/cua-driver.exe": args["driver_sha256"]},
    }
    # A ZIP of all the right bytes named 'setup.exe' must not be accepted.
    import zipfile
    with zipfile.ZipFile(args["installer"], "w") as z:
        for name, data in payload.items():
            z.writestr(name, data)
    cmd[-1] = str(tmp_path / "forged-evidence")
    assert subprocess.run(cmd, capture_output=True, timeout=30).returncode != 0
    assert not (tmp_path / "forged-evidence").exists()


@pytest.fixture
def windows_sealed_inputs(windows_receipt_inputs, tmp_path):
    args, payload = windows_receipt_inputs
    resources = args["resources"]
    prepared = hashlib.sha256(b"before signing").hexdigest()
    (resources.parent / "tauri.release.conf.json").write_bytes(b'{"version":"3.2.11"}')
    provenance = json.dumps({"target": args["target"], "prepared_binary_sha256": prepared}).encode()
    (resources / f'binaries/cua-driver-{args["target"]}.exe.provenance.json').write_bytes(provenance)
    payload["computer-use/driver-provenance.json"] = provenance
    script = [sys.executable, str(ROOT / "scripts/windows_bundle_receipt.py")]
    common = ["--directory", str(resources.parent), "--source-sha", args["source_sha"], "--target", args["target"],
              "--driver-sha256", prepared]
    receipt = tmp_path / "bundle-inputs.json"
    subprocess.run([*script, "seal-inputs", *common, "--output", str(receipt)], check=True, timeout=10)
    producer_digest = hashlib.sha256(receipt.read_bytes()).hexdigest()
    check = [*script, "check-inputs", *common, "--receipt", str(receipt), "--receipt-sha256", producer_digest]
    subprocess.run(check, check=True, timeout=10)
    return {**args, "input_receipt": receipt, "input_receipt_sha256": producer_digest,
            "prepared_driver_sha256": prepared}, payload, check


@pytest.mark.parametrize("damage", ["config", "coherent-runtime", "resealed", "source", "prepared"])
def test_windows_receipt_checks_producer_pin_before_and_after_nsis(windows_sealed_inputs, damage):
    import zipfile
    from scripts import windows_bundle_receipt as receipt

    args, _, check = windows_sealed_inputs
    resources = args["resources"]
    error = "do not match the sealed producer receipt"
    if damage in ("config", "resealed"):
        (resources.parent / "tauri.release.conf.json").write_bytes(b'{"version":"3.2.12"}')
        if damage == "resealed":
            # A self-consistent replacement receipt with all altered input hashes
            # still cannot replace the producer digest passed via job outputs.
            args["input_receipt"].unlink()
            receipt.seal_inputs(resources.parent, args["source_sha"], args["target"],
                                args["prepared_driver_sha256"], args["input_receipt"])
            error = "does not match producer digest"
    elif damage == "coherent-runtime":
        runtime = resources / "resources/runtime"
        with zipfile.ZipFile(runtime / "runtime.zip", "a") as archive:
            archive.writestr("altered.txt", b"post-compile replacement")
        (runtime / "runtime-manifest.json").write_text(json.dumps({"archive": "runtime.zip", "archive_sha256":
            hashlib.sha256((runtime / "runtime.zip").read_bytes()).hexdigest()}), encoding="utf-8")
    elif damage == "source":
        args["source_sha"] = check[check.index("--source-sha") + 1] = "c" * 40
    elif damage == "prepared":
        args["prepared_driver_sha256"] = check[check.index("--driver-sha256") + 1] = "d" * 64
        error = "does not bind the prepared driver"
    ran = subprocess.run(check, capture_output=True, text=True, timeout=10)
    assert ran.returncode != 0 and error in ran.stderr
    with pytest.raises(ValueError, match=error):
        receipt.produce(**args)
    assert not args["output_directory"].exists()


@pytest.mark.parametrize("installed_damage", [False, True])
def test_windows_receipt_pairs_extracted_runtime_with_compiler_inputs(windows_sealed_inputs, monkeypatch, installed_damage):
    from scripts import windows_bundle_receipt as receipt

    args, payload, _ = windows_sealed_inputs
    if installed_damage:
        payload["computer-use/driver-provenance.json"] += b" "

    def extract(_installer, dest, _staged):
        for name, data in payload.items():
            path = dest / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    monkeypatch.setattr(receipt, "read_nsis", extract)
    if installed_damage:
        with pytest.raises(ValueError, match="installed hash mismatch: computer-use/driver-provenance.json"):
            receipt.produce(**args)
        assert not args["output_directory"].exists()
    else:
        receipt.produce(**args)
        assert (args["output_directory"] / "cua-driver.exe").read_bytes() == payload["computer-use/cua-driver.exe"]


@pytest.mark.parametrize("change", [None, "installer", "receipt", "shell", "driver", "source", "target", "extra", "duplicate"])
def test_windows_receipt_final_handoff_checks_exact_artifacts_and_identities(tmp_path, change):
    # Publisher/Updater do not execute setup or independently infer the inner
    # digests from downloaded evidence. Their authorization is the job outputs.
    installer, receipt = tmp_path / "release asset.exe", tmp_path / "receipt.json"
    installer.write_bytes(b"inert outer bytes")
    outer = hashlib.sha256(installer.read_bytes()).hexdigest()
    source, target, shell, driver = "c" * 40, "x86_64-pc-windows-msvc", "1" * 64, "2" * 64
    installed = {"avibe-desktop.exe": shell, "computer-use/cua-driver.exe": driver}
    record = {"source_sha": source, "target": target, "installed_sha256": installed}
    if change in ("shell", "driver"):
        installed["avibe-desktop.exe" if change == "shell" else "computer-use/cua-driver.exe"] = "9" * 64
    elif change == "source":
        record["source_sha"] = "0" * 40
    elif change == "target":
        record["target"] = "not-the-producer-target"
    elif change == "extra":
        installed["unexpected.exe"] = shell
    raw = json.dumps(record)
    if change == "duplicate":
        raw = '{"target": "ignored", ' + raw[1:]
    receipt.write_bytes(raw.encode())
    pin = hashlib.sha256(receipt.read_bytes()).hexdigest()
    if change == "installer":
        installer.write_bytes(b"different validly transferred outer bytes")
    if change == "receipt":
        receipt.write_bytes(receipt.read_bytes() + b" ")  # same metadata, not the producer's bytes
    command = [sys.executable, str(ROOT / "scripts/windows_bundle_receipt.py"), "check-final",
               "--installer", str(installer), "--installer-sha256", outer, "--receipt", str(receipt),
               "--receipt-sha256", pin, "--shell-sha256", shell, "--driver-sha256", driver,
               "--source-sha", source, "--target", target]
    result = subprocess.run(command, capture_output=True, text=True, timeout=10)
    if change is None:
        assert result.returncode == 0, result.stderr
    else:
        expected = {"installer": "outer signer digest", "receipt": "producer digest", "duplicate": "duplicate installed"}
        assert result.returncode != 0 and expected.get(change, "release identity and signed outputs") in result.stderr
