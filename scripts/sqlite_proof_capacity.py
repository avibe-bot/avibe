"""Admission and measurement for the disposable SQLite release-proof volume."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import sys


MIB = 1024 * 1024
# Enough separation to tell a full allocated main image from available space.
MIN_PRODUCT_FLOOR = 256 * MIB
MAIN_GAP = 64 * MIB
FLOOR_HEADROOM = 4 * MIB
_RESERVE = '.sqlite-proof-reserve'


def _mounts():
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        entry, fs = line.split(' - ', 1)
        _, _, device, root, path, options, *_ = entry.split()
        kind, origin, _ = fs.split()
        path = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), path)
        yield device, root, Path(path), options.split(','), kind, origin


def verify_volume(volume: Path) -> int:
    if sys.platform != 'linux' or os.getuid() == 0 or os.geteuid() != os.getuid():
        raise RuntimeError('The capacity proof needs an unprivileged Linux runner')
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
    if (status.get('NoNewPrivs', '').strip() != '1'
            or any(int(status.get(key, '1'), 16) for key in ('CapEff', 'CapPrm', 'CapAmb'))):
        raise RuntimeError('The capacity proof must run without effective or obtainable privileges')
    if any(key in ('GH_TOKEN', 'GITHUB_TOKEN') or key.startswith(('ACTIONS_', 'OIDC')) for key in os.environ):
        raise RuntimeError('A credential variable reached the capacity proof')
    volume = volume.resolve(strict=True)
    entry = volume.stat()
    device = f'{os.major(entry.st_dev)}:{os.minor(entry.st_dev)}'
    mounted = False
    for number, root, path, options, kind, origin in _mounts():
        if (path == volume and root == '/' and number == device and kind == 'ext4'
               and re.fullmatch(r'/dev/loop[0-9]+', origin) and {'rw', 'nodev', 'nosuid'} <= set(options)):
            mounted = True
        if 'rw' in options and path != volume:
            raise RuntimeError('Unexpected writable mount in the capacity-proof namespace')
    if not mounted or entry.st_uid != os.getuid() or not os.access(volume, os.W_OK | os.X_OK):
        raise RuntimeError('The capacity proof requires a dedicated writable ext4 loop mount')
    return entry.st_dev


def _volume_numbers(fs: os.statvfs_result, floor: int, allocated: int) -> dict:
    unit = fs.f_frsize
    return {'floor_bytes': floor, 'main_allocated_bytes': allocated, 'available_bytes': fs.f_bavail * unit,
            'volume_usable_bytes': fs.f_blocks * unit, 'used_bytes_before': (fs.f_blocks - fs.f_bfree) * unit,
            'filesystem_block_bytes': unit}


def volume_numbers(volume: Path, floor: int, allocated: int) -> dict:
    return _volume_numbers(os.statvfs(volume), floor, allocated)


def _check_destinations(volume: Path, home: Path, env: dict, device: int) -> None:
    for target in (home, home / 'state', home / 'state/mobile', home / 'state/backups',
                   *(Path(env[key]) for key in ('HOME', 'AVIBE_HOME', 'TMPDIR', 'SQLITE_TMPDIR', 'XDG_RUNTIME_DIR',
                                                'XDG_DATA_HOME', 'XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME'))):
        if not target.resolve().is_relative_to(volume) or target.is_symlink():
            raise RuntimeError('Proof destination escapes the bounded volume')
        existing = target if target.exists() else target.parent
        if existing.stat().st_dev != device:
            raise RuntimeError('Proof destination is not on the bounded volume')


def allocated_main(db: Path, device: int) -> int:
    entry = db.lstat()
    if (entry.st_dev != device or not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1
            or entry.st_blocks * 512 < entry.st_size):
        raise RuntimeError('Proof main database must be a fully allocated single file on the volume')
    return entry.st_blocks * 512


def check_window(volume: Path, db: Path, floor: int, *, stage: str = 'reserve baseline') -> dict:
    if type(floor) is not int or floor < MIN_PRODUCT_FLOOR:
        raise RuntimeError('The measured floor is below the product minimum')
    allocated = allocated_main(db, volume.stat().st_dev)
    numbers = volume_numbers(volume, floor, allocated)
    free = numbers['available_bytes']
    upper = floor + FLOOR_HEADROOM + numbers['filesystem_block_bytes']
    gap = allocated - free
    violations = []
    if free < floor:
        violations.append('lower bound')
    if free > upper:
        violations.append('upper bound')
    if gap < MAIN_GAP:
        violations.append('main-gap')
    if violations:
        facts = dict(numbers, stage=stage, upper_bound_bytes=upper, observed_main_gap_bytes=gap,
                     required_main_gap_bytes=MAIN_GAP, violations=violations)
        raise RuntimeError(f'Actual free space is outside the proof window: {json.dumps(facts)}')
    return numbers


def file_allocations(volume: Path) -> dict[str, int]:
    """Physical bytes for files, directories and links, without following links or opening files."""
    def walk_error(error):
        # mkfs creates this empty, root-only directory on the fresh proof volume.
        if not (isinstance(error, PermissionError) and error.filename is not None
                and Path(error.filename) == volume / 'lost+found'):
            raise error

    sizes = {'.': volume.lstat().st_blocks * 512}
    for directory, dirs, names in os.walk(volume, onerror=walk_error, followlinks=False):
        for name in (*dirs, *names):
            path = Path(directory, name)
            relative = str(path.relative_to(volume))
            if relative == _RESERVE:
                continue
            try:
                entry = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(entry.st_mode) or stat.S_ISDIR(entry.st_mode) or stat.S_ISLNK(entry.st_mode):
                sizes[relative] = entry.st_blocks * 512
    return sizes


def allocation_changes(before: dict[str, int], after: dict[str, int]) -> list[dict]:
    changes = [dict(path=path, before_bytes=before.get(path), after_bytes=after.get(path),
                    delta_bytes=after.get(path, 0) - before.get(path, 0))
               for path in before.keys() | after.keys() if before.get(path) != after.get(path)]
    return sorted(changes, key=lambda change: (-abs(change['delta_bytes']), change['path']))[:20]


@contextmanager
def constrain(volume: Path, home: Path, env: dict, *, floor: int):
    """Leave a narrow free-space window, without filling any backing filesystem."""
    if type(floor) is not int or floor < MIN_PRODUCT_FLOOR:
        raise RuntimeError('The measured floor is below the product minimum')
    volume = volume.resolve(strict=True)
    device = verify_volume(volume)
    _check_destinations(volume, home, env, device)
    # Settle earlier writes (including the transplanted main DB) outside the measured window.
    os.sync()
    allocated = allocated_main(home / 'state/vibe.sqlite', device)
    target = floor + FLOOR_HEADROOM
    if allocated - target < MAIN_GAP:
        raise RuntimeError('The physically allocated main database is too small for the capacity proof')
    fs = os.statvfs(volume)
    unit = fs.f_frsize
    amount = (fs.f_bavail * unit - target) // unit * unit
    if amount <= 0:
        raise RuntimeError('Not enough starting capacity on the disposable volume')
    ballast = volume / _RESERVE
    with ballast.open('xb') as file:
        try:
            os.posix_fallocate(file.fileno(), 0, amount)
            os.fsync(file.fileno())
            if os.fstat(file.fileno()).st_blocks * 512 < amount:
                raise RuntimeError('Capacity reserve was not physically allocated')
            yield check_window(volume, home / 'state/vibe.sqlite', floor)
        finally:
            ballast.unlink()
