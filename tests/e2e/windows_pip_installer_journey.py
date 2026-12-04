"""Hosted-only Windows update/installer acceptance. No repair steps, retries or manual restart."""
from __future__ import annotations

import contextlib
import hashlib
from importlib.metadata import distribution
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

import psutil

from tests.e2e.test_model_hub_service_acceptance import _Service, _free_port
from vibe.upgrade import WINDOWS_INSTALL_COMMAND

TARGET = '3.2.12.post2'


def emit(**row):
    print('installer-journey ' + json.dumps(row, ensure_ascii=True), flush=True)


def files():
    """Distribution payload, including the console entry point (not interpreter caches)."""
    dist = distribution('avibe-os')
    paths = [p for p in dist.files or () if p.suffix != '.pyc']
    assert paths
    result = {}
    for p in paths:
        path = dist.locate_file(p)
        if path.is_file():
            with path.open('rb') as stream:
                result[str(p)] = (path.stat().st_mtime_ns, hashlib.file_digest(stream, 'sha256').digest())
    return result


def generations(service):
    result = {}
    for key in ('vibe.pid', 'vibe-ui.pid'):
        try:
            pid = int((service.avibe_home / 'runtime' / key).read_text().strip())
            if service._runs_here(pid):
                result[key] = (pid, psutil.Process(pid).create_time())
        except (OSError, ValueError, psutil.Error):
            pass
    return result


def runtime(service):
    try:
        status, ready = service.request('GET', '/ready', timeout=3)
        code, version = service.request('GET', '/api/version', timeout=4)
        return status == 200 and ready.get('ready') is True, version.get('current') if code == 200 else None
    except (OSError, ValueError, AttributeError):
        return False, None


def cli_version(service):
    r = service.vibe('version', check=False)
    match = re.fullmatch(r'avibe-os ([\w.]+)', r.stdout.strip())
    return r.returncode, match[1] if match else None


def installer(service, wheel):
    # Execute the public command verbatim. Resolve and invoke the winner in
    # that same shell: rebuilding PATH in the parent would manufacture a result.
    suffix = r'''
$winner = Get-Command vibe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (!$winner) { Write-Output 'journey-path=absent'; exit 1 }
Write-Output ('journey-path=' + $winner.Source)
& $winner.Source version
Write-Output ('journey-version-exit=' + $LASTEXITCODE)
'''
    env = dict(service.env, AVIBE_INSTALL_PACKAGE_SPEC=str(wheel))
    emit(command=WINDOWS_INSTALL_COMMAND, AVIBE_INSTALL_PACKAGE_SPEC=wheel.name)
    result = subprocess.run(['pwsh', '-NoProfile', '-NonInteractive', '-Command', WINDOWS_INSTALL_COMMAND + '\n' + suffix],
                            cwd=service.home, env=env, capture_output=True, text=True, errors='replace', timeout=600)
    winner = re.search(r'^journey-path=(.+)$', result.stdout, re.M)
    version = re.findall(r'^avibe-os ([\w.]+)\s*$', result.stdout, re.M)
    exit_code = re.search(r'^journey-version-exit=(-?\d+)', result.stdout, re.M)
    path = Path(winner[1].strip()) if winner and winner[1].strip() != 'absent' else None
    label = ('setup-python/Scripts/vibe.exe' if path == Path(sys.executable).parent / 'Scripts/vibe.exe'
             else 'profile/.local/bin/vibe.exe' if path == service.home / '.local/bin/vibe.exe'
             else 'other launcher' if path else 'unavailable')
    emit(installer_shell_exit=result.returncode, path_first=label, version=version[-1] if version else None,
         version_exit=int(exit_code[1]) if exit_code else None)
    return result.returncode == 0 and exit_code is not None and exit_code[1] == '0' and version[-1:] == [TARGET]


def run(service, protected, wheel):
    initial = '3.2.12.post1' if protected else '3.2.11'
    service.env.pop('PYTHONPATH', None)
    metadata = service.home / 'release.json'
    metadata.write_text(json.dumps({'info': {'version': TARGET}}), encoding='utf-8')
    index = service.home / 'index.json'
    index.write_text('{}', encoding='utf-8')
    service.env.update(HOME=str(service.home), PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8',
                       AVIBE_UPDATE_METADATA_URL=metadata.as_uri(), AVIBE_RELEASE_INDEX_URL=index.as_uri(),
                       AVIBE_UPGRADE_PACKAGE_SPEC=str(wheel))
    assert cli_version(service) == (0, initial)
    service.seed_config()
    config = service.avibe_home / 'config/config.json'
    def marker():
        try:
            return json.loads(config.read_text(encoding='utf-8'))['ui']['setup_port'] == service.port
        except (OSError, ValueError, KeyError):
            return False
    assert marker()
    service.vibe('start', '--no-open-browser')
    service.wait_ready()
    before = generations(service)
    assert before and runtime(service) == (True, initial)
    emit(head=os.environ['SOURCE_SHA'], initial=initial, ready=True, generation=before, marker=True)
    probe_env = dict(service.env)
    if protected:
        baseline = files()
        # Observe the real CLI's process launches, not a polling interval. Do
        # not intercept or change execution. A canary verifies child observation.
        instrumentation = service.home / 'audit'
        instrumentation.mkdir()
        (instrumentation / 'sitecustomize.py').write_text(
            "import os, re, sys\nfrom pathlib import Path\np=Path(os.environ['JOURNEY_EVENTS'])\n"
            "def event(k,a):\n if k=='subprocess.Popen':\n"
            "  cmd=str(a[1]).replace(chr(34),' ').replace(chr(39),' ')\n"
            "  label='pip' if re.search(r'(?i)(?:\\b-m[ ,]+pip\\b|\\bpip(?:3(?:\\.\\d+)?)?\\.exe\\b)',cmd) else 'other'\n"
            "  with p.open('a') as f: f.write(label+'\\n')\n"
            "sys.addaudithook(event)\nwith p.open('a') as f: f.write('loaded\\n')\n", encoding='utf-8')
        events = service.home / 'events.txt'
        probe_env.update(PYTHONPATH=str(instrumentation), JOURNEY_EVENTS=str(events))
        subprocess.run([sys.executable, '-c', "import subprocess,sys; subprocess.run([sys.executable,'-m','pip','--version'],check=True)"],
                       cwd=service.home, env=probe_env, capture_output=True, check=True)
        assert 'pip' in events.read_text().splitlines()
        events.unlink()
    r = subprocess.run([sys.executable, '-m', 'vibe', 'upgrade'], cwd=service.home, env=probe_env,
                       capture_output=True, text=True, errors='replace', timeout=300)
    output = r.stdout + '\n' + r.stderr
    code, reported = cli_version(service)
    ready, current = runtime(service)
    emit(upgrade_exit=r.returncode, after_cli_exit=code, after_cli_version=reported, ready=ready, running=current)
    if protected:
        sentence = json.loads((Path(__file__).parents[1] / 'fixtures/windows_pip_self_update.json').read_text())['refusal']['message']
        seen = events.read_text().splitlines()
        unchanged = baseline == files()
        emit(sentence=sentence if sentence in output.splitlines() else None, audit_loaded='loaded' in seen,
             pip_launches=seen.count('pip'), unchanged_payload=unchanged, file_count=len(baseline))
        assert r.returncode == 2 and sentence in output.splitlines() and 'loaded' in seen and 'pip' not in seen and unchanged
        assert (code, reported, ready, current) == (0, initial, True, initial)
    else:
        for token in ('Update failed:', 'Could not restore', '[WinError 32]', 'Could not install'):
            emit(upgrade_diagnostic=token, observed=token in output)
        if not (r.returncode and code and 'Could not restore' in output):
            emit(broken_state='not observed; no recovery claim')
            return
    cli_ok = installer(service, wheel)
    deadline = time.monotonic() + 60
    while True:
        ready, current = runtime(service)
        after = generations(service)
        changed = bool(before and before.keys() == after.keys() and all(before[k] != after[k] for k in before))
        if (ready and current == TARGET and changed) or time.monotonic() >= deadline:
            break
        time.sleep(2)
    retained = marker()
    emit(after_installer_ready=ready, running=current, generation=after, restarted=changed, marker_preserved=retained)
    if protected:
        assert cli_ok and ready and current == TARGET and changed and retained, 'Installer did not complete the user journey'


def main():
    if (os.name != 'nt' or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or sys.prefix != sys.base_prefix
            or not Path(sys.executable).samefile(os.environ['AVIBE_CI_PYTHON'])):
        raise RuntimeError('Hosted Windows setup-python only')
    wheel, = Path('dist').resolve().glob(f'avibe_os-{TARGET}-*.whl')
    assert shutil.which('pwsh') and os.environ['INITIAL_INSTALL'] in ('protected', 'published')
    with tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP'], ignore_cleanup_errors=True) as root:
        service = _Service(Path(root) / 'home', _free_port())
        try:
            run(service, os.environ['INITIAL_INSTALL'] == 'protected', wheel)
        finally:
            with contextlib.redirect_stdout(io.StringIO()):
                service.stop()
            service.close()


if __name__ == '__main__':
    main()
