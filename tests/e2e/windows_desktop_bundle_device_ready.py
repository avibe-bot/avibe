"""Hosted Windows acceptance: Desktop's bundled Python brings device storage to ready.

Mirrors the exact command lines and environment that the Desktop shell
(`desktop/runtime-host/src/launcher.rs`) uses to launch and stop the private
bundled Runtime, without driving the GUI. Seeds a released 3.2.11 home with
synthetic device data, starts the bundled Runtime, asserts ready and
`device_channel == 1`, restarts once (new service PID), re-asserts, and
verifies the seeded Health day still reads back through the same read-only
summary used by the seed verifier.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any

import psutil

from tests.e2e.test_model_hub_service_acceptance import (
    _Service,
    _await,
    _await_device_ready,
    _free_port,
)
from tests.fixtures.released_desktop_device_seed import (
    DEVICE_CUT_REVISION,
    seed_released_home,
    verify_post_move_summary,
)

# Mirrors desktop/runtime-host/src/receipt.rs and desktop/runtime-host/src/launcher.rs.
DESKTOP_MARKER_NAME = ".avibe-runtime.json"
START_RECEIPT_PREFIX = "@avibe-desktop-start:"
MAX_RECEIPT_SCHEMA_VERSION = "3"
DEFAULT_READY_TIMEOUT_SECONDS = "120"
DETACHED_PROCESS = 0x0000_0008
CREATE_NEW_PROCESS_GROUP = 0x0000_0200


def load_bundled_runtime(runtime_root: Path) -> dict[str, Any]:
    """Validate the installed Desktop private Runtime layout (non-venv bundled Python)."""
    root = runtime_root.resolve(strict=True)
    marker_path = root / DESKTOP_MARKER_NAME
    if marker_path.is_symlink() or not marker_path.is_file():
        raise AssertionError(f"Bundled runtime marker missing: {marker_path}")
    manifest = json.loads(marker_path.read_text(encoding="utf-8"))
    runtime_id = manifest.get("archive_sha256")
    if not isinstance(runtime_id, str) or not re.fullmatch(r"[0-9a-f]{64}", runtime_id):
        raise AssertionError("Bundled runtime marker has invalid archive_sha256")

    python = (root / manifest["python_entrypoint"]).resolve(strict=True)
    node = (root / manifest["node_entrypoint"]).resolve(strict=True)
    npm_cli = (root / manifest["npm_entrypoint"]).resolve(strict=True)

    if python.parent.name.casefold() != "python" or python.name.casefold() != "python.exe":
        raise AssertionError(f"Expected bundled python\\python.exe layout, got {python}")
    site_packages = python.parent / "Lib" / "site-packages"
    if not site_packages.is_dir():
        raise AssertionError(f"Bundled Lib\\site-packages missing: {site_packages}")
    # The defect under test is specific to non-venv bundled Python (no pyvenv.cfg).
    for cfg in (root / "pyvenv.cfg", python.parent / "pyvenv.cfg"):
        if cfg.exists():
            raise AssertionError(f"Unexpected pyvenv.cfg in bundled Desktop runtime: {cfg}")

    return {
        "root": root,
        "runtime_id": runtime_id,
        "python": python,
        "node": node,
        "npm_cli": npm_cli,
        "runtime_version": str(manifest.get("runtime_version", "")),
    }


def desktop_shell_env(
    bundle: dict[str, Any],
    *,
    backends_root: Path,
    avibe_home: Path,
    sandbox_home: Path,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build the exact environment `RuntimeCommand::private` + `lifecycle_command` pass."""
    source = os.environ if base_env is None else base_env
    # `withholds_inherited_python`: strip every PYTHON* variable (case-insensitive on Windows).
    env = {
        k: v
        for k, v in source.items()
        if not (k.upper().startswith("PYTHON") if os.name == "nt" else k.startswith("PYTHON"))
    }
    cli_dir = str(bundle["root"] / "bin")
    inherited_path = env.get("PATH", "")
    path_parts = [cli_dir] + [p for p in inherited_path.split(os.pathsep) if p]
    env.update(
        {
            "VIBE_SHOW_RUNTIME_NODE_BIN": str(bundle["node"]),
            "AVIBE_DESKTOP_NPM_CLI": str(bundle["npm_cli"]),
            "AVIBE_DESKTOP_BACKENDS_ROOT": str(backends_root.resolve(strict=False)),
            "AVIBE_DESKTOP_MANAGED_RUNTIME": "1",
            "AVIBE_DESKTOP_RUNTIME_ROOT": str(bundle["root"]),
            "AVIBE_DESKTOP_RUNTIME_ID": str(bundle["runtime_id"]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "AVIBE_DESKTOP_SHELL": "1",
            "PATH": os.pathsep.join(path_parts),
            "AVIBE_HOME": str(avibe_home),
            "HOME": str(sandbox_home),
        }
    )
    if os.name == "nt" and "USERPROFILE" in source:
        env["USERPROFILE"] = source["USERPROFILE"]
    return env


def desktop_start_argv(python: Path, *, hand_over: bool = True) -> list[str]:
    """Exact command line `BundledVibeLauncher` spawns in `launcher.rs`."""
    argv = [
        str(python),
        "-I",
        "-B",
        "-m",
        "vibe",
        "start",
        "--no-open-browser",
        "--desktop-receipt",
        "--desktop-receipt-version",
        MAX_RECEIPT_SCHEMA_VERSION,
        "--desktop-ready-timeout",
        DEFAULT_READY_TIMEOUT_SECONDS,
    ]
    if hand_over:
        argv.append("--hand-over")
    return argv


def desktop_stop_argv(python: Path, runtime_id: str) -> list[str]:
    """Exact command line `ResolvedVibeExecutable::stop` spawns in `launcher.rs`."""
    return [
        str(python),
        "-I",
        "-B",
        "-m",
        "vibe",
        "stop",
        "--expect-runtime-id",
        runtime_id,
    ]


def parse_start_receipt(stdout: str) -> dict[str, Any] | None:
    receipt: dict[str, Any] | None = None
    for line in stdout.splitlines():
        if line.startswith(START_RECEIPT_PREFIX):
            payload = line[len(START_RECEIPT_PREFIX) :].strip()
            receipt = json.loads(payload)
    return receipt


class DesktopBundledService(_Service):
    """Drives the installed Desktop bundled runtime via the shell's exact commands."""

    def __init__(
        self,
        sandbox_home: Path,
        avibe_home: Path,
        port: int,
        bundle: dict[str, Any],
        backends_root: Path,
    ) -> None:
        super().__init__(sandbox_home, port)
        self.avibe_home = avibe_home
        self.bundle = bundle
        self.env = desktop_shell_env(
            bundle,
            backends_root=backends_root,
            avibe_home=avibe_home,
            sandbox_home=sandbox_home,
        )

    def _run_lifecycle(self, argv: list[str], *, timeout: int = 180) -> subprocess.CompletedProcess[str]:
        kwargs: dict[str, Any] = {
            "env": self.env,
            "cwd": self.home,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
        }
        if os.name == "nt":
            kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        return subprocess.run(argv, **kwargs)

    def start_desktop(self) -> dict[str, Any]:
        result = self._run_lifecycle(desktop_start_argv(self.bundle["python"], hand_over=True), timeout=240)
        receipt = parse_start_receipt(result.stdout)
        if result.returncode != 0:
            raise AssertionError(
                f"Desktop bundled start exited {result.returncode}; receipt={receipt!r}"
            )
        if receipt is None or receipt.get("outcome") != "ready":
            raise AssertionError(f"Desktop bundled start did not emit ready receipt: {receipt!r}")
        return receipt

    def stop_desktop(self, *, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = self._run_lifecycle(
            desktop_stop_argv(self.bundle["python"], self.bundle["runtime_id"]),
            timeout=120,
        )
        if check and result.returncode != 0:
            raise AssertionError(f"Desktop bundled stop exited {result.returncode}")
        return result

    def running_generation(self) -> tuple[int, str] | None:
        lock = self.avibe_home / "runtime" / "service.lock"
        if not lock.is_file():
            return None
        try:
            record = json.loads(lock.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        pid, token = record.get("pid"), record.get("start_token")
        if record.get("phase") == "running" and isinstance(pid, int) and pid > 0 and token:
            return pid, str(token)
        return None

    def wait_stopped(self, previous_pid: int, *, seconds: int = 60) -> None:
        def _gone() -> bool:
            if psutil.pid_exists(previous_pid):
                try:
                    proc = psutil.Process(previous_pid)
                    if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                        return False
                except psutil.NoSuchProcess:
                    pass
            probe = subprocess.run(
                [
                    str(self.bundle["python"]),
                    "-I",
                    "-B",
                    "-c",
                    "import json; from vibe.runtime import service_instance_lock_available; "
                    "print(json.dumps(service_instance_lock_available(settle=False)))",
                ],
                env=self.env,
                cwd=self.home,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if probe.returncode != 0:
                return False
            try:
                free, holder = json.loads(probe.stdout)
            except ValueError:
                return False
            return bool(free) or (isinstance(holder, int) and holder > 0 and not psutil.pid_exists(holder))

        _await(_gone, what=f"service PID {previous_pid} exit and lock release", seconds=seconds)

    def read_device_storage_state(
        self,
        version_payload: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Read the instance's reported device storage state (ready, waiting, unusable) without secrets."""
        device_channel = version_payload.get("device_channel") if isinstance(version_payload, dict) else None
        state: str | None = None
        detail: dict[str, Any] = {}

        # 1. Preferred HTTP surface on #4903+: GET /api/devices returns device_storage.state.
        try:
            code, body = self.request("GET", "/api/devices", timeout=min(5.0, timeout))
            if code == 200 and isinstance(body, dict):
                storage_info = body.get("device_storage")
                if isinstance(storage_info, dict) and storage_info.get("state") in ("ready", "waiting", "unusable"):
                    state = str(storage_info["state"])
        except Exception:
            pass

        # 2. Safe closed-vocabulary probe via the bundled interpreter (works on both master and #4903).
        probe_code = (
            "import json\n"
            "out = {}\n"
            "try:\n"
            "    from vibe.device_storage_state import current_state\n"
            "    st = current_state()\n"
            "    out['state'] = st.state\n"
            "    out['quiet'] = bool(st.quiet)\n"
            "except Exception:\n"
            "    pass\n"
            "try:\n"
            "    from vibe import device_cutover_handoff as h\n"
            "    st = h.local_status()\n"
            "    if isinstance(st, dict):\n"
            "        if isinstance(st.get('reason'), str):\n"
            "            out['reason'] = st['reason']\n"
            "        blocker = st.get('last_observed_blocker')\n"
            "        if isinstance(blocker, dict):\n"
            "            out['blocker_label'] = blocker.get('label')\n"
            "            out['blocker_reason'] = blocker.get('reason')\n"
            "except Exception:\n"
            "    pass\n"
            "print(json.dumps(out, sort_keys=True))\n"
        )
        try:
            probe = subprocess.run(
                [str(self.bundle["python"]), "-I", "-B", "-c", probe_code],
                env=self.env,
                cwd=self.home,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            probe = None
        if probe is not None and probe.returncode == 0:
            try:
                parsed = json.loads(probe.stdout.strip() or "{}")
                if isinstance(parsed, dict):
                    if state is None and parsed.get("state") in ("ready", "waiting", "unusable"):
                        state = str(parsed["state"])
                    for key in ("quiet", "reason", "blocker_label", "blocker_reason"):
                        if key in parsed and parsed[key] is not None:
                            detail[key] = parsed[key]
            except ValueError:
                pass

        if state is None:
            if device_channel == 1:
                state = "ready"
            elif detail.get("reason") in {
                "device_recovery_busy",
                "device_recovery_failed",
                "registry_phase_unknown",
                "registry_unreadable",
                "registry_link_target_missing",
                "registry_recovery_files_present",
                "registry_busy",
            }:
                state = "unusable"
            else:
                state = "waiting"

        return {
            "state": state,
            "device_channel": device_channel,
            "detail": detail,
        }


_INSTALLED_HEAD_PROBE = (
    "import json, sys\n"
    "from alembic.script import ScriptDirectory\n"
    "from storage import migrations\n"
    "script = ScriptDirectory.from_config(migrations.alembic_config())\n"
    "heads = list(script.get_heads())\n"
    "if len(heads) != 1:\n"
    "    raise SystemExit(f'Expected exactly one installed Alembic head, got {heads!r}')\n"
    "head = script.get_current_head()\n"
    "if not isinstance(head, str) or head != heads[0]:\n"
    "    raise SystemExit(f'Unexpected installed Alembic head {head!r} vs {heads!r}')\n"
    "cut = sys.argv[1]\n"
    "chain = [rev.revision for rev in script.iterate_revisions(head, 'base')]\n"
    "print(json.dumps({'head': head, 'has_cut': cut in chain}))\n"
)


def read_installed_migration_head(
    bundle: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 30.0,
) -> str:
    """Query the bundled runtime's own Alembic head and verify the device cut is on its chain.

    Runs the bundled interpreter in isolated mode (`-I -B`, no project path) so the answer
    always matches the build that performed the move (whether packaged or wheel-overlaid),
    and inspects only the installed migration graph without opening any Avibe home.
    """
    if env is None:
        env = {
            k: v
            for k, v in os.environ.items()
            if not (k.upper().startswith("PYTHON") if os.name == "nt" else k.startswith("PYTHON"))
        }
    probe = subprocess.run(
        [str(bundle["python"]), "-I", "-B", "-c", _INSTALLED_HEAD_PROBE, DEVICE_CUT_REVISION],
        env=env,
        cwd=cwd or bundle["root"],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip()
        raise RuntimeError(
            f"Failed to read installed Alembic head from bundled runtime (rc={probe.returncode}): {detail}"
        )
    try:
        payload = json.loads(probe.stdout.strip())
    except ValueError as exc:
        raise RuntimeError(f"Invalid installed Alembic head payload: {probe.stdout!r}") from exc
    head = payload.get("head") if isinstance(payload, dict) else None
    has_cut = payload.get("has_cut") if isinstance(payload, dict) else None
    if not isinstance(head, str) or not head.strip():
        raise RuntimeError(f"Missing installed Alembic head in payload: {payload!r}")
    if has_cut is not True:
        raise RuntimeError(
            f"Installed migration head {head!r} does not contain device cut {DEVICE_CUT_REVISION}"
        )
    return head


def run_acceptance(
    runtime_root: Path,
    backends_root: Path,
    *,
    seed_python: Path | None = None,
    released_wheel: Path | None = None,
) -> None:
    bundle = load_bundled_runtime(runtime_root)
    expected_revision = read_installed_migration_head(bundle)
    print(
        f"Loaded Desktop bundled runtime: version={bundle['runtime_version']}, "
        f"runtime_id={bundle['runtime_id'][:16]}..., installed_alembic_head={expected_revision}, "
        "python=python\\python.exe (non-venv)",
        flush=True,
    )

    temp_parent = os.environ.get("RUNNER_TEMP") or None
    with tempfile.TemporaryDirectory(dir=temp_parent, prefix="avibe-desktop-bundle-", ignore_cleanup_errors=True) as root:
        root_path = Path(root)
        avibe_home = root_path / "avibe-home"
        sandbox_home = root_path / "sandbox-home"
        sandbox_home.mkdir(parents=True, exist_ok=True)
        port = _free_port()

        before_summary = seed_released_home(
            root_path / "seed-work",
            avibe_home,
            port,
            wheel=released_wheel,
            seed_python=seed_python,
        )

        service = DesktopBundledService(sandbox_home, avibe_home, port, bundle, backends_root)
        started_once = False

        def _read_storage_state(version: dict[str, Any] | None, timeout: float = 15.0) -> dict[str, Any]:
            status, body = service.request("GET", "/api/devices", timeout=timeout)
            if 200 <= status < 300 and isinstance(body, dict):
                storage_info = body.get("device_storage")
                if isinstance(storage_info, dict) and storage_info.get("state") in ("ready", "waiting", "unusable"):
                    return storage_info
                # Pre-#4903 bundles omit device_storage on /api/devices; fall back to the bundled probe.
                return service.read_device_storage_state(version, timeout=timeout)
            return {"state": f"http:{status}"}

        try:
            receipt_1 = service.start_desktop()
            started_once = True
            first_gen = _await(
                service.running_generation,
                what="first Desktop-bundled service lock",
                seconds=120,
            )
            first_pid_at = time.monotonic()
            service.wait_ready()
            version_1, storage_1, offset_1 = _await_device_ready(
                service,
                since=first_pid_at,
                what="device_channel == 1 and device_storage == ready after first start",
                read_storage=_read_storage_state,
            )
            assert version_1.get("device_channel") == 1 and storage_1.get("state") == "ready", (version_1, storage_1)
            detail_1 = service.read_device_storage_state(version_1)["detail"]
            print(
                f"After first start: receipt={receipt_1.get('outcome')}, pid={first_gen[0]}, "
                f"version={version_1.get('current')}, device_channel={version_1.get('device_channel')}, "
                f"device_storage={storage_1['state']}, first_device_channel_1=+{offset_1:.3f}s, "
                f"detail={json.dumps(detail_1, sort_keys=True)}",
                flush=True,
            )

            # One restart using the Desktop shell's own stop + start commands.
            service.stop_desktop(check=True)
            service.wait_stopped(first_gen[0], seconds=60)

            receipt_2 = service.start_desktop()

            def _restarted() -> tuple[int, str] | None:
                current = service.running_generation()
                return current if current and current[0] != first_gen[0] and current != first_gen else None

            second_gen = _await(_restarted, what="a new service PID after restart", seconds=120)
            second_pid_at = time.monotonic()
            service.wait_ready()
            version_2, storage_2, offset_2 = _await_device_ready(
                service,
                since=second_pid_at,
                what="device_channel == 1 and device_storage == ready after restart",
                read_storage=_read_storage_state,
            )
            assert version_2.get("device_channel") == 1 and storage_2.get("state") == "ready", (version_2, storage_2)
            detail_2 = service.read_device_storage_state(version_2)["detail"]
            print(
                f"After restart: receipt={receipt_2.get('outcome')}, pid={second_gen[0]} (was {first_gen[0]}), "
                f"version={version_2.get('current')}, device_channel={version_2.get('device_channel')}, "
                f"device_storage={storage_2['state']}, first_device_channel_1=+{offset_2:.3f}s, "
                f"detail={json.dumps(detail_2, sort_keys=True)}",
                flush=True,
            )

            verify_post_move_summary(avibe_home, before_summary, expected_revision=expected_revision)
        except BaseException:
            if started_once:
                try:
                    ver = service.request("GET", "/api/version", timeout=3)[1]
                except Exception:
                    ver = None
                try:
                    st = service.read_device_storage_state(ver if isinstance(ver, dict) else None)
                    print(
                        f"FAILURE device storage state: {st['state']} "
                        f"(device_channel={st['device_channel']}, "
                        f"detail={json.dumps(st['detail'], sort_keys=True)})",
                        flush=True,
                    )
                except Exception as exc:
                    print(f"FAILURE device storage state probe raised {type(exc).__name__}", flush=True)
            raise
        finally:
            try:
                if started_once:
                    service.stop_desktop(check=False)
            finally:
                service.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--backends-root", type=Path, required=True)
    parser.add_argument("--seed-python", type=Path, default=None)
    parser.add_argument("--released-wheel", type=Path, default=None)
    args = parser.parse_args()
    if os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("Disposable GitHub Windows runner only")
    run_acceptance(
        args.runtime_root,
        args.backends_root,
        seed_python=args.seed_python,
        released_wheel=args.released_wheel,
    )


if __name__ == "__main__":
    main()
