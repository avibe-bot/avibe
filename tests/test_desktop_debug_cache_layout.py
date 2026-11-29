"""Exercise the archive made by the master step, not a hand-made warm cache."""

import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml


@pytest.mark.parametrize('layout', ['unit', 'legacy', 'incomplete', 'unknown'])
def test_desktop_debug_cache_round_trip(tmp_path, monkeypatch, layout):
    workflow = Path(__file__).resolve().parents[1] / '.github/workflows/desktop-shell.yml'
    job = yaml.safe_load(workflow.read_bytes())['jobs']['shell']
    steps = {s['id']: s for s in job['steps'] if 'id' in s}
    cwd = job['defaults']['run']['working-directory']
    producer = tmp_path / 'master'
    consumer = tmp_path / 'pr'
    (consumer / 'desktop').mkdir(parents=True)
    profile = producer / 'desktop/target/debug'
    # The build tree *after* local packages have been cleaned. Cargo 1.100
    # keeps the fingerprint, artifact and build-script output with their unit.
    if layout == 'unit':
        paths = ['build/dep/0123456789abcdef/fingerprint/lib-dep', 'build/dep/0123456789abcdef/out/libdep.rlib',
                 'build/dep/fedcba9876543210/run/stdout']
    elif layout == 'unknown':
        paths = ['build/unrecognized']
    else:
        paths = ['build/dep-0123456789abcdef/out/generated', '.fingerprint/dep-0123456789abcdef/lib-dep']
        if layout == 'legacy':
            paths.append('deps/libdep.rlib')
    for path in [*paths, 'examples/local', 'incremental/state', 'avibe-desktop']:
        (profile / path).parent.mkdir(parents=True, exist_ok=True)
        (profile / path).write_text(path)

    monkeypatch.setenv('COPYFILE_DISABLE', '1')  # Exclude host filesystem xattrs from the fixture tar.
    for key, value in {'RUNNER_TEMP': tmp_path, 'RUNNER_OS': 'fixture', 'RUNNER_ARCH': 'fixture',
                       'GITHUB_STEP_SUMMARY': tmp_path / 'summary', 'GITHUB_OUTPUT': tmp_path / 'output',
                       'GITHUB_REPOSITORY': 'example/repo'}.items():
        monkeypatch.setenv(key, str(value))
    # Only the external inventory and package listing are fixtures. Run the
    # producer's real tar, byte measurement, budget decision and staged reader.
    script = '''cargo() { [[ "$1" == metadata ]] && echo '{"packages":[]}'; }
    gh() { test "$1" = api; }
    python() { "$FIXTURE_PYTHON" "$@"; }
    ''' + steps['cargo-size']['run']
    result = subprocess.run(['bash', '-c', script], cwd=producer / steps['cargo-size'].get('working-directory', cwd),
                            env={**os.environ, 'FIXTURE_PYTHON': sys.executable}, capture_output=True, text=True)
    if layout in {'incomplete', 'unknown'}:
        assert result.returncode != 0 and 'leaving cache cold' in result.stderr
        assert not (tmp_path / 'output').exists()
        return
    assert result.returncode == 0, result.stderr
    assert (tmp_path / 'output').read_text().splitlines() == ['fits=true']
    monkeypatch.chdir(consumer / steps['reuse'].get('working-directory', cwd))
    exec(steps['reuse']['run'], {})
    restored = consumer / 'desktop/target/debug'
    assert {p.relative_to(restored).as_posix(): p.read_text() for p in restored.rglob('*') if p.is_file()} == {
        path: path for path in paths
    }
