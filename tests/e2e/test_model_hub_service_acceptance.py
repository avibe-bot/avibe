"""Model Hub end to end through the installed service, from a fresh home.

This is the acceptance case for Model Hub on Windows: CI runs it on the x64
and Arm64 Windows runners, where nothing else starts the real service. It runs
the same way on Linux and macOS. It drives ``vibe`` exactly as a user's install
does -- the CLI starts the background service, the Web UI API configures it --
against two loopback upstreams, and proves:

- the engine installs from the selected manifest (``VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH``,
  else the packaged one), as that manifest's verified build, and becomes healthy;
- an API-key Source saves through the real credential check;
- a Vibey turn and a Claude Code hub-mode turn each get the upstream's reply;
- after the service is killed outright, the next start reaps the engine it
  left behind and runs a new one.
"""

from __future__ import annotations

import contextlib
import json
import ntpath
import os
import re
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, Iterator, Mapping

import psutil
import pytest

from tests.e2e import windows_install_observation as win_observation

pytestmark = pytest.mark.reap_processes

_MOCK_UPSTREAM = Path(__file__).resolve().parent / "drivers" / "mock_llm_upstream.py"
_BACKEND_CATALOG = Path(__file__).resolve().parents[2] / "vibe" / "data" / "backend_models.json"
_CHAT_KEY = "sk-acceptance-chat-not-real"
_ANTHROPIC_KEY = "sk-acceptance-anthropic-not-real"
_CHAT_MODEL = "mock-model"
_CLAUDE_MODEL = "claude-sonnet-4-6"
_VIBEY_MODEL = "acceptance-chat"
_REPLY = "mock response"
_ENGINE_START_SECONDS = 600
_UPGRADE_STOP_SECONDS = 120
_UPGRADE_TREE_EXIT_SECONDS = 15
_ENGINE_MANIFEST_ENV = "VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH"
_ENGINE_MANIFEST_URL_ENV = "VIBE_MODEL_HUB_ENGINE_MANIFEST_URL"
_TURN_SECONDS = 300
# Product start-time device-storage check budget (vibe/device_cutover_handoff.py:_BUDGET = 10.0s)
# plus the page's read timeout for one consistent (/api/version, /api/devices) check:
# ticket() does up to two health_identity() calls (2.0s each, vibe/internal_client.py)
# plus one loopback /health challenge (1.0s, vibe/device_listener_readiness.py), and
# /api/devices does one health_identity() call (2.0s) -> 10.0 + 5.0 + 2.0 = 17.0s.
_DEVICE_ANSWER_DEADLINE_SECONDS = 17.0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _await(condition, *, what: str, seconds: float, interval: float = 1.0):
    deadline = time.monotonic() + seconds
    last: Any = None
    while time.monotonic() < deadline:
        try:
            last = condition()
        except (OSError, ValueError) as exc:
            last = exc
        else:
            if last:
                return last
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {what}; last observation: {last!r}")


def _await_device_ready(
    service: _Service,
    *,
    since: float,
    what: str,
    read_storage=None,
    seconds: float = _DEVICE_ANSWER_DEADLINE_SECONDS,
    interval: float = 0.5,
) -> tuple[dict[str, Any], dict[str, Any], float]:
    """Wait within ``since + seconds`` for one consistent ready (version, device_storage) pair."""
    deadline = since + seconds
    samples: list[tuple[float, Any, Any]] = []
    first_channel_one: list[float] = []

    def poll():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        version: dict[str, Any] | None = None
        device_channel: Any = None
        try:
            v_status, v_body = service.request("GET", "/api/version", timeout=min(15.0, remaining))
        except (OSError, ValueError) as exc:
            offset = round(time.monotonic() - since, 3)
            samples.append((offset, f"error:{type(exc).__name__}", None))
            return None
        version_at = time.monotonic()
        offset = round(version_at - since, 3)
        if 200 <= v_status < 300 and isinstance(v_body, dict) and v_body.get("ok") is not False:
            version = v_body
            device_channel = version.get("device_channel")
        else:
            device_channel = f"http:{v_status}"
        channel_ready = type(device_channel) is int and device_channel == 1
        if channel_ready and version_at <= deadline and not first_channel_one:
            first_channel_one.append(offset)

        remaining = deadline - version_at
        if remaining <= 0:
            samples.append((offset, device_channel, "deadline_exceeded"))
            return None

        storage: dict[str, Any] | None = None
        storage_state: Any = None
        try:
            if read_storage is not None:
                raw_storage = read_storage(version, min(15.0, remaining))
                if isinstance(raw_storage, dict):
                    storage = raw_storage
                    storage_state = raw_storage.get("state")
            else:
                d_status, d_body = service.request("GET", "/api/devices", timeout=min(15.0, remaining))
                if 200 <= d_status < 300 and isinstance(d_body, dict) and d_body.get("ok") is not False:
                    raw_storage = d_body.get("device_storage")
                    if isinstance(raw_storage, dict):
                        storage = raw_storage
                        storage_state = raw_storage.get("state")
                else:
                    storage_state = f"http:{d_status}"
        except (OSError, ValueError) as exc:
            storage_state = f"error:{type(exc).__name__}"

        completed_at = time.monotonic()
        samples.append((offset, device_channel, storage_state))
        if (
            completed_at <= deadline
            and version is not None
            and channel_ready
            and storage is not None
            and storage_state == "ready"
        ):
            return version, storage, first_channel_one[0]
        return None

    try:
        return _await(poll, what=what, seconds=max(0.0, deadline - time.monotonic()), interval=interval)
    except AssertionError:
        for offset, channel, state in samples:
            print(
                f"device-answer-sample +{offset:.3f}s device_channel={channel!r} device_storage={state!r}",
                flush=True,
            )
        summary = "; ".join(
            f"+{offset:.3f}s(device_channel={channel!r}, device_storage={state!r})"
            for offset, channel, state in samples
        ) or "<no samples>"
        elapsed = round(time.monotonic() - since, 3)
        raise AssertionError(
            f"timed out waiting for {what} within {seconds:.1f}s of since (elapsed=+{elapsed:.3f}s); "
            f"samples=[{summary}]"
        ) from None


class _Upstream:
    """One loopback LLM upstream; the shared mock serves one protocol per process."""

    def __init__(self, process: subprocess.Popen[str], url: str) -> None:
        self.process = process
        self.url = url
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def control(self, method: str, path: str, payload: object | None = None) -> Any:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"{self.url}{path}", data=data, method=method, headers={"Content-Type": "application/json"},
        )
        with self._opener.open(request, timeout=10) as response:
            return json.loads(response.read() or b"null")

    def configure(self, **update: Any) -> None:
        self.control("POST", "/__control/config", update)

    def requests(self) -> list[dict[str, Any]]:
        return self.control("GET", "/__control/requests")["requests"]


@contextlib.contextmanager
def _upstream(**config: Any) -> Iterator[_Upstream]:
    process = subprocess.Popen(
        [sys.executable, str(_MOCK_UPSTREAM), "--port", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        line = process.stdout.readline() if process.stdout else ""
        prefix = "Mock LLM upstream listening at "
        assert line.startswith(prefix), line
        upstream = _Upstream(process, line[len(prefix):].strip())
        upstream.configure(**config)
        yield upstream
    finally:
        process.kill()
        process.wait(timeout=10)


class _Service:
    """The installed ``vibe`` against one isolated home, and its Web UI API."""

    def __init__(self, home: Path, port: int) -> None:
        # Every subprocess runs from here, so it must exist before the first one.
        home.mkdir(parents=True, exist_ok=True)
        self.home = home
        models_dev = home / "models-dev.json"
        models_dev.write_text("{}", encoding="utf-8")
        # Not home/.avibe: a source checkout refuses to migrate what looks like
        # the user's default state, and this home is only ever the test's.
        self.avibe_home = home / "avibe-state"
        self.port = port
        self.origin = f"http://127.0.0.1:{port}"
        self.env = {
            **os.environ,
            "AVIBE_HOME": str(self.avibe_home),
            # Windows resolves the home directory from USERPROFILE, not HOME.
            "USERPROFILE": str(home),
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            # A test service reports nothing and fetches nothing it does not test;
            # the engine still installs from the packaged manifest. The catalogs
            # it reads are this checkout's backend catalog and a models.dev copy
            # that describes nothing; neither is needed by the turns below.
            "AVIBE_BACKEND_MODEL_CATALOG_URL": _BACKEND_CATALOG.as_uri(),
            "AVIBE_MODELS_DEV_URL": models_dev.as_uri(),
            "VIBE_INSTALL_SKIP_ASKILL": "1",
            "VIBE_ASKILL_AUTO_UPDATE": "0",
            "VIBE_SHOW_RUNTIME_OFFLINE": "1",
            "VIBE_TMUX_OFFLINE": "1",
            "VIBE_GIT_OFFLINE": "1",
        }
        # The manifest path is the acceptance's one engine control, as in the Model
        # Hub E2E harness: an inherited manifest URL would outrank the packaged
        # manifest the acceptance falls back to.
        self.env.pop(_ENGINE_MANIFEST_URL_ENV, None)
        if self.env.get(_ENGINE_MANIFEST_ENV):
            # The service resolves a relative path from its own working directory,
            # which is not this one; give it, and the acceptance, the same file.
            self.env[_ENGINE_MANIFEST_ENV] = str(Path(self.env[_ENGINE_MANIFEST_ENV]).expanduser().resolve())
        else:
            # Keep normal manifest selection and lifecycle; only the channel is
            # offline. Before starting, cache the archive the installed wheel pins.
            self.env["VIBE_MODEL_HUB_ENGINE_OFFLINE"] = "1"
        self._socket_dir: str | None = None
        if os.name != "nt":
            # A Unix socket path is capped near 104 bytes; a test home is deeper.
            self._socket_dir = tempfile.mkdtemp(prefix="avibe-acc-", dir="/tmp")
            self.env["VIBE_INTERNAL_DISPATCH_SOCKET"] = os.path.join(self._socket_dir, "dispatch.sock")
        self._cookies = CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(self._cookies),
        )
        self._csrf: str | None = None
        # Each service and UI this home ran, by pid and start time: a start can
        # drop the record of one still running, and cleanup must not rely on it.
        self._started: list[dict[str, Any]] = []

    def python(self, *args: str, timeout: float = 300, check: bool = True) -> subprocess.CompletedProcess[str]:
        """Run this interpreter outside the checkout, so it imports the installed package."""

        result = subprocess.run(
            [sys.executable, *args],
            cwd=self.home,
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if check:
            assert result.returncode == 0, (args, result.returncode, result.stdout[-4000:], result.stderr[-4000:])
        return result

    def seed_packaged_archive(self) -> None:
        if self.env.get(_ENGINE_MANIFEST_ENV):
            return  # Explicit candidates keep their own manifest and download path.
        self.python("-c", (
            "from vibe.model_hub_runtime.installer import EngineRuntimeManager; "
            "service = EngineRuntimeManager(); assert service.lifecycle_enabled and service.offline; "
            "cache = EngineRuntimeManager(offline=False); "
            "asset = cache._manifest_archive_for_platform(cache.bundled_manifest()); assert asset is not None; "
            "path = cache._resolve_manifest_archive(asset); assert path is not None; "
            "assert service._resolve_manifest_archive(asset) == path"
        ))

    def packaged_engine_manifest(self) -> Path:
        """The engine manifest the installed package ships, which the service selects without an override."""

        result = self.python("-c", (
            "from importlib import resources; "
            "print(resources.files('vibe').joinpath('model_hub_runtime/cliproxyapi_manifest.json'))"
        ))
        return Path(result.stdout.strip())

    def vibe(self, *args: str, timeout: float = 300, check: bool = True) -> subprocess.CompletedProcess[str]:
        return self.python("-m", "vibe", *args, timeout=timeout, check=check)

    def request(self, method: str, path: str, payload: object | None = None, *, timeout: float = 60) -> tuple[int, Any]:
        headers = {"Accept": "application/json"}
        data = None
        if method != "GET":
            if self._csrf is None:
                _status, body = self.request("GET", "/api/csrf-token")
                self._csrf = body["csrf_token"]
            headers.update({
                "Content-Type": "application/json",
                "Origin": self.origin,
                "X-Vibe-CSRF-Token": self._csrf,
            })
            data = json.dumps({} if payload is None else payload).encode("utf-8")
        request = urllib.request.Request(f"{self.origin}{path}", data=data, method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return response.status, json.loads(response.read() or b"null")
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw or b"null")
            except ValueError:
                return exc.code, raw.decode("utf-8", "replace")

    def ok(self, method: str, path: str, payload: object | None = None, *, timeout: float = 60) -> Any:
        status, body = self.request(method, path, payload, timeout=timeout)
        assert 200 <= status < 300 and isinstance(body, dict) and body.get("ok") is not False, (
            method, path, status, body,
        )
        return body

    def seed_config(self) -> None:
        """Write the first-run config ``vibe start`` would, on a port of our own.

        The default port may belong to a real service on a developer machine.
        Update checks are off: they would ask PyPI and npm for new releases.
        """

        self.python("-c", (
            "from config import paths; from core.services import settings; "
            "config = settings.default_config(); "
            f"config.ui.setup_port = {self.port}; config.ui.open_browser = False; "
            "config.update.check_interval_minutes = 0; "
            "config.save(paths.get_config_path())"
        ))
        assert (self.avibe_home / "config" / "config.json").is_file()

    def wait_ready(self) -> None:
        _await(
            lambda: self.request("GET", "/health", timeout=5)[1] == {"status": "ok"},
            what="the Web UI health check", seconds=120,
        )
        _await(
            lambda: self.request("GET", "/api/models/sources", timeout=10)[0] == 200,
            what="the Model Hub API", seconds=120,
        )
        self._remember_recorded()

    def _recorded_pids(self) -> list[int]:
        """The service and UI pids this home's runtime records right now."""

        runtime = self.avibe_home / "runtime"
        recorded: list[int] = []
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            recorded.append(int(json.loads((runtime / "service.lock").read_text(encoding="utf-8"))["pid"]))
        for name in ("vibe.pid", "vibe-ui.pid"):
            with contextlib.suppress(OSError, ValueError):
                recorded.append(int((runtime / name).read_text(encoding="utf-8").strip()))
        return recorded

    def _remember_recorded(self) -> None:
        for pid in self._recorded_pids():
            if not self._runs_here(pid):
                continue
            with contextlib.suppress(psutil.Error):
                entry = {"pid": pid, "create_time": psutil.Process(pid).create_time()}
                if entry not in self._started:
                    self._started.append(entry)

    def _runs_here(self, pid: int) -> bool:
        """Whether ``pid`` carries this home, which no other process on the machine does."""

        try:
            return psutil.Process(pid).environ().get("AVIBE_HOME") == str(self.avibe_home)
        except psutil.Error:
            return False

    @staticmethod
    def _kill(pid: int) -> None:
        # An external command kills it: the service is not a child of this test.
        command = ["taskkill", "/F", "/PID", str(pid)] if os.name == "nt" else ["kill", "-KILL", str(pid)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        _await(
            lambda: not psutil.pid_exists(pid),
            what=f"process {pid} to exit after {command[0]} ({result.returncode}: {result.stderr.strip()})",
            seconds=30, interval=0.2,
        )

    def kill_service(self) -> None:
        """Kill the service outright, the way a crash or ``taskkill /F`` would.

        The pid comes from this home's service lock and must carry this home in
        its environment, so nothing else on the machine can be the target.
        """

        lock = json.loads((self.avibe_home / "runtime" / "service.lock").read_text(encoding="utf-8"))
        assert lock.get("phase") == "running", lock
        pid = int(lock["pid"])
        assert self._runs_here(pid), pid
        self._kill(pid)

    def stop(self) -> None:
        """Stop the service, then kill each service or UI of this home that ``vibe stop`` left."""

        try:
            result = self.vibe("stop", timeout=120, check=False)
        except subprocess.TimeoutExpired:
            print("vibe stop timed out")
        else:
            if result.returncode != 0:
                print(f"vibe stop exited {result.returncode}: {result.stdout[-2000:]}{result.stderr[-2000:]}")
        self._remember_recorded()
        for entry in self._started:
            if _process_is(entry):
                print(f"vibe stop left pid {entry['pid']} running; killing it")
                self._kill(entry["pid"])

    def stop_for_upgrade(self) -> float:
        """Stop the published service and wait for its whole tree before replacing the wheel."""
        # Capture identities while the parents still exist, including engine
        # descendants that don't inherit AVIBE_HOME or the service's cwd.
        tracked: set[tuple[int, float]] = set()
        for entry in (*self._started, *self.engines()):
            if _process_is(entry):
                with contextlib.suppress(psutil.NoSuchProcess):
                    proc = psutil.Process(entry['pid'])
                    tracked.add((proc.pid, float(entry['create_time'])))
                    for child in proc.children(recursive=True):
                        with contextlib.suppress(psutil.NoSuchProcess):
                            tracked.add((child.pid, child.create_time()))

        deadline = time.monotonic() + _UPGRADE_STOP_SECONDS
        self.vibe('stop', timeout=_UPGRADE_STOP_SECONDS)
        stopped = time.monotonic()
        package = Path(sysconfig.get_path('purelib')) / 'vibe'
        _await_upgrade_exit(tracked, package, self.home, min(deadline, stopped + _UPGRADE_TREE_EXIT_SECONDS))
        return stopped

    def engines(self) -> list[dict[str, Any]]:
        record = self.avibe_home / "runtime" / "model-hub" / "state" / "engine-process.json"
        try:
            payload = json.loads(record.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        return [entry for entry in payload.get("engines", []) if isinstance(entry.get("pid"), int)]

    def healthy_engine(self) -> dict[str, Any]:
        def ready():
            status = self.ok("GET", "/api/models/runtime/status")["runtime"]["status"]
            engines = self.engines()
            return engines[0] if status.get("health") == "ok" and len(engines) == 1 else None

        return _await(ready, what="a healthy engine", seconds=_ENGINE_START_SECONDS, interval=2)

    def close(self) -> None:
        if self._socket_dir is not None:
            shutil.rmtree(self._socket_dir, ignore_errors=True)

    def diagnostics(self) -> str:
        parts = []
        for name in ("logs/vibe_remote.log", "runtime/service_stderr.log", "runtime/ui_stderr.log"):
            path = self.avibe_home / name
            if path.exists():
                parts.append(f"--- {name} (tail) ---\n" + path.read_text(encoding="utf-8", errors="replace")[-6000:])
        return "\n".join(parts)


def _process_is(entry: dict[str, Any]) -> bool:
    """Whether the recorded process is still the one the record names."""

    try:
        return abs(psutil.Process(entry["pid"]).create_time() - float(entry["create_time"])) < 0.01
    except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError, TypeError, ValueError):
        return False


def _await_upgrade_exit(tracked: set[tuple[int, float]], package: Path, home: Path, deadline: float) -> None:
    # A startup helper can fork between the tree snapshot and stop. Its
    # surviving cmd/node children still have their cwd in the installed wheel.
    # Check those and the isolated home (including the engine's runtime cwd),
    # even if their former parents no longer exist. Never signal any process here.
    roots = win_observation.path_roots(package, home)
    watched_cwds = win_observation.PACKAGE_CWDS | {'test-home'}
    started = time.monotonic()
    first_survivors = None
    while True:
        survivors = []
        # psutil caches create_time by PID across scans; compare fresh identities.
        psutil.process_iter.cache_clear()
        for proc in psutil.process_iter(['create_time', 'name', 'cwd']):
            info = proc.info
            cwd = win_observation.cwd_label(info['cwd'], roots)
            if (proc.pid, info['create_time']) in tracked or cwd in watched_cwds:
                survivors.append(f"{win_observation.name_label(info['name'])} (pid={proc.pid}, cwd={cwd})")
        if not survivors:
            if first_survivors:
                elapsed = time.monotonic() - started
                print(f"upgrade-stop: exited after {elapsed:.3f}s: {', '.join(first_survivors)}", flush=True)
            return
        if first_survivors is None:
            first_survivors = survivors
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"vibe stop left processes alive before wheel reinstall: {', '.join(survivors)}")
        time.sleep(min(0.1, remaining))


def _selected_engine_manifest(env: Mapping[str, str], packaged_manifest: Path) -> dict[str, Any]:
    """The manifest the service selects: the one ``VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH`` names, else the packaged one.

    ``_Service`` makes the override absolute before the service starts, so both
    read the same file, and leaves the service no other selector. One that is missing, unreadable or names no version
    fails the run: an acceptance must never pass without knowing what it accepted.
    """

    override = env.get(_ENGINE_MANIFEST_ENV)
    path = Path(override) if override else packaged_manifest
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        pytest.fail(f"the selected engine manifest {path} is unreadable: {exc}")
    version = payload.get("version") if isinstance(payload, dict) else None
    if not isinstance(version, str) or not version.strip():
        pytest.fail(f"the selected engine manifest {path} names no version")
    return payload


def _asset(manifest: dict[str, Any], platform: str) -> dict[str, Any] | None:
    assets = manifest.get("assets")
    return next(
        (asset for asset in assets if isinstance(asset, dict) and asset.get("platform") == platform),
        None,
    ) if isinstance(assets, list) else None


def _assert_installed_engine(runtime: dict[str, Any], selected: dict[str, Any]) -> None:
    """The running engine is the selected manifest's build, not merely its upstream version.

    The service reports the manifest it loaded and verifies the installed
    binary against that manifest's asset, so the loaded asset must be the
    selected one, byte identity included. An ignored override installs the
    packaged engine and fails here even when both name the same upstream version.
    """

    platform = runtime["host_platform"]
    wanted = _asset(selected, platform)
    if wanted is None or not isinstance(wanted.get("sha256"), str):
        pytest.fail(f"the selected engine manifest has no asset for {platform}")
    loaded = runtime["manifest"]
    identity = ("version", "source_sha")
    assert {key: loaded.get(key) for key in identity} == {key: selected.get(key) for key in identity}, runtime
    got = _asset(loaded, platform) or {}
    assert (got.get("sha256"), got.get("size_bytes")) == (wanted["sha256"], wanted.get("size_bytes")), runtime
    status = runtime["status"]
    assert status["verified"] is True and status["installed_version"] == selected["version"], (
        f"installed engine {status['installed_version']}, selected manifest {selected['version']}: {runtime}"
    )


def _add_model(service: _Service, backend: str, model_id: str) -> None:
    baseline = service.ok("GET", f"/api/models/agents/{backend}/models")["agent"].get("catalog_models") or []
    if any(model.get("id") == model_id for model in baseline):
        return
    service.ok("PUT", f"/api/models/agents/{backend}/models", {
        "baseline": baseline,
        "models": [*baseline, {"id": model_id, "origin": "manual"}],
    })


def _route(service: _Service, backend: str, model_id: str, source_id: str, upstream_model: str) -> None:
    _add_model(service, backend, model_id)
    service.ok(
        "PUT", f"/api/models/agents/{backend}/chain?model={model_id}",
        {"hops": [{"source_id": source_id, "model_id": upstream_model}]},
    )
    service.vibe("agent", "update", backend, "--model", model_id)


def _turn(service: _Service, agent: str) -> dict[str, Any]:
    started = service.vibe("agent", "run", "--agent", agent, "--message", "Reply with the upstream's answer.")
    run_id = json.loads(started.stdout)["run"]["id"]
    deadline = time.monotonic() + _TURN_SECONDS
    while True:
        run = json.loads(service.vibe("runs", "show", run_id).stdout)["run"]
        # A Run can end a moment before the inputs of its Turn are settled; its reply is held back until then.
        if run["status"] in {"succeeded", "failed", "canceled"} and not run.get("result_withheld"):
            return run
        assert time.monotonic() < deadline, run
        time.sleep(1)


# Process arguments can contain arbitrary credentials (including in URLs, script
# bodies and positionals). Emit known literal words only; never trim and echo a secret.
_INSTALL_WORDS = frozenset({
    'python.exe', 'pythonw.exe', 'pytest', 'pip', '-m', '-c', 'install', 'vibe',
    'vibe.log_sink', 'vibe.ui_server', 'service_main.py', '--max-bytes', '--retain-bytes',
    'pwsh.exe', 'powershell.exe', 'cmd.exe', 'vibe.exe', 'node.exe', 'runner.worker.exe',
    'ui_stdout.log', 'ui_stderr.log', 'service_stdout.log', 'service_stderr.log',
})


def _install_argv(argv):
    if argv is None:
        return '<unreadable>'
    words = [ntpath.basename(arg).lower() for arg in argv[:24]]
    return [word if word in _INSTALL_WORDS else '<redacted>' for word in words] + (
        ['<more>'] if len(argv) > 24 else []
    )


def test_install_diagnostic_redacts_untrusted_arguments():
    secrets = ['--token', 'short', '--api-key=private', 'https://u:pw@host', 'vibe.secret',
               'print("private")', 'a' * 2048, 'vibe\n::warning::private']
    assert win_observation.name_label('private window title: secret') == '<redacted>'
    assert win_observation.name_label('MsMpEng.exe') == 'msmpeng.exe'
    assert _install_argv(['python.exe', '-m', 'vibe.log_sink', *secrets]) == [
        'python.exe', '-m', 'vibe.log_sink', *(['<redacted>'] * len(secrets)),
    ]


def test_install_census_failure_keeps_only_labels_and_no_extra_install(monkeypatch, tmp_path, capsys):
    package = tmp_path / 'site-packages' / 'vibe'
    roots = win_observation.path_roots(package, tmp_path / 'home')
    seen = threading.Event()

    class Process:
        pid = 123

        def is_running(self):
            return True

        def cmdline(self):
            return ['node.exe', r'C:\private-token\npm-cli.js', 'private-key']

        def as_dict(self, *, attrs):
            assert 'cmdline' not in attrs and 'environ' not in attrs
            return dict(name='private-title-or-key', cwd=str(package / 'private-directory'), ppid=10, create_time=7)

    def processes():
        yield Process()
        seen.set()

    monkeypatch.setattr(psutil, 'process_iter', processes)
    with pytest.raises(RuntimeError, match='original failure'):
        with win_observation.sample_pip(roots):
            assert seen.wait(2)
            raise RuntimeError('original failure')
    output = capsys.readouterr().out
    assert '[123, 10, 7, "<redacted>", "package"]' in output
    assert 'install-cwd-holder during-pip' in output
    assert '"argv": ["node.exe", "npm-cli.js", "<redacted>"]' in output and 'private-' not in output


@pytest.mark.parametrize('exits', [True, False])
def test_upgrade_exit_wait_covers_reparented_package_holder_and_tracked_engine(tmp_path, monkeypatch, exits):
    from types import SimpleNamespace

    package = tmp_path / 'site-packages' / 'vibe'
    home = tmp_path / 'home'
    # The installer has never seen a PID record for the shell. The engine is
    # tracked before stop and still matters even if its cwd is outside our roots.
    shell = SimpleNamespace(pid=23, info={'name': 'cmd.exe', 'cwd': str(package), 'create_time': 1.0})
    engine = SimpleNamespace(pid=24, info={'name': 'cliproxyapi.exe', 'cwd': None, 'create_time': 2.0})
    reused = SimpleNamespace(pid=24, info={'name': 'node.exe', 'cwd': None, 'create_time': 3.0})
    scans = iter(([shell, engine], [shell, engine], [reused]))
    def process_iter(attrs):
        return next(scans)

    process_iter.cache_clear = lambda: None
    monkeypatch.setattr(psutil, 'process_iter', process_iter)
    deadline = time.monotonic() + (2 if exits else 0)
    if exits:
        _await_upgrade_exit({(24, 2.0)}, package, home, deadline)
        assert next(scans, None) is None
    else:
        with pytest.raises(AssertionError, match=r'cmd\.exe \(pid=23.*cliproxyapi\.exe \(pid=24'):
            _await_upgrade_exit({(24, 2.0)}, package, home, deadline)


def test_package_cwd_summary_includes_non_python_holders(monkeypatch, capsys, tmp_path):
    from types import SimpleNamespace

    package = tmp_path / 'site-packages' / 'vibe'
    def proc(pid, parent, born, exe, cwd, args):
        info = dict(name=exe, exe=exe, ppid=parent, create_time=born, cwd=str(cwd), cmdline=args)
        return SimpleNamespace(pid=pid, info=info, is_running=lambda: True)

    processes = [
        proc(20, 90, 2, 'cmd.exe', package, ['cmd.exe', '/c', r'C:\private-path\npm.cmd', 'install']),
        proc(21, 20, 3, 'node.exe', package.with_name('~ibe'), ['node.exe', 'private-key.js']),
        proc(90, 0, 4, 'pwsh.exe', tmp_path, ['private-value']),  # Reused parent PID.
    ]
    monkeypatch.setattr(psutil, 'process_iter', lambda attrs: iter(processes))
    monkeypatch.setattr(sysconfig, 'get_path', lambda key: str(package.parent))
    _observe_install(time.monotonic(), tmp_path, failure=True)
    lines = capsys.readouterr().out.splitlines()
    summary = next(line for line in lines if line.startswith('install-observation failure'))
    assert 'package_cwd_hits=2' in summary
    short = json.loads(summary.split(' rows=')[1])
    assert [(r['pid'], r['package_hits']) for r in short] == [(20, ['cwd']), (21, ['cwd'])]
    details = [json.loads(line[line.index('{'):]) for line in lines if line.startswith('install-cwd-holder')]
    assert [(r['parents'], r['argv']) for r in details] == [
        ([], ['cmd.exe', '/c', 'npm.cmd', 'install']), (['cmd.exe'], ['node.exe', '<redacted>']),
    ]
    assert 'seconds_to_no_observed_package_paths=not established' in lines[-1]
    assert not any('private-' in line for line in lines)


def _install_snapshot(package, home, rows, census, deadline):
    roots = [(package, 'site-packages/vibe'), (package.with_name('~ibe'), 'site-packages/~ibe'),
             (home, 'test-home'), (Path.cwd(), 'checkout'), (package.parent, 'site-packages')]
    selected = []
    # Collect identity and cwd first: one slow open-file lookup must not hide a
    # short-lived sink whose working directory we could already have observed.
    wide_roots = win_observation.path_roots(package, home)
    for proc in psutil.process_iter(['exe', 'cmdline', 'cwd', 'name', 'ppid', 'create_time']):
        if time.monotonic() >= deadline:
            return False
        info = proc.info
        census.append(win_observation.process_row(proc, info, wide_roots))
        argv, exe = info['cmdline'], info['exe']
        if Path(exe or '') != Path(sys.executable) and not any('vibe' in s.lower() for s in argv or []):
            continue
        try:
            cwd = Path(info['cwd']) if info['cwd'] else None
            # Only log known path roots, not arbitrary path components or filenames.
            label = next((name if cwd == root else name + '/<redacted>' for root, name in roots
                          if cwd and cwd.is_relative_to(root)), '<other>' if cwd else '<unreadable>')
            hits = ['cwd'] if cwd and any(cwd.is_relative_to(root) for root, _ in roots[:2]) else []
            unknown = [] if cwd else ['cwd']
            rows.append(dict(pid=proc.pid, ppid=info['ppid'], created=info['create_time'],
                             exe=_install_argv([info['name'] or ''])[0], argv=_install_argv(argv),
                             cwd=label, package_hits=hits, unreadable=[*unknown, 'not scanned']))
            selected.append((len(rows) - 1, proc, hits, unknown))
        except psutil.NoSuchProcess:
            continue
    for index, proc, hits, unknown in selected:
        for field, read in [('mapped', proc.memory_maps), ('open', proc.open_files)]:
            if time.monotonic() >= deadline:
                return False
            try:
                if not proc.is_running():
                    unknown.append('exited during scan')
                    break
                if any(Path(item.path).is_relative_to(root) for item in read() for root, _ in roots[:2]):
                    hits = [*hits, field]
            except psutil.NoSuchProcess:
                unknown.append('exited during scan')
                break
            except (psutil.AccessDenied, OSError):
                unknown.append(field)
        rows[index] = dict(rows[index], package_hits=hits, unreadable=unknown)
    return True


def _observe_install(stopped, home, *, failure=False):
    """Observe matching processes only; Windows file enumeration is best effort."""
    package = Path(sysconfig.get_path('purelib')) / 'vibe'
    deadline = (time.monotonic() if failure else stopped) + 2
    while True:
        rows, census, complete = [], [], []

        # Windows handle enumeration itself can stall. The caller must still
        # install at the deadline, not wait for process inspection or a clean result.
        def scan(rows=rows, census=census, complete=complete):
            try:
                complete.append(_install_snapshot(package, home, rows, census, deadline))
            except (psutil.Error, OSError, ValueError, RuntimeError):
                complete.append(False)

        worker = threading.Thread(target=scan, daemon=True)
        worker.start()
        worker.join(max(0, deadline - time.monotonic()))
        finished = not worker.is_alive() and complete == [True]
        snapshot = rows.copy()
        elapsed = time.monotonic() - stopped
        all_rows = census.copy()
        holders = [row for row in all_rows if row[4] in win_observation.PACKAGE_CWDS]
        selected = {(row['pid'], row['created']) for row in snapshot}
        # Include even a holder outside the mapped-file scan's selection. Its
        # cwd is evidence in its own right; do not start another scan or wait.
        snapshot.extend(dict(pid=pid, ppid=ppid, created=born, exe=exe, cwd=cwd, argv=argv,
                             package_hits=['cwd']) for pid, ppid, born, exe, cwd, argv in holders
                        if (pid, born) not in selected)
        hits = any(row['package_hits'] for row in snapshot)
        unknown = not finished or any(row.get('unreadable') for row in snapshot)
        print(f"install-observation {'failure' if failure else 'before'} +{elapsed:.3f}s "
              f"complete={finished} package_cwd_hits={len(holders)} rows={json.dumps(snapshot)}", flush=True)
        win_observation.print_rows(f"{'failure' if failure else 'before'} +{elapsed:.3f}s complete={finished}", all_rows)
        left = deadline - time.monotonic()
        if failure or (not hits and not unknown) or left <= 0:
            measured = f'{elapsed:.3f}' if not hits and not unknown else 'not established'
            print(f'install-observation seconds_to_no_observed_package_paths={measured}', flush=True)
            return
        time.sleep(min(0.1, left))


def _start_published_3211(service: _Service) -> None:
    # Keep the existing UI-bind allowance separate: the service race in #6258
    # was on the launch AFTER a bind rollback. Only count newly appended lines.
    runtime = service.avibe_home / 'runtime'
    logs = (service.avibe_home / 'logs/vibe_remote.log', runtime / 'service_stderr.log')

    def snapshot():
        return tuple(path.read_bytes() if path.exists() else b'' for path in logs)

    before = snapshot()
    result = service.vibe('start', '--no-open-browser', check=False)
    if result.returncode == 0:
        return
    stderr = result.stderr.rstrip()
    error = stderr.rpartition('\n')[2]
    traces = stderr.split('Traceback (most recent call last):\n')
    if (
        result.returncode == 1 and len(traces) == 3
        and re.search(r'\\shutil\.py", line \d+, in _rmtree_unsafe\n', traces[1])
        and re.search(r'\\runtime\.py", line \d+, in start_ui\n', traces[2])
        and re.search(r'\\tempfile\.py", line \d+, in cleanup\n', traces[2])
        and re.fullmatch(r"PermissionError: \[WinError 32\] .+: '.+\\\\avibe-ui-bind-[a-z0-9_]+\\\\result'", error)
        and traces[1].endswith(f'\n{error}\n\nDuring handling of the above exception, another exception occurred:\n\n')
    ):
        print('Retrying published 3.2.11 start after UI bind result sharing violation', flush=True)
        before = snapshot()
        result = service.vibe('start', '--no-open-browser', check=False)
        if result.returncode == 0:
            return
    if result.returncode == 1 and re.fullmatch(
        r'RuntimeError: Vibe service process pid=\d+ exited before acquiring the service lock',
        result.stderr.rstrip().rpartition('\n')[2],
    ):
        failures = [
            line for old, new in zip(before, snapshot()) if new.startswith(old)
            for line in new[len(old):].decode('utf-8', errors='replace').splitlines() if 'Failed to start:' in line
        ]
        pid_error = ('ERROR:root:Failed to start: [WinError 32] The process cannot access the file because '
                     f"it is being used by another process.: {str(runtime / 'vibe.pid')!r}")
        if len(failures) == 1 and (failures[0] == pid_error or re.fullmatch(
            r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} - root - ERROR - \[service_main\.py:323\] - main\(\) - '
            r'Failed to start: compatible schema is missing required index ix_message_deliveries_turn', failures[0],
        )):
            print('Retrying published 3.2.11 after known service startup failure:', failures[0], flush=True)
            service.vibe('start', '--no-open-browser')
            return
    raise AssertionError((result.args, result.returncode, result.stdout[-4000:], result.stderr[-4000:]))


@pytest.mark.e2e_service
def test_published_3211_home_starts_restarts_and_answers_after_upgrade(tmp_path, capsys) -> None:
    import sqlite3

    if os.name != 'nt':
        pytest.skip('installed Windows wheel upgrade')
    wheel = Path(os.environ['AVIBE_ACCEPTANCE_WHEEL']).resolve(strict=True)
    # This test replaces the installed package. Never run it against a developer's Python.
    assert os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
    assert Path(sys.executable).samefile(os.environ['AVIBE_CI_PYTHON'])
    from packaging.utils import parse_wheel_filename
    from packaging.version import Version

    expected = parse_wheel_filename(wheel.name)[1]
    service = _Service(tmp_path / 'home', _free_port())
    service.env['HOME'] = str(service.home)

    def installed_version():
        return Version(service.python('-c', "from importlib.metadata import version; print(version('avibe-os'))").stdout.strip())

    package = Path(sysconfig.get_path('purelib')) / 'vibe'
    roots = win_observation.path_roots(package, service.home)

    def install_candidate():
        for flags in (('--force-reinstall', '--no-deps'), ()):
            with win_observation.sample_pip(roots):
                service.python('-m', 'pip', 'install', *flags, str(wheel))
        assert installed_version() == expected

    try:
        service.python('-m', 'pip', 'install', '--only-binary=avibe-os', '--force-reinstall', '--no-deps', 'avibe-os==3.2.11')
        service.python('-m', 'pip', 'install', 'avibe-os==3.2.11')
        assert installed_version() == Version('3.2.11')
        protection = win_observation.defender_status()
        service.seed_config()
        _start_published_3211(service)
        service.wait_ready()
        # Bypass capture only for the redacted diagnostics. The exit gate
        # tests liveness; the handle observations around pip stay best-effort.
        with capsys.disabled():
            win_observation.host_flags(package, protection)
            stopped = service.stop_for_upgrade()
        try:
            with capsys.disabled():
                install_candidate()
        except Exception as error:
            with capsys.disabled():
                query = threading.Thread(target=win_observation.restart_manager, args=(package,), daemon=True)
                query.start()
                _observe_install(stopped, service.home, failure=True)
                query.join(5.5)
                # Preserve the original pip error/traceback below. Do not echo
                # unrestricted pip output or the version probe's stdout/stderr.
                reason = ('WinError 32: sharing violation' if 'WinError 32' in str(error) else type(error).__name__)
                try:
                    version = service.vibe('--version', check=False, timeout=10).returncode
                except (OSError, subprocess.TimeoutExpired) as probe_error:
                    version = type(probe_error).__name__
                print(f'install-observation install error={reason}; python -m vibe --version result={version}', flush=True)
            raise
        service.seed_packaged_archive()
        service.vibe('start', '--no-open-browser')
        service.wait_ready()
        def running_generation():
            lock = service.avibe_home / 'runtime' / 'service.lock'
            record = json.loads(lock.read_text(encoding='utf-8'))
            pid, token = record.get('pid'), record.get('start_token')
            if record.get('phase') == 'running' and isinstance(pid, int) and pid > 0 and token:
                return pid, token
            return None

        previous = _await(running_generation, what='the upgraded service lock', seconds=120)
        service.vibe('restart')

        def restarted():
            current = running_generation()
            return current if current and current[0] != previous[0] and current != previous else None

        _await(restarted, what='a new service PID after restart', seconds=120)
        new_pid_at = time.monotonic()
        service.wait_ready()
        version, storage, first_offset = _await_device_ready(
            service,
            since=new_pid_at,
            what='device_channel == 1 and device_storage == ready after restart',
        )
        assert version['device_channel'] == 1 and storage['state'] == 'ready', (version, storage)
        with capsys.disabled():
            print(
                f'device-answer-window after restart: device_channel first read 1 at +{first_offset:.3f}s since new PID',
                flush=True,
            )
        registry = service.avibe_home / 'state' / 'vibe.sqlite'
        # Ask the installed candidate, not the checkout or a fixed release stamp.
        head = service.python('-c', 'from alembic.script import ScriptDirectory; '
                              'from storage.migrations import alembic_config; '
                              'print(ScriptDirectory.from_config(alembic_config()).get_current_head())').stdout.strip()
        with contextlib.closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(head,)]
            receipt, = db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
            assert json.loads(receipt)['phase'] == 'paired'
        with _upstream(protocol='openai_chat', models=[_CHAT_MODEL], required_api_key=_CHAT_KEY) as chat:
            service.ok('POST', '/api/models/runtime/start', timeout=_ENGINE_START_SECONDS)
            service.healthy_engine()
            source = service.ok('POST', '/api/models/sources', {
                'kind': 'api_key', 'vendor': 'custom', 'display_name': 'Upgrade Chat',
                'base_url': f'{chat.url}/v1', 'key': _CHAT_KEY, 'protocol': 'openai_chat',
            }, timeout=120)['source']
            _route(service, 'vibey', _VIBEY_MODEL, source['id'], _CHAT_MODEL)
            turn = _turn(service, 'vibey')
            assert turn['status'] == 'succeeded' and _REPLY in (turn.get('result_text') or ''), turn
            assert any(request['path'] == '/v1/chat/completions' for request in chat.requests())
    except BaseException:
        print(service.diagnostics())
        raise
    finally:
        # The candidate is already installed on success. On failure CI stops
        # here (-x); a cleanup reinstall would bypass the exit gate or retry pip.
        try:
            service.stop()
        finally:
            service.close()


@pytest.mark.e2e_service
def test_fresh_install_serves_vibey_and_claude_through_the_hub_and_reaps_an_orphaned_engine(tmp_path) -> None:
    """Scenario: MH-SERVICE-001 — the installed service, end to end from a fresh home."""
    home = Path(os.environ["HOME"])
    service = _Service(home, _free_port())
    service.seed_config()
    service.seed_packaged_archive()
    started: list[dict[str, Any]] = []
    # The Anthropic relay takes the key only as Bearer, which is how the engine
    # sends a custom relay's key, so the Source must also verify with it (#2667).
    with _upstream(protocol="openai_chat", models=[_CHAT_MODEL], required_api_key=_CHAT_KEY) as chat, _upstream(
        protocol="anthropic", models=[_CLAUDE_MODEL], required_api_key=_ANTHROPIC_KEY,
        required_auth_scheme="bearer",
    ) as anthropic:
        try:
            service.vibe("start", "--no-open-browser", timeout=300)
            service.wait_ready()

            # The engine installs from the selected manifest (a candidate's, else the
            # packaged one) and becomes healthy.
            runtime = service.ok("POST", "/api/models/runtime/start", timeout=_ENGINE_START_SECONDS)["runtime"]
            first = service.healthy_engine()
            started.append(first)
            # Read once healthy: while it installs, no version is reported yet.
            _assert_installed_engine(
                service.ok("GET", "/api/models/runtime/status")["runtime"],
                _selected_engine_manifest(service.env, service.packaged_engine_manifest()),
            )
            # CI names the asset each runner must get, which is not always
            # Python's architecture: Windows on Arm runs x64 Python.
            expected_platform = os.environ.get("AVIBE_EXPECT_ENGINE_PLATFORM")
            if expected_platform:
                assert runtime["host_platform"] == expected_platform, runtime

            # API-key Sources save through the real credential check, which
            # requires the listing to refuse a request without the key.
            chat_source = service.ok("POST", "/api/models/sources", {
                "kind": "api_key", "vendor": "custom", "display_name": "Acceptance Chat",
                "base_url": f"{chat.url}/v1", "key": _CHAT_KEY, "protocol": "openai_chat",
            }, timeout=120)["source"]
            anthropic_source = service.ok("POST", "/api/models/sources", {
                "kind": "api_key", "vendor": "custom", "display_name": "Acceptance Anthropic",
                "base_url": anthropic.url, "key": _ANTHROPIC_KEY, "protocol": "anthropic",
            }, timeout=120)["source"]
            # A Vibey turn gets the upstream's reply through the hub.
            _route(service, "vibey", _VIBEY_MODEL, chat_source["id"], _CHAT_MODEL)
            vibey = _turn(service, "vibey")
            assert vibey["status"] == "succeeded", vibey
            assert _REPLY in (vibey.get("result_text") or ""), vibey
            assert any(item["path"] == "/v1/chat/completions" for item in chat.requests())

            # So does a Claude Code turn in hub mode, once the person switches Claude Code on:
            # a new install starts it off, and the running service takes it on at once.
            enabled = service.ok("POST", "/api/config", {"agents": {"claude": {"enabled": True}}})
            assert enabled["agent_backend_runtime"]["hot_reconciled"] is True, enabled
            service.ok("PATCH", "/api/models/agents/claude/mode", {"mode": "hub"})
            _route(service, "claude", _CLAUDE_MODEL, anthropic_source["id"], _CLAUDE_MODEL)
            claude = _turn(service, "claude")
            assert claude["status"] == "succeeded", claude
            assert _REPLY in (claude.get("result_text") or ""), claude
            assert any(item["path"] == "/v1/messages" for item in anthropic.requests())

            # Kill the service outright: its engine is left running.
            first = service.engines()[0]
            service.kill_service()
            assert _process_is(first), "the engine should outlive a killed service"

            # The next start reaps that engine before it runs a new one.
            service.vibe("start", "--no-open-browser", timeout=300)
            service.wait_ready()
            service.ok("POST", "/api/models/runtime/start", timeout=_ENGINE_START_SECONDS)
            second = service.healthy_engine()
            started.append(second)
            assert second["pid"] != first["pid"] or second["create_time"] != first["create_time"]
            assert not _process_is(first), "the orphaned engine is still running"
            log = (service.avibe_home / "logs" / "vibe_remote.log").read_text(encoding="utf-8", errors="replace")
            assert "Reaped a Model Hub engine left running by an earlier service" in log

            service.vibe("stop", timeout=120)
            assert service.engines() == []
            assert not _process_is(second)
        except BaseException:
            print(service.diagnostics())
            raise
        finally:
            service.stop()
            service.close()
            for entry in started:
                if _process_is(entry):
                    psutil.Process(entry["pid"]).kill()
