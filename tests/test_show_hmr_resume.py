"""The injected Show Page script keeps a loaded page across a lost line.

Vite's HMR client reloads the page whenever its socket closes and a ping then
succeeds. These tests run the script Avibe injects into every Show Page in Node
with a fake document and WebSocket, and stand in for Vite's client the way it
uses the socket: a close after open means "reload".
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from vibe import ui_server

NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is required")

HARNESS = r"""
const docListeners = {};
const document = {
  visibilityState: 'visible',
  addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
  removeEventListener(type, fn) { docListeners[type] = (docListeners[type] || []).filter((f) => f !== fn); },
};
function setVisibility(state) {
  document.visibilityState = state;
  for (const fn of [...(docListeners.visibilitychange || [])]) fn();
}
const sockets = [];
class FakeSocket extends EventTarget {
  constructor(url, protocols) {
    super();
    this.url = url; this.protocols = protocols; this.readyState = 0; this.sent = [];
    this.protocol = '';
    sockets.push(this);
  }
  send(data) { if (this.readyState !== 1) throw new Error('not open'); this.sent.push(data); }
  close() { this.readyState = 3; }
  open() { this.readyState = 1; this.dispatchEvent(new Event('open')); }
  drop(code = 1006) {
    this.readyState = 3;
    this.dispatchEvent(Object.assign(new Event('close'), { code, reason: '', wasClean: false }));
  }
  deliver(data) { this.dispatchEvent(new MessageEvent('message', { data })); }
}
globalThis.document = document;
const winListeners = {};
globalThis.window = { get parent() { return page.framed ? {} : globalThis.window; }, location: { href: 'https://x/show/ses123/' },
  addEventListener(type, fn) { (winListeners[type] ||= []).push(fn); },
  removeEventListener(type, fn) { winListeners[type] = (winListeners[type] || []).filter((f) => f !== fn); } };
Math.random = () => page.random;
// The net is back: what waits goes on without its time having passed.
const online = async () => { for (const fn of [...(winListeners.online || [])]) fn(); await settle(); await settle(); await settle(); await settle(); await settle(); };
const page = { reloads: 0, fetched: [], entryStamp: null, answer: null, token: 'renewed', random: 0 };
globalThis.location = { reload() { page.reloads += 1; } };
globalThis.fetch = async (url) => {
  page.fetched.push(url);
  if (page.answer) return page.answer();
  if (url.endsWith('@vite/client')) return { ok: true, text: async () => `const wsToken = "${page.token}";` };
  return { ok: true, text: async () => `<script>var next={"contentStamp":"${page.entryStamp}"};</script>` };
};
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
globalThis.WebSocket = FakeSocket;

SCRIPT

// Vite's client as it uses the socket (vite/dist/client: createWebSocketModuleRunnerTransport).
const vite = { reloads: 0, messages: [] };
const hmr = new WebSocket('wss://x/show/ses123/__vite_hmr?token=t', 'vite-hmr');
let isOpened = false;
hmr.addEventListener('open', () => { isOpened = true; });
hmr.addEventListener('close', () => { if (isOpened) vite.reloads += 1; });
hmr.addEventListener('message', ({ data }) => vite.messages.push(data));

const STEPS
const result = { reloads: vite.reloads, messages: vite.messages, sockets: sockets.length,
  urls: sockets.map((s) => s.url), hmrReadyState: hmr.readyState, hmrOpen: hmr.readyState === hmr.OPEN,
  sent: sockets.map((s) => s.sent), protocols: sockets.map((s) => s.protocols),
  pageReloads: page.reloads, fetched: page.fetched };
// A page that waits for an answer goes on waiting; the test does not.
process.stdout.write(JSON.stringify(result) + '\n', () => process.exit(0));
"""


def _injected_js() -> str:
    script = ui_server._show_runtime_config_script(
        "ses123",
        base_path="/show/ses123/",
        authenticated=True,
        include_write_token=False,
    )
    assert script.startswith("<script>") and script.endswith("</script>")
    return script[len("<script>") : -len("</script>")]


def _run(steps: str) -> dict:
    source = HARNESS.replace("SCRIPT", _injected_js()).replace("const STEPS", steps)
    completed = subprocess.run(
        [NODE, "--input-type=module", "-e", source],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_returning_from_the_background_does_not_reload_a_loaded_show_page():
    result = _run(
        """
sockets[0].open();
sockets[0].deliver('{"type":"connected"}');
setVisibility('hidden');
sockets[0].drop();
setVisibility('visible');
sockets[1]?.open();
hmr.send('{"type":"ping"}');
sockets[1]?.deliver('{"type":"update"}');
"""
    )
    assert result["reloads"] == 0
    assert result["sockets"] == 2
    assert result["protocols"] == ["vite-hmr", "vite-hmr"]
    # Live updates keep flowing on the new socket, and sends reach it.
    assert result["messages"] == ['{"type":"connected"}', '{"type":"update"}']
    assert result["hmrOpen"] is True
    assert result["sent"] == [[], ['{"type":"ping"}']]
    assert result["pageReloads"] == 0


def _resume_with_entry_stamp(entry_stamp: str) -> dict:
    return _run(
        f"""
globalThis.__AVIBE_SHOW__.contentStamp = '3-100';
page.entryStamp = '{entry_stamp}';
sockets[0].open();
setVisibility('hidden');
sockets[0].drop();
setVisibility('visible');
sockets[1]?.open();
await settle(); await settle(); await settle();
"""
    )


def test_a_quiet_reconnect_reloads_once_when_the_source_changed_while_away():
    result = _resume_with_entry_stamp("4-200")
    assert result["fetched"] == ["/show/ses123/"]
    assert result["pageReloads"] == 1
    assert result["reloads"] == 0


def test_a_quiet_reconnect_keeps_the_page_when_the_source_is_unchanged():
    result = _resume_with_entry_stamp("3-100")
    assert result["fetched"] == ["/show/ses123/"]
    assert result["pageReloads"] == 0
    assert result["reloads"] == 0


def test_an_update_applied_live_moves_the_baseline():
    # An Agent edit Vite already applied while visible is not a reason to
    # reload on the next return.
    result = _run(
        """
globalThis.__AVIBE_SHOW__.contentStamp = '3-100';
sockets[0].open();
page.entryStamp = '4-200';
sockets[0].deliver('{"type":"update","updates":[]}');
await new Promise((resolve) => setTimeout(resolve, 400));
await settle(); await settle();
setVisibility('hidden');
sockets[0].drop();
setVisibility('visible');
sockets[1]?.open();
await settle(); await settle(); await settle();
vite.messages.push('baseline:' + globalThis.__AVIBE_SHOW__.contentStamp);
"""
    )
    assert result["pageReloads"] == 0
    assert result["reloads"] == 0
    assert result["messages"][-1] == "baseline:4-200"
    assert result["fetched"] == ["/show/ses123/", "/show/ses123/"]


def test_a_baseline_refresh_cut_off_by_the_drop_does_not_hide_an_edit():
    result = _run(
        """
globalThis.__AVIBE_SHOW__.contentStamp = '3-100';
sockets[0].open();
page.entryStamp = '4-200';
sockets[0].deliver('{"type":"update","updates":[]}');
setVisibility('hidden');
sockets[0].drop();
page.entryStamp = '5-300';
await new Promise((resolve) => setTimeout(resolve, 400));
setVisibility('visible');
sockets[1]?.open();
await settle(); await settle(); await settle();
"""
    )
    assert result["pageReloads"] == 1
    assert result["reloads"] == 0


def test_content_stamp_follows_page_source_not_api_data(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_server.paths, "get_show_page_dir", lambda _sid: tmp_path)
    (tmp_path / "src" / "components").mkdir(parents=True)
    (tmp_path / "api").mkdir()
    (tmp_path / "index.html").write_text("<html></html>")
    app_file = tmp_path / "src" / "components" / "App.tsx"
    app_file.write_text("export default 1")
    first = ui_server._show_page_content_stamp("ses123")
    assert first

    (tmp_path / "api" / "cache.json").write_text("{}")
    assert ui_server._show_page_content_stamp("ses123") == first

    os.utime(app_file, ns=(1, 10**19))
    edited = ui_server._show_page_content_stamp("ses123")
    assert edited != first

    (tmp_path / "src" / "New.tsx").write_text("export default 2")
    assert ui_server._show_page_content_stamp("ses123") != edited

    payload = ui_server._show_runtime_config_payload(
        "ses123", base_path="/show/ses123/", authenticated=True, include_write_token=True, content_stamp=edited
    )
    assert payload["contentStamp"] == edited
    public = ui_server._show_runtime_config_payload(
        "ses123", base_path="/p/share/", authenticated=False, include_write_token=False, content_stamp=edited
    )
    assert "contentStamp" not in public


def test_a_drop_reported_while_still_hidden_reconnects_once_visible():
    result = _run(
        """
sockets[0].open();
setVisibility('hidden');
sockets[0].drop();
const whileHidden = sockets.length;
setVisibility('visible');
sockets[1]?.open();
vite.messages.push('sockets-while-hidden:' + whileHidden);
"""
    )
    assert result["reloads"] == 0
    assert result["messages"] == ["sockets-while-hidden:1"]
    assert result["sockets"] == 2


def test_without_a_stamp_a_drop_while_the_page_stays_visible_still_reaches_vite():
    result = _run(
        """
sockets[0].open();
sockets[0].drop();
"""
    )
    assert result["reloads"] == 1
    assert result["sockets"] == 1


def test_without_a_stamp_a_visible_drop_long_after_a_tab_switch_still_reaches_vite():
    result = _run(
        """
sockets[0].open();
setVisibility('hidden');
setVisibility('visible');
const realNow = Date.now;
Date.now = () => realNow() + 20000;
sockets[0].drop();
"""
    )
    assert result["reloads"] == 1
    assert result["sockets"] == 1


_IN_FRONT = """
globalThis.__AVIBE_SHOW__.contentStamp = '3-100';
page.entryStamp = '3-100';
sockets[0].open();
"""


def test_a_cut_line_in_front_of_the_reader_moves_nothing():
    result = _run(
        _IN_FRONT
        + """
sockets[0].drop();
sockets[1].open();
await settle(); await settle(); await settle();
sockets[1].deliver('{"type":"update"}');
hmr.send('{"type":"ping"}');
const realNow = Date.now;
Date.now = () => realNow() + 60000;
sockets[1].drop();
sockets[2].open();
await settle(); await settle(); await settle();
"""
    )
    assert (result["reloads"], result["pageReloads"]) == (0, 0)
    assert result["hmrOpen"] is True
    assert result["messages"] == ['{"type":"update"}']
    assert result["sent"][1] == ['{"type":"ping"}']


def test_an_edit_made_while_the_line_was_cut_is_there_after_it():
    result = _run(
        _IN_FRONT
        + """
sockets[0].drop();
page.entryStamp = '4-200';
sockets[1].open();
await settle(); await settle(); await settle();
"""
    )
    assert (result["reloads"], result["pageReloads"]) == (0, 1)


@pytest.mark.parametrize("live_update", [False, True])
@pytest.mark.parametrize("answer", ["({ ok: false, status: 502 })", "{ throw new TypeError('no net'); }"])
def test_an_edit_missed_in_the_cut_is_asked_for_until_there_is_an_answer(answer, live_update):
    result = _run(
        _IN_FRONT
        + f"""
sockets[0].drop();
page.entryStamp = '4-200';
page.answer = () => {answer};
sockets[1].open();
await settle(); await settle(); await settle();
await online();
if (page.reloads) throw new Error('no answer is no change');
page.answer = null;
if ({str(live_update).lower()}) {{
  // Another edit comes live before the question is answered.
  page.entryStamp = '5-300';
  sockets[1].deliver('{{"type":"update"}}');
  await new Promise((resolve) => setTimeout(resolve, 400));
}}
await online();
"""
    )
    assert (result["reloads"], result["pageReloads"], result["sockets"]) == (0, 1, 2)


def test_it_stops_asking_once_it_knows():
    result = _run(
        _IN_FRONT
        + """
sockets[0].drop();
page.answer = () => ({ ok: false, status: 502 });
sockets[1].open();
await settle(); await settle(); await settle();
page.answer = null;
await online();
const asked = page.fetched.length;
await online(); await online();
vite.messages.push(String(page.fetched.length - asked));
"""
    )
    assert result["messages"] == ["0"]
    assert (result["reloads"], result["pageReloads"], result["hmrOpen"]) == (0, 0, True)


def test_a_restarted_runtime_gets_its_own_token():
    result = _run(
        _IN_FRONT
        + """
sockets[0].drop();
sockets[1].drop();
await online();
sockets[2].open();
await settle(); await settle(); await settle();
"""
    )
    assert (result["reloads"], result["pageReloads"]) == (0, 0)
    assert result["urls"] == [
        "wss://x/show/ses123/__vite_hmr?token=t",
        "wss://x/show/ses123/__vite_hmr?token=t",
        "wss://x/show/ses123/__vite_hmr?token=renewed",
    ]
    assert result["hmrOpen"] is True


@pytest.mark.parametrize(
    ("answer", "reloads", "sockets"),
    [
        ("() => { throw new TypeError('no net'); }", 0, 2),
        ("() => ({ ok: false, status: 502 })", 0, 2),
        # Avibe's own page for a runtime that starts again, which is a 200.
        ("() => ({ ok: true, headers: new Headers({ 'X-Avibe-Show-Recovery': '1' }), text: async () => '<html>' })", 0, 2),
        # The session has ended: the reader has to stand at the sign-in.
        ("() => ({ ok: false, status: 401 })", 1, 2),
        ("() => ({ ok: false, status: 0, type: 'opaqueredirect' })", 1, 2),
        ("() => ({ ok: true, text: async () => '<title>Sign in</title>' })", 1, 2),
        ("() => ({ ok: false, status: 404 })", 1, 2),
    ],
)
def test_a_socket_that_does_not_open_asks_why(answer, reloads, sockets):
    result = _run(
        _IN_FRONT
        + f"""
sockets[0].drop();
page.answer = {answer};
sockets[1].drop();
await online();
"""
    )
    assert (result["reloads"], result["pageReloads"], result["sockets"]) == (0, reloads, sockets)


@pytest.mark.parametrize(("answer", "reloads"), [("status: 401", 0), ("status: 0, type: 'opaqueredirect'", 0), ("status: 410", 1)])
def test_inside_avibe_the_page_around_it_brings_the_sign_in(answer, reloads):
    result = _run(
        _IN_FRONT
        + f"""
page.framed = true;
sockets[0].drop();
page.answer = () => ({{ ok: false, {answer} }});
sockets[1].drop();
await online(); await online();
"""
    )
    assert (result["reloads"], result["pageReloads"], result["sockets"]) == (0, reloads, 2)


@pytest.mark.parametrize("framed", ["true", "false"])
def test_a_member_who_may_only_read_now_gets_the_page_as_a_reader(framed):
    result = _run(
        _IN_FRONT
        + f"""
page.framed = {framed};
sockets[0].drop();
page.answer = () => ({{ ok: true, status: 200, text: async () => '<script>globalThis.__AVIBE_SHOW__=Object.assign({{}},next)</script>' }});
sockets[1].drop(1008);
await online();
"""
    )
    assert (result["reloads"], result["pageReloads"], result["sockets"]) == (0, 1, 2)


def test_many_pages_do_not_come_back_in_one_step():
    result = _run(
        """
const waits = [];
const realTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms, ...rest) => { if (ms >= 900 && ms !== 10000) { waits.push(Math.round(ms)); return 0; } return realTimeout(fn, ms, ...rest); };
page.random = 0.5;
"""
        + _IN_FRONT
        + """
sockets[0].drop();
sockets[1].drop();
await online();
vite.messages.push(JSON.stringify(waits));
"""
    )
    assert json.loads(result["messages"][-1]) == [1150, 1000]


@pytest.mark.parametrize("code", [4401, 4403])
def test_a_session_that_ended_is_told_by_a_socket_closed_at_once(code):
    result = _run(
        _IN_FRONT
        + f"""
sockets[0].drop({code});
page.answer = () => ({{ ok: false, status: 0, type: 'opaqueredirect' }});
sockets[1].open();
sockets[1].drop({code});
await settle(); await settle();
await online();
"""
    )
    assert (result["reloads"], result["pageReloads"], result["sockets"]) == (0, 1, 2)


def test_it_asks_with_a_growing_pause_and_never_in_the_background():
    result = _run(
        """
const waits = [];
const realTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms, ...rest) => { if (ms >= 1000 && ms !== 10000) { waits.push(ms); return 0; } return realTimeout(fn, ms, ...rest); };
"""
        + _IN_FRONT
        + """
sockets[0].drop();
page.answer = () => { throw new TypeError('no net'); };
// Opens, and is closed at once: that is no line yet.
sockets[1].open();
sockets[1].drop();
const opened = sockets.length;
for (let n = 0; n < 6; n += 1) await online();
const asked = page.fetched.length;
setVisibility('hidden');
await online(); await online();
vite.messages.push(JSON.stringify({ waits, opened, whileHidden: page.fetched.length - asked }));
"""
    )
    told = json.loads(result["messages"][-1])
    assert told["waits"] == [1000, 2000, 4000, 8000, 15000, 15000, 15000]
    assert told["opened"] == 2
    assert told["whileHidden"] == 0
    assert (result["reloads"], result["pageReloads"]) == (0, 0)


def test_no_answer_is_asked_again_until_there_is_one():
    result = _run(
        _IN_FRONT
        + """
sockets[0].drop();
page.answer = () => { throw new TypeError('no net'); };
sockets[1].drop();
await online(); await online(); await online();
page.answer = null;
await online();
sockets[2]?.open();
await settle(); await settle(); await settle();
"""
    )
    assert (result["reloads"], result["pageReloads"], result["sockets"]) == (0, 0, 3)
    assert result["hmrOpen"] is True


def test_leaving_again_before_the_reconnect_opens_retries_on_return():
    result = _run(
        """
sockets[0].open();
setVisibility('hidden');
sockets[0].drop();
setVisibility('visible');
setVisibility('hidden');
sockets[1].drop();
setVisibility('visible');
sockets[2]?.open();
"""
    )
    assert result["reloads"] == 0
    assert result["sockets"] == 3
    assert result["hmrOpen"] is True


def test_without_a_stamp_a_reconnect_that_does_not_open_hands_the_drop_to_vite():
    result = _run(
        """
sockets[0].open();
setVisibility('hidden');
sockets[0].drop();
setVisibility('visible');
sockets[1].drop();
"""
    )
    assert result["reloads"] == 1
    assert result["sockets"] == 2


def test_other_sockets_are_native():
    result = _run(
        """
const ping = new WebSocket('wss://x/show/ses123/__vite_hmr', 'vite-ping');
const plain = new WebSocket('wss://x/app/socket');
vite.messages.push(String(ping instanceof FakeSocket), String(plain instanceof FakeSocket), String(plain.protocols));
"""
    )
    assert result["messages"] == ["true", "true", "undefined"]
