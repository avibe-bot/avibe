"""A real libopus for device tests, installed the way Avibe installs one.

The test library is this machine's libopus (``ctypes.util.find_library``); tests skip without one.
It goes through the production installer (pinned manifest, sha256, atomic placement, load probe)
into the test's own AVIBE_HOME, so a spawned device process resolves it exactly as in production.
"""
from __future__ import annotations

import ctypes.util
import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest


def system_opus() -> Path:
    found = ctypes.util.find_library("opus")
    if not found:
        pytest.skip("no libopus on this machine")
    path = Path(found)
    if not path.is_absolute():  # Linux returns a soname; resolve it the way the loader would.
        for directory in ("/usr/lib/x86_64-linux-gnu", "/usr/lib/aarch64-linux-gnu", "/usr/lib", "/usr/local/lib"):
            if (Path(directory) / found).exists():
                path = Path(directory) / found
                break
        else:
            pytest.skip("libopus found by name only")
    return path.resolve()


def write_test_manifest(directory: Path, library: Path, *, version: str | None = None, **archive) -> Path:
    from core import voice_codec_runtime
    from core.managed_runtime import runtime_platform_tag

    asset = directory / "libopus-test.bin"
    shutil.copyfile(library, asset)
    digest = hashlib.sha256(asset.read_bytes()).hexdigest()
    manifest = {
        "schema_version": 1,
        "opus_version": version or voice_codec_runtime._probe_version(asset) or "0",
        "release_state": "published",
        "release_tag": "voice-codec-test",
        "source": "test",
        "source_url": "file://test",
        "archives": {runtime_platform_tag(): {
            "name": asset.name, "url": asset.as_uri(), "sha256": digest, "size": asset.stat().st_size,
            "binary_sha256": digest, "bin_path": "lib/libopus.dylib", "format": "binary", **archive,
        }},
    }
    path = directory / "voice_codec_runtime_manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def use_test_manifest(directory: Path, monkeypatch) -> Path:
    """Point this machine's codec manager at a test manifest built from this machine's libopus.

    The manifest is injected here and only here, as a constructor argument held by the test. A
    shipped build takes no manifest from the environment (core.voice_codec_runtime). This machine's
    libopus is not signed by the pinned team, so the signature check is the one thing replaced.
    """
    from core import voice_codec_runtime

    manifest = write_test_manifest(directory, system_opus(), team_id="68B2SQ6YK3")
    voice_codec_runtime.set_manager_for_tests(
        voice_codec_runtime.VoiceCodecRuntimeManager(manifest_path=manifest))
    monkeypatch.setattr(voice_codec_runtime, "bundled_library", lambda: None)
    if sys.platform == "darwin":
        monkeypatch.setattr(voice_codec_runtime, "satisfies_team", lambda binary, team: True)
    return manifest


def install_test_codec(directory: Path, monkeypatch) -> Path:
    """Install this machine's libopus as voice hardware's codec; return the installed path."""
    from core import voice_codec_runtime

    use_test_manifest(directory, monkeypatch)
    result = voice_codec_runtime.install()
    assert result["ok"], result
    installed = voice_codec_runtime.verified_library()
    assert installed is not None
    return installed


@pytest.fixture
def voice_codec(tmp_path_factory, monkeypatch) -> Path:
    """This machine's libopus, installed as voice hardware's codec for this test (skips without one).

    A spawned device process imports the host's resolver as an installed Avibe would, so this
    checkout goes on its path."""
    import os

    root = str(Path(__file__).resolve().parents[2])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH", "")])))
    installed = install_test_codec(tmp_path_factory.mktemp("voice-codec"), monkeypatch)
    # A test probe that makes its own AVIBE_HOME (device_transport_probe.py) points at this copy.
    monkeypatch.setenv("AVIBE_TEST_VOICE_CODEC", str(installed))
    return installed
