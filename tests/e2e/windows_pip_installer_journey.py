"""One-shot diagnostics for disposable hosted Windows runners. Never run on an owner machine."""
from __future__ import annotations

import json
import ntpath
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time

import psutil

from tests.e2e import windows_install_observation as obs
from tests.e2e.test_model_hub_service_acceptance import _Service, _free_port, _install_argv

ROOT = Path(__file__).resolve().parents[2]
TARGET = '3.2.12.post2'
INSTALL = 'irm https://avibe.bot/install.ps1 | iex'
OLD = Path(sys.executable).parent / 'Scripts/vibe.exe'
PACKAGE = Path(sysconfig.get_path('purelib')) / 'vibe'
REGISTRY_PATH = "$env:Path = @([Environment]::GetEnvironmentVariable('Path','Machine'),[Environment]::GetEnvironmentVariable('Path','User')) -join ';'\n"
# Log text is not trusted. Only source vocabulary, known filenames, short numbers and
# punctuation can cross the diagnostic boundary. Never print an arbitrary path or argv.
WORD = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
VOCAB = set('Traceback most recent call last ModuleNotFoundError ImportError PermissionError FileNotFoundError WinError OSError INFO WARNING ERROR CRITICAL FATAL pathlib asyncio runpy site packages sitecustomize python exe lock stderr log DLL module named refused unavailable timed out reset listening failed started stopped script sharing violation denied installed skipping successfully uninstalled avibe version scheduled'.lower().split())
for filename in ('vibe/restart_supervisor.py', 'vibe/runtime.py', 'vibe/cli.py', 'main.py', 'storage/lock.py'):
    VOCAB.update(w.lower() for w in WORD.findall((ROOT / filename).read_text(encoding='utf-8')))
SECRET = re.compile(r'(?i)\b(?:bearer|cookie|authorization|password|passphrase|credential|mnemonic|secret|api[_-]?key|access[_-]?token)\b')


def emit(**row):
    print('installer-journey ' + json.dumps(row, ensure_ascii=True), flush=True)


def clean(text):
    if SECRET.search(text):
        return '<sensitive line omitted>'
    text = re.sub(r'\x1b\[[0-9;]*[A-Za-z]|https?://[^\s]+', ' ', text)
    text = re.sub(r'''["']([A-Za-z]:[\\/][^"']+)["']''', lambda m: ntpath.basename(m[1]), text)
    text = re.sub(r'''(?:[A-Za-z]:[\\/]|\\\\|/)[^\s"'|,;)]+''', lambda m: ntpath.basename(m[0]), text)
    return re.sub(r'[A-Za-z0-9_]+', lambda m: m[0] if m[0].lower() in VOCAB or re.fullmatch(r'\d{1,6}', m[0]) else '~', text)[:420]


def project(data):
    if isinstance(data, dict):
        return {k: project(v) for k, v in data.items() if re.fullmatch('[a-z][a-z_0-9]{0,55}', k)
                and k.lower() in VOCAB and not re.search('token|secret|key|url|env|cookie|password|instance_id|command', k, re.I)}
    if isinstance(data, list):
        return [project(v) for v in data[:50]]
    return clean(data) if isinstance(data, str) else data


def execute(service, args, *, env=None, timeout=150):
    try:
        return subprocess.run(args, cwd=service.home, env=env or service.env, text=True, encoding='utf-8', errors='replace',
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess([], 124, 'command timed out')
    except OSError as exc:
        return subprocess.CompletedProcess([], 127, f'{type(exc).__name__} {exc.errno}')


def shell(service, code, **opts):
    return execute(service, [shutil.which('pwsh'), '-NoProfile', '-NonInteractive', '-Command', code], **opts)


def label(service, path):
    return ('pip' if path == OLD else 'installer' if path == service.home / '.local/bin/vibe.exe' else 'other' if path else 'absent')


def require(condition, stage):
    if not condition:
        emit(stopped_at=stage)
        raise RuntimeError(stage)


def command(service, exe, verb):
    r = execute(service, [str(exe), verb]); emit(command=verb, launcher=label(service, exe), exit=r.returncode,
                                                tail=[clean(s) for s in r.stdout.splitlines()[-8:]])
    return r.returncode


def install(service, wheel):
    # Resolve the winner and the effective PATH inside the shell that actually installed it.
    suffix = "\nWrite-Output ('winner=' + (Get-Command vibe -CommandType Application).Source)\nWrite-Output ('effective-path=' + $env:Path)"
    r = shell(service, INSTALL + suffix, env=dict(service.env, AVIBE_INSTALL_PACKAGE_SPEC=str(wheel)), timeout=350)
    win = re.search(r'^winner=(.+)$', r.stdout, re.M); effective = re.search(r'^effective-path=(.+)$', r.stdout, re.M)
    path = Path(win[1].strip()) if win else None
    emit(command=INSTALL, wheel=wheel.name, exit=r.returncode, winner=label(service, path))
    require(r.returncode == 0 and label(service, path) == 'installer' and effective, 'installer or launcher resolution')
    service.env['PATH'] = effective[1].strip()  # private, not output
    return path


def registry_start(service):
    r = shell(service, REGISTRY_PATH + r'''
$apps = @(Get-Command vibe -All -CommandType Application -ErrorAction SilentlyContinue)
foreach ($a in $apps) { Write-Output ('candidate=' + $a.Source) }
if (!$apps.Count) { exit 127 }
vibe version
$ver = $LASTEXITCODE
Write-Output ('version-exit=' + $ver)
if ($ver) { exit $ver }
vibe start
exit $LASTEXITCODE
''')
    paths = [Path(p.strip()) for p in re.findall(r'^candidate=(.+)$', r.stdout, re.M)]
    ver = re.search(r'^avibe-os ([\w.]+)\s*$', r.stdout, re.M)
    emit(command='registry PATH: vibe version, vibe start', candidates=[label(service, p) for p in paths],
         version=ver[1] if ver else None, exit=r.returncode, tail=[clean(s) for s in r.stdout.splitlines()[-4:] if not s.startswith('candidate=')])
    require(r.returncode == 0 and ver and ver[1] == TARGET, 'registry-shell version/start')


def generations(service):
    result = {}
    for name in ('vibe.pid', 'vibe-ui.pid'):
        try:
            pid = int((service.avibe_home / 'runtime' / name).read_text().strip())
            if service._runs_here(pid):
                result[name] = [pid, psutil.Process(pid).create_time()]
        except (OSError, ValueError, psutil.Error):
            pass
    return result


def marker(service):
    p = service.avibe_home / 'journey-marker.txt'
    return p.is_file() and p.read_bytes() == b'kept across restart\n'


def poll(service, version, *, old=None, stage):
    start = time.monotonic(); deadline = start + 180
    while True:
        gens = generations(service); ready = False; served = None
        try:
            rc, body = service.request('GET', '/ready', timeout=1)
            ready = rc == 200 and body.get('ready') is True
            if ready:
                rc, body = service.request('GET', '/api/version', timeout=2)
                served = body.get('current') if rc == 200 else None
        except (OSError, AttributeError, ValueError):
            pass
        seconds = time.monotonic() - start
        replaced = old is None or (gens.keys() == old.keys() and all(gens[k] != old[k] for k in old))
        good = ready and served == version and replaced and len(gens) == 2
        if good or time.monotonic() >= deadline:
            emit(stage=stage, elapsed=round(seconds, 2), ready=ready, served=served, generations=gens,
                 target_generation_ready=good, marker=marker(service)); return good, gens
        tick = start + (int(seconds // 5) + 1) * 5
        time.sleep(max(0, min(tick, deadline) - time.monotonic()))


def processes(service, *, report):
    roots = obs.path_roots(PACKAGE, service.home); blockers = []; unknown = []
    for proc in psutil.process_iter(['name', 'ppid', 'create_time', 'cwd'], ad_value=None):
        info = proc.info; name = obs.name_label(info['name']); cwd = obs.cwd_label(info['cwd'], roots)
        if cwd in obs.PACKAGE_CWDS:
            blockers.append(proc.pid)
        if name not in ('python.exe', 'pythonw.exe', 'vibe.exe') and cwd not in obs.PACKAGE_CWDS:
            continue
        if not info['cwd']:
            unknown.append(proc.pid)
        if report:
            try:
                argv = _install_argv(proc.cmdline()); parents = [[p.pid, obs.name_label(p.name())] for p in proc.parents()]
                exe = proc.exe(); origin = 'pip interpreter' if Path(exe) == Path(sys.executable) else label(service, Path(exe))
            except (psutil.Error, OSError):
                argv = parents = origin = 'unreadable'
            emit(proc=proc.pid, ppid=info['ppid'], birth=info['create_time'], exe=name, origin=origin, parents=parents, argv=argv, cwd=cwd)
    return blockers, unknown


def wait_empty(service):
    start = time.monotonic()
    while True:
        blockers, unknown = processes(service, report=False)
        if not (blockers or unknown) or time.monotonic() - start >= 30:
            blockers, unknown = processes(service, report=True)
            emit(stage='pip package cwd check', elapsed=round(time.monotonic()-start, 2), holders=blockers, unknown=unknown)
            require(not (blockers or unknown), 'pip package cwd not verified empty'); return
        time.sleep(1)


def file_users(path):
    # Restart Manager reports users of this specific file, not ownership of a particular byte-range lock.
    import ctypes as c
    from ctypes import wintypes as w
    class Unique(c.Structure):
        _fields_ = [('pid', w.DWORD), ('start', w.FILETIME)]
    class Info(c.Structure):
        _fields_ = [('proc', Unique), ('app', w.WCHAR*256), ('service', w.WCHAR*64), ('kind', c.c_int),
                    ('status', w.ULONG), ('session', w.DWORD), ('restartable', w.BOOL)]
    rm = c.WinDLL('rstrtmgr'); handle = w.DWORD(); key = c.create_unicode_buffer(33)
    rc = rm.RmStartSession(c.byref(handle), 0, key)
    if rc:
        return {'start_error': rc}
    try:
        rc = rm.RmRegisterResources(handle, 1, (w.LPCWSTR*1)(str(path)), 0, None, 0, None)
        if rc:
            return {'register_error': rc}
        needed, size, reason = w.UINT(), w.UINT(), w.DWORD(); buf = None
        for _ in range(3):
            rc = rm.RmGetList(handle, c.byref(needed), c.byref(size), buf, c.byref(reason))
            if rc != 234 or not 0 < needed.value <= 1024:
                break
            size.value = needed.value; buf = (Info * size.value)()
        return {'code': rc, 'pids': [row.proc.pid for row in buf[:size.value]] if rc == 0 and buf else []}
    finally:
        rm.RmEndSession(handle)


def diagnostics(service, launcher):
    r = execute(service, [str(launcher), 'status'], timeout=30)
    try:
        status = project(json.loads(r.stdout))
    except ValueError:
        status = {'not_json': [clean(s) for s in r.stdout.splitlines()[-6:]]}
    emit(command='status', exit=r.returncode, status=status)
    root = service.avibe_home; logs = root / 'logs'; rt = root / 'runtime'
    newest = max(logs.glob('restart-*.log'), key=lambda p: p.stat().st_mtime_ns, default=None)
    for p in (newest, rt/'service_stderr.log', rt/'ui_stderr.log', logs/'vibe_remote.log'):
        if not p or not p.is_file():
            emit(log=p.name if p else 'restart-*.log', missing=True); continue
        lines = p.read_text(encoding='utf-8', errors='replace').splitlines()
        if p.name == 'vibe_remote.log':
            lines = [s for s in lines if re.search(r'\b(?:WARNING|ERROR|CRITICAL|FATAL)\b', s)]
        selected = lines if p == newest else lines[-60:]
        emit(log=p.name, total=len(lines), selected=len(selected))
        for i, line in enumerate(selected):
            emit(log=p.name, line=i+1, text=clean(line))
    processes(service, report=True)
    try:
        sockets = []
        for conn in psutil.net_connections('tcp'):
            if conn.status == psutil.CONN_LISTEN and conn.laddr.port == service.port:
                try:
                    name = obs.name_label(psutil.Process(conn.pid).name()) if conn.pid else None
                except psutil.Error:
                    name = 'unreadable'
                sockets.append([conn.pid, name])
        emit(page_port=service.port, listeners=sockets)
    except psutil.Error as exc:
        emit(listener_error=type(exc).__name__)
    for name in ('service.lock', 'vibe-ui.pid.lock'):
        p = rt/name
        if not p.exists():
            emit(lock=name, missing=True); continue
        try:
            raw = p.read_bytes(); text = raw.decode('utf-8').strip('\0\r\n ')
            content = project(json.loads(text)) if text else {'empty_or_padding_bytes': len(raw)}
        except (ValueError, OSError) as exc:
            content = {'unreadable': type(exc).__name__, 'winerror': getattr(exc, 'winerror', None)}
        emit(lock=name, content=content, file_users=file_users(p))


def main():
    if (os.name != 'nt' or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or sys.prefix != sys.base_prefix
            or not Path(sys.executable).samefile(os.environ['AVIBE_CI_PYTHON'])):
        raise RuntimeError('Disposable hosted Windows setup-python only')
    home, seq = os.environ['INITIAL_INSTALL'], os.environ['SEQUENCE']
    assert home in ('plain', 'protected', 'published') and seq in ('restart', 'uninstall')
    wheel, = Path('dist').resolve().glob(f'avibe_os-{TARGET}-*.whl')
    # No stop/repair on exit. GitHub disposes of this one-run VM, including its home and any remaining processes.
    service = _Service(Path(tempfile.mkdtemp(dir=os.environ['RUNNER_TEMP']))/'home', 5123 if home == 'plain' else _free_port())
    service.env.update(HOME=str(service.home), PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8'); service.env.pop('PYTHONPATH', None)
    emit(head=os.environ['SOURCE_SHA'], home=home, sequence=seq, target=TARGET)
    launcher = service.home/'.local/bin/vibe.exe'
    try:
        if home == 'plain':
            # No runtime config seed or pip install: use the documented install and normal default setup port.
            service.avibe_home = service.home / '.avibe'
            service.env['AVIBE_HOME'] = str(service.avibe_home)
            check = execute(service, [sys.executable, '-I', '-c', "from importlib.util import find_spec; import sys; sys.exit(int(find_spec('vibe') is not None))"])
            present = shutil.which('vibe', path=service.env['PATH']); emit(before_install_launcher=bool(present), no_pip_avibe=check.returncode==0)
            require(not present and check.returncode == 0, 'plain precondition')
            for key in ('VIBE_SHOW_RUNTIME_OFFLINE','VIBE_MODEL_HUB_ENGINE_OFFLINE','VIBE_TMUX_OFFLINE','VIBE_GIT_OFFLINE','VIBE_INSTALL_SKIP_ASKILL','VIBE_ASKILL_AUTO_UPDATE'):
                service.env.pop(key, None)
            launcher = install(service, wheel)
            require(command(service, launcher, 'start') == 0, 'plain start')
            good, before = poll(service, TARGET, stage='plain initial start'); require(good, 'plain initial readiness')
        else:
            initial = '3.2.12.post1' if home == 'protected' else '3.2.11'
            metadata = service.home/'release.json'; metadata.write_text(json.dumps({'info': {'version': TARGET}}))
            index = service.home/'index.json'; index.write_text('{}')
            service.env.update(AVIBE_UPDATE_METADATA_URL=metadata.as_uri(), AVIBE_RELEASE_INDEX_URL=index.as_uri(), AVIBE_UPGRADE_PACKAGE_SPEC=str(wheel))
            service.seed_config(); require(command(service, OLD, 'start') == 0, 'initial pip start')
            good, before = poll(service, initial, stage='pip initial start'); require(good, 'pip initial readiness')
        (service.avibe_home/'journey-marker.txt').write_bytes(b'kept across restart\n'); emit(marker_written=marker(service))
        if home == 'published':
            # Same released upgrade entry as round 2. Prove damage separately with the real console launcher.
            result = execute(service, [sys.executable,'-m','vibe','upgrade']); check = execute(service, [str(OLD), 'version'])
            emit(upgrade_exit=result.returncode, failed_restore='Could not restore' in result.stdout, sharing_violation='[WinError 32]' in result.stdout, old_cli_exit=check.returncode)
            require(result.returncode and 'Could not restore' in result.stdout and check.returncode, 'broken pip installation not observed')
        if seq == 'restart':
            if home != 'plain':
                launcher = install(service, wheel)
            require(command(service, launcher, 'restart') == 0, 'restart command')
            good, _ = poll(service, TARGET, old=before, stage='after restart'); require(good and marker(service), 'restart readiness or marker')
        else:
            rc = command(service, OLD, 'stop')
            if home == 'published':
                require(rc != 0, 'broken launcher unexpectedly stopped'); launcher = install(service, wheel)
                require(command(service, launcher, 'stop') == 0, 'installer launcher stop')
            else:
                require(rc == 0, 'pip launcher stop')
            wait_empty(service)
            result = execute(service, [sys.executable,'-m','pip','uninstall','-y','avibe-os'])
            clues = [c for c in ('Successfully uninstalled','Skipping avibe-os','WinError 32','PermissionError','Access is denied','ERROR:') if c in result.stdout]
            emit(command='setup-python -m pip uninstall -y avibe-os', exit=result.returncode, classification=clues)
            require(result.returncode == 0, 'pip uninstall')
            if home == 'protected':
                launcher = install(service, wheel)
            registry_start(service); good, _ = poll(service, TARGET, old=before, stage='after registry-shell start')
            require(good and marker(service), 'registry-shell readiness or marker')
    finally:
        if launcher.is_file():
            diagnostics(service, launcher)
        else:
            processes(service, report=True)
        service.close()


if __name__ == '__main__':
    main()
