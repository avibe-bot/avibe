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
import threading
import tempfile
import time

import psutil

from tests.e2e import windows_install_observation as obs
from tests.e2e.test_model_hub_service_acceptance import _Service, _install_argv

ROOT = Path(__file__).resolve().parents[2]
TARGET = '3.2.12.post2'
INSTALL = 'irm https://avibe.bot/install.ps1 | iex'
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


def require(condition, stage):
    if not condition:
        emit(stopped_at=stage)
        raise RuntimeError(stage)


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
        good = ready and served == version and replaced
        if good or time.monotonic() >= deadline:
            emit(stage=stage, elapsed=round(seconds, 2), ready=ready, served=served, generations=gens,
                 target_generation_ready=good, marker=marker(service)); return good, gens
        tick = start + (int(seconds // 5) + 1) * 5
        time.sleep(max(0, min(tick, deadline) - time.monotonic()))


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


VERSIONS = {'stable': '3.2.11', 'rc': '3.2.12rc1', 'candidate': TARGET}
RC = 'https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.12rc1/avibe_os-3.2.12rc1-py3-none-any.whl'


def install_plain(service, release):
    env = dict(service.env, UV_PYTHON_PREFERENCE='only-managed')
    # On x64 Install-VibeFromSources and Invoke-UvToolInstallAttempt compose these
    # arguments regardless of UV_PYTHON_PREFERENCE (read by uv, not install.ps1).
    # No second/unmanaged install: emit the source-derived argv, marking path operands.
    emit(default_x64_uv_argv_source='install.ps1, not a second invocation',
         default_x64_uv_args=['tool', 'install', '--python', '>=3.10', '<resolved-wheel>', '--force', '--refresh', '--constraints', '<constraints-file>'])
    for key in ('AVIBE_INSTALL_PACKAGE_SPEC', 'VIBE_INSTALL_PACKAGE_SPEC'):
        env.pop(key, None)
    if release == 'rc':
        env['AVIBE_INSTALL_PACKAGE_SPEC'] = RC
    elif release == 'candidate':
        wheel, = Path('dist').resolve().glob(f'avibe_os-{TARGET}-*.whl')
        env['AVIBE_INSTALL_PACKAGE_SPEC'] = str(wheel)
    suffix = r'''
$v = Get-Command vibe -CommandType Application -ErrorAction Stop | Select-Object -First 1
Write-Output ('winner=' + $v.Source)
Write-Output ('effective-path=' + $env:Path)
$u = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if ($u) { & $u.Source --version; Write-Output ('managed-root=' + (& $u.Source python dir)) }
'''
    r = shell(service, INSTALL + '\n' + suffix, env=env, timeout=350)
    win = re.search(r'^winner=(.+)$', r.stdout, re.M)
    effective = re.search(r'^effective-path=(.+)$', r.stdout, re.M)
    uv = re.search(r'^uv (\d+\.\d+\.\d+)', r.stdout, re.M)
    expected = service.home / '.local/bin/vibe.exe'
    correct = bool(win and Path(win[1].strip()) == expected)
    emit(release=release, installer_exit=r.returncode, first_is_installer=correct, uv=uv[1] if uv else None,
         selector='no override' if release == 'stable' else 'AVIBE_INSTALL_PACKAGE_SPEC',
         asset=None if release == 'stable' else ntpath.basename(env['AVIBE_INSTALL_PACKAGE_SPEC']))
    require(r.returncode == 0 and correct and effective, 'installer or first launcher')
    service.env['PATH'] = effective[1].strip()
    ver = execute(service, [str(expected), 'version']); actual = re.search(r'^avibe-os ([\w.]+)\s*$', ver.stdout, re.M)
    emit(version_exit=ver.returncode, installed_version=actual[1] if actual else None)
    require(ver.returncode == 0 and actual and actual[1] == VERSIONS[release], 'release identity')
    managed_root = re.search(r'^managed-root=(.+)$', r.stdout, re.M)
    return expected, Path(managed_root[1].strip()) if managed_root else None


def interpreter_layout(service, managed_root):
    generation = service.avibe_home / 'runtime/install-generations'
    layouts = []
    for cfg in generation.glob('*/uv/tools/*/pyvenv.cfg'):
        pairs = [line.partition('=') for line in cfg.read_text(encoding='utf-8-sig').splitlines() if '=' in line]
        keys = [k.strip() for k, _, _ in pairs if re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', k.strip())]
        base = next((Path(v.strip()) for k, _, v in pairs if k.strip().lower() == 'home' and v.strip()), None)
        managed = bool(base and managed_root and base.resolve().is_relative_to(managed_root.resolve()))
        emit(config=cfg.name, first_key=keys[0] if keys else None, keys=keys, home='uv-managed' if managed else 'other')
        require(managed, 'pyvenv.cfg home is not under uv python dir')
        layouts.append((cfg.parent, base))
    require(len(layouts) == 1, 'expected one installed tool environment')
    emit(tool_layouts=len(layouts)); return layouts


def image_kind(exe, layouts):
    if not exe:
        return 'unreadable'
    image = Path(exe)
    if any(image.is_relative_to(tool) for tool, _ in layouts):
        return 'tool-env'
    if any(base and image.is_relative_to(base) for _, base in layouts):
        return 'base-interpreter'
    return 'observer-interpreter' if image == Path(sys.executable) else 'other'


def sample(service, layouts, t0, phase):
    rt = service.avibe_home / 'runtime'
    def pid(name):
        try:
            txt = (rt / name).read_text().strip(); return int(txt) if txt.isdecimal() else 'not-numeric'
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError):
            return 'unreadable'
    pids = {n: pid(n) for n in ('vibe.pid', 'vibe-ui.pid', 'vibe-ui.pid.lock')}
    rows = []
    for p in psutil.process_iter(['name'], ad_value=None):
        name = (p.info['name'] or '').lower()
        if name not in ('python.exe', 'pythonw.exe', 'vibe.exe'):
            continue
        try:
            with p.oneshot():
                info = p.as_dict(attrs=['ppid','create_time','exe','cmdline'], ad_value=None)
            argv = info['cmdline'] or []
            role = 'page-server' if any('from vibe.ui_server import run_ui_server' in a for a in argv) else (
                'service' if any(ntpath.basename(a).lower() == 'service_main.py' for a in argv) else 'other')
            words = _install_argv(argv)
            if role == 'page-server':
                words = ['<run_ui_server>' if 'from vibe.ui_server import run_ui_server' in a else w for a, w in zip(argv, words)]
            rows.append([p.pid, info['ppid'], info['create_time'], name, image_kind(info['exe'], layouts), role, words])
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except (OSError, psutil.AccessDenied):
            rows.append([p.pid, None, None, name, 'unreadable', 'unknown', []])
    emit(sample=phase, elapsed=round(time.monotonic()-t0, 3), pidfiles=pids, rows=rows)


def observed_command(service, launcher, verb, layouts):
    done = threading.Event(); start = time.monotonic(); failures = []
    def sampler():
        due = start
        while not done.is_set():
            try:
                sample(service, layouts, start, verb)
            except Exception as exc:
                failures.append(type(exc).__name__); return
            due += 0.5
            done.wait(max(0, due-time.monotonic()))
    observer = threading.Thread(target=sampler); observer.start()
    try:
        result = execute(service, [str(launcher), verb], timeout=180)
    finally:
        done.set(); observer.join()
    emit(command=verb, elapsed=round(time.monotonic()-start, 2), exit=result.returncode, sampler_errors=failures,
         tail=[clean(s) for s in result.stdout.splitlines()[-8:]])
    return result.returncode


def main():
    if (os.name != 'nt' or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or sys.prefix != sys.base_prefix
            or not Path(sys.executable).samefile(os.environ['AVIBE_CI_PYTHON'])):
        raise RuntimeError('Disposable hosted Windows setup-python only')
    release = os.environ['PLAIN_RELEASE']; version = VERSIONS[release]
    service = _Service(Path(tempfile.mkdtemp(dir=os.environ['RUNNER_TEMP'])) / 'home', 5123)
    service.avibe_home = service.home / '.avibe'
    # Start the normal first-run flow with no prewritten config or offline fixture overrides.
    service.env = {**os.environ, 'USERPROFILE':str(service.home), 'HOME':str(service.home),
                   'AVIBE_HOME':str(service.avibe_home), 'PYTHONIOENCODING':'utf-8'}
    service.env.pop('PYTHONPATH', None)
    emit(head=os.environ['SOURCE_SHA'], release=release, expected=version,
         columns=['pid','parent','birth','exe','image','role','argv'])
    check = execute(service, [sys.executable, '-I', '-c', "from importlib.util import find_spec; import sys; sys.exit(int(find_spec('vibe') is not None))"])
    present = bool(shutil.which('vibe', path=service.env['PATH']))
    emit(before_install_launcher=present, no_pip_avibe=check.returncode==0)
    require(not present and check.returncode == 0, 'plain precondition')
    launcher, managed_root = install_plain(service, release); layouts = interpreter_layout(service, managed_root)
    try:
        rc = observed_command(service, launcher, 'start', layouts)
        good, before = poll(service, version, stage='after initial start')
        require(good, 'initial readiness'); (service.avibe_home/'journey-marker.txt').write_bytes(b'kept across restart\n')
        emit(marker_written=marker(service), start_exit=rc)
        restart = observed_command(service, launcher, 'restart', layouts)
        good, _ = poll(service, version, old=before, stage='after restart')
        require(restart == 0 and good and marker(service), 'restart readiness or marker')
    finally:
        diagnostics(service, launcher)
        service.close()


if __name__ == '__main__':
    main()
