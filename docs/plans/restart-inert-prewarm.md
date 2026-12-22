# Restart: inert service prewarm

Overlap service imports with predecessor shutdown rather than changing readiness or reducing the stop budget. Target: move roughly 717 ms of work into the 0.7–1.2 s stop window; verify end-to-end latency separately. `main.py` is also the wheel's `vibe/service_main.py`. Never park a Web UI: an unpublished page can block device discovery.

1. After the delay, provenance check and desktop identity carry, use the ordinary interpreter, home, Python settings and daemon markers at exec. Only direct POSIX restarts qualify, never offline maintenance or systemd scope launches.
2. Freeze stop targets and send SIGTERM before spawning. Only the supervisor discounts its own parked child from survivor and duplicate checks. No reservation, startup tracking or service status until stop, installer cleanup, lock release, login PATH join and desktop claim succeed.
3. Pass only GO-read and ACK-write through the owned spawn; close the parent's duplicates, strip the child's FD variables and restore close-on-exec before imports. The restart exit stack closes both parent ends and kills and waits for any unadopted child, releasing both log sinks through EOF.
4. After admission, send the complete ordinary independent service environment as JSON, then EOF. Replace changed, added and removed entries before ACK. The login-shell PATH lookup remains concurrent with shutdown, not part of importing code.
5. Park after GC/limit setup and code imports only. No home, configuration, database, credential, lock, logging or signal-handler work. Bad input, EOF without GO, or timeout exits without Python teardown. Close both ends before normal startup and restart the elapsed clock.
6. Bound writes and ACK together. No ACK means reap before a cold launch; ACK means one committed launch through the usual PID, failure, rollback and readiness path. Never retry a committed start.
7. Keep Alembic, aiohttp and Antigravity auth lazy. Preserve SQLite and device preparation before credential resolution and controller construction. Start failure attribution before GO.

Validation: existing cold-start tests do not observe a parked interpreter or a failed transfer. Exercise a fresh interpreter for import side effects, descriptor hygiene, exact environment and abort behavior; drive the real restart and launch gates for ordering, exclusion, cleanup and single adoption. Compare restart totals and release timing on an isolated runtime after CI.
