"""Hosted Linux Playwright wrapper for Row (4): Browser & Phone Web View against a published release wheel.

Pops `GITHUB_TOKEN`/`GH_TOKEN` before any subprocess runs, verifies the exact
published wheel SHA256 against `SHA256SUMS.txt` on the requested release tag,
installs the wheel into an isolated venv, boots its `vibe` server on an isolated
`AVIBE_HOME` (distinct from `$HOME/.avibe`), verifies `/ready` and `/api/version`,
and runs `scripts/verify_desktop_browser_and_phone.mjs` (zero screenshots,
closed-field JSON evidence only).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any
import urllib.request

try:
    from scripts import smoke_desktop_first_open_attach as attach
except ImportError:  # pragma: no cover - direct invocation from scripts/
    import smoke_desktop_first_open_attach as attach  # type: ignore[no-redef]

REPO_ROOT = Path(__file__).resolve().parents[1]
VERIFIER_SCRIPT = REPO_ROOT / "scripts/verify_desktop_browser_and_phone.mjs"
RESULT_FILENAME = "desktop-browser-phone.json"


def _local_json(path: str, timeout: float = 2.0) -> dict[str, Any]:
    with urllib.request.urlopen(f"http://127.0.0.1:{attach.PORT}{path}", timeout=timeout) as resp:
        data = json.loads(resp.read())
        return data if isinstance(data, dict) else {}


def _wait_ready_and_version(expected_version: str, timeout: float = 90.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            ready = _local_json("/ready")
            if ready.get("ready") is True:
                ver = _local_json("/api/version")
                if ver.get("current") == expected_version:
                    return ver
        except Exception:
            pass
        time.sleep(1.0)
    raise RuntimeError(f"Timed out waiting for published wheel {expected_version} /ready")


def main() -> int:
    # Pop GitHub tokens immediately so no subprocess (uv, vibe, node, Chromium, WebKit) inherits them.
    api_token = (os.environ.pop("GITHUB_TOKEN", "") or "").strip()
    os.environ.pop("GH_TOKEN", None)

    temp = Path(os.environ.get("RUNNER_TEMP", "/tmp")).resolve()
    output_path = temp / RESULT_FILENAME
    tag = (os.environ.get("RELEASE_TAG") or "").strip()
    event = os.environ.get("GITHUB_EVENT_NAME", "")

    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or os.environ.get("GITHUB_REPOSITORY") != attach.REPO
    ):
        raise SystemExit("Must run on GitHub-hosted runner in avibe-bot/avibe")

    desktop_version, package_version = attach.validate_release_tag(tag, event)

    try:
        with TemporaryDirectory(prefix="avibe-browser-phone-", dir=temp) as td:
            root = Path(td)
            dl_dir = root / "dl"
            dl_dir.mkdir()
            wheel = attach.verified_wheel(tag, package_version, dl_dir, token=api_token)

            venv_dir = root / "venv"
            subprocess.run(["uv", "venv", "--python", "3.12", str(venv_dir)], check=True, timeout=120)
            venv_python = venv_dir / "bin/python"
            subprocess.run(
                ["uv", "pip", "install", "--python", str(venv_python), str(wheel)],
                check=True,
                timeout=300,
            )

            iso_home = root / "iso-home"
            iso_avibe = root / "iso-avibe-home"
            iso_tmp = root / "t"
            (iso_avibe / "config").mkdir(parents=True)
            iso_home.mkdir(parents=True)
            iso_tmp.mkdir(parents=True)
            (iso_avibe / "config/config.json").write_text(
                json.dumps(
                    {
                        "setup_completed": True,
                        "platforms": {"enabled": [], "primary": "avibe"},
                        "ui": {"setup_host": "127.0.0.1", "setup_port": attach.PORT},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            base_env = {k: v for k, v in os.environ.items() if k not in {"GITHUB_TOKEN", "GH_TOKEN"}}
            vibe_env = {
                **base_env,
                "HOME": str(iso_home),
                "AVIBE_HOME": str(iso_avibe),
                "TMPDIR": str(iso_tmp),
                "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0",
                "VIBE_SHOW_RUNTIME_OFFLINE": "1",
                "VIBE_MODEL_HUB_ENGINE_OFFLINE": "1",
                "VIBE_TMUX_OFFLINE": "1",
                "VIBE_GIT_OFFLINE": "1",
                "AVIBE_MODELS_DEV_URL": "http://127.0.0.1:1/disabled",
                "AVIBE_BACKEND_MODEL_CATALOG_URL": "http://127.0.0.1:1/disabled",
                "AVIBE_UPDATE_METADATA_URL": "http://127.0.0.1:1/disabled",
                "AVIBE_RELEASE_INDEX_URL": "http://127.0.0.1:1/disabled",
            }

            started = False
            try:
                subprocess.run(
                    [str(venv_python), "-m", "vibe", "start", "--no-open-browser"],
                    cwd=root,
                    env=vibe_env,
                    check=True,
                    timeout=120,
                )
                started = True
                _wait_ready_and_version(package_version, timeout=90.0)

                node_env = {
                    **vibe_env,
                    "AVIBE_BASE_URL": f"http://127.0.0.1:{attach.PORT}",
                    "AVIBE_REPO_ROOT": str(REPO_ROOT),
                    "VERIFY_OUTPUT_PATH": str(output_path),
                    "RELEASE_TAG": tag,
                    "EXPECTED_PACKAGE_VERSION": package_version,
                }
                res = subprocess.run(
                    ["node", str(VERIFIER_SCRIPT)],
                    cwd=REPO_ROOT,
                    env=node_env,
                    check=False,
                    timeout=240,
                )
                if not output_path.is_file():
                    fallback = {
                        "condition": "row4_browser_and_phone_web_view",
                        "release_tag": tag,
                        "desktop_version": desktop_version,
                        "expected_package_version": package_version,
                        "status": "fail",
                        "failure_reason": f"verifier_exit_{res.returncode}_no_output",
                    }
                    output_path.write_text(json.dumps(fallback, indent=2) + "\n", encoding="utf-8")
                    return 1
                return res.returncode
            finally:
                if started:
                    subprocess.run(
                        [str(venv_python), "-m", "vibe", "stop"],
                        cwd=root,
                        env=vibe_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=60,
                        check=False,
                    )
    except Exception as exc:
        if not output_path.is_file():
            fallback = {
                "condition": "row4_browser_and_phone_web_view",
                "release_tag": tag,
                "desktop_version": desktop_version,
                "expected_package_version": package_version,
                "status": "fail",
                "failure_reason": f"unhandled_{type(exc).__name__}",
            }
            output_path.write_text(json.dumps(fallback, indent=2) + "\n", encoding="utf-8")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
