"""Read-only diagnostics for the hosted Windows wheel replacement acceptance."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import json
import ntpath
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import psutil

# RM application names can be window titles; even an exe basename is arbitrary.
# Preserve known identities, never echo an unknown name, path component or title.
_NAMES = frozenset('''python.exe pythonw.exe vibe.exe msmpeng.exe mssense.exe nissrv.exe
searchindexer.exe searchprotocolhost.exe searchfilterhost.exe svchost.exe system idle registry
runner.worker.exe runner.listener.exe node.exe cmd.exe conhost.exe pwsh.exe powershell.exe
explorer.exe services.exe smss.exe lsass.exe csrss.exe wininit.exe winlogon.exe taskhostw.exe
msiexec.exe dllhost.exe git.exe securityhealthservice.exe wmiprvse.exe cliproxyapi.exe'''.split()) | {
    'python', 'microsoft windows search indexer', 'antimalware service executable', 'windows explorer',
}


def name_label(name):
    return (name.lower() if name.lower() in _NAMES else '<redacted>') if name else '<unreadable>'


def cwd_label(value, roots):
    if not value:
        return '<unreadable>'
    path = Path(value)
    return next((label for root, label in roots if path.is_relative_to(root)), '<other>')


def path_roots(package, home):
    return ((package, 'package'), (package.with_name('~ibe'), 'package-stash'),
            (package.parent, 'site-packages'), (home, 'test-home'), (Path.cwd(), 'checkout'))


PACKAGE_CWDS = {'package', 'package-stash'}
# An arbitrary basename (even a .js filename) can be a credential. Only these
# literal names/switches/verbs may cross the diagnostic boundary.
_LAUNCH_FILES = {n for n in _NAMES if n.endswith('.exe')} | {
    'npm.cmd', 'npx.cmd', 'npm-cli.js', 'npx-cli.js', 'corepack.cjs', 'pnpm.cmd', 'yarn.cmd',
}
_LAUNCH_WORDS = {'/c', '/d', '/s', 'npm', 'npx', 'install', 'exec', 'run', 'list', 'view', 'update', '--version'}


def _launch_arg(arg):
    word = arg.lower()
    if word in _LAUNCH_WORDS:
        return word
    base = ntpath.basename(word.strip('"'))
    return base if base in _LAUNCH_FILES else '<redacted>'


def process_row(proc, info, roots, *, label_args=None):
    row = [proc.pid, info['ppid'], info['create_time'], name_label(info['name']), cwd_label(info['cwd'], roots)]
    if row[4] in PACKAGE_CWDS:
        argv = None
        try:
            # Only inspect the process generation that supplied the cwd. Keep
            # sanitized words now, not a lookup after pip and the holder exit.
            if proc.is_running():
                args = info['cmdline'] if 'cmdline' in info else proc.cmdline()
                if args is not None and proc.is_running():
                    argv = (label_args(row[3], args[:6]) if label_args else [_launch_arg(arg) for arg in args[:6]])
        except (psutil.Error, OSError):
            pass
        row.append(argv if argv is not None else '<unreadable>')
    return row


def _parent_names(row, by_pid):
    names, seen = [], {row[0]}
    while (parent := by_pid.get(row[1])) is not None and parent[0] not in seen:
        if parent[2] is None or row[2] is None or parent[2] > row[2]:
            break  # Missing identity or reused PID, not evidence of ancestry.
        names.append(parent[3])
        seen.add(parent[0])
        row = parent
    return names


def print_rows(label, rows):
    print(f'install-census {label} columns=pid,ppid,created,exe,cwd rows={len(rows)}', flush=True)
    for i in range(0, len(rows), 12):
        print(f'install-census {label} {json.dumps([row[:5] for row in rows[i:i + 12]])}', flush=True)
    by_pid = {row[0]: row for row in rows}
    for row in rows:
        if row[4] in PACKAGE_CWDS:
            detail = dict(pid=row[0], cwd=row[4], exe=row[3], parents=_parent_names(row, by_pid), argv=row[5])
            print(f'install-cwd-holder {label} {json.dumps(detail)}', flush=True)


def defender_status():
    # Do this before starting the published service, not between stop and pip.
    status = 'unknown'
    try:
        r = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                            '(Get-MpComputerStatus -ErrorAction Stop).RealTimeProtectionEnabled'],
                           timeout=5, capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip() in ('True', 'False'):
            status = r.stdout.strip().lower()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return status


def host_flags(package, status):
    paths = [vars(m).get('__file__') for m in sys.modules.copy().values() if isinstance(m, type(sys))]
    count = sum(isinstance(p, str) and Path(p).absolute().is_relative_to(package) for p in paths)
    print(f'install-host defender-realtime={status} pytest-cwd-under-package={Path.cwd().is_relative_to(package)} '
          f'pytest-loaded-under-package={bool(count)} module-count={count}', flush=True)


@contextmanager
def sample_pip(roots):
    """No launch or exit gate. Keep bounded frames and report their actual scan intervals."""
    stop = threading.Event()
    last = deque(maxlen=8)
    # Include an in-flight frame too: a scan that straddles pip's exit is
    # incomplete, but its last observed rows need not be thrown away.
    active = []
    count = 0

    def sample():
        nonlocal count
        while not stop.is_set():
            start = time.monotonic()
            rows = []
            active[:] = [(start, rows)]
            complete = True
            try:
                for proc in psutil.process_iter():
                    if stop.is_set():
                        return
                    try:
                        info = proc.as_dict(attrs=['name', 'cwd', 'ppid', 'create_time'])
                    except psutil.NoSuchProcess:
                        continue
                    rows.append((time.monotonic(), process_row(proc, info, roots)))
            except (psutil.Error, OSError, ValueError):
                complete = False
            last.append((start, time.monotonic(), complete, rows))
            active.clear()
            count += 1
            stop.wait(max(0, start + 0.2 - time.monotonic()))

    threading.Thread(target=sample, daemon=True).start()
    try:
        yield
    except Exception:
        end = time.monotonic()
        stop.set()
        frames = list(last.copy())
        for start, partial in active.copy():
            if not frames or frames[-1][0] != start:
                frames.append((start, end, False, partial.copy()))
        for start, finish, complete, readings in frames:
            if end - 1 <= finish <= end:
                rows = [row for stamp, row in readings if end - 1 <= stamp <= end]
                print_rows(f'during-pip [{start-end:+.3f},{finish-end:+.3f}]s '
                           f'complete={complete and len(rows) == len(readings)}', rows)
        raise
    finally:
        stop.set()
        print(f'install-census during-pip completed-samples={count}', flush=True)


def restart_manager(package):
    """Run the read-only RM query in a disposable process so even an OS stall is bounded."""
    try:
        p = subprocess.run([sys.executable, '-IB', str(Path(__file__).resolve()), str(package)],
                           capture_output=True, text=True, timeout=5)
        if p.returncode == 0:
            result = json.loads(p.stdout)
        else:
            result = {'complete': False, 'exit': p.returncode}
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        result = {'complete': False, 'error': type(exc).__name__}
    print(f'install-holder method=RestartManager {json.dumps(result)}', flush=True)


def rm_query(package):
    import ctypes as c
    from ctypes import wintypes as w
    import stat

    class Unique(c.Structure):
        _fields_ = [('pid', w.DWORD), ('start', w.FILETIME)]

    class Info(c.Structure):
        _fields_ = [('proc', Unique), ('app', w.WCHAR * 256), ('service', w.WCHAR * 64), ('kind', c.c_int),
                    ('status', w.ULONG), ('session', w.DWORD), ('restartable', w.BOOL)]

    # Both trees matter after pip's rollback. Register files only, never directories.
    files = []
    for root in (package, package.with_name('~ibe')):
        todo = deque([root])
        sample = []
        seen = 0
        while todo and len(sample) < 150 and seen < 600:
            directory = todo.popleft()
            try:
                if directory.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                with os.scandir(directory) as entries:
                    for entry in entries:
                        seen += 1
                        if not entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            if entry.is_dir(follow_symlinks=False):
                                todo.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                sample.append(entry.path)
                        if len(sample) >= 150 or seen >= 600:
                            break
            except OSError:
                continue
        files.extend(sample)
    if not files:
        return {'complete': False, 'files': 0}
    rm = c.WinDLL('rstrtmgr')
    rm.RmStartSession.argtypes = [c.POINTER(w.DWORD), w.DWORD, w.LPWSTR]
    rm.RmRegisterResources.argtypes = [w.DWORD, w.UINT, c.POINTER(w.LPCWSTR), w.UINT,
                                       c.POINTER(Unique), w.UINT, c.POINTER(w.LPCWSTR)]
    rm.RmGetList.argtypes = [w.DWORD, c.POINTER(w.UINT), c.POINTER(w.UINT), c.POINTER(Info), c.POINTER(w.DWORD)]
    rm.RmEndSession.argtypes = [w.DWORD]
    handle = w.DWORD()
    key = c.create_unicode_buffer(33)
    code = rm.RmStartSession(c.byref(handle), 0, key)
    if code:
        return {'complete': False, 'stage': 'start', 'code': code}
    try:
        names = (w.LPCWSTR * len(files))(*files)
        code = rm.RmRegisterResources(handle, len(files), names, 0, None, 0, None)
        if code:
            return {'complete': False, 'stage': 'register', 'code': code, 'files': len(files)}
        needed, size, reason = w.UINT(), w.UINT(), w.DWORD()
        buf = None
        # ERROR_MORE_DATA: RM may grow the list between sizing and reading it.
        for _ in range(3):
            code = rm.RmGetList(handle, c.byref(needed), c.byref(size), buf, c.byref(reason))
            if code != 234 or not 0 < needed.value <= 1024:
                break
            size.value = needed.value
            buf = (Info * size.value)()
        holders = [] if code or buf is None else [
            {'pid': rec.proc.pid, 'app': name_label(rec.app), 'type': rec.kind}
            for rec in buf[:size.value]
        ]
        return {'complete': code == 0, 'stage': 'list', 'code': code, 'files': len(files), 'holders': holders}
    finally:
        rm.RmEndSession(handle)


if __name__ == '__main__':
    print(json.dumps(rm_query(Path(sys.argv[1]))))
