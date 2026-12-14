"""The voice codec (libopus) voice hardware needs.

Two sources, one contract (``status``, ``install``, ``uninstall``, ``verified_library``):

- Desktop ships libopus inside its signed Runtime (``python/lib/avibe-voice-codec``), built from a
  pinned Xiph source and signed with the rest of the tree. Installing only verifies it, proves this
  interpreter loads it, and turns it on; nothing is downloaded.
- Elsewhere (Linux, a CLI install) ``vibe/voice_codec_runtime_manifest.json`` pins a release asset
  (URL, sha256, size) per platform; installing downloads, verifies and places it atomically through
  the shared managed-runtime core, then proves this interpreter loads it.

macOS library validation alone is not enough: a same-signer file whose pages were altered still
loads, because pages are checked only when read. So the whole file is checked (sha256 for a
download, the full code signature for the shipped copy) before it is used and every time it is
handed to the device process (``verified_library``).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

from config import paths
from config.atomic_io import write_atomic
from core.managed_runtime import (
    ManagedRuntimeManager,
    ManagedRuntimeManifest,
    ManagedRuntimeSpec,
    env_flag_enabled,
    runtime_platform_tag,
)
from core.process_isolation import isolated_subprocess_kwargs

RUNTIME_ID = "voice_codec"
SUPPORTED_PLATFORMS = frozenset({"darwin-arm64", "darwin-x64", "linux-arm64", "linux-x64"})
_CODESIGN = Path("/usr/bin/codesign")
# require_current_manifest: an installed library resolves only while the shipped (or pinned) manifest
# still vouches for exactly that archive. Without it the shared core admits an older on-disk
# selection by its own recorded digest, which no current pin has to name.
_SPEC = ManagedRuntimeSpec(
    runtime_id=RUNTIME_ID,
    manifest_resource="voice_codec_runtime_manifest.json",
    version_field="opus_version",
    default_bin_path="lib/libopus.dylib",
    require_current_manifest=True,
)
# Loads the candidate in a fresh copy of this interpreter: on Desktop that is the hardened-runtime
# Python, whose library validation decides; a refused or crashing load cannot take the host down.
_LOAD_PROBE = (
    "import ctypes,sys;lib=ctypes.CDLL(sys.argv[1]);"
    "lib.opus_get_version_string.restype=ctypes.c_char_p;"
    "print(lib.opus_get_version_string().decode())"
)


def platform_supported() -> bool:
    return runtime_platform_tag() in SUPPORTED_PLATFORMS


# Apple team identifiers as codesign names them in a requirement (letters and digits).
_TEAM_ID = re.compile(r"[A-Z0-9]{1,32}")


def _codesign(*arguments: str) -> subprocess.CompletedProcess | None:
    """Run the system codesign; None when it could not run."""
    if not _CODESIGN.is_file():
        return None
    try:
        return subprocess.run([str(_CODESIGN), *arguments], capture_output=True, text=True, timeout=20,
                              check=False, **isolated_subprocess_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None


def satisfies_team(binary: Path, team: str) -> bool:
    """Does ``binary`` satisfy ``anchor apple generic and certificate leaf[subject.OU] = team``?

    The system evaluates the requirement, so nothing here reads or parses signature text: an
    ad-hoc signature, a broken one, another team's, or one not chained to Apple all fail alike.
    """
    if not _TEAM_ID.fullmatch(team):
        return False
    # `=` marks the argument as an inline requirement; without it codesign reads a requirement file.
    requirement = f'anchor apple generic and certificate leaf[subject.OU] = "{team}"'
    result = _codesign("--verify", "--strict", "-R", f"={requirement}", str(binary))
    return result is not None and result.returncode == 0


class VoiceCodecRuntimeManager(ManagedRuntimeManager):

    def __init__(self, *, runtime_dir: Path | None = None, manifest_path: Path | str | None = None,
                 offline: bool | None = None) -> None:
        # ``manifest_path`` is an argument only, never an environment variable: nothing a process can
        # inherit may choose the manifest, and so waive the signature a shipped pin requires. Tests
        # inject it through set_manager_for_tests.
        super().__init__(
            spec=_SPEC,
            runtime_dir=runtime_dir or paths.get_runtime_dir() / "voice-codec",
            manifest_path=manifest_path,
            manifest_url=None,
            offline=env_flag_enabled("VIBE_VOICE_CODEC_OFFLINE") if offline is None else offline,
        )
        self.on_step: Callable[[str], None] = lambda step: None

    def _manifest_installable(self, manifest: ManagedRuntimeManifest) -> bool:
        if str(manifest.payload.get("release_state") or "") != "published":
            self._install_reason = self._reason("unpublished")
            return False
        return True

    def _prepare_binary_for_manifest(self, binary: Path, manifest: ManagedRuntimeManifest) -> dict[str, Any]:
        """On macOS the library must carry the pinned team's valid signature, never one made here."""
        self.on_step("verify")  # Downloaded and its sha256 matched; now its signature.
        try:
            return self._check_signature(binary, manifest)
        finally:
            self.on_step("enable")  # Next: this interpreter loads it (_binary_version).

    def _check_signature(self, binary: Path, manifest: ManagedRuntimeManifest) -> dict[str, Any]:
        """On macOS the library must satisfy the pinned team's signature: Apple-anchored, valid as a
        whole, signed by that team. A manifest that names no team pins nothing, so nothing installs."""
        if sys.platform != "darwin":
            return {"ok": True}
        archive = (manifest.payload.get("archives") or {}).get(runtime_platform_tag()) or {}
        team = archive.get("team_id")
        if not isinstance(team, str) or not _TEAM_ID.fullmatch(team):
            return {"ok": False, "reason": self._reason("signature_rejected")}
        if not satisfies_team(binary, team):
            return {"ok": False, "reason": self._reason("signature_rejected")}
        return {"ok": True}

    def _binary_version(self, binary: Path | None) -> str | None:
        return _probe_version(binary)


def _probe_version(binary: Path | None) -> str | None:
    """Load ``binary`` in a fresh copy of this interpreter and read libopus's version."""
    if binary is None:
        return None
    try:
        proc = subprocess.run([sys.executable, "-I", "-S", "-c", _LOAD_PROBE, str(binary)],
                              capture_output=True, text=True, timeout=20, check=False,
                              **isolated_subprocess_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    output = (proc.stdout or "").strip()
    if proc.returncode != 0 or not output.startswith("libopus "):
        return None
    return output.split()[1].split("-")[0]


_manager: VoiceCodecRuntimeManager | None = None


def manager() -> VoiceCodecRuntimeManager:
    global _manager
    if _manager is None:
        _manager = VoiceCodecRuntimeManager()
    return _manager


def set_manager_for_tests(value: VoiceCodecRuntimeManager | None) -> None:
    global _manager
    _manager = value


def bundled_library() -> Path | None:
    """The copy this Runtime shipped, if it shipped one (Desktop on macOS)."""
    candidate = Path(sys.prefix) / "lib" / "avibe-voice-codec" / "libopus.dylib"
    return candidate if candidate.is_file() and candidate.with_name("voice-codec.json").is_file() else None


def _bundled_version(library: Path) -> str | None:
    try:
        return str(json.loads(library.with_name("voice-codec.json").read_text(encoding="utf-8"))["opus_version"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _leaf_certificate(path: Path) -> bytes | None:
    with tempfile.TemporaryDirectory(prefix="avibe-codesign-") as directory:
        prefix = Path(directory) / "cert"
        try:
            proc = subprocess.run([str(_CODESIGN), "-d", f"--extract-certificates={prefix}", str(path)],
                                  capture_output=True, timeout=20, check=False, **isolated_subprocess_kwargs())
        except (OSError, subprocess.SubprocessError):
            return None
        leaf = Path(f"{prefix}0")
        return leaf.read_bytes() if proc.returncode == 0 and leaf.is_file() else None


def bundled_signature_valid(library: Path) -> bool:
    """The whole file matches its signature, and it was signed by whoever signed this interpreter."""
    if sys.platform != "darwin" or not _CODESIGN.is_file():
        return False
    try:
        verified = subprocess.run([str(_CODESIGN), "--verify", "--strict", str(library)], capture_output=True,
                                  timeout=20, check=False, **isolated_subprocess_kwargs()).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    if not verified:
        return False
    signer = _leaf_certificate(library)
    return signer is not None and signer == _leaf_certificate(Path(sys.executable).resolve())


def _enabled_marker() -> Path:
    return paths.get_runtime_dir() / "voice-codec" / "shipped-enabled.json"


def verified_library() -> Path | None:
    """The library to load, verified now; None when absent, not turned on, or changed."""
    if not platform_supported():
        return None
    shipped = bundled_library()
    if shipped is not None:
        return shipped if _enabled_marker().is_file() and bundled_signature_valid(shipped) else None
    return manager().resolve_binary()


# What the Owner is told. Each failure leaves no selected install behind and can be retried.
FAILURE_KINDS = ("offline", "verify_failed", "disk_full", "no_write_access", "signature_rejected",
                 "unavailable", "busy", "failed")
_DISK_FULL = {28}  # ENOSPC
_NO_WRITE = {1, 13, 30}  # EPERM, EACCES, EROFS


def failure_kind(result: dict[str, Any]) -> str:
    reason = str(result.get("reason") or "")
    errno = result.get("os_errno")
    if errno in _DISK_FULL:
        return "disk_full"
    if errno in _NO_WRITE:
        return "no_write_access"
    suffix = reason[len(RUNTIME_ID) + 1:] if reason.startswith(RUNTIME_ID + "_") else reason
    if suffix == "signature_rejected":
        return "signature_rejected"
    download = result.get("download_error") if isinstance(result.get("download_error"), dict) else {}
    if suffix == "archive_download_failed" and download.get("exception_type") == "ValueError":
        return "verify_failed"  # More bytes than pinned: never trusted, never kept.
    if suffix in {"archive_download_failed", "manifest_download_failed", "archive_unavailable"}:
        return "offline"
    if suffix in {"archive_checksum_mismatch", "archive_size_mismatch", "binary_checksum_mismatch",
                  "binary_not_runnable", "candidate_validation_failed", "install_missing_binary"}:
        return "verify_failed"
    if suffix in {"unpublished", "manifest_missing", "manifest_unavailable", "manifest_invalid"}:
        return "unavailable"
    if suffix == "install_already_running":
        return "busy"
    return "failed"


def _download_size() -> int | None:
    try:
        manifest = json.loads((Path(__file__).resolve().parents[1] / "vibe" / _SPEC.manifest_resource).read_text())
        return int(manifest["archives"][runtime_platform_tag()]["size"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def status() -> dict[str, Any]:
    """``state``: installed, missing or unsupported; ``source``: shipped (Desktop) or download."""
    if not platform_supported():
        return {"state": "unsupported", "source": None, "version": None, "download_size": None}
    shipped = bundled_library()
    if shipped is not None:
        ready = verified_library() is not None
        return {"state": "installed" if ready else "missing", "source": "shipped",
                "version": _bundled_version(shipped), "download_size": None}
    current = manager()
    if current.resolve_binary() is not None:
        return {"state": "installed", "source": "download", "version": current.status().get("version"),
                "download_size": None}
    return {"state": "missing", "source": "download", "version": None, "download_size": _download_size()}


@contextlib.contextmanager
def _codec_change():
    """The codec's one mutation lock (in-process and across processes), shared with the download
    installer: an install and an uninstall never interleave. Yields None while held, else why not:
    ``busy`` (another change holds it; retry) or ``failed`` (the guard itself is unusable)."""
    current = manager()
    try:
        lock = current._acquire_mutation_lock()
    except Exception:  # noqa: BLE001 - an unusable guard file is a failure, never a pass
        yield "failed"
        return
    if lock is None:
        yield "busy"
        return
    try:
        yield None
    finally:
        current._release_mutation_lock(lock)


def _install_shipped(library: Path, progress: Callable[[str], None]) -> dict[str, Any]:
    with _codec_change() as refused:
        if refused:
            return {"ok": False, "error": refused}
        return _enable_shipped(library, progress)


def _enable_shipped(library: Path, progress: Callable[[str], None]) -> dict[str, Any]:
    progress("verify")
    if not bundled_signature_valid(library):
        return {"ok": False, "error": "signature_rejected"}
    progress("enable")
    if _probe_version(library) is None:
        return {"ok": False, "error": "verify_failed"}
    marker = _enabled_marker()
    try:
        write_atomic(marker, json.dumps({"enabled": True}) + "\n")
    except OSError as error:
        return {"ok": False, "error": "disk_full" if error.errno in _DISK_FULL else "no_write_access"}
    return {"ok": True, **status()}


def install(progress: Callable[[str], None] = lambda step: None) -> dict[str, Any]:
    """Download, verify and select the pinned codec. Steps: download, verify, enable."""
    if not platform_supported():
        return {"ok": False, "error": "unsupported"}
    shipped = bundled_library()
    if shipped is not None:
        return _install_shipped(shipped, progress)
    current = manager()
    current.on_step = progress
    try:
        progress("download")
        result = current.ensure(force=True)
    finally:
        current.on_step = lambda step: None
    if not result.get("ok"):
        return {"ok": False, "error": failure_kind(result)}
    return {"ok": True, **status()}


def uninstall() -> dict[str, Any]:
    """Turn the codec off. A shipped copy stays in the Runtime; everything a download put on this
    computer is removed. Never while an install holds the codec: that is ``busy``, not success."""
    shipped = bundled_library()
    with _codec_change() as refused:
        if refused:
            return {"ok": False, "error": refused}
        try:
            if shipped is not None:
                _enabled_marker().unlink(missing_ok=True)
            else:
                _remove_downloads(manager().runtime_dir)
        except OSError:
            return {"ok": False, "error": "no_write_access"}
    return {"ok": True, **status()}


def _remove_downloads(runtime_dir: Path) -> None:
    """Explicit uninstall: the pointer first (nothing resolves any more), then every installed
    version, staging and cached archive. The guard file stays (it is held right now); the pairing
    lives elsewhere (the voice hardware state directory) and is never touched."""
    (runtime_dir / "current.json").unlink(missing_ok=True)
    if not runtime_dir.is_dir():
        return
    for entry in runtime_dir.iterdir():
        if entry.name == ".install.lock":
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()