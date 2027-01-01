"""Row 17a, Mac: the signed App from 3.2.14 to the new one over a slow line, and somebody writes meanwhile. end_mac.py WORK NEW_TAG serves|waits

With the hands of the standing gate (scripts/run_macos_desktop_live_gate.py of master, in the folder `m`); hosted Mac only.
"""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "m"), str(HERE)]
from scripts import run_macos_desktop_live_gate as gate  # noqa: E402
import locked  # noqa: E402
import real_app  # noqa: E402
import scene  # noqa: E402

if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
    raise SystemExit("on a hosted Mac only")
WORK, NEW_TAG, MODE = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
TOKEN = os.environ.pop("GITHUB_TOKEN", None)
SHOTS = HERE.parent / "shots-mac"
SHOTS.mkdir(exist_ok=True)
bad, pids, bundles, downloads = [], set(), [], WORK / "downloads"
downloads.mkdir(parents=True)


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


if os.environ.get("NEW_DMG"):  # Signed, stapled, but not public yet: taken from its own run instead of the release page.
    real_digest, real_dmg = gate.base.signed_digest_for_tag, gate.intel_smoke.verified_dmg

    def digest_of(tag, *args, **more):
        return os.environ["NEW_SUM"] if tag == NEW_TAG else real_digest(tag, *args, **more)

    def dmg_of(tag, target, digest, root):
        if tag != NEW_TAG:
            return real_dmg(tag, target, digest, root)
        path = Path(shutil.copy(os.environ["NEW_DMG"], root))
        gate.intel_smoke.require(gate.base.sha256_file(path) == digest)
        return path

    gate.base.signed_digest_for_tag, gate.intel_smoke.verified_dmg = digest_of, dmg_of


def fetch(tag):
    return gate._extract_signed_app(gate.parse_release_tag(tag), downloads, WORK / "Applications", token=TOKEN, quarantine_mode="approved")


def start(tag, bundle):
    began = time.monotonic()
    process = gate._launch_and_hydrate(bundle, env, WORK, pids, f"_{tag}")
    bundles.append(bundle)
    seen = gate.evaluate_single_runtime(gate._ps_case(WORK), bundle["slot_prefix"], process.pid)
    pids.update((seen["app"], seen["service"], seen["ui"]))
    must(True, f"{tag}: signed, opened, its page stands {time.monotonic() - began:.0f} s after its start")
    return process


def look(name):
    """What stands on the screen; the words themselves come from the service's rows."""
    subprocess.run(["/usr/sbin/screencapture", "-x", str(SHOTS / f"{name}.png")], timeout=30)
    return "(picture)"


home, avibe_home, env = gate._prepare_env(WORK)
# The gate's own settings file is too small to be read whole: 3.2.14 then starts recovered and without a Model Hub.
(WORK / "cwd").mkdir()
(avibe_home / "config/config.json").write_text((HERE / "config-3214.json").read_text().replace("@WORK@", str(WORK / "cwd")))
env = {k: v for k, v in env.items() if k != "VIBE_MODEL_HUB_ENGINE_OFFLINE"}
# A person's Mac has a login Keychain, unlocked since he signed in. Without one no provider key can be kept.
keychain, word = home / "Library/Keychains/walk.keychain-db", os.urandom(9).hex()
keychain.parent.mkdir(parents=True, exist_ok=True)
(home / "Library/Preferences").mkdir(parents=True, exist_ok=True)
for words in (["create-keychain", "-p", word, keychain], ["set-keychain-settings", keychain], ["unlock-keychain", "-p", word, keychain],
              ["list-keychains", "-d", "user", "-s", keychain], ["default-keychain", "-d", "user", "-s", keychain], ["default-keychain", "-d", "user"]):
    done = subprocess.run(["/usr/bin/security", *map(str, words)], env=env, capture_output=True, text=True, timeout=30)
    must(done.returncode == 0, f"keychain: {words[0]} {done.stdout.strip()[-60:]} {done.stderr.strip()[-160:]}")
if MODE in ("list", "locked"):
    real_app.config(avibe_home / "config/config.json", WORK / "cwd")
else:
    env.update(HTTPS_PROXY=scene.line.open_line(), NO_PROXY="127.0.0.1,localhost")
OFF = float(os.environ.get("OFF", "300"))


def new_machine():
    (avibe_home / "config/config.json").unlink()  # Nobody has been here before.
    new = fetch(NEW_TAG)
    scene.line.OFF_UNTIL[0] = time.monotonic() + OFF
    process = start(NEW_TAG, new)
    scene.first_day(scene.Service("http://127.0.0.1:5123"), WORK, must, lambda name, chat: look(name), lambda: look("setup"))
    gate._quit_via_dialog(process.pid, "Quit and stop Runtime", "first", WORK, process)
    raise StopIteration


def row_h():
    """The engine of a signed App cannot start, and then it can again (locked.py)."""
    bundle, port = fetch(NEW_TAG), lambda: scene.Service("http://127.0.0.1:5123")

    def leave(process, name):
        how = gate._quit_via_dialog(process.pid, "Quit and stop Runtime", name, WORK, process)
        gate._wait_zero_case_processes(WORK, f"{name}_nothing_left")
        gate._wait_step(lambda: not gate.intel_smoke.occupied(), 20, f"{name}_port", WORK)
        print(f"    quit from its menu, nothing left running ({how})", flush=True)

    process = start(NEW_TAG, bundle)
    locked.provider(port())
    leave(process, "first")
    print("    Claude Code on its own way:", locked.own_way(home, avibe_home / "config/config.json", [WORK / "Applications", avibe_home]), flush=True)
    process = start(NEW_TAG, bundle)
    made = locked.chats(port(), WORK)
    leave(process, "second")
    locked.KILL.set()
    process = start(NEW_TAG, bundle)
    locked.locked(port(), made, must, lambda name, chat: look(name))
    leave(process, "third")
    raise StopIteration


try:
    if MODE == "new":
        new_machine()
    if MODE == "locked":
        row_h()
    process = start("v3.2.14", fetch("v3.2.14"))
    service = scene.Service("http://127.0.0.1:5123")
    chat = scene.prepare(service, WORK)
    if MODE == "list":
        real_app.take(service, chat, must)
        gate._quit_via_dialog(process.pid, "Quit and stop Runtime", "first", WORK, process)
        raise StopIteration
    how = gate._quit_via_dialog(process.pid, "Quit and stop Runtime", "first", WORK, process)
    gate._wait_zero_case_processes(WORK, "first_nothing_left")
    gate._wait_step(lambda: not gate.intel_smoke.occupied(), 20, "first_port", WORK)
    must(True, f"3.2.14 quit from its menu, nothing left running ({how})")
    shutil.rmtree(WORK / "Applications", ignore_errors=True)
    new = fetch(NEW_TAG)
    scene.line.RATE[0] = 625_000  # 5 Mbit/s from here on
    process = start(NEW_TAG, new)
    (scene.write_on if MODE == "serves" else scene.write_while_loading)(service, chat, must, look)
    gate._quit_via_dialog(process.pid, "Quit and stop Runtime", "second", WORK, process)
except StopIteration:
    pass
except (SystemExit, Exception) as error:  # noqa: BLE001
    must(False, f"the walk did not come to its end: {type(error).__name__} {str(error)[:900]} {str(getattr(error, 'detail', ''))[:900]}")
    for path in sorted((avibe_home / "logs").glob("*.log"))[-3:]:
        print(f"--- {path.name}", *path.read_text(errors="replace").splitlines()[-15:], sep="\n", flush=True)
finally:
    locked.KILL.clear()
    for path in sorted((avibe_home / "logs").glob("*.log")):  # For the writer of start and stop: why the phone features wait for a restart.
        for each in path.read_text(errors="replace").splitlines():
            if "device_storage_start" in each:
                print(f"DEVICE {path.name}: {each[:400]}", flush=True)
            elif any(w in each for w in ("odel_hub_runtime", "odel Hub engine", "model_hub_engine", "managed_runtime")) and "client.py" not in each:
                print(f"ENGINE {each[:330]}", flush=True)
    gate._cleanup_case(WORK, home, [each["manifest"] for each in bundles], env, pids)
    print(f"RESULT {'a new machine' if MODE == 'new' else 'the real list, the signed App 3.2.14' if MODE == 'list' else f'row h, the signed {NEW_TAG}' if MODE == 'locked' else 'row 17a'}, Mac: " + ("GREEN" if not bad else f"RED {bad}"), flush=True)
os._exit(1 if bad else 0)
