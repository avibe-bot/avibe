"""Voice hardware's codec: the shipped (Desktop) and downloaded (Linux, CLI) sources behind one contract."""
from __future__ import annotations

import errno
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from core import voice_codec_runtime as codec
from tests.fixtures.voice_codec import install_test_codec, system_opus, write_test_manifest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def fresh(monkeypatch):
    codec.set_manager_for_tests(None)
    monkeypatch.setattr(codec, "bundled_library", lambda: None)
    yield
    codec.set_manager_for_tests(None)


def _use_manifest(tmp_path, monkeypatch, **archive) -> Path:
    manifest = write_test_manifest(tmp_path, system_opus(), **archive)
    monkeypatch.setenv("VIBE_VOICE_CODEC_MANIFEST_PATH", str(manifest))
    codec.set_manager_for_tests(None)
    return manifest


def test_download_installs_verifies_and_selects_atomically(tmp_path, monkeypatch, fresh):
    assert codec.status()["state"] == "missing"
    steps = []
    _use_manifest(tmp_path, monkeypatch)
    result = codec.install(steps.append)
    assert result["ok"] and result["state"] == "installed" and result["source"] == "download"
    assert steps == ["download", "verify", "enable"]
    library = codec.verified_library()
    assert library is not None and library.is_file()
    # A changed file is never handed over again: it is re-hashed on every resolution.
    library.chmod(0o644)
    with library.open("r+b") as handle:
        handle.seek(64)
        handle.write(b"\0\0\0\0")
    assert codec.verified_library() is None and codec.status()["state"] == "missing"


def test_uninstall_removes_every_downloaded_file_and_keeps_only_the_guard(tmp_path, monkeypatch, fresh):
    _use_manifest(tmp_path, monkeypatch)
    assert codec.install()["ok"]
    runtime_dir = codec.manager().runtime_dir
    assert (runtime_dir / "versions").is_dir()
    result = codec.uninstall()
    assert result["ok"] and result["state"] == "missing"
    assert sorted(entry.name for entry in runtime_dir.iterdir()) == [".install.lock"]
    assert codec.verified_library() is None


@pytest.mark.parametrize("operation", ["uninstall", "install"])
def test_install_and_uninstall_never_interleave(tmp_path, monkeypatch, fresh, operation):
    """Each waits for neither: while one holds the codec, the other is busy and changes nothing."""
    _use_manifest(tmp_path, monkeypatch)
    assert codec.install()["ok"]
    before = sorted(p.name for p in (codec.manager().runtime_dir / "versions").iterdir())
    current = codec.manager()
    held = current._acquire_mutation_lock()  # An install (or uninstall) is under way.
    assert held is not None
    try:
        assert getattr(codec, operation)() == {"ok": False, "error": "busy"}
    finally:
        current._release_mutation_lock(held)
    assert codec.verified_library() is not None
    assert sorted(p.name for p in (codec.manager().runtime_dir / "versions").iterdir()) == before


def test_an_unusable_codec_guard_is_a_failure_not_busy(tmp_path, monkeypatch, fresh):
    _use_manifest(tmp_path, monkeypatch)

    def broken(self):
        raise OSError("guard is not a regular file")
    monkeypatch.setattr(codec.VoiceCodecRuntimeManager, "_acquire_mutation_lock", broken)
    assert codec.uninstall() == {"ok": False, "error": "failed"}


def test_shipped_enable_and_disable_take_the_same_codec_lock(tmp_path, monkeypatch, fresh):
    library = tmp_path / "python" / "lib" / "avibe-voice-codec" / "libopus.dylib"
    library.parent.mkdir(parents=True)
    shutil.copyfile(system_opus(), library)
    monkeypatch.setattr(codec, "bundled_library", lambda: library)
    monkeypatch.setattr(codec, "bundled_signature_valid", lambda path: True)
    current = codec.manager()
    held = current._acquire_mutation_lock()
    try:
        assert codec.install() == {"ok": False, "error": "busy"}
        assert codec.uninstall() == {"ok": False, "error": "busy"}
    finally:
        current._release_mutation_lock(held)
    assert codec.install()["ok"] and codec.status()["state"] == "installed"
    assert codec.uninstall()["ok"] and codec.status()["state"] == "missing"


@pytest.mark.parametrize(("archive", "kind"), [
    ({"sha256": "0" * 64}, "verify_failed"),
    ({"size": 1}, "verify_failed"),
    ({"url": "file:///nonexistent/libopus-test.bin"}, "offline"),
])
def test_failures_are_one_plain_reason_and_select_nothing(tmp_path, monkeypatch, fresh, archive, kind):
    _use_manifest(tmp_path, monkeypatch, **archive)
    assert codec.install() == {"ok": False, "error": kind}
    assert codec.verified_library() is None and codec.status()["state"] == "missing"


def test_an_unpublished_pin_installs_nothing(tmp_path, monkeypatch, fresh):
    manifest = _use_manifest(tmp_path, monkeypatch)
    payload = json.loads(manifest.read_text())
    payload["release_state"] = "pending"
    manifest.write_text(json.dumps(payload))
    codec.set_manager_for_tests(None)
    assert codec.install() == {"ok": False, "error": "unavailable"}


def test_the_shipped_pin_is_pending_until_its_assets_are_published(fresh, monkeypatch):
    monkeypatch.delenv("VIBE_VOICE_CODEC_MANIFEST_PATH", raising=False)
    pin = json.loads((ROOT / "vibe" / "voice_codec_runtime_manifest.json").read_text())
    assert pin["release_state"] in {"pending", "published"}
    if pin["release_state"] == "pending":
        assert codec.install()["error"] == "unavailable"
    else:  # Every macOS asset names the team whose signature it must carry.
        assert all(archive.get("team_id") for key, archive in pin["archives"].items() if key.startswith("darwin"))


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS code signatures")
def test_a_download_without_the_pinned_team_signature_is_refused(tmp_path, monkeypatch, fresh):
    _use_manifest(tmp_path, monkeypatch, team_id="68B2SQ6YK3")
    assert codec.install() == {"ok": False, "error": "signature_rejected"}
    assert codec.verified_library() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS code signatures")
def test_the_shipped_pin_never_accepts_a_macos_library_without_its_team(fresh, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.delenv("VIBE_VOICE_CODEC_MANIFEST_PATH", raising=False)
    manager = codec.VoiceCodecRuntimeManager()
    assert manager.manifest_path is None
    manifest = SimpleNamespace(payload={"archives": {codec.runtime_platform_tag(): {"sha256": "0" * 64}}})
    assert manager._check_signature(Path("/nonexistent"), manifest)["ok"] is False


@pytest.mark.parametrize(("result", "kind"), [
    ({"reason": "voice_codec_archive_download_failed", "os_errno": errno.ENOSPC}, "disk_full"),
    ({"reason": "voice_codec_install_failed", "os_errno": errno.EACCES}, "no_write_access"),
    ({"reason": "voice_codec_install_failed", "os_errno": errno.EROFS}, "no_write_access"),
    ({"reason": "voice_codec_signature_rejected"}, "signature_rejected"),
    ({"reason": "voice_codec_archive_checksum_mismatch"}, "verify_failed"),
    ({"reason": "voice_codec_archive_download_failed", "download_error": {"exception_type": "ValueError"}},
     "verify_failed"),
    ({"reason": "voice_codec_manifest_download_failed"}, "offline"),
    ({"reason": "voice_codec_install_already_running"}, "busy"),
    ({"reason": "voice_codec_something_new"}, "failed"),
])
def test_failure_kinds(result, kind):
    assert codec.failure_kind(result) == kind


def test_uninstall_forgets_the_download(tmp_path, monkeypatch, fresh):
    install_test_codec(tmp_path, monkeypatch)
    assert codec.uninstall()["state"] == "missing"
    assert codec.verified_library() is None


def test_unsupported_platform_offers_nothing(monkeypatch, fresh):
    monkeypatch.setattr(codec, "runtime_platform_tag", lambda: "windows-x64")
    assert codec.status() == {"state": "unsupported", "source": None, "version": None, "download_size": None}
    assert codec.install() == {"ok": False, "error": "unsupported"}
    assert codec.verified_library() is None


@pytest.fixture
def shipped(tmp_path, monkeypatch):
    """A Runtime that shipped its codec: present, but off until the Owner installs voice hardware."""
    library = tmp_path / "python" / "lib" / "avibe-voice-codec" / "libopus.dylib"
    library.parent.mkdir(parents=True)
    shutil.copyfile(system_opus(), library)
    library.with_name("voice-codec.json").write_text(json.dumps({"opus_version": "1.5.2"}))
    monkeypatch.setattr(codec.sys, "prefix", str(tmp_path / "python"))
    monkeypatch.setattr(codec, "platform_supported", lambda: True)
    signature = {"valid": True}
    monkeypatch.setattr(codec, "bundled_signature_valid", lambda path: signature["valid"])
    return library, signature


def test_shipped_codec_is_enabled_without_any_download(shipped, monkeypatch):
    library, _ = shipped
    codec.set_manager_for_tests(None)
    monkeypatch.setattr(codec.VoiceCodecRuntimeManager, "ensure", lambda *a, **k: pytest.fail("nothing downloads"))
    assert codec.bundled_library() == library
    assert codec.status() == {"state": "missing", "source": "shipped", "version": "1.5.2", "download_size": None}
    assert codec.verified_library() is None  # Present, but not turned on.
    steps = []
    assert codec.install(steps.append)["state"] == "installed" and steps == ["verify", "enable"]
    assert codec.verified_library() == library
    assert codec.uninstall()["state"] == "missing" and library.is_file()  # The Runtime keeps its copy.


def test_shipped_codec_with_a_broken_signature_is_refused(shipped):
    _, signature = shipped
    signature["valid"] = False
    assert codec.install() == {"ok": False, "error": "signature_rejected"}
    signature["valid"] = True
    assert codec.install()["ok"]
    signature["valid"] = False  # Checked again on every load, not only at install.
    assert codec.verified_library() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS code signatures")
def test_shipped_signature_must_be_valid_and_the_interpreters_signer(tmp_path):
    unsigned = tmp_path / "libopus.dylib"
    shutil.copyfile(system_opus(), unsigned)
    subprocess.run(["codesign", "--remove-signature", str(unsigned)], check=False, capture_output=True)
    assert codec.bundled_signature_valid(unsigned) is False


def test_opus_binding_round_trip():
    sys.path.insert(0, str(ROOT / "packaging" / "avibe-device"))
    from avibe_device import opus

    library = opus.Library(str(system_opus()))
    encoder = opus.Encoder(library, 16000, 1, opus.APPLICATION_VOIP, 24000)
    assert encoder.bitrate == 24000
    packet = encoder.encode(b"\x01\x00" * 960, 960)
    decoder = opus.Decoder(library, 16000, 1)
    assert len(decoder.decode(packet, 960)) == 1920
    decoder.reset_state()
    encoder.reset_state()
    with pytest.raises(opus.OpusError):
        decoder.decode(b"\xff\xff\xff", 960)
    with pytest.raises(opus.OpusError):
        encoder.encode(b"\0" * 10, 960)
