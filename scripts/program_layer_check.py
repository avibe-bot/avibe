#!/usr/bin/env python3
"""Lie a layer over its released app before anybody signs it: old, new, a page, an answer, old again, and withdrawn.

`.github/workflows/program-layer.yml` runs this on Linux, without a secret. It
lays the released wheel out as the desktop app does, with that release's own
loader, and offers it the layer from a local address, signed with keys made
here. The released program then installs the layer and changes to it, and the
layer's program changes back, by the same commands a person's press uses.

Then the layer is used once more and withdrawn, and has to leave without a
press. What reads the index, finds itself withdrawn and asks for the way back is
the layer's own code: one that broke it could start and answer well, and we
could never call it back.

A layer never changes the form of the database. `admit` compares the statements
that could; here the released program's database is looked at before and after.

The full run has tested the program itself; this tests that it lies over that app.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import http.server
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "desktop" / "program-layer")]

import _avibe_program_layer as loader  # noqa: E402
from scripts.ipc_row.agent import MODEL, Source  # noqa: E402

_KEYS = """
from cryptography.hazmat.primitives import serialization as s
from cryptography.hazmat.primitives.asymmetric import ec
for _ in range(2):
    k = ec.generate_private_key(ec.SECP256K1())
    print(hex(k.private_numbers().private_value), k.public_key().public_bytes(s.Encoding.X962, s.PublicFormat.CompressedPoint).hex())
"""
_SIGN = """
import sys
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils
key = ec.derive_private_key(int(sys.stdin.read(), 16), ec.SECP256K1())
print(key.sign(bytes.fromhex(sys.argv[1]), ec.ECDSA(utils.Prehashed(hashes.SHA256()))).hex())
"""


def run(*command: Any, **options: Any) -> str:
    done = subprocess.run([str(part) for part in command], capture_output=True, text=True, timeout=300, **options)
    if done.returncode:
        raise SystemExit(f"{command[0]} … {command[-1]} ended with {done.returncode}\n{done.stdout[-3000:]}\n{done.stderr[-3000:]}")
    return done.stdout


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class App:
    """The released app's Runtime in a throwaway home, and the address that offers it layers."""

    def __init__(self, work: Path, plan: dict[str, Any], base_wheel: Path, sealed_loader: Path) -> None:
        self.plan, self.home = plan, work / "home"
        version = base_wheel.name.split("-")[1]
        self.sealed_version = version
        self.withdraw: Callable[[], None] = lambda: None
        self.program = work / "Application Support" / "bot.avibe.desktop" / "program"
        data = work / "Application Support" / "bot.avibe.desktop"
        self.root = data / "runtime" / version / "check"
        self.root.mkdir(parents=True)
        run("uv", "python", "install", "--no-bin", "--install-dir", work / "python", "3.12")
        found = next(path for path in (work / "python").iterdir() if path.is_dir() and not path.is_symlink() and path.name.startswith("cpython-3.12"))
        shutil.move(found, self.root / "python")
        self.python = self.root / "python" / "bin" / "python3"
        run("uv", "pip", "install", "--quiet", "--python", self.python, "--break-system-packages", base_wheel)
        self.site = self.root / "python" / "lib" / "python3.12" / "site-packages"
        for name in ("_avibe_program_layer.py", "avibe_program_layer.pth"):
            shutil.copyfile(sealed_loader / name, self.site / name)

        self.port, web = free_port(), free_port()
        (self.root / "bin").mkdir()
        vibe = self.root / "bin" / "vibe"
        vibe.write_text(f'#!/bin/sh\nexec "{self.python}" -I -B -m vibe "$@"\n')
        vibe.chmod(0o755)
        runtime_id = hashlib.sha256(b"program-layer-check").hexdigest()
        (self.root / ".avibe-runtime.json").write_text(
            json.dumps({"archive_sha256": runtime_id, "python_entrypoint": "python/bin/python3", "node_entrypoint": None, "runtime_version": version})
        )

        self.served = work / "web" / "program"
        (self.served / "layers").mkdir(parents=True)
        handler = type("Quiet", (http.server.SimpleHTTPRequestHandler,), {"log_message": lambda *_: None})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", web), lambda *args: handler(*args, directory=str(work / "web")))
        threading.Thread(target=server.serve_forever, daemon=True).start()

        status = self.home / "xdg" / "bot.avibe.desktop"
        status.mkdir(parents=True)
        (status / "update-status.json").write_text(
            json.dumps({"schema_version": 1, "phase": "current", "has_update": False, "latest": None, "channel": "test", "current": version})
        )
        self.env = {
            "HOME": str(self.home), "XDG_DATA_HOME": str(self.home / "xdg"), "AVIBE_HOME": str(self.home / ".avibe"),
            "PATH": f"{self.root / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
            "AVIBE_DESKTOP_MANAGED_RUNTIME": "1", "AVIBE_DESKTOP_RUNTIME_ROOT": str(self.root), "AVIBE_DESKTOP_RUNTIME_ID": runtime_id,
            "AVIBE_DESKTOP_BACKENDS_ROOT": str(data / "backends"), "AVAULT_STORE": "file", "AVAULT_HOME": str(self.home / "avault"),
            "AVIBE_PROGRAM_LAYER_URL": f"http://127.0.0.1:{web}/program",
            "VIBE_INSTALL_SKIP_SHOW_RUNTIME": "1", "VIBE_INSTALL_SKIP_ASKILL": "1", "VIBE_ASKILL_AUTO_UPDATE": "0",
        }
        self.vibe("desktop", "endpoint", "--json")
        config = self.home / ".avibe" / "config" / "config.json"
        value = json.loads(config.read_text())
        value["ui"].update(setup_host="127.0.0.1", setup_port=self.port, open_browser=False)
        config.write_text(json.dumps(value))

    def offer(self, archive: Path) -> None:
        """What `sign` makes for this plan, signed here with keys nobody else accepts."""

        (root_secret, root_public), (secret, public) = (line.split() for line in run(self.python, "-I", "-B", "-c", _KEYS).splitlines())
        (self.site / "_avibe_program_layer_roots.json").write_text(
            json.dumps({"schema_version": 1, "roots": [{"key_id": "check-root", "public_key": root_public}]})
        )

        def seal(kind: str, key: str, name: str, payload: dict[str, Any]) -> bytes:
            raw = json.dumps({"schema_version": 1, "kind": kind, **payload}).encode()
            signature = run(self.python, "-I", "-B", "-c", _SIGN, loader.digest_to_sign(kind, raw).hex(), input=key).strip()
            return json.dumps({"schema_version": 1, "key_id": name, "payload": base64.b64encode(raw).decode(), "signature": signature}).encode()

        with zipfile.ZipFile(archive) as source:
            files = {entry.filename: hashlib.sha256(source.read(entry)).hexdigest() for entry in source.infolist()}
        about = {key: self.plan[key] for key in ("name", "version", "source_sha", "over", "touched")}
        body = archive.read_bytes()
        listing = seal("layer", secret, "check", {**about, "protocol": loader.PROTOCOL, "files": files})
        layer = {
            **about, "archive": {"size": len(body), "sha256": hashlib.sha256(body).hexdigest()},
            "list": {"sha256": hashlib.sha256(listing).hexdigest()},
        }
        (self.served / "layers" / f"{about['name']}.zip").write_bytes(body)
        (self.served / "layers" / f"{about['name']}.json").write_bytes(listing)
        (self.served / "keys.json").write_bytes(seal("keys", root_secret, "check-root", {"version": 1, "keys": [{"key_id": "check", "public_key": public}]}))

        def index(**says: Any) -> None:
            (self.served / "index.part").write_bytes(seal("index", secret, "check", says))
            os.replace(self.served / "index.part", self.served / "index.json")

        index(sequence=1, layer=layer, withdrawn=[])
        self.withdraw = lambda: index(sequence=2, layer=None, withdrawn=[about["name"]])

    def vibe(self, *arguments: str, **options: Any) -> str:
        return run(self.python, "-I", "-B", "-m", "vibe", *arguments, env=self.env, cwd=self.home, **options)

    def ask(self, method: str, path: str, data: Any = None) -> Any:
        """A request as the App's own window makes it."""

        headers = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        if method != "GET":
            token = self.ask("GET", "/api/csrf-token")["csrf_token"]
            headers |= {"Cookie": f"vibe_csrf_token={token}", "X-Vibe-CSRF-Token": token}
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            connection.request(method, path, json.dumps(data) if data is not None else None, headers)
            answer = connection.getresponse()
            body = answer.read()
        finally:
            connection.close()
        if not 200 <= answer.status < 300:
            raise SystemExit(f"{method} {path} answered {answer.status}: {body[:300]!r}")
        return json.loads(body) if "json" in (answer.headers.get("Content-Type") or "") else body

    def until(self, what: str, true: Callable[[], Any], seconds: float = 120.0) -> Any:
        end, seen = time.monotonic() + seconds, None
        while time.monotonic() < end:
            try:
                if seen := true():
                    print(f"{what}: yes", flush=True)
                    return seen
            except (OSError, ValueError, KeyError, http.client.HTTPException, SystemExit) as exc:
                seen = exc
            time.sleep(0.3)
        raise SystemExit(f"{what}: not in {seconds:.0f} s ({seen!r})")

    def runs(self, version: str) -> None:
        self.until(f"runs {version}", lambda: self.ask("GET", "/api/version")["current"] == version)

    def layers(self) -> dict[str, Any]:
        return self.ask("GET", "/api/version")["program_layer"]

    def offered(self) -> bool:
        return (self.layers()["ready"] or {}).get("name") == self.plan["name"]

    def use(self) -> None:
        self.until("the layer is offered", self.offered, 240)
        self.vibe("desktop", "program", "--use", self.plan["name"])
        self.runs(self.plan["version"])

    def shape(self, paths: Iterable[Path] = ()) -> dict[Path, set[tuple[str, ...]]]:
        """The tables, indexes and triggers of the home's databases, and the numbers by which a program knows their form."""

        shapes = {}
        for path in paths or sorted((self.home / ".avibe" / "state").rglob("*")):
            if path.is_symlink() or not path.is_file() or path.open("rb").read(16) != b"SQLite format 3\0" or "backups" in path.parts:
                continue
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as database:
                shapes[path] = set(database.execute("select type, name, coalesce(sql, '') from sqlite_master"))
                for table in [name for kind, name, _sql in shapes[path] if kind == "table"]:
                    columns = database.execute("select * from pragma_table_info(?)", (table,))
                    shapes[path] |= {("column", f"{table}.{name}", repr(rest)) for _place, name, *rest in columns}
                    unique = database.execute(
                        "select name, (select group_concat(coalesce(name, '')) from pragma_index_info(l.name)),"
                        " (select sql from sqlite_master where name = l.name) from pragma_index_list(?) l where \"unique\"", (table,)
                    )
                    shapes[path] |= {("unique index", f"{table}.{name}", repr(rest)) for name, *rest in unique}
                shapes[path] |= {("version", str(number), "") for number, in database.execute("pragma user_version")}
                for table, what in (("alembic_version", "version_num"), ("state_meta", "value_json")):
                    if any(name == table for kind, name, _sql in shapes[path] if kind == "table"):
                        where = " where key = 'compatibility_epoch'" if table == "state_meta" else ""
                        shapes[path] |= {(table, str(stamp), "") for stamp, in database.execute(f"select {what} from {table}{where}")}
        return shapes

    def proves_additive(self, layer: Path, work: Path) -> None:
        """Every migration the layer brings only adds: proven by the policy of the released app, since a layer could loosen its own."""

        with zipfile.ZipFile(layer) as source:
            new = sorted(
                name for name in source.namelist()
                if name.startswith("storage/alembic/versions/") and name.endswith(".py") and not (self.site / name).exists()
            )
            source.extractall(work, new)
        said = run(
            self.python, "-I", "-B", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); from storage.migration_policy import classify_migration\n"
            "for path in sys.argv[2:]: found = classify_migration(path); print(found.permitted, path.rsplit('/', 1)[-1], found.reason or '')",
            self.site, *(work / name for name in new),
        ).splitlines()
        print("\n".join(said), flush=True)
        if not new or len(said) != len(new) or any(line.split(" ", 1)[0] != "additive" for line in said):
            raise SystemExit("a migration of this layer is not proven to add only")

    def leaves_by_itself(self) -> None:
        """Withdrawn, with nobody pressing anything: it reads its index once a minute."""

        state = self.program / "state.json"
        self.until("going back is noted", lambda: self.plan["name"] in json.loads(state.read_bytes())["failed"] and not self.layers()["change"])
        # Whoever goes back from a layer is not offered it again; here it has to come a second time.
        state.write_text(json.dumps({**json.loads(state.read_bytes()), "failed": []}))
        self.use()
        self.until("the change is over", lambda: not self.layers()["change"])
        self.withdraw()
        self.until("a withdrawn layer leaves by itself", lambda: self.ask("GET", "/api/version")["current"] == self.sealed_version, 240)
        self.until("and says why", lambda: self.layers()["left"] == {"version": self.plan["version"], "why": "withdrawn"})
        last = json.loads((self.program / "history.jsonl").read_text().splitlines()[-1])
        if (last["from"], last["to"], last["why"]) != (self.plan["name"], "sealed", "withdrawn"):
            raise SystemExit(f"the history says {last}")

    def answers(self) -> None:
        """A source for the Model Hub that lives in this process, and the first Turn through it."""

        def helpers() -> bool:
            rows = self.ask("GET", "/api/dependencies?id=avault&id=model-hub-engine")["deps"]
            return {"avault", "model-hub-engine"} <= {row["id"] for row in rows if row.get("installed") and row.get("status") == "ready"}

        self.until("the Model Hub is installed", helpers, 240)
        self.until("the Model Hub answers", lambda: "sources" in self.ask("GET", "/api/models/sources"), 180)
        self.source = Source(self.root)
        self.source.done.set()  # No tool call: the first request is answered with the final text.
        self.source.configure(self.ask)
        self.vibe("agent", "create", "layer-check", "--backend", "vibey", "--model", MODEL)
        self.turn()

    def turn(self) -> None:
        """One Turn of Vibey through the Model Hub, by the program that runs."""

        self.until("the Model Hub answers", lambda: "sources" in self.ask("GET", "/api/models/sources"), 180)
        started = json.loads(self.vibe("agent", "run", "--agent", "layer-check", "--cwd", str(self.home), "--message-file", "-", input=self.source.marker))
        identity = started["run"]["id"]
        self.until("an Agent answered", lambda: json.loads(self.vibe("runs", "show", identity))["run"]["status"] == "succeeded")


def gone(before: set[tuple[str, ...]], after: set[tuple[str, ...]]) -> list[str]:
    """What an older program would miss in a database that was only meant to gain something.

    The text of a table changes when it gains a column, and its columns are
    compared one by one. An index that is no longer there costs time and no row,
    unless it is unique: an older program's ON CONFLICT fails without it.
    """

    tables = {name for kind, name, _sql in after if kind == "table"}
    return sorted(
        f"{kind} {name}" for kind, name, _sql in before - after
        if kind not in ("index", "alembic_version") and not (kind == "table" and name in tables)
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--layer", type=Path, required=True)
    parser.add_argument("--base-wheel", type=Path, required=True)
    parser.add_argument("--sealed-loader", type=Path, required=True, help="desktop/program-layer of the released app")
    parser.add_argument("--work", type=Path, required=True)
    args = parser.parse_args()
    plan = json.loads(args.plan.read_bytes())
    args.work.mkdir(parents=True, exist_ok=True)
    app = App(args.work.resolve(), plan, args.base_wheel.resolve(), args.sealed_loader)
    app.offer(args.layer)
    try:
        gains = "database" in plan["touched"]
        if gains:
            app.proves_additive(args.layer, args.work / "brought")
        app.vibe("start", "--no-open-browser")
        app.runs(app.sealed_version)
        app.until("the layer is offered", app.offered, 240)
        before = app.shape()
        app.use()
        after = app.shape(before)
        for path, shape in before.items():
            found = after.get(path, set())
            if gains:
                if lost := gone(shape, found):
                    raise SystemExit(f"{path.name} lost what an older program needs: {lost}")
            elif changed := shape ^ found:
                raise SystemExit(f"the layer changes the form of {path.name}: {sorted(name for _type, name, _sql in changed)}")
        print(f"{', '.join(path.name for path in before)} {'only gained' if gains else 'keep their form'}: {'yes' if before else 'none was found'}", flush=True)
        if not before:
            raise SystemExit("there is no database to look at")
        page = app.ask("GET", "/").decode()
        with zipfile.ZipFile(args.layer) as source:
            script = re.search(r'src="(/[^"]+\.js)"', source.read("vibe/ui/dist/index.html").decode())[1]
            if script not in page or app.ask("GET", script) != source.read(f"vibe/ui/dist{script}"):
                raise SystemExit("the page is not the layer's")
        print("the page is the layer's: yes", flush=True)
        app.answers()
        app.vibe("desktop", "program", "--back")
        app.runs(app.sealed_version)
        if gains:
            app.turn()  # The older program works with the newer database, and does not only open it.
        app.leaves_by_itself()
    except BaseException:
        for log in sorted((app.home / ".avibe" / "logs").glob("*")):
            if log.is_file():
                print(f"::group::{log.name}\n{log.read_text(errors='replace')[-6000:]}\n::endgroup::", flush=True)
        raise
    finally:
        subprocess.run([str(app.python), "-I", "-B", "-m", "vibe", "stop"], env=app.env, cwd=app.home, capture_output=True, timeout=120)
    return 0


if __name__ == "__main__":
    sys.exit(main())
