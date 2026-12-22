"""Reuse control-plane connections, never request identity or responses."""

import threading
import weakref
from contextlib import suppress
from http.cookiejar import DefaultCookiePolicy

import requests


class DiscardCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request) -> bool:
        return False

    def return_ok(self, cookie, request) -> bool:
        return False


_worker = threading.local()


def _close_adapters(adapters: tuple[requests.adapters.BaseAdapter, ...]) -> None:
    for adapter in adapters:
        with suppress(Exception):
            adapter.close()


def _session() -> requests.Session:
    # Session is mutable. Keep one small pool per worker, with Requests' normal
    # environment, proxy and TLS settings and no session-level credentials.
    session = getattr(_worker, 'session', None)
    if session is None:
        session = requests.Session()
        session.cookies.set_policy(DiscardCookies())
        for scheme in ('https://', 'http://'):
            session.mount(scheme, requests.adapters.HTTPAdapter(pool_connections=2, pool_maxsize=4, max_retries=0))
        # A bound session.close callback would keep the worker's session alive.
        weakref.finalize(session, _close_adapters, tuple(session.adapters.values()))
        _worker.session = session
    return session


def request(method: str, url: str, **kwargs) -> requests.Response:
    # Preserve instrumentation that replaces the module-level entry points.
    send = requests.request if requests.request is not requests.api.request else _session().request
    return send(method, url, **kwargs)


def post(url: str, **kwargs) -> requests.Response:
    send = requests.post if requests.post is not requests.api.post else _session().post
    return send(url, **kwargs)
