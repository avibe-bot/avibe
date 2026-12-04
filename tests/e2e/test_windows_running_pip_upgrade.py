"""One hosted observation, invoked as a module by the optional Windows workflow."""
from __future__ import annotations

import contextlib
import io
import json
import ntpath
import os
from pathlib import Path
import re
import subprocess
import sys
import sysconfig
import tempfile
import time
from urllib.parse import urlsplit

import psutil

from tests.e2e import windows_install_observation as observation
from tests.e2e.test_model_hub_service_acceptance import _Service, _free_port


_NPM = frozenset('config get set prefix root view ls list install -g --global --json --version'.split())
_MARKERS = ('Attempting uninstall', 'Successfully installed', 'Could not install', 'Could not restore')


def _argv(exe, args):
    labels = [observation._launch_arg(a) for a in args]
    # Require an actual npm launcher in command position, not a word elsewhere.
    start = (2 if exe == 'node.exe' and labels[1:2] == ['npm-cli.js'] else
             3 if exe == 'cmd.exe' and labels[1:3] == ['/c', 'npm.cmd'] else None)
    if start is not None:
        labels[start:] = [a if a in _NPM else '<redacted>' for a in args[start:]]
    return labels


def _safe_line(line, secrets):
    line = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', line)
    for value in secrets:
        line = line.replace(value, '<redacted>')
    line = re.sub(r'(?i)\b(?:[a-z][\w+.-]*://)[^\s\'"<>]+',
                  lambda m: ntpath.basename(urlsplit(m[0]).path) or '<url>', line)
    # Handle quoted paths with spaces before unquoted components; ntpath also
    # understands POSIX separators. Never print a UNC server or drive prefix.
    line = re.sub(r'''(["'])([^"'\r\n]*[/\\][^"'\r\n]*)\1''',
                  lambda m: m[1] + ntpath.basename(m[2].rstrip('/\\')) + m[1], line)
    line = re.sub(r'''(?:[A-Za-z]:)?[^\s'"<>]*[/\\][^\s'"<>]*''',
                  lambda m: ntpath.basename(m[0].rstrip('/\\')) or '<path>', line)
    line = re.sub(r'(?i)\b(authorization|bearer|password|token|api[_-]?key)([ :=]+)\S+(?:\s+\S+)?',
                  r'\1\2<redacted>', line)
    return ''.join(c for c in line if c.isprintable())[:300]


def _print_output(output, env):
    secrets = sorted({v for k, v in env.items() if v and re.search('token|password|secret|credential|key', k, re.I)},
                     key=len, reverse=True)
    lines = output.splitlines()
    for i, line in enumerate(lines):
        text = _safe_line(line, secrets)
        if re.search(r'\bERROR\b|Update failed:|^[\w.]+(?:Error|Exception|Interrupt|Exit):', text, re.I):
            print(f'upgrade-probe error[{i}]={json.dumps(text)}')
        if i >= len(lines) - 20:
            print(f'upgrade-probe tail[{i}]={json.dumps(text)}')
    # The released CLI does not always forward pip stdout or its exit code.
    code = re.search(r'\bpip(?:\s+install)?\s+(?:exited with (?:return |exit )?code|return code[:=]?)\s*(-?\d+)\b',
                     output, re.I)
    print(f'upgrade-probe reported_pip_exit={code[1] if code else "not reported"} '
          f'cli_output_contains={json.dumps({s: s in output for s in _MARKERS})}', flush=True)


def test_observation_output(capsys):
    lines = [r"ERROR: Could not restore 'C:\private dir\vibe\' from '\\server\share\~ibe'.",
             'ValueError: release constraints rejected', *['filler'] * 20,
             'pip exited with code 7', 'ERROR: https://user:password@example.org/private/a.whl?token=unknown',
             'token=unknown', 'sentinel-secret', 'x' * 500]
    _print_output('\n'.join(lines), {'TEST_TOKEN': 'sentinel-secret'})
    out = capsys.readouterr().out
    assert out.count('upgrade-probe tail[') == 20 and out.count('upgrade-probe error[') == 3
    assert all(s not in out for s in ('private', 'server', 'unknown', 'example.org', 'sentinel-secret', 'x' * 301))
    assert all(s in out for s in ('~ibe', 'vibe', 'a.whl', 'reported_pip_exit=7', 'ValueError:', '"Could not restore": true'))
    assert _argv('cmd.exe', ['cmd.exe', '/c', 'npm.cmd', 'config', 'get', 'prefix'])[-3:] == ['config', 'get', 'prefix']
    assert _argv('node.exe', ['node.exe', 'npm-cli.js', '--global', 'secret.js'])[-2:] == ['--global', '<redacted>']
    assert _argv('python.exe', ['python.exe', 'npm-cli.js', 'prefix'])[-1] == '<redacted>'


def _snapshot(label, roots):
    rows = []
    deadline = time.monotonic() + 3
    complete = True
    try:
        for proc in psutil.process_iter(['ppid', 'name', 'create_time', 'cwd']):
            if time.monotonic() >= deadline:
                complete = False
                break
            rows.append(observation.process_row(proc, proc.info, roots, label_args=_argv))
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
            if (args[1:4] == ['-m', 'pip', 'install'] and
                    any(Path(arg) == wheel for arg in args[4:]) and Path(child.exe()) == Path(sys.executable)):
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
    # Keep pip's private log in the disposable home. The released CLI can
    # suppress installer stdout; emit only four booleans from this separate source.
    pip_log = service.home / 'observed-pip.log'
    # Do not hand runner authentication, index credentials or unrelated job
    # variables to a command whose diagnostics will enter the CI log.
    windows = set('PATH SYSTEMROOT WINDIR SYSTEMDRIVE COMSPEC PATHEXT TEMP TMP USERPROFILE HOME '
                  'APPDATA LOCALAPPDATA PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432 '
                  'NO_PROXY PYTHONIOENCODING'.split())
    env = {k: v for k, v in service.env.items() if k.upper() in windows or k in {
        'AVIBE_HOME', 'AVIBE_UPDATE_METADATA_URL', 'AVIBE_RELEASE_INDEX_URL', 'AVIBE_UPGRADE_PACKAGE_SPEC',
        'AVIBE_BACKEND_MODEL_CATALOG_URL', 'AVIBE_MODELS_DEV_URL', 'VIBE_INSTALL_SKIP_ASKILL', 'VIBE_ASKILL_AUTO_UPDATE',
        'VIBE_SHOW_RUNTIME_OFFLINE', 'VIBE_TMUX_OFFLINE', 'VIBE_GIT_OFFLINE', 'VIBE_MODEL_HUB_ENGINE_OFFLINE',
    }}
    env.update(PIP_LOG=str(pip_log), PIP_CONFIG_FILE=os.devnull)
    with tempfile.TemporaryFile(mode='w+', encoding='utf-8', errors='replace') as log:
        print('upgrade-probe invoking=python-m-vibe-upgrade', flush=True)
        command = subprocess.Popen([sys.executable, '-m', 'vibe', 'upgrade'], cwd=service.home, env=env,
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
    print(f'upgrade-probe exit={code} printed_local_pip_plan={local_plan}', flush=True)
    _print_output(output, env)
    pip_text = pip_log.read_text(encoding='utf-8', errors='replace') if pip_log.is_file() else ''
    print(f'upgrade-probe pip_log_created={pip_log.is_file()} '
          f'pip_log_contains={json.dumps({s: s in pip_text for s in _MARKERS})}', flush=True)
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
