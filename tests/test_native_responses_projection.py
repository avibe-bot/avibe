"""The hidden instance opt-in offers strict trials, never a pre-certified Source."""

from dataclasses import replace
from types import SimpleNamespace

import yaml

from tests.test_model_hub_runtime import _binding
from vibe.model_hub_runtime.config import render_engine_config
from vibe.model_hub_runtime.native_responses_projection import eligible_source
from vibe.model_hub_runtime.state import EngineStateStore
from vibe.model_hub_runtime.supervisor import EngineSupervisor


def test_instance_policy_projects_only_eligible_registrations_without_changing_other_bytes(tmp_path, monkeypatch):
    home = tmp_path / "instance"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    marker = home / "state" / "enable-responses-continuation"
    marker.parent.mkdir(parents=True)
    store = EngineStateStore(tmp_path / "synthetic-engine")
    instance, secrets = store.prepare_instance("fixture")
    ref = store.store_api_key("synthetic-only", vendor="openai", protocol="openai_responses")
    row = _binding(ref, vendor="openai", protocol="openai_responses", base_url=None)
    first, second = store.sync_sources([row, replace(row, source_id="src_native002", allowed_origins=("codex",))])
    assert eligible_source(first) and not eligible_source(second)
    for changed in (replace(first, protocol="openai_chat"), replace(first, vendor="xai"),
                    replace(first, model_ids=(), route_model_ids=())):
        assert not eligible_source(changed)

    def supervisor():
        return EngineSupervisor(installer=object(), state_store=store)

    def render(**kwargs):
        return render_engine_config(instance / "config.yaml", host="127.0.0.1", port=18231,
                                    auth_dir=store.auth_dir, runtime_secrets=secrets,
                                    sources=[first, second], state_store=store, **kwargs)

    gen = SimpleNamespace(manifest_sha256="a" * 64)
    off = supervisor()
    off._generation = gen
    baseline = render()
    assert not off.native_responses_enabled and render(native_responses=off.native_responses_enabled) == baseline
    marker.touch()
    on = supervisor()
    assert not on.native_responses_enabled  # override/unknown running identity cannot opt in
    on._generation = gen
    assert on.native_responses_enabled
    projected = render(native_responses=on.native_responses_enabled)
    entries = yaml.safe_load(projected)["codex-api-key"]
    assert [(r['prefix'], r.get('websockets')) for r in entries] == [(first.prefix, True), (second.prefix, None)]
    assert projected.replace("  websockets: true\n", "", 1) == baseline
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "other-instance"))
    other = supervisor()
    other._generation = gen
    assert not other.native_responses_enabled
