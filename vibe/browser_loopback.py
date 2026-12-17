"""Own the dedicated local browser-channel listener and its advertisement."""

import logging
import os
import socket
from contextlib import contextmanager
from threading import Event, Thread

import uvicorn

from core import device_channel_release
from core.mobile_health_contract import MobileError
from vibe.browser_channel_identity import register_browser_identity
from vibe.ui_browser_account_channel import EXTENSION_ORIGINS_ENV, create_loopback_browser_app

logger = logging.getLogger(__name__)
_REFRESH_SECONDS = 60


@contextmanager
def serving_browser_loopback():
    if not (
        device_channel_release.SHIPS_V1
        and device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL
        and os.environ.get(EXTENSION_ORIGINS_ENV, "").strip()
    ):
        yield
        return

    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", 0))
        except OSError:
            logger.warning("Browser channel loopback listener unavailable", exc_info=True)
            yield
            return
        port = listener.getsockname()[1]
        ready = Event()
        stopped = Event()

        class LoopbackServer(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets=sockets)
                if self.started:
                    ready.set()

        server = LoopbackServer(uvicorn.Config(
            create_loopback_browser_app(port), lifespan="off", proxy_headers=False, ws="none",
            access_log=False, log_config=None, http="h11", h11_max_incomplete_event_size=16_384,
            limit_concurrency=64, backlog=32, timeout_graceful_shutdown=1,
        ))
        serving = Thread(target=server.run, kwargs={"sockets": [listener]}, name="browser-loopback", daemon=True)

        def advertise():
            while not stopped.is_set():
                if not ready.wait(0.25):
                    continue
                if not serving.is_alive():
                    return
                try:
                    register_browser_identity(loopback_port=port)
                except MobileError:
                    logger.debug("Browser channel loopback registration unavailable")
                if stopped.wait(_REFRESH_SECONDS):
                    return

        publisher = Thread(target=advertise, name="browser-loopback-registration", daemon=True)
        serving.start()
        publisher.start()
        try:
            yield
        finally:
            stopped.set()
            server.should_exit = True
            publisher.join(timeout=6)
            serving.join(timeout=3)
