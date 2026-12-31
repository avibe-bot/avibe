"""Native comparison of the two connector executables (no registration)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import statistics
import subprocess
import tarfile
import tempfile
import time
import urllib.request


_MANIFEST = Path(__file__).resolve().parents[2] / 'vibe/cloudflared_runtime_manifest.json'
_LIMIT = 100 * 1024**2


def _reference(target: str, directory: Path) -> tuple[Path, str]:
    manifest = json.loads(_MANIFEST.read_text(encoding='utf-8'))
    version = manifest['cloudflared_version']
    info = manifest['archives'][target]
    name = info['name']
    size = info['size']
    if (manifest['release_tag'] != version or manifest['source'] != 'cloudflare/cloudflared'
            or not name.isascii() or not name.startswith('cloudflared-') or Path(name).name != name
            or info['url'] != f'https://github.com/cloudflare/cloudflared/releases/download/{version}/{name}'
            or not 0 < size < _LIMIT):
        raise ValueError('unexpected reference archive')
    with urllib.request.urlopen(info['url'], timeout=60) as response:
        data = response.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != info['sha256']:
        raise ValueError('unexpected reference digest')
    binary = directory / ('cloudflared.exe' if target == 'win32-x64' else 'cloudflared')
    if name.endswith('.tgz'):
        archive = directory / 'reference.tgz'
        archive.write_bytes(data)
        with tarfile.open(archive, mode='r:gz') as members:
            files = [item for item in members if PurePosixPath(item.name) == PurePosixPath('cloudflared')]
            if len(files) != 1 or not files[0].isfile() or not 0 < files[0].size < _LIMIT:
                raise ValueError('unexpected reference member')
            with members.extractfile(files[0]) as stream:
                data = stream.read(_LIMIT)
    if hashlib.sha256(data).hexdigest() != info['binary_sha256']:
        raise ValueError('unexpected reference binary digest')
    binary.write_bytes(data)
    binary.chmod(0o700)
    return binary, version


def compare(target: str, version: str, binary: Path) -> None:
    # Measure process creation through --version and exit, NOT line readiness.
    with tempfile.TemporaryDirectory(dir=binary.parent.parent) as folder:
        directory = Path(folder)
        reference, stock_version = _reference(target, directory)
        env = {key: os.environ[key] for key in ('SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP') if key in os.environ}
        env.update(HOME=folder, USERPROFILE=folder, XDG_CONFIG_HOME=folder)
        timings = {reference: [], binary: []}
        for index in range(11):
            for executable in ((reference, binary) if index % 2 == 0 else (binary, reference)):
                start = time.perf_counter_ns()
                value = subprocess.check_output([str(executable), '--version'], timeout=15, cwd=directory, env=env)
                elapsed_ms = (time.perf_counter_ns() - start) / 1e6
                expected = stock_version if executable == reference else version
                if value.split()[:3] != [b'cloudflared', b'version', expected.encode('ascii')]:
                    raise ValueError('unexpected version output')
                if index:
                    timings[executable].append(round(elapsed_ms, 3))
        for exe, samples in timings.items():
            print(json.dumps({'target': target, 'file': exe.name, 'bytes': exe.stat().st_size,
                              'sha256': hashlib.sha256(exe.read_bytes()).hexdigest(),
                              'version_exit_ms': samples, 'median_ms': round(statistics.median(samples), 3)}))
