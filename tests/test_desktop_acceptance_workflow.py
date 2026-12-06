"""Control-plane admission precedes download; the production-identity job never runs branch code."""

import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("acceptance_build_run", ROOT / "desktop/scripts/acceptance_build_run.py")
admission = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(admission)
SHA = "d" * 40
VERSION = "3.2.12-acceptance.1"


@pytest.fixture
def metadata(monkeypatch):
    source = (ROOT / ".github/workflows/desktop-package.yml").read_bytes()
    repo = {"full_name": "avibe-bot/avibe", "id": 100}
    results = {
        "actions/runs/123": {"id": 123, "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
                            "path": ".github/workflows/desktop-package.yml", "head_sha": SHA, "head_branch": "acceptance/fixture",
                            "created_at": "2026-12-01T00:00:01Z", "run_attempt": 1, "head_repository": dict(repo), "repository": repo,
                            "actor": {"login": "not-the-pusher"}},
        "activity?ref=refs%2Fheads%2Facceptance%2Ffixture&direction=desc&per_page=1": [
            {"ref": "refs/heads/acceptance/fixture", "after": SHA, "activity_type": "branch_creation",
             "timestamp": "2026-12-01T00:00:00Z", "actor": {"login": "maxvint", "id": 1715211}}],
        "contents/.github/workflows/desktop-package.yml?ref=" + SHA: {"sha": hashlib.sha1(b"blob %d\0" % len(source) + source).hexdigest()},
        "actions/runs/123/attempts/1/jobs?per_page=100": {"total_count": 1, "jobs": [{"name": "Unsigned Apple silicon acceptance app", "conclusion": "success"}]},
        "actions/runs/123/artifacts?name=unsigned-acceptance-app.tar&per_page=2": {"total_count": 1, "artifacts": [
            {"name": "unsigned-acceptance-app.tar", "id": 987, "expired": False, "size_in_bytes": 300,
             "digest": "sha256:" + "a" * 64}]},
    }
    monkeypatch.setattr(admission, "github", results.__getitem__)
    return list(results.values())


def test_admission_records_server_pusher_not_dispatcher(metadata):
    result = admission.admit(SHA, "123", VERSION)
    assert result == {"commit": SHA, "branch": "acceptance/fixture", "pusher": "maxvint", "build_run": "123",
                      "version": VERSION, "artifact_id": 987, "artifact_sha256": "a" * 64}


@pytest.mark.parametrize("section,key,value", [
    ("run", "event", "push"), ("run", "head_sha", "e" * 40), ("run", "head_branch", "master"),
    ("run", "path", ".github/workflows/other.yml"), ("run", "run_attempt", 2), ("run", "conclusion", "failure"),
    ("run", "head_repository", {"id": 101}), ("activity", "after", "e" * 40), ("activity", "ref", "refs/tags/acceptance/fixture"),
    ("activity", "timestamp", "2026-12-01T01:00:00Z"), ("activity", "activity_type", "branch_deletion"),
    ("activity", "actor", {"login": "not-allowed", "id": 1715211}), ("activity", "actor", {"login": "maxvint", "id": 999}),
    ("workflow", "sha", "f" * 40), ("jobs", "total_count", 101), ("jobs", "jobs", [{"name": "Unsigned Apple silicon acceptance app", "conclusion": "skipped"}]),
    ("listing", "total_count", 2), ("artifact", "name", "other.tar"), ("artifact", "expired", True),
    ("artifact", "size_in_bytes", 2**31 + 1), ("artifact", "digest", "sha256:bad"),
])
def test_rejects_near_miss_server_metadata(metadata, section, key, value):
    run, activities, source, jobs, listing = metadata
    subjects = {"run": run, "activity": activities[0], "workflow": source, "jobs": jobs, "listing": listing, "artifact": listing["artifacts"][0]}
    subjects[section][key] = value
    with pytest.raises(ValueError):
        admission.admit(SHA, "123", VERSION)


@pytest.mark.parametrize("commit,run_id,version", [(SHA.upper(), "123", VERSION), (SHA[:-1], "123", VERSION),
    (SHA + "\n", "123", VERSION), (SHA, "1e2", VERSION), (SHA, "12/3", VERSION), (SHA, "123", "3.2.12-rc.1"),
    (SHA, "123", "3.2.12-acceptance.01"), (SHA, "123", VERSION + "\n")])
def test_rejects_invalid_dispatch_inputs_before_api(monkeypatch, commit, run_id, version):
    monkeypatch.setattr(admission, "github", lambda path: pytest.fail("must validate before calling GitHub"))
    with pytest.raises(ValueError):
        admission.admit(commit, run_id, version)


def load(name):
    return yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)


def test_unsigned_build_is_a_branch_ref_job_without_deployment_or_signing():
    jobs = load("desktop-package.yml")["jobs"]
    branch = jobs["unsigned-acceptance"]
    assert jobs["package"]["if"] == "${{ !startsWith(github.ref, 'refs/heads/acceptance/') }}"
    assert branch["if"] == "github.event_name == 'workflow_dispatch' && startsWith(github.ref, 'refs/heads/acceptance/') && !inputs.warmup && !inputs.release_tag"
    assert branch["name"] == admission.JOB and branch["runs-on"] == "macos-26"
    assert branch["permissions"] == {"contents": "read"} and "environment" not in branch and "strategy" not in branch
    body = json.dumps(branch)
    assert not re.search(r"\bsecrets\b|macos_signing\.py|--codesign-identity", body, re.I)
    run = "\n".join(step.get("run", "") for step in branch["steps"])
    assert "--no-sign" in run and "--keep-arm64-linker-signature" in run
    assert "USTAR_FORMAT" in run and "arcname='Avibe.app'" in run
    assert branch["steps"][-1]["with"] == {"path": "${{ runner.temp }}/unsigned-acceptance-app.tar", "archive": "false",
                                           "if-no-files-found": "error", "retention-days": "3"}


def test_master_signer_exposes_only_fixed_credentials_tools_and_artifacts():
    workflow = load("desktop-acceptance-sign.yml")
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {"commit", "build_run_id", "version"}
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    assert set(workflow["jobs"]) == {"sign"}
    job = workflow["jobs"]["sign"]
    assert "permissions" not in job and job["environment"] == "desktop-updater"
    assert job["if"] == "github.repository == 'avibe-bot/avibe' && github.ref == 'refs/heads/master'"
    assert job["env"] == {"BUILD_RUN_ID": "${{ inputs.build_run_id }}", "ACCEPTANCE_COMMIT": "${{ inputs.commit }}",
                           "ACCEPTANCE_VERSION": "${{ inputs.version }}", "DEVELOPER_DIR": "/Applications/Xcode_26.6.app/Contents/Developer"}
    steps = job["steps"]
    uses = {s["uses"].split("@")[0]: s["with"] for s in steps if "uses" in s}
    assert set(uses) == {"actions/checkout", "actions/setup-python", "actions/download-artifact", "actions/upload-artifact"}
    assert all(re.fullmatch(r"actions/[a-z-]+@[a-f0-9]{40}", s["uses"]) for s in steps if "uses" in s)
    assert uses["actions/checkout"] == {"ref": "${{ github.sha }}", "persist-credentials": "false"}
    assert uses["actions/setup-python"] == {"python-version": "3.12"}
    download = uses["actions/download-artifact"]
    assert download == {"github-token": "${{ github.token }}", "artifact-ids": "${{ steps.admit.outputs.artifact_id }}",
                        "run-id": "${{ env.BUILD_RUN_ID }}", "path": "${{ runner.temp }}/acceptance-incoming",
                        "skip-decompress": "true", "digest-mismatch": "error"}
    upload = uses["actions/upload-artifact"]
    assert upload["retention-days"] == "3" and upload["if-no-files-found"] == "error"
    assert upload["name"] == "avibe-acceptance-${{ env.ACCEPTANCE_VERSION }}-aarch64"
    assert upload["path"].splitlines() == ["${{ runner.temp }}/acceptance-output/" + p for p in
        ("Avibe_${{ env.ACCEPTANCE_VERSION }}_aarch64-apple-darwin.dmg", "SHA256SUMS", "SOURCE.json")]
    credentials = set("APPLE_CERTIFICATE APPLE_CERTIFICATE_PASSWORD APPLE_SIGNING_IDENTITY APPLE_TEAM_ID APPLE_API_KEY APPLE_API_ISSUER APPLE_API_PRIVATE_KEY APPLE_PROVISIONING_PROFILE".split())
    importer = next(s for s in steps if " import-identity " in s.get("run", ""))
    assert importer["env"] == {name: "${{ secrets." + name + " }}" for name in credentials}
    # Strip just those canonical bindings; all other accesses (including aliases,
    # brackets and whole-context serialization) and local/remote actions are forbidden.
    importer.pop("env")
    assert not re.search(r"\bsecrets\b|TAURI_|actions/cache", json.dumps(workflow), re.I)
    commands = "\n".join(s.get("run", "") for s in steps)
    assert "${{" not in commands
    assert not re.search(r"\b(?:npm|pip|cargo|launch|eval|smoke|probe)\b|(?<![.\w])(?:source|open)\s|/Contents/MacOS/", commands)
    assert all("working-directory" not in s and "shell" not in s for s in steps)
    ordered = ["acceptance_build_run.py", "actions/download-artifact@", " admit-app ", " import-identity ", " resign-runtime ",
               ' sign-app ', ' notarize \\"$APP', 'create-macos-dmg.sh', ' sign-dmg ', ' notarize \\"$DMG', ' verify-release ',
               'actions/upload-artifact@', ' cleanup ']
    indices = [next(i for i, s in enumerate(steps) if token in json.dumps(s)) for token in ordered]
    assert indices == sorted(set(indices))
    assert steps[-1]["if"] == "always()" and "public for 3 days" in workflow["run-name"]
