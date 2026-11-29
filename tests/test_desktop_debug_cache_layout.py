"""Exercise the archive made by the master step, not a hand-made warm cache."""

import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml


@pytest.mark.parametrize(('layout', 'case'), [
    ('unit', 'valid'), ('unit', 'unhashed'), ('legacy', 'valid'),
    ('unit', 'header only'), ('legacy', 'empty directories'), ('legacy', 'missing deps'),
    ('unit', 'wrong unit'), ('legacy', 'wrong unit'), ('unit', 'wrong crate'),
    ('unit', 'empty library'), ('legacy', 'invalid fingerprint'), ('unit', 'empty fingerprint'),
    ('unit', 'not a library'), ('unit', 'repo full'), ('legacy', 'both limits'),
])
def test_desktop_debug_cache_round_trip(tmp_path, monkeypatch, layout, case):
    workflow = Path(__file__).resolve().parents[1] / '.github/workflows/desktop-shell.yml'
    job = yaml.safe_load(workflow.read_bytes())['jobs']['shell']
    steps = {s['id']: s for s in job['steps'] if 'id' in s}
    cwd = job['defaults']['run']['working-directory']
    producer = tmp_path / 'master'
    consumer = tmp_path / 'pr'
    (consumer / 'desktop').mkdir(parents=True)
    profile = producer / 'desktop/target/debug'
    # Model the build tree after local packages have been cleaned. A package
    # can name its library independently of the package's own name.
    unit = '0123456789abcdef'
    lib_unit = '1000000000000000' if case == 'wrong unit' else unit
    name = 'other' if case == 'wrong crate' else 'dep_lib'
    lib_name = f'lib{name}.rlib' if case == 'unhashed' else f'lib{name}-{lib_unit}.rlib'
    if layout == 'unit':
        fingerprint = f'build/dep-pkg/{unit}/fingerprint/lib-dep_lib'
        library = f'build/dep-pkg/{lib_unit}/out/{lib_name}'
        generated = f'build/dep-pkg/{unit}/out/generated.h'
    else:
        fingerprint = f'.fingerprint/dep-pkg-{unit}/lib-dep_lib'
        library = f'deps/{lib_name}'
        generated = f'build/dep-pkg-{unit}/out/generated.h'
        for directory in ['build', '.fingerprint', 'deps']:
            (profile / directory).mkdir(parents=True)
    expected = {fingerprint: b'c78d9beeaa991ab0', library: b'!<arch>\nfixture', generated: b'header'}
    if case == 'empty directories':
        expected.clear()
    elif case in {'header only', 'missing deps'}:
        del expected[library]
        if case == 'missing deps':
            (profile / 'deps').rmdir()
    elif case == 'empty library':
        expected[library] = b''
    elif case == 'not a library':
        expected[library] = b'not an archive'
    elif case in {'invalid fingerprint', 'empty fingerprint'}:
        expected[fingerprint] = b'not a valid hash' if case == 'invalid fingerprint' else b''
    for path, contents in {**expected, 'examples/local': b'x', 'incremental/state': b'x', 'avibe-desktop': b'x'}.items():
        (profile / path).parent.mkdir(parents=True, exist_ok=True)
        (profile / path).write_bytes(contents)

    monkeypatch.setenv('COPYFILE_DISABLE', '1')  # Exclude host filesystem xattrs from the fixture tar.
    for key, value in {'RUNNER_TEMP': tmp_path, 'RUNNER_OS': 'fixture', 'RUNNER_ARCH': 'fixture',
                       'GITHUB_STEP_SUMMARY': tmp_path / 'summary', 'GITHUB_OUTPUT': tmp_path / 'output',
                       'GITHUB_REPOSITORY': 'example/repo'}.items():
        monkeypatch.setenv(key, str(value))
    # Only the external inventory and package listing are fixtures. Run the
    # producer's real tar, byte measurement, budget decision and staged reader.
    inventory = tmp_path / 'inventory-fixture'
    own = 550_000_000 if case == 'both limits' else 0
    other = 9_000_000_000 if case in {'repo full', 'both limits'} else 0
    sibling = 20_000_000
    inventory.write_text(f'refs/heads/master\tdesktop-pr-debug-v1-fixture-x\t{own}\n'
                         f'refs/heads/master\tdesktop-pr-debug-v1-sibling-y\t{sibling}\n'
                         f'refs/pull/1/merge\tother\t{other}\n')
    script = '''cargo() { [[ "$1" == metadata ]] && echo '{"packages":[]}'; }
    gh() { test "$1" = api && cat "$RUNNER_TEMP/inventory-fixture"; }
    python() { "$FIXTURE_PYTHON" "$@"; }
    ''' + steps['cargo-size']['run']
    result = subprocess.run(['bash', '-c', script], cwd=producer / steps['cargo-size'].get('working-directory', cwd),
                            env={**os.environ, 'FIXTURE_PYTHON': sys.executable}, capture_output=True, text=True)
    if case not in {'valid', 'unhashed', 'repo full', 'both limits'}:
        assert result.returncode != 0 and 'leaving cache cold' in result.stderr
        for file in ['desktop-debug-deps.tar.gz', 'desktop-cache-inventory.tsv', 'desktop-debug-measurement.txt', 'output']:
            assert not (tmp_path / file).exists()
        return
    assert result.returncode == 0, result.stderr
    size = (tmp_path / 'desktop-debug-deps.tar.gz').stat().st_size
    reason = {'repo full': 'repository-headroom', 'both limits': 'existing-host-entries,repository-headroom'}.get(case, 'fits')
    line = (f'Desktop Cargo fixture/fixture: compressed_bytes={size} own_bytes={own} sibling_bytes={sibling} '
            f'used_bytes={own + sibling + other} sibling_reserve=530000000 headroom=800000000 '
            f'host_limit=550000000 repo_limit=10000000000 budget={reason}')
    assert line in result.stdout.splitlines() and line in (tmp_path / 'summary').read_text().splitlines()
    if case == 'repo full':
        assert not (tmp_path / 'output').exists()
        return
    if case == 'both limits':
        assert (tmp_path / 'output').read_text().splitlines() == [f'blocked_bytes={size}']
        return
    assert (tmp_path / 'output').read_text().splitlines() == ['fits=true']
    monkeypatch.chdir(consumer / steps['reuse'].get('working-directory', cwd))
    exec(steps['reuse']['run'], {})
    restored = consumer / 'desktop/target/debug'
    assert {p.relative_to(restored).as_posix(): p.read_bytes() for p in restored.rglob('*') if p.is_file()} == expected
