"""Same-owner history through signed channel enrollments on an independently moved home."""
from tests.test_device_health_cleanup import pair_health_install
from tests.test_device_health_service import connect, signed_phones
from tests.test_remote_access_vibe_cloud import _config
from core.handlers import devices


def owner_phones(prepare, monkeypatch):
    cfg = _config()
    def configure():
        cfg.save()
        return cfg
    moved = prepare('empty-file', configure=configure)
    pair_health_install(cfg, monkeypatch)
    env = signed_phones(cfg)
    def add(name, names=('steps',)):
        phone, _ = env.add(name)
        return phone, connect(phone, env.ctx, list(names))
    return moved.mobile_store(), env.ctx, add


def upload(ctx, phone, grant, day, count, seq, *, history=False):
    from tests.test_mobile_health import upload_payload
    body = upload_payload(seq=seq, day=day, names=['steps'], empty=count is None)
    if count is not None:
        body['items'][0]['value'] = {'count': count}
    if history:
        body.update(stream='history', complete=True)
    else:
        body['stream'] = 'recent'
    return devices.upload_health_days(phone.token, dict(body, grant_id=grant), open_source=ctx.open_source)


def read(ctx, first, last):
    return devices.health_read(ctx, ['steps'], start=first, end=last)['metrics']['steps']['items']
