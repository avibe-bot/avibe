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


def test_mh_mig_003_v2_endpoint_never_inherits_legacy_auth(monkeypatch, tmp_path):
    relay = "http://127.0.0.1:10477/v1"
    key = "fixture-old-auth"
    service, store, adapter, path, auth = _opencode_upgrade(
        monkeypatch, tmp_path, v2={"baseURL": relay + "?region=private-value"}, auth_key=key,
    )
    scan = service.migration_scan()
    assert all(value not in json.dumps(scan) for value in (key, "private-value"))
    [info] = [row for row in scan["items"] if row.get("base_url") == relay]
    assert info["proposed_action"] == "keep_native" and not info["selected"]
    assert info["masked_credential"] is None
    [old] = [row for row in scan["items"] if row["proposed_action"] == "import"]
    assert not old.get("base_url") and old["source_paths"] == [str(auth)]
    assert not old["selected"] and old["requires_confirmation"]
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
    assert row["requires_confirmation"] and not row["selected"]
    assert row["base_url"] == options["baseURL"]
    assert options["apiKey"] not in json.dumps(row)
    assert row["config_sections"] == ["provider", "providers"]
    for _ in range(2):
        assert asyncio.run(service.migration_apply([row["id"]], clean_api_keys=True))["applied"] == 1
    assert len(store.config.sources) == len(adapter.provisioned) == 1
    assert json.loads(path.read_text()) == {"provider": {"openai": {}}, "providers": {"openai": {}}}


@pytest.mark.parametrize("different", ["apiKey", "baseURL"])
@pytest.mark.parametrize("choice", ["provider", "providers", "both"])
def test_mh_mig_005_distinct_opencode_rows_follow_individual_consent(monkeypatch, tmp_path, different, choice):
    old = {"baseURL": "http://127.0.0.1:10477/v1", "apiKey": "fixture-aaaa-same"}
    new = dict(old)
    new[different] = "fixture-bbbb-same" if different == "apiKey" else "http://127.0.0.1:10478/v1"
    service, store, adapter, path, _ = _opencode_upgrade(monkeypatch, tmp_path, v1=old, v2=new)
    rows = service.migration_scan()["items"]
    assert len(rows) == len({row["id"] for row in rows}) == 2
    assert rows == service.migration_scan()["items"]
    assert all(row["requires_confirmation"] and not row["selected"] for row in rows)
    assert all(options["apiKey"] not in json.dumps(rows) for options in (old, new))
    ids = [row["id"] for row in rows if choice == "both" or choice in row["config_sections"]]
    expected = {"provider": old, "providers": new}
    targets = {(o["apiKey"], o["baseURL"]) for section, o in expected.items() if choice in ("both", section)}
    for _ in range(2):
        assert asyncio.run(service.migration_apply(ids, clean_api_keys=True))["applied"] == len(targets)
    assert len(store.config.sources) == len(adapter.provisioned) == len(targets)
    assert {entry[2:] for entry in adapter.keys.values()} == targets
    result = json.loads(path.read_text())
    for section, field in (("provider", "options"), ("providers", "settings")):
        if choice not in ("both", section):
            assert result[section]["openai"][field] == expected[section]
        else:
            assert "apiKey" not in result[section]["openai"].get(field, {})


def test_mh_mig_005_skipping_v2_relay_does_not_block_other_imports(monkeypatch, tmp_path):
    relay = {"apiKey": "fixture-relay", "baseURL": "http://127.0.0.1:10477/v1"}
    service, _, adapter, path, auth = _opencode_upgrade(monkeypatch, tmp_path, v2=relay)
    _write(auth, json.dumps({"anthropic": {"type": "api", "key": "fixture-unrelated"}}))
    rows = service.migration_scan()["items"]
    [optional] = [row for row in rows if not row["selected"]]
    [required] = [row for row in rows if row["selected"]]
    assert optional["requires_confirmation"] and optional["base_url"] == relay["baseURL"]
    before = path.read_bytes()
    with pytest.raises(ModelHubError, match="migration_item_conflict"):
        asyncio.run(service.migration_apply([optional["id"]], clean_api_keys=True))
    assert not adapter.provisioned
    result = asyncio.run(service.migration_apply([required["id"]], clean_api_keys=True))
    assert result["applied"] == 1 and path.read_bytes() == before
    assert [entry[0] for entry in adapter.keys.values()] == ["anthropic"]
    [remaining] = service.migration_scan()["items"]
    assert not remaining["selected"]
    path.write_text(path.read_text().replace("10477", "10478"))
    with pytest.raises(ModelHubError, match="migration_item_conflict"):
        asyncio.run(service.migration_apply([remaining["id"]]))
    assert len(adapter.provisioned) == 1


@pytest.mark.parametrize("same_key", [False, True])
def test_mh_mig_005_relay_opt_in_leaves_legacy_auth_native(monkeypatch, tmp_path, same_key):
    legacy = "fixture-legacy-auth"
    relay = {"baseURL": "https://relay.example/v1", "apiKey": legacy if same_key else "fixture-v2-auth"}
    service, store, adapter, path, auth = _opencode_upgrade(monkeypatch, tmp_path, v2=relay, auth_key=legacy)
    before = auth.read_bytes()
    rows = service.migration_scan()["items"]
    assert len(rows) == 2 and all(not item["selected"] for item in rows)
    [key] = [item for item in rows if item.get("base_url") == relay["baseURL"]]
    assert key["source_paths"] == [str(path)]
    assert asyncio.run(service.migration_apply([key["id"]], clean_api_keys=True))["applied"] == 1
    [source] = store.config.sources
    assert adapter.keys[source.credential_ref][2:] == (relay["apiKey"], relay["baseURL"])
    assert auth.read_bytes() == before
    assert json.loads(path.read_text())["providers"]["openai"] == {}
    [remaining] = service.migration_scan()["items"]
    assert remaining["source_paths"] == [str(auth)] and not remaining.get("base_url")


def test_migration_cleanup_preserves_unselected_v1_and_retained_v2_db_base_url(monkeypatch, tmp_path) -> None:
    """Contract: Selecting auth.json Y@A and V2 X@B with cleanup must not erase unselected V1 X@A,
    and cleaning a static V2 key must keep baseURL when opencode.db retains an active same-ID login.
    Regression: PR #5498 comment 7722427073 item 1.
    Gap: Earlier cleanup keyed carried_opencode without section and omitted opencode.db from retained_auth.
    """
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
                "providers": {"openai": {"settings": {"apiKey": "key-X-shared", "baseURL": "https://b.example/v1"}}},
            }
        ),
    )
    _write(auth, json.dumps({"openai": {"type": "api", "key": "key-Y-auth"}}))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE credential (id TEXT, integration_id TEXT, active INTEGER)")
    conn.execute("INSERT INTO credential (id, integration_id, active) VALUES ('c_oai', 'openai', 1)")
    conn.commit()
    conn.close()

    service, _store, _adapter = _service(tmp_path, migration_home=home)
    scan_items = service.migration_scan()["items"]
    # Select auth.json Y@A (masked key-Y) and V2 X@B (base_url https://b.example/v1); leave V1 X@A unselected.
    pick_y_a = [
        it for it in scan_items
        if it.get("proposed_action") == "import"
        and it.get("base_url") == "https://a.example/v1"
        and "Y" in str(it.get("masked_credential") or "")
    ]
    pick_x_b = [
        it for it in scan_items
        if it.get("proposed_action") == "import"
        and it.get("base_url") == "https://b.example/v1"
    ]
    assert len(pick_y_a) == 1 and len(pick_x_b) == 1
    assert asyncio.run(service.migration_apply([pick_y_a[0]["id"], pick_x_b[0]["id"]], clean_api_keys=True))["applied"] == 2

    saved = json.loads(path.read_text(encoding="utf-8"))
    # Unselected V1 X@A (key AND URL) MUST survive intact.
    assert saved["provider"]["openai"]["options"] == {"apiKey": "key-X-shared", "baseURL": "https://a.example/v1"}
    # V2 static key was removed, while baseURL stays for the retained opencode.db login.
    assert saved["providers"]["openai"]["settings"] == {"baseURL": "https://b.example/v1"}


def test_migration_scan_masks_blocked_v1_secrets_and_path_relay_tokens(monkeypatch, tmp_path) -> None:
    """Contract: Blocked V1 options.apiKey/headers values are treated as secrets and opaque path-only
    relay segments (including short tokens) are masked in public scan base_url before user confirmation.
    Regression: PR #5498 comment 7722427073 item 2.
    Gap: Earlier scan only gathered secrets from non-blocked items and emitted path tokens verbatim.
    """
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
    assert any(it.get("base_url") == "https://relay.example/***/***/v1" for it in scan_items)


def test_migration_cleanup_preserves_unselected_v1_env_ref_and_shell_export(monkeypatch, tmp_path) -> None:
    """Contract: Selecting auth.json Y@A and V2 X@B with cleanup preserves an unselected V1
    {env:RELAY_KEY} reference, its baseURL, and its shell export line; and an unrelated header
    like X-Provider: openai does not block an eligible api.openai.com import.
    Regression: PR #5498 comment 7722740470 items 1 & 4.
    Gap: Earlier alternate rows inherited primary shell_variables and collected all header values as secrets.
    """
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
                    "openai": {"settings": {"apiKey": "key-X-shared", "baseURL": "https://api.openai.com/v1"}},
                },
            }
        ),
    )
    _write(auth, json.dumps({"openai": {"type": "api", "key": "key-Y-auth"}}))

    service, _store, _adapter = _service(tmp_path, migration_home=home)
    scan_items = service.migration_scan()["items"]
    # Item 4: X-Provider: openai must NOT block https://api.openai.com/v1.
    pick_x_b = [
        it for it in scan_items
        if it.get("proposed_action") == "import"
        and it.get("base_url") == "https://api.openai.com/v1"
    ]
    pick_y_a = [
        it for it in scan_items
        if it.get("proposed_action") == "import"
        and it.get("base_url") == "https://a.example/v1"
        and "Y" in str(it.get("masked_credential") or "")
    ]
    assert len(pick_x_b) == 1 and len(pick_y_a) == 1
    assert asyncio.run(service.migration_apply([pick_y_a[0]["id"], pick_x_b[0]["id"]], clean_api_keys=True))["applied"] == 2

    saved = json.loads(path.read_text(encoding="utf-8"))
    # Unselected V1 {env:RELAY_KEY} and its baseURL AND export line in .zshrc MUST survive intact.
    assert saved["provider"]["openai"]["options"] == {"apiKey": "{env:RELAY_KEY}", "baseURL": "https://a.example/v1"}
    assert 'export RELAY_KEY="key-X-shared"' in zshrc.read_text(encoding="utf-8")


def test_migration_scan_masks_host_labels_matching_blocked_headers(monkeypatch, tmp_path) -> None:
    """Contract: Hostname labels matching blocked header/token values (including X-Access and
    non-keyword custom headers) are blocked or masked in public scan base_url before confirmation.
    Regression: PR #5498 comment 7723751509 item 3.
    Gap: Earlier scan only masked path segments and did not include X-Access or host-label masking.
    """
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
    assert any(it.get("base_url") == "https://***.relay.example/v1" for it in scan_items)
    assert any(it.get("base_url") == "https://api.openai.com/v1" for it in scan_items)


def test_r5_migration_scan_masks_short_dotted_headers_and_last_two_host_labels(monkeypatch, tmp_path) -> None:
    """Contract:
    1) Short X-Access header values (<=4 chars) and vendor-named X-Access values are treated as secrets
       and block public scan URLs matching any host label (including the last two labels).
    2) Dotted custom header tokens (e.g. tok.123) and values matching the last two host labels are
       masked in public scan review_url while preserving internal item.base_url routing.
    3) Legitimate non-secret metadata headers (X-Provider: openai) keep https://api.openai.com/v1 eligible.
    Regression: PR #5520 comment 7725388590 item 2.
    Gap: Earlier code skipped len<=4 tokens, skipped the last two host labels, did not match dotted
    multi-label tokens, and exempted hardcoded vendor words.
    """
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
    assert by_vendor["openai"]["proposed_action"] == "reauth"
    assert by_vendor["openai"].get("base_url") is None
    assert by_vendor["anthropic"]["proposed_action"] == "reauth"
    assert by_vendor["anthropic"].get("base_url") is None
    assert by_vendor["groq"]["proposed_action"] == "reauth"
    assert by_vendor["groq"].get("base_url") is None
    assert by_vendor["xai"]["proposed_action"] == "reauth"
    assert by_vendor["xai"].get("base_url") is None

    assert by_vendor["deepseek"]["base_url"] == "https://***.***.relay.example/v1"
    assert by_vendor["openrouter"]["base_url"] == "https://api.***.***/v1"
    assert by_vendor["google"]["base_url"] == "https://***.***/v1"
    assert by_vendor["cohere"]["base_url"] == "https://***.relay.example/v1"
    assert by_vendor["perplexity"]["base_url"] == "https://***.relay.example/v1"
    assert by_vendor["mistral"]["base_url"] == "https://api.openai.com/v1"

    # Internal routing (item.base_url) stays intact for masked items while blocked items clear base_url.
    raw_items = {
        it.vendor: it
        for it in scan_native_configs(_store.load(), home=home, mask_credential=lambda _: "***")
    }
    assert raw_items["deepseek"].base_url == "https://gw-tok.123-end.relay.example/v1"
    assert raw_items["openrouter"].base_url == "https://api.tok.123/v1"
    assert raw_items["google"].base_url == "https://rootlbl.tldlbl/v1"
    assert raw_items["cohere"].base_url == "https://opaque913.relay.example/v1"
    assert raw_items["openai"].base_url is None
    assert raw_items["xai"].base_url is None


def test_mh_mig_003_masks_short_substrings_only_in_review_hosts(monkeypatch, tmp_path):
    # Exact and hyphenated cases missed credentials embedded in a label.
    # A coincidental match must never block an import or change its target.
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
    assert rows["openrouter"]["base_url"] == "https://***.***.***.***.***.***.relay.example/v1"
    assert rows["openai"]["base_url"] == ordinary
    native = {it.vendor: it for it in scan_native_configs(store.load(), home=home, mask_credential=lambda _: "***")}
    for vendor, destination in (("openrouter", relay), ("openai", ordinary)):
        assert native[vendor].base_url == destination
        assert native[vendor].id == rows[vendor]["id"]
        assert rows[vendor]["proposed_action"] == "import"
        assert rows[vendor]["requires_confirmation"] and not rows[vendor]["selected"]
