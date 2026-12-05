"""Hosted Windows acceptance through the launcher installed by install.ps1."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import urllib.request

from email.parser import BytesParser
from zipfile import ZipFile

import psutil

from tests.e2e.test_model_hub_service_acceptance import (
    _CHAT_KEY,
    _CHAT_MODEL,
    _REPLY,
    _VIBEY_MODEL,
    _Service,
    _free_port,
    _route,
    _turn,
    _upstream,
)


class Install(_Service):
    def __init__(self, root, launcher, python):
        super().__init__(root, _free_port())
        self.launcher, self.tool_python = launcher, python
        self.avibe_home = Path(os.environ["USERPROFILE"]) / ".avibe"
        self.env.update(
            AVIBE_HOME=str(self.avibe_home), USERPROFILE=os.environ["USERPROFILE"], PYTHONIOENCODING="utf-8"
        )
        self.env.pop("PYTHONPATH", None)

    def invoke(self, argv, *, check=True, timeout=120):
        result = subprocess.run(
            argv, env=self.env, cwd=self.home, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout
        )
        if check and result.returncode:
            # No arbitrary stderr, which can contain source keys. Expose the known failure class.
            stderr = self.avibe_home / "runtime/ui_stderr.log"
            if stderr.is_file() and "refusing duplicate startup" in stderr.read_text(
                encoding="utf-8", errors="replace"
            ):
                raise AssertionError("Installed UI refused duplicate startup; no successful bind")
            raise AssertionError(f"{Path(argv[0]).name} exited {result.returncode}")
        return result

    def vibe(self, *args, **opts):
        return self.invoke([self.launcher, *args], **opts)

    def python(self, *args, **opts):
        return self.invoke([self.tool_python, *args], **opts)


def ready(service, version, deadline):
    while time.monotonic() < deadline:
        try:
            code, body = service.request("GET", "/ready", timeout=1)
            if (
                code == 200
                and body.get("ready") is True
                and service.request("GET", "/api/version", timeout=1)[1]["current"] == version
            ):
                with urllib.request.urlopen(service.origin + "/", timeout=1) as page:
                    assert page.status == 200 and b"<html" in page.read(65536).lower()
                return
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.25)
    raise AssertionError(f"No ready page serving {version} by deadline")


def masked_argv(argv, home):
    # CI logs are public. Keep only known program/role words, never arbitrary
    # values (including short secrets, JS snippets, URLs and option values).
    known = {'node.exe', 'conhost.exe', 'python.exe', 'pythonw.exe', 'vibe.exe',
             'node_modules', 'vibey', 'opencode', 'codex', 'avibe', 'show',
             'cli.js', 'index.js', 'server.js', 'vibe.log_sink', '-m', '-c',
             '--headless', '--stdio', 'serve', 'run'}
    root = str(home).replace('\\', '/').rstrip('/').casefold()
    safe = []
    for arg in argv:
        value = arg.replace('\\', '/').casefold()
        if value in known:
            safe.append(value)
        elif '/' in value and not value.startswith('-') and '://' not in value:
            prefix = '<home>' if value == root or value.startswith(root + '/') else '<path>'
            pieces = [p for p in value.split('/') if p in known]
            safe.append('/'.join([prefix, *pieces]))
        else:
            safe.append('<masked>')
    return safe


def owned(service):
    result = {}
    for proc in psutil.process_iter():
        try:
            if proc.environ().get('AVIBE_HOME') == str(service.avibe_home):
                result[(proc.pid, proc.create_time())] = proc
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return result


def lineage(proc, home):
    chain = []
    for parent in proc.parents():
        chain.append({'pid': parent.pid, 'name': parent.name(), 'birth': parent.create_time(),
                      'argv': masked_argv(parent.cmdline(), home)})
    return chain


def identities(service):
    runtime = service.avibe_home / "runtime"
    expected = {
        role: int((runtime / file).read_text().strip())
        for role, file in [("service", "vibe.pid"), ("ui", "vibe-ui.pid")]
    }
    # Exercise the shipping scanner rather than inferring its answer from the two files.
    program = (
        "import json; from vibe.device_cutover_processes import discover,recorded_pids; "
        "print(json.dumps(sorted((g.role,g.pid) for g in discover(retained=set(),recorded=recorded_pids()))))"
    )
    actual = json.loads(service.python("-c", program).stdout)
    assert sorted(map(tuple, actual)) == sorted(expected.items()), (actual, expected)
    ui = psutil.Process(expected["ui"])
    assert any(c.status == psutil.CONN_LISTEN and c.laddr.port == service.port for c in ui.net_connections("tcp"))
    lock = json.loads((runtime / "service.lock").read_text())
    assert lock["pid"] == expected["service"]
    print("Verified service lock, UI listener, pidfiles and home census:", actual, flush=True)
    return {role: (pid, psutil.Process(pid).create_time()) for role, pid in expected.items()}


def stopped(service, recorded):
    # Windows can retain the parent PID after exit. Observe the ancestry while
    # the service is alive; never attach this snapshot to a reused child PID.
    page_pid, page_born = recorded['ui']
    page = psutil.Process(page_pid)
    assert page.create_time() == page_born
    # Collect descendants independently of AVIBE_HOME; a child can sanitize its environment.
    tracked = {}
    for proc in page.children(recursive=True):
        try:
            chain = lineage(proc, service.avibe_home)
            assert any((a['pid'], a['birth']) == recorded['ui'] for a in chain), 'Unverified page ancestry'
            tracked[(proc.pid, proc.create_time())] = (proc, chain)
        except psutil.NoSuchProcess:
            continue
    assert page.is_running()
    before = {key: chain for key, (_, chain) in tracked.items()}
    service.vibe('stop')
    time.sleep(30)
    live = {key: proc for key, (proc, _) in tracked.items() if proc.is_running()}
    print('Processes remaining after stop (masked lineage):', flush=True)
    for (pid, born), proc in sorted((owned(service) | live).items()):
        if (pid, born) in recorded.values():
            continue  # Assert these independently of environ() below.
        try:
            parent = proc.parent()
            row = dict(pid=pid, name=proc.name(), ppid=proc.ppid(), parent=parent.name() if parent else 'gone',
                       create_time=born, argv=masked_argv(proc.cmdline(), service.avibe_home),
                       ancestors_before_stop=before.get((pid, born)))
        except psutil.NoSuchProcess:
            continue
        print(json.dumps(row, ensure_ascii=True), flush=True)
    assert not live, f'Recorded page descendants still alive: {sorted(live)}'
    print('Survivors: none (recorded page descendants)', flush=True)
    for role, (pid, born) in recorded.items():
        try:
            still_same = psutil.Process(pid).create_time() == born
        except psutil.NoSuchProcess:
            still_same = False
        assert not still_same, f'{role} PID {pid} from before stop is still live'
    probe = 'import json; from vibe.runtime import service_instance_lock_available as probe; print(json.dumps(probe()))'
    free, holder = json.loads(service.python('-c', probe).stdout)
    assert free or (isinstance(holder, int) and holder > 0 and not psutil.pid_exists(holder)), f'Service lock not free: {holder}'
    assert not any(c.status == psutil.CONN_LISTEN and c.laddr.port == service.port
                   for c in psutil.net_connections('tcp')), f'Port {service.port} still has a listener'
    print('Stop verified: recorded generations gone, service lock released or stale, no listener.', flush=True)


def main():
    parser = argparse.ArgumentParser()
    for key in ("launcher", "python", "wheel", "managed-dir"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    if os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("Disposable GitHub Windows runner only")
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"], ignore_cleanup_errors=True) as root:
        s = Install(Path(root), args.launcher.resolve(), args.python.resolve())
        s.seed_config()
        initial = s.vibe("version").stdout.strip().split()[-1]
        with ZipFile(args.wheel) as archive:
            metadata, = [name for name in archive.namelist() if name.count('/') == 1 and name.endswith('.dist-info/METADATA')]
            expected = BytesParser().parsebytes(archive.read(metadata))['Version']
        assert expected and initial == expected, f'Installed version {initial!r} differs from wheel version {expected!r}'
        base = Path(json.loads(s.python('-I', '-c', 'import json, sys; print(json.dumps(sys._base_executable))').stdout))
        assert base.is_absolute() and base.is_file(), 'Installed environment did not identify its base interpreter'
        kind = 'uv-managed' if base.resolve().is_relative_to(args.managed_dir.resolve()) else 'machine'
        print(f'Installed version matches verified wheel: {initial}; uv selected {kind} Python', flush=True)
        deadline = time.monotonic() + 30
        s.vibe("start", "--no-open-browser", timeout=30)
        ready(s, initial, deadline)
        recorded = identities(s)
        # A truly different direct entry must refuse even if its argv names the same UI entry.
        duplicate = s.python(
            "-c",
            "from vibe.ui_server import run_ui_server; import sys; run_ui_server(sys.argv[1], int(sys.argv[2]))",
            "127.0.0.1",
            str(s.port),
            check=False,
            timeout=10,
        )
        assert duplicate.returncode and "refusing duplicate startup" in duplicate.stderr
        s.seed_packaged_archive()
        with _upstream(protocol="openai_chat", models=[_CHAT_MODEL], required_api_key=_CHAT_KEY) as chat:
            s.ok("POST", "/api/models/runtime/start", timeout=600)
            source = s.ok(
                "POST",
                "/api/models/sources",
                {
                    "kind": "api_key",
                    "vendor": "custom",
                    "display_name": "Acceptance Chat",
                    "base_url": f"{chat.url}/v1",
                    "key": _CHAT_KEY,
                    "protocol": "openai_chat",
                },
                timeout=120,
            )["source"]
            _route(s, "vibey", _VIBEY_MODEL, source["id"], _CHAT_MODEL)
            turn = _turn(s, "vibey")
            assert turn["status"] == "succeeded" and _REPLY in (turn.get("result_text") or "")
            assert any(r["path"] == "/v1/chat/completions" for r in chat.requests())
        stopped(s, recorded)
        deadline = time.monotonic() + 30
        s.vibe("restart")
        ready(s, initial, deadline)
        recorded = identities(s)
        assert s.vibe("version").stdout.strip().endswith(" " + initial)
        print("Restart ready; installed and served version:", initial, flush=True)
        stopped(s, recorded)
        s.close()


if __name__ == "__main__":
    main()
