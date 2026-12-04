"""One-time measurement: bisect uv releases for Windows Scripts/python.exe launcher behavior."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

RELEASES_API = "https://api.github.com/repos/astral-sh/uv/releases?per_page=100&page={page}"
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
WINDOWS_ASSET_RE = re.compile(r"^uv-x86_64-pc-windows-msvc\.zip$")
TINY_PKG = "cowsay==6.1"
PROBE_CODE = (
    "import os, sys; "
    "print(os.getpid(), os.getppid(), repr(sys.executable), repr(getattr(sys, '_base_executable', None)))"
)
MODES = ("tool_system", "tool_managed", "venv_system", "venv_managed")


def github_get_json(url: str) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "uv-windows-launcher-measurement/1",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_uv_releases() -> list[dict[str, Any]]:
    releases: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = github_get_json(RELEASES_API.format(page=page))
        if not batch:
            break
        for rel in batch:
            if rel.get("draft") or rel.get("prerelease"):
                continue
            tag = rel.get("tag_name", "")
            m = SEMVER_RE.match(tag)
            if not m:
                continue
            semver = tuple(int(g) for g in m.groups())
            asset_url = None
            asset_name = None
            for asset in rel.get("assets", []):
                name = asset.get("name", "")
                if WINDOWS_ASSET_RE.match(name):
                    asset_url = asset.get("browser_download_url")
                    asset_name = name
                    break
            if not asset_url:
                continue
            releases.append(
                {
                    "tag": tag,
                    "semver": semver,
                    "published_at": rel.get("published_at", ""),
                    "asset_name": asset_name,
                    "url": asset_url,
                }
            )
        if len(batch) < 100:
            break
        page += 1
    releases.sort(key=lambda r: r["semver"])
    return releases


def download_uv(release: dict[str, Any], dest_dir: Path) -> Path:
    archive = dest_dir / release["asset_name"]
    req = urllib.request.Request(release["url"], headers={"User-Agent": "uv-windows-launcher-measurement/1"})
    with urllib.request.urlopen(req, timeout=120) as resp, archive.open("wb") as out:
        shutil.copyfileobj(resp, out)
    extract_dir = dest_dir / "bin"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(extract_dir)
    matches = list(extract_dir.rglob("uv.exe"))
    if not matches:
        raise RuntimeError(f"uv.exe not found in {release['asset_name']} for {release['tag']}")
    return matches[0]


def clean_base_env() -> dict[str, str]:
    drop = {
        "UV_PYTHON_PREFERENCE",
        "UV_PYTHON_DOWNLOADS",
        "UV_TOOL_DIR",
        "UV_TOOL_BIN_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "UV_CACHE_DIR",
        "VIRTUAL_ENV",
        "PYTHONHOME",
        "PYTHONPATH",
    }
    return {k: v for k, v in os.environ.items() if k.upper() not in drop}


def inspect_python_exe(py_exe: Path) -> dict[str, Any]:
    size = py_exe.stat().st_size
    cfg_path = py_exe.parent.parent / "pyvenv.cfg"
    cfg_summary = {}
    if cfg_path.is_file():
        for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                cfg_summary[k.strip()] = v.strip()

    proc = subprocess.Popen(
        [str(py_exe), "-c", PROBE_CODE],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    popen_pid = proc.pid
    stdout, stderr = proc.communicate(timeout=30)
    if proc.returncode != 0:
        return {
            "kind": "PROBE_ERROR",
            "popen_pid": popen_pid,
            "returncode": proc.returncode,
            "stderr": stderr.strip()[:300],
            "size": size,
            "pyvenv_cfg": cfg_summary,
        }
    line = stdout.strip().splitlines()[-1]
    parts = line.split(" ", 2)
    child_pid = int(parts[0])
    child_ppid = int(parts[1])
    rest = parts[2] if len(parts) > 2 else ""
    kind = "REAL" if popen_pid == child_pid else "LAUNCHER"
    return {
        "kind": kind,
        "popen_pid": popen_pid,
        "child_pid": child_pid,
        "child_ppid": child_ppid,
        "ppid_matches_popen": child_ppid == popen_pid,
        "detail": rest,
        "size": size,
        "pyvenv_cfg": cfg_summary,
        "py_exe": str(py_exe),
    }


def run_mode(uv_exe: Path, mode: str, work_dir: Path) -> dict[str, Any]:
    mode_dir = work_dir / mode
    mode_dir.mkdir(parents=True, exist_ok=True)
    env = clean_base_env()
    env["UV_CACHE_DIR"] = str(work_dir / "uv-cache")
    if mode.endswith("_managed"):
        env["UV_PYTHON_PREFERENCE"] = "only-managed"
        env["UV_PYTHON_INSTALL_DIR"] = str(work_dir / "uv-pythons")
    else:
        env["UV_PYTHON_INSTALL_DIR"] = str(mode_dir / "empty-managed")

    note = ""
    if mode.startswith("tool_"):
        tool_dir = mode_dir / "tools"
        bin_dir = mode_dir / "bin"
        env["UV_TOOL_DIR"] = str(tool_dir)
        env["UV_TOOL_BIN_DIR"] = str(bin_dir)
        cmd = [str(uv_exe), "tool", "install", "--python", ">=3.10", TINY_PKG, "--force", "--refresh"]
        res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
        if res.returncode != 0 and "--refresh" in (res.stderr or ""):
            note = "no-refresh"
            cmd = [str(uv_exe), "tool", "install", "--python", ">=3.10", TINY_PKG, "--force"]
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
        if res.returncode != 0:
            return {
                "kind": "UNSUPPORTED_OR_FAIL",
                "returncode": res.returncode,
                "stderr": (res.stderr or res.stdout).strip().replace("\n", " | ")[:400],
            }
        candidates = [p for p in tool_dir.rglob("python.exe") if p.parent.name.lower() == "scripts"]
        if not candidates:
            return {"kind": "NO_PYTHON_EXE", "stderr": f"no Scripts/python.exe under {tool_dir}"}
        py_exe = candidates[0]
    else:
        venv_dir = mode_dir / "venv"
        cmd = [str(uv_exe), "venv", "--python", ">=3.10", str(venv_dir)]
        res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
        if res.returncode != 0 and mode == "venv_system":
            # Very early uv versions did not accept version specifiers like >=3.10 in `uv venv --python`.
            note = "fallback-default-python"
            cmd = [str(uv_exe), "venv", str(venv_dir)]
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
        if res.returncode != 0:
            return {
                "kind": "UNSUPPORTED_OR_FAIL",
                "returncode": res.returncode,
                "stderr": (res.stderr or res.stdout).strip().replace("\n", " | ")[:400],
            }
        py_exe = venv_dir / "Scripts" / "python.exe"
        if not py_exe.is_file():
            return {"kind": "NO_PYTHON_EXE", "stderr": f"missing {py_exe}"}

    info = inspect_python_exe(py_exe)
    if note:
        info["note"] = note
    if mode.endswith("_managed") and info["kind"] in {"REAL", "LAUNCHER"}:
        # Confirm it actually used a managed Python under UV_PYTHON_INSTALL_DIR (older uv ignores UV_PYTHON_PREFERENCE).
        managed_root = str(work_dir / "uv-pythons").lower()
        base_home = (info.get("pyvenv_cfg", {}).get("home") or "").lower()
        detail = (info.get("detail") or "").lower()
        if managed_root not in base_home and managed_root not in detail:
            info["kind"] = f"{info['kind']}_USED_SYSTEM"
    return info


def main() -> int:
    print(f"Host Python: {sys.executable} ({sys.version.splitlines()[0]})", flush=True)
    with tempfile.TemporaryDirectory(prefix="stdlib-venv-") as std_td:
        std_venv = Path(std_td) / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(std_venv)], check=True, timeout=60)
        std_info = inspect_python_exe(std_venv / "Scripts" / "python.exe")
        print(
            f"Control stdlib `python -m venv`: {std_info['kind']} "
            f"popen={std_info.get('popen_pid')} child={std_info.get('child_pid')} "
            f"ppid={std_info.get('child_ppid')} size={std_info.get('size')} detail={std_info.get('detail')}",
            flush=True,
        )
    releases = fetch_uv_releases()
    print(
        f"Fetched {len(releases)} stable Windows x64 uv releases: "
        f"{releases[0]['tag']} ({releases[0]['published_at']}) .. "
        f"{releases[-1]['tag']} ({releases[-1]['published_at']})",
        flush=True,
    )

    cache: dict[int, dict[str, Any]] = {}

    def probe(idx: int) -> dict[str, Any]:
        if idx in cache:
            return cache[idx]
        rel = releases[idx]
        print(f"\n=== Probing [{idx}] uv {rel['tag']} ({rel['published_at']}) ===", flush=True)
        with tempfile.TemporaryDirectory(prefix=f"uv-{rel['tag']}-") as td:
            td_path = Path(td)
            uv_exe = download_uv(rel, td_path)
            ver = subprocess.run([str(uv_exe), "--version"], capture_output=True, text=True, timeout=30)
            uv_ver_line = (ver.stdout or ver.stderr).strip()
            print(f"  uv --version: {uv_ver_line}", flush=True)
            results: dict[str, Any] = {"release": rel, "uv_version": uv_ver_line, "modes": {}}
            for mode in MODES:
                r = run_mode(uv_exe, mode, td_path / "work")
                results["modes"][mode] = r
                if r["kind"] in {"REAL", "LAUNCHER", "REAL_USED_SYSTEM", "LAUNCHER_USED_SYSTEM"}:
                    home = r.get("pyvenv_cfg", {}).get("home", "")
                    print(
                        f"  {mode:13s}: {r['kind']:20s} popen={r['popen_pid']} child={r['child_pid']} "
                        f"ppid={r['child_ppid']} size={r['size']} home={home} detail={r['detail']}"
                        + (f" note={r['note']}" if r.get("note") else ""),
                        flush=True,
                    )
                else:
                    print(f"  {mode:13s}: {r['kind']:20s} err={r.get('stderr', '')}", flush=True)
        cache[idx] = results
        return results

    # 1. Probe anchors: oldest, newest, and the first release of every (major, minor).
    anchor_indices = {0, len(releases) - 1}
    seen_minors: set[tuple[int, int]] = set()
    for i, rel in enumerate(releases):
        mm = (rel["semver"][0], rel["semver"][1])
        if mm not in seen_minors:
            seen_minors.add(mm)
            anchor_indices.add(i)
    sorted_anchors = sorted(anchor_indices)
    print(f"Probing {len(sorted_anchors)} anchor releases first...", flush=True)
    for idx in sorted_anchors:
        probe(idx)

    # 2. For every mode, bisect every transition across all probed indices until adjacent.
    for mode in MODES:
        print(f"\n--- Bisecting transitions for {mode} ---", flush=True)
        changed = True
        while changed:
            changed = False
            probed = sorted(cache.keys())
            for a, b in zip(probed, probed[1:]):
                ka = cache[a]["modes"][mode]["kind"]
                kb = cache[b]["modes"][mode]["kind"]
                if ka != kb and b - a > 1:
                    mid = (a + b) // 2
                    print(
                        f"  [{mode}] transition {releases[a]['tag']}({ka}) -> {releases[b]['tag']}({kb}); "
                        f"probing mid [{mid}] {releases[mid]['tag']}",
                        flush=True,
                    )
                    probe(mid)
                    changed = True
                    break

    # 3. Print final summary for each mode.
    print("\n================ FINAL SUMMARY ================", flush=True)
    probed = sorted(cache.keys())
    print(f"Total releases in range: {len(releases)} ({releases[0]['tag']} .. {releases[-1]['tag']})", flush=True)
    print(f"Total releases probed: {len(probed)}", flush=True)
    for mode in MODES:
        print(f"\nMode: {mode}", flush=True)
        transitions = []
        for a, b in zip(probed, probed[1:]):
            ka = cache[a]["modes"][mode]["kind"]
            kb = cache[b]["modes"][mode]["kind"]
            if ka != kb:
                transitions.append((a, ka, b, kb))
        if not transitions:
            k0 = cache[probed[0]]["modes"][mode]["kind"]
            print(
                f"  NO TRANSITION across all probed releases: {k0} from "
                f"{releases[probed[0]]['tag']} ({releases[probed[0]]['published_at']}) to "
                f"{releases[probed[-1]]['tag']} ({releases[probed[-1]]['published_at']})",
                flush=True,
            )
        else:
            for a, ka, b, kb in transitions:
                ra, rb = releases[a], releases[b]
                print(
                    f"  [{a}] {ra['tag']} ({ra['published_at']}) = {ka}  -->  "
                    f"[{b}] {rb['tag']} ({rb['published_at']}) = {kb} (gap={b - a})",
                    flush=True,
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
