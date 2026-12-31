"""Contract tests for Stage 2 desktop-release.yml speedup and parallel readback."""

from __future__ import annotations

from email.message import Message
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from scripts import desktop_release as release
from tests.test_desktop_release import SOURCE, TAG, assemble_assets, workflow
from tests.test_release_verification import _evaluate_release_ai_if


def _checkout_step(job: dict) -> dict:
    return next(item for item in job["steps"] if str(item.get("uses", "")).startswith("actions/checkout@"))


def _sparse_roots(step: dict) -> list[str]:
    raw = step.get("with", {}).get("sparse-checkout", "")
    return [line.strip() for line in str(raw).splitlines() if line.strip()]


def test_stage2_checkouts_stay_shallow_sparse_and_pinned():
    """Post-build Stage 2 jobs avoid full-history clones while preserving pin, tag, and env invariants."""
    jobs = workflow("desktop-release.yml")["jobs"]

    # resolve-desktop-release intentionally retains full history to resolve tags.
    resolve_checkout = _checkout_step(jobs["resolve-desktop-release"])
    assert resolve_checkout["with"]["ref"] == "${{ needs.release-backstop.outputs.source_sha }}"
    assert resolve_checkout["with"]["fetch-depth"] == 0

    expected_checkouts = {
        "sign-inner": (["scripts"], False),
        "bundle-windows": (["scripts", "desktop"], False),
        "sign-outer": (["scripts"], False),
        "finalize-inner-windows": (["scripts", "desktop"], True),
        "certum-windows-sign": (["scripts", "desktop/cua-driver"], False),
        "windows-updater-finalize": (["scripts", "desktop"], True),
        "stage-macos": (["scripts", "desktop"], False),
        "stage-desktop": (["scripts", "desktop"], False),
    }
    for job_name, (roots, needs_tags) in expected_checkouts.items():
        checkout = _checkout_step(jobs[job_name])
        with_cfg = checkout["with"]
        assert with_cfg["ref"] == "${{ needs.resolve-desktop-release.outputs.source_sha }}", job_name
        assert with_cfg["fetch-depth"] == 1, job_name
        assert with_cfg["persist-credentials"] is False, job_name
        assert _sparse_roots(checkout) == roots, job_name
        assert bool(with_cfg.get("fetch-tags", False)) is needs_tags, job_name

    # The workflow's proof runs in release-gate; reconcile against the packaged driver, not a newer pin.
    mac = jobs["stage-macos"]
    source = _checkout_step(mac)
    assert not source["with"].get("path")
    download = next(s for s in mac["steps"] if s.get("uses", "").startswith("actions/download-artifact@"))
    assert mac["steps"].index(source) < mac["steps"].index(download)
    reconcile = next(s for s in mac["steps"] if s.get("name") == "Reconcile only the verified macOS assets")
    assert not reconcile.get("working-directory")
    assert "python scripts/desktop_release.py stage --macos-only" in reconcile["run"]

    # Protected environments remain strictly unchanged.
    for signer in ("sign-inner", "sign-outer", "certum-windows-sign"):
        assert jobs[signer]["environment"] == "windows-signing"
    for finalizer in ("finalize-inner-windows", "windows-updater-finalize"):
        assert jobs[finalizer]["environment"] == "desktop-updater"
        install_step = next(s for s in jobs[finalizer]["steps"] if s.get("name") == "Install Tauri updater signer")
        assert install_step["run"] == "npm ci --ignore-scripts"
        sign_step = next(s for s in jobs[finalizer]["steps"] if s.get("name") == "Sign final Windows updater artifact")
        assert sign_step["env"]["CARGO_INCREMENTAL"] == "0"
        assert sign_step["env"]["CARGO_PROFILE_DEV_DEBUG"] == "0"

    assert "environment" not in jobs["bundle-windows"]
    assert "environment" not in jobs["stage-desktop"]
    attach_step = next(
        s for s in jobs["stage-desktop"]["steps"] if s.get("name") == "Attach verified desktop assets to the same release"
    )
    assert attach_step["env"]["CARGO_INCREMENTAL"] == "0"
    assert attach_step["env"]["CARGO_PROFILE_DEV_DEBUG"] == "0"


def _http_headers(*pairs: tuple[str, str]) -> Message:
    msg = Message()
    for key, value in pairs:
        msg.add_header(key, value)
    return msg


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_redirect_handler_enforces_https_on_raw_location_and_strips_authorization(code: int):
    """Real urllib redirect entrypoints reject relative, protocol-relative, URI-only, and non-HTTPS redirects."""
    handler = release._HttpsOnlyRedirectHandler()
    forwarded: list[urllib.request.Request] = []

    class _Parent:
        def open(self, req, timeout=None):
            forwarded.append(req)
            return _FakeResponse(b"ok")

    handler.add_parent(_Parent())
    method = getattr(handler, f"http_error_{code}")

    def _make_req() -> urllib.request.Request:
        req = urllib.request.Request(
            "https://api.github.com/repos/avibe-bot/avibe/releases/assets/123",
            headers={"Accept": "application/octet-stream"},
        )
        req.timeout = 30
        req.add_unredirected_header("Authorization", "Bearer secret-token")
        return req

    response = method(
        _make_req(),
        io.BytesIO(b""),
        code,
        "Redirect",
        _http_headers(("Location", "https://release-assets.githubusercontent.com/signed-object")),
    )
    assert response.read() == b"ok"
    assert len(forwarded) == 1
    redirected = forwarded[0]
    assert redirected.full_url == "https://release-assets.githubusercontent.com/signed-object"
    assert all(k.lower() != "authorization" for k in redirected.headers)
    assert all(k.lower() != "authorization" for k in redirected.unredirected_hdrs)

    for bad_headers in (
        _http_headers(("Location", "/relative/path")),
        _http_headers(("Location", "//evil.example/asset")),
        _http_headers(("Location", "http://release-assets.githubusercontent.com/signed-object")),
        _http_headers(("Location", "file:///etc/passwd")),
        _http_headers(("Location", "https://")),
        _http_headers(("URI", "https://release-assets.githubusercontent.com/signed-object")),
        _http_headers(
            ("Location", "https://release-assets.githubusercontent.com/one"),
            ("Location", "https://release-assets.githubusercontent.com/two"),
        ),
    ):
        with pytest.raises(ValueError, match="non-HTTPS"):
            method(_make_req(), io.BytesIO(b""), code, "Redirect", bad_headers)
    assert len(forwarded) == 1


class _FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, *, remaining_after_eof: int | None = None):
        super().__init__(data)
        self._remaining_after_eof = remaining_after_eof
        self.length = len(data) + (remaining_after_eof or 0) if remaining_after_eof is not None else None

    def read(self, size: int | None = -1) -> bytes:
        chunk = super().read(size)
        if self.length is not None:
            self.length = max(self._remaining_after_eof or 0, self.length - len(chunk))
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


class _OversizedStreamResponse:
    """Yields bounded chunks indefinitely and records how many reads the caller attempted."""

    def __init__(self, chunk: bytes):
        self._chunk = chunk
        self.reads = 0

    def read(self, size: int | None = -1) -> bytes:
        self.reads += 1
        return self._chunk if size is None or size < 0 else self._chunk[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _install_release_fakes(
    monkeypatch: pytest.MonkeyPatch,
    directory: Path,
    *,
    repo: str = "avibe-bot/avibe",
    remote_bytes: dict[str, bytes] | None = None,
    asset_overrides: dict[str, dict] | None = None,
    extra_assets: list[dict] | None = None,
    opener_fn=None,
):
    """Fake gh + urllib boundary for exercising stage()/check_remote() without network I/O."""
    remote_store = dict(remote_bytes or {})
    overrides = asset_overrides or {}
    uploads: list[list[str]] = []
    gh_downloads: list[str] = []

    class _State:
        draft = True

    monkeypatch.setitem(release._github, "get_release", lambda _r, _t: _State())

    def _assets_payload() -> list[dict]:
        assets = []
        for idx, name in enumerate(sorted(remote_store), start=100):
            entry = {
                "name": name,
                "state": "uploaded",
                "apiUrl": f"https://api.github.com/repos/{repo}/releases/assets/{idx}",
            }
            if name in overrides:
                entry.update(overrides[name])
            assets.append(entry)
        if extra_assets:
            assets.extend(extra_assets)
        return assets

    def fake_check_output(cmd, **kwargs):
        if cmd[:3] == ["gh", "release", "view"]:
            return json.dumps({"assets": _assets_payload()})
        if cmd[:2] == ["gh", "api"] and "/commits/" in cmd[2]:
            return SOURCE + "\n"
        raise AssertionError(f"Unexpected check_output: {cmd}")

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["gh", "release", "upload"]:
            files = cmd[cmd.index("--repo") + 2:]
            uploads.append(files)
            for item in files:
                p = Path(item)
                remote_store[p.name] = p.read_bytes()
            return None
        if cmd[:3] == ["gh", "release", "download"]:
            name = cmd[cmd.index("--pattern") + 1]
            dest_dir = Path(cmd[cmd.index("--dir") + 1])
            gh_downloads.append(name)
            (dest_dir / name).write_bytes(remote_store[name])
            return None
        raise AssertionError(f"Unexpected run: {cmd}")

    monkeypatch.setattr(release.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(release.subprocess, "run", fake_run)
    monkeypatch.setattr(release.time, "sleep", lambda _s: None)

    if opener_fn is not None:
        class _FakeOpener:
            def open(self, req, timeout=None):
                return opener_fn(req, timeout, remote_store, _assets_payload())

        monkeypatch.setattr(release.urllib.request, "build_opener", lambda *handlers: _FakeOpener())

    return remote_store, uploads, gh_downloads


@pytest.mark.parametrize("tag", [TAG, "v3.1.2"])
def test_mac_only_reconcile_preserves_exact_bytes_and_rejects_windows(tmp_path, monkeypatch, tag):
    directory = assemble_assets(tmp_path, tag=tag)
    complete = {path.name: path.read_bytes() for path in release.verify(directory, tag, SOURCE)}
    mac = {name: data for name, data in complete.items() if "apple-darwin" in name}
    remote, uploads, _ = _install_release_fakes(monkeypatch, directory)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def reconcile():
        release.stage(directory, tag, SOURCE, "avibe-bot/avibe", macos_only=True)

    with pytest.raises(ValueError, match="asset set"):
        reconcile()
    assert not uploads
    for name in complete.keys() - mac.keys():
        (directory / name).unlink()
    reconcile()
    reconcile()
    assert remote == mac and len(uploads) == 1
    dmg = next(name for name in mac if name.endswith(".dmg"))
    remote[dmg] = b"changed"
    with pytest.raises(ValueError, match="Immutable"):
        reconcile()
    assert len(uploads) == 1


def test_stage_verifies_once_and_reads_back_all_assets_in_parallel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """stage() runs verify() once, uploads missing assets, and verifies all remote bytes concurrently."""
    directory = assemble_assets(tmp_path)
    monkeypatch.setenv("GH_TOKEN", "test-stage-token")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    verify_calls = 0
    real_verify = release.verify

    def counting_verify(*args, **kwargs):
        nonlocal verify_calls
        verify_calls += 1
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(release, "verify", counting_verify)

    barrier = threading.Barrier(2, timeout=5)
    lock = threading.Lock()
    active = 0
    max_active = 0
    seen_auth: list[tuple[str | None, str | None]] = []
    seen_urls: list[str] = []

    def opener_fn(req, timeout, remote_store, assets_payload):
        nonlocal active, max_active
        url_to_name = {a["apiUrl"]: a["name"] for a in assets_payload}
        name = url_to_name[req.full_url]
        with lock:
            active += 1
            max_active = max(max_active, active)
            seen_urls.append(req.full_url)
            seen_auth.append((req.headers.get("Authorization"), req.unredirected_hdrs.get("Authorization")))
            should_sync = len(seen_urls) <= 2
        if should_sync:
            # Proves at least 2 readback workers are executing concurrently.
            barrier.wait()
        try:
            return _FakeResponse(remote_store[name])
        finally:
            with lock:
                active -= 1

    remote_store, uploads, gh_downloads = _install_release_fakes(monkeypatch, directory, opener_fn=opener_fn)

    release.stage(directory, TAG, SOURCE, "avibe-bot/avibe", updater_enabled=False)

    assert verify_calls == 1
    assert len(uploads) == 1
    assert len(remote_store) == 10
    assert gh_downloads == []
    assert max_active >= 2
    assert len(seen_urls) == 10
    assert all(hdr is None and unred == "Bearer test-stage-token" for hdr, unred in seen_auth)

    # Standalone check_remote() still invokes verify() itself.
    release.check_remote(directory, TAG, SOURCE, "avibe-bot/avibe", complete=True, updater_enabled=False)
    assert verify_calls == 2


@pytest.mark.parametrize(
    "fault",
    [
        "corrupt-byte",
        "truncated",
        "oversized-stream",
        "premature-eof",
        "premature-eof-exhausted",
        "starter-state",
        "duplicate-asset",
        "transient-502",
        "permanent-404",
        "spoofed-api-url",
        "pre-existing-tamper",
    ],
)
def test_stage_parallel_readback_fails_closed_on_tampering_state_and_bad_api_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
):
    """Parallel readback fails closed on corruption, size-limit, EOF, state, duplicates, HTTP errors, and bad URLs."""
    directory = assemble_assets(tmp_path)
    monkeypatch.setenv("GH_TOKEN", "test-stage-token")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    paths = sorted(directory.iterdir())
    target_name = paths[0].name

    remote_bytes: dict[str, bytes] = {}
    overrides: dict[str, dict] = {}
    extra_assets: list[dict] = []
    if fault == "starter-state":
        overrides[target_name] = {"state": "starter"}
    elif fault == "duplicate-asset":
        remote_bytes[target_name] = paths[0].read_bytes()
        extra_assets.append({
            "name": target_name,
            "state": "uploaded",
            "apiUrl": "https://api.github.com/repos/avibe-bot/avibe/releases/assets/9999",
        })
    elif fault == "spoofed-api-url":
        overrides[target_name] = {"apiUrl": "https://evil.example/repos/avibe-bot/avibe/releases/assets/100"}
    elif fault == "pre-existing-tamper":
        raw = paths[0].read_bytes()
        remote_bytes[target_name] = bytes([raw[0] ^ 1]) + raw[1:]

    attempts: dict[str, int] = {}
    oversized_streams: list[_OversizedStreamResponse] = []
    lock = threading.Lock()
    opener_called = False

    def opener_fn(req, timeout, remote_store, assets_payload):
        nonlocal opener_called
        opener_called = True
        url_to_name = {a["apiUrl"]: a["name"] for a in assets_payload}
        name = url_to_name[req.full_url]
        with lock:
            attempts[name] = attempts.get(name, 0) + 1
            count = attempts[name]
        if fault == "transient-502" and name == target_name and count == 1:
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b""))
        if fault == "permanent-404" and name == target_name:
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))
        data = remote_store[name]
        if fault == "oversized-stream" and name == target_name:
            stream = _OversizedStreamResponse(data + b"X" * 64)
            with lock:
                oversized_streams.append(stream)
            return stream
        if fault == "premature-eof" and name == target_name and count == 1:
            return _FakeResponse(data[:-1], remaining_after_eof=1)
        if fault == "premature-eof-exhausted" and name == target_name:
            return _FakeResponse(data[:-1], remaining_after_eof=1)
        if fault == "corrupt-byte" and name == target_name:
            data = bytes([data[0] ^ 1]) + data[1:]
        elif fault == "truncated" and name == target_name:
            data = data[:-1]
        return _FakeResponse(data)

    _remote_store, uploads, gh_downloads = _install_release_fakes(
        monkeypatch,
        directory,
        remote_bytes=remote_bytes,
        asset_overrides=overrides,
        extra_assets=extra_assets,
        opener_fn=opener_fn,
    )

    if fault in {"transient-502", "premature-eof"}:
        release.stage(directory, TAG, SOURCE, "avibe-bot/avibe", updater_enabled=False)
        assert attempts[target_name] == 2
        assert gh_downloads == []
    elif fault == "premature-eof-exhausted":
        with pytest.raises(http.client.IncompleteRead):
            release.stage(directory, TAG, SOURCE, "avibe-bot/avibe", updater_enabled=False)
        assert attempts[target_name] == 3
    elif fault == "oversized-stream":
        with pytest.raises(ValueError, match=f"Uploaded desktop asset differs: {target_name}"):
            release.stage(directory, TAG, SOURCE, "avibe-bot/avibe", updater_enabled=False)
        assert attempts[target_name] == 1  # Never retries size-limit violation.
        assert len(oversized_streams) == 1 and oversized_streams[0].reads == 1
    elif fault == "spoofed-api-url":
        # Never sends GH_TOKEN to an unvalidated host; falls back to gh release download.
        release.stage(directory, TAG, SOURCE, "avibe-bot/avibe", updater_enabled=False)
        assert not opener_called
        assert len(gh_downloads) == len(paths)
    elif fault == "permanent-404":
        with pytest.raises(urllib.error.HTTPError) as exc:
            release.stage(directory, TAG, SOURCE, "avibe-bot/avibe", updater_enabled=False)
        assert exc.value.code == 404
        assert attempts[target_name] == 1  # Never retries 4xx.
    elif fault == "pre-existing-tamper":
        with pytest.raises(ValueError, match=f"Immutable desktop release asset differs: {target_name}"):
            release.stage(directory, TAG, SOURCE, "avibe-bot/avibe", updater_enabled=False)
        assert uploads == []  # Refused before uploading any missing assets.
    elif fault == "starter-state":
        with pytest.raises(ValueError, match=f"Incomplete desktop release asset state: {target_name}"):
            release.stage(directory, TAG, SOURCE, "avibe-bot/avibe", updater_enabled=False)
    elif fault == "duplicate-asset":
        with pytest.raises(ValueError, match=f"Duplicate desktop release asset: {target_name}"):
            release.stage(directory, TAG, SOURCE, "avibe-bot/avibe", updater_enabled=False)
    else:
        with pytest.raises(ValueError, match=f"Uploaded desktop asset differs: {target_name}"):
            release.stage(directory, TAG, SOURCE, "avibe-bot/avibe", updater_enabled=False)


def test_desktop_release_module_remains_self_contained_for_three_script_fixtures(tmp_path: Path):
    """desktop_release.py must load without sibling helpers beyond release_package_version.py and github_release.py."""
    root = Path(__file__).resolve().parents[1]
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("desktop_release.py", "release_package_version.py", "github_release.py"):
        shutil.copyfile(root / "scripts" / name, scripts / name)
    from runpy import run_path

    loaded = run_path(str(scripts / "desktop_release.py"))
    assert callable(loaded["stage"]) and callable(loaded["check_remote"])


def _transitive_needs(jobs: dict, job_name: str) -> set[str]:
    seen: set[str] = set()
    stack = list(jobs[job_name].get("needs", [])) if isinstance(jobs[job_name].get("needs"), list) else [jobs[job_name]["needs"]]
    while stack:
        dep = stack.pop()
        if dep in seen:
            continue
        seen.add(dep)
        raw = jobs[dep].get("needs", [])
        stack.extend(raw if isinstance(raw, list) else [raw])
    return seen


def test_windows_signing_chain_has_zero_dependency_on_macos_build():
    """Windows signing and bundling jobs depend only on desktop-packages-windows, never desktop-packages-macos."""
    jobs = workflow("desktop-release.yml")["jobs"]
    assert "desktop-packages" not in jobs
    assert jobs["desktop-packages-macos"]["needs"] == ["release-backstop", "resolve-desktop-release"]
    assert jobs["desktop-packages-windows"]["needs"] == ["release-backstop", "resolve-desktop-release"]
    assert jobs["desktop-packages-macos"]["with"]["inner_signing"] is False
    assert (
        jobs["desktop-packages-windows"]["with"]["inner_signing"]
        == "${{ needs.resolve-desktop-release.outputs.inner_signing == 'true' }}"
    )

    windows_downstream = (
        "sign-inner",
        "bundle-windows",
        "sign-outer",
        "finalize-inner-windows",
        "certum-windows-sign",
        "windows-updater-finalize",
    )
    for job_name in windows_downstream:
        deps = _transitive_needs(jobs, job_name)
        assert "desktop-packages-macos" not in deps, f"{job_name} transitively depends on desktop-packages-macos"
        assert "desktop-packages-windows" in deps, f"{job_name} must depend on desktop-packages-windows"
        assert "desktop-packages-macos" not in json.dumps(jobs[job_name]), job_name

    stage_deps = set(jobs["stage-desktop"]["needs"])
    assert {"desktop-packages-macos", "desktop-packages-windows"} <= stage_deps


@pytest.mark.parametrize("inner_signing", [True, False])
@pytest.mark.parametrize(
    ("macos_result", "windows_result", "expected"),
    [
        ("success", "success", True),
        ("failure", "success", False),
        ("cancelled", "success", False),
        ("skipped", "success", False),
        ("success", "failure", False),
        ("success", "cancelled", False),
        ("success", "skipped", False),
    ],
)
def test_stage_desktop_fails_closed_if_either_platform_build_is_not_success(
    inner_signing: bool,
    macos_result: str,
    windows_result: str,
    expected: bool,
):
    """stage-desktop requires both desktop-packages-macos and desktop-packages-windows to succeed."""
    condition = workflow("desktop-release.yml")["jobs"]["stage-desktop"]["if"]
    tag = "v3.2.15" if inner_signing else "v3.2.10"
    assert (
        _evaluate_release_ai_if(
            condition,
            tag=tag,
            inner_signing=inner_signing,
            updater_enabled=True,
            desktop_macos_result=macos_result,
            desktop_windows_result=windows_result,
            finalize_result="success" if inner_signing else "skipped",
            certum_result="skipped" if inner_signing else "success",
            updater_result="skipped" if inner_signing else "success",
            ancestors_succeeded=False,
        )
        is expected
    )


@pytest.mark.parametrize(
    ("raw_targets", "expected_macos", "expected_windows"),
    [
        (
            '["aarch64-apple-darwin","x86_64-pc-windows-msvc"]',
            '["aarch64-apple-darwin"]',
            '["x86_64-pc-windows-msvc"]',
        ),
        (
            '["aarch64-apple-darwin","x86_64-apple-darwin","x86_64-pc-windows-msvc"]',
            '["aarch64-apple-darwin","x86_64-apple-darwin"]',
            '["x86_64-pc-windows-msvc"]',
        ),
    ],
)
def test_resolve_target_partition_step_splits_rc_and_stable_targets(
    tmp_path: Path,
    raw_targets: str,
    expected_macos: str,
    expected_windows: str,
):
    """Running the real resolve-desktop-release partition step splits RC and stable target sets cleanly."""
    resolver = workflow("desktop-release.yml")["jobs"]["resolve-desktop-release"]
    partition = next(step for step in resolver["steps"] if step.get("id") == "partition")
    assert partition["if"] == "steps.resolve.outputs.enabled == 'true'"
    assert partition["env"] == {"RESOLVED_TARGETS": "${{ steps.resolve.outputs.targets }}"}
    assert resolver["outputs"]["targets"] == "${{ steps.resolve.outputs.targets }}"
    assert resolver["outputs"]["macos_targets"] == "${{ steps.partition.outputs.macos_targets }}"
    assert resolver["outputs"]["windows_targets"] == "${{ steps.partition.outputs.windows_targets }}"

    output = tmp_path / "github_output"
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", partition["run"]],
        env={**os.environ, "RESOLVED_TARGETS": raw_targets, "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    parsed = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert parsed == {
        "macos_targets": expected_macos,
        "windows_targets": expected_windows,
    }


@pytest.mark.parametrize(
    "bad_targets",
    [
        '["aarch64-apple-darwin","x86_64-unknown-linux-gnu","x86_64-pc-windows-msvc"]',
        '["aarch64-apple-darwin","x86_64-apple-darwin"]',
        '["x86_64-pc-windows-msvc"]',
        '["aarch64-apple-darwin","aarch64-apple-darwin","x86_64-pc-windows-msvc"]',
        '["-apple-darwin","x86_64-pc-windows-msvc"]',
        "[]",
        "",
        "not-json",
    ],
)
def test_resolve_target_partition_step_fails_closed_on_invalid_or_incomplete_targets(
    tmp_path: Path,
    bad_targets: str,
):
    """Unknown targets, missing platform partitions, duplicates, or malformed JSON fail closed."""
    resolver = workflow("desktop-release.yml")["jobs"]["resolve-desktop-release"]
    partition = next(step for step in resolver["steps"] if step.get("id") == "partition")
    output = tmp_path / "github_output"
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", partition["run"]],
        env={**os.environ, "RESOLVED_TARGETS": bad_targets, "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert not output.exists()


def _render_concurrency_group(template: str, *, release_tag: str | None, targets: str | None, github_ref: str) -> str:
    """Evaluate the GitHub Actions expression subset used by desktop-package.yml concurrency.group."""

    class _Namespace(dict):
        def __getattr__(self, item: str):
            val = self.get(item)
            # In GitHub Actions, null coerces equal to '' and is falsy.
            return "" if val is None else val

    env = {
        "inputs": _Namespace(release_tag=release_tag, targets=targets),
        "github": _Namespace(ref=github_ref),
        "format": lambda fmt, *args: fmt.format(*args),
    }

    def _eval_expr(match: re.Match[str]) -> str:
        expr = match.group(1).strip().replace("&&", " and ").replace("||", " or ")
        value = eval(expr, {"__builtins__": {}}, env)
        return "" if value is None else str(value)

    return re.sub(r"\$\{\{(.*?)\}\}", _eval_expr, template)


def test_desktop_package_concurrency_group_separates_disjoint_targets_and_preserves_warmup():
    """Parallel macOS and Windows workflow_call runs get distinct concurrency groups; warmup keeps legacy group."""
    concurrency = workflow("desktop-package.yml")["concurrency"]
    group_template = concurrency["group"]

    rc_macos = _render_concurrency_group(
        group_template,
        release_tag="gh-v3.2.15rc11",
        targets='["aarch64-apple-darwin"]',
        github_ref="refs/heads/master",
    )
    rc_windows = _render_concurrency_group(
        group_template,
        release_tag="gh-v3.2.15rc11",
        targets='["x86_64-pc-windows-msvc"]',
        github_ref="refs/heads/master",
    )
    assert rc_macos != rc_windows
    assert "gh-v3.2.15rc11" in rc_macos and "gh-v3.2.15rc11" in rc_windows

    stable_macos = _render_concurrency_group(
        group_template,
        release_tag="v3.2.15",
        targets='["aarch64-apple-darwin","x86_64-apple-darwin"]',
        github_ref="refs/heads/master",
    )
    stable_windows = _render_concurrency_group(
        group_template,
        release_tag="v3.2.15",
        targets='["x86_64-pc-windows-msvc"]',
        github_ref="refs/heads/master",
    )
    assert stable_macos != stable_windows

    # Master push/schedule/warmup (empty or unset inputs.targets) preserves exact legacy group.
    for targets_val in ("", None):
        assert (
            _render_concurrency_group(
                group_template,
                release_tag="",
                targets=targets_val,
                github_ref="refs/heads/master",
            )
            == "desktop-package-refs/heads/master"
        )

    assert concurrency["cancel-in-progress"] == (
        "${{ (github.event_name == 'push' || github.event_name == 'schedule' || "
        "inputs.warmup == true) && github.ref == 'refs/heads/master' && !inputs.release_tag }}"
    )
