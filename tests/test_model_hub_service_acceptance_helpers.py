"""MH-SERVICE-001 accepts exactly the engine build its selected manifest names (#2780)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.e2e import test_model_hub_service_acceptance as acceptance

_ENV = "VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH"
_PLATFORM = "linux-arm64"


def _payload(version: object = "v8.0.30", sha: str = "a" * 64, source_sha: str = "c" * 40) -> dict:
    return {
        "schema_version": 1,
        "version": version,
        "source_sha": source_sha,
        "assets": [{"platform": _PLATFORM, "url": "file:///x.tar.gz", "size_bytes": 10, "sha256": sha}],
    }


def _manifest(path: Path, **fields: object) -> Path:
    path.write_text(json.dumps(_payload(**fields)), encoding="utf-8")
    return path


def _runtime(loaded: dict, installed: str | None = None, *, verified: bool = True) -> dict:
    """The runtime status as the service reports it: the manifest it loaded and its install."""

    return {
        "host_platform": _PLATFORM,
        "manifest": {"name": "cliproxyapi", "resolution": "resolved", "version": loaded["version"],
                     "source_sha": loaded["source_sha"], "assets": loaded["assets"]},
        "status": {"installed_version": installed or loaded["version"], "verified": verified},
    }


def test_a_candidate_run_selects_the_candidate_with_no_other_input(tmp_path):
    packaged = _manifest(tmp_path / "packaged.json", version="v8.0.23")
    candidate = _manifest(tmp_path / "candidate.json", version="v8.0.30")

    selected = acceptance._selected_engine_manifest({_ENV: str(candidate)}, packaged)

    assert selected["version"] == "v8.0.30"
    acceptance._assert_installed_engine(_runtime(selected), selected)


def test_without_an_override_the_packaged_manifest_is_selected(tmp_path):
    packaged = _manifest(tmp_path / "packaged.json", version="v8.0.23")

    for env in ({}, {_ENV: ""}):
        selected = acceptance._selected_engine_manifest(env, packaged)
        assert selected["version"] == "v8.0.23"
        acceptance._assert_installed_engine(_runtime(selected), selected)


@pytest.mark.parametrize(
    "packaged_fields",
    [
        pytest.param({"version": "v8.0.23", "sha": "b" * 64}, id="another-version"),
        # A rebuild with other patches keeps the upstream version but not the bytes.
        pytest.param({"version": "v8.0.30", "sha": "b" * 64}, id="same-version-other-build"),
        pytest.param({"version": "v8.0.30", "source_sha": "d" * 40}, id="same-version-other-source"),
    ],
)
def test_an_ignored_override_that_installs_the_packaged_engine_fails_the_run(tmp_path, packaged_fields):
    selected = acceptance._selected_engine_manifest(
        {_ENV: str(_manifest(tmp_path / "candidate.json"))}, _manifest(tmp_path / "packaged.json")
    )
    packaged = _payload(**packaged_fields)

    with pytest.raises(AssertionError):
        acceptance._assert_installed_engine(_runtime(packaged), selected)


def test_an_engine_not_verified_against_the_selected_build_fails_the_run(tmp_path):
    selected = acceptance._selected_engine_manifest({}, _manifest(tmp_path / "packaged.json"))

    with pytest.raises(AssertionError):
        acceptance._assert_installed_engine(_runtime(selected, verified=False), selected)
    with pytest.raises(AssertionError, match="installed engine v8.0.23"):
        acceptance._assert_installed_engine(_runtime(selected, installed="v8.0.23"), selected)


def test_a_selected_manifest_without_an_asset_for_the_host_fails_the_run(tmp_path):
    selected = acceptance._selected_engine_manifest({}, _manifest(tmp_path / "packaged.json"))
    selected["assets"] = []

    with pytest.raises(pytest.fail.Exception, match="selected engine manifest has no asset"):
        acceptance._assert_installed_engine(_runtime(_payload()), selected)


@pytest.mark.parametrize(
    "selected",
    [
        pytest.param(lambda tmp: tmp / "absent.json", id="missing"),
        pytest.param(lambda tmp: _write(tmp / "bad.json", "{not json"), id="malformed"),
        pytest.param(lambda tmp: _write(tmp / "list.json", "[]"), id="not-an-object"),
        pytest.param(lambda tmp: _manifest(tmp / "none.json", version=None), id="no-version"),
        pytest.param(lambda tmp: _manifest(tmp / "blank.json", version="  "), id="blank-version"),
        pytest.param(lambda tmp: _manifest(tmp / "number.json", version=8), id="non-string-version"),
    ],
)
@pytest.mark.parametrize("which", ["candidate", "packaged"])
def test_a_selected_manifest_without_a_usable_version_fails_the_run(tmp_path, selected, which):
    path = selected(tmp_path)
    good = _manifest(tmp_path / "good.json")
    env, packaged = ({_ENV: str(path)}, good) if which == "candidate" else ({}, path)

    with pytest.raises(pytest.fail.Exception, match="selected engine manifest"):
        acceptance._selected_engine_manifest(env, packaged)


def test_a_relative_override_reaches_the_service_and_the_acceptance_as_one_absolute_file(tmp_path, monkeypatch):
    """The service resolves a relative path from its own working directory, so the acceptance hands it an absolute one."""

    candidate = _manifest(tmp_path / "candidate.json")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(_ENV, "candidate.json")

    service = acceptance._Service(tmp_path / "home", 0)
    try:
        assert service.env[_ENV] == str(candidate.resolve())
        assert os.path.isabs(service.env[_ENV])
    finally:
        service.close()


def test_an_inherited_manifest_url_never_selects_the_engine_the_acceptance_checks(tmp_path, monkeypatch):
    """The service's only other selector, a manifest URL, would outrank the packaged fallback; it never reaches it."""

    monkeypatch.delenv(_ENV, raising=False)
    monkeypatch.setenv("VIBE_MODEL_HUB_ENGINE_MANIFEST_URL", "https://inherited.example/manifest.json")

    monkeypatch.setenv("VIBE_MODEL_HUB_ENGINE_OFFLINE", "0")
    service = acceptance._Service(tmp_path / "home", 0)
    try:
        assert not service.env.get(_ENV)
        assert "VIBE_MODEL_HUB_ENGINE_MANIFEST_URL" not in service.env
        assert service.env["VIBE_MODEL_HUB_ENGINE_OFFLINE"] == "1"
    finally:
        service.close()


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_await_device_ready_waits_for_consistent_ready_pair_and_reports_first_channel_one(monkeypatch):
    clock = [100.0]

    def monotonic():
        return clock[0]

    def sleep(dt: float):
        clock[0] += dt

    monkeypatch.setattr(acceptance.time, "monotonic", monotonic)
    monkeypatch.setattr(acceptance.time, "sleep", sleep)

    responses = iter(
        [
            OSError("connecting"),
            (503, {"ok": False}),
            (200, {"device_storage": {"state": "waiting"}}),
            (200, {"device_channel": 0}),
            (200, {"device_storage": {"state": "ready"}}),
            (200, {"device_channel": 1}),
            (200, {"device_storage": {"state": "waiting"}}),
            (200, {"device_channel": 1}),
            (200, {"device_storage": {"state": "ready"}}),
        ]
    )

    class FakeService:
        def request(self, method: str, path: str, timeout: float = 60):
            assert method == "GET" and path in {"/api/version", "/api/devices"}
            item = next(responses)
            if isinstance(item, Exception):
                raise item
            return item

    version, storage, first_offset = acceptance._await_device_ready(
        FakeService(),
        since=100.0,
        what="device ready",
        seconds=10.0,
        interval=0.5,
    )
    assert version == {"device_channel": 1}
    assert storage == {"state": "ready"}
    # Poll 0 (+0.0s OSError), Poll 1 (+0.5s http:503), Poll 2 (+1.0s ch=0/ready),
    # Poll 3 (+1.5s ch=1/waiting -> first_channel_one), Poll 4 (+2.0s ch=1/ready).
    assert first_offset == pytest.approx(1.5)


def test_await_device_ready_prints_all_samples_with_offsets_on_timeout(monkeypatch, capsys):
    clock = [50.0]

    def monotonic():
        return clock[0]

    def sleep(dt: float):
        clock[0] += dt

    monkeypatch.setattr(acceptance.time, "monotonic", monotonic)
    monkeypatch.setattr(acceptance.time, "sleep", sleep)

    calls = 0

    class FakeService:
        def request(self, method: str, path: str, timeout: float = 60):
            nonlocal calls
            calls += 1
            if path == "/api/version":
                return (200, {"device_channel": 0})
            return (200, {"device_storage": {"state": "waiting" if calls <= 2 else "ready"}})

    with pytest.raises(AssertionError) as exc_info:
        acceptance._await_device_ready(
            FakeService(),
            since=50.0,
            what="device ready after restart",
            seconds=1.2,
            interval=0.5,
        )

    out = capsys.readouterr().out
    assert "device-answer-sample +0.000s device_channel=0 device_storage='waiting'" in out
    assert "device-answer-sample +0.500s device_channel=0 device_storage='ready'" in out
    assert "device-answer-sample +1.000s device_channel=0 device_storage='ready'" in out
    message = str(exc_info.value)
    assert "+0.000s(device_channel=0, device_storage='waiting')" in message
    assert "+1.000s(device_channel=0, device_storage='ready')" in message


def test_device_answer_deadline_matches_product_budget_plus_page_read_timeouts():
    from vibe import device_cutover_handoff

    # 10.0s start-time budget + 5.0s ticket() (2.0s + 1.0s + 2.0s) + 2.0s /api/devices health_identity().
    assert acceptance._DEVICE_ANSWER_DEADLINE_SECONDS == pytest.approx(device_cutover_handoff._BUDGET + 7.0)


def test_await_device_ready_rejects_pair_completed_after_since_deadline(monkeypatch):
    clock = [100.0]
    seen_timeouts: list[tuple[str, float]] = []

    monkeypatch.setattr(acceptance.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(acceptance.time, "sleep", lambda dt: clock.__setitem__(0, clock[0] + dt))

    class SlowReadyService:
        def request(self, method: str, path: str, timeout: float = 60):
            seen_timeouts.append((path, timeout))
            if path == "/api/version":
                clock[0] += 10.0
                return (200, {"device_channel": 1})
            clock[0] += 14.0
            return (200, {"device_storage": {"state": "ready"}})

    with pytest.raises(AssertionError, match="within 17.0s of since"):
        acceptance._await_device_ready(
            SlowReadyService(),
            since=100.0,
            what="device ready after restart",
            seconds=17.0,
            interval=0.5,
        )
    assert seen_timeouts == [("/api/version", 15.0), ("/api/devices", 7.0)]


def test_await_device_ready_rejects_immediate_ready_after_pre_wait_past_deadline(monkeypatch):
    clock = [140.0]

    monkeypatch.setattr(acceptance.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(acceptance.time, "sleep", lambda dt: clock.__setitem__(0, clock[0] + dt))

    called = False

    class ReadyService:
        def request(self, method: str, path: str, timeout: float = 60):
            nonlocal called
            called = True
            return (200, {"device_channel": 1, "device_storage": {"state": "ready"}})

    with pytest.raises(AssertionError, match=r"elapsed=\+40\.000s"):
        acceptance._await_device_ready(
            ReadyService(),
            since=100.0,
            what="device ready after restart",
            seconds=17.0,
            interval=0.5,
        )
    assert not called
