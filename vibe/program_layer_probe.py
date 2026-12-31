"""What a program can read of sign-in and the Vault, asked in a process of its own.

`vibe/program_layer_switch.py` runs this with the interpreter and the program
it has just started. It opens nothing, needs no session and prints no names:
only whether the new program can still read what lets its person in.
"""

from __future__ import annotations

import json


def _sign_in() -> None:
    from sqlalchemy import text

    from config.v2_config import V2Config
    from storage.db import get_cached_sqlite_engine
    from vibe.system_secrets import resolve_remote_access

    cloud, custody = resolve_remote_access(V2Config.load())
    if custody.error or (cloud.enabled and not cloud.session_secret):
        raise RuntimeError(custody.error or "session secret missing")
    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        conn.execute(text("SELECT count(*) FROM remote_device_sessions")).scalar_one()


def _vault() -> None:
    from vibe import api

    if api.get_vault_secrets().get("ok") is False:
        raise RuntimeError("vault unavailable")


def main() -> None:
    result = {}
    for name, check in (("sign_in", _sign_in), ("vault", _vault)):
        try:
            check()
            result[name] = "ok"
        except Exception as exc:  # noqa: BLE001 - the kind of failure is the answer
            result[name] = type(exc).__name__
    print(json.dumps(result))


if __name__ == "__main__":
    main()
