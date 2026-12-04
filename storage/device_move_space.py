"""Space for the one-way device move, independent of the size of the database."""
from shutil import disk_usage


MOVE_FLOOR = 256 * 1024 * 1024


def move_has_space(main, health_dir):
    # An absent store will be created on its parent filesystem.
    return all(disk_usage(p).free >= MOVE_FLOOR for p in
               (main.parent, health_dir if health_dir.exists() else health_dir.parent))
