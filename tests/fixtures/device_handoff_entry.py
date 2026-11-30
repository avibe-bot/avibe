"""Recognizable prior-install layout around inert service/UI test entries."""
from pathlib import Path


def prior_install(root: Path) -> Path:
    source = Path(__file__).resolve().parents[2]
    pkg = root / 'vibe'
    pkg.mkdir(parents=True, exist_ok=True)
    (root / 'core').mkdir(exist_ok=True)
    for name in ('core/controller.py', 'vibe/runtime.py'):
        (root / name).symlink_to(source / name)
    return pkg
