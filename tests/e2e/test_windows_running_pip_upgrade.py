"""One hosted observation, invoked as a module by the optional Windows workflow."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import sysconfig
import tempfile
import time

import psutil

from tests.e2e import windows_install_observation as observation
from tests.e2e.test_model_hub_service_acceptance import _Service, _free_port


def _error_summary(output):
    # Installer messages can contain credentials, URLs and arbitrary paths. Only
    # report known error text and resource basenames. Never echo unknown lines.
    errors = []
    for line in output.splitlines():
        if 'ERROR:' not in line and 'Update failed:' not in line:
            continue
        if 'Could not restore' in line:
            message = 'Could not restore'
        elif '[WinError 32]' in line:
            message = '[WinError 32] The process cannot access the file because it is being used by another process'
        elif 'No matching distribution' in line:
            message = 'No matching distribution found'
        elif 'Permission denied' in line or '[WinError 5]' in line:
            message = 'Access denied'
        elif 'ERROR:' in line or line.split('Update failed:', 1)[-1].strip('\x1b[0m '):
            message = 'unclassified error (text withheld)'
        else:
            continue
        names = re.findall(r'(?:[/\\]+)(~ibe|vibe|vibe\.exe|__main__\.py)(?=[/\\]*[\'"\s]|$)', line, re.I)
        errors.append(' '.join([message, *dict.fromkeys(n.lower() for n in names)]))
    return list(dict.fromkeys(errors))[:8]


def test_upgrade_errors_retain_the_sharing_violation_without_paths():
    text = (r"ERROR: Could not restore 'C:\private\vibe\' from 'C:\private\~ibe'." + '\n'
            + r"ERROR: OSError: [WinError 32] file in use: 'C:\private\vibe\'" + '\n'
            + 'ERROR: https://user:secret@host/path')
    result = _error_summary(text)
    assert result[0] == 'Could not restore vibe ~ibe'
    assert result[1].startswith('[WinError 32]') and result[1].endswith(' vibe')
    assert result[-1] == 'unclassified error (text withheld)'
    assert not any('private' in s or 'secret' in s for s in result)


def _snapshot(label, roots):
    rows = []
    deadline = time.monotonic() + 3
    complete = True
    try:
        for proc in psutil.process_iter(['ppid', 'name', 'create_time', 'cwd']):
            if time.monotonic() >= deadline:
                complete = False
                break
            rows.append(observation.process_row(proc, proc.info, roots))
    except (psutil.Error, OSError):
        complete = False
    hits = sum(row[4] in observation.PACKAGE_CWDS for row in rows)
    print(f'upgrade-probe phase={label} package_cwd_hits={hits} census_complete={complete}', flush=True)
    observation.print_rows(label, rows)


def _pip_child(pid, wheel):
    try:
        children = psutil.Process(pid).children(recursive=True)
    except psutil.Error:
        return None
    for child in children:
        try:
            args = child.cmdline()
            if (args[1:5] == ['-m', 'pip', 'install', '--upgrade'] and
                    any(Path(arg) == wheel for arg in args[5:]) and Path(child.exe()) == Path(sys.executable)):
                return child
        except (psutil.Error, OSError):
            continue
    return None


def _ready(service):
    try:
        status, payload = service.request('GET', '/ready', timeout=6)
        return status, isinstance(payload, dict) and payload.get('ready') is True
    except (OSError, ValueError):
        return None, False


def _cli_probe(service, arg):
    try:
        result = service.vibe(arg, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return type(exc).__name__
    version = re.fullmatch(r'avibe-os ([\d.]+(?:post\d+)?)', result.stdout.strip())
    return f'exit={result.returncode} version={version[1] if version else "not reported"}'


def _measure(service, wheel):
    roots = observation.path_roots(Path(sysconfig.get_path('purelib')) / 'vibe', service.home)
    _snapshot('before-upgrade', roots)
    # Output goes to a disposable file (not a pipe that can fill during sampling).
    # Poll only to position one observation; never repeat the user's command.
    with tempfile.TemporaryFile(mode='w+', encoding='utf-8', errors='replace') as log:
        print('upgrade-probe invoking=python-m-vibe-upgrade', flush=True)
        command = subprocess.Popen([sys.executable, '-m', 'vibe', 'upgrade'], cwd=service.home, env=service.env,
                                   stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 35
            child = None
            while command.poll() is None and time.monotonic() < deadline:
                child = _pip_child(command.pid, wheel)
                if child is not None:
                    break
                time.sleep(0.1)
            if command.poll() is None:
                print(f'upgrade-probe during_local_pip_child={child.pid if child else "not observed"}', flush=True)
                _snapshot('during-upgrade', roots)
            else:
                print('upgrade-probe during=command exited before sample', flush=True)
            code = command.wait(timeout=180)
        except BaseException:
            if command.poll() is None:
                command.kill()
                command.wait(timeout=10)
            raise
        log.seek(0)
        output = log.read()
    _snapshot('after-upgrade', roots)
    local_plan = any('Using pip:' in line and str(wheel) in line for line in output.splitlines())
    print(f'upgrade-probe exit={code} printed_local_pip_plan={local_plan} errors={json.dumps(_error_summary(output))}',
          flush=True)
    version_flag = _cli_probe(service, '--version')
    version_command = _cli_probe(service, 'version')
    status, ready = _ready(service)
    print(f'upgrade-probe after_version_flag={version_flag} after_version_command={version_command} '
          f'after_ready_http={status} after_service_ready={ready}', flush=True)


def main():
    if (os.name != 'nt' or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or
            sys.prefix != sys.base_prefix or not Path(sys.executable).samefile(os.environ['AVIBE_CI_PYTHON'])):
        raise RuntimeError('Only the hosted Windows setup-python interpreter may run this measurement')
    wheel, = Path('dist').resolve().glob('avibe_os-3.2.12.post1-py3-none-any.whl')
    with tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP'], ignore_cleanup_errors=True) as root:
        service = _Service(Path(root) / 'home', _free_port())
        metadata = service.home / 'release.json'
        metadata.write_text(json.dumps({'info': {'version': '3.2.12.post1'}}), encoding='utf-8')
        index = service.home / 'index.json'
        index.write_text('{}', encoding='utf-8')
        service.env.pop('PYTHONPATH', None)
        service.env.update(HOME=str(service.home), AVIBE_UPDATE_METADATA_URL=metadata.as_uri(),
                           AVIBE_RELEASE_INDEX_URL=index.as_uri(), AVIBE_UPGRADE_PACKAGE_SPEC=str(wheel),
                           PYTHONIOENCODING='utf-8')
        try:
            # The version subcommand is the released command. Measure the
            # requested flag separately before and after; syntax refusal isn't an install failure.
            assert service.vibe('version').stdout.strip() == 'avibe-os 3.2.11'
            print(f'upgrade-probe before_version_flag={_cli_probe(service, "--version")}', flush=True)
            service.seed_config()
            service.vibe('start', '--no-open-browser')
            service.wait_ready()
            status, ready = _ready(service)
            assert (status, ready) == (200, True), 'Published runtime did not answer its Controller readiness probe'
            print(f'upgrade-probe head={os.environ["SOURCE_SHA"]} installed=3.2.11 target={wheel.name} '
                  f'before_ready_http={status} before_service_ready={ready}', flush=True)
            _measure(service, wheel)
        finally:
            # Even if the CLI was damaged, the existing acceptance cleanup has
            # generation-bound process identities from the throwaway home.
            with contextlib.redirect_stdout(io.StringIO()):
                service.stop()
            service.close()


if __name__ == '__main__':
    main()
