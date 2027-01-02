#!/usr/bin/env python3
"""Capture the real Windows Cua Driver metadata from an ordinary-user process.

The caller owns the disposable ordinary-profile fixture and passes this script
an already source-built production executable. This script never creates a
user, changes policy, starts a desktop app, or edits a checked-in snapshot.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any


TARGET = "x86_64-pc-windows-msvc"
VERSION = "0.31.0"


def digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def decode_utf8(data: bytes, label: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"{label} was not valid UTF-8") from exc


def run_finite(binary: Path, args: list[str], *, timeout: int) -> tuple[bytes, bytes]:
    completed = subprocess.run(
        [str(binary), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=timeout,
    )
    if completed.returncode != 0:
        stderr = decode_utf8(completed.stderr, "driver stderr")
        raise RuntimeError(
            f"{binary.name} {' '.join(args)} failed with exit {completed.returncode}: {stderr}"
        )
    return completed.stdout, completed.stderr


def run_tools_list(binary: Path, *, timeout: int) -> tuple[dict[str, Any], bytes, bytes]:
    # Windows direct MCP owns the runtime in this process. The request is
    # metadata-only; no tool call, desktop discovery, or input is performed.
    requests = b"\n".join(
        [
            b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
            b'{"jsonrpc":"2.0","method":"notifications/initialized"}',
            b'{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}',
        ]
    ) + b"\n"
    env = os.environ.copy()
    env.update(
        {
            "CUA_DRIVER_MCP_ENVELOPES": "0",
            "CUA_DRIVER_PERMISSION_MODE": "standard",
            "CUA_DRIVER_RS_TELEMETRY_ENABLED": "false",
            "CUA_DRIVER_RS_UPDATE_CHECK": "false",
        }
    )
    with tempfile.TemporaryDirectory(prefix="avibe-cua-driver-state-") as state:
        state_path = Path(state)
        env.update(
            {
                "HOME": str(state_path),
                "USERPROFILE": str(state_path),
                "APPDATA": str(state_path / "AppData" / "Roaming"),
                "LOCALAPPDATA": str(state_path / "AppData" / "Local"),
                "CUA_DRIVER_RS_HOME": str(state_path),
                "CUA_DRIVER_TELEMETRY_HOME": str(state_path / "telemetry"),
                "XDG_CONFIG_HOME": str(state_path / "config"),
                "XDG_STATE_HOME": str(state_path / "state"),
                "XDG_CACHE_HOME": str(state_path / "cache"),
            }
        )
        completed = subprocess.run(
            [str(binary), "mcp", "--direct"],
            input=requests,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
            timeout=timeout,
        )
    stdout_text = decode_utf8(completed.stdout, "tools/list stdout")
    stderr_text = decode_utf8(completed.stderr, "tools/list stderr")
    if completed.returncode != 0:
        raise RuntimeError(
            f"direct MCP failed with exit {completed.returncode}: {stderr_text}"
        )
    responses: list[dict[str, Any]] = []
    for line in stdout_text.splitlines():
        if line.strip():
            value = json.loads(line)
            if isinstance(value, dict):
                responses.append(value)
    response = next((value for value in responses if value.get("id") == 2), None)
    if response is None:
        raise RuntimeError("direct MCP did not return the tools/list response")
    result = response.get("result")
    tools = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(tools, list) or not tools:
        raise RuntimeError("tools/list did not return a non-empty tools array")
    names = [tool.get("name") for tool in tools if isinstance(tool, dict)]
    if len(names) != len(tools) or any(not isinstance(name, str) or not name for name in names):
        raise RuntimeError("tools/list contains a malformed tool definition")
    if len(set(names)) != len(names):
        raise RuntimeError("tools/list contains duplicate tool names")
    return response, completed.stdout, completed.stderr


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--args-json", type=Path)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--source-commit")
    parser.add_argument("--patch-0001-sha256")
    parser.add_argument("--patch-0002-sha256")
    parser.add_argument("--patch-0007-sha256")
    parser.add_argument("--patch-0010-sha256")
    parser.add_argument("--patch-0013-sha256")
    parser.add_argument("--desktop-control-policy", type=Path)
    parser.add_argument("--desktop-control-snapshot", type=Path)
    args = parser.parse_args(argv)
    if args.args_json is not None:
        raw = json.loads(args.args_json.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise RuntimeError("--args-json must contain a JSON object")
        path_keys = {
            "binary",
            "output_dir",
            "desktop_control_policy",
            "desktop_control_snapshot",
        }
        for key, value in raw.items():
            if not hasattr(args, key) or key == "args_json":
                raise RuntimeError(f"unknown capture argument in --args-json: {key!r}")
            if getattr(args, key) is None and value is not None:
                setattr(args, key, Path(value) if key in path_keys else str(value))
    missing = [
        flag
        for attr, flag in (
            ("binary", "--binary"),
            ("output_dir", "--output-dir"),
            ("source_commit", "--source-commit"),
            ("patch_0001_sha256", "--patch-0001-sha256"),
            ("patch_0002_sha256", "--patch-0002-sha256"),
        )
        if not getattr(args, attr)
    ]
    if missing:
        parser.error(f"the following arguments are required: {', '.join(missing)}")
    return args


def main() -> None:
    args = parse_args()

    if os.name != "nt" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Windows Cua Driver metadata capture requires a hosted Windows job")
    if not args.binary.is_file() or args.binary.is_symlink():
        raise RuntimeError("production Cua Driver executable is missing or not regular")
    if args.binary.suffix.lower() != ".exe":
        raise RuntimeError("production Cua Driver executable must have an .exe suffix")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    version_raw, version_stderr = run_finite(args.binary, ["--version"], timeout=30)
    version = decode_utf8(version_raw, "driver version").strip()
    if version != f"cua-driver {VERSION}":
        raise RuntimeError(f"unexpected production Cua Driver version: {version!r}")
    (args.output_dir / "version.txt").write_bytes(version_raw)
    (args.output_dir / "version.stderr").write_bytes(version_stderr)

    docs_raw, docs_stderr = run_finite(
        args.binary, ["dump-docs", "--type", "mcp"], timeout=60
    )
    docs = json.loads(decode_utf8(docs_raw, "dump-docs output"))
    if not isinstance(docs, dict) or not isinstance(docs.get("tools"), list):
        raise RuntimeError("dump-docs did not return a tools array")
    (args.output_dir / "dump-docs.raw.json").write_bytes(docs_raw)
    (args.output_dir / "dump-docs.stderr").write_bytes(docs_stderr)
    write_json(args.output_dir / "dump-docs.json", docs)

    tools_list, tools_raw, tools_stderr = run_tools_list(args.binary, timeout=120)
    (args.output_dir / "tools-list.raw.jsonl").write_bytes(tools_raw)
    (args.output_dir / "tools-list.stderr").write_bytes(tools_stderr)
    write_json(args.output_dir / "tools-list.json", tools_list)

    desktop_control_verified = False
    desktop_control_fields: dict[str, Any] = {}
    if args.desktop_control_policy is not None or args.desktop_control_snapshot is not None:
        if args.desktop_control_policy is None or args.desktop_control_snapshot is None:
            raise RuntimeError(
                "both --desktop-control-policy and --desktop-control-snapshot are required"
            )
        with tempfile.TemporaryDirectory(prefix="avibe-cua-win-dc-capture-") as dc_state:
            dc_base = Path(dc_state)
            dc_env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("CUA_DRIVER_")
            }
            dc_env.update(
                {
                    "HOME": str(dc_base),
                    "USERPROFILE": str(dc_base),
                    "AVIBE_HOME": str(dc_base / "avibe"),
                    "CUA_DRIVER_RS_HOME": str(dc_base / "avibe"),
                    "CUA_DRIVER_RS_TELEMETRY_ENABLED": "false",
                    "CUA_DRIVER_RS_UPDATE_CHECK": "false",
                    "CUA_DRIVER_EMBEDDED": "1",
                    "CUA_DRIVER_MANAGED_POLICY_FILE": str(args.desktop_control_policy),
                    "AVIBE_WINDOWS_DESKTOP_CONTROL_POLICY": str(
                        dc_base / "unused-desktop-policy.json"
                    ),
                }
            )
            completed = subprocess.run(
                [str(args.binary), "dump-docs", "--type", "mcp-wire"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=dc_env,
                check=False,
                timeout=60,
            )
            if completed.returncode != 0:
                stderr = decode_utf8(completed.stderr, "desktop-control mcp-wire stderr")
                raise RuntimeError(
                    f"desktop-control dump-docs --type mcp-wire failed with exit {completed.returncode}: {stderr}"
                )
            wire_raw_path = args.output_dir / "desktop-control-wire.raw.json"
            wire_raw_path.write_bytes(completed.stdout)
            wire = json.loads(decode_utf8(completed.stdout, "desktop-control mcp-wire stdout"))
            actual_tools = wire.get("tools")
            expected_tools = json.loads(
                args.desktop_control_snapshot.read_text(encoding="utf-8")
            )["tools"]
            if not isinstance(actual_tools, list):
                raise RuntimeError("desktop-control mcp-wire did not return a tools array")
            by_name = {tool["name"]: tool for tool in actual_tools if isinstance(tool, dict) and "name" in tool}
            if (
                len(by_name) != len(actual_tools)
                or len(by_name) != len(expected_tools)
                or any(by_name.get(tool["name"]) != tool for tool in expected_tools)
            ):
                raise RuntimeError(
                    "Windows desktop-control mcp-wire metadata does not match the pinned snapshot"
                )
            desktop_control_verified = True
            desktop_control_fields = {
                "desktop_control_policy_sha256": digest(args.desktop_control_policy),
                "desktop_control_snapshot_sha256": digest(args.desktop_control_snapshot),
                "desktop_control_wire_sha256": digest(wire_raw_path),
            }

    evidence = {
        "schema_version": 1,
        "target": TARGET,
        "driver_version": VERSION,
        "binary_sha256": digest(args.binary),
        "source_commit": args.source_commit,
        "patch_0001_sha256": args.patch_0001_sha256,
        "patch_0002_sha256": args.patch_0002_sha256,
        **({"patch_0007_sha256": args.patch_0007_sha256} if args.patch_0007_sha256 else {}),
        **({"patch_0010_sha256": args.patch_0010_sha256} if args.patch_0010_sha256 else {}),
        **({"patch_0013_sha256": args.patch_0013_sha256} if args.patch_0013_sha256 else {}),
        "tools_list_sha256": digest(args.output_dir / "tools-list.raw.jsonl"),
        "dump_docs_sha256": digest(args.output_dir / "dump-docs.raw.json"),
        "tool_count": len(tools_list["result"]["tools"]),
        "tool_names": [tool["name"] for tool in tools_list["result"]["tools"]],
        "desktop_control_wire_verified": desktop_control_verified,
        **desktop_control_fields,
        "capture_commands": {
            "version": [args.binary.name, "--version"],
            "dump_docs": [args.binary.name, "dump-docs", "--type", "mcp"],
            "tools_list": [args.binary.name, "mcp", "--direct"],
        },
        "ordinary_profile": True,
        "desktop_actions": False,
        "snapshot_edited_by_capture": False,
    }
    write_json(args.output_dir / "capture.json", evidence)


if __name__ == "__main__":
    main()
