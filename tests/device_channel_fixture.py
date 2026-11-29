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
