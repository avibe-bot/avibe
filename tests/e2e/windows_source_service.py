"""Installed Windows service acceptance, only on an isolated hosted Windows runner.

The launcher runs from the checkout; Avibe runs from a wheel outside the
checkout. A synthetic Go backend replaces only the provider. A separate home
and released wheel observe the local-only command with the same piped input.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import psutil

_SCRIPT = str(Path(__file__).resolve())
_SOURCE = "b" * 32
_NEXT = "d" * 32


def _admit_fixture(root: Path) -> None:
    from core import avault_verification as av
    from vibe import api

    table = av.VERIFIED_BINARIES_PATH.resolve()
    assert Path(sys.prefix).resolve() == root / "venv" and table.is_relative_to(root / "venv")
    exe = root / "avault.exe"
    data = json.loads(table.read_bytes())
    # Only this job's disposable installed copy gets the exact test binary.
    with exe.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    data["releases"]["0.1.999"] = {"windows-x64": {"sha256": digest, "size": exe.stat().st_size}}
    table.write_text(json.dumps(data), encoding="utf-8")
    api._persist_avault_cli_path(str(exe))


def _connect(root: Path, sid: str, old: str | None) -> None:
    from vibe import api, vault_sources as sources
    from vibe.authorization import instance_owner_context

    engine = api._vault_engine()
    owner = instance_owner_context()
    assert api.avault_supports_onepassword()
    request = dict(source_id=sid, replace_source_id=old)
    key = sources.challenge(engine, request, user_context=owner, binding="offline")
    assert "protected_receiver" not in key
    sender = subprocess.run([root / "source_box.exe"], input=json.dumps({**key, "source_id": sid}).encode(),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True)
    request.update(blind_box=json.loads(sender.stdout), approval={k: key[k] for k in ("nonce", "expires_at_unix")})
    result = sources.connect(engine, request, user_context=owner, binding="offline")
    assert result["source"]["source_id"] == sid
    # The metadata read is not one of the ten deliveries measured below.
    if sid == _SOURCE:
        sources.prepare(engine, ["EXAMPLE_LOGIN"], opening=True, user_context=owner)


async def _jobs(count: int) -> None:
    from core.command_runner import run_supervised_command

    async def one():
        # Only the child knows the value. Its ordinary output must not be parsed
        # as an exchange frame, and the control pipe must not keep this job alive.
        command = [sys.executable, "-IB", "-m", "vibe", "vault", "run", "--env", "LOGIN=EXAMPLE_LOGIN", "--",
                   sys.executable, "-IBS", "-c", "import os; assert os.environ.get('LOGIN'); print('ran')"]
        result = await run_supervised_command(command=command, cwd=os.getcwd(), timeout_seconds=90,
                                              label="offline-source", discard_stderr=True)
        assert not result.timed_out and result.exit_code == 0 and result.stdout.strip() == "ran"

    await asyncio.gather(*(one() for _ in range(count)))


def _released_pair() -> None:
    from importlib.metadata import version
    from vibe import api

    # Use the published wheel's installer, table and staged executable unmodified.
    assert version("avibe-os") == "3.3.0" and Path(api.__file__).resolve().is_relative_to(Path(sys.prefix))
    assert api.AVAULT_VERSION == "0.1.22" and api.ensure_avault_installed()["ok"]
    launch = api._prepare_verified_avault_launch()
    assert launch.target == "windows-x64" and launch.version == "0.1.22"
    assert Path(launch.resolved_source_path).resolve().is_relative_to(Path.home())


def _piped_input(service, *, released: bool) -> None:
    # The target reports only the document length and equality, never any bytes
    # of input or of the injected field. No shell or intermediate consumer.
    document = bytes.fromhex("000a0d0a1a7f80feff")
    target = ("import os,sys; assert os.environ.pop('LOGIN',None); data=sys.stdin.buffer.read(); "
              "print('input',len(data),int(data==bytes.fromhex('000a0d0a1a7f80feff')))")
    name = "OWN_TEST" if released else "EXAMPLE_LOGIN"
    command = [sys.executable, "-IB", "-m", "vibe", "vault", "run", "--env", f"LOGIN={name}",
               "--reason", "Check whether the command receives its input.", "--", sys.executable, "-IBS", "-c", target]
    result = subprocess.run(command, input=document, capture_output=True, cwd=service.home,
                            env=service.env, timeout=90)
    assert result.returncode == 0, "piped command failed"
    head, count, equal = result.stdout.strip().split()
    assert head == b"input" and count.isdigit() and equal in {b"0", b"1"}
    if released:
        print("Released Avibe 3.3.0 / avault 0.1.22, local-only, field present, exit 0:",
              len(document), "sent,", int(count), "received, exact match:", equal == b"1", flush=True)
    else:
        assert int(count) == len(document) and equal == b"1"
        print("Source run: binary command input matched, field present, exit 0.")


def _installed(action: str) -> None:
    if action == "released":
        return _released_pair()
    from core import avault_verification as av
    from vibe import api, internal_client, vault_sources as sources, windows_source as wire
    from vibe.authorization import instance_owner_context

    root = Path(sys.prefix).resolve().parent
    assert av.VERIFIED_BINARIES_PATH.resolve().is_relative_to(root / "venv")
    if action == "admit":
        _admit_fixture(root)
    elif action == "image":
        print(wire.verified_pair().image)
    elif action == "connect":
        _connect(root, _SOURCE, None)
    elif action == "replace":
        _connect(root, _NEXT, _SOURCE)
    elif action == "reconnect":
        _connect(root, "e" * 32, None)
    elif action == "disconnect":
        assert sources.disconnect(api._vault_engine(), _NEXT, user_context=instance_owner_context())["ok"]
    elif action == "reset":
        internal_client.retire_windows_sources()
    elif action == "activate":
        api._activate_avault(root / "avault.exe", had_prior_binary=True)
    elif action in ("race", "job"):
        asyncio.run(_jobs(2 if action == "race" else 1))
    elif action == "spent":
        from sqlalchemy import func, select
        from storage.models import vault_source_requests as costs
        with api._vault_engine().connect() as conn:
            print(conn.scalar(select(func.sum(costs.c.requests)).where(costs.c.source_id == _SOURCE)))
    else:
        raise AssertionError("unexpected step")


def _helpers(image: Path) -> set[psutil.Process]:
    return {p for p in psutil.process_iter(["exe"]) if p.info["exe"] and Path(p.info["exe"]) == image}


def _exercise(root: Path, *, released: bool) -> None:
    from tests.e2e.test_model_hub_service_acceptance import _Service, _free_port

    directory_name = "local-input-test" if released else "source-test"
    assert root == (Path(os.environ["RUNNER_TEMP"]) / directory_name).resolve()
    assert Path(sys.prefix).resolve() == root / "venv"
    # Windows verifies the ACLs of every staging ancestor. Use the disposable
    # runner account's own profile, not a shared workspace on another drive.
    with tempfile.TemporaryDirectory(prefix="source-", dir=Path.home()) as directory:
        home = Path(directory)
        service = _Service(home, _free_port())
        service.env = {k: v for k, v in service.env.items() if not k.upper().startswith(
            ("GITHUB_", "ACTIONS_", "GH_", "INPUT_", "PYTHONPATH", "AVAULT_"))}
        service.env.update(HOME=directory, AVAULT_HOME=str(home / "store"), AVAULT_STORE="file",
                           APPDATA=str(home / "roaming"), LOCALAPPDATA=str(home / "local"))

        def step(action: str) -> str:
            result = service.python("-IB", _SCRIPT, action, check=False)
            # Never publish raw process output, control replies, logs or homes.
            if result.returncode:
                raise AssertionError(f"{action} failed ({result.returncode})")
            return result.stdout.strip()

        service.seed_config()
        if released:
            step("released")
        else:
            step("admit")
            image = Path(step("image"))
            assert image.is_relative_to(home) and not _helpers(image)
        try:
            assert not service.vibe("start", "--no-open-browser", check=False).returncode
            service.wait_ready()
            if released:
                assert not service.vibe("vault", "generate", "OWN_TEST", check=False).returncode
                _piped_input(service, released=True)
                assert not service.vibe("stop", check=False).returncode
                return
            lock = json.loads((service.avibe_home / "runtime" / "service.lock").read_bytes())
            pid = int(lock["pid"])
            assert service._runs_here(pid)
            interpreter = Path(psutil.Process(pid).exe())
            assert interpreter in {Path(sys.executable), Path(sys._base_executable)}
            print("Installed controller: Python", sys.version.split()[0], interpreter.name, "(not a tool shim)")
            step("connect")
            first, = _helpers(image)
            step("reset")
            assert not first.is_running() and not _helpers(image)
            before = int(step("spent"))
            step("race")
            winner, = _helpers(image)
            # The previous helper's active-ID list was lost on reset, not just
            # its session. One open (2), one fresh list (1), two reads (2 each).
            cold = int(step("spent")) - before
            assert cold == 7, cold
            for _ in range(10):
                step("job")
                assert _helpers(image) == {winner}
            warm = int(step("spent")) - before - cold
            assert warm == 20, warm
            print("Two cold jobs: one open and one list, seven requests. Ten further jobs: same process, twenty requests.")
            _piped_input(service, released=False)
            assert _helpers(image) == {winner} and int(step("spent")) - before == 29
            step("activate")
            assert not winner.is_running() and not _helpers(image)
            step("job")
            old, = _helpers(image)
            step("replace")
            replacement, = _helpers(image)
            assert not old.is_running() and replacement != old
            step("disconnect")
            assert not replacement.is_running() and not _helpers(image)
            step("reconnect")
            last, = _helpers(image)
            assert not service.vibe("stop", check=False).returncode
            assert not last.is_running() and not _helpers(image)
            print("Helper exit observed after reset, activation, replacement, disconnect and service stop.")
        finally:
            if any(service._runs_here(pid) for pid in service._recorded_pids()):
                service.stop()
            service.close()


if __name__ == "__main__":
    if os.name != "nt" or sys.flags.optimize:
        raise SystemExit("requires Windows with assertions enabled")
    if sys.flags.isolated:
        _installed(sys.argv[1])
    elif os.environ.get("GITHUB_ACTIONS") == "true":
        _exercise(Path(sys.argv[1]).resolve(), released=sys.argv[2:] == ["released"])
    else:
        raise SystemExit("requires a disposable hosted runner")
