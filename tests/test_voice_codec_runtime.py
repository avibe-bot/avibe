"""Voice hardware's codec: the shipped (Desktop) and downloaded (Linux, CLI) sources behind one contract."""
from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from core import voice_codec_runtime as codec
from tests.fixtures.voice_codec import install_test_codec, system_opus, use_test_manifest, write_test_manifest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def fresh(monkeypatch):
    codec.set_manager_for_tests(None)
    monkeypatch.setattr(codec, "bundled_library", lambda: None)
    yield
    codec.set_manager_for_tests(None)


REAL_SIGNATURE_CHECK = object()


def _use_manifest(tmp_path, monkeypatch, *, signed=True, **archive) -> Path:
    """Inject a test manifest as a constructor argument; the environment is never read.

    This machine's libopus is not signed by the pinned team, so unless a test is about that, the
    signature check is replaced by ``signed`` (the rest of the contract is real). Pass
    ``signed=REAL_SIGNATURE_CHECK`` to run the real one.
    """
    archive.setdefault("team_id", "68B2SQ6YK3")  # A manifest naming no team installs nothing.
    manifest = write_test_manifest(tmp_path, system_opus(), **archive)
    codec.set_manager_for_tests(codec.VoiceCodecRuntimeManager(manifest_path=manifest))
    if signed is not REAL_SIGNATURE_CHECK:
        monkeypatch.setattr(codec, "satisfies_team", lambda binary, team: signed)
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
    pin = json.loads((ROOT / "vibe" / "voice_codec_runtime_manifest.json").read_text())
    assert pin["release_state"] in {"pending", "published"}
    if pin["release_state"] == "pending":
        assert codec.install()["error"] == "unavailable"
    else:  # Every macOS asset names the team whose signature it must carry.
        assert all(archive.get("team_id") for key, archive in pin["archives"].items() if key.startswith("darwin"))


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS code signatures")
def test_a_download_without_the_pinned_team_signature_is_refused(tmp_path, monkeypatch, fresh):
    _use_manifest(tmp_path, monkeypatch, team_id="68B2SQ6YK3", signed=REAL_SIGNATURE_CHECK)  # The real check.
    assert codec.install() == {"ok": False, "error": "signature_rejected"}
    assert codec.verified_library() is None


@pytest.mark.skipif(
    sys.platform != "darwin" or not codec._CODESIGN.is_file(),
    reason="macOS codesign required",
)
def test_a_library_signed_by_another_team_is_refused(monkeypatch, fresh):
    """A real Apple-signed binary on disk is refused for team/requirement mismatch, not ENOENT."""
    other = codec._CODESIGN
    assert other.is_file()
    baseline = codec._codesign("--verify", "--strict", str(other))
    assert baseline is not None and baseline.returncode == 0

    real_codesign = codec._codesign
    calls = []

    def recording_codesign(*arguments):
        result = real_codesign(*arguments)
        calls.append(result)
        return result

    monkeypatch.setattr(codec, "_codesign", recording_codesign)
    assert codec.satisfies_team(other, "0000000000") is False
    assert len(calls) == 1 and calls[0] is not None
    assert calls[0].returncode == 3
    assert "failed to satisfy" in calls[0].stderr.lower()
    assert "no such file" not in calls[0].stderr.lower()
    assert codec.satisfies_team(other, 'x" or anchor apple') is False  # Never a requirement string.
    assert len(calls) == 1
    assert codec._TEAM_ID.fullmatch("68B2SQ6YK3")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS code signatures")
def test_an_ad_hoc_signature_satisfies_no_team(tmp_path, fresh):
    """Ad-hoc signed (what a local build produces): not Apple-anchored, so it vouches for no team."""
    binary = tmp_path / "libopus.dylib"
    shutil.copyfile(system_opus(), binary)
    subprocess.run(["codesign", "--force", "--sign", "-", str(binary)], check=True, capture_output=True)
    assert codec.satisfies_team(binary, "68B2SQ6YK3") is False


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS code signatures")
def test_the_requirement_is_evaluated_by_the_system_not_parsed(tmp_path, fresh, monkeypatch):
    """The team travels inside one inline requirement and nothing reads signature text.

    Codesign takes `-R` either as a file or, after `=`, as the requirement itself. Without the `=`
    it looks for a file and fails every library, which looks exactly like a correct refusal, so
    this pins the form: the exact argument, and that no `-dv` (details) call is made.
    """
    seen = []

    def fake_codesign(*arguments):
        seen.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, "", "")
    monkeypatch.setattr(codec, "_codesign", fake_codesign)
    assert codec.satisfies_team(Path("/nonexistent/libopus.dylib"), "68B2SQ6YK3") is True
    assert seen == [("--verify", "--strict", "-R",
                     '=anchor apple generic and certificate leaf[subject.OU] = "68B2SQ6YK3"',
                     "/nonexistent/libopus.dylib")]
    seen.clear()
    assert codec.satisfies_team(Path("/nonexistent/libopus.dylib"), "not a team") is False
    assert seen == []  # An unpinnable team never reaches codesign.


def test_nothing_in_the_environment_chooses_the_manifest(monkeypatch, fresh, tmp_path):
    """The variable that once selected a manifest is ignored: a shipped build takes none.

    A manifest that names no team must not become installable because a process inherited a path to
    one. The only way to give a test or a development build a manifest is the constructor argument.
    """
    monkeypatch.setenv("VIBE_VOICE_CODEC_MANIFEST_PATH", str(write_test_manifest(tmp_path, system_opus())))
    monkeypatch.setattr(codec, "bundled_library", lambda: None)
    checked = []
    monkeypatch.setattr(codec, "satisfies_team", lambda binary, team: checked.append(team) or True)
    manager = codec.VoiceCodecRuntimeManager()
    assert manager.manifest_path is None
    # The shipped pin is what loads, and (until its assets are published) it installs nothing.
    assert manager._load_manifest(allow_network=False) is None
    assert codec.install() == {"ok": False, "error": "unavailable"}
    assert checked == [] and codec.verified_library() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS code signatures; elsewhere sha256 is the check")
def test_the_shipped_pin_never_accepts_a_macos_library_without_its_team(fresh, monkeypatch):
    from types import SimpleNamespace

    manager = codec.VoiceCodecRuntimeManager()
    assert manager.manifest_path is None
    checked = []
    monkeypatch.setattr(codec, "satisfies_team", lambda binary, team: checked.append(team) or True)
    manifest = SimpleNamespace(payload={"archives": {codec.runtime_platform_tag(): {"sha256": "0" * 64}}})
    # Whatever the platform, a manifest naming no team pins no signer and installs nothing.
    unchecked = codec.VoiceCodecRuntimeManager(manifest_path=None)
    assert unchecked._check_signature(Path("/nonexistent"), manifest)["ok"] is False
    assert checked == []
    named = SimpleNamespace(payload={"archives": {codec.runtime_platform_tag(): {"team_id": "68B2SQ6YK3"}}})
    assert unchecked._check_signature(Path("/nonexistent"), named)["ok"] is True
    assert checked == ["68B2SQ6YK3"]


def test_an_installed_codec_resolves_only_while_the_current_manifest_names_it(tmp_path, monkeypatch, fresh):
    """require_current_manifest: a selection the shipped pin no longer names does not resolve."""
    _use_manifest(tmp_path, monkeypatch)
    assert codec.install()["ok"] and codec.verified_library() is not None
    manager = codec.manager()
    stale = tmp_path / "stale.json"
    payload = json.loads(Path(manager.manifest_path).read_text())
    platform = next(iter(payload["archives"]))
    payload["archives"][platform]["sha256"] = "0" * 64  # The pin moved on to another archive.
    stale.write_text(json.dumps(payload))
    moved = codec.VoiceCodecRuntimeManager(manifest_path=stale)
    moved._install_reason = None
    assert moved.resolve_binary() is None and moved.spec.require_current_manifest is True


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


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS code signatures")
def test_a_spawned_device_process_gets_the_test_manifest_and_no_other_library_is_accepted(tmp_path, monkeypatch):
    """The startup module a test gives its child accepts one file: the library the test installed.

    It is what lets a real device process resolve the codec the test installed, since the shipped
    pin cannot vouch for it. It must not become a way around the signature check: any other library
    is still held to the real requirement, and a process that was not given the file is untouched.
    """
    from tests.fixtures.voice_codec import _child_startup, install_test_codec

    home = tmp_path / "home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    (tmp_path / "manifest").mkdir()
    installed = install_test_codec(tmp_path / "manifest", monkeypatch)
    child = tmp_path / "child"
    child.mkdir()
    _child_startup(child, codec.manager().manifest_path, installed)
    probe = textwrap.dedent("""
        import pathlib, sys
        import core.voice_codec_runtime as codec
        resolved = codec.verified_library()
        other = pathlib.Path(sys.argv[1]) / "other.dylib"
        other.write_bytes(b"not the installed library")
        print("resolved\t", resolved)
        print("manifest\t", codec.manager().manifest_path)
        print("wrong-team\t", codec.satisfies_team(pathlib.Path(resolved or other), "not a team"))
        print("other\t", codec.satisfies_team(other, "68B2SQ6YK3"))
        if resolved:
            library = pathlib.Path(resolved)
            original = library.read_bytes()
            library.write_bytes(b"not the installed library")
            print("tampered\t", codec.satisfies_team(library, "68B2SQ6YK3"))
            library.write_bytes(original)
    """)
    root = str(ROOT)
    for label, path in (("with the test module", [str(child), root]), ("without it", [root])):
        environment = {**os.environ, "AVIBE_HOME": str(home), "PYTHONPATH": os.pathsep.join(path)}
        result = subprocess.run([sys.executable, "-c", probe, str(tmp_path)], capture_output=True,
                                text=True, env=environment, check=False)
        lines = {key: value.strip() for key, value in
                 (line.split("\t", 1) for line in result.stdout.strip().splitlines())}
        assert result.returncode == 0, result.stderr
        if label == "with the test module":
            assert lines["resolved"] == str(installed)
            assert lines["manifest"] == str(codec.manager().manifest_path)
            assert lines["tampered"] == "False"
        else:
            assert lines["resolved"] == "None"  # The shipped pin does not name this library.
            assert lines["manifest"] == "None"
        assert lines["wrong-team"] == "False"
        assert lines["other"] == "False"  # Never a way around the signature check.
