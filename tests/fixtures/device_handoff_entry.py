"""Recognizable prior-install layout around inert service/UI test entries."""
from contextlib import contextmanager
from pathlib import Path
import subprocess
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
    # A namespace part loses to the regular package from an editable install.
    (pkg / '__init__.py').touch()
    (root / 'core').mkdir(exist_ok=True)
    for name in ('core/controller.py', 'vibe/runtime.py'):
        (root / name).symlink_to(source / name)
    return pkg


def earlier_page(root: Path):
    pkg = prior_install(root)
    (pkg / 'ui_server.py').write_text(
        'import sys, vibe\nfrom pathlib import Path\n'
        f'assert Path(vibe.__file__).resolve().parent == Path({str(pkg.resolve())!r})\n'
        'def run_ui_server(*args):\n'
        '    print("ready", flush=True)\n'
        '    sys.stdin.readline()\n', encoding='utf-8',
    )


@contextmanager
def owned_page(*args, **kwargs):
    """Reap this exact child even when it imports the wrong module or ignores EOF."""
    proc = subprocess.Popen(*args, **kwargs)
    try:
        yield proc
    finally:
        try:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()


def runtime_overlay(root: Path) -> Path:
    """Expose the real package version to runtime in the test child's partial package."""
    from vibe import __version__

    pkg = prior_install(root)
    (pkg/'__init__.py').write_text(
        'from pkgutil import extend_path\n__path__ = extend_path(__path__, __name__)\n'
        f'__version__ = {__version__!r}\n', encoding='utf-8',
    )
    return pkg


def released_publishers(root: Path):
    """Use tagged role writers when present; shallow PR checkouts use the same wire format."""
    import subprocess

    pkg = runtime_overlay(root)
    # Do not write through prior_install's link into the checkout.
    target = pkg/'runtime.py'
    source = target.resolve(strict=True)
    target.unlink()
    released = subprocess.run(['git', 'show', 'v3.2.9:vibe/runtime.py'], cwd=source.parents[1], capture_output=True)
    if released.returncode == 0:
        target.write_bytes(released.stdout)
    else:
        # Keep the current service-lock writer. Model the released role
        # publications in a shallow clone: decimal PID, no birth companion.
        shallow = subprocess.check_output(['git', 'rev-parse', '--is-shallow-repository'], cwd=source.parents[1], text=True).strip()
        assert shallow == 'true', 'acceptance needs the actual release on a full-history checkout'
        target.write_bytes(source.read_bytes() + b'\n\ndef _write_runtime_pid(path, pid):\n    write_atomic(path, str(pid))\n')
    return pkg
