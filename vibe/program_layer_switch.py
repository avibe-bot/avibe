"""One change of program, from inside the restart job that makes it.

`restart_supervisor` stops and starts Avibe as for any restart and asks this
object at the points where a change of program differs: what must be true
before anything stops, the database copy once nothing writes, which program is
started, and what the new one has to show before it is the program every later
start runs. The job itself stays the program that is being left.

Until `ready` returns nothing, the pointer names the old program, so whatever
interrupts the job, the next start runs what ran before.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import IO, Any

from core.process_isolation import isolated_subprocess_kwargs
from core.program_layer import SEALED, LayerError, ProgramLayers, layer_sequence
from vibe import runtime, switch_proof

logger = logging.getLogger(__name__)

#: Fetching the engine of a new program before the old one stops; see `_ENGINE_FETCH_LIMIT_SECONDS`.
_ENGINE_LIMIT_SECONDS = 180.0
#: How long a new program has to answer from outside before the old one returns.
_OUTSIDE_LIMIT_SECONDS = 120.0
_OUTSIDE_PAUSE_SECONDS = 3.0
_PROBE_LIMIT_SECONDS = 60.0
#: A withdrawn layer stays this long when even the sealed program did not start.
_STAY_SECONDS = 60 * 60.0


def request_change(program: str | None, *, why: str) -> dict:
    """Schedule the restart that changes to `program`, a layer's name or `sealed`.

    None is a plain restart, into the program the pointer names.
    """

    from vibe.desktop_runtime import DESKTOP_RUNTIME_ROOT_ENV
    from vibe.restart_supervisor import schedule_restart

    root = os.environ.get(DESKTOP_RUNTIME_ROOT_ENV, "")
    wrapper = Path(root) / "bin" / ("vibe.cmd" if sys.platform == "win32" else "vibe")
    return schedule_restart(vibe_path=str(wrapper) if root and wrapper.is_file() else None, trigger=why, program=program)


class ProgramSwitch:
    def __init__(self, program: str, *, why: str, layers: ProgramLayers | None = None) -> None:
        self.program = program
        self.why = why
        self.layers = ProgramLayers() if layers is None else layers
        self.came_from = self._running() if self.layers.available else SEALED
        self.touches: tuple[str, ...] = ()
        self._secret = secrets.token_hex(32)
        self._stopping = False
        #: Whether the public address led to the sign-in page right before the change.
        self._reachable = False
        self._failure: str | None = None

    # ----- asked by the restart job -----------------------------------------

    def prepare(self, log: IO[str]) -> str | None:
        """What refuses this change while the old program still runs, or None."""

        try:
            if not self.layers.available:
                return "program refused: this Avibe takes no layers"
            if self.program == self.came_from:
                return "program refused: it already runs"
            if self.program != SEALED:
                if self.program in self.layers.index()[1]:
                    return "program refused: the layer was withdrawn"
                layer = self.layers.installed(self.program)
                try:
                    layer.check_all()
                except self.layers.loader.Refused:
                    self.layers._remove(self.program)  # Damaged on this disk. It is fetched again, and offered then.
                    raise
                self.touches = self.layers.touches(layer.about)
            if self._forward:
                from storage import daily_backup

                if not daily_backup.has_room():
                    return "program refused: the disk is nearly full"
                if not daily_backup.has_copy_of(date.today()):
                    daily_backup.make_copy()
        except LayerError as exc:
            return f"program refused: {exc}"
        except Exception as exc:  # noqa: BLE001 - nothing has stopped; whatever is wrong, nothing changes
            return f"program refused: {type(exc).__name__}: {exc}"
        log.write(f"Model Hub engine of program {self.program}: {self._fetch_engine(log)}\n")
        self._reachable = self._forward and self._reachable_now()
        log.write(f"The public address {'opens, and has to after the change' if self._reachable else 'does not open, or need not be asked'}\n")
        log.flush()
        return None

    def stopping(self) -> None:
        self._stopping = True

    def stopped(self) -> str | None:
        """Copy the database while nothing writes to it. A layer that touches the Vault, sign-in or the database does not start without the copy."""

        if not self._forward:
            return None
        from storage import daily_backup

        try:
            daily_backup.make_copy(before=self.program)
        except Exception as exc:  # noqa: BLE001
            logger.warning("No database copy before program %s", self.program, exc_info=True)
            if self.touches:
                return self._fail(f"no database copy: {exc}")
        return None

    @contextlib.contextmanager
    def starting(self) -> Iterator[runtime.ServiceLauncher]:
        """The new program's service entry, with what its interpreters need to know only now."""

        changes = {self.layers.loader.TRY_ENV: self.program, switch_proof.SECRET_ENV: self._secret}
        os.environ.update(changes)
        try:
            yield runtime.ServiceLauncher(python=sys.executable, main=str(self._root() / "vibe" / "service_main.py"))
        finally:
            for name in changes:
                os.environ.pop(name, None)

    def ready(self) -> str | None:
        """The new program's service is up. Make it the program of every later start, or say why not."""

        try:
            return self._accept()
        except Exception as exc:  # noqa: BLE001 - a job that ended here would leave a program nobody accepted
            logger.exception("Program %s could not be accepted", self.program)
            return self._fail(f"not accepted: {type(exc).__name__}: {exc}")

    def _accept(self) -> str | None:
        from vibe import internal_client

        identity = internal_client.health_identity_sync() or {}
        runs = identity.get("program")
        if runs != self.program:
            return self._fail(f"the service runs {runs or 'an unknown program'}, not {self.program}")
        # Pages that somebody else put up meanwhile would stay beside this service until the next restart.
        pages = runtime.recorded_ui_started_for()
        if pages not in (None, self.program):
            return self._fail(f"the pages run {pages or 'another program'}, not {self.program}")
        # Somebody who pressed this on his phone, far from the computer, could not press "back"
        # if the new program shut him out. Any layer can do that, whatever its list says it touches.
        if ("sign-in" in self.touches or self._reachable) and (missing := self._look_from_outside()):
            return self._fail(f"not reachable from outside: {missing}")
        self.layers.commit(self.program, came_from=self.came_from, why=self.why)
        return None

    def go_back(self) -> bool:
        """After a failed job: whether this job's own program has to be started again.

        A layer that did not start is not offered any more, and back does not lead to it.
        """

        if not self._stopping:
            return False
        try:
            if self.program != SEALED:
                self.layers.reject(self.program, why=self._failure or "did not start")
            elif self.why == "withdrawn":
                self.layers.stay(_STAY_SECONDS)
        except Exception:  # noqa: BLE001 - going back matters more than the note about it
            logger.exception("Leaving program %s could not be recorded", self.program)
        return True

    # ----- how ---------------------------------------------------------------

    def _running(self) -> str:
        """The program of the service that runs now.

        This job may already be another one: the interpreter that started it
        refuses a layer whose key was thrown out, and runs the sealed program.
        """

        from vibe import internal_client

        runs = (internal_client.health_identity_sync() or {}).get("program")
        return runs if isinstance(runs, str) else self.layers.active or SEALED

    @property
    def _forward(self) -> bool:
        return layer_sequence(self.program) > layer_sequence(self.came_from)

    def _fail(self, why: str) -> str:
        self._failure = why
        return why

    def _root(self) -> Path:
        if self.program == SEALED:
            return Path(self.layers.loader.ROOTS_PATH).parent
        return Path(self.layers.installed(self.program).root)

    def _run(self, code: str, *, limit: float, stdout: int | IO[str], text: bool = True) -> subprocess.CompletedProcess:
        """A short task of the new program, before the pointer names it."""

        env = {**runtime.independent_process_env(None), self.layers.loader.TRY_ENV: self.program}
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", code], env=env, stdin=subprocess.DEVNULL, stdout=stdout,
            stderr=subprocess.DEVNULL if stdout == subprocess.PIPE else subprocess.STDOUT, timeout=limit, text=text,
            check=False, **isolated_subprocess_kwargs(console=False),
        )

    def _fetch_engine(self, log: IO[str]) -> str:
        """Never a reason not to change: without it the new program fetches the engine itself."""

        try:
            done = self._run(
                "from vibe.model_hub_runtime.installer import EngineRuntimeManager as E;"
                " print('engine archive:', E().fetch_packaged_archive())",
                limit=_ENGINE_LIMIT_SECONDS, stdout=log,
            )
            return "done" if done.returncode == 0 else f"failed with {done.returncode}"
        except (OSError, subprocess.SubprocessError) as exc:
            return f"not fetched: {type(exc).__name__}"

    def _look_from_outside(self) -> str | None:
        """What is still missing after two minutes; None once this person can get in from outside.

        No session is used or kept: the public address must lead to the sign-in
        page and answer a challenge only the Web UI started now can answer. After
        a layer that touches sign-in, the new program must also be able to read
        the sign-in registry and the Vault.
        """

        from config.v2_config import V2Config
        from vibe import remote_access

        deadline = time.monotonic() + _OUTSIDE_LIMIT_SECONDS
        missing = "the program did not say what it can read"
        while True:
            try:
                missing = ("sign-in" in self.touches and self._inside()) or ""
                config = V2Config.load()
                if not missing and config.remote_access.vibe_cloud.enabled:
                    address = remote_access._public_health_url(config)
                    missing = (self._outside(remote_access, address) if address else "there is no public address") or ""
            except Exception as exc:  # noqa: BLE001 - asked again until the time is up
                missing = type(exc).__name__
            if not missing:
                return None
            if time.monotonic() >= deadline:
                return missing
            time.sleep(_OUTSIDE_PAUSE_SECONDS)

    def _inside(self) -> str | None:
        done = self._run("from vibe.program_layer_probe import main; main()", limit=_PROBE_LIMIT_SECONDS, stdout=subprocess.PIPE)
        lines = (done.stdout or "").strip().splitlines()
        answer = json.loads(lines[-1]) if lines else {}
        return next((f"{name} ({answer.get(name)})" for name in ("sign_in", "vault") if answer.get(name) != "ok"), None)

    def _reachable_now(self) -> bool:
        """Whether the old program can be reached from outside. An address that is down already judges no layer."""

        from config.v2_config import V2Config
        from vibe import remote_access

        try:
            config = V2Config.load()
            address = config.remote_access.vibe_cloud.enabled and remote_access._public_health_url(config)
            if not address:
                return False
            with remote_access._public_probe_session() as client:
                return self._sign_in_page_opens(client, address)
        except Exception as exc:  # noqa: BLE001 - whatever keeps it from answering, it does not answer
            logger.info("The public address does not answer before the change: %s", type(exc).__name__)
            return False

    @staticmethod
    def _sign_in_page_opens(client: Any, address: str) -> bool:
        from urllib.parse import urlsplit

        page = client.get(address.removesuffix("/health") + "/auth/login?next=%2F", timeout=5, allow_redirects=False)
        target = urlsplit(page.headers.get("Location", ""))
        return page.status_code in (302, 303, 307) and target.scheme == "https" and bool(target.hostname)

    def _outside(self, remote_access: object, address: str) -> str | None:
        challenge = secrets.token_hex(32)
        with remote_access._public_probe_session() as client:
            reply = client.get(address, timeout=5, allow_redirects=False, headers={switch_proof.CHALLENGE: challenge, "Cache-Control": "no-cache"})
            proof = reply.headers.get(switch_proof.PROOF, "")
            if not secrets.compare_digest(proof, switch_proof.digest(self._secret, challenge)):
                return "the public address is not answered by the new program"
            if not self._sign_in_page_opens(client, address):
                return "the sign-in page does not open"
        return None
