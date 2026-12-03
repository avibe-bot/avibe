"""Native routing is per projected API-key Source, not a switch on every engine key."""

from dataclasses import replace

import yaml

from tests.test_model_hub_runtime import _binding
from vibe.model_hub_runtime.config import render_engine_config
from vibe.model_hub_runtime.state import EngineStateStore


def test_native_projection_uses_the_current_source_record_and_never_creates_another_principal(tmp_path):
    store = EngineStateStore(tmp_path / "state")
    instance, secrets = store.prepare_instance("fixture")
    creds = [store.store_api_key(f"synthetic-{n}", vendor="openai", protocol="openai_responses") for n in range(3)]
    rows = [
        _binding(
            creds[n],
            source_id=f"src_native00{n}",
            vendor="openai",
            protocol="openai_responses",
            base_url=None,
            allowed_origins=("vibey",),
        )
        for n in range(2)
    ]
    store.sync_sources(rows)
    first, second = store.list_sources()

    def render(selected=()):
        return render_engine_config(
            instance / "config.yaml",
            host="127.0.0.1",
            port=18231,
            auth_dir=store.auth_dir,
            runtime_secrets=secrets,
            sources=store.list_sources(),
            state_store=store,
            native_sources=frozenset(selected),
        )

    baseline = yaml.safe_load(render())

    def keys(doc):
        return {entry["prefix"]: entry for entry in doc["codex-api-key"]}

    opted = yaml.safe_load(render([first]))
    assert keys(opted)[first.prefix].pop("websockets") is True
    assert opted == baseline
    assert len(keys(opted)) == len(rows) and "websockets" not in keys(opted)[second.prefix]
    # A key replacement can preserve its Source id/prefix: an old record is not a current projection.
    store.sync_sources([replace(rows[0], credential_ref=creds[2]), rows[1]])
    assert all("websockets" not in row for row in yaml.safe_load(render([first]))["codex-api-key"])
