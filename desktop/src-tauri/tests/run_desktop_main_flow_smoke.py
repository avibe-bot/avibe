"""Run desktop_main_flow_smoke (DSMOKE-001..004) in a disposable isolated root.

Works on both hosted macOS (WKWebView) and hosted Windows (WebView2):
- Redirects all user/app/WebView2 state directories into a temporary root.
- Keeps no persistent state, touches no OS keychain/clipboard, installs nothing.
- Verifies all 8 named cases (DSMOKE-001..004 + -neg controls) appeared and
  reported ok=True alongside exit code 0.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

REQUIRED_CASE_IDS: tuple[str, ...] = (
    "DSMOKE-001-neg",
    "DSMOKE-001",
    "DSMOKE-002-neg",
    "DSMOKE-002",
    "DSMOKE-003-neg",
    "DSMOKE-003",
    "DSMOKE-004-neg",
    "DSMOKE-004",
)

_WINDOWS_SYSTEM_KEYS = (
    "PATH",
    "Path",
    "PATHEXT",
    "SYSTEMROOT",
    "SystemRoot",
    "WINDIR",
    "windir",
    "COMSPEC",
    "ComSpec",
    "PROGRAMFILES",
    "ProgramFiles",
    "PROGRAMFILES(X86)",
    "ProgramFiles(x86)",
    "COMMONPROGRAMFILES",
    "CommonProgramFiles",
    "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "COMPUTERNAME",
    "SYSTEMDRIVE",
    "SystemDrive",
)

_POSIX_SYSTEM_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "__CF_USER_TEXT_ENCODING",
)


def build_isolated_env(root: Path, fixtures: Path, *, is_windows: bool | None = None) -> dict[str, str]:
    windows = (sys.platform == "win32") if is_windows is None else is_windows
    keep_keys = _WINDOWS_SYSTEM_KEYS if windows else _POSIX_SYSTEM_KEYS
    env = {key: os.environ[key] for key in keep_keys if key in os.environ}

    subdirs = {
        "HOME": "home",
        "USERPROFILE": "home",
        "XDG_CONFIG_HOME": "config",
        "XDG_CACHE_HOME": "cache",
        "XDG_DATA_HOME": "data",
        "APPDATA": "appdata",
        "LOCALAPPDATA": "localappdata",
        "TMPDIR": "tmp",
        "TMP": "tmp",
        "TEMP": "tmp",
        "AVIBE_HOME": "avibe-home",
        "AVIBE_COMPUTER_USE_STATE_DIR": "native-state",
        "WEBVIEW2_USER_DATA_FOLDER": "webview2",
    }
    for key, name in subdirs.items():
        path = root / name
        path.mkdir(parents=True, exist_ok=True)
        env[key] = str(path)

    env["AVIBE_DSMOKE_ROOT"] = str(root)
    env["AVIBE_DSMOKE_UPDATER_FIXTURES"] = str(fixtures.resolve())
    return env


def verify_smoke_output(output: str, returncode: int) -> tuple[bool, list[str], dict[str, dict]]:
    results: dict[str, dict] = {}
    summary_all_ok: bool | None = None
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        case_id = payload.get("id")
        if isinstance(case_id, str) and case_id in REQUIRED_CASE_IDS:
            results[case_id] = payload
        elif payload.get("event") == "summary" and isinstance(payload.get("all_ok"), bool):
            summary_all_ok = payload["all_ok"]

    errors: list[str] = []
    if returncode != 0:
        errors.append(f"process exited with code {returncode}")
    for case_id in REQUIRED_CASE_IDS:
        record = results.get(case_id)
        if record is None:
            errors.append(f"missing required case result: {case_id}")
        elif record.get("ok") is not True:
            errors.append(f"case {case_id} failed: {record.get('detail')}")
    if summary_all_ok is not True:
        errors.append(f"missing or non-true summary event (all_ok={summary_all_ok!r})")
    return len(errors) == 0, errors, results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--fixtures", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()

    root = Path(tempfile.mkdtemp(prefix="avibe-dsmoke-"))
    try:
        env = build_isolated_env(root, args.fixtures)
        args.log.parent.mkdir(parents=True, exist_ok=True)
        with args.log.open("w", encoding="utf-8") as log:
            log.write(f"dsmoke root: {root}\n")
            log.flush()
            try:
                completed = subprocess.run(
                    [str(args.executable.resolve())],
                    env=env,
                    cwd=root,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=args.timeout,
                    check=False,
                )
                returncode = completed.returncode
            except subprocess.TimeoutExpired:
                log.write(f"dsmoke timed out after {args.timeout} seconds\n")
                returncode = 124

        output = args.log.read_text(encoding="utf-8", errors="replace")
        print(output, end="")
        passed, errors, _ = verify_smoke_output(output, returncode)
        if not passed:
            for err in errors:
                print(f"DSMOKE GATE FAILED: {err}", file=sys.stderr)
            return 1
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
