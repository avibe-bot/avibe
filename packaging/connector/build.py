"""Build and check one native Avibe connector from the pinned upstream tree."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
PIN = json.loads((ROOT / 'source.json').read_text(encoding='utf-8'))
UPSTREAM = 'https://github.com/cloudflare/cloudflared.git'
TARGETS = ('linux-x64', 'linux-arm64', 'darwin-x64', 'darwin-arm64', 'win32-x64')


def run(cwd: Path, *cmd: str, capture: bool = False) -> str:
    result = subprocess.run(cmd, cwd=cwd, check=True, text=True, stdout=subprocess.PIPE if capture else None)
    return (result.stdout or '').strip()


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_source(src: Path) -> None:
    for ref, key in [('HEAD', 'upstream_ref'), ('HEAD^{tree}', 'upstream_tree')]:
        if run(src, 'git', 'rev-parse', ref, capture=True) != PIN[key]:
            raise ValueError('upstream pin mismatch')
    if run(src, 'git', 'status', '--porcelain', capture=True):
        raise ValueError('expected a clean source tree')


def reference_tests(src: Path) -> None:
    """Run the positive controls on the unmodified packages, on one native runner."""
    verify_source(src)
    cases = {
        './cmd/cloudflared/updater': ['TestUpdateService'],
        './management': ['TestReferencePing'],
        './ingress': ['TestReferenceTCP', 'TestRouterReturnTTLExceed'],
        './quic/v3': ['TestRegisterSession'],
        './orchestration': ['TestUpdateConfiguration'],
    }
    added = []
    try:
        for item in sorted((ROOT / 'reference').glob('*/*_test.go')):
            dest = src / item.relative_to(ROOT / 'reference')
            if dest.exists():
                raise ValueError('upstream test already exists')
            shutil.copyfile(item, dest)
            added.append(dest)
        expected = {('github.com/cloudflare/cloudflared/' + pkg[2:], name)
                    for pkg, names in cases.items() for name in names}
        pattern = '^(' + '|'.join(sorted(name for _, name in expected)) + ')$'
        report = run(src, 'go', 'test', '-json', '-count=1', '-timeout=90s', '-run', pattern, *cases, capture=True)
        passed = {(event['Package'], event['Test']) for line in report.splitlines() if line
                  and (event := json.loads(line))['Action'] == 'pass' and event.get('Test')}
        if expected - passed:
            raise ValueError(f'missing positive controls: {sorted(expected - passed)}')
        print('Reference checks passed:', len(expected))
    finally:
        for file in added:
            file.unlink()


def prepare(src: Path) -> None:
    verify_source(src)
    # The patch carries full pre/post blob ids. Check both, not just the context.
    patch = ROOT / 'web.patch'
    pairs = re.findall(r'^index ([a-f0-9]{40})\.\.([a-f0-9]{40}) 100644\n--- a/([^\n]+)\n\+\+\+ b/\3$',
                       patch.read_text(encoding='utf-8'), re.M)
    if not pairs or len(pairs) != patch.read_bytes().count(b'diff --git '):
        raise ValueError('unexpected patch format')
    for before, _, path in pairs:
        if run(src, 'git', 'rev-parse', 'HEAD:' + path, capture=True) != before:
            raise ValueError('patch input changed')
    run(src, 'git', 'apply', '--index', '--whitespace=error', str(patch))
    for _, after, path in pairs:
        if run(src, 'git', 'rev-parse', ':' + path, capture=True) != after:
            raise ValueError('patch output changed')
    for directory, destination in [('cmd', 'cmd/avibe'), ('connection', 'connection'), ('supervisor', 'supervisor')]:
        for item in (ROOT / directory).glob('*.go'):
            target = src / destination / item.name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise ValueError('overlay collides with upstream source')
            shutil.copyfile(item, target)
    shutil.copytree(ROOT / 'cmd' / 'testdata', src / 'cmd' / 'avibe' / 'testdata')


def build(src: Path, target: str, output: Path) -> None:
    os.environ.update(GOTOOLCHAIN='local', CGO_ENABLED='0', GOFLAGS='-mod=readonly', GOWORK='off', GOENV='off')
    version = PIN['version']
    if not re.fullmatch(re.escape(PIN['upstream_version']) + r'-avibe\.[1-9][0-9]*', version):
        raise ValueError('mismatched connector version')
    if run(src, 'go', 'env', 'GOVERSION', capture=True) != 'go' + PIN['go_version']:
        raise ValueError('unexpected Go version')
    goos, arch = run(src, 'go', 'env', 'GOOS', 'GOARCH', capture=True).splitlines()
    if f'{"win32" if goos == "windows" else goos}-{"x64" if arch == "amd64" else arch}' != target:
        raise ValueError('native builder required')
    if platform.system() != {'linux': 'Linux', 'darwin': 'Darwin', 'windows': 'Windows'}[goos]:
        raise ValueError('expected native platform')
    if target == 'linux-x64':
        # The reference updater test uses a file below the process temp directory.
        with tempfile.TemporaryDirectory(dir=src.parent) as temporary:
            old = os.environ.get('TMPDIR')
            os.environ['TMPDIR'] = temporary
            try:
                reference_tests(src)
            finally:
                if old is None:
                    os.environ.pop('TMPDIR', None)
                else:
                    os.environ['TMPDIR'] = old
    prepare(src)
    package = './cmd/avibe'
    deps = run(src, 'go', 'list', '-tags=avibe', '-deps', package, capture=True).splitlines()
    upstream = 'github.com/cloudflare/cloudflared/'
    included = {path.removeprefix(upstream) for path in deps if path.startswith(upstream)}
    admitted = {
        'client', 'cmd/avibe', 'connection', 'connection/dialopts', 'crypto', 'edgediscovery',
        'edgediscovery/allregions', 'features', 'flow', 'metrics', 'quic', 'retry', 'signal',
        'supervisor', 'tlsconfig', 'tracing', 'tunnelrpc', 'tunnelrpc/metrics', 'tunnelrpc/pogs',
        'tunnelrpc/proto', 'tunnelrpc/quic', 'tunnelstate', 'websocket',
    }
    if included - admitted or 'cmd/avibe' not in included:
        raise ValueError(f'unexpected source packages: {sorted(included - admitted)}')
    run(src, 'go', 'test', '-tags=avibe', '-count=1', '-timeout=90s', package)
    from notices import inventory, render

    linked = inventory(src, TARGETS, PIN['go_version'])
    run(src, 'go', 'mod', 'verify')
    filename = 'cloudflared-' + target + ('.exe' if goos == 'windows' else '')
    binary = output / filename
    run(src, 'go', 'build', '-tags=avibe', '-trimpath', '-buildvcs=false', '-ldflags',
        f'-s -w -X main.version={version}', '-o', str(binary), package)
    if run(src, str(binary), '--version', capture=True) != f'cloudflared version {version} (Avibe)':
        raise ValueError('native smoke test failed')
    from compare import compare

    compare(target, PIN['version'], binary)
    sha = digest(binary)
    (output / (filename + '.sha256')).write_bytes(f'{sha}  {filename}\n'.encode('ascii'))
    notices = output / 'connector-notices.txt'
    notices.write_bytes((f'Avibe connector {version}\nModified by Avibe from cloudflared {PIN["upstream_version"]}\n'
                         f'{UPSTREAM} at {PIN["upstream_ref"]}\n\n').encode() + run_license(src) + render(linked))
    info = {
        'schema_version': 1, 'version': version, 'upstream_version': PIN['upstream_version'],
        'upstream_ref': PIN['upstream_ref'], 'upstream_tree': PIN['upstream_tree'],
        'target': target, 'binary': binary.name, 'binary_sha256': sha, 'binary_bytes': binary.stat().st_size,
        'notices': notices.name, 'notices_sha256': digest(notices), 'source_sha': os.environ['SOURCE_SHA'],
        'workflow_run_id': os.environ['GITHUB_RUN_ID'], 'workflow_run_attempt': int(os.environ['GITHUB_RUN_ATTEMPT']),
        'go_version': PIN['go_version'], 'tests_passed': True,
    }
    (output / 'metadata.json').write_bytes((json.dumps(info, sort_keys=True) + '\n').encode())
    print(json.dumps(info))


def run_license(src: Path) -> bytes:
    return subprocess.check_output(['git', 'show', 'HEAD:LICENSE'], cwd=src)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', required=True, choices=TARGETS)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    output = args.output.absolute()
    output.mkdir(exist_ok=True, parents=True)
    if output.is_symlink() or any(output.iterdir()):
        raise ValueError('non-empty output directory')
    with tempfile.TemporaryDirectory(dir=output.parent) as work:
        src = Path(work) / 'source'
        run(Path(work), 'git', '-c', 'core.autocrlf=false', 'clone', '--depth=1', '--single-branch',
            '--branch', PIN['upstream_version'], '--config', 'core.autocrlf=false', UPSTREAM, str(src))
        build(src, args.target, output)


if __name__ == '__main__':
    main()
