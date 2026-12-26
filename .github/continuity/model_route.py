"""Synthetic model supply only, at the same boundary in both installed services."""
import os
import sys
from pathlib import Path

MODEL = 'claude-cut'
SOURCE = 'src_commandtest'
ENDPOINT = 'http://127.0.0.1:18601'


def configure(root):
    from config import paths
    from config.v2_config import (
        ModelHubBackendModelConfig, ModelHubModelConfig, ModelHubRouteConfig,
        ModelHubRouteHopConfig, ModelHubSourceConfig, ModelHubSourceStateConfig, V2Config,
    )

    cfg = V2Config.default()
    cfg.setup_completed = True
    cfg.runtime.default_cwd = str(root / 'work')
    cfg.platforms.enabled = []
    cfg.platforms.primary = cfg.platform = 'avibe'
    cfg.ui.setup_host, cfg.ui.setup_port, cfg.ui.open_browser = '127.0.0.1', 5123, False
    cfg.update.auto_update = cfg.update.notify_admins = cfg.update.model_hub_engine_auto_update = False
    cfg.update.check_interval_minutes = 0
    cfg.remote_access.vibe_cloud.enabled = False
    for name in ('claude', 'codex', 'opencode', 'antigravity'):
        getattr(cfg.agents, name).enabled = False
    hub = cfg.model_hub
    hub.enabled = True
    hub.sources = [ModelHubSourceConfig(
        id=SOURCE, vendor='custom', kind='api_key', display_name='Local fixture', protocol='anthropic',
        supply_channel='hub', billing='metered', state=ModelHubSourceStateConfig(status='active'),
        models=[ModelHubModelConfig(MODEL, 'manual')], base_url=ENDPOINT,
        credential_ref='synthetic-placeholder',
    )]
    agent = hub.agents['vibey']
    agent.sources.order = [SOURCE]
    agent.models = [ModelHubBackendModelConfig(
        id=MODEL, context_window=131072, max_output_tokens=4096, supports_tools=True,
        supports_reasoning=False, input_modalities=['text'], output_modalities=['text'],
    )]
    agent.routes = {MODEL: ModelHubRouteConfig((ModelHubRouteHopConfig(SOURCE, MODEL),))}
    hub.vibey_supply_pending = False
    paths.ensure_data_dirs()
    assert paths.get_vibe_remote_dir() == root / 'state' and not paths.get_config_path().exists()
    cfg.save(paths.get_config_path())
    assert V2Config.load(recover=False).model_hub.agents['vibey'].models[0].id == MODEL


def route():
    from modules.agents.model_hub import ModelHubLaunch, ModelHubRuntimeRouter

    async def local(self, backend, requested_model, **kwargs):
        assert backend == 'vibey' and requested_model == MODEL
        return ModelHubLaunch(
            backend=backend, channel='hub', requested_model=MODEL, target_model=MODEL, runtime_model=MODEL,
            source_id=SOURCE, source_identity='sha256:command-probe', provider='custom', protocol='anthropic',
            gateway_base_url=ENDPOINT, gateway_token='synthetic-placeholder',
            context_window=131072, max_output_tokens=4096, supports_tools=True, supports_reasoning=False,
        )

    async def describe(self, requested_model, **kwargs):
        return await local(self, 'vibey', requested_model, **kwargs)

    ModelHubRuntimeRouter.resolve = local
    ModelHubRuntimeRouter.describe_vibey_request = describe
    (Path(os.environ['ROW_ROOT']) / f'model-{os.getpid()}').touch()


if os.environ.get('ROW_ROOT') and Path(sys.argv[0]).name == 'service_main.py':
    route()
