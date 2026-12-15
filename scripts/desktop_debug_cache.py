"""Pack complete Cargo units for the desktop PR cache, not the entire debug profile."""
from __future__ import annotations

import argparse
import lzma
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 unit-test lane; the desktop workflow uses 3.12.
    import tomli as tomllib

# Ordered per-platform registry root closures selected from Cargo.lock and
# hosted desktop-shell timelines to maximize reusable compile coverage within
# the unchanged 199 MB artifact / 550 MB Actions-cache budgets using `.tar.xz`
# (LZMA2 cross-file dictionary deduplicates `.rlib`/`.rmeta` and multi-feature
# `tauri` + `tauri-plugin-*` variants ~2.3x smaller than gzip):
# - Tier 1 covers 100% of compiled third-party registry crates on each OS
#   (including all 3 `tauri` and `tauri-plugin-*` feature variants, `iroh`,
#   `reqwest`, and OS bindings).
# - Lower tiers provide deterministic, strictly downward-closed registry-only
#   fallbacks if a future Cargo.lock bump ever pushes Tier 1 past a byte limit.
DEFAULT_ROOTS: tuple[str, ...] = ('serde', 'thiserror')
PLATFORM_ROOT_TIERS: dict[str, tuple[tuple[str, ...], ...]] = {
    'macOS': (
        (
            'serde', 'thiserror', 'iroh-base', 'dom_query', 'tokio-rustls',
            'tauri', 'tauri-build',
            'tauri-plugin-autostart', 'tauri-plugin-deep-link', 'tauri-plugin-dialog',
            'tauri-plugin-global-shortcut', 'tauri-plugin-notification', 'tauri-plugin-opener',
            'tauri-plugin-single-instance', 'tauri-plugin-window-state',
            'iroh', 'reqwest', 'hyper', 'hyper-util',
            'objc2-authentication-services', 'objc2-local-authentication',
            'objc2-user-notifications', 'objc2-security',
            'keyring', 'zip', 'chrono', 'tar', 'cookie_store',
            'minisign-verify', 'sys-locale', 'xattr', 'async-trait', 'tempfile',
        ),
        (
            'serde', 'thiserror', 'iroh-base', 'dom_query', 'tokio-rustls',
            'iroh', 'reqwest', 'hyper', 'hyper-util',
            'tauri-utils', 'tauri-codegen', 'tauri-macros', 'tauri-build',
            'zip', 'chrono', 'tar', 'cookie_store', 'minisign-verify', 'async-trait', 'tempfile',
        ),
        ('serde', 'thiserror', 'iroh-base', 'dom_query', 'tokio-rustls'),
    ),
    'Windows': (
        (
            'serde', 'thiserror', 'iroh-base', 'dom_query', 'schemars', 'tokio-rustls',
            'tauri', 'tauri-build',
            'tauri-plugin-autostart', 'tauri-plugin-deep-link', 'tauri-plugin-dialog',
            'tauri-plugin-global-shortcut', 'tauri-plugin-notification', 'tauri-plugin-opener',
            'tauri-plugin-single-instance', 'tauri-plugin-window-state',
            'iroh', 'reqwest', 'hyper', 'hyper-util',
            'keyring', 'zip', 'chrono', 'tar', 'cookie_store',
            'minisign-verify', 'sys-locale', 'async-trait', 'tempfile',
            'dirs', 'zeroize', 'windows', 'windows-sys', 'webview2-com',
        ),
        # Intermediate fallback when Windows Tier 1 exceeds the 2 GB raw cap:
        # omitting `iroh` (~83 crates) keeps all three `tauri` + `tauri-plugin-*`
        # feature variants and Win32/WebView2 bindings cached instead of falling
        # straight to the Tauri-less tier (which forces 114 third-party crates +
        # two extra `tauri` passes to recompile cold on every PR).
        (
            'serde', 'thiserror', 'iroh-base', 'dom_query', 'schemars', 'tokio-rustls',
            'tauri', 'tauri-build',
            'tauri-plugin-autostart', 'tauri-plugin-deep-link', 'tauri-plugin-dialog',
            'tauri-plugin-global-shortcut', 'tauri-plugin-notification', 'tauri-plugin-opener',
            'tauri-plugin-single-instance', 'tauri-plugin-window-state',
            'reqwest', 'hyper', 'hyper-util',
            'keyring', 'zip', 'chrono', 'tar', 'cookie_store',
            'minisign-verify', 'sys-locale', 'async-trait', 'tempfile',
            'dirs', 'zeroize', 'windows', 'windows-sys', 'webview2-com',
        ),
        (
            'serde', 'thiserror', 'iroh-base', 'dom_query', 'schemars', 'tokio-rustls',
            'tauri', 'tauri-build',
            'reqwest', 'hyper', 'hyper-util',
            'keyring', 'zip', 'chrono', 'tar', 'cookie_store',
            'minisign-verify', 'sys-locale', 'async-trait', 'tempfile',
            'dirs', 'zeroize', 'windows', 'windows-sys', 'webview2-com',
        ),
        (
            'serde', 'thiserror', 'iroh-base', 'dom_query', 'schemars', 'tokio-rustls',
            'reqwest', 'hyper', 'hyper-util',
            'tauri-utils', 'tauri-codegen', 'tauri-macros', 'tauri-build',
            'zip', 'chrono', 'tar', 'cookie_store', 'minisign-verify', 'async-trait', 'tempfile',
        ),
        ('serde', 'thiserror', 'iroh-base', 'dom_query', 'schemars'),
    ),
}
PLATFORM_ROOTS: dict[str, tuple[str, ...]] = {
    os_name: tiers[0] for os_name, tiers in PLATFORM_ROOT_TIERS.items()
}


def selected_root_tiers(runner_os: str | None = None) -> tuple[tuple[str, ...], ...]:
    target_os = os.environ.get('RUNNER_OS') if runner_os is None else runner_os
    return PLATFORM_ROOT_TIERS.get(target_os or '', (DEFAULT_ROOTS,))


def selected_roots(runner_os: str | None = None) -> tuple[str, ...]:
    return selected_root_tiers(runner_os)[0]


def package_names(
    lock: Path,
    runner_os: str | None = None,
    *,
    roots: tuple[str, ...] | None = None,
) -> set[str]:
    # Keep locked registry inputs only, never workspace crates or consumers.
    # Cargo's directories group *all versions* under the package name.
    by_name: dict[str, list[dict]] = {}
    for package in tomllib.loads(lock.read_text(encoding='utf-8'))['package']:
        by_name.setdefault(package['name'], []).append(package)
    names: set[str] = set()
    todo = list(selected_roots(runner_os) if roots is None else roots)
    while todo:
        name = todo.pop()
        if name in names:
            continue
        packages = by_name.get(name)
        if not packages:
            raise SystemExit(f'Missing cache package {name} in Cargo.lock; leaving cache cold.')
        names.add(name)
        for package in packages:
            if not package.get('source', '').startswith(('registry+', 'sparse+')):
                raise SystemExit(f'Non-registry package {name} in cache selection; leaving cache cold.')
            todo.extend(dep.split()[0] for dep in package.get('dependencies', ()))
    return names


def has_library(marker: Path, unit: str, output: Path, legacy: bool) -> bool:
    if marker.is_symlink() or not marker.is_file() or marker.stat().st_size != 16:
        return False
    if not re.fullmatch(b'[0-9a-f]{16}', marker.read_bytes()):
        return False
    crate = marker.name.removeprefix('lib-')
    files = [output / f'lib{crate}-{unit}.rlib']
    if not legacy:
        files.append(output / f'lib{crate}.rlib')
    for lib in files:
        if not lib.is_symlink() and lib.is_file() and lib.stat().st_size > 8:
            with lib.open('rb') as f:
                if f.read(8) == b'!<arch>\n':
                    return True
    return False


def archive_paths(profile: Path, names: set[str]) -> list[Path]:
    build = profile / 'build'
    fingerprints = profile / '.fingerprint'
    deps = profile / 'deps'
    legacy = fingerprints.exists() or deps.exists()
    paths = []
    found_library = False
    if legacy and build.is_dir() and fingerprints.is_dir() and deps.is_dir():
        # The legacy layout splits each unit across three roots. Match the
        # package exactly (serde vs serde-derive), and the complete artifact
        # suffix by unit ID (.d, .rmeta, proc macros, .dll.lib, etc.).
        units = set()
        for folder in fingerprints.iterdir():
            name, _, unit = folder.name.rpartition('-')
            if name in names and re.fullmatch('[0-9a-f]{16}', unit):
                units.add(unit)
                paths.append(folder)
                script = build / folder.name
                if script.is_dir():
                    paths.append(script)
                found_library |= any(has_library(m, unit, deps, True) for m in folder.glob('lib-*'))
        for path in deps.iterdir():
            match = re.search(r'[-_]([0-9a-f]{16})(?:\.|$)', path.name)
            if match and match[1] in units:
                paths.append(path)
    elif not legacy and build.is_dir():
        for name in sorted(names):
            package = build / name
            if package.is_dir():
                paths.append(package)  # All feature variants, script runs, fingerprints and outputs.
                for marker in package.glob('*/fingerprint/lib-*'):
                    unit = marker.parents[1]
                    if re.fullmatch('[0-9a-f]{16}', unit.name) and has_library(marker, unit.name, unit / 'out', False):
                        found_library = True
                        break
    if not found_library:
        raise SystemExit('No selected Cargo dependency library and fingerprint; leaving cache cold.')
    return paths


def uncompressed_bytes(paths: list[Path]) -> int:
    total = 0
    for path in paths:
        if path.is_symlink():
            continue
        if path.is_file():
            total += path.stat().st_size
        elif path.is_dir():
            for root, _dirs, files in os.walk(path, followlinks=False):
                root_path = Path(root)
                for filename in files:
                    entry = root_path / filename
                    if not entry.is_symlink():
                        try:
                            total += entry.stat().st_size
                        except OSError:
                            continue
    return total


def write_tar_xz(paths: list[Path], output_path: Path, *, target_root: Path = Path('target')) -> int:
    """Create a `.tar.xz` archive of `paths` relative to `target_root`."""
    members = ''.join(path.relative_to(target_root).as_posix() + '\n' for path in sorted(paths))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='desktop-cache-pack-', dir=output_path.parent) as tmp_dir:
        tmp_root = Path(tmp_dir)
        manifest = tmp_root / 'members.txt'
        # Always write LF-only bytes so MSYS2 GNU `tar -T` on Windows never sees `\r`.
        manifest.write_bytes(members.encode('utf-8'))
        tmp_archive = tmp_root / 'archive.tar.xz'

        tar_err_path = tmp_root / 'tar.stderr'
        xz_bin = shutil.which('xz')
        if xz_bin:
            with tar_err_path.open('wb') as tar_err_fh:
                tar_proc = subprocess.Popen(
                    ['tar', '-cf', '-', '-C', str(target_root), '-T', str(manifest)],
                    stdout=subprocess.PIPE,
                    stderr=tar_err_fh,
                )
                assert tar_proc.stdout is not None
                try:
                    with tmp_archive.open('wb') as out_fh:
                        xz_proc = subprocess.Popen(
                            [xz_bin, '-T0', '-6', '-c'],
                            stdin=tar_proc.stdout,
                            stdout=out_fh,
                            stderr=subprocess.PIPE,
                        )
                        tar_proc.stdout.close()
                        _, xz_err = xz_proc.communicate()
                    tar_proc.wait()
                except Exception:
                    tar_proc.kill()
                    tar_proc.wait()
                    raise
            if tar_proc.returncode != 0:
                raise subprocess.CalledProcessError(
                    tar_proc.returncode, 'tar', stderr=tar_err_path.read_bytes(),
                )
            if xz_proc.returncode != 0:
                raise subprocess.CalledProcessError(xz_proc.returncode, xz_bin, stderr=xz_err)
        else:
            with tar_err_path.open('wb') as tar_err_fh:
                tar_proc = subprocess.Popen(
                    ['tar', '-cf', '-', '-C', str(target_root), '-T', str(manifest)],
                    stdout=subprocess.PIPE,
                    stderr=tar_err_fh,
                )
                assert tar_proc.stdout is not None
                try:
                    with lzma.open(tmp_archive, 'wb', preset=3) as out_fh:
                        while True:
                            chunk = tar_proc.stdout.read(1024 * 1024)
                            if not chunk:
                                break
                            out_fh.write(chunk)
                    tar_proc.stdout.close()
                    tar_proc.wait()
                except Exception:
                    tar_proc.kill()
                    tar_proc.wait()
                    raise
            if tar_proc.returncode != 0:
                raise subprocess.CalledProcessError(
                    tar_proc.returncode, 'tar', stderr=tar_err_path.read_bytes(),
                )

        size = tmp_archive.stat().st_size
        tmp_archive.replace(output_path)
        return size


def pack_best_tier(
    *,
    lock: Path,
    profile: Path,
    output_path: Path,
    runner_os: str | None = None,
    max_bytes: int | None = None,
    max_uncompressed_bytes: int | None = None,
) -> tuple[int, int, int, int]:
    """Pack the richest registry tier that fits within byte limits.

    Returns (tier_index_1based, package_count, raw_bytes, compressed_bytes).
    """
    tiers = selected_root_tiers(runner_os)
    target_root = profile.parent
    last_idx = len(tiers) - 1
    output_path.unlink(missing_ok=True)
    for idx, roots in enumerate(tiers):
        names = package_names(lock, runner_os=runner_os, roots=roots)
        paths = archive_paths(profile, names)
        raw_bytes = uncompressed_bytes(paths)
        if max_uncompressed_bytes is not None and raw_bytes > max_uncompressed_bytes:
            print(
                f'Desktop Cargo pack: tier {idx + 1}/{len(tiers)} raw_bytes={raw_bytes} '
                f'exceeds max_uncompressed_bytes={max_uncompressed_bytes}; skipping tier.',
                file=sys.stderr,
            )
            continue
        compressed = write_tar_xz(paths, output_path, target_root=target_root)
        fits_compressed = max_bytes is None or compressed <= max_bytes
        fits_uncompressed = max_uncompressed_bytes is None or raw_bytes <= max_uncompressed_bytes
        if fits_uncompressed and (fits_compressed or idx == last_idx):
            print(
                f'Desktop Cargo pack: tier={idx + 1}/{len(tiers)} packages={len(names)} '
                f'raw_bytes={raw_bytes} compressed_bytes={compressed}',
                file=sys.stderr,
            )
            return idx + 1, len(names), raw_bytes, compressed
        output_path.unlink(missing_ok=True)
        print(
            f'Desktop Cargo pack: tier {idx + 1}/{len(tiers)} compressed_bytes={compressed} '
            f'exceeds max_bytes={max_bytes}; trying smaller tier.',
            file=sys.stderr,
        )
    output_path.unlink(missing_ok=True)
    raise SystemExit('All cache tiers exceed max_uncompressed_bytes; leaving cache cold.')


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--max-bytes', type=int, default=None)
    parser.add_argument('--max-uncompressed-bytes', type=int, default=None)
    args = parser.parse_args(argv)
    pack_best_tier(
        lock=Path('Cargo.lock'),
        profile=Path('target/debug'),
        output_path=args.output,
        max_bytes=args.max_bytes,
        max_uncompressed_bytes=args.max_uncompressed_bytes,
    )


if __name__ == '__main__':
    main()
