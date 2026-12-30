"""Row 18, leg 3, Windows: the signed App from 3.2.14 up, back by its own installer, and up again; and the way out pressed inside the App.
leg3win.py WORK OLD.exe NEW.exe OLDVERSION NEWVERSION. avibe.bot is out of reach all the time (its address is a closed port)."""
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

WORK, OLD, NEW, OLD_VERSION, NEW_VERSION = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
LOCAL, HOME = Path(os.environ["LOCALAPPDATA"]), Path(os.environ["USERPROFILE"]) / ".avibe"
ROOT, SHOTS = LOCAL / "bot.avibe.desktop" / "runtime", WORK / "shots"
NATIVE = Path(__file__).with_name("Native.cs")
bad, facts = [], []


def note(what):
    print("    " + what, flush=True)


def fact(what):
    facts.append(what)
    note(what)


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


def until(what, seconds, why):
    end, last = time.monotonic() + seconds, None
    while time.monotonic() < end:
        try:
            if got := what():
                return got
        except Exception as error:  # noqa: BLE001
            last = error
        time.sleep(0.5)
    raise SystemExit(f"not within {seconds} s: {why} ({last})")


def pwsh(script, seconds=120):
    done = subprocess.run(["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=seconds)
    return done.stdout.strip() if not done.returncode else f"FAILED {done.stderr[-400:]}"


class App:
    """The signed App, installed as a person installs it, and stopped as a person stops it."""
    exe = process = origin = python = None

    def install(self, installer, version):
        began = time.monotonic()
        done = subprocess.run([installer, "/S"], timeout=600)
        link = pwsh("$l = Get-ChildItem ([Environment]::GetFolderPath('Programs')) -Recurse -File -Filter 'Avibe.lnk' | Select-Object -First 1; (New-Object -ComObject WScript.Shell).CreateShortcut($l.FullName).TargetPath")
        self.exe = Path(link)
        said = pwsh(f"$v = ([Diagnostics.FileVersionInfo]::GetVersionInfo('{self.exe}')).ProductVersion; $s = (Get-AuthenticodeSignature -LiteralPath '{self.exe}').Status; \"$v $s\"")
        want = re.sub(r"rc(\d+)$", r"-rc.\1", version)
        must(done.returncode == 0 and said == f"{want} Valid", f"{version}: its installer ran in {time.monotonic() - began:.0f} s, exit {done.returncode}; installed: {said}")

    def bundled(self, *words, seconds=120, stdin=None):
        done = subprocess.run([str(self.python), "-I", "-B", *words], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=seconds, input=stdin, cwd=WORK)
        if done.returncode:
            raise SystemExit(f"bundled python: {done.returncode} {done.stdout[-600:]} {done.stderr[-1500:]}")
        return done.stdout

    def start(self, version):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        began = time.monotonic()
        self.process = subprocess.Popen([str(self.exe)], cwd=self.exe.parent, env={**os.environ, "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": f"--remote-debugging-port={self.port} --remote-debugging-address=127.0.0.1"})
        manifest = json.loads((self.exe.parent / "runtime" / "runtime-manifest.json").read_text())
        self.python = ROOT / manifest["runtime_version"] / manifest["archive_sha256"][:16] / manifest["python_entrypoint"]
        until(self.python.exists, 240, "its own Python is laid out")
        self.origin = until(lambda: json.loads(self.bundled("-m", "vibe", "desktop", "endpoint", "--json", seconds=60))["origin"], 120, "it says where it is")

        def ready():
            info = json.loads(urllib.request.urlopen(self.origin + "/api/version", timeout=5).read())
            return info["current"] == version and info["managed_by"] == "desktop" and json.loads(urllib.request.urlopen(self.origin + "/health", timeout=5).read())["status"] == "ok"
        until(ready, 300, f"{version} answers in the App")
        time.sleep(3)
        fact(f"{version} in the App: {time.monotonic() - began:.0f} s from its start to an answer")

    def quit(self):
        """File > Quit, and "Stop Runtime" where it asks."""
        said = pwsh(f"""Add-Type -Path '{NATIVE}'; $p = Get-Process -Id {self.process.pid}; $q = [LiveUpdateWindow]::Quit($p.MainWindowHandle, $p.Id)
$s = $false; $end = (Get-Date).AddSeconds(60); while (!$p.WaitForExit(250) -and (Get-Date) -lt $end) {{ if (!$s) {{ $s = [LiveUpdateWindow]::StopRuntime($p.Id) }} }}; "quit=$q stop=$s gone=$($p.HasExited)" """)
        down = False
        for _ in range(60):
            try:
                urllib.request.urlopen(self.origin + "/health", timeout=2)
            except OSError:
                down = True
                break
            time.sleep(0.5)
        must(said == "quit=True stop=True gone=True" and down, f"quit from its menu, its service stopped: {said}, silent: {down}")

    def ask(self, name, route):
        """What the tunnel hands to the service: the old sign-in, under the address of the instance."""
        host, port = self.origin.removeprefix("http://").split(":")
        link = http.client.HTTPConnection(host, int(port), timeout=60)
        link.request("GET", route, headers={"Host": "alex.avibe.bot", "Cookie": f"{jar['name']}={jar['jar'][name]}", "Accept": "application/json", "X-Forwarded-Proto": "https"})
        reply = link.getresponse()
        body = reply.read().decode(errors="replace").replace("<mark>", "").replace("</mark>", "")
        link.close()
        return "READS" if reply.status == 200 and "Secretword" in body else reply.status

    def look(self, name):
        return {what: self.ask(name, route) for what, route in (("main chat", "/api/sessions/ses_main/messages"), ("first page", "/api/sessions/ses_main/bootstrap"),
                                                               ("search", "/api/search/messages?q=Secretword"), ("list", "/api/inbox"), ("partners", "/api/bots"))}


HEAD = """
import json, sys
from config.v2_config import V2Config; from config import paths; from vibe import remote_access as r
from storage.db import get_cached_sqlite_engine as engine; from sqlalchemy import text; from storage import messages_service
"""
BIND = HEAD + """
c = V2Config.load(); v = c.remote_access.vibe_cloud; c.setup_completed = True; c.language = 'en'
v.enabled = True; v.instance_kind = 'personal'; v.public_url = 'https://alex.avibe.bot'; v.client_id = 'vr_client_123'; v.instance_id = 'inst_123'; v.instance_secret = 'instance-secret'; v.session_secret = 'session-secret'
v.backend_url = 'https://127.0.0.1:9'; v.authorization_endpoint = 'https://127.0.0.1:9/oauth/authorize'; v.redirect_uri = 'https://alex.avibe.bot/auth/callback'
c.save(); r._replace_authorization_revision(c, 1); r._transition_instance_binding(instance_id='inst_123', instance_kind='personal')
"""
SIGN_IN = HEAD + """
import urllib.parse
from storage import device_registry
c = V2Config.load(); out = {}
claims = {'vibe_instance_id': 'inst_123', 'vibe_instance_role': 'viewer', 'vibe_instance_access_source': 'email', 'vibe_instance_authorization_revision': 1}
for n in NAMES:
    out[n] = r.make_session_cookie(c, n + '@example.com', n, session_claims=claims, device_headers={'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 26_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.1 Mobile/15E148 Safari/604.1'})
if 'legacy' in out:  # From before there was a list of devices.
    payload = json.loads(urllib.parse.unquote(out['legacy'].rsplit('.', 1)[0])); payload.pop('device_registered')
    out['legacy'] = r._encode_session_cookie(c.remote_access.vibe_cloud.session_secret, payload)
    with engine().begin() as conn: conn.execute(device_registry.sessions.delete().where(device_registry.sessions.c.subject == 'legacy'))
print('JAR' + json.dumps({'name': r.SESSION_COOKIE_NAME, 'jar': out}))
"""
WORDS = HEAD + """
with engine().begin() as conn:  # The words from a topic, as the partner heard them: the copy that the real walk on Linux left there.
    messages_service.append(conn, scope_id=None, session_id='ses_main', platform='avibe', author='user', message_type='user', text='Secretword in a topic.')
    conn.execute(text("UPDATE messages SET id='topic:'||id WHERE content_text LIKE 'Secretword%' AND id NOT LIKE 'topic:%'"))
"""
CHAT = HEAD + """
with engine().begin() as conn:
    for n in range(20):
        messages_service.append(conn, scope_id=None, session_id='ses_main', platform='avibe', author='user' if n % 2 == 0 else 'agent', message_type='user' if n % 2 == 0 else 'result', text=f'Old words {n}.')
"""


def api(path, data=None):
    jar_ = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    head = {"Origin": app.origin, "Accept": "application/json", "Content-Type": "application/json"}
    if data is not None:
        head["X-Vibe-CSRF-Token"] = json.loads(jar_.open(urllib.request.Request(app.origin + "/api/csrf-token", headers=head), timeout=20).read())["csrf_token"]
    return json.loads(jar_.open(urllib.request.Request(app.origin + "/api/" + path, headers=head, data=None if data is None else json.dumps(data).encode()), timeout=60).read())


def chat():
    return [row["text"] for row in api("sessions/ses_main/messages?limit=100")["messages"] if row["type"] in ("user", "result")]


class Window:
    """The App's own page, over the debugging port of its WebView2: read by script, pressed by the mouse."""

    def __init__(self):
        from websocket import create_connection
        until(lambda: urllib.request.urlopen(f"http://127.0.0.1:{app.port}/json/version", timeout=3).read(), 45, "its page can be driven")
        pages = [each for each in json.loads(urllib.request.urlopen(f"http://127.0.0.1:{app.port}/json/list", timeout=5).read()) if each["type"] == "page"]
        note(f"the App's pages: {[each['url'][:60] for each in pages]}")
        page = next(each for each in pages if each["url"].startswith(app.origin))
        self.link, self.n = create_connection(page["webSocketDebuggerUrl"], timeout=60, suppress_origin=True), 0

    def do(self, method, **params):
        self.n += 1
        self.link.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            said = json.loads(self.link.recv())
            if said.get("id") == self.n:
                if "error" in said:
                    raise RuntimeError(f"{method}: {said['error']}")
                return said["result"]

    def read(self, script):
        return self.do("Runtime.evaluate", expression=script, returnByValue=True)["result"].get("value")

    def button(self, name):
        """Where the middle of this button stands, once it is on the screen."""
        return self.read(f"""(() => {{ const b = [...document.querySelectorAll('button')].filter((e) => e.innerText.trim() === {json.dumps(name)} && e.offsetWidth && !e.disabled).at(-1);
if (!b) return null; b.scrollIntoView({{ block: 'center' }}); const r = b.getBoundingClientRect(), x = r.x + r.width / 2, y = r.y + r.height / 2;
return b.contains(document.elementFromPoint(x, y)) ? [x, y] : null; }})()""")

    def press(self, name):
        until(lambda: self.button(name), 60, f"the button {name!r} stands there")
        time.sleep(1)
        x, y = self.button(name)
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.do("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="none" if kind == "mouseMoved" else "left", clickCount=0 if kind == "mouseMoved" else 1)

    def picture(self, name):
        import base64
        (SHOTS / f"{name}.png").write_bytes(base64.b64decode(self.do("Page.captureScreenshot", format="png")["data"]))


def press():
    """In the App's own window: Settings, Devices, "Sign out all remote devices"."""
    window = Window()
    window.read("(() => { try { Object.defineProperty(navigator, 'clipboard', { value: { writeText: async () => {}, readText: async () => '' } }); } catch {} location.assign('/settings/remote-access'); })()")
    until(lambda: "Other people’s devices" in (window.read("document.body.innerText") or ""), 90, "Devices with other people's devices")
    note("the page in the App: " + " ".join(window.read("document.querySelector('main')?.innerText ?? document.body.innerText").split())[-600:])
    window.picture("devices")
    window.press("Sign out all remote devices")
    until(lambda: window.button("Sign out all"), 30, "it asks")
    window.picture("asked")
    window.press("Sign out all")
    until(lambda: app.ask("near", "/api/inbox") == 401, 30, "they are signed out")
    time.sleep(2)
    window.picture("after")
    window.link.close()


