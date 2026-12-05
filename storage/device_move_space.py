"""Space for the one-way device move, independent of the size of the database."""
from shutil import disk_usage
from stat import S_ISDIR, S_ISREG


MOVE_FLOOR = 256 * 1024 * 1024


def _health_bytes(directory):
    # Read metadata only. Never follow a redirected Health directory or file.
    try:
        if not S_ISDIR(directory.lstat().st_mode):
            return 0
    except FileNotFoundError:
        return 0
    size = 0
    for name in ('mobile.sqlite3', 'mobile.sqlite3-wal'):
        try:
            entry = (directory / name).lstat()
        except FileNotFoundError:
            continue
        if S_ISREG(entry.st_mode):
            size += entry.st_size
    return size


def move_has_space(main, health_dir):
    # The staged copy is on main's volume; keep the existing Health volume floor.
    return (disk_usage(main.parent).free >= max(MOVE_FLOOR, _health_bytes(health_dir))
            and disk_usage(health_dir if health_dir.exists() else health_dir.parent).free >= MOVE_FLOOR)
