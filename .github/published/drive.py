"""Disposable CLI install: apply the pinned browser suite's existing picture check after each restart."""
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import textwrap
import time
import urllib.request
import zipfile
import zlib
from pathlib import Path

ROOT = Path.cwd()
REPO = Path(sys.argv[2])
TARGET = sys.argv[3]
CLI = ROOT / ('env/Scripts/vibe.exe' if os.name == 'nt' else 'env/bin/vibe')
ORIGIN = 'http://127.0.0.1:5123'
WHEELS = {n: next(ROOT.glob(f'avibe_os-3.2.15rc{n}*-py3-none-any.whl')) for n in (30, 31)}
INSTRUMENT = REPO / '.github/published'

TRIAL = '+trial' in WHEELS[31].name
RUNTIME = ROOT / 'state/runtime/show-runtime'


def manifest(n):
    with zipfile.ZipFile(WHEELS[n]) as z:
        return json.loads(z.read('vibe/show_runtime_manifest.json'))


def runtime_ref(n):
    return manifest(n)['runtime_version']


def verify_package(n, args):
    entry = manifest(n)['archives'][TARGET]
    file = RUNTIME / 'downloads' / (entry['sha256'] + '.tgz')
    assert file.stat().st_size == entry['size']
    actual = hashlib.sha256(file.read_bytes()).hexdigest()
    assert actual == entry['sha256']
    base = RUNTIME / 'versions' / runtime_ref(n) / TARGET
    records = [p for p in base.glob('*/.vibe-show-runtime.json')
               if any(p.parent in Path(arg).parents for arg in args)]
    record, = records
    assert json.loads(record.read_text(encoding='utf-8'))['archive_sha256'] == actual
    print('verified running package', TARGET, 'rc', n, 'sha256', actual)


def processes(n, previous):
    import psutil
    current = []
    root = (ROOT / 'state/show').resolve()
    for p in psutil.process_iter(['cmdline']):
        args = p.info.get('cmdline') or []
        if '--workspace-root' not in args or '--fallback-delay-seconds' not in args:
            continue
        if Path(args[args.index('--workspace-root') + 1]).resolve() == root and p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
            current.append(p)
    print('runtime count:', len(current))
    if previous is not None:
        gone = not previous.is_running() or previous.status() == psutil.STATUS_ZOMBIE
        print('old runtime gone:', 'yes' if gone else 'no')
        assert gone
    server, = current
    assert any(runtime_ref(n) in arg for arg in server.cmdline())
    verify_package(n, server.cmdline())
    return server


def prepare():
    for n, wheel in WHEELS.items():
        with zipfile.ZipFile(wheel) as z:
            data = json.loads(z.read('vibe/show_runtime_manifest.json'))
        entry = data['archives'][TARGET]
        assert entry['url'].startswith('https://github.com/avibe-bot/avibe/releases/download/')
        if not TRIAL:
            assert entry['url'] == (f'https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc{n}/'
                                    f'vibe-show-runtime-node-{TARGET}.tgz')
            continue
        file = ROOT / 'bundles' / (entry['sha256'] + '.tgz')
        if not file.exists():
            subprocess.run(['curl', '-fsSL', '--retry', '2', '-o', str(file), entry['url']], check=True)
        assert file.stat().st_size == entry['size'] and hashlib.sha256(file.read_bytes()).hexdigest() == entry['sha256']
        print('verified wheel and bundle', n, data['runtime_version'])
    # Select case 4 only, reusing the suite functions verbatim. Keep its own module resolution.
    suite = REPO / 'tests/fixtures/show_pages/browser_suite.mjs'
    src = suite.read_text()
    runner = src[:src.index('const chromiumBrowser =')]
    runner += 'const chromiumBrowser = await chromium.launch()\ntry {\n'
    chromium_cases = src[src.index('const chromiumBrowser ='):src.index('  await checkHmrInShow(chromiumBrowser')]
    runner += '\n'.join(s for s in chromium_cases.splitlines() if 'for (const [surface, pathKey]' in s or 'await checkPictures(chromiumBrowser' in s)
    runner += '\n  }\n} finally { await chromiumBrowser.close() }\n'
    assert runner.count('for (const [surface, pathKey]') == runner.count('await checkPictures(chromiumBrowser') == 1
    suite.with_name('picture-only.mjs').write_text(runner)


def seed(directory):
    # Only run the original test-data maker, not pytest nor a checkout service.
    src = (REPO / 'tests/test_show_browser_integration.py').read_text()
    png = src[src.index('def _png_bytes('):src.index('def _create_public_page(')]
    case = src[src.index('    # 4. Pictures'):src.index('    # 5. Styles')]
    scope = dict(json=json, struct=struct, zlib=zlib, textwrap=textwrap, record=lambda key, sid: (directory, None))
    exec(png + '\n' + textwrap.dedent(case), scope)
    assert 'sample.png?v=3-zh' in (directory / 'src/pages/index.tsx').read_text()


def run(*cmd):
    return subprocess.run(cmd, capture_output=True, check=True, cwd=ROOT / 'work', timeout=105).stdout


def route_results(fixture, step, n):
    output = subprocess.run(['node', INSTRUMENT / 'route_instrument.mjs', '--manifest', fixture,
                             '--playwright-from', REPO / 'ui/package.json'],
                            cwd=ROOT / 'work', capture_output=True, timeout=350)
    report = json.loads(output.stdout)
    cases = report['cases']
    assert len(cases) == report['total'] == 14 and report['navigation_total'] == 10 and report['fetch_total'] == 4
    assert len({(c['surface'], c['case']) for c in cases}) == len(cases)
    failed = {(c['surface'], c['case']) for c in cases if not c['ok']}
    assert len(failed) == report['failed'] and output.returncode == int(bool(failed))
    print('routes step', step, 'rc', n, 'navigation', report['navigation_passed'], 'of 10',
          'fetch', report['fetch_passed'], 'of 4', 'failed', len(failed))
    for case in cases:
        if not case['ok']:
            print('route result', step, case['surface'], case['case'], case['bad_response_statuses'])
    return failed


def ready(n, old):
    from vibe.runtime import read_service_instance_lock_record
    end = time.monotonic() + 90
    while time.monotonic() < end:
        time.sleep(.15)
        record = read_service_instance_lock_record() or {}
        if record.get('phase') != 'running' or record.get('avibe_version') != WHEELS[n].name.split('-')[1] or record['pid'] == old:
            continue
        try:
            with urllib.request.urlopen(ORIGIN + '/status', timeout=2) as response:
                status = json.load(response)
            if status.get('running') and status.get('service_pid') == record['pid']:
                return record['pid']
        except (OSError, ValueError):
            continue
    print('ready timeout', 'current version', record.get('avibe_version') == WHEELS[n].name.split('-')[1],
          'running', record.get('phase') == 'running', 'changed', record.get('pid') != old)
    raise TimeoutError('readiness')


def install(n, old):
    if TRIAL:
        dest = RUNTIME / 'downloads'
        dest.mkdir(parents=True, exist_ok=True)
        for bundle in (ROOT / 'bundles').glob('*.tgz'):
            if not (dest / bundle.name).exists():
                shutil.copyfile(bundle, dest / bundle.name)
    if old:
        launcher = CLI
        if os.name == 'nt':
            if n == 31:
                launcher = ROOT / 'next/Scripts/vibe.exe'
            os.environ['PATH'] = os.pathsep.join([str(launcher.parent), *os.environ['PATH'].split(os.pathsep)[1:]])
        else:
            run(sys.executable, '-m', 'pip', 'install', '--no-index', '--no-compile', '--no-deps', WHEELS[n])
        run(launcher, 'restart')
    else:
        run(CLI, 'start', '--no-open-browser')
    return ready(n, old)


def check():
    assert ROOT == Path(__file__).parent and Path(sys.prefix).resolve() == ROOT / 'env' and Path.home() == ROOT / 'home'
    assert (ROOT / 'isolated').is_file() and not os.getenv('GH_TOKEN') and not os.getenv('GITHUB_TOKEN')
    if not TRIAL:
        assert not RUNTIME.exists() and not os.getenv('VIBE_SHOW_RUNTIME_OFFLINE')
        assert not any((ROOT / 'bundles').iterdir())
        print('empty native cache; service downloads enabled')
    if sys.platform == 'linux':
        assert os.getuid() and (not TRIAL or socket.if_nameindex() == [(1, 'lo')])
    print('same runtime source:', runtime_ref(30) == runtime_ref(31))
    from config import paths
    from config.v2_config import V2Config
    assert paths.get_vibe_remote_dir() == ROOT / 'state' and not paths.get_config_path().exists()
    cfg = V2Config.default()
    cfg.setup_completed = True
    cfg.runtime.default_cwd = str(ROOT / 'work')
    cfg.platforms.enabled = []
    cfg.platforms.primary = cfg.platform = 'avibe'
    cfg.ui.setup_host, cfg.ui.setup_port, cfg.ui.open_browser = '127.0.0.1', 5123, False
    cfg.update.auto_update = cfg.update.notify_admins = cfg.update.model_hub_engine_auto_update = False
    cfg.update.check_interval_minutes = 0
    cfg.remote_access.vibe_cloud.enabled = False
    paths.ensure_data_dirs()
    cfg.save(paths.get_config_path())
    pid = None
    manifest = ROOT / 'fixture.json'
    failures = []
    server = None
    baseline = set()
    for step, n in enumerate([30, 31, 30, 31]):
        start = time.monotonic()
        pid = install(n, pid)
        print('step', step, 'rc', n, 'service s', round(time.monotonic()-start, 3))
        if step == 0:
            sid = json.loads(run(CLI, 'bot', 'create', '--name', 'Elm', '--handle', 'elm', '--role', 'Inventory'))['bot']['session_id']
            directory = Path(json.loads(run(CLI, 'show', 'path', '--session-id', sid))['path'])
            assert directory.resolve().is_relative_to(ROOT / 'state/show')
            seed(directory)
            run(sys.executable, '-X', 'utf8', INSTRUMENT / 'seed_routes.py', directory)
            page = json.loads(run(CLI, 'show', 'update', '--session-id', sid, '--visibility', 'public'))
            assert page['share_id'] and page['visibility'] == 'public'
            pictures = {'showPath': '/show/' + sid + '/', 'publicPath': '/p/' + page['share_id'] + '/'}
            manifest.write_text(json.dumps(dict(origin=ORIGIN, pages=dict(pictures=pictures))))
        check_start = time.monotonic()
        try:
            output = run('node', REPO / 'tests/fixtures/show_pages/picture-only.mjs', '--manifest', manifest)
            assert output.count(b'PASS chromium:4-pictures:show ') == output.count(b'PASS chromium:4-pictures:public ') == 1
            print('both surfaces passed; picture check s', round(time.monotonic()-check_start, 3))
        except subprocess.CalledProcessError as exc:
            failures.append(step)
            print('fixture failure', step, 'surfaces passed', exc.stdout.count(b'PASS chromium:4-pictures:'),
                  'timeout', b'Timeout' in exc.stderr, 'failed requests', b'failed requests on' in exc.stderr)
        try:
            results = route_results(manifest, step, n)
            if step == 0:
                baseline = results
            if results - (baseline if n == 30 else set()):
                failures.append(step)
        except (ValueError, KeyError, AssertionError, subprocess.TimeoutExpired) as exc:
            print('route instrument incomplete', step, type(exc).__name__)
            failures.append(step)
        server = processes(n, server)
    assert not failures, failures


if __name__ == '__main__':
    if sys.argv[1] == 'prepare':
        prepare()
    else:
        try:
            check()
        except Exception as e:
            import traceback
            print('incomplete', type(e).__name__, [f.lineno for f in traceback.extract_tb(e.__traceback__) if f.filename == __file__])
            raise
