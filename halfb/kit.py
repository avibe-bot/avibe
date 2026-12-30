"""The installed service in a fresh home, everything made up. `start(venv, work)` gives a Service whose only source of gpt-6.3-astra is the tape.

    from kit import start
    s = start(venv, work)                    the page: s.api("sessions/..."), s.chat("CASE-TEXT-ZH, go on.")
    s = start(venv, work, slack="concise")   Slack beside it, played by slackd.py on 127.0.0.1
"""
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request

import tape

BASE, PORT, MODEL = "http://127.0.0.1:5123", 18972, tape.MODEL
PROBE = Path("/tmp/probe6972")
SEED = """
import os
from config import paths
from core.services import settings
paths.ensure_data_dirs(); c = settings.default_config()
c.ui.setup_host = '127.0.0.1'; c.ui.setup_port = 5123; c.ui.open_browser = False; c.setup_completed = True; c.language = 'en'
c.update.check_interval_minutes = 0; c.update.auto_update = False; c.platforms.enabled = []; c.platforms.primary = 'avibe'
style = os.environ.get('HALFB_SLACK')
if style:
    c.platforms.enabled = ['slack']; c.platforms.primary = c.platform = 'slack'; c.agent_progress_style = style
    c.slack.team_id = 'T00006972'; c.slack.app_id = 'A00006972'; c.slack.bot_token = 'xoxb-inert-6972-fixture'; c.slack.app_token = 'xapp-inert-6972-fixture'
if os.environ.get('HALFB_BOUND'):  # bound to an address, everything made up, as in way-back/moved.py of check/moved-key: three keys in plain sight
    v = c.remote_access.vibe_cloud; v.enabled = True; v.instance_kind = 'personal'; v.public_url = 'https://alex.avibe.bot'; v.client_id = 'vr_client_123'; v.instance_id = 'inst_123'
    v.instance_secret = 'instance-secret'; v.session_secret = 'session-secret'; v.tunnel_token = 'made-up-tunnel-token'; v.backend_url = 'https://localhost:29515/backend'
    v.authorization_endpoint = 'https://localhost:29515/backend/oauth/authorize'; v.redirect_uri = 'https://alex.avibe.bot/auth/callback'
c.save(paths.get_config_path())
"""
# Whom Slack's direct messages belong to. Only once the service has made its Agents.
BIND = """
from config.v2_settings import RoutingSettings, SettingsStore
store = SettingsStore()
store.add_user('U00006972', 'Made up', is_admin=False, platform='slack')
assert store.update_user_fields('U00006972', platform='slack', dm_chat_id='D00006972', routing=RoutingSettings(agent_name='vibey', model='gpt-6.3-astra'))
store.close()
"""


class Service:
    def __init__(self, venv, work, slack=None):
        self.venv, self.work, self.slack = str(venv), Path(work).resolve(), slack
        self.home = self.work / "avibe"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(CookieJar()))

    def env(self):
        keep = {k: os.environ[k] for k in ("LANG", "TERM", "HALFB_SQL", "HALFB_BOUND") if k in os.environ}
        return {**keep, "PATH": f"{self.venv}/bin:/usr/local/bin:/usr/bin:/bin", "HOME": str(self.work / "home"), "AVIBE_HOME": str(self.home),
                "VIBE_SHOW_RUNTIME_OFFLINE": "1", "VIBE_ASKILL_AUTO_UPDATE": "0", "VIBE_INSTALL_SKIP_ASKILL": "1", **({"VIBE_CLOUDFLARED_OFFLINE": "1"} if "HALFB_BOUND" in keep else {}), **({"HALFB_SLACK": self.slack} if self.slack else {})}

    def vibe(self, *words):
        done = subprocess.run([f"{self.venv}/bin/vibe", *words], env=self.env(), cwd=self.work, capture_output=True, text=True, timeout=300)
        if done.returncode:
            raise SystemExit(f"vibe {' '.join(words)}: {done.returncode}\n{done.stdout[-1500:]}\n{done.stderr[-1500:]}\n{self.tail()}")
        return done.stdout

    def python(self, code, *words):
        """A line of code, or a file of mine with its words, run by the service's own Python in its home."""
        done = subprocess.run([f"{self.venv}/bin/python", *([code, *words] if words else ["-c", code])], env=self.env(), cwd=self.work, capture_output=True, text=True, timeout=900)
        if done.returncode:
            raise SystemExit("python: " + done.stdout[-1500:] + done.stderr[-2500:])
        return done.stdout

    def tail(self, lines=25):
        return "\n".join(line for path in sorted((self.home / "logs").glob("vibe_*.log")) for line in path.read_text(errors="replace").splitlines()[-lines:])

    def api(self, path, data=None, method=None):
        method = method or ("GET" if data is None else "POST")
        headers = {"Origin": BASE, "Accept": "application/json", "Content-Type": "application/json"}
        if method != "GET":
            headers["X-Vibe-CSRF-Token"] = self.api("csrf-token")["csrf_token"]
        request = urllib.request.Request(f"{BASE}/api/{path}", None if data is None else json.dumps(data).encode(), headers, method=method)
        try:
            with self.opener.open(request, timeout=60) as reply:
                return json.load(reply)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{method} {path}: {error.code} {error.read()[:400]!r}") from None

    def until(self, test, seconds, what):
        end, last = time.monotonic() + seconds, None
        while time.monotonic() < end:
            try:
                if value := test():
                    return value
            except (OSError, RuntimeError, ValueError, KeyError) as error:
                last = error
            time.sleep(0.1)
        raise SystemExit(f"not within {seconds} s: {what} ({last})\n{self.tail()}")

    def rows(self, sql, *args):
        with sqlite3.connect(f"file:{self.home}/state/vibe.sqlite?mode=ro", uri=True, timeout=10) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(sql, args)]

    def new_chat(self, title="Half B"):
        return self.api("sessions", {"project_id": None, "agent_name": "vibey", "model": MODEL, "title": title})["id"]

    def say(self, chat, words):
        return self.api(f"sessions/{chat}/messages", {"text": words, "metadata": {"client_message_id": secrets.token_hex(8)}})

    def page(self, chat):
        return self.api(f"sessions/{chat}/messages?limit=100&tail=1")["messages"]

    def idle(self, chat, seconds=90):
        def rests():
            s = self.api(f"sessions/{chat}/turn-state")
            return s["foreground"] == "idle" and not s["in_flight"] and not s["pending_input_count"]
        self.until(rests, seconds, f"{chat} is idle")
        time.sleep(1.2)
        self.until(rests, seconds, f"{chat} is idle")

    def again(self, hard=False):
        """The service is restarted while work runs: by its own command, or killed and started."""
        if hard:
            mine = {str(os.getpid()), str(os.getppid())}
            theirs = [each for each in subprocess.run(["pgrep", "-f", f"{self.venv}/"], capture_output=True, text=True).stdout.split() if each not in mine]
            subprocess.run(["kill", "-KILL", *theirs])
            time.sleep(1)
            self.vibe("start")
        else:
            self.vibe("restart")
        self.ready()

    def ready(self):
        """It answers, and its engine is there or will be prepared by the next Turn: where two installations crossed at the start, the
        product starts it on demand (once in 48 starts, 12-30 19:55; the next message was answered after 1.6 s). Said, not demanded."""
        self.until(lambda: self.api("version")["current"], 240, "the service answers again")
        end = time.monotonic() + 40
        while time.monotonic() < end:
            try:
                if self.api("models/runtime/status")["runtime"]["status"].get("health") == "ok":
                    return
            except (OSError, RuntimeError, ValueError, KeyError):
                pass
            time.sleep(1)
        print("NOTE: the engine is not up by itself, the next Turn has to start it", flush=True)

    def stop(self):
        subprocess.run([f"{self.venv}/bin/vibe", "stop"], env=self.env(), capture_output=True, timeout=120)


def start(venv, work, slack=None):
    s = Service(venv, work, slack)
    for folder in (s.work / "home", s.home, PROBE):
        folder.mkdir(parents=True, exist_ok=True)
    (PROBE / "count.sh").write_text('echo "$(date +%H:%M:%S)" >> /tmp/probe6972/tool-runs.txt\necho "hinges 14"\n')
    (PROBE / "tool-runs.txt").write_text("")
    s.log = s.work / "replay.jsonl"
    tape.serve(PORT, s.log)
    s.python(SEED)
    s.vibe("start")
    s.version = s.until(lambda: s.api("version")["current"], 120, "the service answers")
    s.until(lambda: "vibey" in {each["backend"] for each in s.api("agents")["agents"]}, 60, "the backend is there")

    def engine():
        try:
            s.api("models/runtime/install", {})
        except RuntimeError:
            pass
        return s.api("models/runtime/status")["runtime"]["status"].get("health") == "ok"
    end = time.monotonic() + 90
    while not (up := engine()) and time.monotonic() < end:
        time.sleep(1)
    if not up:  # two installations crossed at the first start (rc49, 12-30 15:41); the product says it prepares the engine on demand, so the first Turn has to show it
        print("NOTE: the engine is not up after 90 s:", str(s.api("models/runtime/status")["runtime"])[:900], flush=True)
    source = s.api("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name="Tape", base_url=f"http://127.0.0.1:{PORT}/v1", key="inert-6972-fixture"))["source"]
    have = s.api("models/agents/vibey/models")["agent"].get("catalog_models") or []
    if MODEL not in {each.get("id") for each in have}:
        s.api("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": MODEL, "origin": "manual"}]}, "PUT")
    s.api(f"models/agents/vibey/chain?model={MODEL}", {"hops": [{"source_id": source["id"], "model_id": MODEL}]}, "PUT")
    if slack:
        s.stop()
        s.python(BIND)
        s.vibe("start")
        s.until(lambda: s.api("version")["current"] and s.api("models/runtime/status")["runtime"]["status"].get("health") == "ok", 120, "the service answers again")
    print(f"== {s.version}, {'Slack ' + slack if slack else 'the page'}: ready", flush=True)
    return s
