"""Preparing a cwd must not recreate the directory of a moved installation."""
import errno
import os

from config.home_record import rebase_into_home


def ensure_workdir(path: str, *, refuse_former: bool = False) -> None:
    if rebase_into_home(path) is not None:
        # Other readers may use a still-existing directory. Never race an isdir
        # check with makedirs on this path, even when its owner removes it.
        if not refuse_former and os.path.isdir(path):
            return
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
    os.makedirs(path, exist_ok=True)
