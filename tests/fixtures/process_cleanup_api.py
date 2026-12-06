"""A private psutil Python namespace for test process ownership and cleanup.

Saving Process alone isn't sufficient: children(), equality and PID-reuse
checks look up Process/pids again in their defining module. Reuse psutil's
installed platform backend and exception types without ever publishing the
cleanup namespace in sys.modules or modifying the public process inventory.
"""
from importlib.util import module_from_spec

import psutil


def _private_api():
    spec = psutil.__spec__
    assert spec is not None and spec.loader is not None
    api = module_from_spec(spec)
    spec.loader.exec_module(api)
    return api


cleanup = _private_api()
