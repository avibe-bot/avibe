"""A noted Home move can propose a local engine path, never authorize its bytes or a process."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import home_record
from tests.engine_channel_support import LocalVerifier, manifest_bytes, release_entry, signed, tombstone
from tests.test_model_hub_engine_lifecycle import RecordingSupervisor, fixture_manifest, signed_candidate
from vibe.model_hub_runtime.engine_channel import EngineChannel
from vibe.model_hub_runtime.installer import EngineRuntimeManager
from vibe.model_hub_runtime.journal import JournalError
from vibe.model_hub_runtime.lifecycle import EngineLifecycle
from vibe.model_hub_runtime.state import EngineStateStore
from vibe.model_hub_runtime.supervisor import EngineSupervisor


class FixtureVerifier(LocalVerifier):
    verifies_binary_before_use = True  # in-process test signature boundary; not production resolver evidence


def note(home, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(home))
    home_record.note_service_home()


def owner(home, raw, monkeypatch, *, roots=None, enabled=False):
    from core.handlers.model_hub.service import V2ModelHubConfigStore

    manager = EngineRuntimeManager(runtime_dir=home / "runtime/model-hub/engine", offline=True)
    monkeypatch.setattr(manager, "bundled_manifest_bytes", lambda: raw)
    monkeypatch.setattr(V2ModelHubConfigStore, "load", lambda self: SimpleNamespace(enabled=enabled))
    proc = RecordingSupervisor()
    inspector = EngineSupervisor(installer=object(), state_store=EngineStateStore(home / "runtime/model-hub/state"))
    proc.restored_processes = inspector.restored_processes
    channel = EngineChannel(manager, verifier=FixtureVerifier(), roots=roots, avibe_version="3.2.6")
    lifecycle = EngineLifecycle(manager, proc, channel=channel)
    monkeypatch.setattr(lifecycle, "preflight", lambda gen: proc.events.append(("preflight", gen.install_dir)))
    return lifecycle


def initial(a, tmp, monkeypatch):
    a.mkdir()
    note(a, monkeypatch)
    raw = fixture_manifest(tmp / "fixture", version="v8.0.30")
    old = owner(a, raw, monkeypatch)
    archive = next((tmp / "fixture").iterdir())
    cache = (
        old.manager.runtime_dir / "downloads" / (hashlib.sha256(archive.read_bytes()).hexdigest() + "-" + archive.name)
    )
    cache.parent.mkdir(parents=True)
    shutil.copyfile(archive, cache)
    assert old.manager.ensure()["ok"]
    old.recover()
    return old, raw


@pytest.mark.parametrize(
    "evidence", ["absent", "unnoted", "failed-note", "malformed", "unverified-helper", "unsafe-local"]
)
def test_copy_without_usable_move_or_verified_inputs_does_not_repair(tmp_path, monkeypatch, evidence):
    a, b = tmp_path / "A", tmp_path / "B"
    old, raw = initial(a, tmp_path, monkeypatch)
    shutil.copytree(a, b)
    record = b / "state/home-location.json"
    if evidence == "absent":
        record.unlink()
    elif evidence == "malformed":
        record.write_bytes(b"{")
    elif evidence == "failed-note":
        with monkeypatch.context() as patch:
            patch.setattr(home_record, "write_atomic", lambda *a: (_ for _ in ()).throw(PermissionError()))
            note(b, patch)
    elif evidence in ("unverified-helper", "unsafe-local"):
        note(b, monkeypatch)
    moved = owner(b, raw, monkeypatch)
    if evidence == "unverified-helper":
        moved.channel.verifier = object()
    if evidence == "unsafe-local":
        versions = moved.manager.runtime_dir / "versions"
        shutil.rmtree(versions)
        versions.symlink_to(old.manager.runtime_dir / "versions", target_is_directory=True)
    original = old.journal.path.read_bytes()
    before = record.read_bytes() if record.exists() else None
    with pytest.raises(JournalError):
        moved.recover()
    assert moved.journal.path.read_bytes() == old.journal.path.read_bytes() == original
    assert (record.read_bytes() if record.exists() else None) == before
    assert not moved.supervisor.events


@pytest.mark.parametrize(
    "mode,damage,demand", [("copy", None, False), ("rename", "missing", True), ("multi", "mismatch", True)]
)
def test_real_move_record_recovers_only_verified_local_generation(tmp_path, monkeypatch, mode, damage, demand):
    a, b, c, link = (tmp_path / n for n in ["A", "B", "C", "alias"])
    old, raw = initial(a, tmp_path, monkeypatch)
    if mode == "multi":
        gen, *_ = signed_candidate(old, tmp_path)
        old.activate(gen)
    saved = old.journal.load()["active"]
    doc = old.journal.load()
    doc["quarantine"]["install:" + saved["install_dir"] + "-abcdefgh"] = "preflight_failed"
    if mode == "copy":
        preflight = old.manager.runtime_dir / "engine-preflight-stopped"
        preflight.mkdir()
        (preflight / "keep").write_bytes(b"original")
        doc["preflight"] = {"generation": saved, "root": str(preflight), "fingerprint": "sha256:" + "4" * 64}
        from core import process_isolation

        monkeypatch.setattr(process_isolation, "processes_carrying_marker", lambda fp, **kw: [])
    old.journal.save(doc)
    before = old.journal.path.read_bytes()
    original = Path(saved["install_dir"]) / saved["bin_path"]
    if mode == "copy":
        shutil.copytree(a, b)
    else:
        a.rename(b)
    if mode == "multi":
        note(b, monkeypatch)
        b.rename(c)
        b = c
    link.symlink_to(b, target_is_directory=True)
    note(link, monkeypatch)
    assert home_record.rebase_into_home(saved["install_dir"], link) == b / Path(saved["install_dir"]).relative_to(a)
    binary = b / original.relative_to(a)
    if damage == "missing":
        binary.unlink()
    elif damage:
        binary.write_bytes(b"wrong")
    moved = owner(b, raw, monkeypatch, roots=old.channel.roots, enabled=demand)
    record = b / "state/home-location.json"
    record_bytes = record.read_bytes()
    moved.recover()
    after = moved.journal.load()
    restored = after["active"]
    at = Path(restored["install_dir"]) / restored["bin_path"]
    assert at.is_relative_to(b) and hashlib.sha256(at.read_bytes()).hexdigest() == saved["binary_sha256"]
    assert restored["manifest_sha256"] == saved["manifest_sha256"] and moved.supervisor.is_running() == demand
    assert next(iter(after["quarantine"])).startswith("install:" + str(b)) and record.read_bytes() == record_bytes
    if mode == "copy":
        assert old.journal.path.read_bytes() == before and original.is_file()
        assert (preflight / "keep").read_bytes() == b"original" and after["preflight"] is None
    again = owner(b, raw, monkeypatch, roots=old.channel.roots)
    again.recover()
    assert again.journal.load()["active"] == restored and not again.supervisor.is_running()


@pytest.mark.parametrize("failure", ["withdrawn", "unavailable", "interrupted", "live"])
def test_process_evidence_survives_failed_or_interrupted_repair(tmp_path, monkeypatch, failure):
    from core import process_isolation

    a, b = tmp_path / "A", tmp_path / "B"
    old, raw = initial(a, tmp_path, monkeypatch)
    if failure == "withdrawn":
        gen, signer, manifest, _ = signed_candidate(old, tmp_path)
        old.activate(gen)
        fallback = manifest_bytes(version="v8.0.30", build=2)
        entry = dict(release_entry(fallback), min_avibe_version="999.0.0")
        old.channel._fetch = lambda: signed(
            signer,
            sequence=2,
            releases=[release_entry(manifest), entry],
            revoked=[tombstone(gen.asset_release_tag, json.loads(fallback)["asset_release_tag"])],
        )
        assert old.channel.refresh().state == "accepted"
    doc = old.journal.load()
    witness = process_isolation.fingerprint_process_marker("test marker")
    doc["launch"] = {"generation": doc["active"], "fingerprint": witness}
    old.journal.save(doc)
    process = a / "runtime/model-hub/state/engine-process.json"
    process.parent.mkdir(parents=True, exist_ok=True)
    record = json.dumps({"engines": [{"worker_fingerprint": witness}]}).encode()
    process.write_bytes(record)
    shutil.copytree(a, b)
    note(b, monkeypatch)
    moved = owner(b, raw, monkeypatch, roots=old.channel.roots)
    path = b / process.relative_to(a)
    original = old.journal.path.read_bytes()
    monkeypatch.setattr(
        process_isolation, "processes_carrying_marker", lambda fp, **kw: [object()] if failure == "live" else []
    )
    if failure == "unavailable":
        (b / Path(doc["active"]["install_dir"]).relative_to(a) / doc["active"]["bin_path"]).unlink()
        shutil.rmtree(moved.manager.runtime_dir / "downloads")
    if failure == "interrupted":
        boundary = moved.supervisor.restored_processes

        def interrupt(fp, *, retire):
            if retire:
                raise JournalError("injected post-commit crash")
            return boundary(fp, retire=retire)

        monkeypatch.setattr(moved.supervisor, "restored_processes", interrupt)
    with pytest.raises(JournalError):
        moved.recover()
    assert path.read_bytes() == process.read_bytes() == record and old.journal.path.read_bytes() == original
    if failure == "interrupted":
        cold = owner(b, raw, monkeypatch)
        cold.recover()
        assert not path.exists() and next(path.parent.glob("engine-process.json.restored-*")).read_bytes() == record
    else:
        assert moved.journal.path.read_bytes() == original


def test_explicit_stop_before_repair_cancels_copied_run_intent(tmp_path, monkeypatch):
    a, b = tmp_path / "A", tmp_path / "B"
    old, raw = initial(a, tmp_path, monkeypatch)
    state = old.journal.load()
    state["pending"] = {
        "id": "1" * 32,
        "reason": "restart",
        "old": state["active"],
        "candidate": state["active"],
        "run_intent": True,
    }
    old.journal.save(state)
    shutil.copytree(a, b)
    note(b, monkeypatch)
    moved = owner(b, raw, monkeypatch)
    moved.disable()
    assert old.journal.load()["pending"]["run_intent"] and not moved.supervisor.events
    moved.recover()
    assert not moved.supervisor.is_running() and moved.journal.load()["pending"] is None


def test_healthy_historical_back_symlink_is_not_a_move(tmp_path, monkeypatch):
    a, legacy = tmp_path / ".avibe", tmp_path / ".vibe_remote"
    normal, _ = initial(a, tmp_path, monkeypatch)
    legacy.symlink_to(a, target_is_directory=True)
    note(legacy, monkeypatch)
    doc = normal.journal.load()
    doc["active"]["install_dir"] = str(legacy / Path(doc["active"]["install_dir"]).relative_to(a))
    normal.journal.path.write_text(json.dumps(doc))
    note(a, monkeypatch)
    normal.channel.verifier = object()
    assert not home_record.recorded_home_moves(a) and normal.manager.status()["installed"]
    normal.recover()
    assert normal.journal.load()["active"] == doc["active"] and not normal.supervisor.is_running()
    assert normal.ensure_running() == "test connection"
    normal.disable()
    assert normal.supervisor.events[-1][0] == "disable"
