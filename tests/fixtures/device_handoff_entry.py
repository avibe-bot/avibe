"""Recognizable prior-install layout around inert service/UI test entries."""
from pathlib import Path
import time

from vibe.device_cutover_processes import _PATH_BIRTH_MARGIN


def settle_launch_files():
    """Finish staging before a real child is born, even if its birth clock rounds down."""
    time.sleep(_PATH_BIRTH_MARGIN + 2)


def fixture_birth():
    """A synthetic observation whose launch is clearly later than the staged files."""
    return time.time() + _PATH_BIRTH_MARGIN + 2


def after_fixture_birth(born):
    # A real mutation must be distinguishable even with a coarse filesystem clock.
    time.sleep(max(0, born + 2.1 - time.time()))


def prior_install(root: Path) -> Path:
    source = Path(__file__).resolve().parents[2]
    pkg = root / 'vibe'
    pkg.mkdir(parents=True, exist_ok=True)
    (root / 'core').mkdir(exist_ok=True)
    for name in ('core/controller.py', 'vibe/runtime.py'):
        (root / name).symlink_to(source / name)
    return pkg
