"""The one-predecessor harness must not select a convenient tag or hide data loss.

Source-fixture smoke below validates the probe itself, NOT a released binary and
NOT no-copy activation. The real wheel check runs separately in CI/publishing.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import sys

import pytest

from scripts import sqlite_predecessor_contract as contract
from alembic.script import ScriptDirectory
from storage import migrations

pytestmark = pytest.mark.no_sqlite_template


@pytest.fixture(autouse=True)
def isolate_ci_summary(monkeypatch):
    # A deliberately incompatible test wheel must never warn in a real job summary.
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def _release(tag, at, **kwargs):
    return {"tag_name": tag, "published_at": at, "draft": False, **kwargs}


def test_selects_immediately_previous_publication_including_same_graph_rcs(monkeypatch):
    releases = [
        _release("v9.0.0", "2026-10-01T00:00:00Z"),
        _release("gh-v3.2.5rc19", "2026-11-08T01:00:00Z"),
        _release("gh-v3.2.5rc20", "2026-11-08T02:00:00Z"),
        _release("gh-v3.2.5rc21", "2026-11-08T03:00:00Z", draft=True),
        # Managed-runtime releases share the repository but carry no Avibe wheel.
        _release("model-hub-engine-v8.0.63-1", "2026-11-10T04:24:07Z"),
        _release("git-runtime-v2.55.0-1", "2026-11-10T05:00:00Z"),
    ]
    monkeypatch.setattr(contract, "_run", lambda *args: json.dumps([releases[:2], releases[2:]]))
    assert contract.previous_release("test/repo")["tag_name"] == "gh-v3.2.5rc20"
    assert contract.previous_release("test/repo", release_tag="gh-v3.2.5rc25")["tag_name"] == "gh-v3.2.5rc20"
    assert contract.previous_release("test/repo", release_tag="gh-v3.2.5rc20")["tag_name"] == "gh-v3.2.5rc19"
    with pytest.raises(RuntimeError, match="No published predecessor"):
        contract.previous_release("test/repo", release_tag="v9.0.0")


def test_probe_environment_has_no_caller_credentials_routing_or_real_home(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "fixture-token-not-a-credential")
    monkeypatch.setenv("AVIBE_SESSION_ID", "do-not-inherit")
    monkeypatch.setenv("PYTHONPATH", "/do-not-import")
    env = contract._probe_env(tmp_path)
    assert not {"GH_TOKEN", "AVIBE_SESSION_ID", "PYTHONPATH"}.intersection(env)
    for key in ("HOME", "AVIBE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "TMPDIR"):
        assert Path(env[key]).is_relative_to(tmp_path)
        assert Path(env[key]).is_dir()


def test_fresh_probe_prepares_the_installed_release_target(tmp_path):
    from alembic.script import ScriptDirectory
    from core import device_channel_release
    from storage.device_migration_target import device_boundary
    from storage.migrations import alembic_config

    db = tmp_path / 'state' / 'vibe.sqlite'
    graph = ScriptDirectory.from_config(alembic_config(db))
    cut = device_boundary(graph)
    contract.run_probe(Path(sys.executable), 'prepare-head', tmp_path, current=True)
    target = graph.get_current_head() if device_channel_release.SHIPS_V1 else cut.down_revision
    with sqlite3.connect(db.as_uri() + '?mode=ro', uri=True) as conn:
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(target,)]
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        for table in ('system_schedule_operations', 'system_schedule_attempts'):
            assert (table in names) is not device_channel_release.SHIPS_V1
            assert ('device_sealed_' + table in names) is device_channel_release.SHIPS_V1


def test_activation_fills_both_literals_independently_or_changes_neither(tmp_path, monkeypatch):
    path = tmp_path / "storage" / "compatibility.py"
    path.parent.mkdir()
    names = ("VERIFIED_PREDECESSOR_EPOCH", "VERIFIED_COMPACT_WRITER_EPOCH")
    lines = [f"{name}: int | None = 3\n" for name in names]
    path.write_text("".join(lines) + "other = 7\n")
    monkeypatch.setattr(contract, "ROOT", tmp_path)
    for proofs in ((3, 3), (None, 3), (2, None), (None, None)):
        contract.activate_build(contract.BuildCapabilities(*proofs))
        loaded = runpy.run_path(str(path))
        assert tuple(loaded[name] for name in names) == proofs
        assert loaded["other"] == 7
    for index in (0, 1):
        for copies in (0, 2):
            malformed = lines[1 - index] + copies * lines[index]
            path.write_text(malformed)
            with pytest.raises(RuntimeError, match=f"Missing/ambiguous.*{names[index]}"):
                contract.activate_build(contract.BuildCapabilities(None, None))
            assert path.read_text() == malformed


def test_projection_contract_ignores_presentation_copy_but_not_identity_or_outcome():
    step = {"id": "tool:response:call", "name": "read", "arguments": {"path": "/work/a"}, "status": "completed", "text": "read"}
    group = {"id": step["id"], "steps": 1, "status": "done", "rows": [{**step, "kind": "tool_call"}]}
    before = contract._projection_facts([step], {"groups": [group]}, [group], [], [])
    restyled = {**step, "text": "Read", "new_display_field": "compatible"}
    restyled_group = {**group, "new_group_field": "compatible", "rows": [{**restyled, "kind": "tool_call"}]}
    assert contract._projection_facts([restyled], {"groups": [restyled_group]}, [restyled_group], [], []) == before
    assert contract._projection_facts([{**restyled, "status": "unknown"}], {"groups": [group]}, [group], [], []) != before
    assert contract._projection_facts([], {"groups": [group]}, [group], [], []) != before


def test_held_epoch3_fixture_cannot_certify_an_older_parent(tmp_path, monkeypatch):
    from alembic.script import ScriptDirectory
    from storage import importer, migrations
    from storage.device_migration_target import device_boundary

    # _probe imports importer, which binds run_migrations by name. Load that
    # consumer before patching so a cold test process cannot retain the stub.
    assert importer.run_migrations is migrations.run_migrations
    home = tmp_path / 'held'
    db = home / 'state' / 'vibe.sqlite'
    graph = ScriptDirectory.from_config(migrations.alembic_config(db))
    parent = device_boundary(graph).down_revision
    old = graph.get_revision(parent).down_revision
    migrations.run_migrations(db, revision=old)
    contract._require_position(db, old, 3)
    # Preparation returned without advancing the real older schema. The
    # candidate must not hand this file to the released reader as parent proof.
    monkeypatch.setattr(migrations, 'run_migrations', lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match=f'Expected fixture at {parent} epoch 3'):
        contract._probe('epoch3-prepare', home)


def test_refusal_control_cannot_activate_a_build():
    with pytest.raises(SystemExit, match="2"):
        contract.main(["--require-refusal", "--activate"])


def test_disabling_compact_writes_is_not_a_passing_head_refusal(tmp_path, monkeypatch):
    # The migration fixture was admitted at 3. A compact failure could clear
    # both build literals, but cannot satisfy the negative floor control.
    python = tmp_path / "venv/bin/python"
    identity = {"version": "fixture", "storage": str(python.parent.parent / "storage"), "supported_epochs": [3]}
    monkeypatch.setattr(contract, "run_probe", lambda *_args: identity)
    monkeypatch.setattr(contract, "_verify_migration", lambda *_args: 3)
    monkeypatch.setattr(contract, "_verify_compact_writers", lambda *_args: None)
    with pytest.raises(RuntimeError, match="unexpectedly admitted"):
        contract.verify_predecessor(python, tmp_path, expected_version="fixture", require_refusal=True)


def test_wrong_previous_binary_is_rejected_before_any_store_write(tmp_path, monkeypatch):
    monkeypatch.setattr(contract, "run_probe", lambda *args: {"version": "wrong", "storage": str(tmp_path / "storage.py")})
    with pytest.raises(RuntimeError, match="wrong predecessor"):
        contract.verify_predecessor(tmp_path / "venv/bin/python", tmp_path, expected_version="3.2.5rc18")
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("loss", [None, "replacement", "json", "projection", "cache", "vault", "catalog", "missing-catalog", "bad-output"])
def test_source_fixture_exercises_probe_and_detects_reader_write_loss(tmp_path, monkeypatch, capsys, loss):
    real_probe = contract.run_probe
    summary = tmp_path / "job-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    def source_fixture(python, action, home, *, current=False):
        result = real_probe(Path(sys.executable), action, home, current=True)
        if action == "epoch3-read" and loss == "bad-output":
            # Even a clean subprocess exit is not a defined reader verdict.
            return {**result, "verdict": "unknown", "version": "source-fixture"}
        if current and action == "epoch3-seed" and loss in {"cache", "vault", "catalog", "missing-catalog"}:
            with sqlite3.connect(home / "state/vibe.sqlite") as conn:
                if loss == "cache":
                    conn.execute("DELETE FROM session_cache_state")
                elif loss == "vault":
                    conn.execute("DELETE FROM vault_audit_access_snapshots")
                elif loss == "missing-catalog":
                    conn.execute("DELETE FROM skill_catalogs")
                else:
                    conn.execute("UPDATE agent_events SET content_json='{}' WHERE event_type='skill.catalog_result'")
        if current and action == "projection-seed" and loss == "projection":
            with sqlite3.connect(home / "state/vibe.sqlite") as conn:
                conn.execute("UPDATE messages SET metadata_json=json_set(metadata_json, '$.tool_projection.version', 99) "
                             "WHERE json_extract(metadata_json, '$.tool_projection.version')=1")
        if not current:
            # Name this explicitly as a source fixture, never a published result.
            result["version"] = "source-fixture"
        if not current and action == "exercise" and loss in {"replacement", "json"}:
            with sqlite3.connect(home / "state/vibe.sqlite") as conn:
                if conn.execute("SELECT version_num FROM alembic_version").fetchone() == (contract.FUTURE_REVISION,):
                    if loss == "replacement":
                        columns = [row[1] for row in conn.execute("PRAGMA table_info(scope_settings)")
                                   if not row[1].startswith("reader_contract_")]
                        columns_sql = ", ".join(f'"{name}"' for name in columns)
                        conn.execute(f"INSERT OR REPLACE INTO scope_settings ({columns_sql}) SELECT {columns_sql} FROM scope_settings")
                    else:
                        key, payload = conn.execute("SELECT record_key, payload_json FROM runtime_records WHERE record_type='active_poll'").fetchone()
                        value = json.loads(payload)
                        value.pop("reader_contract_extra")
                        conn.execute("UPDATE runtime_records SET payload_json=? WHERE record_key=?", (json.dumps(value), key))
        return result

    monkeypatch.setattr(contract, "run_probe", source_fixture)
    # This fixture's identity check names its actual source root; no published
    # wheel/version is impersonated, and activate_build is never invoked.
    fixture_python = contract.ROOT / "bin/python"
    if loss in {"replacement", "json"}:
        with pytest.raises((AssertionError, RuntimeError), match="lost new values|verify probe failed"):
            contract.verify_predecessor(fixture_python, tmp_path, expected_version="source-fixture")
    elif loss in {"missing-catalog", "bad-output"}:
        # A product exception (even one caused by corrupted fixture data) or
        # malformed result must stop verification. Neither is a reader verdict.
        with pytest.raises(RuntimeError, match="CatalogReferenceError|Unexpected epoch3-read probe result"):
            contract.verify_predecessor(fixture_python, tmp_path, expected_version="source-fixture")
        assert not summary.exists()
    else:
        proofs = contract.verify_predecessor(fixture_python, tmp_path, expected_version="source-fixture")
        assert proofs == ((4, 3) if loss is None else (None, None))
        if loss is not None:
            failed_action = "projection-read" if loss == "projection" else "epoch3-read"
            reason = f"Released SQLite reader failed {failed_action} ({loss}); withholding both"
            assert f"WARNING: {reason}" in capsys.readouterr().err
            assert reason in summary.read_text()


def test_source_fixture_proves_trace_only_reader_refusal_is_not_a_capability_pass(tmp_path, monkeypatch):
    real_probe = contract.run_probe

    def unsupported_reader(python, action, home, *, current=False):
        if not current and action == "open":
            db = home / "state/vibe.sqlite"
            head = ScriptDirectory.from_config(migrations.alembic_config(db)).get_current_head()
            contract._require_position(db, head, 4)
            return {"refused": True}
        result = real_probe(Path(sys.executable), action, home, current=True)
        if action == "identity":
            result.update(version="source-fixture", supported_epochs=[])
        return result

    monkeypatch.setattr(contract, "run_probe", unsupported_reader)
    assert contract.verify_predecessor(contract.ROOT / "bin/python", tmp_path, expected_version="source-fixture") == (None, None)


@pytest.mark.parametrize("case", ["passing-reader", "cache-loss", "deferred-head", "admitted-head-pass", "admitted-head-cache-loss"])
def test_newer_graph_distinguishes_head_refusal_from_epoch3_writer_proof(tmp_path, monkeypatch, case):
    # Preserve the installed service cut. The extra revision changes the
    # head without changing the cut epoch; an epoch-3-only predecessor
    # must still refuse it independently of the held-parent writer proof.
    from alembic.script import ScriptDirectory
    from storage import compatibility, migrations
    from storage.device_migration_target import device_boundary

    installed = ScriptDirectory.from_config(migrations.alembic_config())
    cut = device_boundary(installed)
    assert cut is not None
    previous_head = installed.get_current_head()
    graph = tmp_path / "candidate-graph"
    shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns("__pycache__"))
    (graph / "versions" / "fixture_successor.py").write_text(
        'from alembic import op\n'
        f'revision = "20991130_9001"\ndown_revision = "{previous_head}"\n'
        'MIGRATION_COMPATIBILITY = "additive"\n'
        'def upgrade():\n    op.execute("CREATE TABLE fixture_successor (value INTEGER)")\n'
    )
    installed_dir = migrations.alembic_dir()
    monkeypatch.setattr(migrations, "alembic_dir", lambda: graph)
    fixture_epochs = frozenset({1, 2, 3, 4})
    monkeypatch.setattr(compatibility, "SUPPORTED_COMPATIBILITY_EPOCHS", fixture_epochs)
    monkeypatch.setattr(compatibility, "supported_reader_epochs", lambda: fixture_epochs)
    assert ScriptDirectory.from_config(migrations.alembic_config()).get_heads() == ['20991130_9001']

    admitted_head = case.startswith("admitted-head-")

    def source_fixture(python, action, home, *, current=False):
        with monkeypatch.context() as env:
            # This is a source-fixture control, not a released-wheel verdict.
            # The narrow reader must actually refuse the newer epoch on open;
            # changing just its reported identity would make the test circular.
            if not current and not admitted_head:
                from core import device_channel_release
                # Model the reader's graph policy as well as its epoch set: the
                # real epoch-3 binary cannot create an epoch-4 main on seed.
                env.setattr(device_channel_release, 'SHIPS_V1', False)
                reader_epochs = frozenset({1, 2, 3})
                env.setattr(migrations, 'alembic_dir', lambda: installed_dir)
                env.setattr(compatibility, 'SUPPORTED_COMPATIBILITY_EPOCHS', reader_epochs)
                env.setattr(compatibility, 'supported_reader_epochs', lambda: reader_epochs)
            for key, value in contract._probe_env(home, tmpdir=os.environ.get('TMPDIR')).items():
                env.setenv(key, value)
            result = contract._probe(action, home)
        if current and action == "epoch3-seed" and case.endswith("cache-loss"):
            with sqlite3.connect(home / "state/vibe.sqlite") as conn:
                conn.execute("DELETE FROM session_cache_state")
        if not current:
            result.update(version="source-fixture")
        return result

    monkeypatch.setattr(contract, "run_probe", source_fixture)
    home = tmp_path / "fixtures"
    if case == "deferred-head":
        # Deliberately stop both preparation calls at the preceding installed
        # head. Returning normally must not pass the independent stamp check.
        from storage import importer
        original = migrations.run_migrations

        def stop_at_previous(db, **kwargs):
            return original(db, **{**kwargs, 'revision': previous_head})

        monkeypatch.setattr(importer, 'run_migrations', stop_at_previous)
        monkeypatch.setattr(migrations, 'run_migrations', stop_at_previous)
        with pytest.raises(RuntimeError, match="Expected fixture at 20991130_9001 epoch 4"):
            contract.verify_predecessor(contract.ROOT / "bin/python", home, expected_version="source-fixture")
        return
    expected = {"passing-reader": (None, 3), "admitted-head-pass": (4, 3)}.get(case, (None, None))
    assert contract.verify_predecessor(contract.ROOT / "bin/python", home, expected_version="source-fixture") == expected
    if not admitted_head:
        contract._require_position(home / "state/vibe.sqlite", "20991130_9001", 4)
