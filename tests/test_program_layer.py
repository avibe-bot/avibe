"""What the running program accepts from the layer channel, installs and records.

The loader is the real one from `desktop/program-layer`, pointed at a test's own
`program` directory, and every document is signed by `cryptography`. The network
is a dictionary, so a missing entry is an unreachable channel.
"""

from __future__ import annotations

import builtins
import errno
import hashlib
import importlib.util
import io
import json
import os
import zipfile
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import program_layer
from core.program_layer import SEALED, LayerError, ProgramLayers
from core.program_layer_service import ProgramLayerService
from tests.test_program_layer_loader import Key

SEALED_VERSION = "3.3.0rc11"
METADATA = "Metadata-Version: 2.4\nName: avibe-os\nVersion: {version}\nRequires-Python: <3.16,>=3.10\nRequires-Dist: fastapi==0.140.0\nRequires-Dist: {extra}\n\nReadme\n"


@pytest.fixture
def channel(tmp_path, monkeypatch):
    """The published channel, and a computer that reads it with the sealed 3.3.0rc11."""
    source = Path(__file__).parents[1] / "desktop/program-layer/_avibe_program_layer.py"
    spec = importlib.util.spec_from_file_location("program_layer_loader_under_test", source)
    loader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loader)
    site, home = tmp_path / "site-packages", tmp_path / "program"
    site.mkdir()
    (site / f"avibe_os-{SEALED_VERSION}.dist-info").mkdir()
    (site / f"avibe_os-{SEALED_VERSION}.dist-info/METADATA").write_text(METADATA.format(version=SEALED_VERSION, extra="lxml==7.0.0"))
    root, key = Key("root-2026"), Key("layer-1")
    roots = site / "_avibe_program_layer_roots.json"
    roots.write_text(json.dumps({"schema_version": 1, "roots": [root.entry()]}))
    monkeypatch.setattr(loader, "ROOTS_PATH", str(roots))
    monkeypatch.setattr(loader, "program_home", str(home))
    monkeypatch.setattr(loader, "sealed_version", lambda: SEALED_VERSION)
    monkeypatch.setattr(program_layer, "takes_prereleases", lambda: True)
    net: dict[str, bytes] = {}

    def fetch(url, limit):
        name = url.removeprefix(f"{program_layer.BASE_URL}/")
        if name not in net:
            raise OSError("unreachable")
        return net[name]

    def download(url, target, *, timeout, size):
        target.write_bytes(fetch(url, None))

    def say_keys(*keys, version=1):
        net["keys.json"] = root.seal("keys", {"version": version, "keys": [item.entry() for item in keys]})

    def publish(number, *, sequence=None, extra="lxml==7.0.0", files=None, change=None, withdrawn=(), signer=key, **about):
        sha = hashlib.sha1(str(number).encode()).hexdigest()
        name = f"{number}-{sha[:12]}"
        content = files or {
            "vibe/__init__.py": b"WHO = 'layer'\n",
            f"avibe_os-{number}.dist-info/METADATA": METADATA.format(version=number, extra=extra).encode(),
        }
        listed = {path: hashlib.sha256(data).hexdigest() for path, data in content.items()}
        about = {"over": {SEALED_VERSION: 7250}, "touched": {}} | about
        version = f"{SEALED_VERSION}.post{number}"
        listing = signer.seal("layer", {"name": name, "version": version, "protocol": 1, "files": listed, **about})
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as archive:
            for path, data in (change or (lambda entries: entries))(list(content.items())):
                archive.writestr(path, data)
        layer = {
            "name": name, "version": version, "source_sha": sha,
            "archive": {"size": len(packed.getvalue()), "sha256": hashlib.sha256(packed.getvalue()).hexdigest()},
            "list": {"sha256": hashlib.sha256(listing).hexdigest()}, **about,
        }
        net[f"layers/{name}.json"], net[f"layers/{name}.zip"] = listing, packed.getvalue()
        net["index.json"] = signer.seal("index", {"sequence": sequence or number, "layer": layer, "withdrawn": list(withdrawn)})
        return name

    def running(name):
        monkeypatch.setattr(loader, "active", None if name == SEALED else name)

    say_keys(key)
    layers = ProgramLayers(loader, fetch=fetch, download=download)
    return SimpleNamespace(
        net=net, loader=loader, home=home, key=key, root=root, say_keys=say_keys, publish=publish, layers=layers,
        running=running, site=site,
        history=lambda: [json.loads(line) for line in (home / "history.jsonl").read_text().splitlines()],
    )


def refused(channel, reason):
    with pytest.raises(LayerError) as raised:
        channel.layers.refresh()
        channel.layers.install_offered()
    assert raised.value.reason == reason
    assert channel.layers.ready() is None
    assert not list((channel.home / "layers").glob("*")) if (channel.home / "layers").exists() else True
    assert not (channel.home / "incoming").exists()


def test_an_offered_layer_is_installed_beside_the_running_program_and_waits(channel):
    name = channel.publish(7301, touched={"sign-in": 7280, "vault": 7250})
    channel.layers.refresh()
    assert channel.layers.ready() is None  # Offered, and not here yet.
    assert channel.layers.install_offered() == name
    assert channel.layers.ready() == {"name": name, "version": "3.3.0rc11.post7301", "touches": ["sign-in"], "changes": 51}
    assert channel.layers.install_offered() is None
    # Nothing runs it until somebody changes the program.
    assert not (channel.home / "current.json").exists()
    status = channel.layers.status()
    assert (status["active"], status["sealed_version"], status["back"]) == (None, SEALED_VERSION, None)


def test_without_an_app_that_takes_layers_there_is_nothing(channel, monkeypatch):
    (channel.site / "_avibe_program_layer_roots.json").write_text('{"schema_version": 1, "roots": []}')
    assert channel.layers.available is False
    assert channel.layers.status() is None
    monkeypatch.setattr(program_layer, "sealed_loader", lambda: None)
    outside = ProgramLayers()
    assert (outside.available, outside.active, outside.status()) == (False, None, None)


def test_only_what_the_root_and_its_keys_signed_is_accepted(channel):
    channel.publish(7301, signer=Key("layer-1"))
    refused(channel, "signature_refused")
    stranger = Key("root-2026")
    channel.net["keys.json"] = stranger.seal("keys", {"version": 2, "keys": [channel.key.entry()]})
    channel.publish(7302)
    refused(channel, "signature_refused")


def test_the_channel_can_be_read_from_another_place_and_is_judged_the_same(channel, monkeypatch):
    asked = []
    monkeypatch.setenv(program_layer.BASE_URL_ENV, "http://127.0.0.1:9/program")
    layers = ProgramLayers(channel.loader, fetch=lambda url, limit: asked.append(url) or channel.net[url.rsplit("/", 1)[1]])
    channel.publish(7301, signer=Key("layer-1"))
    with pytest.raises(LayerError, match="signature_refused"):
        layers.refresh()
    assert asked == ["http://127.0.0.1:9/program/keys.json", "http://127.0.0.1:9/program/index.json"]


def test_an_older_or_different_document_never_replaces_a_newer_one(channel):
    channel.publish(7301, sequence=20)
    channel.layers.refresh()
    channel.publish(7302, sequence=19)
    with pytest.raises(LayerError, match="index_replayed"):
        channel.layers.refresh()
    channel.publish(7303, sequence=20)
    with pytest.raises(LayerError, match="index_equivocation"):
        channel.layers.refresh()
    assert channel.layers.index()[0].name.startswith("7301-")
    channel.say_keys(channel.key, version=3)
    channel.publish(7304, sequence=21)
    channel.layers.refresh()
    channel.say_keys(channel.key, Key("old"), version=2)
    with pytest.raises(LayerError, match="keys_replayed"):
        channel.layers.refresh()


@pytest.mark.parametrize("damaged", ["keys.json", "index.json"])
def test_a_damaged_document_is_mended_by_the_same_one_so_a_withdrawal_still_arrives(channel, damaged):
    name = channel.publish(7301, sequence=20)
    channel.layers.refresh()
    channel.layers.install_offered()
    channel.running(name)
    (channel.home / damaged).write_bytes(b'{"half')
    channel.layers.refresh()
    assert (channel.home / damaged).read_bytes() == channel.net[damaged]
    channel.publish(7302, sequence=21, withdrawn=[name])
    channel.layers.refresh()
    assert channel.layers.must_leave() == "withdrawn"


def test_a_number_signed_by_a_key_that_was_thrown_out_holds_nothing_back(channel):
    channel.publish(7301, sequence=2**60)  # By whoever got hold of the key.
    channel.layers.refresh()
    replacement = Key("layer-2")
    channel.say_keys(channel.key, replacement, version=2)
    channel.publish(7302, sequence=30, signer=replacement)
    with pytest.raises(LayerError, match="index_replayed"):
        channel.layers.refresh()  # The old key still counts.
    channel.say_keys(replacement, version=3)
    channel.layers.refresh()
    assert channel.layers.index()[0].name.startswith("7302-")
    channel.publish(7303, sequence=29, signer=replacement)
    with pytest.raises(LayerError, match="index_replayed"):
        channel.layers.refresh()


@pytest.mark.parametrize("missing", ["keys.json", "index.json"])
def test_when_the_list_cannot_be_read_nothing_new_comes_and_what_is_here_stays(channel, missing):
    name = channel.publish(7301)
    channel.layers.refresh()
    channel.layers.install_offered()
    channel.publish(7302)
    del channel.net[missing]
    with pytest.raises(OSError):
        channel.layers.refresh()
    assert channel.layers.ready()["name"] == name


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda entries: [(path, data + b"#") if path.endswith(".py") else (path, data) for path, data in entries], "archive_entry"),
        (lambda entries: [*entries, ("vibe/extra.py", b"")], "archive_entry"),
        (lambda entries: [*entries, ("../outside.py", b"")], "archive_entry"),
        (lambda entries: entries[1:], "archive_incomplete"),
    ],
)
def test_an_archive_that_is_not_the_signed_list_leaves_nothing_behind(channel, change, reason):
    channel.publish(7301, change=change)
    refused(channel, reason)
    assert not (channel.home / "outside.py").exists()


def test_bytes_that_are_not_what_the_index_names_are_refused(channel):
    name = channel.publish(7301)
    channel.net[f"layers/{name}.zip"] += b"\0"
    refused(channel, "archive_mismatch")
    channel.publish(7302)
    other = channel.publish(7303, sequence=7304)
    channel.net[f"layers/{other}.json"] = channel.net[f"layers/{name}.json"]
    refused(channel, "list_mismatch")


def test_a_signed_name_cannot_lead_outside_the_layer(channel):
    channel.publish(7301, files={"../../escaped.py": b"", "avibe_os-1.dist-info/METADATA": b""})
    refused(channel, "archive_entry")
    assert not (channel.home.parent / "escaped.py").exists()


def test_a_changed_dependency_waits_for_a_new_app(channel):
    channel.publish(7301, extra="lxml==7.0.1")
    refused(channel, "needs_new_app")


def test_a_layer_for_another_app_or_an_older_one_is_not_offered(channel):
    channel.publish(7301, over={"3.3.0rc12": 7290})
    channel.layers.refresh()
    assert channel.layers.install_offered() is None
    channel.running("7302-aaaaaaaaaaaa")
    channel.publish(7300, sequence=7400)
    channel.layers.refresh()
    assert channel.layers.install_offered() is None


def test_a_layer_says_what_it_touches_since_the_program_that_runs(channel):
    first = install(channel, 7301, touched={"vault": 7290})
    assert channel.layers.ready()["touches"] == ["vault"]
    channel.layers.commit(first, came_from=SEALED, why="update")
    channel.running(first)
    # The same old change to the Vault is in every later layer; it is not news any more.
    install(channel, 7305, touched={"vault": 7290, "sign-in": 7304})
    assert channel.layers.ready()["touches"] == ["sign-in"]


def test_a_withdrawal_is_heard_beside_an_offer_of_a_kind_this_program_does_not_know(channel):
    name = channel.publish(7301)
    channel.layers.refresh()
    channel.layers.install_offered()
    channel.running(name)
    channel.publish(7302, touched={"a later kind": 7302}, withdrawn=[name])
    channel.layers.refresh()
    assert channel.layers.index() == (None, (name,))
    assert channel.layers.must_leave() == "withdrawn" and channel.layers.ready() is None


def test_an_index_that_says_less_than_the_signed_list_is_refused(channel):
    channel.publish(7301, touched={"vault": 7290})
    document = json.loads(channel.net["index.json"])
    import base64

    payload = json.loads(base64.b64decode(document["payload"]))
    payload["layer"]["touched"] = {}
    channel.net["index.json"] = channel.key.seal("index", {key: payload[key] for key in ("sequence", "layer", "withdrawn")})
    refused(channel, "list_invalid")


def install(channel, number, **about):
    name = channel.publish(number, **about)
    channel.layers.refresh()
    assert channel.layers.install_offered() == name
    return name


def test_changing_and_going_back_is_recorded_and_the_layer_left_is_not_offered_again(channel):
    first = install(channel, 7301)
    channel.layers.commit(first, came_from=SEALED, why="update")
    channel.running(first)
    assert channel.layers.previous() == SEALED
    second = install(channel, 7302)
    channel.layers.commit(second, came_from=first, why="update")
    channel.running(second)
    assert channel.layers.previous() == first
    assert channel.layers.status()["back"]["name"] == first
    channel.layers.commit(first, came_from=second, why="back")
    channel.running(first)
    assert json.loads((channel.home / "current.json").read_text())["layer"] == first
    assert channel.layers.ready() is None and channel.layers.install_offered() is None
    # The one after it is offered as ever.
    assert install(channel, 7303)
    channel.layers.commit(SEALED, came_from=first, why="back")
    assert not (channel.home / "current.json").exists()
    assert [(line["from"], line["to"], line["why"]) for line in channel.history()] == [
        (SEALED, first, "update"), (first, second, "update"), (second, first, "back"),
        (first, SEALED, "back"),
    ]


def test_a_withdrawn_layer_or_a_key_thrown_out_has_to_be_left(channel):
    first = install(channel, 7301)
    second = install(channel, 7302)
    channel.layers.commit(second, came_from=first, why="update")
    channel.running(second)
    assert channel.layers.must_leave() is None
    channel.publish(7302, sequence=7303, withdrawn=[second])
    channel.layers.refresh()
    assert channel.layers.must_leave() == "withdrawn"
    assert channel.layers.previous() == first
    channel.publish(7302, sequence=7304, withdrawn=[first])
    channel.layers.refresh()
    assert channel.layers.must_leave() is None and channel.layers.previous() == SEALED
    channel.say_keys(Key("layer-2"), version=2)
    with pytest.raises(LayerError):
        channel.layers.refresh()  # The index is still by the old key.
    assert "does not accept" in channel.layers.must_leave()
    assert channel.layers.previous() == SEALED


@pytest.fixture
def once(monkeypatch):
    """The next opening of a file of this name fails, as with too many open files."""

    real, armed = io.open, set()

    def opening(path, *arguments, **options):
        if isinstance(path, (str, Path)) and Path(path).name in armed:
            armed.remove(Path(path).name)
            raise OSError(errno.EMFILE, "Too many open files", str(path))
        return real(path, *arguments, **options)

    monkeypatch.setattr(builtins, "open", opening)
    monkeypatch.setattr(io, "open", opening)
    return armed.add


@pytest.mark.parametrize("which", ["keys.json", "list", "_avibe_program_layer_roots.json", "index.json", "state.json"])
def test_one_failed_look_does_not_leave_a_good_layer(channel, copies, once, which):
    name = install(channel, 7301)
    channel.running(name)
    layers, changes = service(channel)
    layers.look()
    channel.layers.refresh = lambda: None  # Unreachable this minute, as on a train.
    once(f"{name}.json" if which == "list" else which)
    with suppress(OSError):
        layers.look()
    assert changes == []


def test_a_state_that_cannot_be_read_once_is_not_forgotten(channel, once):
    channel.publish(7301, sequence=50)
    channel.layers.refresh()
    once("state.json")
    with pytest.raises(OSError):
        channel.layers._update(left=None)
    assert channel.layers._state()["index_sequence"] == 50


def test_a_waiting_layer_that_was_damaged_is_installed_again(channel, monkeypatch):
    from vibe.program_layer_switch import ProgramSwitch

    name = install(channel, 7301)
    (channel.home / "layers" / name / "vibe/__init__.py").write_text("damaged")
    monkeypatch.setattr(ProgramSwitch, "_running", lambda self: SEALED)
    assert "not what was signed" in ProgramSwitch(name, why="update", layers=channel.layers).prepare(io.StringIO())
    assert channel.layers.ready() is None
    assert channel.layers.install_offered() == name
    channel.layers.installed(name).check_all()


@pytest.mark.parametrize("which", ["list", "__init__.py"])
def test_a_pointer_stays_when_its_layer_could_not_be_looked_at(channel, once, which):
    name = install(channel, 7301)
    channel.layers.commit(name, came_from=SEALED, why="update")
    once(f"{name}.json" if which == "list" else which)
    channel.layers.settle()
    assert (channel.home / "current.json").exists() and "failed" not in channel.history()[-1]["why"]


def test_a_stop_does_not_wait_for_a_download():
    """The interpreter joins an ordinary worker thread before it exits, and a layer on a slow line takes minutes."""

    import subprocess
    import sys

    code = """
import asyncio, time
from types import SimpleNamespace
from core.program_layer_service import ProgramLayerService
layers = SimpleNamespace(loader=True, available=True, active=None, settle=lambda: None, started=lambda: None)
async def main():
    service = ProgramLayerService(layers, wanted=lambda: True)
    service.look = lambda: (print("downloading", flush=True), time.sleep(60))
    service.start()
    await asyncio.sleep(0.5)
    await service.stop()
asyncio.run(main())
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30, cwd=Path(__file__).parents[1])
    assert (done.returncode, done.stdout.strip()) == (0, "downloading"), done.stderr


def test_a_pointer_the_loader_gave_up_on_is_dropped_and_an_outdated_one_is_not_a_failure(channel, monkeypatch):
    name = install(channel, 7301)
    channel.layers.commit(name, came_from=SEALED, why="update")
    channel.layers.settle()  # A change is under way: another program is ready, and this one still may run.
    assert (channel.home / "current.json").exists()
    (channel.home / "starts.json").write_text(json.dumps({"layer": name, "count": channel.loader.MAX_FAILED_STARTS + 1}))
    channel.layers.settle()
    assert not (channel.home / "current.json").exists()
    assert channel.layers.ready() is None
    assert channel.history()[-1]["why"].startswith("not started:")

    later = install(channel, 7302)
    channel.layers.commit(later, came_from=SEALED, why="update")
    monkeypatch.setattr(channel.loader, "sealed_version", lambda: "3.3.0rc12")
    channel.layers.settle()
    assert channel.history()[-1] | {"at": ""} == {"at": "", "from": later, "to": SEALED, "why": "a new app"}


def test_an_altered_layer_loses_the_pointer_so_every_command_runs_what_the_service_runs(channel):
    name = install(channel, 7301)
    channel.layers.commit(name, came_from=SEALED, why="update")
    page = next(path for path in (channel.home / "layers" / name).rglob("*") if path.is_file() and path.suffix != ".py")
    page.write_bytes(page.read_bytes() + b"altered")
    channel.layers.settle()
    assert not (channel.home / "current.json").exists()
    assert channel.history()[-1]["why"].endswith("is not what was signed")


def test_going_back_never_leads_to_a_layer_that_was_left(channel):
    first, second = install(channel, 7301), install(channel, 7302)
    channel.layers.commit(first, came_from=SEALED, why="update")
    channel.layers.commit(second, came_from=first, why="update")
    channel.running(second)
    assert channel.layers.previous() == first
    channel.layers.commit(first, came_from=second, why="back")
    channel.running(first)
    assert channel.layers.previous() == SEALED


def test_going_back_never_stops_at_a_damaged_layer(channel):
    first, second = install(channel, 7301), install(channel, 7302)
    channel.layers.commit(first, came_from=SEALED, why="update")
    channel.layers.commit(second, came_from=first, why="update")
    channel.running(second)
    assert channel.layers.way_back() == first
    (channel.home / "layers" / first / "vibe/__init__.py").write_text("WHO = 'altered'")
    assert channel.layers.way_back() == SEALED


def test_the_panel_is_told_where_back_leads_and_what_this_computer_left_by_itself(channel, monkeypatch):
    first, second = install(channel, 7301), install(channel, 7302)
    channel.layers.commit(first, came_from=SEALED, why="update")
    channel.running(first)
    assert channel.layers.status()["back"] == {"name": SEALED, "version": SEALED_VERSION}
    channel.layers.reject(second, why="did not start")
    assert channel.layers.status()["left"] == {"version": "3.3.0rc11.post7302", "why": "failed"}

    third = install(channel, 7303)
    channel.layers.commit(third, came_from=first, why="update")
    channel.running(third)
    status = channel.layers.status()
    assert (status["back"], status["left"]) == ({"name": first, "version": "3.3.0rc11.post7301"}, None)
    channel.layers.commit(first, came_from=third, why="withdrawn")
    channel.running(first)
    assert channel.layers.status()["left"] == {"version": "3.3.0rc11.post7303", "why": "withdrawn"}
    monkeypatch.setattr(channel.loader, "sealed_version", lambda: "3.3.0rc12")
    assert channel.layers.status()["left"] is None  # Said about the app before.


@pytest.mark.parametrize("goes_to", ["layer", SEALED])
@pytest.mark.parametrize("breaks", ["state.json", "current.json", "current.json, once it is there"])
def test_a_change_that_cannot_be_written_leaves_the_pointer_where_it_was(channel, monkeypatch, goes_to, breaks):
    first, second = install(channel, 7301), install(channel, 7302)
    channel.layers.commit(first, came_from=SEALED, why="update")
    before = (channel.home / "current.json").read_text()
    write, unlink, broken = program_layer.write_atomic, Path.unlink, []

    def failing(path, *arguments, **options):
        name = Path(path).name
        if breaks.startswith(name) and not broken:
            broken.append(name)
            if "once it is there" in breaks:
                (unlink if options.pop("removing", False) else write)(path, *arguments, **options)
            raise OSError(28, "No space left on device")
        return (unlink if options.pop("removing", False) else write)(path, *arguments, **options)

    monkeypatch.setattr(program_layer, "write_atomic", failing)
    monkeypatch.setattr(Path, "unlink", lambda path, **options: failing(path, removing=True, **options) if path.name == "current.json" else unlink(path, **options))
    with pytest.raises(OSError):
        channel.layers.commit(second if goes_to == "layer" else SEALED, came_from=first, why="update")
    assert json.loads((channel.home / "current.json").read_text()) == json.loads(before)
    assert broken
    channel.running(first)
    assert channel.layers.previous() == SEALED and first not in channel.layers._state()["failed"]


def test_a_start_that_was_told_what_to_run_settles_nothing(channel, monkeypatch):
    name = install(channel, 7301)
    channel.layers.commit(name, came_from=SEALED, why="update")
    monkeypatch.setattr(channel.loader, "tried", SEALED)
    monkeypatch.setattr(channel.loader, "refused", "anything")
    channel.layers.settle()
    assert (channel.home / "current.json").exists()


def test_old_layers_are_removed_but_never_one_that_can_run_or_is_running(channel, monkeypatch):
    names = []
    for number in range(7301, 7306):
        names.append(install(channel, number))
        channel.layers.commit(names[-1], came_from=names[-2] if len(names) > 1 else SEALED, why="update")
        channel.running(names[-1])
    kept = lambda: sorted(path.name for path in (channel.home / "layers").iterdir() if path.is_dir())  # noqa: E731
    channel.layers.prune()
    assert kept() == names[-3:]
    # A process of the oldest one still runs, or nobody can tell.
    monkeypatch.setattr(program_layer, "_commands_running", lambda: [f"python {channel.home}/layers/{names[-3]}/vibe/x.py"])
    names.append(install(channel, 7306))
    assert kept() == names[-4:]
    monkeypatch.setattr(program_layer, "_commands_running", lambda: None)
    names.append(install(channel, 7307))
    assert kept() == names[-5:]
    monkeypatch.setattr(program_layer, "_commands_running", lambda: [])
    channel.layers.prune()
    assert kept() == [names[-4], names[-3], names[-1]]  # The one before, the running one, the newest.


class Changes(list):
    ok = None  # Scheduled, as `schedule_restart` says it.

    def __call__(self, program, why):
        self.append((program, why))
        return {"ok": self.ok}


def service(channel, *, wanted=True, under_way=lambda: False):
    changes = Changes()
    return ProgramLayerService(channel.layers, wanted=lambda: wanted, change=changes, under_way=under_way), changes


@pytest.fixture
def copies(monkeypatch):
    from storage import daily_backup

    made = []
    monkeypatch.setattr(daily_backup, "has_copy_of", lambda day: bool(made))
    monkeypatch.setattr(daily_backup, "make_copy", lambda **kwargs: made.append(kwargs))
    monkeypatch.setattr(daily_backup, "keep_room", lambda: None)
    return made


def test_on_windows_no_layer_is_fetched_or_offered(channel, monkeypatch):
    install(channel, 7301)
    assert channel.layers.status()["ready"]
    monkeypatch.setattr(program_layer, "sys", SimpleNamespace(platform="win32"))
    assert (channel.layers.available, channel.layers.status()) == (False, None)


def test_a_disk_that_cannot_clone_is_asked_now_and_then_and_named_once(channel, copies, monkeypatch, caplog):
    from core import program_layer_service
    from storage import daily_backup

    asked, clock, reason = [], [1000.0], ["this file system cannot clone"]

    def refuse(**_):
        asked.append(clock[0])
        raise daily_backup.DailyBackupError(reason[0])

    monkeypatch.setattr(daily_backup, "make_copy", refuse)
    monkeypatch.setattr(program_layer_service.time, "monotonic", lambda: clock[0])
    said = lambda: [record.message for record in caplog.records if "No copy of the database" in record.message]  # noqa: E731
    layers, _ = service(channel)
    with caplog.at_level("WARNING"):
        for _minute in range(60):
            layers.look()
            clock[0] += 60.0
        assert len(asked) == 4 and len(said()) == 1
        reason[0] = "less than 10 GB of the disk are free"
        clock[0] += 900.0
        layers.look()
    assert len(said()) == 2


def test_a_round_installs_what_is_offered_and_changes_nothing(channel, copies):
    channel.publish(7301)
    layers, changes = service(channel)
    layers.look()
    layers.look()
    assert channel.layers.ready() and changes == [] and len(copies) == 1


def test_a_change_of_keys_does_not_make_the_next_layer_wait(channel, copies):
    channel.publish(7301)
    layers, _ = service(channel)
    layers.look()
    replacement = Key("layer-2")
    channel.say_keys(replacement, version=2)
    layers.look()  # The index here is still by the key that was thrown out.
    name = channel.publish(7302, sequence=1, signer=replacement)
    layers.look()
    assert channel.layers.ready()["name"] == name


def test_leaving_is_asked_for_again_after_a_refusal_but_not_while_it_is_under_way(channel, copies, monkeypatch):
    from core import program_layer_service

    clock = [1000.0]
    monkeypatch.setattr(program_layer_service.time, "monotonic", lambda: clock[0])
    name = install(channel, 7301)
    channel.running(name)
    channel.publish(7302, withdrawn=[name])
    layers, changes = service(channel)
    changes.ok = False
    layers.look()
    layers.look()
    assert changes == [(SEALED, "withdrawn")]
    clock[0] += 121
    changes.ok = None
    layers.look()
    clock[0] += 121
    layers.look()
    assert len(changes) == 2
    clock[0] += 600
    layers.look()
    assert len(changes) == 3


def test_a_layer_that_could_not_be_left_at_all_stays_for_a_while(channel):
    name = install(channel, 7301)
    channel.layers.commit(name, came_from=SEALED, why="update")
    channel.running(name)
    channel.publish(7302, withdrawn=[name])
    channel.layers.refresh()
    channel.layers.stay(60)
    assert channel.layers.must_leave() is None
    channel.layers.stay(-1)
    assert channel.layers.must_leave() == "withdrawn"


def test_a_layer_whose_key_was_thrown_out_is_still_named(channel):
    name = install(channel, 7301)
    channel.layers.commit(name, came_from=SEALED, why="update")
    channel.say_keys(Key("layer-2"), version=2)
    with pytest.raises(LayerError):
        channel.layers.refresh()
    channel.layers.commit(SEALED, came_from=name, why="withdrawn")
    assert channel.layers.status()["left"] == {"version": "3.3.0rc11.post7301", "why": "withdrawn"}


def test_a_layer_that_waits_is_not_offered_once_prereleases_are_switched_off(channel, monkeypatch):
    running = install(channel, 7301)
    channel.layers.commit(running, came_from=SEALED, why="update")
    channel.running(running)
    install(channel, 7302)
    assert channel.layers.status()["ready"]
    monkeypatch.setattr(program_layer, "takes_prereleases", lambda: False)
    status = channel.layers.status()
    assert (status["ready"], status["active"], status["back"]["name"]) == (None, running, SEALED)


def test_somebody_who_takes_no_prereleases_gets_no_layer(channel, copies):
    channel.publish(7301)
    layers, changes = service(channel, wanted=False)
    layers.look()
    assert not (channel.home / "index.json").exists() and changes == [] and copies == []


def test_a_withdrawn_layer_is_left_by_itself_and_once(channel, copies):
    first = install(channel, 7301)
    second = install(channel, 7302)
    channel.layers.commit(second, came_from=first, why="update")
    channel.running(second)
    channel.publish(7303, withdrawn=[second])
    layers, changes = service(channel, wanted=False)
    layers.look()
    layers.look()
    assert changes == [(first, "withdrawn")]


@pytest.mark.parametrize("on_trial", ["a layer", SEALED])
def test_a_program_on_trial_whose_restart_job_is_gone_gives_way_to_the_accepted_one(channel, copies, monkeypatch, on_trial):
    name = install(channel, 7301)
    if on_trial == SEALED:
        channel.layers.commit(name, came_from=SEALED, why="update")
    trial = SEALED if on_trial == SEALED else name
    channel.running(trial)
    monkeypatch.setattr(channel.loader, "tried", trial)
    job = [True]
    layers, changes = service(channel, wanted=False, under_way=lambda: job[0])
    layers.look()
    layers.look()
    assert changes == []  # Its job still looks at it.
    job[0] = False
    layers.look()
    assert changes == []  # A job that goes back says for a moment that it is over.
    layers.look()
    layers.look()
    assert changes == [(None, "program-layer-cut-off")]


def test_a_program_that_was_accepted_or_whose_pointer_cannot_be_read_stays(channel, copies, monkeypatch):
    name = install(channel, 7301)
    channel.layers.commit(name, came_from=SEALED, why="update")
    channel.running(name)
    monkeypatch.setattr(channel.loader, "tried", name)
    layers, changes = service(channel)
    layers.look()
    layers.look()
    (channel.home / "current.json").write_bytes(b'{"half')
    layers.look()
    layers.look()
    assert changes == []


def test_an_unreachable_channel_keeps_what_runs(channel, copies):
    name = install(channel, 7301)
    channel.layers.commit(name, came_from=SEALED, why="update")
    channel.running(name)
    channel.net.clear()
    layers, changes = service(channel)
    layers.look()
    assert changes == []


@pytest.mark.asyncio
async def test_a_ready_service_clears_the_count_of_failed_starts(channel, copies):
    channel.home.mkdir()
    (channel.home / "starts.json").write_text('{"layer": "x", "count": 2}')
    layers, _ = service(channel, wanted=False)
    layers.start()
    import asyncio

    for _ in range(100):
        if not (channel.home / "starts.json").exists():
            break
        await asyncio.sleep(0.01)
    await layers.stop()
    assert not (channel.home / "starts.json").exists()


def test_the_layer_directory_is_never_half_an_install(channel, monkeypatch):
    """A computer that goes down between the files and their list has no layer, and installs it again."""
    channel.publish(7301)
    channel.layers.refresh()
    replace = os.replace

    def goes_down(source, target):
        if str(target).endswith(".json") and "layers" in str(target):
            raise KeyboardInterrupt
        return replace(source, target)

    monkeypatch.setattr(program_layer.os, "replace", goes_down)
    with pytest.raises(KeyboardInterrupt):
        channel.layers.install_offered()
    monkeypatch.setattr(program_layer.os, "replace", replace)
    assert channel.layers.ready() is None
    assert channel.layers.install_offered()
