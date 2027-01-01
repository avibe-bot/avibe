"""Activation-journal boundaries (hermetic files; not power-loss certification).

These tests protect an outcome existing install tests cannot see: a transaction
must not report durable completion after any write/flush/replace failure, and a
reader must distinguish absence from damaged recovery authority. Provenance may
survive channel history loss, but must never recreate that history.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
from pathlib import Path
import shutil
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from vibe.model_hub_runtime import journal
from vibe.model_hub_runtime.journal import JournalError
from vibe.model_hub_runtime.lifecycle import EngineGeneration, EngineJournal


def generation(root: Path) -> dict:
    return {
        "asset_release_tag": "model-hub-engine-v8.0.63-2",
        "runtime_version": "v8.0.63", "platform": "linux-amd64",
        "archive_sha256": "a" * 64, "binary_sha256": "b" * 64,
        "manifest_sha256": "c" * 64,
        "install_dir": str(root / "versions" / "candidate"),
        "bin_path": "cli-proxy-api", "origin": "bundled",
        "min_avibe_version": None, "envelope_sha256": None,
    }


def test_journal_round_trip_and_unavailable_is_not_empty(tmp_path):
    store = EngineJournal(tmp_path)
    assert store.load() is None
    value = store.empty()
    value["active"] = generation(tmp_path)
    value["health"] = "preflight_only"
    store.save(value)
    assert store.load() == value
    store.path.write_bytes(b"{")
    with pytest.raises(journal.JournalError, match="unreadable"):
        store.load()
    assert store.path.read_bytes() == b"{"


@pytest.mark.parametrize("raw", [b"null", b"[]", b'"document"', b'{}', b'{"schema_version":2}'])
def test_invalid_journal_never_becomes_fresh_state(tmp_path, raw):
    store = EngineJournal(tmp_path)
    store.path.write_bytes(raw)
    with pytest.raises(journal.JournalError):
        store.load()


@pytest.mark.parametrize("field,value", [
    ("install_dir", "/tmp/foreign-engine"), ("bin_path", "../foreign"),
    ("archive_sha256", "not-a-digest"), ("origin", "trusted"),
    ("envelope_sha256", "a" * 64), ("runtime_version", None),
])
def test_generation_record_cannot_escape_or_invent_origin(tmp_path, field, value):
    item = generation(tmp_path)
    item[field] = value
    with pytest.raises(journal.JournalError):
        EngineGeneration.read(item, tmp_path)


@pytest.mark.parametrize("boundary", ["file_flush", "replace", "parent_flush"])
def test_journal_publication_failure_is_not_completion(tmp_path, monkeypatch, boundary):
    path = tmp_path / "lifecycle-state.json"
    journal.write_document(path, {"revision": 1})
    original_fsync = journal.os.fsync
    original_replace = journal._replace
    replaced = False

    def replace(source, target):
        nonlocal replaced
        if boundary == "replace":
            raise OSError("injected replace failure")
        original_replace(source, target)
        replaced = True

    def fsync(descriptor):
        import stat

        directory = stat.S_ISDIR(journal.os.fstat(descriptor).st_mode)
        if (boundary == "file_flush" and not directory) or (boundary == "parent_flush" and replaced):
            raise OSError("injected flush failure")
        return original_fsync(descriptor)

    monkeypatch.setattr(journal, "_replace", replace)
    monkeypatch.setattr(journal.os, "fsync", fsync)
    if boundary == "parent_flush" and journal.os.name == "nt":
        pytest.skip("Windows publication completion is MoveFileExW WRITE_THROUGH")
    with pytest.raises(journal.JournalError, match="unavailable"):
        journal.write_document(path, {"revision": 2})
    # A failed parent flush can leave the new bytes visible. That is NOT a
    # returned success, and must not be equated with a committed transaction.
    assert json.loads(path.read_bytes())["revision"] == (2 if replaced else 1)
    assert list(tmp_path.glob(".lifecycle-state.json-*")) == []


def test_provenance_is_exact_bytes_not_channel_history(tmp_path):
    store = EngineJournal(tmp_path)
    raw = b'{ "signed": "envelope bytes, not a local replay floor" }\n'
    digest = store.retain_bytes(raw, kind="envelope")
    assert digest == hashlib.sha256(raw).hexdigest()
    assert store.provenance(digest, kind="envelope") == raw
    assert not (tmp_path / "channel").exists()
    (tmp_path / "provenance" / f"{digest}.envelope.json").write_bytes(raw + b" ")
    with pytest.raises(journal.JournalError, match="invalid"):
        store.provenance(digest, kind="envelope")


def fixture_manifest(
    root: Path, *, version: str = "v8.0.63", build: int = 2, archive_format: str | None = None,
) -> bytes:
    import io
    import tarfile
    import zipfile

    from vibe.model_hub_runtime.installer import EngineRuntimeManager

    root.mkdir()
    platform = EngineRuntimeManager(runtime_dir=root / "unused").host_platform()
    windows = platform.startswith("windows")
    bin_path = "cli-proxy-api.exe" if windows else "cli-proxy-api"
    # These are signed/digested byte fixtures, not native health-test engines.
    # Neither staging nor RecordingSupervisor may execute a version probe.
    binary = f"#!/bin/sh\necho 'CLIProxyAPI Version: {version.removeprefix('v')}'\n".encode()
    archive_format = archive_format or ("zip" if windows else "tar.gz")
    archive = root / ("engine.zip" if archive_format == "zip" else "engine.tar.gz")
    if archive_format == "zip":
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr(bin_path, binary)
    else:
        with tarfile.open(archive, "w:gz") as tar:
            info = tarfile.TarInfo(bin_path)
            info.size = len(binary)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(binary))
    return json.dumps({
        "schema_version": 1, "name": "cliproxyapi", "version": version,
        "release_tag": version, "asset_release_tag": f"model-hub-engine-{version}-{build}",
        "source_sha": "a" * 40, "license": "MIT", "assets": [{
            "platform": platform,
            "url": archive.as_uri(), "format": archive_format, "size_bytes": archive.stat().st_size,
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "binary_sha256": hashlib.sha256(binary).hexdigest(), "bin_path": bin_path,
        }],
    }).encode()


def test_no_controller_stages_without_selecting_or_writing_legacy_hint(tmp_path, monkeypatch):
    from vibe.model_hub_runtime.installer import EngineRuntimeManager

    raw = fixture_manifest(tmp_path / "bundle")
    manager = EngineRuntimeManager(runtime_dir=tmp_path / "runtime")
    monkeypatch.setattr(manager, "bundled_manifest_bytes", lambda: raw)
    result = manager.ensure()
    assert result["ok"], result
    assert result["state"] == "staged"
    assert result["reason"] == "waiting_for_controller"
    assert not (manager.runtime_dir / "current.json").exists()
    value = EngineJournal(manager.runtime_dir).load()
    assert value["active"] is None
    assert value["pending"] is None
    assert len(value["staged"]) == 1
    binary = Path(result["path"])
    assert binary.is_file()
    assert manager.resolve_binary() == binary
    assert manager.ensure()["changed"] is False
    assert not (manager.runtime_dir / "current.json").exists()


def _older_avibe_with_its_engine(root, monkeypatch, *, envelope=None):
    """What a running older Avibe has: its engine is active. The manager is that of the new package."""
    from vibe.model_hub_runtime.installer import EngineRuntimeManager

    manager = EngineRuntimeManager(runtime_dir=root / "runtime")
    old, new = fixture_manifest(root / "old", version="v8.0.30"), fixture_manifest(root / "new", version="v8.0.40")
    first, second = (new, old) if envelope else (old, new)
    result = manager.stage_manifest(first, envelope=envelope, minimum="3.2.6" if envelope else None)
    journal = EngineJournal(manager.runtime_dir)
    journal.save({**journal.load(), "active": result["generation"], "staged": []})
    monkeypatch.setattr(manager, "bundled_manifest_bytes", lambda: second)
    return manager, second, journal


def test_the_new_engine_is_on_the_disk_before_the_older_avibe_stops(tmp_path, monkeypatch):
    manager, raw, journal = _older_avibe_with_its_engine(tmp_path, monkeypatch)
    before, installs = journal.load(), sorted(manager.runtime_dir.glob("versions/*/*/*"))
    lock = manager._acquire_mutation_lock()  # the older Avibe is at work
    assert lock is not None
    try:
        assert manager.fetch_packaged_archive() == "ready"
    finally:
        manager._release_mutation_lock(lock)
    assert journal.load() == before and sorted(manager.runtime_dir.glob("versions/*/*/*")) == installs
    assert not list(manager.runtime_dir.glob("downloads/*.tmp"))
    # The first start of the new version, without a net.
    shutil.rmtree(tmp_path / "new")
    assert manager.offline_copy().stage_manifest(raw)["ok"]
    assert manager.fetch_packaged_archive() == "installed"


def test_an_engine_that_arrives_damaged_is_not_kept(tmp_path, monkeypatch):
    manager, _raw, journal = _older_avibe_with_its_engine(tmp_path, monkeypatch)
    before = journal.load()
    archive = next((tmp_path / "new").glob("engine.*"))
    archive.write_bytes(bytes(archive.stat().st_size))
    kept = sorted(manager.runtime_dir.glob("downloads/*"))
    assert manager.fetch_packaged_archive() == "model_hub_engine_archive_checksum_mismatch"
    assert sorted(manager.runtime_dir.glob("downloads/*")) == kept and journal.load() == before


def test_a_newer_engine_from_the_list_needs_no_packaged_one(tmp_path, monkeypatch):
    manager, _raw, _journal = _older_avibe_with_its_engine(tmp_path, monkeypatch, envelope=b"test-only provenance")
    kept = sorted(manager.runtime_dir.glob("downloads/*"))
    assert manager.fetch_packaged_archive() == "newer_engine_runs"
    assert sorted(manager.runtime_dir.glob("downloads/*")) == kept


def test_the_fetch_before_a_restart_is_a_process_with_an_end(tmp_path, monkeypatch):
    from vibe.model_hub_runtime import installer

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VIBE_MODEL_HUB_ENGINE_OFFLINE", "1")
    (tmp_path / "vibe").mkdir()  # The restart job runs in the person's own folder, where anything may lie.
    monkeypatch.chdir(tmp_path)
    with (tmp_path / "restart.log").open("a+") as log:
        assert installer.fetch_packaged_engine(60, log) == "done"
        log.seek(0)
        assert "engine archive: model_hub_engine_archive_unavailable_offline" in log.read()
        partial = installer.EngineRuntimeManager().runtime_dir / "downloads" / installer._EngineFetcher.PARTIAL
        partial.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(b"half")
        assert installer.fetch_packaged_engine(0.01, log) == "timed out"
    assert not partial.exists()


def test_required_manifest_ignores_staged_candidate_and_foreign_legacy_hint(tmp_path, monkeypatch):
    from vibe.model_hub_runtime.installer import EngineRuntimeManager

    bundled = fixture_manifest(tmp_path / "bundle", version="v8.0.30")
    candidate = fixture_manifest(tmp_path / "candidate")
    manager = EngineRuntimeManager(runtime_dir=tmp_path / "runtime")
    monkeypatch.setattr(manager, "bundled_manifest_bytes", lambda: bundled)
    baseline = manager.ensure()
    result = manager.stage_manifest(candidate, envelope=b"test-only provenance", minimum="3.2.6")
    assert result["ok"], result
    # Staging never leaks into ordinary status/repair/manifest resolution.
    assert manager.contract_manifest()["version"] == "v8.0.30"
    assert manager.status()["path"] == baseline["path"]
    store = EngineJournal(manager.runtime_dir)
    value = store.load()
    value.update(active=result["generation"], authorized_package=manager.package_identity(), health="preflight_only")
    store.save(value)
    # This deliberately writes a bundled hint that disagrees with committed C.
    (manager.runtime_dir / "current.json").write_text(json.dumps({"install_dir": baseline["install_dir"]}))
    assert manager.contract_manifest()["version"] == "v8.0.63"
    assert manager.status()["path"] == result["path"]
    repair = manager.ensure()
    assert repair["ok"] and repair["path"] == result["path"]
    assert json.loads((manager.runtime_dir / "current.json").read_text())["install_dir"] == baseline["install_dir"]
    clean = manager.clean(keep_previous=0)
    assert clean["ok"], clean
    assert Path(baseline["path"]).is_file() and Path(result["path"]).is_file()
    # Neither cleanup nor another ensure can heal a damaged lifecycle record by
    # falling back to the legacy pointer or silently selecting the packaged pin.
    store.path.write_bytes(b"damaged")
    assert not manager.ensure()["ok"]
    assert not manager.clean(keep_previous=0)["ok"]
    assert Path(baseline["path"]).is_file() and Path(result["path"]).is_file()


class RecordingSupervisor:
    """A process boundary fixture; journal/installer/channel remain real."""
    def __init__(self):
        self.lifecycle = None
        self.running = None
        self.events = []
        self.fail_tag = None

    def is_running(self):
        return self.running is not None

    def running_generation(self):
        return self.running

    def live_connection(self):
        return "test connection" if self.running is not None else None

    def with_engine_excluded(self, operation):
        assert self.running is None
        return operation(None)

    def recover_processes(self, witness):
        self.events.append(("recover", witness))
        self.running = None

    def stop_for_activation(self):
        if self.running is not None:
            state = self.lifecycle.journal.load()
            assert state["pending"] is not None or state["blocked"] is not None or not self.lifecycle.recovered
        self.events.append(("stop", self.running))
        self.running = None
        self.lifecycle.running_release = None

    def disable(self):
        self.events.append(("disable", self.running))


    def ensure_running(self):
        if not self.lifecycle.starting:
            return self.lifecycle.ensure_running()
        from core.process_isolation import fingerprint_process_marker, new_process_identity_marker
        from vibe.model_hub_runtime.supervisor import EngineUnavailableError

        target, _managed = self.lifecycle.startable()
        assert self.running is None
        self.lifecycle.before_launch(fingerprint_process_marker(new_process_identity_marker()))
        self.events.append(("start", target.asset_release_tag))
        if target.asset_release_tag == self.fail_tag:
            raise EngineUnavailableError("models.engine.health_failed")
        self.running = target.document()
        return "test connection"


def owner_fixture(tmp_path, monkeypatch, *, bundled_version="v8.0.30"):
    from vibe.model_hub_runtime.installer import EngineRuntimeManager
    from vibe.model_hub_runtime.lifecycle import EngineLifecycle

    bundled = fixture_manifest(tmp_path / "bundle", version=bundled_version)
    manager = EngineRuntimeManager(runtime_dir=tmp_path / "runtime", offline=True)
    monkeypatch.setattr(manager, "bundled_manifest_bytes", lambda: bundled)
    asset = json.loads(bundled)["assets"][0]
    archive_name = "engine.zip" if asset["platform"].startswith("windows") else "engine.tar.gz"
    cached = manager.runtime_dir / "downloads" / f"{asset['sha256']}-{archive_name}"
    cached.parent.mkdir(parents=True)
    cached.write_bytes((tmp_path / "bundle" / archive_name).read_bytes())
    staged = manager.ensure()
    assert staged["ok"], staged
    supervisor = RecordingSupervisor()
    owner = EngineLifecycle(manager, supervisor)
    monkeypatch.setattr(owner, "preflight", lambda target: supervisor.events.append(("preflight", target.asset_release_tag)))
    owner.recover()
    return owner, supervisor, staged


OLD_ENGINE, NEW_ENGINE = "model-hub-engine-v8.0.30-2", "model-hub-engine-v8.0.40-2"


def _avibe(tmp_path, monkeypatch, version):
    """An Avibe of its own process over the same home; its package names the engine of ``version``."""
    from vibe import __version__
    from vibe.model_hub_runtime.installer import EngineRuntimeManager
    from vibe.model_hub_runtime.lifecycle import EngineLifecycle

    raw = tmp_path / f"{version}.json"
    if not raw.exists():
        raw.write_bytes(fixture_manifest(tmp_path / version, version=version))
    manager = EngineRuntimeManager(runtime_dir=tmp_path / "runtime")
    monkeypatch.setattr(manager, "bundled_manifest_bytes", raw.read_bytes)
    monkeypatch.setattr(manager, "package_identity", lambda: hashlib.sha256(__version__.encode() + raw.read_bytes()).hexdigest())
    supervisor = RecordingSupervisor()
    owner = EngineLifecycle(manager, supervisor)
    monkeypatch.setattr(owner, "preflight", lambda target: supervisor.events.append(("preflight", target.asset_release_tag)))
    return owner, supervisor


def _updated_without_a_net(tmp_path, monkeypatch):
    """The older Avibe ran with its engine. The newer one starts, and its engine cannot be fetched."""
    old, supervisor = _avibe(tmp_path, monkeypatch, "v8.0.30")
    old.manager.ensure()
    old.recover()
    old.ensure_running()
    supervisor.running = None
    new, supervisor = _avibe(tmp_path, monkeypatch, "v8.0.40")
    away = tmp_path / "v8.0.40" / "away"
    away.mkdir()
    for archive in (tmp_path / "v8.0.40").glob("engine.*"):
        archive.rename(away / archive.name)
    return new, supervisor, away


def _the_net_is_back(away):
    for archive in away.iterdir():
        archive.rename(away.parent / archive.name)


def test_the_engine_of_the_avibe_before_serves_until_the_new_one_is_here(tmp_path, monkeypatch):
    owner, supervisor, away = _updated_without_a_net(tmp_path, monkeypatch)
    owner.recover()
    assert owner.ensure_running() and supervisor.running["asset_release_tag"] == OLD_ENGINE
    assert owner.older_engine_serves
    owner.restart_running()  # A changed setting restarts it as itself.
    assert supervisor.running["asset_release_tag"] == OLD_ENGINE and owner.package_transition_required()
    with pytest.raises(JournalError):
        owner.stage_package_baseline()
    assert supervisor.running["asset_release_tag"] == OLD_ENGINE

    _the_net_is_back(away)
    owner.activate(owner.stage_package_baseline(), reason="package")
    assert supervisor.running["asset_release_tag"] == NEW_ENGINE
    assert owner.predecessor is None and not owner.package_transition_required() and not owner.older_engine_serves
    supervisor.running = None
    owner.recover()
    assert owner.predecessor is None
    owner.ensure_running()
    assert supervisor.running["asset_release_tag"] == NEW_ENGINE


def test_the_way_back_after_a_withdrawal_is_an_older_engine_too(tmp_path, monkeypatch):
    """It is not the engine of the Avibe before, and lacks the same things."""
    from tests.engine_channel_support import release_entry, signed, tombstone

    owner, supervisor, _baseline = owner_fixture(tmp_path, monkeypatch)
    owner.ensure_running()
    back, signer, manifest, _envelope = signed_candidate(owner, tmp_path)
    withdrawn = signed(signer, sequence=2, releases=[release_entry(manifest)], revoked=[tombstone(OLD_ENGINE, back.asset_release_tag)])
    owner.channel._fetch = lambda: withdrawn
    assert owner.channel.refresh().state == "accepted"
    packaged = fixture_manifest(tmp_path / "packaged", version="v8.0.70")
    monkeypatch.setattr(owner.manager, "bundled_manifest_bytes", lambda: packaged)
    assert not owner.is_older("model-hub-engine-v8.0.70-2") and not owner.is_older("model-hub-engine-v8.0.71-1")
    owner.activate(back, reason="withdrawal")
    assert supervisor.running["asset_release_tag"] == back.asset_release_tag
    assert owner.predecessor is None and owner.older_engine_serves


def test_a_second_start_without_a_net_and_the_way_back_find_the_same_engine(tmp_path, monkeypatch):
    owner, supervisor, _away = _updated_without_a_net(tmp_path, monkeypatch)
    for _start in range(2):
        owner.recover()
        owner.ensure_running()
        assert supervisor.running["asset_release_tag"] == OLD_ENGINE
        supervisor.running = None
    back, supervisor = _avibe(tmp_path, monkeypatch, "v8.0.30")
    back.recover()
    assert back.predecessor is None
    back.ensure_running()
    assert supervisor.running["asset_release_tag"] == OLD_ENGINE


@pytest.mark.parametrize("why", ["the new one only has to be installed", "it is damaged", "it is withdrawn"])
def test_the_engine_of_the_avibe_before_does_not_serve_when(tmp_path, monkeypatch, why):
    from core.model_hub_engine_channel import ResolutionAction

    owner, supervisor, away = _updated_without_a_net(tmp_path, monkeypatch)
    if why == "the new one only has to be installed":
        _the_net_is_back(away)
        assert owner.manager.fetch_packaged_archive() == "ready"
    elif why == "it is damaged":
        active = owner.journal.load()["active"]
        (Path(active["install_dir"]) / active["bin_path"]).write_bytes(b"damaged")
    else:
        withdrawn = SimpleNamespace(action=ResolutionAction.WITHDRAW, target=None)
        monkeypatch.setattr(owner.channel, "resolve", lambda **_kwargs: withdrawn)
    owner.recover()
    assert owner.predecessor is None and owner.journal.load()["blocked"] == "engine_no_authorized_recovery_target"
    with pytest.raises(JournalError):
        owner.ensure_running()
    assert supervisor.running is None


def _adapter(tmp_path, monkeypatch, supervisor):
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineStateStore

    adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=EngineStateStore(tmp_path / "state"))
    monkeypatch.setattr(adapter, "status", AsyncMock())
    monkeypatch.setattr(adapter, "_routine_adoption", lambda: True)
    monkeypatch.setattr(adapter.lifecycle.channel, "refresh", lambda: None)
    return adapter


def test_nobody_waits_for_the_new_engine_and_it_takes_over_in_a_quiet_moment(tmp_path, monkeypatch):
    import asyncio

    owner, supervisor, away = _updated_without_a_net(tmp_path, monkeypatch)
    supervisor.installer = owner.manager
    adapter = _adapter(tmp_path, monkeypatch, supervisor)
    fetching, arrives = threading.Event(), threading.Event()
    fetch = supervisor.installer.fetch_packaged_archive

    def over_a_slow_line():
        fetching.set()
        assert arrives.wait(10)
        return fetch()

    async def exercise():
        await asyncio.wait_for(adapter.ensure_installed(), 5)
        assert adapter.predecessor_serves
        owner.ensure_running()
        speaking, _ = adapter._engine_admission.acquire()
        monkeypatch.setattr(supervisor.installer, "fetch_packaged_archive", over_a_slow_line)
        await asyncio.wait_for(adapter._reconcile_engine(explicit=False), 5)
        takes_over = asyncio.create_task(adapter._succeed_predecessor())
        assert await asyncio.to_thread(fetching.wait, 5)
        # Switching the Model Hub off needs this lock, with the lock of every conversation in hand.
        await asyncio.wait_for(adapter._engine_update_lock.acquire(), 5)
        adapter._engine_update_lock.release()
        _the_net_is_back(away)
        arrives.set()
        for _ in range(500):
            if owner._preflight_passed:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        await asyncio.wait_for(adapter._engine_update_lock.acquire(), 5)
        adapter._engine_update_lock.release()
        assert supervisor.running["asset_release_tag"] == OLD_ENGINE
        other, _ = adapter._engine_admission.acquire()  # Another conversation is served meanwhile, not refused.
        for lease in (other, speaking):
            adapter._engine_admission.release(lease)
        await asyncio.wait_for(takes_over, 5)
        assert supervisor.running["asset_release_tag"] == NEW_ENGINE and not adapter.predecessor_serves
        assert adapter._engine_admission.reason is None

    asyncio.run(exercise())


def test_a_new_engine_that_does_not_start_leaves_the_one_before_running(tmp_path, monkeypatch):
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    owner, supervisor, away = _updated_without_a_net(tmp_path, monkeypatch)
    owner.recover()
    owner.ensure_running()
    _the_net_is_back(away)
    supervisor.fail_tag = NEW_ENGINE
    with pytest.raises(EngineUnavailableError):
        owner.activate(owner.stage_package_baseline(), reason="package")
    assert supervisor.running["asset_release_tag"] == OLD_ENGINE
    owner.restart_running()
    assert supervisor.running["asset_release_tag"] == OLD_ENGINE
    supervisor.running = None
    owner.recover()  # So does the next start of this Avibe, with the one that failed on the disk.
    owner.ensure_running()
    assert supervisor.running["asset_release_tag"] == OLD_ENGINE
    assert owner.predecessor is not None and not owner.packaged_engine_is_due()


@pytest.mark.parametrize("why", ["did not start", "was cut twice", "fails again", "is withdrawn"])
@pytest.mark.parametrize("road", ["repair", "check now"])
def test_a_person_can_bring_the_packaged_engine_after_it_was_refused(tmp_path, monkeypatch, why, road):
    import asyncio

    from core.model_hub_engine_channel import Resolution, ResolutionAction
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    owner, supervisor, away = _updated_without_a_net(tmp_path, monkeypatch)
    supervisor.installer = owner.manager
    owner.recover()
    owner.ensure_running()
    _the_net_is_back(away)
    generation = owner.stage_package_baseline()
    if why == "was cut twice":
        value = owner.journal.load()
        value["quarantine"][NEW_ENGINE], value["interrupted"][NEW_ENGINE] = "activation_interrupted", 2
        owner._save(value)
    else:
        supervisor.fail_tag = NEW_ENGINE
        with pytest.raises(EngineUnavailableError):
            owner.activate(generation, reason="package")
    supervisor.running = None
    owner.recover()
    owner.ensure_running()
    assert supervisor.running["asset_release_tag"] == OLD_ENGINE and owner.predecessor is not None

    supervisor.fail_tag = NEW_ENGINE if why == "fails again" else None
    if why == "is withdrawn":
        monkeypatch.setattr(owner.channel, "resolve", lambda *, current, **_kwargs: Resolution(
            ResolutionAction.BLOCKED if current == NEW_ENGINE else ResolutionAction.KEEP, "engine_withdrawn",
        ))
    adapter = _adapter(tmp_path, monkeypatch, supervisor)
    act = adapter.ensure_installed(force=True) if road == "repair" else adapter._reconcile_engine(explicit=True)
    refused = why in {"fails again", "is withdrawn"}

    async def pressed():
        with pytest.raises((EngineUnavailableError, JournalError)) if refused else contextlib.nullcontext():
            await asyncio.wait_for(act, 20)

    asyncio.run(pressed())
    assert supervisor.running["asset_release_tag"] == (OLD_ENGINE if refused else NEW_ENGINE)
    assert owner.journal.load()["blocked"] is None and adapter._engine_admission.reason is None


@pytest.mark.parametrize("cut", ["the process ends", "avault does not answer"])
def test_a_takeover_that_is_cut_short_stays_due(tmp_path, monkeypatch, cut):
    from vibe.model_hub_runtime.supervisor import EngineCredentialHelperUnavailableError

    owner, supervisor, away = _updated_without_a_net(tmp_path, monkeypatch)
    owner.recover()
    owner.ensure_running()
    _the_net_is_back(away)
    generation = owner.stage_package_baseline()
    failure = KeyboardInterrupt if cut == "the process ends" else EngineCredentialHelperUnavailableError
    with monkeypatch.context() as patch:
        patch.setattr(supervisor, "ensure_running", MagicMock(side_effect=failure()))
        with pytest.raises(failure):
            owner.activate(generation, reason="package")
    assert owner.package_transition_required()
    supervisor.running = None
    owner.recover()
    owner.ensure_running()
    assert supervisor.running["asset_release_tag"] == NEW_ENGINE and not owner.package_transition_required()


def test_the_packaged_engine_is_no_update_to_offer_or_adopt_while_it_is_on_its_way(tmp_path, monkeypatch):
    from core.model_hub_engine_channel import Resolution, ResolutionAction

    owner, _supervisor, _away = _updated_without_a_net(tmp_path, monkeypatch)
    owner.recover()
    listed = SimpleNamespace(asset_release_tag=NEW_ENGINE, runtime_version="v8.0.40")
    monkeypatch.setattr(
        owner.channel, "resolve", lambda **_kwargs: Resolution(ResolutionAction.ADOPT, "newer", target=listed, offered=listed),
    )
    decision = owner.check()
    assert (decision.action, decision.target, decision.offered) == (ResolutionAction.KEEP, None, None)


@pytest.mark.parametrize("packaged", ["is not here", "is on the disk", "is installed"])
def test_a_withdrawn_packaged_engine_is_not_waited_for(tmp_path, monkeypatch, packaged):
    from core.model_hub_engine_channel import Resolution, ResolutionAction

    owner, supervisor, away = _updated_without_a_net(tmp_path, monkeypatch)
    fix = SimpleNamespace(asset_release_tag="model-hub-engine-v8.0.41-1", runtime_version="v8.0.41", min_avibe_version="3.2.14")

    def resolve(*, current, **_kwargs):
        if current == NEW_ENGINE:
            return Resolution(ResolutionAction.BLOCKED, "engine_withdrawn_without_fallback")
        return Resolution(ResolutionAction.ADOPT, "newer_release", fix)

    if packaged != "is not here":
        _the_net_is_back(away)
        assert owner.manager.fetch_packaged_archive() == "ready"
    if packaged == "is installed":
        assert owner.manager.stage_manifest(owner.manager.bundled_manifest_bytes())["ok"]
    monkeypatch.setattr(owner.channel, "resolve", resolve)
    owner.recover()
    owner.ensure_running()
    assert supervisor.running["asset_release_tag"] == OLD_ENGINE and not owner.packaged_engine_is_due()
    assert owner.check().target is fix


@pytest.mark.parametrize("inspection_failure", ["provenance_unavailable", "binary_changed"])
def test_recovered_start_reports_the_verified_launch_not_a_later_disk_inspection(
    tmp_path, monkeypatch, inspection_failure,
):
    """A recovered start/status must describe its verified process, not re-inspect
    mutable publication paths. Existing owner tests substitute the supervisor,
    and runtime status tests do not overlap launch with failed disk inspection.
    """
    import asyncio
    from types import SimpleNamespace

    from core.handlers.model_hub.adapter import EngineHealth
    from core.process_isolation import fingerprint_process_marker, new_process_identity_marker
    from vibe.model_hub_runtime import supervisor as supervisor_module
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineStateStore

    old_owner, _recorder, baseline = owner_fixture(tmp_path, monkeypatch)
    manager = old_owner.manager
    generation = baseline["generation"]
    provenance = manager.runtime_dir / "provenance" / f"{generation['manifest_sha256']}.manifest.json"
    witness = fingerprint_process_marker(new_process_identity_marker())
    value = old_owner.journal.load()
    value["launch"] = {"fingerprint": witness, "generation": generation}
    old_owner.journal.save(value)
    reaped = []
    exited = False
    launched = False
    read_bytes = Path.read_bytes

    def inspect(path):
        if launched and inspection_failure == "provenance_unavailable" and path == provenance:
            # Hold the read failure from just after verified launch until the
            # end of the test. No sleep or probabilistic Windows overlap.
            raise PermissionError("injected publication overlap")
        return read_bytes(path)

    def spawn(*args, **kwargs):
        nonlocal launched
        launched = True
        if inspection_failure == "binary_changed":
            Path(baseline["path"]).write_bytes(b"changed after launch verification")
        return SimpleNamespace(poll=lambda: 0 if exited else None)

    def reap(*args, worker_fingerprint, **kwargs):
        reaped.append(worker_fingerprint)
        return "reaped"

    monkeypatch.setattr(Path, "read_bytes", inspect)
    monkeypatch.setattr(supervisor_module, "reap_marked_processes", reap)
    supervisor = supervisor_module.EngineSupervisor(
        installer=manager, state_store=EngineStateStore(tmp_path / "state"),
        process_factory=spawn, port_allocator=lambda: 15220,
    )
    monkeypatch.setattr(supervisor, "_record_engine_locked", lambda *args: True)
    monkeypatch.setattr(supervisor, "_check_health_locked", lambda client: True)
    monkeypatch.setattr(supervisor, "_oauth_grants_listed_locked", lambda connection: True)
    adapter = CLIProxyEngineAdapter(supervisor=supervisor)
    expected_manifest = manager.contract_manifest()

    async def exercise():
        nonlocal exited
        await adapter.recover_lifecycle()
        assert witness in reaped
        assert adapter.lifecycle.recovered
        try:
            started = await adapter.start()
            assert started.health is EngineHealth.OK
            assert started.verified is True
            assert started.installed_version == generation["runtime_version"]
            assert started.manifest == expected_manifest
            assert started.engine_lifecycle["running"] == generation
            assert started.committed_release == started.running_release == generation["asset_release_tag"]
            assert await adapter.status() == started
            # The launch result is not fabricated by a fake installer: independent
            # disk inspection really fails, and is still used after process exit.
            assert manager.status()["installed"] is False
            with monkeypatch.context() as provisional:
                provisional.setattr(adapter.lifecycle, "_ready", False)
                blocked = await adapter.status()
                assert blocked.health is EngineHealth.DOWN
                assert blocked.verified is False and blocked.listen_port is None
            exited = True
            stopped = await adapter.status()
            assert stopped.verified is False and stopped.installed_version is None
            assert stopped.listen_port is None
            # A launch snapshot never authorizes another process from damaged
            # bytes or unavailable provenance.
            with pytest.raises(supervisor_module.EngineUnavailableError):
                await adapter.start()
        finally:
            exited = True
            supervisor.stop()

    asyncio.run(exercise())


def test_repeated_repairs_automatically_reclaim_retired_installations(tmp_path, monkeypatch):
    owner, _supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    clean = owner.manager.clean
    observed = []

    def settled_clean(**kwargs):
        value = owner.journal.load()
        result = clean(**kwargs)
        observed.append((value, result))
        return result

    monkeypatch.setattr(owner.manager, "clean", settled_clean)
    generations = [baseline["generation"]]
    for _ in range(5):
        result = owner.stage_required(force=True)
        assert result["ok"], result
        assert observed, "byte-only staging must restore automatic post-install retention"
        value, cleaned = observed[-1]
        assert cleaned["ok"], cleaned  # the installer fence was released
        assert result["generation"] in value["staged"]
        for role in (value["active"], value["previous"], *value["staged"]):
            if role is not None:
                assert Path(role["install_dir"]).exists()
        target = EngineGeneration.read(result["generation"], owner.manager.runtime_dir)
        owner.activate(target, reason="required")
        generations.append(target.document())
    # The next ordinary required-file stage cleans roles retired by the last
    # activation, without a user cleanup command or any execution change.
    assert owner.stage_required()["ok"]
    value = owner.journal.load()
    protected = {g["install_dir"] for g in (value["active"], value["previous"], baseline["generation"])}
    assert {g["install_dir"] for g in generations if Path(g["install_dir"]).exists()} == protected
    assert owner.status()["legacy"]["install_dir"] == baseline["generation"]["install_dir"]


@pytest.mark.parametrize("phase", ["preflight", "activation", "rollback"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "cause"])
def test_local_spawn_errors_never_quarantine_a_healthy_generation(tmp_path, monkeypatch, phase, wrapped):
    import errno

    from core.os_errors import local_os_errno
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    owner.ensure_running()
    candidate, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)

    def environmental_failure():
        if wrapped:
            try:
                raise OSError(errno.EAGAIN, "fixture process resource shortage")
            except OSError as cause:
                raise EngineUnavailableError("models.engine.start_failed") from cause
        raise EngineUnavailableError("models.engine.start_failed", os_errno=errno.EAGAIN)

    if phase == "preflight" and wrapped:
        # Exercise the actual supervisor spawn wrapper, not just a fabricated
        # exception: it keeps EAGAIN in __cause__ with os_errno unset.
        from vibe.model_hub_runtime import lifecycle

        monkeypatch.setattr(owner, "preflight", type(owner).preflight.__get__(owner))

        def exhausted_spawn(command, **_kwargs):
            assert command[0] == str(Path(candidate.install_dir) / candidate.bin_path)
            raise OSError(errno.EAGAIN, "fixture process resource shortage")

        monkeypatch.setattr(lifecycle.subprocess, "Popen", exhausted_spawn)
    elif phase == "preflight":
        monkeypatch.setattr(owner, "preflight", lambda _target: environmental_failure())
    else:
        start = supervisor.ensure_running
        supervisor.fail_tag = candidate.asset_release_tag if phase == "rollback" else None

        def start_or_fail():
            target = getattr(owner._start_context, "generation", None)
            failed_tag = candidate.asset_release_tag if phase == "activation" else baseline["generation"]["asset_release_tag"]
            if target is not None and target.asset_release_tag == failed_tag:
                environmental_failure()
            return start()

        monkeypatch.setattr(supervisor, "ensure_running", start_or_fail)
    with pytest.raises(EngineUnavailableError) as failure:
        owner.activate(candidate)
    if phase != "rollback":
        assert local_os_errno(failure.value) == errno.EAGAIN
        if wrapped:
            assert failure.value.os_errno is None
    value = owner.journal.load()
    assert baseline["generation"]["asset_release_tag"] not in value["quarantine"]
    if phase == "rollback":
        assert value["quarantine"] == {candidate.asset_release_tag: "EngineUnavailableError"}
    else:
        assert value["quarantine"] == {}
    if phase == "preflight":
        assert owner.recovered and supervisor.is_running()
        assert candidate not in owner._preflight_passed
    elif phase == "activation":
        assert not owner.recovered and value["pending"] is not None
        owner.recover()
        assert owner.journal.load()["active"] == baseline["generation"]
    else:
        assert value["blocked"] == "engine_rollback_failed"
        assert not supervisor.is_running()


def test_concurrent_first_start_waits_for_the_owner_transaction(tmp_path, monkeypatch):
    owner, supervisor, _staged = owner_fixture(tmp_path, monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    calls = 0
    calls_lock = threading.Lock()
    original = supervisor.ensure_running

    def blocked_start():
        nonlocal calls
        with calls_lock:
            calls += 1
            first = calls == 1
        if first:
            entered.set()
            assert release.wait(5)
        return original()

    monkeypatch.setattr(supervisor, "ensure_running", blocked_start)
    results = []
    errors = []

    def call():
        try:
            results.append(owner.ensure_running())
        except BaseException as exc:  # pragma: no cover - assertion below reports it
            errors.append(exc)

    first = threading.Thread(target=call)
    second = threading.Thread(target=call)
    first.start()
    assert entered.wait(5)
    second.start()
    time.sleep(0.05)
    assert second.is_alive()
    release.set()
    first.join(5)
    second.join(5)
    assert not errors
    assert len(results) == 2
    assert supervisor.running == owner.journal.load()["active"]


def test_recovery_and_fenced_first_start_publish_health_before_return(tmp_path, monkeypatch):
    owner, supervisor, staged = owner_fixture(tmp_path, monkeypatch)
    assert owner.journal.load()["health"] == "preflight_only"
    assert not supervisor.is_running()
    assert supervisor.ensure_running() == "test connection"
    value = owner.journal.load()
    assert value["active"] == staged["generation"]
    assert value["pending"] is None and value["health"] == "confirmed"
    assert value["launch"]["generation"] == value["active"]
    assert owner.status()["running"] == value["active"]


@pytest.mark.parametrize("failure", ["intent", "launch", "commit"])
def test_activation_journal_failure_never_returns_applied_or_keeps_provisional_process(tmp_path, monkeypatch, failure):
    from vibe.model_hub_runtime import lifecycle

    owner, supervisor, _staged = owner_fixture(tmp_path, monkeypatch)
    actual = lifecycle.write_document

    def interrupted(path, value):
        fail = (
            (failure == "intent" and value["pending"] is not None and value["launch"] is None)
            or (failure == "launch" and value["launch"] is not None and value["pending"] is not None)
            or (failure == "commit" and value["health"] == "confirmed" and value["pending"] is None)
        )
        if fail:
            raise journal.JournalError("injected completion failure")
        actual(path, value)

    monkeypatch.setattr(lifecycle, "write_document", interrupted)
    with pytest.raises(journal.JournalError):
        owner.ensure_running()
    assert owner.recovered is False
    assert supervisor.running is None
    if failure == "intent":
        assert not any(kind == "start" for kind, _ in supervisor.events)
    assert owner.status()["state"] != "applied"


def signed_candidate(owner, tmp_path, *, build=2, version="v8.0.63"):
    from tests.engine_channel_support import LocalVerifier, Signer, manifest_bytes, release_entry, signed
    from vibe.model_hub_runtime.engine_channel import EngineChannel

    directory = tmp_path / f"candidate-{build}"
    # The owned signed-channel contract uses tar.gz on ALL six platforms,
    # including Windows. Do not put locally packaged zip bytes under that name.
    local = json.loads(fixture_manifest(directory, build=build, version=version, archive_format="tar.gz"))["assets"][0]
    raw = json.loads(manifest_bytes(build=build, version=version))
    host = owner.manager.host_platform()
    asset = next(item for item in raw["assets"] if item["platform"] == host)
    asset.update({key: local[key] for key in ("size_bytes", "sha256", "binary_sha256", "bin_path")})
    manifest = json.dumps(raw).encode()
    name = asset["url"].rsplit("/", 1)[1]
    cached = owner.manager.runtime_dir / "downloads" / f"{asset['sha256']}-{name}"
    cached.write_bytes((directory / "engine.tar.gz").read_bytes())
    signer = Signer()
    envelope = signed(signer, releases=[release_entry(manifest)])
    owner.manager.offline = False
    owner.channel = EngineChannel(
        owner.manager, roots=signer.roots(), verifier=LocalVerifier(), fetch=lambda: envelope,
        avibe_version="3.2.6",
    )
    decision = owner.check(listed=owner.read_list())
    assert decision.action.value == "adopt"
    generation = owner.stage_decision(decision)
    return generation, signer, manifest, envelope


@pytest.mark.parametrize("host", ["windows-amd64", "windows-arm64", "linux-amd64"])
def test_signed_candidate_archive_matches_channel_contract_on_every_host(tmp_path, monkeypatch, host):
    from core import managed_runtime

    runtime_host = {"windows-amd64": "win32-x64", "windows-arm64": "win32-arm64", "linux-amd64": "linux-x64"}[host]
    monkeypatch.setattr(managed_runtime, "runtime_platform_tag", lambda: runtime_host)
    monkeypatch.setattr("vibe.model_hub_runtime.installer.windows_native_arm64", lambda: False)
    owner, _supervisor, _baseline = owner_fixture(tmp_path, monkeypatch)
    candidate, _signer, manifest, _envelope = signed_candidate(owner, tmp_path)
    asset = next(item for item in json.loads(manifest)["assets"] if item["platform"] == host)
    assert asset["url"].endswith(".tar.gz")
    assert owner.manager._verified_manifest_binary(
        Path(candidate.install_dir), *owner._manifest(candidate),
    ) is not None


@pytest.mark.parametrize("phase", ["preflight", "start", "interrupted"])
@pytest.mark.parametrize("origin", ["bundled", "channel"])
def test_failed_same_release_repair_preserves_the_old_healthy_install(tmp_path, monkeypatch, phase, origin):
    from vibe.model_hub_runtime.lifecycle import EngineGeneration
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    owner, supervisor, _baseline = owner_fixture(tmp_path, monkeypatch)
    if origin == "channel":
        active, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)
        owner.activate(active)
    owner.ensure_running()
    old = owner.journal.load()["active"]
    result = owner.stage_required(force=True)
    assert result["ok"], result
    replacement = EngineGeneration.read(result["generation"], owner.manager.runtime_dir)
    assert replacement.asset_release_tag == old["asset_release_tag"]
    assert replacement.install_dir != old["install_dir"]
    if phase == "preflight":
        def fail_preflight(_generation):
            raise EngineUnavailableError("models.engine.health_failed")
        monkeypatch.setattr(owner, "preflight", fail_preflight)
        with pytest.raises(EngineUnavailableError):
            owner.activate(replacement, reason="required")
    elif phase == "start":
        original = supervisor.ensure_running

        def fail_replacement():
            target, _managed = owner.startable()
            if target == replacement:
                raise EngineUnavailableError("models.engine.health_failed")
            return original()

        monkeypatch.setattr(supervisor, "ensure_running", fail_replacement)
        with pytest.raises(EngineUnavailableError):
            owner.activate(replacement, reason="required")
    else:
        import uuid

        value = owner.journal.load()
        value["pending"] = {
            "id": uuid.uuid4().hex, "old": old, "candidate": replacement.document(),
            "run_intent": True, "reason": "required",
        }
        value["interrupted"][f"install:{replacement.install_dir}"] = 1
        owner._save(value)
        owner.recover()
    value = owner.journal.load()
    assert value["active"] == old and value["pending"] is None and value["blocked"] is None
    assert supervisor.running == old
    assert old["asset_release_tag"] not in value["quarantine"]
    assert f"install:{replacement.install_dir}" in value["quarantine"]
    owner.authorize(EngineGeneration.read(old, owner.manager.runtime_dir), value=value)
    with pytest.raises(journal.JournalError, match="quarantined"):
        owner.authorize(replacement, value=value)
    assert all(g["install_dir"] != replacement.install_dir for g in value["staged"])
    # Ordinary demand and required-file repair still name the settled old owner.
    assert owner.ensure_running() == "test connection"
    assert owner.stage_required()["ok"]
    owner.retry_required()
    with pytest.raises(journal.JournalError, match="quarantined"):
        owner.authorize(replacement, value=owner.journal.load())


def test_signed_channel_commit_is_separate_from_running_and_bundled_legacy(tmp_path, monkeypatch):
    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    owner.ensure_running()
    candidate, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)
    before = owner.manager.contract_manifest()
    assert before["asset_release_tag"] == baseline["generation"]["asset_release_tag"]
    assert owner.running_release == baseline["generation"]["asset_release_tag"]
    result = owner.activate(candidate)
    assert result["committed"] == candidate.document()
    assert result["running"] == candidate.document()
    assert owner.running_release == candidate.asset_release_tag
    value = owner.journal.load()
    assert value["previous"] == baseline["generation"]
    assert value["health"] == "confirmed" and value["pending"] is None
    pointer = json.loads((owner.manager.runtime_dir / "current.json").read_bytes())
    assert pointer["install_dir"] == baseline["install_dir"]
    assert owner.manager.status()["path"] == str(Path(candidate.install_dir) / candidate.bin_path)
    repaired = owner.stage_required()
    assert repaired["generation"] == candidate.document()
    assert supervisor.running == candidate.document()


def test_failed_real_config_candidate_is_quarantined_before_healthy_rollback(tmp_path, monkeypatch):
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    owner.ensure_running()
    candidate, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)
    supervisor.fail_tag = candidate.asset_release_tag
    with pytest.raises(EngineUnavailableError):
        owner.activate(candidate)
    value = owner.journal.load()
    assert value["active"] == baseline["generation"] and value["pending"] is None
    assert candidate.asset_release_tag in value["quarantine"]
    assert value["launch"]["generation"] == baseline["generation"]
    assert owner.running_release == baseline["generation"]["asset_release_tag"]
    assert owner.status()["state"] == "rolled_back"
    assert owner.check().target is None


def test_explicit_disable_clears_pending_withdrawal_run_intent(tmp_path, monkeypatch):
    owner, supervisor, _baseline = owner_fixture(tmp_path, monkeypatch)
    owner.ensure_running()
    owner.pause_withdrawn()
    assert owner.journal.load()["pending"]["run_intent"] is True

    owner.disable()

    assert owner.journal.load()["pending"]["run_intent"] is False
    assert supervisor.running is None


def test_lifecycle_provenance_does_not_reconstruct_lost_withdrawals_or_floor(tmp_path, monkeypatch):
    from tests.engine_channel_support import manifest_bytes, release_entry, signed, tombstone

    owner, supervisor, _baseline = owner_fixture(tmp_path, monkeypatch)
    candidate, signer, manifest, older = signed_candidate(owner, tmp_path)
    owner.activate(candidate)
    owner.ensure_running()
    # Signed 11 withdraws C and names a fully manifested compatible fallback.
    fallback = manifest_bytes(version="v8.0.30", build=1)
    withdrawn = signed(signer, sequence=11, releases=[release_entry(manifest), release_entry(fallback)], revoked=[
        tombstone(candidate.asset_release_tag, "model-hub-engine-v8.0.30-1"),
    ])
    owner.channel._fetch = lambda: withdrawn
    assert owner.channel.refresh().state == "accepted"
    with pytest.raises(journal.JournalError, match="withdrawn"):
        owner.authorize(candidate, value=owner.journal.load())
    owner.pause_withdrawn()
    assert supervisor.running is None
    assert owner.journal.load()["pending"]["run_intent"] is True
    owner.channel.store.state_path.unlink()
    owner.channel._fetch = lambda: older
    assert owner.channel.refresh().state == "accepted"
    assert owner.channel.store.load().sequence == 1
    # Retained exact provenance has no authority to restore 11 or its tombstone.
    owner.authorize(candidate, value=owner.journal.load())
    owner.recover()
    assert owner.journal.load()["active"] == candidate.document()
    assert owner.channel.store.load().sequence == 1
    assert not owner.channel.store.load().revoked
    assert supervisor.running == candidate.document()
    assert not owner.journal.load()["quarantine"]


def test_config_restart_cannot_adopt_available_candidate_and_preserves_previous(tmp_path, monkeypatch):
    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    owner.ensure_running()
    candidate, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)
    owner.restart_running()
    assert supervisor.running == baseline["generation"]
    assert owner.journal.load()["active"] == baseline["generation"]
    assert owner.journal.load()["previous"] is None
    owner.activate(candidate)
    previous = owner.journal.load()["previous"]
    owner.restart_running()
    assert supervisor.running == candidate.document()
    assert owner.journal.load()["previous"] == previous
    supervisor.stop_for_activation = lambda: setattr(supervisor, "running", None)
    supervisor.stop_for_activation()
    owner.restart_running()
    assert supervisor.running is None


def test_corrupt_committed_channel_recovery_and_required_repair_never_repin_to_bundle(tmp_path, monkeypatch):
    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    candidate, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)
    owner.activate(candidate)
    binary = Path(candidate.install_dir) / candidate.bin_path
    binary.write_bytes(b"corrupt")
    owner.recover()
    assert owner.journal.load()["active"] == candidate.document()
    assert owner.journal.load()["blocked"] == "engine_no_authorized_recovery_target"
    assert supervisor.running is None
    repair = owner.stage_required()
    assert repair["ok"], repair
    assert repair["generation"]["asset_release_tag"] == candidate.asset_release_tag
    assert repair["generation"]["origin"] == "channel"
    assert owner.journal.load()["active"] == candidate.document()
    assert Path(baseline["path"]).is_file()


@pytest.mark.parametrize("run_intent", [False, True])
def test_interrupted_activation_recovery_restores_explicit_run_intent_only(tmp_path, monkeypatch, run_intent):
    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    candidate, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)
    value = owner.journal.load()
    value["pending"] = {
        "id": "a" * 32, "old": baseline["generation"], "candidate": candidate.document(),
        "run_intent": run_intent, "reason": "update",
    }
    owner.journal.save(value)
    supervisor.running = candidate.document()  # process boundary fixture, not real crash certification
    owner.recover()
    value = owner.journal.load()
    assert value["active"] == baseline["generation"] and value["pending"] is None
    assert value["interrupted"][candidate.asset_release_tag] == 1
    assert supervisor.running == (baseline["generation"] if run_intent else None)
    assert value["health"] == ("confirmed" if run_intent else "preflight_only")


def _cut_off(owner, old, candidate, reason="package"):
    """The machine went while this engine was being started after an update. Then Avibe starts again."""
    value = owner.journal.load()
    value["pending"] = {"id": "b" * 32, "old": old, "candidate": candidate, "run_intent": True, "reason": reason}
    owner.journal.save(value)
    owner.supervisor.running = None
    owner.recover()
    return owner.journal.load()


def test_two_hard_ends_with_good_work_between_them_do_not_lock_the_only_engine(tmp_path, monkeypatch):
    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    only = baseline["generation"]
    for _ in range(3):
        value = _cut_off(owner, only, only)
        assert value["active"] == only and value["blocked"] is None and not value["quarantine"]
        assert supervisor.running == only and not value["interrupted"]


def test_a_count_from_an_older_avibe_does_not_lock_an_engine_that_has_worked_since(tmp_path, monkeypatch):
    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    only = baseline["generation"]
    value = owner.journal.load()
    value["health"], value["interrupted"] = "confirmed", {only["asset_release_tag"]: 1}
    owner.journal.save(value)
    value = _cut_off(owner, only, only)
    assert value["blocked"] is None and not value["quarantine"] and value["active"] == only
    assert supervisor.running == only


@pytest.mark.parametrize("worked_between", [True, False])
def test_an_engine_that_is_cut_off_twice_in_a_row_is_left_alone(tmp_path, monkeypatch, worked_between):
    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    candidate, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)
    before, new = baseline["generation"], candidate.document()
    assert _cut_off(owner, before, new, "update")["interrupted"] == {candidate.asset_release_tag: 1}
    if worked_between:
        owner.activate(candidate)
        assert not owner.journal.load()["interrupted"]
    value = _cut_off(owner, before, new, "update")
    assert (candidate.asset_release_tag in value["quarantine"]) is not worked_between
    assert supervisor.running == before and value["blocked"] is None


def _locked(tmp_path, monkeypatch, settled):
    """Cut off twice in a row, with no healthy start between. ``settled``: an engine had been chosen before."""
    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    supervisor.installer = owner.manager
    only = baseline["generation"]
    value = owner.journal.load()
    value.update(active=only if settled else None, health=None, interrupted={only["asset_release_tag"]: 1})
    owner.journal.save(value)
    assert _cut_off(owner, only if settled else None, only)["quarantine"]
    return owner, supervisor, _adapter(tmp_path, monkeypatch, supervisor), only


@pytest.mark.parametrize("settled", [True, False])
@pytest.mark.parametrize("pressed", ["Retry under Models", "Retry under Dependencies"])
def test_only_a_persons_press_leads_out_of_a_locked_engine(tmp_path, monkeypatch, settled, pressed):
    """The page said "Ready", its Retry did nothing, and every chat through the Hub stayed without an answer."""
    import asyncio

    owner, supervisor, adapter, only = _locked(tmp_path, monkeypatch, settled)

    def still_locked():
        return owner.status()["state"] == "blocked" and owner.journal.load()["quarantine"] and supervisor.running is None

    async def under_dependencies(update):
        await adapter.request_engine_operation(update=update)
        await asyncio.wait_for(adapter._engine_operation_task, 20)

    async def main():
        for by_itself in (lambda: adapter._reconcile_engine(explicit=False), adapter.ensure_installed, adapter.start):
            with pytest.raises((JournalError, EngineUnavailableError)):
                await asyncio.wait_for(by_itself(), 20)
            assert still_locked()
        supervisor.reload_config_if_running = lambda _previous: None
        await asyncio.wait_for(adapter.sync_sources(()), 20)  # He adds a provider meanwhile, or changes one.
        assert still_locked()
        await under_dependencies(update=False)  # A check only looks. That is why the page offers "Retry" there.
        assert still_locked() and await adapter.engine_locked()
        await (adapter.retry_locked_engine() if pressed == "Retry under Models" else under_dependencies(update=True))
        await asyncio.wait_for(adapter.ensure_installed(), 20)  # As every start and every request does.
        await asyncio.wait_for(adapter.start(), 20)
        assert not await adapter.engine_locked()

    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    asyncio.run(main())
    value = owner.journal.load()
    assert supervisor.running == value["active"] == only and value["blocked"] is None
    assert not value["quarantine"] and not value["interrupted"] and owner.status()["state"] != "blocked"


class _Gone(BaseException):
    """Avibe itself is gone. Nobody lives to write anything down."""


@pytest.mark.parametrize("settled", [True, False])
@pytest.mark.parametrize("harm", ["takes Avibe down", "takes Avibe down in its test", "does not come up", "fails its test"])
def test_an_engine_that_was_given_up_is_tried_again_ever_more_rarely(tmp_path, monkeypatch, settled, harm):
    """One that only fails is tried every hour without an end. One that stops everybody's work gets three more, then one a day."""
    from types import SimpleNamespace

    from core.process_isolation import fingerprint_process_marker, new_process_identity_marker
    from vibe.model_hub_runtime import lifecycle
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    clock = [1_800_000_000.0]
    monkeypatch.setattr(lifecycle, "time", SimpleNamespace(time=lambda: clock[0]))
    first, supervisor, _adapter_, only = _locked(tmp_path, monkeypatch, settled)
    down, tested = "down" in harm, "test" in harm

    def comes_up(generation=None):
        if tested and down:  # What the real test writes down before it starts one.
            first.journal.save({**first.journal.load(), "preflight": {
                "root": str(first.manager.runtime_dir.resolve() / "engine-preflight-1"), "generation": generation.document(),
                "fingerprint": fingerprint_process_marker(new_process_identity_marker()),
            }})
        raise _Gone() if down else EngineUnavailableError("models.engine.health_failed")

    def avibe(after_a_try=False):
        owner = lifecycle.EngineLifecycle(first.manager, supervisor)
        adapter = _adapter(tmp_path, monkeypatch, supervisor)
        assert adapter.engine_start_was_cut_off() is after_a_try
        supervisor.lifecycle = owner
        monkeypatch.setattr(owner, "_recover_preflight", lambda value: value.update(preflight=None))
        monkeypatch.setattr(owner, "preflight", comes_up if tested else lambda _generation: None)
        owner.recover()
        return owner

    if not tested:
        start = supervisor.ensure_running

        def ensure_running():
            if not supervisor.lifecycle.starting:
                return start()
            return comes_up()

        monkeypatch.setattr(supervisor, "ensure_running", ensure_running)
    owner, waits = avibe(), []
    if not down:  # It was given up for a start that was cut off. Here it only ever failed by itself.
        value = owner.journal.load()
        value["quarantine"] = {only["asset_release_tag"]: "EngineUnavailableError"}
        value["interrupted"] = {}
        owner.journal.save(value)
        owner = avibe()
    for _ in range(7):
        due = owner.next_try()
        assert due.cut_off is down and due.when_quiet is (down and len(waits) >= 3)
        waits.append(round(due.at - clock[0]))
        owner = avibe()  # He restarts Avibe meanwhile. It brings nothing nearer.
        assert owner.next_try() == due
        clock[0] = due.at
        owner.retry_required()
        try:
            generation = lifecycle.EngineGeneration.read(only, owner.manager.runtime_dir)
            owner.activate(generation)
            owner.ensure_running()
        except _Gone:
            owner = avibe(after_a_try=True)
        except EngineUnavailableError:
            pass
        assert owner.journal.load()["blocked"] in lifecycle.LOCKED
        assert supervisor.running is None
    assert waits == ([300, 1200, 3600] + [86400] * 4 if down else [300, 600, 1200, 2400] + [3600] * 3)


@pytest.mark.parametrize("asked", ["first start", "restart"])
def test_an_engine_that_takes_avibe_down_while_it_recovers_is_given_up_too(tmp_path, monkeypatch, asked):
    """It had been asked to run, so each new Avibe started it again at once, was taken down with it, and nothing counted that."""
    from vibe.model_hub_runtime import lifecycle

    first, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    start, downs = supervisor.ensure_running, []
    if asked == "restart":
        first.ensure_running()  # It has worked until now.

    def ensure_running():
        if not supervisor.lifecycle.starting:
            return start()
        downs.append(1)
        raise _Gone()

    monkeypatch.setattr(supervisor, "ensure_running", ensure_running)
    with pytest.raises(_Gone):
        first.ensure_running() if asked == "first start" else first.restart_running()
    for _ in range(6):  # Somebody, or something, brings Avibe back each time.
        owner = lifecycle.EngineLifecycle(first.manager, supervisor)
        monkeypatch.setattr(owner, "preflight", lambda _generation: None)
        try:
            owner.recover()
        except _Gone:
            continue
        break
    assert len(downs) == (2 if asked == "first start" else 3) and owner.journal.load()["blocked"] in lifecycle.LOCKED
    assert owner.next_try().cut_off and supervisor.running is None


def test_an_engine_that_had_worked_and_fails_twice_in_a_row_is_given_up(tmp_path, monkeypatch):
    """Seen on an installed service: started 101 times in 150 seconds, and every message failed."""
    from vibe.model_hub_runtime import lifecycle
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    for worked_between in (True, False):
        owner.ensure_running()
        assert owner.journal.load()["health"] == "confirmed"
        supervisor.running, supervisor.fail_tag = None, baseline["generation"]["asset_release_tag"]
        with pytest.raises(EngineUnavailableError):
            owner.ensure_running()
        assert owner.next_try() is None
        if worked_between:
            supervisor.fail_tag = None
    with pytest.raises(EngineUnavailableError):
        owner.ensure_running()
    assert owner.journal.load()["blocked"] in lifecycle.LOCKED and not owner.next_try().cut_off


def test_a_clock_that_is_set_back_does_not_keep_the_next_try_one_step_away_for_ever(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from vibe.model_hub_runtime import lifecycle

    clock = [1_800_000_000.0]
    monkeypatch.setattr(lifecycle, "time", SimpleNamespace(time=lambda: clock[0]))
    owner, *_ = _locked(tmp_path, monkeypatch, True)
    assert owner.next_try().at == clock[0] + 300
    clock[0] -= 365 * 86400
    due = owner.next_try().at
    assert due == clock[0] + 300
    clock[0] += 200
    assert owner.next_try().at == due  # It comes nearer.


@pytest.mark.parametrize("record", ["not locked", "unreadable"])
def test_a_retry_waits_for_nothing_where_no_engine_was_given_up(tmp_path, monkeypatch, record):
    """It stands under every failed message, also in chats that never use the Hub, and the page waits ten seconds for it."""
    import asyncio

    owner, _supervisor, adapter, _only = _locked(tmp_path, monkeypatch, True)
    if record == "unreadable":
        owner.journal.path.write_text("{")
    else:
        owner.journal.save({**owner.journal.load(), "blocked": None})
    monkeypatch.setattr(adapter, "recover_lifecycle", lambda: asyncio.sleep(60))  # Avibe has just started.
    asyncio.run(asyncio.wait_for(adapter.retry_locked_engine(), 5))


@pytest.mark.parametrize("settled", [True, False])
@pytest.mark.parametrize("why", ["fails again", "is withdrawn"])
def test_a_retry_does_not_bring_an_engine_that_still_fails_or_was_taken_back(tmp_path, monkeypatch, settled, why):
    import asyncio

    from core.model_hub_engine_channel import Resolution, ResolutionAction
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    owner, supervisor, adapter, only = _locked(tmp_path, monkeypatch, settled)
    if why == "is withdrawn":
        monkeypatch.setattr(owner.channel, "resolve", lambda **_kwargs: Resolution(ResolutionAction.BLOCKED, "engine_withdrawn"))
    else:
        supervisor.fail_tag = only["asset_release_tag"]

    async def pressed():
        with pytest.raises((JournalError, EngineUnavailableError)):
            await asyncio.wait_for(adapter.retry_locked_engine(), 20)
            await asyncio.wait_for(adapter.ensure_installed(), 20)
            await asyncio.wait_for(adapter.start(), 20)

    asyncio.run(pressed())
    assert supervisor.running is None and not adapter.lifecycle.supervisor.is_running()
    supervisor.fail_tag = None
    owner.recover()  # Avibe starts anew. It does not try by itself what has failed or was taken back.
    assert supervisor.running is None and owner.status()["state"] == "blocked"


@pytest.mark.parametrize("boundary", ["intent", "launch", "commit"])
@pytest.mark.parametrize("visible", [False, True])
def test_every_transaction_write_failure_fences_later_actions_and_applied_status(tmp_path, monkeypatch, boundary, visible):
    from vibe.model_hub_runtime import lifecycle

    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    owner.ensure_running()
    candidate, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)
    actual = lifecycle.write_document

    def write(path, value):
        pending_c = value["pending"] and value["pending"]["candidate"] == candidate.document()
        launch_c = value["launch"] and value["launch"]["generation"] == candidate.document()
        fail = (
            (boundary == "intent" and pending_c and not launch_c)
            or (boundary == "launch" and pending_c and launch_c)
            or (boundary == "commit" and value["active"] == candidate.document() and value["pending"] is None)
        )
        if fail:
            if visible:
                actual(path, value)
            raise journal.JournalError("injected completion failure")
        actual(path, value)

    monkeypatch.setattr(lifecycle, "write_document", write)
    with pytest.raises(journal.JournalError):
        owner.activate(candidate)
    assert owner.recovered is False and owner._ready is False
    assert owner.status()["state"] != "applied" and owner.status().get("last_result") is None
    assert supervisor.running == (baseline["generation"] if boundary == "intent" else None)
    assert candidate.asset_release_tag not in owner.journal.load()["quarantine"]
    monkeypatch.setattr(lifecycle, "write_document", actual)
    owner.recover()
    committed_c = boundary == "commit" and visible
    assert owner.journal.load()["active"] == (candidate.document() if committed_c else baseline["generation"])
    # A durable new commit is retained, but a stopped generation still waits for
    # fenced first-start confirmation; an interrupted intent restores old run intent.
    if committed_c:
        assert supervisor.running is None
    elif boundary != "intent" or visible:
        assert supervisor.running == baseline["generation"]


def test_preflight_only_commit_confirmation_failure_rolls_back_before_admission(tmp_path, monkeypatch):
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    candidate, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)
    owner.activate(candidate)
    assert supervisor.running is None and owner.journal.load()["health"] == "preflight_only"
    supervisor.fail_tag = candidate.asset_release_tag
    with pytest.raises(EngineUnavailableError):
        owner.ensure_running()
    assert owner.journal.load()["active"] == baseline["generation"]
    assert supervisor.running == baseline["generation"]
    assert owner.running_release == baseline["generation"]["asset_release_tag"]
    assert owner.status()["state"] == "rolled_back"


def test_failed_candidate_cannot_restart_a_now_withdrawn_old_recovery_target(tmp_path, monkeypatch):
    from tests.engine_channel_support import manifest_bytes, release_entry, signed, tombstone
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    owner.ensure_running()
    candidate, signer, manifest, _envelope = signed_candidate(owner, tmp_path)
    old_tag = baseline["generation"]["asset_release_tag"]
    withdrawn = signed(signer, sequence=2, releases=[
        release_entry(manifest), release_entry(manifest_bytes(version="v8.0.30", build=2)),
    ], revoked=[tombstone(old_tag, candidate.asset_release_tag)])
    owner.channel._fetch = lambda: withdrawn
    assert owner.channel.refresh().state == "accepted"
    supervisor.fail_tag = candidate.asset_release_tag
    start_count = sum(kind == "start" for kind, _tag in supervisor.events)
    with pytest.raises(EngineUnavailableError):
        owner.activate(candidate, reason="withdrawal")
    starts = [tag for kind, tag in supervisor.events if kind == "start"][start_count:]
    assert starts == [candidate.asset_release_tag]
    assert supervisor.running is None and owner.running_release is None
    assert owner.journal.load()["blocked"] == "engine_rollback_failed"
    assert owner.status()["state"] == "blocked"


def test_failed_legacy_projection_is_independent_of_a_committed_channel_activation(tmp_path, monkeypatch):
    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    candidate, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)
    write = owner.manager._write_current_pointer

    def fail(*_args, **_kwargs):
        raise PermissionError("injected compatibility projection failure")

    monkeypatch.setattr(owner.manager, "_write_current_pointer", fail)
    result = owner.activate(candidate)
    assert result["state"] == "applied" and result["committed"] == candidate.document()
    assert result["legacy"] == baseline["generation"]
    assert result["legacy_hint"]["state"] == "eligible"
    assert result["legacy_error"] == "legacy_hint_write_failed" and result["legacy_projection"] == "pending"
    assert supervisor.running is None  # never start B merely to supply a hint
    monkeypatch.setattr(owner.manager, "_write_current_pointer", write)
    owner.project_legacy(owner.journal.load())
    assert owner.status()["legacy_projection"] == "settled"
    assert owner.journal.load()["active"] == candidate.document()


def test_package_stale_hint_removal_failure_retention_and_actual_new_bundle(tmp_path, monkeypatch):
    from tests.engine_channel_support import manifest_bytes, release_entry, signed, tombstone

    owner, _supervisor, old_bundle = owner_fixture(tmp_path, monkeypatch)
    candidate, signer, manifest, _envelope = signed_candidate(owner, tmp_path)
    owner.activate(candidate)
    hint = owner.manager.runtime_dir / "current.json"
    old_hint = hint.read_bytes()
    newer_bundle = fixture_manifest(tmp_path / "new-bundle", version="v8.0.31")
    monkeypatch.setattr(owner.manager, "bundled_manifest_bytes", lambda: newer_bundle)
    unlink = Path.unlink

    def fail_hint_removal(path, *args, **kwargs):
        if path == hint:
            raise PermissionError("injected stale-hint removal failure")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_hint_removal)
    owner.project_legacy(owner.journal.load())
    status = owner.status()
    assert status["legacy"] is None and status["legacy_hint"]["state"] == "stale"
    assert status["legacy_hint"]["manifest_sha256"] == old_bundle["generation"]["manifest_sha256"]
    assert status["legacy_projection"] == "pending" and status["legacy_error"] == "legacy_hint_write_failed"
    assert hint.read_bytes() == old_hint
    assert owner.manager.required_generation() == candidate
    assert owner.manager.contract_manifest()["asset_release_tag"] == candidate.asset_release_tag
    monkeypatch.setattr(Path, "unlink", unlink)
    owner.project_legacy(owner.journal.load())
    assert owner.status()["legacy_hint"]["state"] == "absent"
    assert not hint.exists()
    # Projection did not install B_new. Materialize it explicitly now and only
    # then qualify it as the actual package's existing compatibility hint.
    staged_bundle = owner.manager.stage_manifest(newer_bundle)
    assert staged_bundle["ok"], staged_bundle
    owner.project_legacy(owner.journal.load())
    assert owner.status()["legacy"] == staged_bundle["generation"]
    assert owner.status()["legacy_hint"]["asset_release_tag"] == "model-hub-engine-v8.0.31-2"
    assert owner.journal.load()["active"] == candidate.document()
    recalled = signed(signer, sequence=11, releases=[
        release_entry(manifest), release_entry(manifest_bytes(version="v8.0.31", build=2)),
    ], revoked=[tombstone("model-hub-engine-v8.0.31-2", candidate.asset_release_tag)])
    owner.channel._fetch = lambda: recalled
    assert owner.channel.refresh().state == "accepted"
    owner.project_legacy(owner.journal.load())
    assert owner.status()["legacy_hint"]["state"] == "absent"
    assert owner.journal.load()["active"] == candidate.document()
    assert owner.manager.clean(keep_previous=0)["ok"]
    assert Path(staged_bundle["path"]).is_file() and (Path(candidate.install_dir) / candidate.bin_path).is_file()


def test_explicit_required_retry_cannot_clear_current_withdrawal_authority(tmp_path, monkeypatch):
    from core.model_hub_engine_channel import Resolution, ResolutionAction

    owner, _supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    tag = baseline["generation"]["asset_release_tag"]
    value = owner.journal.load()
    value["quarantine"][tag] = "startup_failed"
    owner._save(value)
    monkeypatch.setattr(owner.channel, "resolve", lambda **_kwargs: Resolution(
        action=ResolutionAction.BLOCKED, target=None, reason="withdrawn",
    ))
    with pytest.raises(journal.JournalError, match="withdrawn"):
        owner.retry_required()
    assert owner.journal.load()["quarantine"] == {tag: "startup_failed"}
    owner.check(retry=True)
    assert owner.journal.load()["quarantine"] == {tag: "startup_failed"}


@pytest.mark.parametrize("hint", ["canonical", "sibling"])
def test_retired_bundled_repair_siblings_are_reclaimed_but_one_eligible_hint_survives(tmp_path, monkeypatch, hint):
    from vibe.model_hub_runtime.lifecycle import EngineGeneration

    owner, _supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    generations = [baseline["generation"]]
    # Build a historical inventory for the explicit dry-run/cleanup contract;
    # automatic settlement is covered by the repeated-repairs test above.
    with monkeypatch.context() as setup:
        setup.setattr(owner.manager, "_clean_after_successful_install", lambda: None)
        for _ in range(4):
            result = owner.stage_required(force=True)
            assert result["ok"], result
            generation = EngineGeneration.read(result["generation"], owner.manager.runtime_dir)
            owner.activate(generation, reason="required")
            generations.append(generation.document())
    chosen = generations[0 if hint == "canonical" else 1]
    manifest, archive = owner._manifest(EngineGeneration.read(chosen, owner.manager.runtime_dir))
    owner.manager._write_current_pointer(Path(chosen["install_dir"]), manifest, archive)
    owner.project_legacy(owner.journal.load())
    assert owner.status()["legacy"]["install_dir"] == chosen["install_dir"]
    # Compatibility exposure must not make the non-authoritative hint an
    # execution/recovery selector, nor rewrite the committed generation.
    assert owner._existing_bundled().install_dir == generations[0]["install_dir"]
    assert owner._existing_bundled(compatibility=True).install_dir == chosen["install_dir"]
    assert owner.journal.load()["active"] == generations[-1]
    protected = {g["install_dir"] for g in [generations[-1], generations[-2], chosen]}
    dry = owner.manager.clean(keep_previous=0, dry_run=True)
    assert dry["ok"], dry
    assert all(Path(g["install_dir"]).exists() for g in generations)
    cleaned = owner.manager.clean(keep_previous=0)
    assert cleaned["ok"], cleaned
    assert {g["install_dir"] for g in generations if Path(g["install_dir"]).exists()} == protected
    assert owner._existing_bundled(compatibility=True).install_dir == chosen["install_dir"]
    assert owner.status()["legacy_hint"]["state"] == "eligible"


@pytest.mark.parametrize("role", ["staged", "pending_old", "pending_candidate", "launch", "preflight"])
def test_each_lifecycle_role_pins_a_bundled_sibling_only_until_retirement(tmp_path, monkeypatch, role):
    import uuid

    from core.process_isolation import fingerprint_process_marker, new_process_identity_marker
    from vibe.model_hub_runtime.lifecycle import EngineGeneration

    owner, _supervisor, _baseline = owner_fixture(tmp_path, monkeypatch)
    generations = []
    # Install the role-test inventory before enabling automatic retirement.
    with monkeypatch.context() as setup:
        setup.setattr(owner.manager, "_clean_after_successful_install", lambda: None)
        for _ in range(4):
            result = owner.stage_required(force=True)
            generation = EngineGeneration.read(result["generation"], owner.manager.runtime_dir)
            owner.activate(generation, reason="required")
            generations.append(generation.document())
    pinned = generations[1]
    value = owner.journal.load()
    fingerprint = fingerprint_process_marker(new_process_identity_marker())
    if role == "staged":
        value["staged"] = [pinned]
    elif role.startswith("pending_"):
        value["pending"] = {
            "id": uuid.uuid4().hex, "old": pinned if role == "pending_old" else value["active"],
            "candidate": pinned if role == "pending_candidate" else value["active"],
            "run_intent": False, "reason": "required",
        }
    elif role == "launch":
        value["launch"] = {"fingerprint": fingerprint, "generation": pinned}
    else:
        value["preflight"] = {
            "root": str(owner.manager.runtime_dir / "engine-preflight-owned"),
            "fingerprint": fingerprint, "generation": pinned,
        }
    owner._save(value)
    assert owner.stage_required()["ok"]
    assert Path(pinned["install_dir"]).exists()
    value.update(staged=[], pending=None, launch=None, preflight=None)
    owner._save(value)
    assert owner.stage_required()["ok"]
    assert not Path(pinned["install_dir"]).exists()
    assert Path(value["active"]["install_dir"]).exists()
    assert Path(value["previous"]["install_dir"]).exists()


def test_settled_and_superseded_stage_roles_retire_and_content_addressed_archives_are_reclaimed(tmp_path, monkeypatch):
    import os

    owner, _supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    assert owner.journal.load()["staged"] == []
    candidate, _signer, _manifest, _envelope = signed_candidate(owner, tmp_path)
    owner.activate(candidate)
    assert owner.journal.load()["staged"] == []
    assert owner.stage_required()["generation"] == candidate.document()
    assert owner.journal.load()["staged"] == []  # ordinary repair does not leak a role
    obsolete = owner.manager.stage_manifest(fixture_manifest(tmp_path / "obsolete", version="v8.0.40"))
    assert obsolete["ok"], obsolete
    digest = obsolete["generation"]["archive_sha256"]
    obsolete_cache = next((owner.manager.runtime_dir / "downloads").glob(f"{digest}-*"))
    # Byte-only stage is protected until the owner has superseded it. This is
    # not a user authorization to ever execute this unqualified fixture.
    assert owner.manager.clean(keep_previous=0)["ok"]
    assert Path(obsolete["path"]).exists()
    owner.check()
    assert owner.journal.load()["staged"] == []
    # First pass removes the unused install, but a young archive retains its
    # provenance so the later pass can reclaim its content-addressed filename.
    first = owner.manager.clean(keep_previous=0)
    assert first["ok"], first
    assert not Path(obsolete["path"]).exists() and obsolete_cache.exists()
    os.utime(obsolete_cache, (1, 1))
    second = owner.manager.clean(keep_previous=0)
    assert second["ok"], second
    assert not obsolete_cache.exists()
    assert Path(baseline["path"]).exists() and (Path(candidate.install_dir) / candidate.bin_path).exists()
    assert list((owner.manager.runtime_dir / "downloads").glob(f"{candidate.archive_sha256}-*"))


def test_withdrawal_learned_during_old_stop_is_rechecked_before_candidate_start(tmp_path, monkeypatch):
    from tests.engine_channel_support import manifest_bytes, release_entry, signed, tombstone

    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    owner.ensure_running()
    candidate, signer, manifest, _envelope = signed_candidate(owner, tmp_path)
    withdrawn = signed(signer, sequence=11, releases=[
        release_entry(manifest), release_entry(manifest_bytes(version="v8.0.30", build=1)),
    ], revoked=[tombstone(candidate.asset_release_tag, "model-hub-engine-v8.0.30-1")])
    stop = supervisor.stop_for_activation

    def stop_then_learn_withdrawal():
        stop()
        owner.channel._fetch = lambda: withdrawn
        assert owner.channel.refresh().state == "accepted"

    monkeypatch.setattr(supervisor, "stop_for_activation", stop_then_learn_withdrawal)
    with pytest.raises(journal.JournalError, match="engine_withdrawn"):
        owner.activate(candidate)
    assert ("start", candidate.asset_release_tag) not in supervisor.events
    assert candidate.asset_release_tag not in owner.journal.load()["quarantine"]
    assert not owner.recovered and supervisor.running is None
    owner.recover()
    assert owner.journal.load()["active"] == baseline["generation"]


def test_released_upstream_named_cache_stages_offline_without_rewriting_it(tmp_path, monkeypatch):
    import shutil

    from vibe.model_hub_runtime.installer import EngineRuntimeManager

    raw = fixture_manifest(tmp_path / "bundle")
    manager = EngineRuntimeManager(runtime_dir=tmp_path / "runtime", offline=True)
    monkeypatch.setattr(manager, "bundled_manifest_bytes", lambda: raw)
    asset = json.loads(raw)["assets"][0]
    name = "engine.zip" if asset["platform"].startswith("windows") else "engine.tar.gz"
    legacy = manager.runtime_dir / "downloads" / name
    legacy.parent.mkdir(parents=True)
    shutil.copyfile(tmp_path / "bundle" / name, legacy)
    before = legacy.read_bytes(), legacy.stat().st_mtime_ns
    monkeypatch.setattr("vibe.model_hub_runtime.installer.subprocess.run", lambda *_a, **_kw: pytest.fail("staging must not execute"))
    result = manager.ensure()
    assert result["ok"] and result["reason"] == "waiting_for_controller"
    assert (legacy.read_bytes(), legacy.stat().st_mtime_ns) == before
    assert not legacy.with_name(f"{asset['sha256']}-{name}").exists()
    assert not (manager.runtime_dir / "current.json").exists()


def test_required_reuse_does_not_reopen_a_durable_running_binary_for_writes(tmp_path, monkeypatch):
    from vibe.model_hub_runtime import journal

    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    owner.ensure_running()
    generation = baseline["generation"]
    binary = Path(generation["install_dir"]) / generation["bin_path"]
    flush = journal.flush_file

    def reject_running_write(path):
        if Path(path) == binary:
            raise PermissionError("Windows executable image is already mapped")
        flush(path)

    monkeypatch.setattr(journal, "flush_file", reject_running_write)
    result = owner.stage_required()
    assert result["ok"] and result["generation"] == generation
    assert supervisor.running == generation
    value = owner.journal.load()
    assert value["active"] == generation and value["staged"] == []


def test_avault_unavailable_during_preflight_confirmation_does_not_quarantine_generation(tmp_path, monkeypatch):
    """Transient avault unavailability before launch unwinds confirmation without quarantining."""
    from vibe import system_secrets
    from vibe.model_hub_runtime.state import (
        EngineCredentialHelperUnavailableError,
        EngineCredentialStorageError,
        EngineStateError,
        EngineStateStore,
    )

    # Reading a stored key that cannot be unsealed (avault unavailable or a damaged
    # envelope) is credential custody unavailable, not an engine generation failure.
    state_dir = tmp_path / "state-check"
    store = EngineStateStore(state_dir)
    monkeypatch.setattr(system_secrets, "live_sealing_enabled", lambda: True)
    monkeypatch.setattr(
        system_secrets,
        "_verify",
        lambda key, value: {"v": 1, "alg": "x", "ct": "c", "nonce": "n", "key": key},
    )
    ref = store.store_api_key("sk-test-secret-1234", vendor="openai", protocol="openai_chat")

    monkeypatch.setattr(
        system_secrets,
        "_unseal",
        lambda items: [{"key": item["key"], "ok": False, "code": "avault_unavailable"} for item in items],
    )
    with pytest.raises(EngineCredentialHelperUnavailableError):
        store.read_api_keys([ref])

    monkeypatch.setattr(
        system_secrets,
        "_unseal",
        lambda items: [{"key": item["key"], "ok": False, "code": "corrupt_envelope"} for item in items],
    )
    with pytest.raises(EngineCredentialStorageError) as corrupt_exc:
        store.read_api_keys([ref])
    assert corrupt_exc.value.reason == "credential_unreadable"
    assert isinstance(corrupt_exc.value, EngineCredentialHelperUnavailableError)

    # Now exercise real EngineLifecycle confirmation (preflight_only, no previous target).
    transient_dir = tmp_path / "transient"
    transient_dir.mkdir()
    owner, supervisor, baseline = owner_fixture(transient_dir, monkeypatch)
    assert owner.journal.load()["health"] == "preflight_only"
    real_ensure = supervisor.ensure_running
    fail_once = {"flag": True}

    def transient_helper_failure():
        if fail_once["flag"]:
            fail_once["flag"] = False
            raise EngineCredentialHelperUnavailableError("API key credential is unavailable")
        return real_ensure()

    monkeypatch.setattr(supervisor, "ensure_running", transient_helper_failure)
    with pytest.raises(EngineCredentialHelperUnavailableError):
        owner.ensure_running()

    journal_after_failure = owner.journal.load()
    assert journal_after_failure["quarantine"] == {}
    assert journal_after_failure["blocked"] is None
    assert journal_after_failure["pending"] is None
    assert journal_after_failure["health"] == "preflight_only"
    assert owner.stage_required()["ok"] is True

    # Once avault is repaired, confirmation succeeds cleanly without restart.
    owner.ensure_running()
    journal_after_recovery = owner.journal.load()
    assert journal_after_recovery["health"] == "confirmed"
    assert journal_after_recovery["quarantine"] == {}
    assert journal_after_recovery["blocked"] is None
    assert supervisor.running == baseline["generation"]

    # Control: an ordinary EngineStateError (not a credential read failure) still quarantines.
    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    control_owner, control_supervisor, control_baseline = owner_fixture(corrupt_dir, monkeypatch)
    monkeypatch.setattr(
        control_supervisor,
        "ensure_running",
        lambda: (_ for _ in ()).throw(EngineStateError("API key credential is unavailable")),
    )
    with pytest.raises(EngineStateError):
        control_owner.ensure_running()
    corrupt_journal = control_owner.journal.load()
    assert control_baseline["generation"]["asset_release_tag"] in corrupt_journal["quarantine"]
    assert corrupt_journal["blocked"] == "engine_rollback_failed"


def test_credential_sealing_failure_during_confirmation_does_not_quarantine_generation(tmp_path, monkeypatch):
    """A key that cannot be sealed is credential custody, not a failed engine generation."""
    from vibe import api, system_secrets
    from vibe.model_hub_runtime.state import (
        EngineCredentialHelperUnavailableError,
        EngineCredentialStorageError,
        EngineStateError,
        EngineStateStore,
    )

    state_store = EngineStateStore(tmp_path / "state-check")
    monkeypatch.setattr(system_secrets, "live_sealing_enabled", lambda: True)

    def fail_verify(_key, _value):
        raise api.AvaultError("system credential operation failed")

    monkeypatch.setattr(system_secrets, "_verify", fail_verify)
    with pytest.raises(EngineCredentialStorageError) as sealed:
        state_store.store_api_key("sk-test-sealing-failure", vendor="openai", protocol="openai_chat")
    assert isinstance(sealed.value, EngineCredentialHelperUnavailableError)

    transient_dir = tmp_path / "transient"
    transient_dir.mkdir()
    owner, supervisor, baseline = owner_fixture(transient_dir, monkeypatch)
    assert owner.journal.load()["health"] == "preflight_only"
    real_ensure = supervisor.ensure_running
    fail_once = {"flag": True}

    def sealing_failure_once():
        if fail_once["flag"]:
            fail_once["flag"] = False
            raise sealed.value
        return real_ensure()

    monkeypatch.setattr(supervisor, "ensure_running", sealing_failure_once)
    with pytest.raises(EngineCredentialStorageError):
        owner.ensure_running()

    journal_after_failure = owner.journal.load()
    assert journal_after_failure["quarantine"] == {}
    assert journal_after_failure["blocked"] is None
    assert journal_after_failure["pending"] is None
    assert journal_after_failure["health"] == "preflight_only"
    assert owner.stage_required()["ok"] is True

    owner.ensure_running()
    journal_after_recovery = owner.journal.load()
    assert journal_after_recovery["health"] == "confirmed"
    assert journal_after_recovery["quarantine"] == {}
    assert journal_after_recovery["blocked"] is None
    assert supervisor.running == baseline["generation"]


def test_recover_lifecycle_reopens_routine_admission_after_transient_avault_unavailable(tmp_path, monkeypatch):
    """Interrupted restart hitting avault_unavailable during recovery must reopen routine admission."""
    import asyncio
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineCredentialHelperUnavailableError, EngineStateStore

    owner, supervisor, baseline = owner_fixture(tmp_path, monkeypatch)
    # Simulate an interrupted restart with run_intent=True pending in the journal.
    value = owner.journal.load()
    value["pending"] = {
        "id": "a" * 32,
        "old": baseline["generation"],
        "candidate": baseline["generation"],
        "run_intent": True,
        "reason": "restart",
    }
    owner._save(value)
    owner.recovered = False
    owner._ready = False

    real_ensure = supervisor.ensure_running
    fail_once = {"flag": True}

    def fail_on_recovery_start():
        if fail_once["flag"]:
            fail_once["flag"] = False
            raise EngineCredentialHelperUnavailableError("API key credential is unavailable")
        return real_ensure()

    monkeypatch.setattr(supervisor, "ensure_running", fail_on_recovery_start)
    adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=EngineStateStore(tmp_path / "state"))

    async def exercise():
        with pytest.raises(EngineCredentialHelperUnavailableError):
            await adapter.recover_lifecycle()
        assert owner.recovered is True
        assert owner._ready is True
        assert adapter._engine_admission.reason is None
        assert owner.journal.load()["quarantine"] == {}
        assert owner.journal.load()["blocked"] is None

        # Withdrawal fence must stay closed even if _reopen_routine_admission_if_ready is called.
        adapter._engine_admission.close("engine_withdrawn")
        assert adapter._reopen_routine_admission_if_ready() is False
        assert adapter._engine_admission.reason == "engine_withdrawn"

    asyncio.run(exercise())


@pytest.mark.asyncio
async def test_a_key_is_taken_while_the_first_engine_is_still_being_fetched(tmp_path, monkeypatch):
    """The setup promises it: nobody waits for 54 MB to add a provider (#7239)."""
    import asyncio

    from aiohttp import web

    from core import managed_runtime
    from tests.test_model_hub_l3 import _service
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.installer import EngineRuntimeManager
    from vibe.model_hub_runtime.state import EngineStateStore
    from vibe.model_hub_runtime.supervisor import EngineSupervisor

    async def relay(request):
        await request.read()
        if request.path.endswith("/models"):
            return web.json_response({"data": [{"id": "claude-opus-5-6", "type": "model", "display_name": "Opus"}], "has_more": False})
        return web.json_response({
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "hi"}], "usage": {"input_tokens": 1, "output_tokens": 1},
        })

    fetching, let_go = threading.Event(), threading.Event()

    def stands_still(*_args, **_kwargs):
        fetching.set()
        let_go.wait(30)
        raise OSError("the line is cut")

    monkeypatch.setattr(managed_runtime, "fetch_to_path", stands_still)
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", relay)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    store = EngineStateStore(tmp_path / "state")
    supervisor = EngineSupervisor(installer=EngineRuntimeManager(runtime_dir=tmp_path / "runtime"), state_store=store)
    service = _service(tmp_path, sources=[])
    service.adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=store)
    demand = asyncio.create_task(service._prepare_engine_for_demand(wait_for_resume=False))
    try:
        assert await asyncio.to_thread(fetching.wait, 20)
        made = await asyncio.wait_for(service.create_source({
            "kind": "api_key", "vendor": "custom", "protocol": "anthropic", "key": "inert-key-1234567890",
            "base_url": f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}", "display_name": "Relay",
        }), timeout=10)
        assert made["source"]["models"] and not demand.done()
    finally:
        let_go.set()
        await asyncio.gather(demand, return_exceptions=True)
        await runner.cleanup()


def test_a_newer_engine_is_fetched_first_and_taken_without_a_net(tmp_path, monkeypatch):
    """Taking it happens under the lock every request needs, so nothing there may ask the net."""
    import shutil

    from core import managed_runtime

    owner, _supervisor, _baseline = owner_fixture(tmp_path, monkeypatch)
    candidate, *_ = signed_candidate(owner, tmp_path)
    shutil.rmtree(candidate.install_dir)
    [cached] = (owner.manager.runtime_dir / "downloads").glob(f"{candidate.archive_sha256}-*")
    archive = cached.read_bytes()
    cached.unlink()
    asked = []

    def arrives(url, path, **_kwargs):
        asked.append(url)
        path.write_bytes(archive)

    monkeypatch.setattr(managed_runtime, "fetch_to_path", arrives)
    decision = owner.check()
    owner.fetch(decision)
    assert len(asked) == 1 and cached.is_file()
    monkeypatch.setattr(managed_runtime, "fetch_to_path", lambda *_args, **_kwargs: pytest.fail("the net was asked"))
    assert owner.stage_decision(decision).asset_release_tag == candidate.asset_release_tag
    cached.unlink()
    owner.fetch(decision)  # It is installed already.

    def no_net(*_args, **_kwargs):
        raise OSError("no net")

    shutil.rmtree(candidate.install_dir)
    monkeypatch.setattr(managed_runtime, "fetch_to_path", no_net)
    with pytest.raises(JournalError, match="archive_download_failed"):
        owner.fetch(decision)
