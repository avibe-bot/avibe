from __future__ import annotations

import os
import stat
import subprocess
import time
from pathlib import Path

from config import paths
from core.managed_runtime import ManagedRuntimeManager, ManagedRuntimeSpec, env_flag_enabled
from core.process_isolation import isolated_subprocess_kwargs


_CLOUDFLARED_SPEC = ManagedRuntimeSpec(
    runtime_id="cloudflared",
    manifest_resource="cloudflared_runtime_manifest.json",
    version_field="cloudflared_version",
    default_bin_path="cloudflared",
    # Cloudflare ships no windows-arm64 build; Windows 11 on ARM runs the x64 one.
    platform_aliases=(("win32-arm64", "win32-x64"),),
)


class CloudflaredRuntimeManager(ManagedRuntimeManager):
    """Install and resolve the pinned cloudflared release remote access runs."""

    def __init__(
        self,
        *,
        runtime_dir: Path | None = None,
        manifest_path: Path | str | None = None,
        manifest_url: str | None = None,
        offline: bool | None = None,
    ) -> None:
        super().__init__(
            spec=_CLOUDFLARED_SPEC,
            runtime_dir=runtime_dir or paths.get_runtime_dir() / "cloudflared",
            manifest_path=manifest_path or os.environ.get("VIBE_CLOUDFLARED_MANIFEST_PATH"),
            manifest_url=(
                manifest_url if manifest_url is not None else os.environ.get("VIBE_CLOUDFLARED_MANIFEST_URL")
            ),
            offline=env_flag_enabled("VIBE_CLOUDFLARED_OFFLINE") if offline is None else offline,
        )

    def _binary_version(self, binary: Path | None) -> str | None:
        return _probe_cloudflared_version(binary)


_version_outputs: dict[tuple[str, int, int, int, int], str] = {}


def _settled_file(binary: Path | str) -> tuple[str, int, int, int, int] | None:
    """Which file this is, or None while it may still change unseen: two writes can share one tick of the clock."""
    try:
        info = os.stat(binary)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not info.st_ino or time.time_ns() - info.st_mtime_ns < 2_000_000_000:
        return None
    return str(binary), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def cloudflared_version_output(binary: Path | str) -> str | None:
    """What ``cloudflared --version`` says, or None when it does not run.

    Every reading of the remote access status needs it, and an open page reads every few seconds. So a
    file that has answered is not started again for as long as it is the same file.
    """
    file = _settled_file(binary)
    if file is not None and file in _version_outputs:
        return _version_outputs[file]
    try:
        proc = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            # Status polls run this probe, so it must not flash a console on Windows.
            **isolated_subprocess_kwargs(console=False),
        )
    except Exception:  # noqa: BLE001
        return None
    output = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0 or not output:
        return None
    if file is not None and file == _settled_file(binary):
        if len(_version_outputs) >= 16:
            _version_outputs.clear()
        _version_outputs[file] = output
    return output


def _probe_cloudflared_version(binary: Path | None) -> str | None:
    # ``cloudflared version 2026.10.0 (built 2026-10-05-17:37 UTC)``
    words = (binary and cloudflared_version_output(binary) or "").split()
    return words[2] if len(words) > 2 and words[:2] == ["cloudflared", "version"] else None
