"""Exercise the archive made by the master step, not a hand-made warm cache."""

import json
import os
import random
import shutil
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
    ('unit', 'not a library'), ('unit', 'repo full'), ('legacy', 'both limits'), ('unit', 'path collision'),
])
def test_desktop_debug_cache_round_trip(tmp_path, monkeypatch, layout, case):
    repo = Path(__file__).resolve().parents[1]
    workflow = repo / '.github/workflows/desktop-shell.yml'
    job = yaml.safe_load(workflow.read_bytes())['jobs']['shell']
    steps = {s['id']: s for s in job['steps'] if 'id' in s}
    cwd = job['defaults']['run']['working-directory']
    producer = tmp_path / 'master'
    consumer = tmp_path / 'pr'
    (consumer / 'desktop').mkdir(parents=True)
    (producer / 'desktop').mkdir(parents=True)
    (producer / 'scripts').mkdir()
    shutil.copyfile(repo / 'desktop/Cargo.lock', producer / 'desktop/Cargo.lock')
    if case == 'path collision':
        with (producer / 'desktop/Cargo.lock').open('a') as lock:
            lock.write('\n[[package]]\nname = "syn"\nversion = "0.0.1"\n')
    shutil.copyfile(repo / 'scripts/desktop_debug_cache.py', producer / 'scripts/desktop_debug_cache.py')
    shutil.copyfile(repo / 'scripts/ci_desktop_debug_artifact.py', producer / 'scripts/ci_desktop_debug_artifact.py')
    profile = producer / 'desktop/target/debug'
    # Model library, build-script and proc-macro outputs after local package cleanup.
    unit = '0123456789abcdef'
    lib_unit = '1000000000000000' if case == 'wrong unit' else unit
    name = 'other' if case == 'wrong crate' else 'syn'
    lib_name = f'lib{name}.rlib' if case == 'unhashed' else f'lib{name}-{lib_unit}.rlib'
    if layout == 'unit':
        fingerprint = f'build/syn/{unit}/fingerprint/lib-syn'
        library = f'build/syn/{lib_unit}/out/{lib_name}'
        generated = f'build/syn/{unit}/out/generated.h'
    else:
        fingerprint = f'.fingerprint/syn-{unit}/lib-syn'
        library = f'deps/{lib_name}'
        generated = f'build/syn-{unit}/out/generated.h'
        for directory in ['build', '.fingerprint', 'deps']:
            (profile / directory).mkdir(parents=True)
    expected = {fingerprint: b'c78d9beeaa991ab0', library: b'!<arch>\nfixture', generated: b'header'}
    # Script execution, generated source, metadata and proc-macro binaries are
    # part of the selection too; only the matched .rlib proves eligibility.
    extra = 'a49b1098754321ef'
    if layout == 'unit':
        expected.update({f'build/serde_derive/{extra}/out/serde_derive-{extra}.dll': b'dll',
                         f'build/proc-macro2/{extra}/run/root-output': b'out-directory',
                         f'build/proc-macro2/{extra}/out/generated.rs': b'generated'})
        unwanted = f'build/serde-unrelated/{extra}/out/bulk'
        outside = f'build/unrelated/{unit}/fingerprint/lib-unrelated'
        outside_lib = f'build/unrelated/{unit}/out/libunrelated-{unit}.rlib'
    else:
        expected.update({f'.fingerprint/serde_derive-{extra}/lib-serde_derive': b'fingerprint',
                         f'deps/serde_derive-{extra}.dll.lib': b'import library',
                         f'deps/syn-{unit}.d': b'dep-info', f'deps/libsyn-{unit}.rmeta': b'rmeta'})
        unwanted = 'deps/libserde_unrelated-1212121212121212.rlib'
        outside = '.fingerprint/unrelated-3434343434343434/lib-unrelated'
        outside_lib = 'deps/libunrelated-3434343434343434.rlib'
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
    noise = random.Random(42).randbytes(32 * 1024)
    omitted = {unwanted: noise, outside: b'abcddcba01234567', outside_lib: b'!<arch>\noutside',
               'examples/local': b'x', 'incremental/state': b'x', 'avibe-desktop': b'x'}
    # The incomplete legacy fixture must not accidentally recreate deps.
    if case == 'missing deps':
        omitted = {k: v for k, v in omitted.items() if not k.startswith('deps/')}
        expected = {k: v for k, v in expected.items() if not k.startswith('deps/')}
    for path, contents in (omitted | expected).items():
        (profile / path).parent.mkdir(parents=True, exist_ok=True)
        (profile / path).write_bytes(contents)

    monkeypatch.setenv('COPYFILE_DISABLE', '1')  # Exclude host filesystem xattrs from the fixture tar.
    for key, value in {'RUNNER_TEMP': tmp_path, 'RUNNER_OS': 'macOS', 'RUNNER_ARCH': 'ARM64',
                       'GITHUB_STEP_SUMMARY': tmp_path / 'summary', 'GITHUB_OUTPUT': tmp_path / 'output',
                       'GITHUB_REPOSITORY': 'example/repo', 'GITHUB_EVENT_NAME': 'push',
                       'GITHUB_REF': 'refs/heads/master'}.items():
        monkeypatch.setenv(key, str(value))
    # Only the external inventory and package listing are fixtures. Run the
    # producer's real tar, byte measurement, budget decision and staged reader.
    inventory = tmp_path / 'inventory-fixture.json'
    own = 550_000_000 if case == 'both limits' else 0
    other = 9_000_000_000 if case in {'repo full', 'both limits'} else 0
    sibling = 20_000_000
    digest = 'a' * 64
    rows = [
        {'id': 1, 'ref': 'refs/heads/master', 'key': f'desktop-pr-debug-v1-macOS-ARM64-{digest}-1-1', 'size_in_bytes': own},
        {'id': 2, 'ref': 'refs/heads/master', 'key': f'desktop-pr-debug-v1-Windows-X64-{digest}-1-1', 'size_in_bytes': sibling},
        {'id': 3, 'ref': 'refs/pull/1/merge', 'key': 'other', 'size_in_bytes': other},
    ]
    inventory.write_text(json.dumps({'total_count': len(rows), 'actions_caches': rows}), encoding='utf-8')
    fake_bin = tmp_path / 'fake-bin'
    fake_bin.mkdir()
    gh_shim = fake_bin / 'gh'
    gh_shim.write_text(
        f'#!{sys.executable}\n'
        'import os, pathlib, sys\n'
        'assert sys.argv[1] == "api"\n'
        'body = pathlib.Path(os.environ["RUNNER_TEMP"], "inventory-fixture.json").read_text(encoding="utf-8")\n'
        'sys.stdout.write("HTTP/2.0 200 OK\\nDate: Fri, 04 Dec 2026 12:00:00 GMT\\n\\n" + body)\n',
        encoding='utf-8',
    )
    gh_shim.chmod(0o755)
    script = '''cargo() { [[ "$1" == metadata ]] && echo '{"packages":[]}'; }
    python() { "$FIXTURE_PYTHON" "$@"; }
    ''' + steps['cargo-size']['run']
    result = subprocess.run(['bash', '-c', script], cwd=producer / steps['cargo-size'].get('working-directory', cwd),
                            env={**os.environ, 'FIXTURE_PYTHON': sys.executable, 'PATH': f"{fake_bin}{os.pathsep}{os.environ['PATH']}"},
                            capture_output=True, text=True)
    if case not in {'valid', 'unhashed', 'repo full', 'both limits'}:
        assert result.returncode != 0 and 'leaving cache cold' in result.stderr
        for file in ['desktop-debug-deps.tar.xz', 'desktop-cache-inventory.tsv', 'desktop-debug-measurement.txt', 'output']:
            assert not (tmp_path / file).exists()
        return
    assert result.returncode == 0, result.stderr
    size = (tmp_path / 'desktop-debug-deps.tar.xz').stat().st_size
    assert size < len(noise)  # The whole tree cannot meet this fixture bound, even compressed.
    reason = {'repo full': 'repository-headroom', 'both limits': 'existing-host-entries,repository-headroom'}.get(case, 'fits')
    line = (f'Desktop Cargo macOS/ARM64: compressed_bytes={size} own_bytes={own} sibling_bytes={sibling} '
            f'used_bytes={own + sibling + other} sibling_reserve=530000000 headroom=800000000 '
            f'host_limit=550000000 repo_limit=10000000000 budget={reason}')
    assert line in result.stdout.splitlines() and line in (tmp_path / 'summary').read_text().splitlines()
    if case in {'repo full', 'both limits'}:
        assert (tmp_path / 'output').read_text().splitlines() == ['artifact_fits=true']
        return
    assert (tmp_path / 'output').read_text().splitlines() == ['artifact_fits=true', 'fits=true']
    monkeypatch.chdir(consumer / steps['reuse'].get('working-directory', cwd))
    exec(steps['reuse']['run'], {})
    restored = consumer / 'desktop/target/debug'
    assert {p.relative_to(restored).as_posix(): p.read_bytes() for p in restored.rglob('*') if p.is_file()} == expected


def test_platform_registry_subgraph_selection_stays_registry_only_and_platform_tuned(tmp_path):
    from scripts import desktop_debug_cache as cache

    lock = Path(__file__).resolve().parents[1] / 'desktop/Cargo.lock'
    mac = cache.package_names(lock, runner_os='macOS')
    win = cache.package_names(lock, runner_os='Windows')
    default = cache.package_names(lock, runner_os='')

    assert {
        'serde', 'thiserror', 'syn', 'iroh-base', 'dom_query', 'html5ever',
        'tokio-rustls', 'tokio', 'rustls', 'ring',
        'tauri', 'tauri-runtime-wry', 'wry', 'tao',
        'tauri-plugin-single-instance', 'tauri-plugin-window-state',
        'iroh', 'noq-proto', 'reqwest', 'hyper',
        'objc2-foundation', 'objc2-app-kit', 'objc2-web-kit',
    } <= mac
    assert {
        'serde', 'thiserror', 'syn', 'iroh-base', 'dom_query', 'html5ever', 'schemars',
        'tokio-rustls', 'tokio', 'rustls', 'ring',
        'tauri', 'tauri-plugin-single-instance', 'iroh', 'reqwest',
    } <= win
    assert {'avibe-desktop', 'avibe-runtime-host', 'avibe-computer-use-windows'}.isdisjoint(mac | win)
    assert {'serde', 'thiserror', 'syn'} <= default and 'iroh-base' not in default

    # Every fallback tier is strictly downward-closed, registry-only, and a subset of Tier 1.
    for runner_os in ('macOS', 'Windows'):
        tiers = cache.selected_root_tiers(runner_os)
        assert len(tiers) >= 2
        tier_sets = [cache.package_names(lock, runner_os=runner_os, roots=roots) for roots in tiers]
        for smaller, larger in zip(tier_sets[1:], tier_sets):
            assert smaller < larger
            assert {'avibe-desktop', 'avibe-runtime-host', 'avibe-computer-use-windows'}.isdisjoint(smaller)
    # Windows Tier 2 keeps Tauri + all plugins + Win32/WebView2 bindings when Tier 1
    # exceeds the 2 GB raw cap, instead of dropping straight to the Tauri-less tier.
    win_tiers = cache.selected_root_tiers('Windows')
    win_tier2 = cache.package_names(lock, runner_os='Windows', roots=win_tiers[1])
    assert {
        'tauri', 'tauri-plugin-single-instance', 'tauri-plugin-window-state',
        'windows', 'windows-sys', 'webview2-com', 'reqwest',
    } <= win_tier2
    assert 'iroh' not in win_tier2
    win_compact = cache.package_names(lock, runner_os='Windows', roots=win_tiers[-1])
    assert {'windows-sys', 'windows', 'webview2-com'}.isdisjoint(win_compact)

    missing_lock = tmp_path / 'Cargo.lock'
    missing_lock.write_text('[[package]]\nname = "serde"\nversion = "1.0.0"\nsource = "registry+https://github.com/rust-lang/crates.io-index"\n', encoding='utf-8')
    with pytest.raises(SystemExit, match='leaving cache cold'):
        cache.package_names(missing_lock, runner_os='macOS')

    non_reg_lock = tmp_path / 'NonReg.lock'
    non_reg_lock.write_text(
        lock.read_text(encoding='utf-8') + '\n[[package]]\nname = "dom_query"\nversion = "0.0.0-local"\n',
        encoding='utf-8',
    )
    with pytest.raises(SystemExit, match='Non-registry package dom_query'):
        cache.package_names(non_reg_lock, runner_os='Windows')


@pytest.mark.parametrize('use_cli_xz', [True, False])
def test_pack_best_tier_falls_back_on_byte_limits_and_works_without_xz_binary(tmp_path, monkeypatch, use_cli_xz):
    import tarfile
    from scripts import desktop_debug_cache as cache

    repo = Path(__file__).resolve().parents[1]
    lock = repo / 'desktop/Cargo.lock'
    profile = tmp_path / 'target/debug'
    unit = '0123456789abcdef'

    # Populate one baseline crate (`syn`, present in every tier) and one Tier-1-only
    # heavy crate (`tauri`) with incompressible random bytes so Tier 1 exceeds the
    # tight cap while Tier 2/3 fit cleanly.
    baseline_files = {
        f'build/syn/{unit}/fingerprint/lib-syn': b'c78d9beeaa991ab0',
        f'build/syn/{unit}/out/libsyn-{unit}.rlib': b'!<arch>\nfixture',
    }
    tier1_only_files = {
        f'build/tauri/{unit}/fingerprint/lib-tauri': b'a1b2c3d4e5f60718',
        f'build/tauri/{unit}/out/libtauri-{unit}.rlib': b'!<arch>\n' + random.Random(7).randbytes(64 * 1024),
    }
    for rel, content in (baseline_files | tier1_only_files).items():
        target = profile / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    monkeypatch.setenv('COPYFILE_DISABLE', '1')
    if not use_cli_xz:
        monkeypatch.setattr(cache.shutil, 'which', lambda _name: None)

    out_archive = tmp_path / 'out.tar.xz'
    tier_idx, _pkg_count, raw_bytes, comp_bytes = cache.pack_best_tier(
        lock=lock,
        profile=profile,
        output_path=out_archive,
        runner_os='macOS',
        max_bytes=16 * 1024,
        max_uncompressed_bytes=32 * 1024,
    )
    assert tier_idx > 1
    assert raw_bytes <= 32 * 1024
    assert comp_bytes <= 16 * 1024
    with tarfile.open(out_archive, 'r:xz') as tar:
        names = set(tar.getnames())
    assert any('build/syn/' in name for name in names)
    assert not any('build/tauri/' in name for name in names)


def test_write_tar_xz_manifest_uses_lf_only_without_cr_bytes(tmp_path, monkeypatch):
    from scripts import desktop_debug_cache as cache

    target_root = tmp_path / 'target'
    dep = target_root / 'debug/build/syn/0123456789abcdef/out/libsyn-0123456789abcdef.rlib'
    dep.parent.mkdir(parents=True)
    dep.write_bytes(b'!<arch>\nfixture')

    captured_manifests: list[bytes] = []
    real_popen = cache.subprocess.Popen

    def spy_popen(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == 'tar' and '-T' in cmd:
            manifest_path = Path(cmd[cmd.index('-T') + 1])
            captured_manifests.append(manifest_path.read_bytes())
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setenv('COPYFILE_DISABLE', '1')
    monkeypatch.setattr(cache.subprocess, 'Popen', spy_popen)

    out_archive = tmp_path / 'lf-only.tar.xz'
    cache.write_tar_xz([target_root / 'debug/build/syn'], out_archive, target_root=target_root)
    assert len(captured_manifests) == 1
    assert b'\r' not in captured_manifests[0]
    assert captured_manifests[0] == b'debug/build/syn\n'


def test_pack_best_tier_fails_closed_when_all_tiers_exceed_max_uncompressed_bytes(tmp_path, monkeypatch):
    from scripts import desktop_debug_cache as cache

    repo = Path(__file__).resolve().parents[1]
    lock = repo / 'desktop/Cargo.lock'
    profile = tmp_path / 'target/debug'
    unit = '0123456789abcdef'
    for rel, content in {
        f'build/syn/{unit}/fingerprint/lib-syn': b'c78d9beeaa991ab0',
        f'build/syn/{unit}/out/libsyn-{unit}.rlib': b'!<arch>\n' + (b'x' * 4096),
    }.items():
        target = profile / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    monkeypatch.setenv('COPYFILE_DISABLE', '1')
    out_archive = tmp_path / 'oversize.tar.xz'
    out_archive.write_bytes(b'stale')
    with pytest.raises(SystemExit, match='max_uncompressed_bytes'):
        cache.pack_best_tier(
            lock=lock,
            profile=profile,
            output_path=out_archive,
            runner_os='macOS',
            max_bytes=199_000_000,
            max_uncompressed_bytes=1024,
        )
    assert not out_archive.exists()
