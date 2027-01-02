"""What becomes a layer, what it is made of, and what the mirror and a computer accept of it.

A small Git history stands for `master`, two small wheels for the full run's and
the release's, and GitHub is a dictionary. What `sign` makes is then installed
by the client itself.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing, nullcontext
from types import SimpleNamespace

import pytest

from core.program_layer import ProgramLayers
from scripts import ci_release_backstop as backstop
from scripts import program_layer as publisher
from tests.test_program_layer import channel  # noqa: F401 - the computer that reads what is published
from tests.test_program_layer_loader import Key

BASE = "gh-v3.3.0rc11"
STAMP = "VERIFIED_PREDECESSOR_EPOCH: int | None = {}\n"
ADDS = 'MIGRATION_COMPATIBILITY = "additive"\n'
METADATA = "Metadata-Version: 2.4\nName: avibe-os\nVersion: {}\nRequires-Python: <3.16,>=3.10\nRequires-Dist: fastapi==0.140.0\nRequires-Dist: lxml==7.0.0\n\nReadme\n"
PAGE = "/".join(("ui", "src", "lib", "vaultPasskeys"))  # Only a name here: no page is read.
MERGED = "2026-12-31T10:00:00Z"
needs_312 = pytest.mark.skipif(sys.version_info[:2] != (3, 12), reason="layers are compiled by the Runtime's Python")


@pytest.fixture
def master(tmp_path, monkeypatch):
    """`master` with the released app at `BASE`, and a way to merge into it."""

    repo = tmp_path / "repo"
    repo.mkdir()
    root = Key("root-2026")
    monkeypatch.setattr(publisher, "_roots", lambda: {"root-2026": root.entry()["public_key"]})
    git = lambda *arguments: subprocess.run(  # noqa: E731
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *arguments],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    git("init", "-q", "-b", "master")
    comments: dict[str, list[dict]] = {}
    state = SimpleNamespace(full_run="success", released=True, unpublished=None)

    def merge(**files):
        for name, text in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git("add", "-A")
        git("commit", "-q", "--allow-empty", "-m", "merge")
        return git("rev-parse", "HEAD")

    merge(**{
        "uv.lock": "1", "desktop/runtime-sources.json": "{}", "scripts/show_runtime_source_pin.json": "{}",
        "pyproject.toml": '[project]\nrequires-python = ">=3.10"\ndependencies = ["fastapi"]\n',
        "desktop/program-layer/roots.json": json.dumps({"schema_version": 1, "roots": [root.entry()]}),
        "main.py": "SERVICE = 1\n", "vibe/__init__.py": "WHO = 'layer'\n", "core/__init__.py": "", "skills/a/SKILL.md": "a",
        "storage/compatibility.py": STAMP.format(None), "storage/alembic/versions/0001_a.py": ADDS, "storage/models.py": "ONE = 1\n",
        "core/program_layer.py": 'TOUCHES = ("vault", "sign-in", "database")\n',
    })
    git("tag", BASE)

    class Api:
        def get(self, path, *, query=None):
            sha = path.split("/")[1]
            if path.startswith("compare/"):
                return {"status": "ahead", "merge_base_commit": {"sha": sha.split("...")[0]}}
            if path.endswith("/pulls"):
                pull = {"number": 7, "merged_at": MERGED, "merge_commit_sha": sha, "base": {"ref": "master"}, "head": {"sha": sha[::-1]}}
                return [pull] if query["page"] == 1 else []
            if path.startswith("issues/"):
                return comments.get("7", [])
            raise AssertionError(path)

        def get_optional(self, path, *, query=None):
            version = path.removeprefix("releases/tags/gh-v")
            assert version.startswith("3.3.0rc")
            if version == state.unpublished:
                return None
            name = f"avibe_os-{version}-py3-none-any.whl"
            return {"draft": not state.released, "assets": [{"name": name, "state": "uploaded"}]}

    def full_run(_api, sha):
        proof = backstop.BackstopProof(run_id=5, source_sha=sha, event="push", run_attempt=1) if state.full_run == "success" else None
        return proof, state.full_run, 5, []

    monkeypatch.setattr(backstop, "_backstop", full_run)
    index = {"sequence": 0, "hold": False, "layer": None, "withdrawn": [], "place": 0}
    decide = publisher.admit
    admit = lambda sha, **changes: decide(sha, api=Api(), index={**index, **changes}, repo=repo)  # noqa: E731

    def consent(sha, **changes):
        comments["7"] = [{
            "body": f"program-layer consent {sha[::-1]} steward 2", "user": {"id": 5381613},
            "author_association": "COLLABORATOR",  # As the workflow reads it: the membership is private.
            "created_at": MERGED, "updated_at": MERGED, **changes,
        }]

    return SimpleNamespace(repo=repo, merge=merge, admit=admit, consent=consent, state=state, root=root, git=git)


def refused(master, sha, why, **index):
    with pytest.raises(publisher.LayerError, match=why):
        master.admit(sha, **index)


def test_a_green_merge_becomes_a_layer_over_the_released_app(master):
    sha = master.merge(**{"core/a.py": "1"})
    plan = master.admit(sha)
    assert (plan.name, plan.version, plan.base_tag) == (f"2-{sha[:12]}", "3.3.0rc11.post2", BASE)
    assert (plan.over, plan.touched) == ({"3.3.0rc11": 1}, {})


def test_only_a_newer_commit_with_a_green_full_run_and_no_stop(master):
    sha = master.merge(**{"core/a.py": "1"})
    refused(master, sha, "is not after 2", place=2)
    refused(master, sha, "publishing is stopped", hold=True)
    master.state.full_run = "failed"
    refused(master, sha, "is failed")
    master.state.full_run, master.state.released = "success", False
    refused(master, sha, "no released app can carry")


@pytest.mark.parametrize(
    "files",
    [
        {"uv.lock": "2"},
        {"desktop/runtime-sources.json": "{ }"},
        {"scripts/show_runtime_source_pin.json": "{ }"},
        {"pyproject.toml": '[project]\nrequires-python = ">=3.10"\ndependencies = ["fastapi", "new"]\n'},
        {"storage/alembic/versions/0002_x.py": 'MIGRATION_COMPATIBILITY = "breaking"\n'},
        {"storage/alembic/versions/0002_x.py": "MIGRATION_COMPATIBILITY = str('additive')\n"},
        {"storage/alembic/versions/0002_x.py": ADDS, "storage/alembic/versions/0001_a.py": ADDS + "# again\n"},
        {"storage/alembic/versions/0002_x.py": ADDS, "storage/device_pool_erase.py": "1"},
        {"storage/alembic/versions/0002_x.py": ADDS, "core/lines.py": "SQL = 'CREATE TABLE more (n)'\n"},
        {"storage/alembic/versions/0002_x.py": ADDS, "storage/compatibility.py": "SUPPORTED_EPOCHS = {1, 2}\n"},
        {"storage/compatibility.py": "SUPPORTED_EPOCHS = {1, 2}\n"},
        {"storage/migrations.py": "def run(db):\n    db.execute('CREATE TABLE late (a)')\n"},
        {"storage/migrations.py": 'def mend(db):\n    db.execute("""\n        UPDATE messages\n        SET type = 1""")\n'},
        {"storage/migration_policy.py": "MEND = 'delete from messages where type = 1'\n"},
        {"storage/alembic/env.py": "def stamp(db, t):\n    db.execute(f'insert or ignore into {t} values (1)')\n"},
        {"storage/models.py": "1"},
        {"storage/device_pool_erase.py": "1"},
        {"storage/pool.py": 'def opened(db):\n    db.execute("""CREATE TABLE IF NOT EXISTS\n        lines (n, more)""")\n'},
        {"core/lines.py": 'SQL = f"ALTER TABLE {NAME} ADD COLUMN extra"\n'},
        {"core/lines.py": "SQL = 'drop  trigger if exists t'\n"},
        {"desktop/src-tauri/src/lib.rs": "1", "core/b.py": "1"},
    ],
)
def test_what_only_a_new_app_can_carry_closes_the_road_until_the_next_one(master, files):
    master.merge(**files)
    master.consent("")
    sha = master.merge(**{"core/a.py": "1"})
    refused(master, sha, "no released app can carry")
    master.git("tag", "-d", BASE)
    master.git("tag", BASE, "HEAD~1")
    assert master.admit(sha).over == {"3.3.0rc11": 2}


def test_a_store_may_change_around_the_statements_that_shape_it(master):
    store = 'def opened(db):\n    db.execute("CREATE INDEX IF NOT EXISTS i ON t (a)")\n'
    master.merge(**{"storage/pool.py": store})
    master.git("tag", "-d", BASE)
    master.git("tag", BASE)
    later = f'"""Every start may create index i."""\nimport json\n\n\n{store}\n\ndef read(db):\n    return db.execute("SELECT 1")\n'
    assert master.admit(master.merge(**{"storage/pool.py": later})).over == {"3.3.0rc11": 2}
    refused(master, master.merge(**{"storage/pool.py": later.replace("(a)", "(a, b)")}), "no released app can carry")
    # What came and went again since the app was sealed never reached a computer.
    assert master.admit(master.merge(**{"storage/pool.py": later})).over == {"3.3.0rc11": 2}


def test_a_database_that_only_gains_something_travels_and_is_named(master):
    sha = master.merge(**{"storage/alembic/versions/0002_x.py": ADDS, "storage/models.py": "ONE = 1\nTWO = 2\n"})
    plan = master.admit(master.merge(**{"core/a.py": "1"}))
    assert (plan.over, plan.touched, plan.consents) == ({"3.3.0rc11": 1}, {"database": 2}, [])
    assert publisher.touches(["storage/alembic/versions/0002_x.py", "storage/models.py"]) == []  # Its merge needs no mark.
    master.git("tag", "-f", "gh-v3.3.0rc12", sha)  # Once an app carries it, the next layer changes nothing there.
    assert master.admit(master.merge(**{"core/a.py": "2"})).touched == {}


def test_an_app_that_does_not_know_the_kind_is_offered_no_change_of_its_database(master):
    master.merge(**{"core/program_layer.py": 'TOUCHES = ("vault", "sign-in")\n'})
    master.git("tag", "-f", BASE)
    refused(master, master.merge(**{"storage/alembic/versions/0002_x.py": ADDS}), "no released app can carry")


@pytest.mark.parametrize(
    ("statement", "lost"),
    [
        ("CREATE TABLE more (a)", []), ("ALTER TABLE lines ADD COLUMN more TEXT", []), ("DROP INDEX by_n", []),
        ("DROP INDEX one_key", ["unique index state_meta.one_key"]),
        ("DROP INDEX one_key; CREATE UNIQUE INDEX one_key ON state_meta (key) WHERE key > 'a'", ["unique index state_meta.one_key"]),
        ("UPDATE alembic_version SET version_num = '0002'", []),
        ("DROP TABLE lines", ["column lines.n", "table lines"]), ("ALTER TABLE lines DROP COLUMN old", ["column lines.old"]),
        ("DROP TRIGGER t", ["trigger t"]), ("PRAGMA user_version = 2", ["version 0"]),
        ("UPDATE state_meta SET value_json = '4'", ["state_meta 3"]),
    ],
)
def test_the_check_tells_what_a_database_gained_from_what_it_lost(tmp_path, statement, lost):
    from scripts.program_layer_check import App, gone

    path = tmp_path / ".avibe/state/vibe.sqlite"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as database:
        database.executescript(
            "CREATE TABLE lines (n INTEGER, old TEXT); CREATE INDEX by_n ON lines (n);"
            "CREATE TRIGGER t AFTER INSERT ON lines BEGIN SELECT 1; END; CREATE TABLE alembic_version (version_num);"
            "INSERT INTO alembic_version VALUES ('0001'); CREATE TABLE state_meta (key, value_json);"
            "CREATE UNIQUE INDEX one_key ON state_meta (key);"
            "INSERT INTO state_meta VALUES ('compatibility_epoch', '3');"
        )
        (before,) = App.shape(SimpleNamespace(home=tmp_path)).values()
        database.executescript(statement)
    (after,) = App.shape(SimpleNamespace(home=tmp_path)).values()
    assert before != after and set(lost) <= set(gone(before, after)) and bool(lost) == bool(gone(before, after))


@pytest.mark.parametrize("released, permitted", [("breaking", False), ("additive", True)])
def test_a_layer_is_judged_by_the_released_policy_and_not_by_its_own(tmp_path, capsys, released, permitted):
    from scripts.program_layer_check import App

    def policy(says, whose):
        return f"from types import SimpleNamespace\ndef classify_migration(path): return SimpleNamespace(permitted={says!r}, reason={whose!r})\n"

    site = tmp_path / "site"
    (site / "storage/alembic/versions").mkdir(parents=True)
    (site / "storage/migration_policy.py").write_text(policy(released, "the app's"))
    (site / "storage/__init__.py").write_text("")  # As released; else an Avibe installed beside it would judge.
    (site / "storage/alembic/versions/0001.py").write_text("")
    with zipfile.ZipFile(tmp_path / "layer.zip", "w") as layer:
        layer.writestr("storage/migration_policy.py", policy("breaking" if permitted else "additive", "the layer's"))
        layer.writestr("storage/__init__.py", "")
        layer.writestr("storage/alembic/versions/0001.py", "")
        layer.writestr("storage/alembic/versions/0002.py", "")
    app = SimpleNamespace(site=site, python=sys.executable)
    with nullcontext() if permitted else pytest.raises(SystemExit, match="not proven"):
        App.proves_additive(app, tmp_path / "layer.zip", tmp_path / "work")
    assert capsys.readouterr().out == f"{released} 0002.py the app's\n"


@pytest.mark.parametrize("path", ["storage/alembic/env.py", "storage/migrations.py", "storage/migration_policy.py", "storage/compatibility.py"])
def test_what_only_runs_the_migrations_may_change(master, path):
    there = publisher._at(BASE, path, repo=master.repo) or b""
    sha = master.merge(**{path: there.decode() + "\n\ndef run(db):\n    return db.execute('SELECT 1')\n"})
    assert master.admit(sha).over == {"3.3.0rc11": 1}


def test_elsewhere_a_statement_that_writes_rows_travels(master):
    sha = master.merge(**{"core/lines.py": "SQL = 'UPDATE messages SET type = 1'\n"})
    assert master.admit(sha).over == {"3.3.0rc11": 1}


@pytest.mark.parametrize(
    "statement",
    ["UPDATE state_meta SET value_json = '4' WHERE key = 'compatibility_epoch'", "UPDATE alembic_version SET version_num = '0002'",
     "PRAGMA user_version = 2", "CREATE INDEX late ON state_meta (key)"],
)
def test_the_check_sees_every_number_and_statement_a_program_knows_a_database_by(tmp_path, statement):
    from scripts.program_layer_check import App

    path = tmp_path / ".avibe/state/vibe.sqlite"
    path.parent.mkdir(parents=True)
    home = SimpleNamespace(home=tmp_path)
    with closing(sqlite3.connect(path)) as database:
        database.executescript(
            "CREATE TABLE state_meta (key, value_json); CREATE TABLE alembic_version (version_num);"
            "INSERT INTO state_meta VALUES ('compatibility_epoch', '3'), ('other', '1'); INSERT INTO alembic_version VALUES ('0001');"
        )
        before = App.shape(home)
        database.executescript("UPDATE state_meta SET value_json = '2' WHERE key = 'other'")
        assert App.shape(home) == before
        database.executescript(statement)
    assert App.shape(home) != before


def test_the_shell_alone_does_not_close_it(master):
    master.merge(**{"desktop/src-tauri/src/lib.rs": "1"})
    assert master.admit(master.merge(**{"core/a.py": "1"})).over == {"3.3.0rc11": 1}


@pytest.mark.parametrize(
    ("path", "text", "kind"),
    [
        ("vibe/remote_access.py", "1", "sign-in"),
        ("storage/vault_service.py", "1", "vault"),
        (f"{PAGE}.ts", "1", "vault"),
        ("config/v2_config.py", "1", None),
    ],
)
def test_what_needs_a_persons_yes_waits_for_it(master, path, text, kind):
    touching = master.merge(**{path: text})
    later = master.merge(**{"core/a.py": "1"})
    refused(master, later, f"touches {kind or 'settings'} and carries no consent")
    late = "2026-12-31T11:00:00Z"
    for wrong in (
        {"body": f"program-layer consent {touching[::-1]} somebody 1"},
        {"body": f"program-layer consent {touching[::-1]}"},
        {"updated_at": late},
        {"created_at": late, "updated_at": late},
        {"user": {"id": 1}, "author_association": "MEMBER"},
        {"user": None},
    ):
        master.consent(touching, **wrong)
        refused(master, later, "carries no consent")
    master.consent(later)
    refused(master, later, "carries no consent")  # The yes was for another commit.
    master.consent(touching)
    plan = master.admit(later)
    assert plan.touched == ({kind: 2} if kind else {})
    assert plan.consents == [{"pull": 7, "head": touching[::-1], "by": "steward 2"}]
    master.consent(touching, body=f"program-layer consent {touching[::-1]} deputy 1 steward 2")
    assert master.admit(later).consents[0]["by"] == "deputy 1 steward 2"


def test_a_yes_is_asked_for_once_and_the_layer_after_still_says_what_is_in_it(master):
    touching = master.merge(**{"vibe/remote_access.py": "1"})
    later = master.merge(**{"core/a.py": "1"})
    plan = master.admit(later, place=2)  # The layer before this one was signed with that yes.
    assert (plan.touched, touching != later) == ({"sign-in": 2}, True)


def test_what_an_app_brought_without_a_yes_reaches_no_older_app_by_a_layer(master):
    master.merge(**{"storage/vault_service.py": "1"})
    master.git("tag", "gh-v3.3.0rc12")
    later = master.merge(**{"core/a.py": "1"})
    plan = master.admit(later)
    assert (plan.version, plan.over, plan.base_tag) == ("3.3.0rc12.post3", {"3.3.0rc12": 2}, "gh-v3.3.0rc12")
    assert (plan.touched, plan.consents) == ({}, [])
    # Until the new app is out the layer would lie over the one before, and there the yes is missing.
    master.state.unpublished = "3.3.0rc12"
    refused(master, later, "touches vault and carries no consent")
    # What closes the road over the newest app is not led around it over an older one.
    master.state.unpublished = None
    master.merge(**{"storage/models.py": "1"})
    master.git("tag", "gh-v3.3.0rc13")
    refused(master, master.merge(**{"storage/models.py": "# empty\n"}), "no released app can carry")


def test_the_kinds_by_path():
    assert publisher.touches([f"{PAGE}.test.ts", "core/a.py", "docs/vault.md", "tests/test_vault.py"]) == []
    for path in (
        "storage/device_registry.py", "storage/known_devices.py", "storage/device_guard.py", "storage/device_account_signout.py",
        "vibe/instance_address.py", "vibe/account_session_revoke.py", "vibe/personal_claims.py", "vibe/personal_claim_client.py",
        "vibe/binding_reset.py", "vibe/binding_admission.py", "vibe/system_secrets.py", "vibe/remote_access.py",
        "storage/remote_access_authorization_service.py",
    ):
        assert publisher.touches([path]) == ["sign-in"], path
    assert publisher.touches(["vibe/ui_server.py", "storage/device_registry_view.py", "vibe/binding_health.py"]) == []
    assert publisher.touches(["vibe/direct_ingress.py", "storage/migrations.py", "core/avault_verification.py"]) == ["vault", "sign-in"]


# ----- the files ---------------------------------------------------------------


def wheel(path, version, *, stamp=None, **changes):
    folder = f"avibe_os-{version}.dist-info"
    files = {
        "vibe/__init__.py": "WHO = 'layer'\n", "vibe/service_main.py": "SERVICE = 1\n", "core/__init__.py": "",
        "vibe/builtin_skills_source/a/SKILL.md": "a", "storage/compatibility.py": STAMP.format(stamp),
        "vibe/_version.py": "import evil\n", "vibe/show_runtime_manifest.json": f'{{"of": "{version}"}}',
        "vibe/ui/dist/index.html": "<page>", f"{folder}/METADATA": METADATA.format(version), f"{folder}/WHEEL": "w",
        f"{folder}/entry_points.txt": "e", f"{folder}/RECORD": "r", **changes,
    }
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in files.items():
            if text is not None:
                archive.writestr(name, text)
    return path


@pytest.fixture
def parts(master, tmp_path):
    plan = master.admit(master.merge(**{"docs/a.md": "1"}))
    base = wheel(tmp_path / "avibe_os-3.3.0rc11-py3-none-any.whl", "3.3.0rc11", stamp=4)
    lay_out = publisher.layer_files
    files = lambda **changes: lay_out(plan, wheel(tmp_path / "built.whl", "3.0.99rc1", **changes), base, repo=master.repo)  # noqa: E731
    return SimpleNamespace(plan=plan, files=files)


def test_a_layer_is_the_tested_wheel_with_the_released_apps_stamps(parts):
    files = parts.files()
    assert files["storage/compatibility.py"].decode() == STAMP.format(4)
    assert files["vibe/show_runtime_manifest.json"] == b'{"of": "3.3.0rc11"}'
    assert files["avibe_os-3.3.0rc11.post2.dist-info/METADATA"].decode() == METADATA.format("3.3.0rc11.post2")
    assert files["vibe/ui/dist/index.html"] == b"<page>"
    assert not any("3.0.99" in name or name.endswith("RECORD") for name in files)
    scope: dict = {}
    exec(files["vibe/_version.py"], scope)  # noqa: S102 - this text is the publisher's own
    assert scope["__version__"] == "3.3.0rc11.post2"


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"vibe/__init__.py": "WHO = 'somebody'\n"}, "is not what Git holds"),
        ({"storage/compatibility.py": STAMP.format(None) + "import evil\n"}, "is not what Git holds"),
        ({"vibe/extra.py": "1"}, "has no place in Git"),
        ({"json.py": "1"}, "not part of the program"),
        ({"requests/__init__.py": "1"}, "not part of the program"),
        ({"vibe/ui/dist/a.node": b"\x7fELF"}, "native code"),
        ({"vibe/ui/dist/a.pyc": "1"}, "native code or runs by itself"),
        ({"vibe/ui/dist/index.html": None}, "not whole"),
    ],
)
def test_nothing_is_signed_that_is_not_this_commits(parts, changes, why):
    with pytest.raises(publisher.LayerError, match=why):
        parts.files(**changes)


# ----- from the signer to a computer --------------------------------------------


class Bucket:
    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def read(self, name):
        return (self.objects[name], hashlib.sha256(self.objects[name]).hexdigest()) if name in self.objects else None

    def write(self, name, body, *, etag, cache, content_type="application/json"):
        now = self.read(name)
        assert etag == (now[1] if now else None)
        self.objects[name] = body


@pytest.fixture
def signer(master, parts, tmp_path, monkeypatch):
    """`main` as the workflow calls it, with a throwaway key where avault would be."""

    key, bucket, run = [Key("layer-1")], Bucket(), {"number": 0}
    seal = tmp_path / "seal"
    seal.mkdir()
    (seal / "keys.json").write_bytes(master.root.seal("keys", {"version": 1, "keys": [key[0].entry()]}))

    class Throwaway:
        def __enter__(self):
            return lambda digest: key[0].sign(digest).hex()

        def __exit__(self, *_):
            return None

    monkeypatch.setattr(publisher, "SEAL", seal)
    monkeypatch.setattr(publisher, "signer", lambda avault, bundle: Throwaway())
    monkeypatch.setattr(publisher, "admit", lambda sha, *, api, index: master.admit(sha, **index))
    monkeypatch.setattr(publisher, "_api", lambda: None)
    monkeypatch.setattr(publisher, "fetch_public", lambda name: bucket.objects.get(name))
    monkeypatch.setattr(publisher, "layer_files", lambda plan, built, base: parts.files())
    monkeypatch.setenv("GITHUB_REPOSITORY", publisher.REPOSITORY)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/master")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(publisher.asdict(parts.plan)))

    def signed(*arguments):
        run["number"] += 1
        monkeypatch.setenv("GITHUB_RUN_NUMBER", str(run["number"]))
        monkeypatch.setenv("PROGRAM_LAYER_SIGNING_BUNDLE", json.dumps({"key_id": key[0].key_id, "envelope": {}, "import": {}}))
        output = tmp_path / f"signed-{run['number']}"
        extra = []
        if arguments[0] == "sign":
            parts_of_it = ["--plan", str(plan), "--wheel", "w", "--base-wheel", "b"]
            checked = tmp_path / "checked.zip"
            assert publisher.main(["assemble", *parts_of_it, "--output", str(checked)]) == 0
            extra = [*parts_of_it, *(() if "--checked" in arguments else ("--checked", hashlib.sha256(checked.read_bytes()).hexdigest()))]
        assert publisher.main([*arguments, *extra, "--avault", "a", "--output", str(output)]) == 0
        return output

    def publish(output):
        publisher.publish(output, mirror=bucket, keys_raw=(seal / "keys.json").read_bytes(), public=bucket.objects.get, sleep=lambda _: None)

    def replace_key():
        key[0] = Key("layer-2")
        (seal / "keys.json").write_bytes(master.root.seal("keys", {"version": 2, "keys": [key[0].entry()]}))

    return SimpleNamespace(signed=signed, publish=publish, bucket=bucket, plan=parts.plan, replace_key=replace_key)


def index_of(signer):
    return json.loads(base64.b64decode(json.loads(signer.bucket.objects["index.json"])["payload"]))


@needs_312
def test_what_is_signed_and_published_is_what_a_computer_installs(signer, channel, master):  # noqa: F811
    with pytest.raises(publisher.LayerError, match="stopped"):
        signer.signed("sign")  # Without an index nobody has said that it may begin.
    signer.publish(signer.signed("control", "--action", "resume"))
    signer.publish(signer.signed("sign"))

    roots = json.dumps({"schema_version": 1, "roots": [master.root.entry()]})
    (channel.site / "_avibe_program_layer_roots.json").write_text(roots)

    def fetch(url, _limit):
        return signer.bucket.objects[url.split("/program/", 1)[1]]

    layers = ProgramLayers(channel.loader, fetch=fetch, download=lambda url, target, **_: target.write_bytes(fetch(url, None)))
    layers.refresh()
    assert layers.install_offered() == signer.plan.name
    assert layers.ready() == {"name": signer.plan.name, "version": "3.3.0rc11.post2", "touches": [], "changes": 1}
    installed = channel.home / "layers" / signer.plan.name
    assert (installed / "vibe/__pycache__/__init__.cpython-312.pyc").is_file()

    signer.publish(signer.signed("control", "--action", "withdraw", "--name", signer.plan.name))
    layers.refresh()
    channel.running(signer.plan.name)
    assert (layers.ready(), layers.must_leave()) == (None, "withdrawn")


@needs_312
def test_a_rehearsed_layer_is_signed_and_nobody_is_offered_it(signer, capsys):
    signer.publish(signer.signed("control", "--action", "rehearse"))
    before = dict(signer.bucket.objects)
    rehearsed = signer.signed("sign")
    signer.publish(rehearsed)
    assert signer.bucket.objects == before and "Rehearsal" in capsys.readouterr().out
    assert json.loads(base64.b64decode(json.loads((rehearsed / "index.json").read_bytes())["payload"]))["layer"]["name"] == signer.plan.name
    signer.publish(signer.signed("control", "--action", "resume"))
    signer.publish(signer.signed("sign"))
    assert index_of(signer)["layer"]["name"] == signer.plan.name


@needs_312
def test_only_the_archive_that_was_checked_is_signed(signer):
    signer.publish(signer.signed("control", "--action", "resume"))
    with pytest.raises(publisher.LayerError, match="not the archive that was checked"):
        signer.signed("sign", "--checked", "0" * 64)


@needs_312
def test_a_persons_word_overtakes_a_layer_and_no_layer_overtakes_it(signer):
    signer.publish(signer.signed("control", "--action", "resume"))
    layer = signer.signed("sign")
    stop = signer.signed("control", "--action", "stop")
    signer.publish(stop)
    with pytest.raises(publisher.LayerError, match="already published"):
        signer.publish(layer)
    assert (index_of(signer)["hold"], index_of(signer)["layer"]) == (True, None)

    signer.publish(signer.signed("control", "--action", "resume"))
    layer, stop = signer.signed("sign"), signer.signed("control", "--action", "stop")
    signer.publish(layer)  # It lands between the stop's signature and its publication.
    signer.publish(stop)
    assert index_of(signer)["layer"] is None
    with pytest.raises(publisher.LayerError, match="stopped"):
        signer.signed("sign")


@needs_312
def test_a_persons_word_is_written_although_a_layer_wins_the_race_for_the_index(signer, monkeypatch):
    signer.publish(signer.signed("control", "--action", "resume"))
    layer, word = signer.signed("sign"), signer.signed("control", "--action", "withdraw", "--name", signer.plan.name)
    write = signer.bucket.write

    def race(name, body, **about):
        if name == "index.json":
            monkeypatch.setattr(signer.bucket, "write", write)
            signer.publish(layer)  # Between this word's read of the index and its write.
            raise publisher.LayerError("index.json was not written: it changed since it was read")
        write(name, body, **about)

    monkeypatch.setattr(signer.bucket, "write", race)
    signer.publish(word)
    assert (index_of(signer)["layer"], index_of(signer)["withdrawn"]) == (None, [signer.plan.name])


@needs_312
def test_a_layer_that_loses_the_race_for_the_index_is_not_written_over_the_winner(signer, monkeypatch):
    signer.publish(signer.signed("control", "--action", "resume"))
    layer, word = signer.signed("sign"), signer.signed("control", "--action", "stop")
    write = signer.bucket.write

    def race(name, body, **about):
        if name == "index.json":
            monkeypatch.setattr(signer.bucket, "write", write)
            signer.publish(word)
            raise publisher.LayerError("index.json was not written: it changed since it was read")
        write(name, body, **about)

    monkeypatch.setattr(signer.bucket, "write", race)
    with pytest.raises(publisher.LayerError, match="already published"):
        signer.publish(layer)
    assert index_of(signer)["hold"] is True


@needs_312
def test_a_mirror_that_keeps_refusing_ends_the_run(signer, monkeypatch):
    signer.publish(signer.signed("control", "--action", "resume"))
    word, asked = signer.signed("control", "--action", "stop"), []

    def refuse(name, _body, **_about):
        asked.append(name)
        raise publisher.LayerError("index.json was not written")

    monkeypatch.setattr(signer.bucket, "write", refuse)
    with pytest.raises(publisher.LayerError, match="was not written"):
        signer.publish(word)
    assert asked == ["index.json"] * publisher.INDEX_ATTEMPTS


@needs_312
def test_an_index_made_from_an_older_one_is_not_written_and_a_withdrawal_is_never_forgotten(signer):
    signer.publish(signer.signed("control", "--action", "resume"))
    first, second = signer.signed("sign"), signer.signed("sign")
    signer.publish(first)
    with pytest.raises(publisher.LayerError, match="changed since this layer was signed"):
        signer.publish(second)
    early = signer.signed("control", "--action", "stop")
    signer.publish(signer.signed("control", "--action", "withdraw", "--name", signer.plan.name))
    with pytest.raises(publisher.LayerError, match="already published"):
        signer.publish(early)
    assert index_of(signer)["withdrawn"] == [signer.plan.name]
    signer.publish(signer.signed("control", "--action", "resume"))
    assert index_of(signer)["withdrawn"] == [signer.plan.name]


@needs_312
def test_after_a_key_was_thrown_out_a_persons_resume_begins_again_with_the_withdrawals_kept(signer):
    signer.publish(signer.signed("control", "--action", "resume"))
    signer.publish(signer.signed("control", "--action", "withdraw", "--name", "1-0123456789ab"))
    signer.publish(signer.signed("control", "--action", "resume"))
    signer.replace_key()
    with pytest.raises(publisher.LayerError, match="publishing is stopped"):
        signer.signed("sign")
    signer.publish(signer.signed("control", "--action", "resume"))
    signer.publish(signer.signed("sign"))
    index = index_of(signer)
    assert (index["layer"]["name"], index["withdrawn"], index["hold"]) == (signer.plan.name, ["1-0123456789ab"], False)


def test_an_index_nobody_can_read_stops_publishing_until_a_person_resumes():
    assert publisher.current_index({}, b"not an index") == publisher.current_index({}, None)


def test_an_older_word_of_the_root_never_replaces_a_newer_one(master, tmp_path):
    bucket, key = Bucket(), Key("layer-1")
    say = lambda version: master.root.seal("keys", {"version": version, "keys": [key.entry()]})  # noqa: E731
    publisher.publish(tmp_path, mirror=bucket, keys_raw=say(2))
    with pytest.raises(publisher.LayerError, match="newer word"):
        publisher.publish(tmp_path, mirror=bucket, keys_raw=say(1))
    with pytest.raises(publisher.LayerError, match="does not match|does not accept"):
        publisher.publish(tmp_path, mirror=bucket, keys_raw=Key("root-2026").seal("keys", {"version": 3, "keys": []}))


def test_the_root_signs_the_list_itself_and_the_statement_is_checked_before_it_is_written(master, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(publisher, "SEAL", tmp_path)
    key = Key("layer-2").entry()
    words = ["keys", "--version", "2", "--key", f"layer-2={key['public_key']}", "--root", "root-2026"]
    with pytest.raises(SystemExit):
        publisher.main(words)
    capsys.readouterr()
    assert publisher.main([*words, "--to-sign", str(tmp_path / "list")]) == 0
    content = (tmp_path / "list").read_bytes()
    assert content.startswith(b"avibe:program-layer:keys:v1\n") and key["public_key"].encode() in content
    digest = bytes.fromhex(capsys.readouterr().out.strip())
    assert digest == hashlib.sha256(content).digest()
    with pytest.raises(publisher.LayerError):
        publisher.main([*words, "--signature", Key("root-2026").sign(digest).hex()])
    assert not (tmp_path / "keys.json").exists()
    assert publisher.main([*words, "--signature", master.root.sign(digest).hex()]) == 0
    assert publisher.layer_keys()[1] == {"layer-2": key["public_key"]}


def test_without_a_root_key_every_run_ends_at_admit(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(publisher, "_roots", dict)
    monkeypatch.setenv("GITHUB_REPOSITORY", publisher.REPOSITORY)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/master")
    assert publisher.main(["admit", "--sha", "0" * 40, "--plan", str(tmp_path / "plan.json")]) == 0
    assert "uncommissioned" in capsys.readouterr().out
    assert not (tmp_path / "plan.json").exists()


def test_the_archive_is_the_same_bytes_every_time():
    files = {"b": b"2", "a": b"1"}
    assert publisher.archive(files) == publisher.archive(dict(reversed(files.items())))
    assert zipfile.ZipFile(io.BytesIO(publisher.archive(files))).namelist() == ["a", "b"]


def test_the_workflow_takes_what_a_job_made_by_its_id_and_gives_the_key_to_the_signer_alone():
    import yaml

    text = (publisher.ROOT / ".github/workflows/program-layer.yml").read_text()
    jobs = yaml.safe_load(text)["jobs"]
    taken = [step["with"] for job in jobs.values() for step in job["steps"] if "download-artifact" in step.get("uses", "")]
    # An attempt that runs only the failed jobs again has another number than the job that made the files.
    assert len(taken) == 3 and all("name" not in given and "outputs." in given["artifact-ids"] for given in taken)
    holders = {name for name, job in jobs.items() if "SIGNING_BUNDLE" in json.dumps(job)}
    assert holders == {"sign", "control"}
    assert {jobs[name]["environment"] for name in holders} == {"program-layer-signer"}
    assert not any("secrets." in json.dumps(jobs[name]) for name in ("admit", "check"))
    assert "program_layer_check" not in json.dumps([jobs[name] for name in holders])  # What runs the layer.


def test_the_root_key_of_this_checkout_signed_its_list_of_layer_keys():
    assert publisher.layer_keys()[1]
    envelope = json.loads((publisher.SEAL / "keys.json").read_bytes())
    envelope["signature"] = envelope["signature"][:-2] + ("01" if envelope["signature"].endswith("00") else "00")
    with pytest.raises(publisher.LayerError):
        publisher.layer_keys(json.dumps(envelope).encode())
