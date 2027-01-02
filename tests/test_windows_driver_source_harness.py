"""Host-side checks for the hosted native runner, not Windows execution evidence."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import sys
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "desktop/scripts/test-windows-driver-source.ps1"


def test_native_runner_applies_full_patch_before_supplement(monkeypatch, tmp_path):
    script = RUNNER.read_text()
    # Execute the embedded Python without depending on its PowerShell binding name.
    match = re.search(r"@'\n(from __future__ import annotations\n.*?)\n'@", script, re.S)
    assert match
    helper = compile(match[1], "native-source-helper", "exec")
    manifest = json.loads((ROOT / "desktop/cua-driver/sources.json").read_text())
    archive = tmp_path / "source.tar.gz"
    archive_bytes = b"test-owned source archive"
    manifest["driver"]["source"]["sha256"] = hashlib.sha256(archive_bytes).hexdigest()
    patch1 = tmp_path / "0001.patch"
    patch2 = tmp_path / "0002.patch"
    patch7 = tmp_path / "0007.patch"
    patch10 = tmp_path / "0010.patch"
    patch13 = tmp_path / "0013.patch"
    patch1.write_bytes(b"full first patch")
    patch2.write_bytes(b"Windows supplement")
    patch7.write_bytes(b"Windows desktop control")
    patch10.write_bytes(b"Windows window capture")
    patch13.write_bytes(b"Windows desktop observe stability")
    manifest["driver"]["patch"]["sha256"] = hashlib.sha256(patch1.read_bytes()).hexdigest()
    manifest["driver"]["windows"]["patches"][0]["sha256"] = hashlib.sha256(patch1.read_bytes()).hexdigest()
    manifest["driver"]["windows"]["patches"][1]["sha256"] = hashlib.sha256(patch2.read_bytes()).hexdigest()
    manifest["driver"]["windows"]["patches"][2]["sha256"] = hashlib.sha256(patch7.read_bytes()).hexdigest()
    manifest["driver"]["windows"]["patches"][3]["sha256"] = hashlib.sha256(patch10.read_bytes()).hexdigest()
    manifest["driver"]["windows"]["patches"][4]["sha256"] = hashlib.sha256(patch13.read_bytes()).hexdigest()
    manifest_path = tmp_path / "sources.json"
    manifest_path.write_text(json.dumps(manifest))
    destination = tmp_path / "source"
    events = []

    def download(url, path):
        assert url == manifest["driver"]["source"]["url"]
        path.write_bytes(archive_bytes)

    def extract_driver_source(selected, path, target):
        assert selected == manifest
        assert path == archive and target == destination
        events.append("extract")
        return target

    def apply_driver_patch(selected, target):
        assert target == destination
        events.append(selected["driver"]["patch"]["file"])

    monkeypatch.setattr(
        runpy,
        "run_path",
        lambda _: {
            "download": download,
            "extract_driver_source": extract_driver_source,
            "apply_driver_patch": apply_driver_patch,
        },
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "helper",
            "prepare.py",
            str(manifest_path),
            str(patch1),
            str(patch2),
            str(patch7),
            str(patch10),
            str(patch13),
            str(archive),
            str(destination),
        ],
    )
    exec(helper, {})
    assert events == [
        "extract",
        manifest["driver"]["patch"]["file"],
        "patches/0002-windows-security-boundary.patch",
        "patches/0007-windows-desktop-control.patch",
        "patches/0010-windows-window-capture.patch",
        "patches/0013-windows-desktop-observe-stability.patch",
    ]
    events.clear()
    patch1.write_bytes(b"modified first patch")
    with pytest.raises(ValueError, match="0001 patch hash"):
        exec(helper, {})
    assert events == []


def test_native_runner_shares_single_three_attempt_download_budget(monkeypatch, tmp_path):
    script = RUNNER.read_text()
    match = re.search(r"@'\n(from __future__ import annotations\n.*?)\n'@", script, re.S)
    assert match
    helper = compile(match[1], "native-source-helper", "exec")
    manifest = json.loads((ROOT / "desktop/cua-driver/sources.json").read_text())
    archive = tmp_path / "source.tar.gz"
    archive_bytes = b"verified source archive"
    manifest["driver"]["source"]["sha256"] = hashlib.sha256(archive_bytes).hexdigest()
    patch1, patch2, patch7, patch10, patch13 = (
        tmp_path / "0001.patch",
        tmp_path / "0002.patch",
        tmp_path / "0007.patch",
        tmp_path / "0010.patch",
        tmp_path / "0013.patch",
    )
    patch1.write_bytes(b"p1")
    patch2.write_bytes(b"p2")
    patch7.write_bytes(b"p7")
    patch10.write_bytes(b"p10")
    patch13.write_bytes(b"p13")
    manifest["driver"]["patch"]["sha256"] = hashlib.sha256(b"p1").hexdigest()
    manifest["driver"]["windows"]["patches"][0]["sha256"] = hashlib.sha256(b"p1").hexdigest()
    manifest["driver"]["windows"]["patches"][1]["sha256"] = hashlib.sha256(b"p2").hexdigest()
    manifest["driver"]["windows"]["patches"][2]["sha256"] = hashlib.sha256(b"p7").hexdigest()
    manifest["driver"]["windows"]["patches"][3]["sha256"] = hashlib.sha256(b"p10").hexdigest()
    manifest["driver"]["windows"]["patches"][4]["sha256"] = hashlib.sha256(b"p13").hexdigest()
    manifest_path = tmp_path / "sources.json"
    manifest_path.write_text(json.dumps(manifest))
    destination = tmp_path / "source"
    prepare_path = ROOT / "desktop/scripts/prepare-cua-driver.py"
    real_prepare = runpy.run_path(str(prepare_path))
    real_download = real_prepare["download"]
    real_run_path = runpy.run_path

    def _run_path_wrapper(path_str, *args, **kwargs):
        if Path(path_str) == prepare_path:
            return {
                "download": real_download,
                "extract_driver_source": lambda selected, path, target: target,
                "apply_driver_patch": lambda selected, target: None,
            }
        return real_run_path(path_str, *args, **kwargs)

    class _FakeResponse(io.BytesIO):
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            self.close()

    monkeypatch.setattr(runpy, "run_path", _run_path_wrapper)
    monkeypatch.setattr(
        sys,
        "argv",
        ["helper", str(prepare_path), str(manifest_path), str(patch1), str(patch2), str(patch7), str(patch10), str(patch13), str(archive), str(destination)],
    )

    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)

    # 1. Mixed HTTP 503 + truncated archive + valid archive shares one 3-attempt budget.
    requests = 0

    def mixed_urlopen(request, timeout=None):
        nonlocal requests
        requests += 1
        if requests == 1:
            raise urllib.error.HTTPError(request.full_url, 503, "Service Unavailable", {}, io.BytesIO(b""))
        if requests == 2:
            return _FakeResponse(b"truncated")
        return _FakeResponse(archive_bytes)

    monkeypatch.setattr(urllib.request, "urlopen", mixed_urlopen)
    exec(helper, {})
    assert requests == 3
    assert sleeps == [2.0, 6.0]

    # 2. Persistent HTTP 503 makes exactly 3 requests and 2 sleeps (never 9 requests).
    requests = 0
    sleeps.clear()

    def persistent_503(request, timeout=None):
        nonlocal requests
        requests += 1
        raise urllib.error.HTTPError(request.full_url, 503, "Service Unavailable", {}, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", persistent_503)
    with pytest.raises(urllib.error.HTTPError):
        exec(helper, {})
    assert requests == 3
    assert sleeps == [2.0, 6.0]

    # 3. Persistent truncated archive makes exactly 3 requests and raises ValueError.
    requests = 0
    sleeps.clear()

    def persistent_truncated(request, timeout=None):
        nonlocal requests
        requests += 1
        return _FakeResponse(b"truncated")

    monkeypatch.setattr(urllib.request, "urlopen", persistent_truncated)
    with pytest.raises(ValueError, match="downloaded source archive hash"):
        exec(helper, {})
    assert requests == 3
    assert sleeps == [2.0, 6.0]

    # 4. Permanent HTTP 404 makes exactly 1 request and 0 sleeps.
    requests = 0
    sleeps.clear()

    def http_404(request, timeout=None):
        nonlocal requests
        requests += 1
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", http_404)
    with pytest.raises(urllib.error.HTTPError):
        exec(helper, {})
    assert requests == 1
    assert sleeps == []


def test_production_capture_uses_isolated_direct_mcp(monkeypatch, tmp_path):
    capture = runpy.run_path(str(ROOT / "desktop/scripts/capture-windows-cua-driver.py"))
    calls = []
    response = {"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "click"}]}}

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        assert kwargs["env"]["CUA_DRIVER_MCP_ENVELOPES"] == "0"
        assert kwargs["env"]["CUA_DRIVER_PERMISSION_MODE"] == "standard"
        assert kwargs["env"]["CUA_DRIVER_RS_TELEMETRY_ENABLED"] == "false"
        assert kwargs["env"]["HOME"] != os.environ.get("HOME")
        assert b'"method":"tools/list"' in kwargs["input"]
        return SimpleNamespace(
            returncode=0,
            stdout=(json.dumps({"id": 1, "result": {}}) + "\n" + json.dumps(response) + "\n").encode(),
            stderr=b"",
        )

    monkeypatch.setattr(capture["subprocess"], "run", fake_run)
    result, raw, stderr = capture["run_tools_list"](tmp_path / "cua-driver.exe", timeout=5)
    assert result == response
    assert raw.endswith(b"\n")
    assert stderr == b""
    assert calls[0][0] == [str(tmp_path / "cua-driver.exe"), "mcp", "--direct"]


def driver_job(name='verify'):
    workflow = yaml.safe_load((ROOT / ".github/workflows/windows-driver.yml").read_text())
    return workflow["jobs"][name]


def test_production_capture_is_a_required_parallel_windows_job():
    jobs = yaml.safe_load((ROOT / ".github/workflows/desktop-shell.yml").read_text())["jobs"]
    (caller,) = (job for job in jobs.values() if job.get("uses") == "./.github/workflows/windows-driver.yml")
    job = driver_job('native')
    for required in (caller, job):
        assert not {"if", "needs", "continue-on-error"}.intersection(required)
    assert job['strategy']['matrix']['leg'] == ['debug', 'release']
    assert driver_job()['needs'] == 'native'
    assert job["runs-on"] == "windows-latest"
    steps = job["steps"]
    (checkout,) = (s for s in steps if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    sources = {s['if']: s['run'] for s in steps if 'test-windows-driver-source.ps1' in s.get('run', '')}
    assert sources == {"matrix.leg == 'debug'": './scripts/test-windows-driver-source.ps1',
                       "matrix.leg == 'release'": './scripts/test-windows-driver-source.ps1 -SourceReleaseOnly'}
    assert all('continue-on-error' not in s for s in steps)
    assert any("uv sync --frozen --no-install-project --no-dev" in step.get("run", "")
               and step['if'] == "matrix.leg == 'release'" for step in steps)
    upload = next(step for step in driver_job()['steps'] if step.get("with", {}).get("name", "").startswith("windows-cua-driver-production-"))
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["path"].strip().endswith("production/**")
    downloads = [step["with"] for step in driver_job()["steps"] if step.get("uses", "").startswith("actions/download-artifact@")]
    assert downloads == [
        {
            "pattern": "windows-driver-leg-*-${{ github.sha }}-${{ github.run_id }}-*",
            "path": "${{ runner.temp }}/incoming",
        },
    ]
    workflow = yaml.safe_load((ROOT / ".github/workflows/windows-driver.yml").read_text())
    assert workflow["permissions"] == {"contents": "read"}


@pytest.mark.parametrize("path", [
    ".github/workflows/windows-driver.yml",
    ".github/workflows/desktop-shell.yml",
    "tests/test_windows_driver_source_harness.py",
    "desktop/scripts/windows_driver_evidence.py",
])
def test_driver_gate_changes_require_native_execution(path):
    from scripts.ci_docs_only import scope_of
    from scripts.ci_fast_pr import selected
    from scripts.ci_scope import make_plan

    scope = scope_of([("M", "100644", "100644", path)], True)
    _, jobs = selected(scope)
    assert "desktop-shell" in jobs
    assert make_plan("PR", scope)["jobs"]["desktop-shell"] == "run"


def test_driver_workflow_receives_actionlint_validation():
    from scripts.ci_manifest_guard import WORKFLOW_NAMES

    assert "windows-driver.yml" in WORKFLOW_NAMES


@pytest.mark.parametrize('fault', [
    None, 'cross-attempt-rerun', 'missing-leg', 'single-flattened', 'sha', 'run', 'attempt',
    'attempt-dir-mismatch', 'future-attempt', 'newest-attempt-failed', 'stray-dir', 'source',
    'duplicate', 'missing-case', 'missing-refusal', 'missing-verdict', 'failed-refusal',
    'exe', 'capture', 'changed-receipt', 'dc-patch', 'dc-missing', 'dc-unverified',
    'dc-policy', 'dc-snapshot', 'dc-wire',
])
def test_receipt_index_binds_candidate_binary_and_native_results(tmp_path, fault):
    binder = runpy.run_path(str(ROOT / 'desktop/scripts/windows_driver_evidence.py'))
    sha = 'b' * 40
    run_id = '1234'
    identity = {'sha': sha, 'run': run_id, 'attempt': '2'}
    rootname = 'avibe-windows-driver-security-' + 'a' * 32
    incoming = tmp_path / 'incoming'
    debug_attempt = '3' if fault == 'future-attempt' else '2'
    release_attempt = '1' if fault == 'cross-attempt-rerun' else '2'
    debug_dir = incoming / f'windows-driver-leg-debug-{sha}-{run_id}-{debug_attempt}'
    release_dir = incoming / f'windows-driver-leg-release-{sha}-{run_id}-{release_attempt}'
    debug, release = debug_dir / rootname, release_dir / rootname
    debug.mkdir(parents=True)
    transport = release / 'logs/refusal-transport'
    transport.mkdir(parents=True)
    (release / 'production').mkdir()
    binary = b'candidate exe'
    digest = hashlib.sha256(binary).hexdigest()
    dc_wire_bytes = b'{"tools":[]}\n'
    dc_wire_digest = hashlib.sha256(dc_wire_bytes).hexdigest()
    (release / 'production/desktop-control-wire.raw.json').write_bytes(dc_wire_bytes)
    dc_profile = {
        'policy': 'desktop-control/policy-windows.yaml',
        'policy_sha256': '1' * 64,
        'tool_snapshot': 'desktop-control/tools-windows-v0.31.0.json',
        'tool_snapshot_sha256': '2' * 64,
    }
    common = dict(schema_version=1, avibe_head=sha, source_commit='upstream', source_archive='source.tgz',
                  source_archive_sha256='archive hash', patch_0001={}, patch_0002={},
                  patch_0007={} if fault == 'dc-missing' else {'sha256': '7' * 64},
                  patch_0010={'sha256': 'a' * 64},
                  patch_0013={'sha256': 'd' * 64},
                  desktop_control_profile=dc_profile, ordinary_profile={})
    verdict = {'binary_sha256': digest, 'verdict': 'FAIL' if fault == 'failed-refusal' else 'PASS'}
    dp = dict(common, expected_test_count=35, test_binaries=['core', 'platform'])
    rp = dict(common, expected_test_count=0, test_binaries=[], production_binary_sha256=digest,
              production_capture={}, native_refusal_transport=verdict)
    write = binder['write']
    write(debug / 'provenance.json', dp)
    write(release / 'provenance.json', {**rp, 'source_commit': 'wrong' if fault == 'source' else 'upstream'})
    (release / 'production/cua-driver.exe').write_bytes(b'other exe' if fault == 'exe' else binary)
    (release / 'production/cua-driver.exe.sha256').write_text(digest)
    write(release / 'production/capture.json', {
        'binary_sha256': 'wrong' if fault == 'capture' else digest,
        **({} if fault == 'dc-missing' else {'patch_0007_sha256': 'wrong' if fault == 'dc-patch' else '7' * 64}),
        'patch_0010_sha256': 'a' * 64,
        'patch_0013_sha256': 'd' * 64,
        'desktop_control_wire_verified': False if fault == 'dc-unverified' else True,
        'desktop_control_policy_sha256': 'wrong' if fault == 'dc-policy' else '1' * 64,
        'desktop_control_snapshot_sha256': 'wrong' if fault == 'dc-snapshot' else '2' * 64,
        'desktop_control_wire_sha256': 'wrong' if fault == 'dc-wire' else dc_wire_digest,
    })
    if fault != 'missing-verdict':
        write(transport / 'verdict.json', verdict)

    def junit(path, name):
        path.write_text(f'<testsuite tests="1" failures="0" skipped="0"><testcase name="{name}"/></testsuite>')

    if fault != 'missing-refusal':
        junit(transport / 'junit.xml', 'protected-window-daemon-core-sdk-and-positive-readback')
    for i in range(34 if fault == 'missing-case' else 35):
        junit(debug / f'junit-case{i}.xml', f'case{0 if fault == "duplicate" else i}')
    junit(debug / binder['GUARD'], 'expected-test-count-and-no-skip-guard')
    receipts = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in debug.glob('junit-*.xml')}
    for role, root, leg_att in (('debug', debug, debug_attempt), ('release', release, release_attempt)):
        leg_id = {**identity, 'attempt': '1' if (role == 'debug' and fault == 'attempt-dir-mismatch') else leg_att}
        stamp = binder['stamp'](root, role, leg_id)
        if role == 'debug' and fault in identity:
            stamp[fault] = 'other'
        write(root / 'leg.json', stamp)
    if fault == 'cross-attempt-rerun':
        # Attempt 1 debug failed (no leg.json) while attempt 1 release passed; attempt 2 debug passed.
        failed_debug = incoming / f'windows-driver-leg-debug-{sha}-{run_id}-1' / rootname
        (failed_debug / 'logs').mkdir(parents=True)
        (failed_debug / 'logs/fatal.txt').write_text('attempt 1 transient setup failure')
    if fault == 'newest-attempt-failed':
        # Attempt 1 debug passed, then attempt 2 debug failed (no leg.json): must NOT fall back to attempt 1.
        older_debug_dir = incoming / f'windows-driver-leg-debug-{sha}-{run_id}-1'
        shutil.copytree(debug_dir, older_debug_dir)
        old_root = older_debug_dir / rootname
        write(old_root / 'leg.json', binder['stamp'](old_root, 'debug', {**identity, 'attempt': '1'}))
        (debug / 'leg.json').unlink()
    if fault == 'stray-dir':
        (incoming / f'windows-driver-leg-debug-{"c" * 40}-{run_id}-2').mkdir(parents=True)
    if fault == 'single-flattened':
        # Simulates actions/download-artifact flattening directly into incoming/ when only one artifact matched.
        shutil.rmtree(debug_dir)
        shutil.move(str(release), str(incoming / rootname))
        shutil.rmtree(release_dir)
    if fault == 'changed-receipt':
        junit(debug / 'junit-case0.xml', 'changed')
    if fault == 'missing-leg':
        shutil.rmtree(debug_dir)
    if fault and fault != 'cross-attempt-rerun':
        reasons = {
            'missing-leg': 'Missing debug leg artifact', 'single-flattened': 'Unexpected leg artifact name',
            'sha': 'leg identity', 'run': 'leg identity',
            'attempt': 'leg identity', 'attempt-dir-mismatch': 'leg identity',
            'future-attempt': 'Out-of-range debug leg attempt',
            'newest-attempt-failed': 'leg.json',
            'stray-dir': 'Unexpected leg artifact name',
            'source': 'source or ordinary-user profile', 'duplicate': 'Duplicate native receipt',
            'missing-case': 'Missing or extra native receipts', 'missing-refusal': 'junit.xml',
            'missing-verdict': 'verdict.json', 'failed-refusal': 'source refusal verdict',
            'exe': 'Production binary digest', 'capture': 'Production binary digest', 'changed-receipt': 'file hash',
            'dc-patch': 'desktop-control capture profile', 'dc-missing': 'desktop-control capture profile',
            'dc-unverified': 'desktop-control capture profile',
            'dc-policy': 'desktop-control capture profile', 'dc-snapshot': 'desktop-control capture profile',
            'dc-wire': 'desktop-control capture profile',
        }
        with pytest.raises((ValueError, FileNotFoundError), match=reasons[fault]):
            binder['bind'](incoming, tmp_path, identity)
        assert not (tmp_path / rootname / 'candidate.json').exists()
    else:
        receipts[binder['TRANSPORT']] = hashlib.sha256((transport / 'junit.xml').read_bytes()).hexdigest()
        binder['bind'](incoming, tmp_path, identity)
        out = tmp_path / rootname
        assert json.loads((out / 'candidate.json').read_text()) == {
            'candidate_sha': sha, 'production_binary_sha256': digest, 'junit_sha256': receipts,
        }
        assert json.loads((out / 'provenance.json').read_text()) == {
            **rp, 'expected_test_count': 35, 'test_binaries': dp['test_binaries'],
        }
        assert (out / 'production/cua-driver.exe').read_bytes() == binary and not (out / 'leg.json').exists()


def test_windows_manifest_records_ordered_final_patch():
    manifest = json.loads((ROOT / "desktop/cua-driver/sources.json").read_text())
    windows = manifest["driver"]["windows"]
    assert windows["patch_order"] == [
        manifest["driver"]["patch"]["file"],
        windows["patch"]["file"],
        "patches/0007-windows-desktop-control.patch",
        "patches/0010-windows-window-capture.patch",
        "patches/0013-windows-desktop-observe-stability.patch",
    ]
    assert [entry["file"] for entry in windows["patches"]] == windows["patch_order"]
    assert windows["patches"][:2] == [
        {"file": patch["file"], "sha256": patch["sha256"]}
        for patch in [manifest["driver"]["patch"], windows["patch"]]
    ]
    for patch in windows["patches"]:
        content = (ROOT / "desktop/cua-driver" / patch["file"]).read_bytes()
        assert hashlib.sha256(content).hexdigest() == patch["sha256"]
    assert windows["patch"]["sha256"] == "4a069466f84c2e10178a9f4d4e76dde97301dfaefd81275db0811c7eabcf1896"


def test_native_evidence_upload_is_bounded():
    # Environment/profile, exact selectors and XML validation are exercised by
    # the native job. Do not pretend that finding their implementation spelling
    # in a script proves they execute. This check owns only the published
    # artifact-name/path contract in the parsed workflow configuration.
    steps = driver_job()["steps"]
    upload = next(
        step for step in steps if step.get("with", {}).get("name", "").startswith("windows-cua-driver-security-")
    )
    assert upload["with"]["if-no-files-found"] == "error"
    paths = upload["with"]["path"].splitlines()
    assert [path.rsplit("*/", 1)[-1] for path in paths] == [
        "candidate.json",
        "provenance.json",
        "junit-*.xml",
        "logs/**",
    ]


def test_capture_windows_driver_accepts_args_json_for_short_logon_cmdline(tmp_path: Path):
    capture = runpy.run_path(str(ROOT / "desktop/scripts/capture-windows-cua-driver.py"))
    args_file = tmp_path / "capture-args.json"
    args_file.write_text(
        json.dumps({
            "binary": str(tmp_path / "cua-driver.exe"),
            "output_dir": str(tmp_path / "out"),
            "source_commit": "a" * 40,
            "patch_0001_sha256": "1" * 64,
            "patch_0002_sha256": "2" * 64,
            "patch_0007_sha256": "7" * 64,
            "patch_0010_sha256": "a" * 64,
            "patch_0013_sha256": "d" * 64,
            "desktop_control_policy": str(tmp_path / "policy.yaml"),
            "desktop_control_snapshot": str(tmp_path / "tools.json"),
        }),
        encoding="utf-8",
    )
    parsed = capture["parse_args"](["--args-json", str(args_file)])
    assert parsed.binary == tmp_path / "cua-driver.exe"
    assert parsed.output_dir == tmp_path / "out"
    assert parsed.patch_0013_sha256 == "d" * 64
    assert parsed.desktop_control_policy == tmp_path / "policy.yaml"
    assert parsed.desktop_control_snapshot == tmp_path / "tools.json"
