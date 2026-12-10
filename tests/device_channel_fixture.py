"""Enable native paths on the hermetic test dispatcher without leaking routes to other tests."""
from core import device_channel_release
from vibe import ui_device_channel_routes as routes
from vibe import ui_server


def enable_channel(monkeypatch):
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    router = ui_server.app.router
    existing = router.routes
    monkeypatch.setattr(router, 'routes', [])
    routes.register_device_channel_routes(ui_server.app)
    router.routes.extend(existing)


def accept_instance_account(instance, subject, role, *, kind='personal'):
    import time
    from storage.remote_access_authorization_service import reconcile_instance_binding, upsert_scoped

    assert reconcile_instance_binding(instance_id=instance, instance_kind=kind)['ready']
    now = int(time.time())
    organization = (dict(vibe_organization_id='fixture-org', vibe_organization_member_id=subject,
                         vibe_organization_role='owner' if role == 'owner' else 'member', vibe_group_ids=['fixture-group'])
                    if kind == 'organization' else {})
    return upsert_scoped(reference=None, instance_id=instance, subject=subject, email=subject+'@example.invalid',
                         scope_kind='instance', scope_ref=instance, authorization_state='current',
                         claims=dict(vibe_instance_id=instance, vibe_instance_role=role, vibe_instance_kind=kind,
                                     vibe_instance_access_source='owner' if role == 'owner' else (
                                         'organization_group' if organization else 'email'),
                                     vibe_instance_authorization_revision=1, **organization), last_checked_at=now, updated_at=now)
