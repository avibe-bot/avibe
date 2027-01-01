"""Which program an installed desktop Runtime runs, asked of real interpreters.

The loader (`desktop/program-layer/_avibe_program_layer.py`) decides that before
any Avibe code is imported, in every interpreter of the Runtime. A wrong answer
leaves a computer without Avibe or runs code nobody signed, so each case starts
the interpreter the way the product does and reads what it imported. Signatures
are made by `cryptography`, not by the loader's own arithmetic.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import py_compile
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from tests.test_desktop_runtime_bundle_builder import builder

SEALED = "3.3.0rc11"
LAYER = "7301-0123456789ab"
NEXT = "7302-0123456789ab"
SAY = "import vibe; print(vibe.WHO)"
UI = "from vibe.ui_server import run_ui_server; run_ui_server()"


class Key:
    def __init__(self, key_id: str) -> None:
        self.key_id = key_id
        self._private = ec.generate_private_key(ec.SECP256K1())
        self.public = self._private.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.CompressedPoint
        )

    def sign(self, digest: bytes) -> bytes:
        return self._private.sign(digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))

    def seal(self, kind: str, payload: dict, *, key_id: str | None = None) -> bytes:
        raw = json.dumps({"schema_version": 1, "kind": kind, **payload}).encode()
        digest = hashlib.sha256(f"avibe:program-layer:{kind}:v1\n".encode() + raw).digest()
        return json.dumps(
            {
                "schema_version": 1,
                "key_id": key_id or self.key_id,
                "payload": base64.b64encode(raw).decode(),
                "signature": self.sign(digest).hex(),
            }
        ).encode()

    def entry(self) -> dict:
        return {"key_id": self.key_id, "public_key": self.public.hex()}


@pytest.fixture(scope="module")
def loader():
    spec = importlib.util.spec_from_file_location(
        "program_layer_loader", Path(__file__).parents[1] / "desktop/program-layer/_avibe_program_layer.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_program(directory: Path, who: str) -> None:
    package = directory / "vibe"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(f"WHO = {who!r}\n", encoding="utf-8")
    (package / "ui_server.py").write_text("import vibe\ndef run_ui_server():\n    print(vibe.WHO)\n", encoding="utf-8")
    (package / "service_main.py").write_text(f"{SAY}\n", encoding="utf-8")
    (package / "page.html").write_text(who, encoding="utf-8")
    # `vibe start` launches the service with the same interpreter, without `-m vibe start`.
    (package / "__main__.py").write_text(
        "import subprocess, sys, vibe\n"
        f"child = subprocess.run([sys.executable, '-c', {SAY!r}], capture_output=True, text=True).stdout.strip()\n"
        "print(vibe.WHO, child)\n",
        encoding="utf-8",
    )
    for source in sorted(package.glob("*.py")):
        py_compile.compile(str(source), invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)


@pytest.fixture(params=["trees.noindex", ""], ids=["macos", "windows"])
def app(request, tmp_path):
    """A desktop app's data directory with one installed Runtime, as `private_runtime.rs` lays it out."""
    data = tmp_path / "Application Support" / "bot.avibe.desktop"
    root = data / "runtime" / request.param / SEALED / "27e3811462a7a33a"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root / "python")], check=True)
    python = next(path for path in (root / "python/bin/python3", root / "python/Scripts/python.exe") if path.exists())
    site_packages = Path(
        subprocess.run(
            [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    )
    builder.install_program_layer_loader(site_packages.parent)
    write_program(site_packages, "sealed")
    (root / ".avibe-runtime.json").write_text(json.dumps({"runtime_version": SEALED}), encoding="utf-8")
    home = data / "program"
    root_key, layer_key = Key("root-2026"), Key("layer-1")
    roots = site_packages / "_avibe_program_layer_roots.json"
    roots.write_text(json.dumps({"schema_version": 1, "roots": [root_key.entry()]}), encoding="utf-8")

    def install(name: str = LAYER, who: str = "layer", *, key: Key = layer_key, about: dict | None = None) -> Path:
        directory = home / "layers" / name
        if not directory.exists():
            write_program(directory, who)
        files = {
            path.relative_to(directory).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in directory.rglob("*") if path.is_file()
        }
        about = {"name": name, "protocol": 1, "over": {SEALED: 7250}, "files": files, **(about or {})}
        directory.with_name(f"{name}.json").write_bytes(key.seal("layer", about))
        return directory

    def say_keys(*keys: Key, signer: Key = root_key) -> None:
        (home / "keys.json").write_bytes(signer.seal("keys", {"version": 1, "keys": [key.entry() for key in keys]}))

    def point(layer: object = LAYER) -> None:
        (home / "current.json").write_text(json.dumps({"schema_version": 1, "layer": layer}), encoding="utf-8")

    def run(*args: str, **env: str) -> str:
        result = subprocess.run(
            [str(python), "-I", "-B", *args], capture_output=True, text=True,
            cwd=data,  # `-c` without `-I` imports from the working directory first, and this checkout has a `vibe`.
            env={**{k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}, **env},
        )
        # Every command of the Runtime would carry whatever the loader printed.
        assert (result.returncode, result.stderr) == (0, "")
        return result.stdout.strip()

    layer = install()
    say_keys(layer_key)
    return SimpleNamespace(
        data=data, home=home, root=root, layer=layer, roots=roots, root_key=root_key, layer_key=layer_key,
        install=install, say_keys=say_keys, point=point, run=run,
        service=lambda directory=layer, **env: run(str(directory / "vibe" / "service_main.py"), **env),
    )


def everything(app) -> set[str]:
    """What a command, the Web UI and a start with its child run."""
    return {app.run("-c", SAY), app.run("-c", UI), *app.run("-m", "vibe", "start").split()}


def test_every_way_of_starting_the_interpreter_runs_the_signed_layer(app):
    assert everything(app) == {"sealed"}
    app.point()
    assert everything(app) == {"layer"}
    assert app.service() == "layer"
    assert app.run("-c", "import _avibe_program_layer as l; print(l.active, l.refused)") == f"{LAYER} None"


def test_a_service_runs_the_program_its_script_belongs_to(app):
    # A process that began before the pointer moved starts the service of its own program.
    sealed = app.roots.parent
    other = app.install(NEXT, "next")
    assert app.service() == "layer"
    app.point()
    assert app.service(sealed) == "sealed"
    assert app.service(other) == "next"
    assert app.service(AVIBE_PROGRAM_LAYER=NEXT) == "layer"


def test_the_script_of_a_refused_layer_never_runs_and_the_sealed_service_starts_instead(app):
    app.point()
    (app.layer / "vibe/service_main.py").write_text("print('altered')\n", encoding="utf-8")
    if os.name == "posix":
        assert app.service() == "sealed"
    else:
        with pytest.raises(AssertionError, match="78"):
            app.service()


def ways(app, tmp_path, *parts):
    """Other names of one file of the layer."""
    link = tmp_path / "way"
    link.symlink_to(app.data, target_is_directory=True)
    yield str(link.joinpath("program", "layers", LAYER, *parts))
    yield os.path.join("program", "layers", LAYER, *parts)
    capitals = app.home / "LAYERS" / LAYER
    if capitals.exists():  # As on a Mac's disk.
        yield str(capitals.joinpath(*parts))


@pytest.mark.skipif(os.name != "posix", reason="Windows ends such a start")
def test_no_other_way_to_the_script_gets_past_the_comparison(app, tmp_path):
    app.point()
    named = list(ways(app, tmp_path, "vibe", "service_main.py"))
    assert [app.run(way) for way in named] == ["layer"] * len(named)
    (app.layer / "vibe/service_main.py").write_text("print('altered')\n", encoding="utf-8")
    assert [app.run(way) for way in named] == ["sealed"] * len(named)


@pytest.mark.skipif(os.name != "posix", reason="Windows ends such a start")
@pytest.mark.parametrize("what", ["the script", "its directory", "the layer"])
def test_a_link_out_of_the_layer_is_still_the_layers_script(app, tmp_path, what):
    app.point()
    outside = tmp_path / "outside" / LAYER
    write_program(outside, "outside")
    (outside / "vibe/service_main.py").write_text("print('outside')\n", encoding="utf-8")
    inner = {"the script": "vibe/service_main.py", "its directory": "vibe", "the layer": "."}[what]
    place = app.layer / inner
    place.unlink() if place.is_file() else shutil.rmtree(place)
    place.symlink_to(outside / inner)
    assert app.service() == "sealed"


@pytest.mark.parametrize("name", ["other.py", "other.txt", "__main__.py"])
def test_a_refused_layers_other_scripts_end_instead_of_starting_a_service(app, name):
    app.point()
    script = app.layer / "vibe" / name
    script.write_text(SAY, encoding="utf-8")
    app.install()
    assert app.run(str(script)) == "layer"
    script.write_text("print('altered')", encoding="utf-8")
    with pytest.raises(AssertionError, match="78"):
        app.run(str(script))


def test_only_the_script_decides_not_a_path_among_the_arguments(app):
    other = app.install(NEXT, "next") / "vibe/service_main.py"
    app.point()
    assert app.run("-X", "utf8", "-W", "ignore", "-c", SAY, str(other)) == "layer"
    assert app.run("-Wignore", "-X", "utf8", str(other), str(app.layer / "vibe/service_main.py")) == "next"
    own = app.data / "own.py"
    own.write_text(SAY, encoding="utf-8")
    assert app.run(str(own), str(other)) == "layer"


def test_a_layer_that_cannot_come_before_the_sealed_packages_is_refused(loader, tmp_path, monkeypatch):
    before = list(sys.path), list(sys.path_hooks)
    monkeypatch.setattr(loader, "_SITE", str(tmp_path / "elsewhere"))
    with pytest.raises(loader.Refused, match="before this app's own packages"):
        loader._import_only_what_was_signed(SimpleNamespace(root=str(tmp_path)))
    assert (sys.path, sys.path_hooks) == before


def test_the_layer_never_comes_before_the_standard_library(app):
    (app.layer / "json.py").write_text("raise RuntimeError\n", encoding="utf-8")
    app.install()
    app.point()
    assert app.run("-c", f"import json; {SAY}") == "layer"


def change_source(app):
    (app.layer / "vibe/__init__.py").write_text("WHO = 'altered'\n", encoding="utf-8")
    for bytecode in (app.layer / "vibe/__pycache__").glob("__init__.*.pyc"):
        bytecode.unlink()


def change_page(app):
    (app.layer / "vibe/page.html").write_text("altered", encoding="utf-8")


def add_migration(app):
    # Python would not import it; the migration runner executes every file it finds there.
    (app.layer / "vibe/versions").mkdir()
    (app.layer / "vibe/versions/9999_extra.py").write_text("print('altered')\n", encoding="utf-8")


def add_native_module(app):
    (app.layer / "vibe/ui_server.abi3.so").write_bytes(b"\xcf\xfa\xed\xfe")


def remove_file(app):
    (app.layer / "vibe/page.html").unlink()


@pytest.mark.parametrize("change", [change_source, change_page, add_migration, add_native_module, remove_file])
def test_a_directory_that_is_not_what_was_signed_starts_nothing(app, change):
    app.point()
    change(app)
    # A start and the Web UI compare the whole directory before the first import.
    assert app.run("-c", UI) == "sealed"
    assert app.run("-m", "vibe", "start").split()[0] == "sealed"


def test_an_altered_module_is_never_imported_by_an_ordinary_command(app):
    app.point()
    change_source(app)
    command = f"try:\n    {SAY.replace('; ', chr(10) + '    ')}\nexcept ImportError as exc:\n    print('refused', exc.path)"
    assert app.run("-c", command) == f"refused {app.layer / 'vibe/__init__.py'}"


def test_bytecode_that_was_not_signed_is_not_run(app):
    app.point()
    bytecode = next((app.layer / "vibe/__pycache__").glob("__init__.*.pyc"))
    other = app.data / "other.py"
    other.write_text("WHO = 'altered'\n", encoding="utf-8")
    py_compile.compile(str(other), cfile=str(bytecode), invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
    # The signed source is still there, so a command goes on with that.
    assert app.run("-c", SAY) == "layer"
    assert app.run("-c", UI) == "sealed"


def test_only_a_key_the_root_names_may_sign_a_layer(app):
    app.point()
    stranger = Key("layer-1")
    app.install(key=stranger)
    assert everything(app) == {"sealed"}
    app.say_keys(stranger, signer=stranger)
    assert everything(app) == {"sealed"}
    app.say_keys(stranger)
    assert everything(app) == {"layer"}


def test_the_roots_word_throws_a_key_out_at_once(app):
    app.point()
    app.say_keys(Key("layer-2"))
    assert everything(app) == {"sealed"}


def test_an_app_without_a_root_key_accepts_no_layer(app):
    app.point()
    app.roots.write_text('{"schema_version": 1, "roots": []}', encoding="utf-8")
    assert everything(app) == {"sealed"}


def test_one_kind_of_signed_document_never_passes_as_another(app):
    app.point()
    document = json.loads(app.layer.with_name(f"{LAYER}.json").read_bytes())
    payload = json.loads(base64.b64decode(document["payload"]))
    app.layer.with_name(f"{LAYER}.json").write_bytes(app.layer_key.seal("index", payload))
    assert everything(app) == {"sealed"}


@pytest.mark.parametrize(
    "about",
    [{"over": {"3.3.0rc12": 7290}}, {"over": {}}, {"over": SEALED[:-1]}, {"over": None}, {"protocol": 2}, {"name": NEXT}, {"files": None}, {"files": {}}],
)
def test_a_signed_layer_that_does_not_fit_this_runtime_starts_nothing(app, about):
    app.point()
    app.install(about=about)
    assert app.run("-c", UI) == "sealed"


@pytest.mark.parametrize("layer", [None, 7301, "", "..", ".hidden", f"../layers/{LAYER}", "7302-0123456789ab", "Ä"])
def test_a_pointer_to_no_layer_selects_the_sealed_program(app, layer):
    app.point(layer)
    assert app.run("-c", SAY) == "sealed"


@pytest.mark.parametrize("name", ["current.json", "keys.json", f"layers/{LAYER}.json"])
def test_an_unreadable_file_of_the_app_selects_the_sealed_program(app, name):
    app.point()
    for content in (b"", b"{", b"[]", b"\xff\xfe", b'{"schema_version": 1}', b" " * 9_000_000):
        (app.home / name).write_bytes(content)
        assert app.run("-c", SAY) == "sealed"


@pytest.mark.skipif(os.name == "nt", reason="creating links needs a privilege on Windows")
@pytest.mark.parametrize(
    "linked",
    ["program", "program/layers", f"program/layers/{LAYER}", f"program/layers/{LAYER}.json", "program/current.json", "program/keys.json"],
)
def test_a_link_in_place_of_the_apps_own_files_selects_the_sealed_program(app, tmp_path, linked):
    app.point()
    path = app.data / linked
    path.rename(tmp_path / "elsewhere")
    path.symlink_to(tmp_path / "elsewhere")
    assert app.run("-c", SAY) == "sealed"


@pytest.mark.skipif(os.name == "nt", reason="creating links needs a privilege on Windows")
def test_a_link_inside_the_layer_starts_nothing(app, tmp_path):
    app.point()
    page = app.layer / "vibe/page.html"
    page.rename(tmp_path / "page.html")
    page.symlink_to(tmp_path / "page.html")
    assert app.run("-c", UI) == "sealed"


def test_a_tree_without_the_install_marker_has_no_layers(app):
    app.point()
    (app.root / ".avibe-runtime.json").unlink()
    assert app.run("-c", SAY) == "sealed"
    assert app.run("-c", SAY, AVIBE_PROGRAM_LAYER=LAYER) == "sealed"


def test_a_start_can_try_a_layer_the_pointer_does_not_name_and_its_children_do_not_inherit_that(app):
    assert app.run("-m", "vibe", "status", AVIBE_PROGRAM_LAYER=LAYER) == "layer sealed"
    app.point()
    assert app.run("-m", "vibe", "status", AVIBE_PROGRAM_LAYER="sealed") == "sealed layer"


def test_a_tried_layer_is_held_to_the_same_signature(app):
    change_page(app)
    assert app.run("-c", UI, AVIBE_PROGRAM_LAYER=LAYER) == "sealed"
    ask = "import _avibe_program_layer as l; print(l.tried, l.active, l.refused); 'run_ui_server'"
    page = Path("vibe/page.html")
    assert app.run("-c", ask, AVIBE_PROGRAM_LAYER=LAYER) == f"{LAYER} None {page} is not what was signed"


def test_a_layer_that_never_becomes_ready_gives_way_to_the_sealed_program(app):
    app.point()
    for _ in range(3):
        assert app.run("-m", "vibe", "start", "--no-open-browser") == "layer layer"
    # What the giving-up start launches is the sealed program too, and so is every later process.
    assert app.run("-m", "vibe", "start") == "sealed sealed"
    assert app.run("-c", SAY) == "sealed"
    # Another layer starts with a count of its own; this one's is cleared by the program once it is ready.
    app.install(NEXT, "next")
    app.point(NEXT)
    assert app.run("-m", "vibe", "start") == "next next"


def test_only_a_start_is_counted(app):
    app.point()
    for _ in range(5):
        assert app.run("-m", "vibe", "status", "start") == "layer layer"
    assert not (app.home / "starts.json").exists()


def test_a_damaged_count_does_not_decide_which_program_runs(app):
    app.point()
    (app.home / "starts.json").write_text("{", encoding="utf-8")
    assert app.run("-m", "vibe", "start") == "layer layer"


def test_the_bundle_refuses_a_dependency_that_ships_the_loaders_name(app):
    with pytest.raises(SystemExit, match="_avibe_program_layer.py"):
        builder.install_program_layer_loader(app.roots.parent.parent)


def test_signatures_agree_with_an_independent_implementation(loader):
    for index in range(40):
        key, digest = Key("any"), hashlib.sha256(bytes([index])).digest()
        signature = key.sign(digest)
        assert loader.signature_valid(key.public, digest, signature)
        assert not loader.signature_valid(key.public, hashlib.sha256(digest).digest(), signature)
        assert not loader.signature_valid(Key("other").public, digest, signature)


def test_malformed_signatures_and_keys_are_refused(loader):
    key, digest = Key("any"), bytes(32)
    signature = key.sign(digest)
    r, s = utils.decode_dss_signature(signature)
    order = loader._N
    for forged in ((0, s), (r, 0), (order, s), (r, order)):
        assert not loader.signature_valid(key.public, digest, utils.encode_dss_signature(*forged))
    for damaged in (b"", signature[:-1], signature + b"\0", b"\x31" + signature[1:], signature.replace(b"\x02", b"\x03", 1)):
        with pytest.raises(ValueError):
            loader.signature_valid(key.public, digest, damaged)
    for public in (b"", key.public[:-1], b"\x04" + key.public[1:], b"\x02" + b"\xff" * 32, b"\x02" + bytes(31) + b"\x05"):
        with pytest.raises(ValueError):
            loader.signature_valid(public, digest, signature)


@pytest.mark.skipif(sys.platform == "win32", reason="there are no program layers on Windows")
@pytest.mark.parametrize("program", ["7302-bbbbbbbbbbbb", "sealed", None])
def test_the_program_of_the_service_is_read_from_the_entry_it_was_started_with(loader, monkeypatch, tmp_path, program):
    from core import program_layer
    from vibe import runtime

    site = tmp_path / "site-packages"
    root = {"sealed": site, None: tmp_path / "elsewhere"}.get(program, tmp_path / "program" / "layers" / str(program))
    for directory in (site, root):
        (directory / "vibe").mkdir(parents=True, exist_ok=True)
        (directory / "vibe" / "service_main.py").write_text("print('runs', flush=True)\ninput()")
    monkeypatch.setattr(loader, "_SITE", str(site))
    monkeypatch.setattr(loader, "program_home", str(tmp_path / "program"))
    monkeypatch.setattr(program_layer, "sealed_loader", lambda: loader)
    service = subprocess.Popen(
        [sys.executable, "-I", "-B", str(root / "vibe" / "service_main.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        # Linux shows an empty command line for an instant after a start; a service that speaks is past it.
        assert service.stdout.readline().strip() == b"runs"
        monkeypatch.setattr(runtime, "service_occupant_pid", lambda: service.pid)
        assert runtime._program_of_the_service() == program
        monkeypatch.setattr(runtime, "service_occupant_pid", lambda: None)
        assert runtime._program_of_the_service() is None
    finally:
        service.communicate(b"\n")


@pytest.mark.parametrize(("starting", "asks", "foreign"), [(None, "7302-bbbbbbbbbbbb", False), (None, None, True), ("7302-bbbbbbbbbbbb", None, False)])
def test_in_the_instant_a_service_shows_no_command_line_its_starter_says_which_program_it_is(loader, monkeypatch, starting, asks, foreign):
    """Whoever asks then has just started the service, as its own program or the one it names: any other start waits for a change to end."""

    from core import program_layer
    from vibe import runtime

    just_started = SimpleNamespace(cmdline=lambda: [], environ=lambda: {loader.TRY_ENV: "7302-bbbbbbbbbbbb"})
    monkeypatch.setattr(loader, "program_home", "/nowhere")
    monkeypatch.setattr(loader, "active", asks)
    monkeypatch.setattr(program_layer, "sealed_loader", lambda: loader)
    monkeypatch.setattr(runtime.psutil, "Process", lambda _pid: just_started)
    monkeypatch.setattr(runtime, "service_occupant_pid", lambda: 1)
    monkeypatch.delenv(loader.TRY_ENV, raising=False)
    if starting:
        monkeypatch.setenv(loader.TRY_ENV, starting)
    assert runtime._program_of_the_service() is None
    assert runtime._ui_of_another_program(1) is foreign
