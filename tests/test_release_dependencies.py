from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from tests.test_program_layer_loader import Key
from vibe import release_dependencies as release
from vibe.upgrade import UpgradePlan, UpgradePythonError, _check_pip_python, execute_upgrade_plan

pytestmark = pytest.mark.usefixtures("package_install_disk_capacity")


ROOT = Path(__file__).resolve().parents[1]
PINS = "example==1.2.3 \\\n    --hash=sha256:" + "a" * 64 + "\n"


def wheel(tmp_path, version="3.2.6", constraints=PINS, headers=""):
    target = tmp_path / f"avibe_os-{version}-py3-none-any.whl"
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr(f"avibe_os-{version}.dist-info/METADATA", f"Name: avibe-os\nVersion: {version}\n{headers}")
        archive.writestr("vibe/__init__.py", "raise RuntimeError('must never import downloaded code')")
        if constraints is not None:
            archive.writestr(release.CONSTRAINT_MEMBER, constraints)
    return target


@pytest.fixture
def signed(monkeypatch):
    """Sign a release list as the mirror's signer does, with keys this resolver accepts for the test."""
    root, layer = Key("root"), Key("layer")
    monkeypatch.setattr(release, "ROOTS", {root.key_id: root.public.hex()})
    monkeypatch.setattr(release, "OLDEST_FIRST_INSTALL", "3.2.6")

    def sign(metadata, *, key=layer, kind="releases", named=(layer,), by=root, sequence=7):
        envelope = json.loads(key.seal(kind, {"repository": "avibe-bot/avibe", "sequence": sequence, **metadata}))
        keys = json.loads(by.seal("keys", {"version": 1, "keys": [item.entry() for item in named]}, key_id="root"))
        return json.dumps({**envelope, "keys": keys}).encode()

    return sign


def test_reads_target_wheel_without_importing_it(tmp_path):
    target = wheel(tmp_path)
    resolved, constraints = release.prepare_release(str(target), tmp_path / "staging")
    assert resolved == str(target)
    assert constraints.read_text() == PINS


@pytest.mark.parametrize("version,allowed", [("3.2.5", True), ("3.1.0", True), ("3.2.5rc1", True), ("3.2.5.dev1", True), ("3.2.4.post1", True), ("3.2.4rc1.post1", True), ("3.2.5.post0", False), ("3.2.5+local", False), ("3.2.6.dev1", False), ("3.2.6", False), ("3.3.0rc1", False)])
def test_only_released_legacy_artifacts_may_lack_lock(tmp_path, version, allowed):
    target = wheel(tmp_path, version=version, constraints=None)
    if allowed:
        assert release.prepare_release(str(target), tmp_path / "out") == (str(target), None)
    else:
        with pytest.raises(ValueError, match="missing dependency constraints"):
            release.prepare_release(str(target), tmp_path / "out")


@pytest.mark.parametrize("pins", ["", "example>=1\n", "-r other.txt\n", "example @ https://evil.invalid/pkg.whl\n", "example==1 --index-url https://evil.invalid\n"])
def test_rejects_unlocked_or_option_injecting_constraints(tmp_path, pins):
    target = wheel(tmp_path, constraints=pins)
    with pytest.raises(ValueError):
        release.prepare_release(str(target), tmp_path / "out")


def test_pypi_resolution_pins_wheel_and_verifies_hash(monkeypatch, tmp_path):
    data = wheel(tmp_path).read_bytes()
    url = "https://files.pythonhosted.org/avibe_os-3.2.6-py3-none-any.whl"
    metadata = {"urls": [{"filename": "avibe_os-3.2.6-py3-none-any.whl", "url": url, "digests": {"sha256": hashlib.sha256(data).hexdigest()}}]}
    calls = []

    def get(request_url, limit):
        calls.append(request_url)
        return data if request_url == url else json.dumps(metadata).encode()

    monkeypatch.setattr(release, "_get", get)
    target, constraints = release.prepare_release("avibe-os==3.2.6", tmp_path / "out")
    assert Path(target).read_bytes() == data
    assert constraints.read_text() == PINS
    assert calls == ["https://pypi.org/pypi/avibe-os/3.2.6/json", url]


@pytest.mark.parametrize("pep508", [False, True])
def test_explicit_release_url_hash_is_enforced(monkeypatch, tmp_path, pep508):
    data = wheel(tmp_path).read_bytes()
    monkeypatch.setattr(release, "_get", lambda *_: data)
    spec = "https://dl.avibe.bot/releases/v3.2.6/avibe_os-3.2.6-py3-none-any.whl#sha256=" + "0" * 64
    if pep508:
        spec = "avibe-os @ " + spec
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        release.prepare_release(spec, tmp_path / "out")


def test_missing_pypi_uses_only_the_signed_release_list(monkeypatch, signed):
    calls = []
    metadata = {"repository": "avibe-bot/avibe", "schema_version": 1, "releases": [
        {"tag": "gh-v9.0.0rc1", "prerelease": True, "assets": [{"name": "avibe_os-9.0.0rc1-py3-none-any.whl", "sha256": "b" * 64}]},
        {"tag": "v3.2.6", "prerelease": False, "assets": [{"name": "avibe_os-3.2.6-py3-none-any.whl", "sha256": "a" * 64}]},
    ]}

    def get(url, limit):
        calls.append(url)
        if "pypi.org" in url:
            raise OSError("unreachable")
        return signed(metadata)

    monkeypatch.setattr(release, "_get", get)
    assert release._official_wheel(None) == ("https://dl.avibe.bot/releases/v3.2.6/avibe_os-3.2.6-py3-none-any.whl", "a" * 64)
    assert calls == ["https://pypi.org/pypi/avibe-os/json", release.RELEASE_LIST]


@pytest.mark.parametrize("tags", [["v3.2.6", "v3.2.6.post1"], ["v3.2.6.post1"], ["gh-v9.0.0", "v3.2.6.post1"]])
def test_mirror_latest_includes_official_post_releases(monkeypatch, signed, tags):
    from scripts.release_package_version import package_version_from_release_tag

    metadata = {"schema_version": 1, "repository": "avibe-bot/avibe", "releases": [
        {"tag": tag, "prerelease": False, "assets": [{
            "name": f"avibe_os-{package_version_from_release_tag(tag)}-py3-none-any.whl", "sha256": "a" * 64,
        }]} for tag in tags
    ]}
    monkeypatch.setattr(release, "_get", lambda *_: signed(metadata))
    assert release._mirror_wheel(None)[0] == "https://dl.avibe.bot/releases/v3.2.6.post1/avibe_os-3.2.6.post1-py3-none-any.whl"


def test_explicit_mirror_tag_normalizes_package_filename(monkeypatch, signed):
    metadata = {"schema_version": 1, "repository": "avibe-bot/avibe", "releases": [{
        "tag": "gh-v3.2.5-dev1", "prerelease": True,
        "assets": [{"name": "avibe_os-3.2.5.dev1-py3-none-any.whl", "sha256": "a" * 64}],
    }]}
    monkeypatch.setattr(release, "_get", lambda *_: signed(metadata))
    assert release._mirror_wheel("3.2.5.dev1")[0] == "https://dl.avibe.bot/releases/gh-v3.2.5-dev1/avibe_os-3.2.5.dev1-py3-none-any.whl"


def test_bootstrap_public_version_grammar_and_order_match_release_owner():
    from packaging.version import Version
    from scripts.release_package_version import package_version_from_release_tag, official_stable_version_key

    versions = [f"{base}{phase}{post}" for base in ["03.02.004", "3.2.5", "3.2.6"]
                for phase in ["", "a1", ".b2", "-rc3", ".dev4"] for post in ["", ".post1"]]
    accepted = []
    for version in versions:
        try:
            canonical = package_version_from_release_tag("gh-v" + version)
        except ValueError:
            assert release._public_version(version) is None
            continue
        parsed = release._public_version(version)
        assert parsed[0] == canonical
        assert parsed[2] == (official_stable_version_key("v" + canonical) is not None)
        accepted.append(version)
    assert sorted(accepted, key=lambda value: release._public_version(value)[1]) == sorted(accepted, key=Version)


def test_upgrade_passes_target_constraints_and_keeps_files_until_install_exits(tmp_path):
    target = wheel(tmp_path)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert Path(command[-1]).read_text() == PINS
        assert Path(command[3]).is_file()
        return subprocess.CompletedProcess(command, 0)

    plan = UpgradePlan(["uv", "tool", "install", str(target)], {}, "uv", release_spec_index=3)
    assert execute_upgrade_plan(plan, run=run).returncode == 0
    assert calls[0][-2] == "--constraints"
    assert not Path(calls[0][-1]).exists()


def test_space_refusal_precedes_python_and_release_download(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from vibe import upgrade

    monkeypatch.setattr(upgrade.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(upgrade, "disk_usage", lambda _path: SimpleNamespace(free=1))
    monkeypatch.setattr(release, "prepare_release", lambda *_: pytest.fail("wheel download before free-space check"))
    plan = UpgradePlan(["uv", "tool", "install", "avibe-os"], {}, "uv", release_spec_index=3,
                       python_upgrade_command=["uv", "python", "install"],
                       activation=upgrade.AtomicActivation(tmp_path / "existing", tmp_path / "new/bin/vibe"))
    with pytest.raises(upgrade.UpgradeSpaceError) as caught:
        execute_upgrade_plan(plan, run=lambda *_, **__: pytest.fail("installer ran"))
    assert caught.value.required_bytes == 1792 * 1024**2 and caught.value.available_bytes == 1
    assert caught.value.path == str(tmp_path)
    assert not list(tmp_path.iterdir())


def test_pip_constraints_do_not_accidentally_enable_partial_hash_mode(tmp_path):
    target = wheel(tmp_path)

    def run(command, **kwargs):
        assert command[-2] == "--constraint"
        assert Path(command[-1]).read_text().strip() == "example==1.2.3"
        return subprocess.CompletedProcess(command, 0)

    plan = UpgradePlan([sys.executable, "-m", "pip", "install", str(target)], {}, "pip", release_spec_index=4)
    assert execute_upgrade_plan(plan, run=run).returncode == 0


@pytest.mark.parametrize("current", [(3, 10), (3, 11)])
@pytest.mark.parametrize("version,requested,stable", [
    ("3.3.1", "avibe-os==3.3.1", True),
    ("3.3.1", "avibe-os", True),
    ("3.3.1.post2", "avibe-os==3.3.1.post2", True),
    ("3.3.1rc1", "avibe-os", False),
    ("3.3.1rc1.post1", "avibe-os==3.3.1rc1.post1", False),
    ("3.3.1rc1", "avibe-os @ https://example.org/rc.whl", False),
    ("3.3.1", "custom.whl", False),
])
def test_pip_interpreter_floor_comes_from_the_target(tmp_path, current, version, requested, stable):
    target = wheel(tmp_path, version=version, headers="Requires-Python: >=3.12\n")
    with pytest.raises(UpgradePythonError) as caught:
        _check_pip_python(target, requested, current)
    assert caught.value.current == f"3.{current[1]}"
    assert caught.value.minimum == "3.12"
    assert caught.value.stable is stable


@pytest.mark.parametrize("requirement", [">=3.10", ">=3.9", "<3.10", "!=3.10.*", ">=3.10.1", "not-a-spec",
                                         ">=3.12\nRequires-Python: >=3.13"])
def test_pip_does_not_infer_a_higher_minor_from_other_constraints(tmp_path, requirement):
    target = wheel(tmp_path, headers=f"Requires-Python: {requirement}\n")
    _check_pip_python(target, "avibe-os==3.2.6", (3, 10))


def test_only_the_running_pip_is_stopped_before_install(tmp_path):
    target = str(wheel(tmp_path, headers="Requires-Python: >=4.0\n"))
    plan = UpgradePlan([sys.executable, "-m", "pip", "install", target], {}, "pip", release_spec_index=4)
    with pytest.raises(UpgradePythonError):
        execute_upgrade_plan(plan, run=lambda *_args, **_kwargs: pytest.fail("incompatible pip ran"))

    def install(command, **kwargs):
        assert target in command
        return subprocess.CompletedProcess(command, 0)

    uv = UpgradePlan(["uv", "tool", "install", target], {}, "uv", release_spec_index=3)
    other = UpgradePlan(["other-python", "-m", "pip", "install", target], {}, "pip", release_spec_index=4)
    for candidate in (uv, other):
        assert execute_upgrade_plan(candidate, run=install).returncode == 0


def test_artifact_cdn_failure_takes_the_same_file_from_our_mirror(monkeypatch, tmp_path):
    data = wheel(tmp_path).read_bytes()
    primary = "https://files.pythonhosted.org/avibe_os-3.2.6-py3-none-any.whl"
    monkeypatch.setattr(release, "_official_wheel", lambda *_: (primary, hashlib.sha256(data).hexdigest()))
    asked = []

    def get(url, limit):
        asked.append(url)
        if url == primary:
            raise OSError("blocked CDN")
        return data

    monkeypatch.setattr(release, "_get", get)
    _, constraints = release.prepare_release("avibe-os", tmp_path / "out")
    assert constraints.read_text() == PINS
    assert asked == [primary, "https://dl.avibe.bot/releases/v3.2.6/avibe_os-3.2.6-py3-none-any.whl"]


def release_list(digest, tag="v3.2.6"):
    version = tag.removeprefix("gh-v").removeprefix("v")
    return {"releases": [{"tag": tag, "prerelease": tag.startswith("gh-"), "assets": [
        {"name": f"avibe_os-{version}-py3-none-any.whl", "sha256": digest}]}]}


def test_a_signed_list_names_the_wheel_and_any_other_is_refused(signed):
    metadata, stranger = release_list("a" * 64), Key("layer")
    assert release.signed_releases(signed(metadata))["releases"] == metadata["releases"]
    plain = {"schema_version": 1, "repository": "avibe-bot/avibe", **metadata}
    changed = json.loads(signed(metadata))
    changed["payload"] = json.loads(signed(release_list("b" * 64)))["payload"]
    for raw in (
        json.dumps(plain).encode(),  # Today's list, without a signature.
        json.dumps({**plain, "keys": json.loads(signed(metadata))["keys"]}).encode(),
        json.dumps(changed).encode(),  # Another list under a true signature.
        signed(metadata, key=stranger),  # Signed by a key the root did not name, under the name of one it did.
        signed(metadata, key=stranger, named=(stranger,), by=Key("root")),  # Named by a root that is not ours.
        signed(metadata, kind="index"),  # A small update's index, signed by the right key.
        signed(metadata, kind="layer"),
        signed({**metadata, "repository": "avibe-bot/askill"}),
        signed({"releases": None}),
        signed(metadata, sequence=0),
        signed(metadata, sequence="7"),
        b"[]",
        b"",
    ):
        with pytest.raises(ValueError):
            release.signed_releases(raw)


def test_a_signed_list_never_passes_as_a_small_update(signed):
    spec = importlib.util.spec_from_file_location("loader", ROOT / "desktop/program-layer/_avibe_program_layer.py")
    loader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loader)
    layer = Key("layer")
    raw = signed(release_list("a" * 64), key=layer, named=(layer,))
    assert loader.opened("releases", raw, {"layer": layer.public.hex()})
    for kind in ("index", "layer", "keys"):
        with pytest.raises(loader.Refused):
            loader.opened(kind, raw, {"layer": layer.public.hex()})


def test_the_resolver_trusts_the_root_keys_the_app_carries():
    roots = json.loads((ROOT / "desktop/program-layer/roots.json").read_text(encoding="utf-8"))["roots"]
    assert release.ROOTS == {root["key_id"]: root["public_key"] for root in roots}


def test_the_mirror_cannot_replace_the_digest_pypi_gave(monkeypatch, tmp_path):
    ours, other = wheel(tmp_path).read_bytes(), wheel(tmp_path, headers="Summary: other\n").read_bytes()
    primary = "https://files.pythonhosted.org/avibe_os-3.2.6-py3-none-any.whl"
    metadata = {"urls": [{"filename": "avibe_os-3.2.6-py3-none-any.whl", "url": primary, "digests": {"sha256": hashlib.sha256(ours).hexdigest()}}]}
    served = {"wheel": other}

    def get(url, limit):
        if url == primary:
            raise OSError("blocked CDN")
        return json.dumps(metadata).encode() if "pypi.org" in url else served["wheel"]

    monkeypatch.setattr(release, "_get", get)
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        release.prepare_release("avibe-os==3.2.6", tmp_path / "out")
    served["wheel"] = ours
    assert Path(release.prepare_release("avibe-os==3.2.6", tmp_path / "out")[0]).read_bytes() == ours


@pytest.mark.parametrize(
    ("newest", "floor", "running", "taken"),
    [
        ("3.3.0", "3.3.0", "", True),
        ("3.2.9", "3.3.0", "", False),  # A first install, led to a release older than its installer.
        ("3.3.0", "3.3.0", "3.4.0", False),  # An upgrade, led back by an old list with a true signature.
        ("3.4.1", "3.3.0", "3.4.0", True),
        ("3.4.0", "3.3.0", "3.4.0rc2", True),
        ("3.3.0", "3.3.0", "3.4.0rc2", False),
        ("3.3.0", "3.3.0", "0.0.0.dev0", True),  # A source build knows no version of its own.
        ("3.3.0", "3.3.0", "3.4.1.dev12+g0123456", True),
    ],
)
def test_without_pypi_nobody_is_led_back_to_an_older_release(monkeypatch, signed, newest, floor, running, taken):
    def get(url, limit):
        if "pypi.org" in url:
            raise OSError("unreachable")
        return signed(release_list("a" * 64, f"v{newest}"))

    monkeypatch.setattr(release, "_get", get)
    monkeypatch.setattr(release, "OLDEST_FIRST_INSTALL", floor)
    if taken:
        assert release._official_wheel(None, running)[1] == "a" * 64
    else:
        with pytest.raises(ValueError, match="no release as new as"):
            release._official_wheel(None, running)
    assert release._official_wheel(newest, running)[1] == "a" * 64  # A version somebody names is taken.


@pytest.mark.parametrize(
    ("running", "version", "taken"),
    [("3.3.1rc10", None, False), ("3.3.0", None, True), ("3.2.9", None, True), ("", None, True), ("0.0.0.dev0", None, True), ("3.3.1rc10", "3.3.0", True)],
)
def test_pypi_leads_nobody_back_from_a_preview_to_an_older_stable(monkeypatch, signed, running, version, taken):
    """`vibe upgrade` names no version when the check before it got no answer."""
    name = "avibe_os-3.3.0-py3-none-any.whl"
    url = f"https://files.pythonhosted.org/{name}"
    metadata = {"urls": [{"filename": name, "url": url, "digests": {"sha256": "a" * 64}}]}

    def get(asked, limit):
        return json.dumps(metadata).encode() if "pypi.org" in asked else signed(release_list("a" * 64, "v3.3.0"))

    monkeypatch.setattr(release, "_get", get)
    if taken:
        assert release._official_wheel(version, running) == (url, "a" * 64)
    else:
        with pytest.raises(ValueError, match="no release as new as"):
            release._official_wheel(version, running)


def test_an_upgrade_tells_the_resolver_which_version_runs(monkeypatch, tmp_path):
    asked = []
    monkeypatch.setattr("vibe.__version__", "3.4.0")
    monkeypatch.setattr(release, "prepare_release", lambda spec, _to, running: asked.append((spec, running)) or (spec, None))
    plan = UpgradePlan(["uv", "tool", "install", "avibe-os"], {}, "uv", release_spec_index=3)
    execute_upgrade_plan(plan, run=lambda command, **_kwargs: subprocess.CompletedProcess(command, 0))
    assert asked == [("avibe-os", "3.4.0")]


def test_missing_constraints_does_not_invoke_installer(tmp_path):
    target = wheel(tmp_path, constraints=None)
    plan = UpgradePlan(["uv", "tool", "install", str(target)], {}, "uv", release_spec_index=3)
    with pytest.raises(ValueError):
        execute_upgrade_plan(plan, run=lambda *_args, **_kwargs: pytest.fail("must not install"))


def test_installer_embedded_resolver_is_current():
    subprocess.run([sys.executable, str(ROOT / "scripts/sync_install_dependencies.py"), "--check"], check=True)


def test_shell_wheel_helper_isolated_from_paste_directory(tmp_path):
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("offline bootstrap test requires uv")
    caller = tmp_path / "paste here"
    scratch = caller / "temp dir"
    scratch.mkdir(parents=True)
    target = wheel(caller)
    (caller / "uv.toml").write_text("not valid TOML")
    # A non-module sentinel also detects accidental PYTHONPATH inheritance.
    (caller / "json.py").write_text("not valid Python!")
    script = (ROOT / "install.sh").read_text()
    helper = script[script.index("prepare_release_candidate()"):script.index("install_package_candidate()")]
    result = subprocess.run(
        ["bash", "-ec", helper + '\nprepare_release_candidate "$1" "$2"\npwd -P',
         "bash", target.name, scratch.name], cwd=caller, capture_output=True, text=True, timeout=30,
        env={"HOME": str(tmp_path), "PATH": f"{Path(uv).parent}:{Path(sys.executable).parent}:/usr/bin:/bin",
             "UV_CACHE_DIR": str(tmp_path / "cache"), "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never",
             "PYTHONPATH": str(caller)},
    )
    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()) == caller.resolve()
    assert Path((scratch / "package-spec").read_text()) == target.resolve()
    assert Path((scratch / "constraints-path").read_text()).read_text() == PINS


def test_installer_passes_constraints_and_never_tries_third_party_index(tmp_path):
    script = (ROOT / "install.sh").read_text()
    candidate = script.split("install_package_candidate() {", 1)[1].split("\nresolve_vibe_on_original_path()", 1)[0]
    shell = "install_package_candidate() {" + candidate + "\n" + '''
prepare_release_candidate() {
    printf '%s' "$1" > "$2/package-spec"
    printf '%s' "$2/constraints.txt" > "$2/constraints-path"
    printf 'example==1.2.3' > "$2/constraints.txt"
}
uv_tool_install() {
    printf '%s\\n' "$@"
    test -f "$4"
}
install_package_candidate avibe-os
'''
    result = subprocess.run(["bash", "-c", shell], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[:3] == ["avibe-os", "--force", "--constraints"]
    assert "pypi.tuna.tsinghua.edu.cn" not in script
    assert 'install_package_candidate "git+https://' not in script
