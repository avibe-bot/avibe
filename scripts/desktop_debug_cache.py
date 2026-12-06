"""Pack complete Cargo units for the desktop PR cache, not the entire debug profile."""

import os
from pathlib import Path
import re
import subprocess
import sys

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 unit-test lane; the desktop workflow uses 3.12.
    import tomli as tomllib

# Per-platform registry root closures selected from Cargo.lock and hosted
# desktop-shell timelines to maximize reusable compile coverage within the
# unchanged 100 MB artifact / 550 MB Actions-cache budgets:
# - macOS includes `tokio-rustls` (`tokio` + `ring` C/asm + `rustls`) since
#   `windows-sys` is absent.
# - Windows omits `tokio-rustls`/`rustls` (which pull 4 `windows-sys` units) so
#   the archive stays under the 100 MB bundle limit while keeping the shared wave.
DEFAULT_ROOTS: tuple[str, ...] = ('serde', 'thiserror')
PLATFORM_ROOTS: dict[str, tuple[str, ...]] = {
    'macOS': ('serde', 'thiserror', 'iroh-base', 'dom_query', 'tokio-rustls'),
    'Windows': ('serde', 'thiserror', 'iroh-base', 'dom_query', 'schemars'),
}


def selected_roots(runner_os: str | None = None) -> tuple[str, ...]:
    target_os = os.environ.get('RUNNER_OS') if runner_os is None else runner_os
    return PLATFORM_ROOTS.get(target_os or '', DEFAULT_ROOTS)


def package_names(lock: Path, runner_os: str | None = None) -> set[str]:
    # Keep locked registry inputs only, never workspace crates or consumers.
    # Cargo's directories group *all versions* under the package name.
    by_name = {}
    for package in tomllib.loads(lock.read_text(encoding='utf-8'))['package']:
        by_name.setdefault(package['name'], []).append(package)
    names = set()
    todo = list(selected_roots(runner_os))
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


def main() -> None:
    paths = archive_paths(Path('target/debug'), package_names(Path('Cargo.lock')))
    # Pass the list on stdin, not a potentially oversized Windows command line.
    members = ''.join(path.relative_to('target').as_posix() + '\n' for path in sorted(paths)).encode()
    with Path(sys.argv[1]).open('wb') as out:
        subprocess.run(['tar', '-czf', '-', '-C', 'target', '-T', '-'], input=members, stdout=out, check=True)


if __name__ == '__main__':
    main()
