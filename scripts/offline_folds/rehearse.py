"""Hosted-only installed hook and synthetic full-window data flow, no provider calls."""
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback

assert os.environ.get('GITHUB_ACTIONS') == 'true' and sys.platform == 'linux' and sys.flags.isolated
here = Path(__file__).resolve().parent
sys.path.insert(0, str(here))
import httpx
from installed import serve


def probe():
    from config import paths
    from core.services import settings
    paths.ensure_data_dirs()
    cfg = settings.default_config()
    cfg.setup_completed = True
    cfg.platforms.enabled = []
    cfg.platforms.primary = 'avibe'
    cfg.ui.setup_host = '127.0.0.1'
    cfg.ui.setup_port = 5194
    cfg.ui.open_browser = False
    cfg.update.auto_update = cfg.update.model_hub_engine_auto_update = False
    cfg.update.check_interval_minutes = 0
    cfg.save(Path(os.environ['AVIBE_HOME']) / 'config/config.json')
    async def comparison(controller):
        assert controller._loop is asyncio.get_running_loop()
        assert controller.model_hub_runtime.turn_gateway is controller.model_hub_turn_gateway
        assert controller.model_hub_runtime.service is controller.model_hub_service
        (Path.home() / 'hook-reached').touch(exist_ok=False)
        controller.request_shutdown('synthetic readiness probe')
    serve(comparison)


def check_hook():
    with tempfile.TemporaryDirectory() as d:
        env = dict(os.environ, HOME=d, AVIBE_HOME=d+'/.avibe', XDG_CONFIG_HOME=d, AVAULT_HOME=d+'/local',
                   AVIBE_WEB_UI_SUPERVISOR='external', VIBE_SHOW_RUNTIME_OFFLINE='1', VIBE_ASKILL_AUTO_UPDATE='0')
        sub = subprocess.run([sys.executable, '-I', '-B', __file__, 'hook'], cwd=d, env=env,
                             capture_output=True, timeout=100)
        print('PROOF installed ready hook', sub.returncode, (Path(d)/'hook-reached').is_file(), flush=True)
        if not (Path(d)/'hook-reached').is_file() or sub.returncode != 0:
            print('PROOF hook lines', [s.split(b'line ')[1].split(b',')[0].decode() for s in sub.stderr.splitlines()
                                      if b'File ' in s and b'line ' in s][-8:], flush=True)
            return False
        return True


async def run():
    import binding
    from bounds import Clock
    from check_playback import Dummy
    from admission import Admission
    from trial import Trial, CASES
    from rowpin import RowPin
    class Box(Dummy):
        async def describe_vibey_request(self, model, *, reasoning_effort):
            self.model, self.row = model, approved[model]
            self.proto = next(proto for mid, proto, *_ in CASES.values() if mid == model)
            self.window, self.output = (1048576, 65536) if self.proto == 'google' else (1000000, 64000)
            return await super().describe_vibey_request(model, reasoning_effort=reasoning_effort)

        def hop(self):
            data = super().hop()
            if self.proto == 'openai_responses':
                data['capabilities']['context_price_steps'] = [272000]
            return data

        async def transport(self, request):
            if self.sent % 10 in (5, 7):
                await asyncio.sleep(3)  # hold the first response of each private fold
            return await super().transport(request)

        def reply(self):
            self.scratch = root / str((self.sent-1)//5) / 'scratch'
            return super().reply()

    class MockAdmission(Admission):
        def client(self):
            return httpx.AsyncClient(timeout=None, trust_env=False, follow_redirects=False,
                                     event_hooks={'request': [self.before_send]},
                                     transport=httpx.MockTransport(self.gateway.transport))

    class Instrumented(Trial):
        async def _preview(self, op, index):
            box.operation = op
            await super()._preview(op, index)

    root = Path.home().resolve()
    approved = RowPin('synthetic').consume(lambda: True)
    box = Box(root)
    binding.Admission = MockAdmission
    trial = Instrumented(root)
    await trial.prepare()
    assert not box.sent
    try:
        from inventory import covered
        pending_checks = 0
        def allowed():
            return True
        def pending():
            nonlocal pending_checks
            pending_checks += 1
            return pending_checks in (1, 3)
        allowed.pending = pending
        result = await trial.once(box, Clock(), allowed, 'synthetic', release=allowed)
        print('PROOF final', result, 'retired', box.retired, 'requests', box.sent, flush=True)
        assert result.complete and result.drained and result.issued == box.sent == 30
        assert len(trial._answers) == 3 and box.retired == box.completed == 334
        for family in trial.families:
            rows = family['arms'][1]['concurrent']['folds']
            assert covered(rows)
            for missing in ('inputs', 'replies', 'sent', 'acts', 'results'):
                assert not covered([{**row, missing: 0} for row in rows])
        assert pending_checks == 62
        print('PROOF overlap negative controls 15/15; dispatch checks', pending_checks, flush=True)
    finally:
        for i, item in enumerate(trial.families):
            print('PROOF arm', i, item, flush=True)


if sys.argv[1:] == ['hook']:
    probe()
else:
    try:
        hook = check_hook()
    except Exception as exc:
        print('PROOF hook failure', type(exc).__name__, flush=True)
        hook = False
    try:
        asyncio.run(run())
        assert hook
    except BaseException as exc:
        print('PROOF failure', type(exc).__name__, [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)[-10:]])
        sys.exit(1)
