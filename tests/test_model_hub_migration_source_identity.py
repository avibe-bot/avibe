"""Takeover identity is a credential target, not a file path or placement."""

import asyncio
import json

import pytest

from config.v2_config import (
    ModelHubBackendModelConfig,
    ModelHubModelConfig,
    ModelHubRouteConfig,
    ModelHubRouteHopConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
)
from core.handlers.model_hub.migration import scan_native_configs
from core.handlers.model_hub.migration_files import plan_native_cleanup
from core.handlers.model_hub.migration_journal import NativeFileEdit, TakeoverStateError
from core.handlers.model_hub.service import ModelHubError
from tests.scenarios.model_hub.test_model_hub_migration_scenarios import (
    _isolate_native_home,
    _service,
    _validate_scan,
    _write,
    _write_claude_oauth,
    _write_codex_oauth,
)


@pytest.mark.parametrize("backend", ["claude", "codex", "opencode"])
@pytest.mark.parametrize("placement", ["absent", "default", "manual"])
def test_reused_credential_remains_available_to_consented_backend(
    monkeypatch, tmp_path, backend, placement,
):
    home = tmp_path / "native"
    _isolate_native_home(monkeypatch, home)
    service, store, adapter = _service(tmp_path, migration_home=home)
    vendor = "anthropic" if backend == "claude" else "openai"
    for key in ("fixture-selected", "fixture-unrelated"):
        asyncio.run(service.create_source({
            "kind": "api_key", "vendor": vendor, "key": key,
            "display_name": key,
        }))
    selected, unrelated = store.config.sources
    agent = store.config.agents[backend]
    agent.mode = "direct"
    if placement != "default":
        agent.sources.order.remove(selected.id)
    # Existing explicit intent must not be rewritten by default placement.
    if backend == "opencode":
        agent.models = [ModelHubBackendModelConfig(
            id="fixture/model", origin="manual", native_protocol="openai_responses",
        )]
    menu_model = agent.models[0].id
    agent.routes[menu_model] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(
            selected.id if placement == "manual" else unrelated.id, "manual-target",
        ),),
    )
    if backend == "claude":
        native = home / ".claude/settings.json"
        content = {"env": {"ANTHROPIC_API_KEY": "fixture-selected"}}
    elif backend == "codex":
        native = home / ".codex/auth.json"
        content = {"OPENAI_API_KEY": "fixture-selected"}
    else:
        native = home / ".config/opencode/opencode.json"
        content = {"provider": {"openai": {"options": {"apiKey": "fixture-selected"}}}}
    _write(native, json.dumps(content))
    store.config = service._clone_config(store.config)
    before = store.config.to_payload()
    ids = [row["id"] for row in service.migration_scan()["items"]]

    assert asyncio.run(service.migration_apply(ids, clean_api_keys=True))["applied"] == 1

    after = store.config.to_payload()
    assert after["sources"] == before["sources"]
    assert len(adapter.provisioned) == 2
    assert after["agents"][backend]["routes"] == before["agents"][backend]["routes"]
    expected = before["agents"][backend]["sources"]["order"]
    if placement == "absent":
        expected = [*expected, selected.id]
    assert store.config.effective_source_order(backend) == expected
    for other in {"claude", "codex", "opencode"} - {backend}:
        assert after["agents"][other] == before["agents"][other]
    assert store.config.agents[backend].mode == "hub"
    assert not native.exists() or "fixture-selected" not in native.read_text()
    assert service.migration_journal.load() is None


def _shared_opencode(monkeypatch, tmp_path, *, different_target=False, shadow_keys=False):
    home, project = tmp_path / "native", tmp_path / "project"
    _isolate_native_home(monkeypatch, home)
    paths = [
        home / ".config/opencode/opencode.json",
        project / ".opencode/opencode.json",
    ]
    for index, path in enumerate(paths):
        options = {"baseURL": "https://fixture.example/v1"}
        if different_target and index:
            options["baseURL"] = "https://different.example/v1"
        if shadow_keys:
            options["apiKey"] = f"fixture-shadow-{index}"
        _write(path, json.dumps({
            "provider": {"openai": {
                "options": options,
                "models": {f"manual-{index}": {"name": f"模型 {index}"}},
                "name": "保留",
            }},
            "mcp": {"unrelated": True},
        }))
    auth = home / ".local/share/opencode/auth.json"
    _write(auth, json.dumps({"openai": {"type": "api", "key": "fixture-shared"}}))
    service, store, adapter = _service(tmp_path, migration_home=home)
    service.migration_project_roots = lambda: (project,)
    return service, store, adapter, paths, auth


@pytest.mark.parametrize("different_target,shadow_keys,expected", [
    (False, False, 1),
    (True, False, 2),
    (False, True, 3),
])
def test_shared_auth_is_one_source_per_credential_target_not_config_path(
    monkeypatch, tmp_path, different_target, shadow_keys, expected,
):
    service, store, adapter, paths, auth = _shared_opencode(
        monkeypatch, tmp_path, different_target=different_target, shadow_keys=shadow_keys,
    )
    rows = service.migration_scan()["items"]
    assert len(rows) == expected
    assert rows == service.migration_scan()["items"]
    assert asyncio.run(service.migration_apply([row["id"] for row in rows], clean_api_keys=True))["applied"] == expected
    assert len(adapter.provisioned) == expected
    assert len(store.config.sources) == expected
    assert len(store.config.agents["opencode"].sources.order) == expected
    shared = [source for source in store.config.sources
              if adapter.keys[source.credential_ref][2] == "fixture-shared"]
    assert len(shared) == (2 if different_target else 1)
    if not different_target:
        assert {
            (model.id, model.display_name)
            for model in shared[0].models if model.provenance == "manual"
        } == {("manual-0", "模型 0"), ("manual-1", "模型 1")}
    for path in paths:
        result = json.loads(path.read_text())
        assert result["provider"]["openai"]["name"] == "保留"
        assert "options" not in result["provider"]["openai"]
        assert result["mcp"] == {"unrelated": True}
    assert json.loads(auth.read_text()) == {}
    assert service.migration_scan()["items"] == []
    assert asyncio.run(service.migration_apply([row["id"] for row in rows], clean_api_keys=True))["applied"] == expected
    assert len(adapter.provisioned) == expected


@pytest.mark.parametrize("change", ["model", "target", "key"])
def test_shared_credential_consent_binds_every_contributing_config(monkeypatch, tmp_path, change):
    service, _, adapter, paths, auth = _shared_opencode(monkeypatch, tmp_path)
    ids = [row["id"] for row in service.migration_scan()["items"]]
    assert len(ids) == 1
    payload = json.loads(paths[1].read_text())
    provider = payload["provider"]["openai"]
    if change == "model":
        provider["models"]["manual-new"] = {"name": "新模型"}
    elif change == "target":
        provider["options"]["baseURL"] = "https://new.example/v1"
    else:
        provider["options"]["apiKey"] = "fixture-new-login"
    paths[1].write_text(json.dumps(payload))
    before = {path: path.read_bytes() for path in [*paths, auth]}
    with pytest.raises(ModelHubError) as error:
        asyncio.run(service.migration_apply(ids, clean_api_keys=True))
    assert error.value.code == "migration_item_conflict"
    assert not adapter.provisioned
    assert {path: path.read_bytes() for path in before} == before
    assert service.migration_journal.load() is None


@pytest.mark.parametrize("backend,vendor,protocol,writer", [
    ("claude", "anthropic", "anthropic", _write_claude_oauth),
    ("codex", "openai", "openai_responses", _write_codex_oauth),
])
def test_existing_native_source_conversion_also_restores_missing_placement(
    monkeypatch, tmp_path, backend, vendor, protocol, writer,
):
    home = tmp_path / "native"
    _isolate_native_home(monkeypatch, home)
    writer(home)
    service, store, adapter = _service(tmp_path, migration_home=home)
    store.config.sources.append(ModelHubSourceConfig(
        id="src_existingnative", kind="subscription", vendor=vendor,
        protocol=protocol, display_name="既有订阅", supply_channel="native_cli",
        billing="monthly", state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="fixture-existing", provenance="manual", display_name="保留模型")],
    ))
    store.config.agents[backend].mode = "direct"
    before = service._clone_config(store.config).to_payload()
    ids = [row["id"] for row in service.migration_scan()["items"]]

    assert asyncio.run(service.migration_apply(ids, clean_api_keys=True))["applied"] == 1

    source, = store.config.sources
    assert source.id == "src_existingnative"
    assert source.supply_channel == "hub"
    assert [model.to_payload() for model in source.models] == before["sources"][0]["models"]
    assert store.config.effective_source_order(backend) == [source.id]
    assert len(adapter.oauth_provisioned) == 1
    for other in {"claude", "codex"} - {backend}:
        assert store.config.to_payload()["agents"][other] == before["agents"][other]
    # OpenCode could not use the native CLI Source; on the Hub it joins like a new one.
    opencode = before["agents"]["opencode"]
    assert opencode["sources"]["order"] == []
    opencode["sources"]["order"] = [source.id]
    assert store.config.to_payload()["agents"]["opencode"] == opencode


def test_deduplicated_auth_reversal_restores_every_physical_config(monkeypatch, tmp_path):
    service, store, adapter, paths, auth = _shared_opencode(monkeypatch, tmp_path)
    before = {path: path.read_bytes() for path in [*paths, auth]}
    previous = store.config.to_payload()
    ids = [row["id"] for row in service.migration_scan()["items"]]
    assert len(ids) == 1
    apply = NativeFileEdit.apply
    cleaned = []

    def fail_second(edit, *, reverse=False):
        if not reverse:
            cleaned.append(edit.path)
            if len(cleaned) == 2:
                raise OSError("fixture interrupted native cleanup")
        return apply(edit, reverse=reverse)

    monkeypatch.setattr(NativeFileEdit, "apply", fail_second)
    with pytest.raises(ModelHubError):
        asyncio.run(service.migration_apply(ids, clean_api_keys=True))
    assert len(adapter.provisioned) == 1
    assert len(adapter.revoked) == 1
    assert store.config.to_payload() == previous
    assert {path: path.read_bytes() for path in before} == before
    assert service.migration_journal.load() is None


def test_deduplication_keeps_blocked_config_layers_visible(monkeypatch, tmp_path):
    service, _, adapter, paths, auth = _shared_opencode(monkeypatch, tmp_path)
    paths[1].write_text('{"provider":{"openai":{"options":{"apiKey":"{file:private}"}}}}')
    rows = service.migration_scan()["items"]
    assert len(rows) == 2
    assert {row["proposed_action"] for row in rows} == {"import", "reauth"}
    # The importable layer migrates; the {file:} layer stays native.
    blocked = paths[1].read_bytes()
    result = asyncio.run(service.migration_apply(
        [row["id"] for row in rows if row["proposed_action"] == "import"],
    ))
    assert result["applied"] == 1 and adapter.provisioned
    assert paths[1].read_bytes() == blocked
    assert [row["proposed_action"] for row in service.migration_scan()["items"]] == ["reauth"]


def _model_only_opencode(monkeypatch, tmp_path):
    service, store, adapter, paths, auth = _shared_opencode(monkeypatch, tmp_path)
    for path in paths:
        payload = json.loads(path.read_text())
        payload["provider"]["openai"].pop("options")
        path.write_text(json.dumps(payload))
    return service, store, adapter, paths, auth


@pytest.mark.parametrize("change", ["model", "credential", "new_layer"])
def test_cleanup_guards_model_only_and_absent_layers(monkeypatch, tmp_path, change):
    service, store, _, paths, auth = _model_only_opencode(monkeypatch, tmp_path)
    items = scan_native_configs(
        store.load(), home=service.migration_home,
        project_roots=service.migration_project_roots(), mask_credential=lambda _: "***",
    )
    assert len(items) == 1
    edits = plan_native_cleanup(
        items, home=service.migration_home, project_roots=service.migration_project_roots(),
    )
    changed_path = paths[1] if change != "new_layer" else paths[1].with_suffix(".jsonc")
    payload = json.loads(paths[1].read_text())
    if change == "model":
        payload["provider"]["openai"]["models"]["manual-1"]["name"] = "变化"
    else:
        payload["provider"]["openai"]["options"] = {"apiKey": "fixture-new-login"}
    changed_path.write_text(json.dumps(payload))
    with pytest.raises(TakeoverStateError):
        for edit in edits:
            edit.check()
    assert "fixture-shared" in auth.read_text()


def test_model_only_cleanup_preserves_bytes_and_guards_through_recovery(monkeypatch, tmp_path):
    service, store, _, paths, _ = _model_only_opencode(monkeypatch, tmp_path)
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
    items = scan_native_configs(
        store.load(), home=service.migration_home,
        project_roots=service.migration_project_roots(), mask_credential=lambda _: "***",
    )
    edits = [
        NativeFileEdit.from_payload(edit.to_payload())
        for edit in plan_native_cleanup(
            items, home=service.migration_home, project_roots=service.migration_project_roots(),
        )
    ]
    assert set(paths) <= {edit.path for edit in edits if edit.before == edit.after}
    for edit in edits:
        edit.check()
        edit.apply()
        edit.check(applied=True)
        edit.apply(reverse=True)
        edit.check()
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths} == before


@pytest.mark.parametrize("change", ["model", "credential", "new_layer"])
def test_async_provision_cannot_hide_changed_model_only_layer(monkeypatch, tmp_path, change):
    service, store, adapter, paths, auth = _model_only_opencode(monkeypatch, tmp_path)
    ids = [row["id"] for row in service.migration_scan()["items"]]
    before = store.config.to_payload()
    original_auth = auth.read_bytes()
    provision = adapter.provision_credential
    changed_path = paths[1] if change != "new_layer" else paths[1].with_suffix(".jsonc")

    async def change_after_plan(*args, **kwargs):
        ref = await provision(*args, **kwargs)
        payload = json.loads(paths[1].read_text())
        if change == "model":
            payload["provider"]["openai"]["models"]["manual-1"]["name"] = "变化"
        else:
            payload["provider"]["openai"]["options"] = {"apiKey": "fixture-new-login"}
        changed_path.write_text(json.dumps(payload))
        return ref

    adapter.provision_credential = change_after_plan
    with pytest.raises(ModelHubError) as error:
        asyncio.run(service.migration_apply(ids, clean_api_keys=True))
    assert error.value.code == "migration_configuration_blocked"
    assert store.config.to_payload() == before
    assert auth.read_bytes() == original_auth
    assert len(adapter.provisioned) == len(adapter.revoked) == 1
    assert service.migration_journal.load() is None


def _opencode_upgrade(monkeypatch, tmp_path, *, v2, v1=None, auth_key=None):
    home = tmp_path / "native"
    _isolate_native_home(monkeypatch, home)
    path = home / ".config/opencode/opencode.json"
    auth = home / ".local/share/opencode/auth.json"
    config = {"providers": {"openai": {"settings": v2}}}
    if v1 is not None:
        config["provider"] = {"openai": {"options": v1}}
    if auth_key:
        _write(auth, json.dumps({"openai": {"type": "api", "key": auth_key}}))
    _write(path, json.dumps(config))
    return (*_service(tmp_path, migration_home=home), path, auth)


def test_mh_mig_003_shared_conflict_has_no_endpoint_note(monkeypatch, tmp_path):
    service, _, _, path, _ = _opencode_upgrade(
        monkeypatch, tmp_path, v1={"apiKey": "{env:OPENAI_API_KEY}"},
        v2={"apiKey": "fixture-other", "baseURL": "https://relay.example/v1"},
    )
    _write(path.parents[2] / ".profile", 'export OPENAI_API_KEY="fixture-shared"\n')
    rows = service.migration_scan()["items"]
    [codex] = [row for row in rows if row["backend"] == "codex"]
    assert "opencode" in codex["required_backends"]
    conflicts = [row for row in rows if row["backend"] == "opencode"]
    assert len(conflicts) == 2
    assert all(row["proposed_action"] == "keep_native" and row["notes_key"] is None for row in conflicts)


def test_mh_mig_005_pending_rc13_scan_resumes_without_rewriting_journal(monkeypatch, tmp_path):
    relay = {"apiKey": "fixture-key", "baseURL": "https://relay.example/v1?region=east"}
    service, store, adapter, _, _ = _opencode_upgrade(monkeypatch, tmp_path, v2=relay)
    [row] = service.migration_scan()["items"]
    adapter.fail_sync_count = 1
    with pytest.raises(ModelHubError, match="migration_recovery_pending"):
        asyncio.run(service.migration_apply([row["id"]], clean_api_keys=True))
    journal = service.migration_journal
    pending = journal.load()
    assert pending["phase"] == "exposed"
    # gh-v3.2.13rc13 stored the explicitly chosen row with its scan defaults.
    [saved] = pending["items"]
    saved.update(selected=False, requires_confirmation=True, config_sections=["providers"],
                 base_url="https://relay.example/v1")
    journal.save(pending)
    before = journal.path.read_bytes()
    scan = service.migration_scan()
    _validate_scan(scan)
    assert journal.path.read_bytes() == before
    [resume] = scan["items"]
    assert not {"requires_confirmation", "base_url", "config_sections"}.intersection(resume)
    assert resume["id"] == row["id"]
    assert asyncio.run(service.migration_apply([resume["id"]], clean_api_keys=True))["applied"] == 1
    assert journal.load() is None and len(adapter.provisioned) == 1
    [source] = store.config.sources
    assert adapter.keys[source.credential_ref][2:] == (relay["apiKey"], relay["baseURL"])


def test_mh_mig_003_v2_endpoint_never_inherits_legacy_auth(monkeypatch, tmp_path):
    relay = "http://127.0.0.1:10477/v1"
    key = "fixture-old-auth"
    service, store, adapter, path, auth = _opencode_upgrade(
        monkeypatch, tmp_path, v2={"baseURL": relay + "?region=private-value"}, auth_key=key,
    )
    scan = service.migration_scan()
    assert all(value not in json.dumps(scan) for value in (key, "private-value"))
    _validate_scan(scan)
    [info] = [row for row in scan["items"] if row["source_paths"] == [str(path)]]
    assert info["proposed_action"] == "keep_native" and not info["selected"]
    assert info["masked_credential"] is None
    [old] = [row for row in scan["items"] if row["proposed_action"] == "import"]
    assert not old.get("base_url") and old["source_paths"] == [str(auth)]
    assert old["selected"] and not old.get("requires_confirmation")
    before = path.read_bytes(), auth.read_bytes()
    with pytest.raises(ModelHubError, match="migration_item_conflict"):
        asyncio.run(service.migration_apply([info["id"]], clean_api_keys=True))
    assert not adapter.provisioned and not store.config.sources
    assert (path.read_bytes(), auth.read_bytes()) == before
    assert asyncio.run(service.migration_apply([old["id"]], clean_api_keys=True))["applied"] == 1
    [source] = store.config.sources
    assert adapter.keys[source.credential_ref][2:] == (key, None)
    assert path.read_bytes() == before[0] and json.loads(auth.read_text()) == {}


@pytest.mark.parametrize("url", [
    "https://user:embedded-password@relay.example/v1",
    "https://relay.example/v1?token=embedded-password",
    "https://relay.example/embedded-password/v1",
])
def test_mh_mig_003_opencode_scan_never_displays_embedded_credentials(monkeypatch, tmp_path, url):
    service, _, _, _, _ = _opencode_upgrade(
        monkeypatch, tmp_path, v2={"baseURL": url, "apiKey": "embedded-password"},
    )
    [row] = service.migration_scan()["items"]
    assert "embedded-password" not in json.dumps(row)
    assert row["proposed_action"] == "reauth" and not row["selected"]


def test_mh_mig_005_opencode_mirrors_import_once_and_clean_both_copies(monkeypatch, tmp_path):
    options = {"baseURL": "http://127.0.0.1:10477/v1", "apiKey": "fixture-mirrored"}
    service, store, adapter, path, _ = _opencode_upgrade(monkeypatch, tmp_path, v1=options, v2=options)
    [row] = service.migration_scan()["items"]
    assert row["selected"] and not row.get("requires_confirmation")
    _validate_scan({"items": [row]})
    assert options["apiKey"] not in json.dumps(row)
    for _ in range(2):
        assert asyncio.run(service.migration_apply([row["id"]], clean_api_keys=True))["applied"] == 1
    assert len(store.config.sources) == len(adapter.provisioned) == 1
    assert [key[2:] for key in adapter.keys.values()] == [(options["apiKey"], options["baseURL"])]
    assert json.loads(path.read_text()) == {"provider": {"openai": {}}, "providers": {"openai": {}}}


@pytest.mark.parametrize("different", ["apiKey", "baseURL", "query"])
@pytest.mark.parametrize("cleanup", [False, True])
def test_mh_mig_005_group_keeps_conflicting_opencode_grants_native(monkeypatch, tmp_path, different, cleanup):
    old = {"baseURL": "http://127.0.0.1:10477/v1", "apiKey": "fixture-aaaa-same"}
    new = dict(old)
    if different == "query":
        new["baseURL"] += "?region=east"
    else:
        new[different] = "fixture-bbbb-same" if different == "apiKey" else "http://127.0.0.1:10478/v1"
    service, store, adapter, path, auth = _opencode_upgrade(monkeypatch, tmp_path, v1=old, v2=new)
    _write(auth, json.dumps({"anthropic": {"type": "api", "key": "fixture-unrelated"}}))
    before = path.read_bytes(), auth.read_bytes()
    rows = service.migration_scan()["items"]
    assert rows == service.migration_scan()["items"]
    assert all(options["apiKey"] not in json.dumps(rows) for options in (old, new))
    ids = [row["id"] for row in rows if row["proposed_action"] == "import"]
    assert asyncio.run(service.migration_apply(ids, clean_api_keys=cleanup))["applied"] == 1
    assert len(store.config.sources) == len(adapter.provisioned) == 1
    assert [entry[2:] for entry in adapter.keys.values()] == [("fixture-unrelated", None)]
    assert path.read_bytes() == before[0]
    assert json.loads(auth.read_text()) == ({} if cleanup else json.loads(before[1]))
    skipped = [row for row in rows if row["vendor"] == "openai"]
    assert len({row["id"] for row in skipped}) == 2
    assert all(row["proposed_action"] == "keep_native" and not row["selected"] for row in skipped)
    for row in skipped:
        with pytest.raises(ModelHubError, match="migration_item_conflict"):
            asyncio.run(service.migration_apply([row["id"]], clean_api_keys=True))
    assert path.read_bytes() == before[0]


def test_mh_mig_005_v2_relay_requires_complete_current_group(monkeypatch, tmp_path):
    relay = {"apiKey": "fixture-relay", "baseURL": "http://127.0.0.1:10477/v1"}
    service, _, adapter, path, auth = _opencode_upgrade(monkeypatch, tmp_path, v2=relay)
    _write(auth, json.dumps({"anthropic": {"type": "api", "key": "fixture-unrelated"}}))
    rows = service.migration_scan()["items"]
    assert len(rows) == 2 and all(row["selected"] for row in rows)
    before = path.read_bytes(), auth.read_bytes()
    for row in rows:
        with pytest.raises(ModelHubError, match="migration_item_conflict"):
            asyncio.run(service.migration_apply([row["id"]], clean_api_keys=True))
    assert (path.read_bytes(), auth.read_bytes()) == before
    path.write_text(path.read_text().replace("10477", "10478"))
    with pytest.raises(ModelHubError, match="migration_item_conflict"):
        asyncio.run(service.migration_apply([row["id"] for row in rows]))
    assert not adapter.provisioned
    ids = [row["id"] for row in service.migration_scan()["items"]]
    assert asyncio.run(service.migration_apply(ids, clean_api_keys=True))["applied"] == 2
    assert {entry[2:] for entry in adapter.keys.values()} == {
        ("fixture-unrelated", None), ("fixture-relay", "http://127.0.0.1:10478/v1"),
    }
    assert json.loads(auth.read_text()) == {}
    assert json.loads(path.read_text())["providers"]["openai"] == {}


@pytest.mark.parametrize("same_key", [False, True])
def test_mh_mig_005_relay_conflict_keeps_both_relay_and_legacy_auth_native(monkeypatch, tmp_path, same_key):
    legacy = "fixture-legacy-auth"
    relay = {"baseURL": "https://relay.example/v1", "apiKey": legacy if same_key else "fixture-v2-auth"}
    service, store, adapter, path, auth = _opencode_upgrade(monkeypatch, tmp_path, v2=relay, auth_key=legacy)
    before = path.read_bytes(), auth.read_bytes()
    rows = service.migration_scan()["items"]
    assert len(rows) == 2 and all(item["proposed_action"] == "keep_native" for item in rows)
    assert {tuple(item["source_paths"]) for item in rows} == {(str(path),), (str(auth),)}
    with pytest.raises(ModelHubError, match="migration_item_conflict"):
        asyncio.run(service.migration_apply([item["id"] for item in rows], clean_api_keys=True))
    assert not adapter.provisioned and not store.config.sources
    assert (path.read_bytes(), auth.read_bytes()) == before


def test_migration_cleanup_preserves_unselected_v1_and_retained_v2_db_base_url(monkeypatch, tmp_path) -> None:
    """Preserve conflicting grants and the endpoint of an independent retained DB login."""
    import sqlite3

    home = tmp_path / "home"
    _isolate_native_home(monkeypatch, home)
    path = home / ".config" / "opencode" / "opencode.json"
    auth = home / ".local" / "share" / "opencode" / "auth.json"
    db_path = home / ".local" / "share" / "opencode" / "opencode.db"
    _write(
        path,
        json.dumps(
            {
                "provider": {"openai": {"options": {"apiKey": "key-X-shared", "baseURL": "https://a.example/v1"}}},
                "providers": {
                    "openai": {"settings": {"apiKey": "key-X-shared", "baseURL": "https://b.example/v1"}},
                    "anthropic": {"settings": {"apiKey": "fixture-other", "baseURL": "https://c.example/v1"}},
                },
            }
        ),
    )
    _write(auth, json.dumps({"openai": {"type": "api", "key": "key-Y-auth"}}))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE credential (id TEXT, integration_id TEXT, active INTEGER)")
    conn.execute("INSERT INTO credential (id, integration_id, active) VALUES ('c_ant', 'anthropic', 1)")
    conn.commit()
    conn.close()

    service, _store, _adapter = _service(tmp_path, migration_home=home)
    scan_items = service.migration_scan()["items"]
    [other] = [row for row in scan_items if row["proposed_action"] == "import"]
    assert other["vendor"] == "anthropic"
    assert asyncio.run(service.migration_apply([other["id"]], clean_api_keys=True))["applied"] == 1
    saved = json.loads(path.read_text())
    assert saved["provider"]["openai"]["options"] == {"apiKey": "key-X-shared", "baseURL": "https://a.example/v1"}
    assert saved["providers"]["openai"]["settings"] == {"apiKey": "key-X-shared", "baseURL": "https://b.example/v1"}
    assert json.loads(auth.read_text())["openai"]["key"] == "key-Y-auth"
    assert saved["providers"]["anthropic"]["settings"] == {"baseURL": "https://c.example/v1"}


def test_migration_scan_masks_blocked_v1_secrets_and_path_relay_tokens(monkeypatch, tmp_path) -> None:
    """Reject known secrets from blocked V1 providers and keep other paths private."""
    home = tmp_path / "home"
    _isolate_native_home(monkeypatch, home)
    path = home / ".config" / "opencode" / "opencode.json"
    _write(
        path,
        json.dumps(
            {
                "provider": {
                    "blocked-hdr": {
                        "options": {
                            "apiKey": "blocked-secret-val",
                            "headers": {"Authorization": "Bearer hdr-secret-tok"},
                            "baseURL": "https://v1.example/v1",
                        }
                    }
                },
                "providers": {
                    "openai": {
                        "settings": {"baseURL": "https://relay.example/blocked-secret-val/v1"}
                    },
                    "anthropic": {
                        "settings": {"baseURL": "https://relay.example/hdr-secret-tok/v1"}
                    },
                    "deepseek": {
                        "settings": {"baseURL": "https://relay.example/t/a9b2c/v1"}
                    },
                },
            }
        ),
    )
    service, _store, _adapter = _service(tmp_path, migration_home=home)
    scan_items = service.migration_scan()["items"]
    serialized = json.dumps(scan_items)
    assert "blocked-secret-val" not in serialized
    assert "hdr-secret-tok" not in serialized
    assert "a9b2c" not in serialized
    actions = {row["vendor"]: row["proposed_action"] for row in scan_items}
    assert actions["openai"] == actions["anthropic"] == "reauth"
    assert actions["deepseek"] == "keep_native"


def test_migration_cleanup_preserves_unselected_v1_env_ref_and_shell_export(monkeypatch, tmp_path) -> None:
    """Cleanup of an independent provider must preserve every reference of a conflicting grant."""
    home = tmp_path / "home"
    _isolate_native_home(monkeypatch, home)
    zshrc = home / ".zshrc"
    _write(zshrc, 'export RELAY_KEY="key-X-shared"\n')
    path = home / ".config" / "opencode" / "opencode.json"
    auth = home / ".local" / "share" / "opencode" / "auth.json"
    _write(
        path,
        json.dumps(
            {
                "provider": {
                    "openai": {"options": {"apiKey": "{env:RELAY_KEY}", "baseURL": "https://a.example/v1"}},
                    "hdr-ok": {"options": {"headers": {"X-Provider": "openai"}, "baseURL": "https://hdr.example/v1"}},
                },
                "providers": {
                    "openai": {"settings": {"apiKey": "key-X-shared", "baseURL": "https://b.example/v1"}},
                    "anthropic": {"settings": {"apiKey": "fixture-other", "baseURL": "https://api.openai.com/v1"}},
                },
            }
        ),
    )
    _write(auth, json.dumps({"openai": {"type": "api", "key": "key-Y-auth"}}))

    service, _store, _adapter = _service(tmp_path, migration_home=home)
    scan_items = service.migration_scan()["items"]
    # X-Provider: openai is a label and must not block the independent endpoint.
    [other] = [row for row in scan_items if row["proposed_action"] == "import"]
    assert other["vendor"] == "anthropic"
    assert asyncio.run(service.migration_apply([other["id"]], clean_api_keys=True))["applied"] == 1
    assert [key[2:] for key in _adapter.keys.values()] == [("fixture-other", "https://api.openai.com/v1")]
    assert json.loads(auth.read_text())["openai"]["key"] == "key-Y-auth"
    saved = json.loads(path.read_text(encoding="utf-8"))
    # Unselected V1 {env:RELAY_KEY} and its baseURL AND export line in .zshrc MUST survive intact.
    assert saved["provider"]["openai"]["options"] == {"apiKey": "{env:RELAY_KEY}", "baseURL": "https://a.example/v1"}
    assert 'export RELAY_KEY="key-X-shared"' in zshrc.read_text(encoding="utf-8")


def test_migration_scan_masks_host_labels_matching_blocked_headers(monkeypatch, tmp_path) -> None:
    """Only credential-bearing headers should block a matching destination."""
    home = tmp_path / "home"
    _isolate_native_home(monkeypatch, home)
    path = home / ".config" / "opencode" / "opencode.json"
    _write(
        path,
        json.dumps(
            {
                "provider": {
                    "blocked-hdr": {
                        "options": {
                            "headers": {
                                "X-Access": "xaccess-secret-val",
                                "X-Custom-Tenant": "tenant998877",
                                "X-Provider": "openai",
                            },
                            "baseURL": "https://v1.example/v1",
                        }
                    }
                },
                "providers": {
                    "openai": {"settings": {"baseURL": "https://xaccess-secret-val.relay.example/v1"}},
                    "anthropic": {"settings": {"baseURL": "https://tenant998877.relay.example/v1"}},
                    "deepseek": {"settings": {"baseURL": "https://api.openai.com/v1"}},
                },
            }
        ),
    )
    service, _store, _adapter = _service(tmp_path, migration_home=home)
    scan_items = service.migration_scan()["items"]
    serialized = json.dumps(scan_items)
    assert "xaccess-secret-val" not in serialized
    assert "tenant998877" not in serialized
    actions = {row["vendor"]: row["proposed_action"] for row in scan_items}
    assert actions["openai"] == "reauth"
    assert actions["anthropic"] == actions["deepseek"] == "keep_native"


def test_migration_scan_rejects_secret_host_labels_and_keeps_real_routes_private(monkeypatch, tmp_path) -> None:
    """Block known credentials even in the last two labels. Preserve unrelated routes."""
    home = tmp_path / "home"
    _isolate_native_home(monkeypatch, home)
    path = home / ".config" / "opencode" / "opencode.json"
    _write(
        path,
        json.dumps(
            {
                "provider": {
                    "hdr-source": {
                        "options": {
                            "headers": {
                                "X-Access": "abcd",
                                "X-Access-Short": "a9b2",
                                "X-Custom-Dotted": "tok.123",
                                "X-Custom-Root": "rootlbl",
                                "X-Custom-Tld": "tldlbl",
                                "X-Provider": "openai",
                                "User-Agent": "opaque913",
                            },
                            "baseURL": "https://v1.example/v1",
                        }
                    },
                    "vendor-secret": {
                        "options": {
                            "headers": {
                                "X-Access-Key": "anthropic",
                                "X-Provider": "opaque777",
                            },
                            "baseURL": "https://v1b.example/v1",
                        }
                    },
                },
                "providers": {
                    "openai": {"settings": {"baseURL": "https://abcd.relay.example/v1"}},
                    "anthropic": {"settings": {"baseURL": "https://relay.abcd/v1"}},
                    "deepseek": {"settings": {"baseURL": "https://gw-tok.123-end.relay.example/v1"}},
                    "openrouter": {"settings": {"baseURL": "https://api.tok.123/v1"}},
                    "google": {"settings": {"baseURL": "https://rootlbl.tldlbl/v1"}},
                    "groq": {"settings": {"baseURL": "https://api.anthropic.com/v1"}},
                    "mistral": {"settings": {"baseURL": "https://api.openai.com/v1"}},
                    "xai": {"settings": {"baseURL": "https://gw-a9b2.relay.example/v1"}},
                    "cohere": {"settings": {"baseURL": "https://opaque913.relay.example/v1"}},
                    "perplexity": {"settings": {"baseURL": "https://opaque777.relay.example/v1"}},
                },
            }
        ),
    )
    service, _store, _adapter = _service(tmp_path, migration_home=home)
    scan_items = service.migration_scan()["items"]
    serialized = json.dumps(scan_items)
    for leaked in ("abcd", "a9b2", "tok.123", "rootlbl", "tldlbl", "api.anthropic.com", "opaque913", "opaque777"):
        assert leaked not in serialized

    by_vendor = {it.get("vendor"): it for it in scan_items if it.get("vendor") in {
        "openai", "anthropic", "deepseek", "openrouter", "google", "groq", "mistral", "xai", "cohere", "perplexity",
    }}
    _validate_scan({"items": scan_items})
    for vendor in ("openai", "anthropic", "groq", "xai"):
        assert by_vendor[vendor]["proposed_action"] == "reauth"
    raw_items = {
        it.vendor: it
        for it in scan_native_configs(_store.load(), home=home, mask_credential=lambda _: "***")
    }
    assert raw_items["deepseek"].base_url == "https://gw-tok.123-end.relay.example/v1"
    assert raw_items["openrouter"].base_url == "https://api.tok.123/v1"
    assert raw_items["google"].base_url == "https://rootlbl.tldlbl/v1"
    assert raw_items["cohere"].base_url == "https://opaque913.relay.example/v1"
    assert raw_items["perplexity"].base_url == "https://opaque777.relay.example/v1"
    assert raw_items["mistral"].base_url == "https://api.openai.com/v1"
    assert raw_items["openai"].base_url is None
    assert raw_items["xai"].base_url is None


def test_mh_mig_003_short_substrings_never_change_private_routes(monkeypatch, tmp_path):
    home = tmp_path / "native"
    _isolate_native_home(monkeypatch, home)
    relay = "https://gwq.gwa9.gwz.gw3.gw4.gw5.relay.example/v1"
    ordinary = "https://api.openai.com/v1"
    _write(home / ".local/share/opencode/auth.json", json.dumps({"groq": {"type": "api", "key": "q"}}))
    _write(home / ".zshrc", 'export RELAY_KEY="5"\n')
    _write(home / ".config/opencode/opencode.json", json.dumps({
        "provider": {
            "anthropic": {"options": {"apiKey": "a9"}},
            "deepseek": {"options": {"apiKey": "{env:RELAY_KEY}", "baseURL": "https://src.example"}},
            "hdr": {"options": {"headers": {"X-Access": "Bearer z", "X-Provider": "openai"}}},
        },
        "providers": {
            "hdr2": {"headers": {"X-Custom": "3"}},
            "openrouter": {"settings": {"apiKey": "4", "baseURL": relay}},
            "openai": {"settings": {"apiKey": "fixture", "baseURL": ordinary}},
        },
    }))
    service, store, _ = _service(tmp_path, migration_home=home)
    rows = {item["vendor"]: item for item in service.migration_scan()["items"]}
    assert relay not in json.dumps(rows) and ordinary not in json.dumps(rows)
    native = {it.vendor: it for it in scan_native_configs(store.load(), home=home, mask_credential=lambda _: "***")}
    for vendor, destination in (("openrouter", relay), ("openai", ordinary)):
        assert native[vendor].base_url == destination
        assert native[vendor].id == rows[vendor]["id"]
        assert rows[vendor]["proposed_action"] == "import"
        assert rows[vendor]["selected"] and not rows[vendor].get("requires_confirmation")
