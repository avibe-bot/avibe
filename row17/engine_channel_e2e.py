"""The Model Hub engine updates by itself, end to end, on a disposable hosted Linux machine.

An installed stable Avibe from PyPI reads a signed list and moves its engine. The list is
signed with a key made here and served on loopback. Two things in the installed Avibe differ
from what a user has, and only these: the address of the list and, after the first part, the
trusted key. The engine archive comes from the real mirror. No account, no provider, no secret.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WORK = Path(sys.argv[1]).resolve()
SOURCE = Path(sys.argv[2]).resolve()  # checkout of the same tag: only its test signer is used
CANDIDATE = Path(sys.argv[3]).resolve()  # published manifest of the newer engine
OUT = WORK / "out"
OUT.mkdir(parents=True, exist_ok=True)
sys.path.append(str(SOURCE / "tests"))

import core.model_hub_engine_channel as channel  # noqa: E402
import vibe  # noqa: E402
import vibe.model_hub_runtime.engine_channel as client  # noqa: E402
from engine_channel_support import Signer, encode, envelope_bytes, payload_document, release_entry, tombstone  # noqa: E402

BASE = Path(client.__file__).with_name("cliproxyapi_manifest.json").read_bytes()
TARGET = CANDIDATE.read_bytes()
PIN, NEW = (json.loads(m)["asset_release_tag"] for m in (BASE, TARGET))
KEY = "hosted-run-only"
PORT = 5123
evidence: list[dict] = []
requests: list[str] = []
served: bytes | None = None


def say(step: str, **facts) -> None:
    evidence.append({"step": step, **facts})
    print(json.dumps(evidence[-1]), flush=True)
    (OUT / "evidence.json").write_text(json.dumps(evidence, indent=1))


class Index(BaseHTTPRequestHandler):
    def do_GET(self):
        body = served if self.path == "/index/model-hub-engine.json" else None
        requests.append(hashlib.sha256(body).hexdigest()[:12] if body else "404")
        self.send_response(200 if body else 404)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def log_message(self, *_):
        pass


def signed(signer, sequence, releases, revoked=()):
    payload = encode(payload_document(sequence, releases=[release_entry(m, "3.2.8") for m in releases], revoked=list(revoked)))
    return envelope_bytes(signer, payload, key_id=KEY)


class Avibe:
    """One installed Avibe with its own home."""

    def __init__(self, name: str, *, automatic: bool):
        self.home = WORK / name
        self.data = self.home / ".avibe"
        (self.home / "tmp").mkdir(parents=True)
        self.env = {
            "HOME": str(self.home), "AVIBE_HOME": str(self.data), "TMPDIR": str(self.home / "tmp"),
            "PATH": f"{Path(sys.executable).parent}:{self.home}/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8", "USER": os.environ.get("USER", "runner"), "NO_PROXY": "127.0.0.1,localhost",
            "VIBE_INSTALL_SKIP_ASKILL": "1", "VIBE_ASKILL_AUTO_UPDATE": "0", "VIBE_SHOW_RUNTIME_OFFLINE": "1",
            "VIBE_TMUX_OFFLINE": "1", "VIBE_CLOUDFLARED_OFFLINE": "1",
        }
        code = (
            "from config import paths; from core.services import settings\n"
            "paths.ensure_data_dirs(); c = settings.default_config()\n"
            f"c.ui.setup_host='127.0.0.1'; c.ui.setup_port={PORT}; c.ui.open_browser=False\n"
            "c.setup_completed=True; c.language='zh'; c.platforms.enabled=[]; c.platforms.primary='avibe'\n"
            f"c.update.auto_update=False; c.update.model_hub_engine_auto_update={automatic}\n"
            "c.save(paths.get_config_path())\n"
        )
        self.run(sys.executable, "-c", code)

    def run(self, *cmd, check=True, timeout=600):
        r = subprocess.run(cmd, env=self.env, cwd=self.home, capture_output=True, text=True, timeout=timeout)
        if check and r.returncode:
            raise RuntimeError(f"{cmd[:3]} exited {r.returncode}: {r.stdout[-1500:]} {r.stderr[-1500:]}")
        return r

    def api(self, path, body=None):
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        base = f"http://127.0.0.1:{PORT}"
        headers = {"Content-Type": "application/json", "Origin": base}
        if body is not None:
            token = json.load(opener.open(f"{base}/api/csrf-token", timeout=20))["csrf_token"]
            headers["X-Vibe-CSRF-Token"] = token
        req = urllib.request.Request(base + path, None if body is None else json.dumps(body).encode(), headers)
        try:
            return json.load(opener.open(req, timeout=60))
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{path} answered {e.code}: {e.read()[:400]!r}") from None

    def start(self):
        self.run("vibe", "start", "--no-open-browser", timeout=300)
        until(lambda: self.api("/api/dependencies?id=model-hub-engine"), "the page's API answers", 120)

    def stop(self):
        self.run("vibe", "stop", check=False, timeout=180)

    def row(self) -> dict:
        return next(r for r in self.api("/api/dependencies?id=model-hub-engine")["deps"] if r["id"] == "model-hub-engine")

    def log(self) -> str:
        return (self.data / "logs/vibe_remote.log").read_text(errors="replace")

    def run_engine(self) -> None:
        self.api("/api/models/runtime/start", {})

    def facts(self) -> dict:
        row = self.row()
        return {k: row.get(k) for k in ("active_release", "default_release", "available_release", "update_state", "update_reason", "auto_update", "last_result")}

    def engine(self) -> str | None:
        """SHA-256 of the engine program that really runs for this home."""
        for proc in Path("/proc").glob("[0-9]*"):
            try:
                exe = os.readlink(proc / "exe")
            except OSError:
                continue
            if exe.startswith(str(self.data)) and "cli-proxy-api" in exe:
                return hashlib.sha256(Path(exe).read_bytes()).hexdigest()
        return None

    def shot(self, name: str) -> None:
        subprocess.run([sys.executable, str(Path(__file__).with_name("shot.py")), f"http://127.0.0.1:{PORT}/settings/dependencies", str(OUT / name)], check=True, timeout=180)


def until(check, what: str, seconds: float):
    end, last = time.monotonic() + seconds, None
    while time.monotonic() < end:
        try:
            value = check()
            if value:
                return value
        except Exception as e:  # noqa: BLE001 - keep the last reason for the failure text
            last = repr(e)
        time.sleep(1.5)
    raise AssertionError(f"not within {seconds:.0f} s: {what}; last: {last}")


def binary(manifest: bytes) -> str:
    return next(a["binary_sha256"] for a in json.loads(manifest)["assets"] if a["platform"] == "linux-amd64")


def patch_url(url: str) -> None:
    path = Path(channel.__file__)
    text = path.read_text()
    old, new = (f'CHANNEL_INDEX_URL = "{u}"' for u in (channel.CHANNEL_INDEX_URL, url))
    assert text.count(old) == 1, "the address of the list was not found once"
    path.write_text(text.replace(old, new))


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Index)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    signer = Signer()
    promote = signed(signer, 1, [BASE, TARGET])
    withdraw = signed(signer, 2, [BASE], [tombstone(NEW, PIN)])
    forged = json.loads(signed(signer, 3, [BASE]))
    forged["signature"] = json.loads(promote)["signature"]
    roots = Path(client.SHIPPED_TRUST_ROOTS_PATH)
    shipped = json.loads(roots.read_bytes())
    say("installed", avibe=vibe.__version__, own_engine=PIN, newer_engine=NEW, shipped_key=shipped["roots"][0]["key_id"])
    assert PIN != NEW and binary(BASE) != binary(TARGET)
    patch_url(f"http://127.0.0.1:{server.server_port}/index/model-hub-engine.json")

    a = Avibe("first", automatic=True)
    if os.environ.get("REHEARSE"):  # everything up to the first start of the service
        code = "import core.model_hub_engine_channel as c, vibe.model_hub_runtime.engine_channel as e; print(e.CHANNEL_INDEX_URL)"
        return say("rehearsed", address=a.run(sys.executable, "-c", code).stdout.strip(), config=sorted(p.name for p in a.data.rglob("*.json"))[:5],
                   switch=json.loads(next(a.data.rglob("config.json")).read_text())["update"]["model_hub_engine_auto_update"])
    def first():
        global served
        say("prepared", output=a.run("vibe", "runtime", "prepare", check=False, timeout=900).stdout[-400:])
        try:
            # 1. The key a user's Avibe trusts today refuses a list that somebody else signed.
            served = promote
            a.start()
            until(lambda: requests, "the list is read at start, nobody clicked", 120)
            a.run_engine()
            until(lambda: a.engine() == binary(BASE), "its own engine runs", 180)
            time.sleep(5)
            assert not (list(a.data.rglob("channel/state.json"))), "a stranger's list was recorded"
            say("stranger's list refused by the shipped key", reads=len(requests), engine_is_own=a.engine() == binary(BASE), **a.facts())
            a.shot("1-before.png")
            a.stop()

            # 2. The same Avibe, now trusting this run's key: it moves by itself, nobody clicks.
            roots.write_text(json.dumps({"schema_version": 1, "sequence_floor": 1, "roots": [{"key_id": KEY, "public_key": signer.public_key}]}))
            t = time.monotonic()
            a.start()
            until(lambda: list(a.data.rglob("channel/state.json")), "the list is accepted at start, nobody clicked", 120)
            until(lambda: a.row().get("version") and NEW.split("-v")[1].rsplit("-", 1)[0] in str(a.row()["version"]), "the newer engine is installed", 420)
            a.run_engine()
            until(lambda: a.engine() == binary(TARGET), "the newer engine runs", 180)
            until(lambda: a.row().get("active_release") == NEW, "the page names it", 60)
            archive = next(x for x in json.loads(TARGET)["assets"] if x["platform"] == "linux-amd64")
            got = [p for p in a.data.rglob("*.tar.gz") if hashlib.sha256(p.read_bytes()).hexdigest() == archive["sha256"]]
            assert got, "the archive did not come from the mirror"
            say("taken by itself at the next start", seconds=round(time.monotonic() - t), running_program_matches_manifest=True, archive_bytes=archive["size_bytes"], **a.facts())
            a.shot("2-updated.png")

            # 3. It stays after a restart, and Avibe's own older engine is not put back.
            a.stop()
            a.start()
            a.run_engine()
            until(lambda: a.engine() == binary(TARGET), "the newer engine after a restart", 180)
            say("kept after a restart", **a.facts())

            # 4. The newer engine is withdrawn: back to the one Avibe shipped with.
            served = withdraw
            a.api("/api/dependencies/model-hub-engine/check", {})
            until(lambda: a.engine() == binary(BASE), "its own engine again", 420)
            until(lambda: a.row().get("active_release") == PIN, "the page names it", 60)
            say("withdrawn, own engine is back", **a.facts())
            a.shot("3-withdrawn.png")

            # 5. The old list again, then a forged one: neither moves anything.
            state = next(a.data.rglob("channel/state.json"))
            recorded = state.read_bytes()
            for name, body, reason in (("old list", promote, "replayed"), ("forged list", json.dumps(forged).encode(), "signature_invalid")):
                served, before, seen = body, len(requests), len(a.log())
                a.api("/api/dependencies/model-hub-engine/check", {})
                until(lambda: len(requests) > before, "the list was read", 60)
                line = until(lambda: next((x for x in a.log()[seen:].splitlines() if "index rejected" in x and reason in x), None), f"{name} refused", 90)
                time.sleep(5)
                assert state.read_bytes() == recorded and a.engine() == binary(BASE), a.facts()
                say(f"{name} refused", log=line[-160:], **a.facts())
            a.shot("4-refused.png")
        finally:
            a.stop()

    def second():
        global served
        # 6. Automatic updates off: it is offered, not taken, and the button on the page takes it.
        b = Avibe("second", automatic=False)
        b.run("vibe", "runtime", "prepare", check=False, timeout=900)
        try:
            served = promote
            b.start()
            b.run_engine()
            until(lambda: b.engine() == binary(BASE), "its own engine runs", 180)
            # The first start of an engine clears the offer until the next check; a person presses the button.
            b.api("/api/dependencies/model-hub-engine/check", {})
            found = until(lambda: (lambda r: r if r["available_release"] == NEW else None)(b.facts()), "the newer engine is offered", 120)
            time.sleep(20)
            assert b.engine() == binary(BASE), "taken although automatic updates are off"
            say("switch off: offered, not taken", **found)
            b.shot("5-offered.png")
            subprocess.run([sys.executable, str(Path(__file__).with_name("shot.py")), f"http://127.0.0.1:{PORT}/settings/dependencies", str(OUT / "6-clicked.png"), "click"], check=True, timeout=180)
            until(lambda: b.engine() == binary(TARGET), "the button updates", 420)
            until(lambda: b.row().get("active_release") == NEW, "the page names it", 60)
            say("the button on the page updates", **b.facts())
            b.shot("7-after-click.png")
        finally:
            b.stop()

    def third():
        global served
        # 7. The plainest case: the engine is running, a list appears, and at its regular check it moves. Nobody touches it.
        c = Avibe("third", automatic=True)
        c.run("vibe", "runtime", "prepare", check=False, timeout=900)
        try:
            served = None
            c.start()
            c.run_engine()
            until(lambda: c.engine() == binary(BASE), "its own engine runs", 180)
            time.sleep(20)
            served, t = promote, time.monotonic()
            until(lambda: c.engine() == binary(TARGET), "the running engine moves at its regular check", 22 * 60)
            until(lambda: c.row().get("active_release") == NEW, "the page names it", 60)
            say("a running engine moved by itself", minutes=round((time.monotonic() - t) / 60, 1), **c.facts())
            c.shot("8-by-itself.png")
        finally:
            c.stop()

    failed = []
    wanted = os.environ.get("PARTS", "first second third").split()
    if "first" not in wanted:  # the first part is what puts this run's key in place
        roots.write_text(json.dumps({"schema_version": 1, "sequence_floor": 1, "roots": [{"key_id": KEY, "public_key": signer.public_key}]}))
    for part in (p for p in (first, second, third) if p.__name__ in wanted):
        try:
            part()
        except Exception as e:  # noqa: BLE001 - the other parts still say something
            failed.append(part.__name__)
            tb = e.__traceback__
            while tb.tb_next and tb.tb_next.tb_frame.f_code.co_filename == __file__:
                tb = tb.tb_next
            say(f"FAILED in part {part.__name__}", error=f"{type(e).__name__}: {e}"[:1800], line=tb.tb_lineno)
    if failed:
        raise SystemExit(f"failed: {failed}")
    say("DONE", list_reads=len(requests))


if __name__ == "__main__":
    signal.alarm(65 * 60)
    try:
        main()
    except BaseException as e:
        say("FAILED", error=f"{type(e).__name__}: {e}"[:1800], line=e.__traceback__.tb_next.tb_lineno if e.__traceback__.tb_next else None)
        for name in ("first", "second", "third"):
            log = WORK / name / ".avibe/logs/vibe_remote.log"
            if log.exists():
                (OUT / f"{name}.log").write_text("\n".join(log.read_text(errors="replace").splitlines()[-400:]))
        raise
