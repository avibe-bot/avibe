"""Released browser and Health states whose issuer session matters after the move."""
import json
from functools import lru_cache
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@pytest.fixture(scope='session')
def tagged_device_seed(tagged_device_seed, tmp_path_factory):
    """Extend the shared released seeds without ever copying a witnessed home."""
    from tests.test_device_health_release_compat import phone_env

    @lru_cache(maxsize=None)
    def seed(phase):
        if phase not in ('enrolled-pending', 'browser-enrolled', 'unused-sibling', 'reserved', 'private-committed'):
            return tagged_device_seed(phase)
        empty = tagged_device_seed('empty-file')
        tree = empty.parent.parent / 'release'
        root = tmp_path_factory.mktemp('released-' + phase)
        shutil.copytree(empty, root / 'instance')
        subprocess.run([sys.executable, '-IB', __file__, str(tree), phase], cwd=root, env=phone_env(root),
                       check=True, timeout=90)
        return root / 'instance'

    return seed


def write_release(tree, phase):
    import os
    assert Path.cwd() == Path.home() and Path(os.environ['AVIBE_HOME']) == Path.cwd() / 'instance'
    sys.path.insert(0, str(tree))

    def isolate(event, args):
        if event in {'socket.connect', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'}:
            raise PermissionError('external effects disabled in released cleanup fixture')

    sys.addaudithook(isolate)
    from storage import device_health_registry as registry, mobile_store
    from storage.db import get_cached_sqlite_engine
    from storage.models import device_health_links as links
    from tests.test_device_health_cleanup import code_for, pair_health_install, phone
    from tests.test_remote_access_vibe_cloud import _config

    assert Path(mobile_store.__file__).resolve().is_relative_to(tree)
    config = _config()
    with pytest.MonkeyPatch.context() as patch:
        pair_health_install(config, patch)
        store = mobile_store.MobileStore()
        cookie, viewer, target = phone(config, None if phase == 'browser-enrolled' else 'owner-iphone')
        identity, first = code_for(store, viewer)
        code = first['pairing_code']
        with get_cached_sqlite_engine().connect() as db:
            mid = db.scalar(links.select().with_only_columns(links.c.mobile_id).where(links.c.code_hash == registry.digest(code)))
        assert mid
        unused = None
        if phase == 'unused-sibling':
            _, pending = code_for(store, viewer)
            unused = pending['pairing_code']
            assert code != unused
        if phase == 'private-committed':
            assert store.pair(first, identity, reserved_device_id=mid)['device_id'] == mid
        elif phase != 'reserved':
            assert registry.pair(store, first, identity)['device_id'] == mid
            if phase == 'enrolled-pending':
                with store.transaction() as db:
                    setup, = db.execute('SELECT id FROM requests WHERE device_id=?', (mid,)).fetchone()
                store.cancel_request(setup)
                _, pending = code_for(store, viewer, legacy_initial=True)
                unused = pending['pairing_code']
        output = Path.cwd() / 'issuer.json'
        output.write_text(json.dumps(dict(cookie=cookie, viewer=viewer, target=target, mid=mid, code=code, unused=unused)))
        output.chmod(0o600)


@pytest.fixture
def moved_issuer(install, monkeypatch, tagged_device_seed, prepare_moved_device):
    from contextlib import ExitStack
    from tests.fixtures.device_serving_origin import serving_paired_origin
    from tests.test_device_health_cleanup import pair_health_install

    with ExitStack() as stack:
        def prepare(phase):
            data = json.loads((tagged_device_seed(phase).parent / 'issuer.json').read_text())
            source = prepare_moved_device(phase, configure=lambda: install)
            pair_health_install(install, monkeypatch)
            stack.enter_context(serving_paired_origin(monkeypatch, install))
            return source.mobile_store(), data

        yield prepare


if __name__ == '__main__':
    write_release(Path(sys.argv[1]).resolve(), sys.argv[2])
