"""Old Terminal and one scripted Agent Turn in the disposable self-update case."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from zipfile import ZipFile

from .agent import MODEL, Source


class Failure(Exception):
    """Only fixed reason codes may reach the gate verdict."""


def require(ok, reason):
    if not ok:
        raise Failure(reason)


def inspect_turn(database, session, run):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("begin")
        turns = db.execute(
            "SELECT id, state, terminal_outcome FROM session_turns WHERE session_id=?", (session,)
        ).fetchall()
        runs = db.execute(
            "SELECT id, agent_name, status FROM agent_runs WHERE session_id=?", (session,)
        ).fetchall()
    require(len(turns) == len(runs) == 1 and runs[0][:2] == (run, "ipc-row"), "identity")
    return (*turns[0], runs[0][2])


def readback(rows, terminal, session, old, target, since):
    counts = {"terminal": 0, "agent": 0, "gaps": 0}
    agents = set()
    changed = False
    interrupted = False
    for start, role, pid, sid, parent, version, before, after, kind, status in sorted(rows, key=lambda r: r[0]):
        require(version == old[1], "client_changed")
        if role == "terminal":
            require(pid == terminal and sid is None, "terminal_changed")
        else:
            require(role == "agent" and sid == session and pid not in agents, "agent_changed")
            agents.add(pid)
        require(kind in ("gap", "ok"), "refused" if kind == "refused" else "probe_failed")
        for endpoint in (before, after):
            require(endpoint is None or endpoint in (old, target), "unexpected_service")
        stable = before is not None and before == after
        if kind == "gap":
            stopped = before is None or (before == old and after is None)
            require(old != target and stopped and status is None and not changed and start < since, "unexpected_gap")
            interrupted = True
            counts["gaps"] += 1
            continue
        require(status == 200, "refused")
        if not stable:
            continue  # An exchange spanning a replacement proves neither side.
        if role == "agent":
            require(parent == before[0], "orphan")
        if before == target:
            changed = target != old
            if start >= since:
                counts[role] += 1
        else:
            require(not changed and not interrupted and start < since, "old_service_returned")
    return counts


class Row:
    def __init__(self, home, env, version):
        self.root = home / "ipc-row"
        self.bin = self.root / "old/bin"
        self.avibe = home / ".avibe"
        require(Path(env["HOME"]) == home and Path(env["AVIBE_HOME"]) == self.avibe, "wrong_home")
        self.env = {**env, "LC_ALL": "C", "PATH": f"{self.bin}:{env['PATH']}"}
        self.version = version
        self.terminal = self.source = None

    def command(self, *args, timeout=30, message=None):
        result = subprocess.run(args, input=message or b"", capture_output=True, timeout=timeout,
                                cwd=self.root, env=self.env)
        require(result.returncode == 0, "command_failed")
        return result.stdout

    def install(self, wheel):
        self.root.mkdir(mode=0o700)
        self.command(sys.executable, "-I", "-m", "venv", self.bin.parent, timeout=90)
        with ZipFile(wheel) as archive, wheel.open("rb") as stream:
            lock = archive.read("vibe/dependency_constraints.txt")
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        requirements = self.root / "requirements.txt"
        requirements.write_bytes(lock + f"\n{wheel.as_uri()} --hash=sha256:{digest}\n".encode())
        self.command(self.bin / "python", "-I", "-m", "pip", "--isolated", "install", "--disable-pip-version-check",
                     "--only-binary=:all:", "--require-hashes", "--no-input", "-r", requirements, timeout=240)
        self.seed()

    def seed(self):
        require(self.command(self.bin / "vibe", "version").strip() == f"avibe-os {self.version}".encode(), "wrong_wheel")
        shutil.copyfile(Path(__file__).with_name("probe.py"), self.root / "probe.py")
        require(self.env.get("AVAULT_STORE") == "file" and Path(self.env["AVAULT_HOME"]).parent == self.root.parent,
                "store_not_isolated")
        (self.root / "samples").touch(exist_ok=False)

    def turn(self):
        return inspect_turn(self.avibe / "state/vibe.sqlite", self.session, self.run)

    def samples(self, target, since):
        rows = [json.loads(line) for line in (self.root / "samples").read_text().splitlines()]
        return readback(rows, self.terminal.pid, self.session, self.old, target, since)

    def wait_live(self, target, since):
        deadline = time.monotonic() + 70
        while time.monotonic() < deadline:
            counts = self.samples(target, since)
            require(self.terminal.poll() is None, "terminal_exited")
            if min(counts["terminal"], counts["agent"]) >= 3:
                turn, state, _, run_status = self.turn()
                require(state == "active" and run_status == "running", "not_active")
                return turn, counts
            time.sleep(0.5)
        raise Failure("missing_reads")

    def start(self, service_pid, request):
        def api(method, path, data=None):
            status, body = request(method, path, data)
            require(200 <= status < 300, "source_setup")
            return body

        self.old = [service_pid, self.version]
        self.source = Source(self.root)
        self.source.configure(api)
        cli = self.bin / "vibe"
        task = json.loads(self.command(cli, "task", "add", "--name", "ipc-mac-row", "--at",
                                       "2037-01-01T01:00:00+00:00", "--shell", "true"))["definition"]["id"]
        (self.root / "task").write_text(task)
        self.command(cli, "agent", "create", "ipc-row", "--backend", "vibey", "--model", MODEL)
        run = json.loads(self.command(cli, "agent", "run", "--agent", "ipc-row", "--cwd", str(self.root),
                                      "--message-file", "-", message=self.source.marker.encode()))["run"]
        self.run, self.session = run["id"], run["session_id"]
        self.terminal = subprocess.Popen([self.bin / "python", "-IB", "probe.py", "terminal"], env=self.env,
                                         cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
        self.turn_id, self.before = self.wait_live(self.old, 0)

    def finish(self, service_pid, version):
        target, since = [service_pid, version], time.monotonic_ns()
        turn, _ = self.wait_live(target, since)
        require(turn == self.turn_id, "turn_replaced")
        self.source.done.set()
        (self.root / "stop").touch()
        require(self.terminal.wait(timeout=20) == 0, "terminal_failed")
        deadline = time.monotonic() + 30
        while self.turn() != (turn, "terminal", "completed", "succeeded"):
            require(time.monotonic() < deadline, "turn_not_completed")
            time.sleep(0.5)
        after = self.samples(target, since)
        return {"before": self.before, "after": after, "same_turn_completed": True}

    def close(self):
        try:
            if self.source is not None:
                self.source.close()
        finally:
            if self.terminal is not None and self.terminal.poll() is None:
                self.terminal.terminate()
                try:
                    self.terminal.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.terminal.kill()
                    self.terminal.wait(timeout=5)
