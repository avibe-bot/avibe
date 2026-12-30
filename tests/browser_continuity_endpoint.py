"""Endpoint half of the browser continuity matrix.

Every scenario runs the real ``serving_browser_loopback``: its own event loop,
real uvicorn listeners on real sockets, the real publisher and the real
publication journal. Only the interface inventory and the account service are
fakes, and both are scripted so a transition commits at an exact point:
while an account reply is held, or as the publication's final writer opens.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from ipaddress import IPv4Interface
from types import SimpleNamespace

from tests.browser_continuity_world import NA, PENDING, SetupError, require
from vibe import browser_channel_identity as identity
from vibe import remote_access

LAN = "127.0.0.1"
ORIGIN = "chrome-extension://" + "a" * 32


@dataclass
class Step:
    """One scripted account request: the first request matching ``method`` and ``when``."""

    method: str
    when: object = None
    land: bool = True  # Deliver the request to the account before acting.
    act: object = None  # Called after landing (or instead of it), before the reply.
    reply: str = "ok"  # "ok", "lost" (TimeoutError) or "refused" (409 pairing_changed).
    writer: object = None  # Called as this thread opens its next SQLite writer.
    late: bool = False  # Land only after ``act``: the reply observes the transition.


class EndpointRun:
    """One real ``serving_browser_loopback`` run with observable boundaries."""

    def __init__(self, world, monkeypatch, *, lan=True, https_only=False):
        from vibe import browser_loopback, browser_publication_recovery, internal_client
        from vibe import ui_browser_account_channel as transport

        self.world = world
        self.loopback = browser_loopback
        self.interfaces = [IPv4Interface(f"{LAN}/8")] if lan else []
        self.writes: list[dict] = []  # Every side-effecting request: PUT and POST.
        self.calls: list[dict] = []
        self.inflight: dict | None = None
        self.commit: int | None = None
        self.crash = False
        self.hook = None
        self.hook_when = None
        self.script: list[Step] = []
        self.bound: list = []
        self.closes: dict[int, list] = {}
        self.close_fault = None
        self.shutdown_gate: threading.Event | None = None
        self.shutdown_started = threading.Event()
        self.lan_close_called = threading.Event()
        self.loopback_close_called = threading.Event()
        self.on_bind = None
        self.on_retire = None  # Runs as the scan retires a LAN listener (see Watched).
        self.retire_scan = False
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.stop = None
        self.serving = None
        self.writer_hooks: dict[int, object] = {}
        self.hook_error = None
        self.on_register = None
        self.on_call_done = None
        monkeypatch.setenv(transport.EXTENSION_ORIGINS_ENV, "" if https_only else ORIGIN)
        monkeypatch.setattr(browser_loopback, "_SCAN_SECONDS", 0.02)
        monkeypatch.setattr(browser_loopback, "_REFRESH_SECONDS", 0.2)
        monkeypatch.setattr(browser_loopback, "_configured_interfaces", self._interfaces)
        monkeypatch.setattr(identity, "private_ipv4", lambda host: host)
        monkeypatch.setattr(transport, "direct_peer", lambda host, network: host == LAN)
        monkeypatch.setattr(internal_client, "health_identity", self._controller_identity)
        original_close = browser_loopback._Listener.close
        original_bind = browser_loopback._bind
        original_register = browser_loopback.register_browser_identity
        run = self

        async def close(listener):
            entry = run.closes.setdefault(id(listener), [listener, 0, False])
            entry[1] += 1
            (run.lan_close_called if listener.network is not None else run.loopback_close_called).set()
            if run.close_fault is not None:
                if listener.network is not None:
                    for server in listener.server.servers:
                        server.close()  # Release the socket; only the shutdown fails.
                    raise run.close_fault  # This listener's shutdown fails outright.
                await asyncio.sleep(0.3)  # Another listener is still draining.
            await original_close(listener)
            entry[2] = True

        class Watched(browser_loopback._Listener):
            """A real listener whose address read marks the scan's removal step.

            The scan reads a retired listener's address exactly when it drops
            the listener from its active maps, before it decides whether to
            replace the endpoint snapshot and schedule the close.
            """

            @property
            def address(self):
                if run.on_retire is not None and run.retire_scan and self.network is not None:
                    hook, run.on_retire = run.on_retire, None
                    run._guard(hook)
                return self.__dict__["_address"]

            @address.setter
            def address(self, value):
                self.__dict__["_address"] = value

        async def bind(host, network, config):
            listener = await original_bind(host, network, config)
            if listener is not None:
                listener = Watched(listener.address, listener.network, listener.server)
                run.bound.append(listener)
                if network is not None and run.shutdown_gate is not None:
                    shutdown = listener.server.shutdown

                    async def gated(*args, **kwargs):
                        run.shutdown_started.set()
                        await asyncio.to_thread(run.shutdown_gate.wait, 5)
                        return await shutdown(*args, **kwargs)

                    listener.server.shutdown = gated
                if run.on_bind is not None and run.on_bind[0](network):
                    hook, run.on_bind = run.on_bind[1], None
                    run._guard(hook, listener)
            return listener

        def register(**fields):
            if run.on_register is not None:
                hook, run.on_register = run.on_register, None
                run._guard(hook)
            call = {"lan": _candidates(fields), "port": fields.get("loopback_port"), "ok": None, "code": None}
            with run.lock:
                run.calls.append(call)
                run.inflight = call
            try:
                result = original_register(**fields)
            except Exception as error:
                call["error"], call["code"] = error, getattr(error, "code", type(error).__name__)
                call["ok"] = False
                raise
            else:
                call["ok"] = True
                return result
            finally:
                # The result's own durable effects, before any later
                # publication runs.
                journal, key = _journal(), identity._read_key()
                with run.condition:
                    call["writes_end"] = len(run.writes)
                    call["journal"], call["key"] = journal, key
                    call["done"] = True
                    hook = run.on_call_done
                if hook is not None:
                    run._guard(hook, call)
                with run.condition:
                    run.condition.notify_all()

        monkeypatch.setattr(browser_loopback._Listener, "close", close)
        monkeypatch.setattr(browser_loopback, "_bind", bind)
        monkeypatch.setattr(browser_loopback, "register_browser_identity", register)
        monkeypatch.setattr(browser_publication_recovery, "request", self._request)

    async def _controller_identity(self):
        """The Controller's IPC answer for the lifetime this listener serves."""
        from core import device_channel_release as release

        lifetime = self.world.lifetime
        return {
            "browser_account_loaded_generation": release.decision_id(lifetime),
            "browser_account_controller_generation": release.controller_number(lifetime),
            "browser_account_controller_id": release.controller_incarnation(lifetime),
            "browser_account_channel_active": True,
        }

    # --- The scripted account service -------------------------------------------

    def _request(self, config, method, payload=None):
        if method in ("PUT", "POST"):
            with self.lock:
                self.writes.append({**payload, "_method": method})
        if method == "PUT":
            if self.hook is not None and self.hook_when(payload):
                hook, self.hook = self.hook, None
                self._guard(hook, payload)
        step = next((item for item in self.script if item.method == method
                     and (item.when is None or item.when(payload))), None)
        if step is None:
            reply, row = self._land(config, method, payload)
            return self._deliver(reply, row)
        self.script.remove(step)
        reply = row = None
        if step.land and not step.late:
            reply, row = self._land(config, method, payload)
        if step.act is not None:
            self._guard(step.act)
        if step.late:
            reply, row = self._land(config, method, payload)
        if step.writer is not None:
            self.writer_hooks[threading.get_ident()] = step.writer
        if step.reply == "lost":
            raise TimeoutError("fixture: account reply lost")
        if step.reply == "refused":
            raise remote_access.BackendRequestError(409, {"error": "pairing_changed"})
        return self._deliver(reply, row)

    def _land(self, config, method, payload):
        """The account applies the request; remember the registration it then holds."""
        reply = self.world.account.request(config, method, payload)
        return reply, self.world.account.row

    def _deliver(self, reply, row):
        # Peer evidence: what a successful reply delivered to the publication
        # that is in flight proves the account held.
        from core.browser_publication_contract import observation

        if self.inflight is not None and row is not None:
            self.inflight.setdefault("observed", []).append(observation({"registration": row}))
        return reply

    def opening_writer(self):
        """Called by the SQLite hook as any thread opens a writer."""
        hook = self.writer_hooks.pop(threading.get_ident(), None)
        if hook is not None:
            self._guard(hook)

    def _guard(self, hook, *args):
        # A hook runs inside product code that may swallow its failure; keep it.
        try:
            hook(*args)
        except BaseException as error:
            self.hook_error = error
            raise

    # --- Observation ---------------------------------------------------------------

    def _interfaces(self):
        if self.crash:
            raise LookupError("fixture: unexpected interface inventory failure")
        with self.lock:
            first = self.calls[0] if self.calls else None
            inventory, retiring = list(self.interfaces), self.on_retire is not None
        if first is None or first["ok"] is None:
            # Bind LAN only after the first, loopback-only publication returned,
            # so that publication never races its own endpoint snapshot.
            return []
        if retiring:
            self.retire_scan = True  # This scan sees the inventory that retires the listener.
        return inventory

    def on_put(self, when, hook):
        self.hook_when, self.hook = when, hook

    def mark(self):
        with self.lock:
            self.commit = len(self.writes)

    def after_commit(self):
        """Every PUT and POST that started after the transition committed."""
        with self.lock:
            return [] if self.commit is None else list(self.writes[self.commit:])

    def wait_put(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(item["_method"] == "PUT" and predicate(item) for item in self.after_commit()):
                return True
            time.sleep(0.01)
        return False

    def adopt_thread(self, before):
        """Remember the listener thread this run started, not a predecessor's."""
        started = [t for t in threading.enumerate() if t.name == "browser-local-channel" and t not in before]
        require(len(started) == 1, f"expected one listener thread, found {started}")
        self.serving = started[0]

    def joined(self, timeout=4.0):
        self.serving.join(timeout)
        return not self.serving.is_alive()

    def wait_commit(self, timeout=5.0):
        deadline = time.monotonic() + timeout
        while self.commit is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.check_hooks()
        require(self.commit is not None, "the listener never reached the decisive window")

    def check_hooks(self):
        if self.hook_error is not None:
            raise SetupError(f"a scenario hook failed: {self.hook_error!r}") from self.hook_error


def _has_lan(payload):
    return bool(payload and payload.get("lan_candidates"))


def _candidates(payload):
    return {(item["host"], item["port"]) for item in (payload or {}).get("lan_candidates") or ()}


def _admission(port):
    """Send the established stream's exact request again and classify the answer.

    The established ``Stream`` is the positive control: the same path, Origin
    and Host were admitted with 200 while the address was live. After the
    withdrawal only a closed socket or the binding's 403 counts as a refusal;
    a timeout, a 503 or any other status is reported as itself.
    """
    import httpx
    from vibe.ui_browser_account_channel import CONNECTION_PATH

    client = httpx.Client(timeout=2, trust_env=False)
    try:
        with client.stream("GET", f"http://{LAN}:{port}{CONNECTION_PATH}", headers={"Origin": ORIGIN}) as response:
            return "admitted" if response.status_code == 200 else f"status {response.status_code}"
    except httpx.TimeoutException:
        return "timeout"
    except (httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadError):
        return "refused"
    finally:
        client.close()


_REFUSED = ("refused", "status 403")


class Stream:
    """An established account stream: the server already sent its preamble."""

    def __init__(self, port):
        import httpx
        from vibe.ui_browser_account_channel import CONNECTION_PATH

        self.client = httpx.Client(timeout=3, trust_env=False)
        self.context = self.client.stream("GET", f"http://{LAN}:{port}{CONNECTION_PATH}", headers={"Origin": ORIGIN})
        response = self.context.__enter__()
        require(response.status_code == 200, f"account stream refused: {response.status_code}")
        self.raw = response.iter_raw()
        require(next(self.raw).startswith(b"AVB2"), "account stream sent no preamble")

    def aborted(self):
        """Only end-of-stream or a reset proves the stream was cut; a timeout does not."""
        import httpx

        try:
            next(self.raw)
        except (StopIteration, httpx.RemoteProtocolError, httpx.ReadError):
            return True
        except httpx.TimeoutException:
            return False
        return False  # More bytes arrived: the stream is still being served.

    def close(self):
        try:
            self.context.__exit__(None, None, None)
        except Exception:  # noqa: BLE001 -- the stream may already be cut
            pass
        self.client.close()


# ---------------------------------------------------------------------------
# Listener transitions x listener consumers.
# ---------------------------------------------------------------------------

def listener_scenario(world, monkeypatch, row):
    """Drive one real listener through ``row``; return what every column observes."""
    https = row == "https_only_stopped"
    lan = row not in ("loopback_only_stopped", "loopback_bind_after_stop", "https_only_stopped")
    run = EndpointRun(world, monkeypatch, lan=lan, https_only=https)
    seen = SimpleNamespace(run=run, withdrawn=set(), aborted=None, refused=None, joined=None, republished=None)
    if row in ("lan_removed", "lan_replaced"):
        run.shutdown_gate = threading.Event()
    ready = threading.Event()  # Set once this run's stop callback exists.
    if row in ("late_bind_after_stop", "loopback_bind_after_stop"):
        # Armed before the listener thread starts: the initial loopback bind
        # can complete before the context yields.
        def late(listener):
            require(ready.wait(5), "the stop callback never became available")
            seen.withdrawn = {(listener.address[0], listener.address[1])}
            run.stop()
            run.mark()

        run.on_bind = ((lambda network: network is not None) if row == "late_bind_after_stop"
                       else (lambda network: network is None), late)
    before = set(threading.enumerate())
    with run.loopback.serving_browser_loopback(controller=world.lifetime) as stop:
        run.stop = stop
        ready.set()
        run.adopt_thread(before)

        def withdraw(payload, interfaces):
            seen.withdrawn = _candidates(payload)
            (host, port), = seen.withdrawn
            stream = Stream(port)
            try:
                run.interfaces = interfaces
                require(run.lan_close_called.wait(5), "the LAN listener was never retired")
                require(run.shutdown_started.wait(5), "the retired listener never began its shutdown")
                # Shutdown is still blocked: the stream must already be cut and
                # the withdrawn address must already refuse a new request.
                seen.aborted = stream.aborted()
                seen.refused = _admission(port)
            finally:
                stream.close()
                run.mark()
                run.shutdown_gate.set()

        if row == "none":
            run.on_put(_has_lan, lambda payload: run.mark())
        elif row == "lan_removed":
            run.on_put(_has_lan, lambda payload: withdraw(payload, []))
        elif row == "lan_replaced":
            run.on_put(_has_lan, lambda payload: withdraw(payload, [IPv4Interface(f"{LAN}/16")]))
        elif row == "listener_stopped":
            run.on_put(_has_lan, lambda payload: (stop(), run.mark()))
        elif row == "loopback_only_stopped":
            run.on_put(lambda payload: True, lambda payload: (stop(), run.mark()))
        elif row == "https_only_stopped":
            # An acknowledged identity-only registration sends nothing, so stop
            # lands as the publisher starts its next registration.
            run.on_register = lambda: (stop(), run.mark())
        elif row in ("lan_removed_during_stop", "lan_replaced_during_stop"):
            def retire(payload):
                # Stop lands as the scan drops the listener from its active
                # maps, before the snapshot replacement and the close.
                seen.withdrawn = _candidates(payload)
                with run.lock:
                    run.interfaces = [] if row == "lan_removed_during_stop" else [IPv4Interface(f"{LAN}/16")]
                    run.on_retire = lambda: (stop(), run.mark())

            run.on_put(_has_lan, retire)
        elif row == "listener_crashed":
            def crash(payload):
                run.crash = True
                require(run.loopback_close_called.wait(5), "the listener never ran its final exit")
                run.mark()

            run.on_put(_has_lan, crash)
        elif row in ("late_bind_after_stop", "loopback_bind_after_stop"):
            pass  # Armed above, before the listener thread started.
        elif row == "close_fault":
            run.close_fault = OSError("fixture: LAN listener close failed")
            run.on_put(_has_lan, lambda payload: run.mark())
        else:
            raise SetupError(row)

        run.wait_commit()
        if row in ("lan_removed", "lan_replaced", "none"):
            gone = seen.withdrawn
            seen.republished = run.wait_put(
                lambda payload: _has_lan(payload) is (row != "lan_removed") and not (_candidates(payload) & gone)
                if row != "none" else True)
        seen.joined = run.joined(2.5) if row not in ("none", "lan_removed", "lan_replaced", "close_fault") else None
        if row == "close_fault":
            stop()
            seen.joined = run.joined(4.0)
        time.sleep(0.3)  # One refresh interval: a live publisher would publish again.
        seen.late_puts = run.after_commit()
    if seen.joined is None:
        seen.joined = run.joined(4.0)
    return seen


_STOPPED = ("listener_stopped", "loopback_only_stopped", "https_only_stopped", "listener_crashed",
            "lan_removed_during_stop", "lan_replaced_during_stop", "loopback_bind_after_stop")


def endpoint_presend(seen, row):
    """No side-effecting PUT or POST starts with a snapshot withdrawn before it was consumed."""
    late = seen.late_puts
    if row in _STOPPED:
        assert not late, f"{len(late)} PUT/POST request(s) started after the listener stopped accepting"
    else:
        stale = [payload for payload in late if _candidates(payload) & seen.withdrawn]
        assert not stale, "a PUT advertised an endpoint after it was withdrawn"


def endpoint_liveness(seen, row):
    """Withdrawal republishes the current snapshot; every exit lets _serve return."""
    if row in ("lan_removed", "lan_replaced", "none"):
        assert seen.republished, "the current endpoint snapshot was never republished"
    assert seen.joined, "the listener thread did not finish after the listener stopped"


def endpoint_listener_close(seen, row):
    """Every adopted listener closes exactly once; a retired one cuts its streams and admits nothing."""
    run = seen.run
    assert seen.joined, "the listener thread did not finish"
    for listener in run.bound:
        if run.close_fault is not None and listener.network is not None:
            continue  # The failing listener cannot close; every other one must.
        calls = run.closes.get(id(listener), [listener, 0, False])
        assert calls[1] == 1, f"listener {listener.address} closed {calls[1]} times"
        assert calls[2], f"listener {listener.address} close never completed"
    if row in ("lan_removed", "lan_replaced"):
        assert seen.aborted, "an established stream on a retired listener was not cut while shutdown waited"
        assert seen.refused in _REFUSED, (
            f"a withdrawn address did not refuse the stream request admitted while live ({seen.refused}) "
            "while shutdown waited")


LISTENER_ROWS = {
    "none": "control: no transition",
    "lan_removed": "vibe/browser_loopback.py:131-142",
    "lan_replaced": "vibe/browser_loopback.py:131-156",
    "listener_stopped": "vibe/browser_loopback.py:193-199,98,116",
    "loopback_only_stopped": "vibe/browser_loopback.py:125-127,193-199",
    "https_only_stopped": "vibe/browser_loopback.py:79,125-126,193-199 (no local listener)",
    "listener_crashed": "vibe/browser_loopback.py:127-128,161-167",
    "late_bind_after_stop": "vibe/browser_loopback.py:145-150",
    "loopback_bind_after_stop": "vibe/browser_loopback.py:89-92 (initial loopback bind)",
    "lan_removed_during_stop": "vibe/browser_loopback.py:133-142 (stop as the listener leaves the active maps, "
                               "before the snapshot replacement and close)",
    "lan_replaced_during_stop": "vibe/browser_loopback.py:133-142,145-156 (replaced network: stop as the listener "
                                "leaves the active maps, before the snapshot replacement and close)",
    "close_fault": "vibe/browser_loopback.py:32-39,164",
}
LISTENER = {
    "endpoint_presend": (endpoint_presend,
                         "vibe/browser_loopback.py:103-110; vibe/browser_channel_identity.py:382-386"),
    "endpoint_liveness": (endpoint_liveness, "vibe/browser_loopback.py:96-121,161-167"),
    "listener_close": (endpoint_listener_close, "vibe/browser_loopback.py:32-39,132-142,161-167"),
}


def listener_expected(row, column):
    if row in ("close_fault", "lan_removed_during_stop", "lan_replaced_during_stop") and column != "listener_close":
        return NA("a close fault or a retirement racing stop occurs after publication has stopped")
    if row == "https_only_stopped" and column == "listener_close":
        return NA("an HTTPS-only Controller binds no local listener")
    return "holds"


# ---------------------------------------------------------------------------
# Endpoint transitions x publication results.
# ---------------------------------------------------------------------------

def _journal():
    from storage import browser_publication

    return browser_publication._read(pending=True)


_FROZEN_PORT = 1029  # The frozen predecessor advertised an endpoint no later snapshot repeats.


def _freeze(world):
    """Leave a frozen endpoint intent: the predecessor's PUT was lost before it landed."""
    from core.mobile_health_contract import MobileError
    from storage.browser_publication import VERIFICATION_PENDING

    world.publication.on, world.publication.fail = "PUT", TimeoutError("fixture: PUT lost before landing")
    try:
        world.publish(loopback_port=_FROZEN_PORT)
    except MobileError as error:
        require(error.code == VERIFICATION_PENDING, f"freezing the intent failed with {error.code}")
    else:
        raise SetupError("the frozen intent was acknowledged")
    world.publication.on = None
    frozen = _journal()
    require(frozen.put is not None and frozen.ack is not None and frozen.ack.publication.controller_generation
            == frozen.high, "the journal holds no frozen intent beside a current acknowledgement")


def _foreign(row):
    """A registration that matches neither the acknowledgement nor the frozen intent."""
    from tests.browser_publication_account import fingerprint

    publication = row["publication"]
    return {**row, "publication": {"controller_generation": publication["controller_generation"] + 7,
                                   "publish_sequence": 1, "fingerprint": fingerprint(["foreign"])}}


def publication_scenario(world, monkeypatch, row, column):
    """One real publisher whose result is consumed after ``row`` withdrew its snapshot."""
    from core import device_channel_release

    https = row == "https_only_stopped"
    if column in ("frozen_high", "frozen_conflict"):
        _freeze(world)
    if column in ("claim_reply", "claim_presend"):
        world.lifetime = device_channel_release.start_browser_controller()
    run = EndpointRun(world, monkeypatch, lan=not https, https_only=https)
    seen = SimpleNamespace(run=run, row=row, withdrawn=set(), target=None, transitioned=False, at=None,
                           reconciled=None, reconciled_call=None, refreshed=False, joined=None)

    def on_call_done(call):
        if not seen.transitioned or call is seen.target or not call["ok"] or (call["lan"] & seen.withdrawn):
            return
        if seen.reconciled_call is None:
            seen.reconciled_call = call
            seen.reconciled = True
        elif not seen.refreshed:
            # Stop synchronously before register() returns to publish() so no
            # later periodic refresh can start and be cut off mid-intent by
            # context teardown.
            seen.refreshed = True
            run.on_call_done = None
            run.stop()

    if row == "lan_removed" and column != "frozen_conflict":
        run.on_call_done = on_call_done

    def transition():
        seen.target = run.inflight
        run.script.clear()
        # The durable state the transition commits against, like World.state().
        seen.at = SimpleNamespace(journal=_journal(), key=identity._read_key())
        if column == "frozen_conflict":
            world.account.row = _foreign(world.account.row)
        if row == "lan_removed":
            seen.withdrawn = set(run.inflight["lan"])
            run.interfaces = []
            require(run.lan_close_called.wait(5), "the LAN listener was never retired")
        else:
            run.stop()
        run.mark()
        seen.transitioned = True

    def target(payload):
        return run.inflight is not None and (https or bool(run.inflight["lan"]))

    # A LAN publisher first publishes without LAN; lose that read so the LAN
    # snapshot is the one that reaches the decisive window.
    lan_first = [] if https else [Step("GET", lambda payload: not run.inflight["lan"], land=False, reply="lost")]
    script = {
        "ack_reply": [Step("PUT", target, act=transition)],
        "ack_writer": [Step("PUT", target, writer=transition)],
        "first_put": lan_first + [Step("GET", target, act=transition)],
        "claim_presend": lan_first + [Step("GET", target, act=transition)],
        "claim_reply": lan_first + [Step("POST", target, act=transition)],
        "readback_landed": [Step("PUT", target, reply="lost"), Step("GET", target, act=transition)],
        "readback_unsent": [Step("PUT", target, land=False, reply="lost"), Step("GET", target, act=transition)],
        "frozen_high": lan_first + [Step("GET", target, act=transition)],
        "frozen_conflict": lan_first + [Step("GET", target, act=transition, late=True)],
        "refusal_409": [Step("PUT", target, land=False, act=transition, reply="refused")],
    }[column]
    run.script = list(script)
    before = set(threading.enumerate())
    with _writer_hook(run.opening_writer), \
            run.loopback.serving_browser_loopback(controller=world.lifetime) as stop:
        run.stop = stop
        run.adopt_thread(before)
        with run.condition:
            run.condition.wait_for(lambda: seen.transitioned and seen.target.get("done"), timeout=8)
        run.check_hooks()
        require(seen.transitioned, "the publication never reached its decisive window")
        require(seen.target.get("done"), "the publication that consumed the window never finished")
        if row == "lan_removed" and column != "frozen_conflict":
            with run.condition:
                run.condition.wait_for(lambda: seen.refreshed, timeout=5)
            run.check_hooks()
        else:
            time.sleep(0.3)  # One refresh interval: a live publisher would publish again.
        seen.late_puts = run.after_commit()
    seen.joined = run.joined(4.0)
    seen.journal = _journal()
    seen.registrar = world.account.row
    seen.leases = list(world.account.lease_writes)
    return seen


def _journal_transition(at, journal, observed):
    """Only verify()'s own transitions, each proved by both halves of the evidence.

    Result writes (conflict, the high fence, an acknowledgement) must not be
    decided for a withdrawn snapshot, except that a winner stays as history
    when an intent or claim frozen at the transition predicts it and a
    successful reply delivered to this call (``observed``) shows the account
    holding it. A foreign observation proves nothing. Pre-send PUT and claim
    intent records are not result application; the own-call zero-send check
    judges what they may lead to.
    """
    assert not journal.conflict, "the stale publication result wedged the journal as a conflict"
    assert journal.high == at.high, "the stale publication advanced the journal's high-water generation"

    def proved(value):
        local = value is not None and ((at.put is not None and at.put.matches(value))
                                       or (at.claim is not None and value == at.claim.result()))
        return local and value in observed

    if journal.ack != at.ack:
        assert proved(journal.ack), \
            "the stale publication recorded an acknowledgement the frozen evidence and the peer reply do not prove"
    # verify(): a proved claim settles an older PUT (83-85, 142-145); an exact
    # known PUT settles itself and makes the claim impossible (149-152); a
    # durable ack settles its intents once the peer shows it again (125-131).
    settled = proved(journal.ack)
    if journal.put != at.put:
        assert journal.put is None and settled or journal.put is not None and (at.put is None or settled), \
            "the stale publication dropped or replaced an unsettled intent"
    if journal.claim != at.claim:
        assert journal.claim is None and settled or journal.claim is not None and at.claim is None, \
            "the stale publication dropped or replaced an unsettled claim"


def publication_result(seen, row, column):
    """No stale side effect or durable decision; the result is a typed pending; recovery reconciles."""
    from core.browser_publication_contract import observation
    from core.mobile_health_contract import MobileError
    from storage.browser_publication import VERIFICATION_PENDING

    target, at = seen.target, seen.at
    if row == "lan_removed":
        stale = [payload for payload in seen.late_puts if _candidates(payload) & seen.withdrawn]
        assert not stale, "a request advertised the withdrawn endpoint after it was withdrawn"
    else:
        assert not seen.late_puts, "a PUT or POST was sent after the listener stopped accepting"
    assert not target["ok"], "a publication that consumed a withdrawn endpoint snapshot was reported as current"
    assert isinstance(target["error"], MobileError) and target["code"] == VERIFICATION_PENDING, \
        f"the stale publication ended as {target['code']}, not a typed verification-pending result"
    # The result's own durable effects, read when it returned, before recovery ran.
    assert target["key"] == at.key, "the stale publication result rewrote or cleared the local receipt"
    _journal_transition(at.journal, target["journal"], target.get("observed", []))
    # The withdrawn snapshot's own call: nothing it had not sent before the
    # withdrawal may leave afterwards, including a claim the next snapshot
    # would also need.
    own = seen.run.writes[seen.run.commit:target["writes_end"]]
    assert not own, f"the withdrawn snapshot sent {[item['_method'] for item in own]} after its withdrawal"
    if row == "lan_removed" and column != "frozen_conflict":
        assert seen.reconciled, "the current endpoint snapshot was never published after the withdrawal"
        assert seen.refreshed, "the live publisher did not complete a refresh after reconciliation"
        for journal in (seen.reconciled_call["journal"], seen.journal):
            assert journal.put is None and journal.claim is None, "recovery left an unsettled publication intent"
        assert seen.journal.ack == observation({"registration": seen.registrar}), \
            "the local acknowledgement is not the account's current registration"
        assert not (_candidates(seen.leases[-1]) & seen.withdrawn), "the account still advertises the removed endpoint"
    assert seen.joined, "the listener thread did not finish"


PUBLICATION_ROWS = {
    "lan_removed": "vibe/browser_loopback.py:131-142 (withdraws a published LAN endpoint)",
    "listener_stopped": "vibe/browser_loopback.py:193-199 (stop with a LAN endpoint published)",
    "https_only_stopped": "vibe/browser_loopback.py:79,193-199 (identity-only publication)",
}
PUBLICATION = {
    "ack_reply": (publication_result, "vibe/browser_publication_recovery.py:58-73 (PUT reply)"),
    "ack_writer": (publication_result, "vibe/browser_channel_identity.py:400-405 (journal commit writer)"),
    "first_put": (publication_result, "vibe/browser_publication_recovery.py:121-141 (GET-null, first PUT)"),
    "claim_presend": (publication_result, "vibe/browser_publication_recovery.py:121-124,171-172 (GET before a "
                      "new Controller's claim)"),
    "claim_reply": (publication_result, "vibe/browser_publication_recovery.py:75-85 (claim POST reply)"),
    "readback_landed": (publication_result, "vibe/browser_publication_recovery.py:121-160 (GET after a landed, "
                        "lost reply)"),
    "readback_unsent": (publication_result, "vibe/browser_publication_recovery.py:121-170 (GET after a PUT that "
                        "never landed)"),
    "frozen_high": (publication_result, "vibe/browser_publication_recovery.py:121-124,160-172 (frozen intent "
                    "fenced by a high-water claim)"),
    "frozen_conflict": (publication_result, "vibe/browser_publication_recovery.py:121-124,160-161 (observation "
                        "matching neither the acknowledgement nor the frozen intent)"),
    "refusal_409": (publication_result, "vibe/browser_channel_identity.py:318-333,389-396 (late 409 CLEAR)"),
}
_DOCS = {
    "ack_reply": "Endpoint PUT: the account reply is held while the snapshot is withdrawn.",
    "ack_writer": "Endpoint PUT: the snapshot is withdrawn as the journal commit opens its SQLite writer.",
    "first_put": "First publication with no registration: the GET-null reply is held while the snapshot is "
                 "withdrawn, before the first PUT.",
    "claim_presend": "Claim by a new Controller: the GET reply is held while the snapshot is withdrawn, before "
                     "the claim POST.",
    "claim_reply": "Claim by a new Controller: the POST reply is held while the snapshot is withdrawn.",
    "readback_landed": "A landed PUT whose reply was lost: the settling GET reply is held.",
    "readback_unsent": "A PUT lost before landing: the settling GET reply is held.",
    "frozen_high": "A frozen predecessor intent: the decisive GET reply is held while the snapshot is withdrawn, "
                   "before the high-water bump and its claim.",
    "frozen_conflict": "A frozen predecessor intent: the decisive GET observes a foreign registration that lands "
                       "after the snapshot is withdrawn.",
    "refusal_409": "A definitive 409 for the PUT arrives after the snapshot was withdrawn.",
}
_CACHED_ACK = ("the cached identity-only acknowledgement sends nothing; first_put, claim_presend, claim_reply and "
               "the frozen-intent columns reach the account")  # Not repeated for this fixture.


def publication_expected(row, column):
    if row == "https_only_stopped" and column in ("ack_reply", "ack_writer", "readback_landed",
                                                   "readback_unsent", "refusal_409"):
        return NA(_CACHED_ACK)
    return PENDING


def publication_doc(column):
    return _DOCS[column]


class _writer_hook:
    """Call ``hook`` whenever a thread is about to open a SQLite writer."""

    def __init__(self, hook):
        self.hook = hook

    def _before(self, conn, cursor, statement, *args):
        if statement.strip().upper() == "BEGIN IMMEDIATE":
            self.hook()

    def __enter__(self):
        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        event.listen(Engine, "before_cursor_execute", self._before)
        return self

    def __exit__(self, *exc):
        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        event.remove(Engine, "before_cursor_execute", self._before)
