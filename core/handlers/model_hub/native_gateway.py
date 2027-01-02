"""Live Vibey launch and one-attempt Responses transport. No client-defined route or commit."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, ExitStack
from dataclasses import dataclass, replace
import json
import logging
import secrets

from aiohttp import web

from config.v2_config import ModelHubConfig, ModelHubSourceConfig
from vibe.model_hub_runtime import native_responses_wire as wire
from vibe.model_hub_runtime.supervisor import EngineUnavailableError
from .adapter import RawCallOutcome, RawOutcomeKind
from .async_owner import run_owned_in_thread
from .capability_evidence import identity_digest
from .classification import ResolutionDecision
from .hosted_admission import PIN_SOURCE_HEADER
from .native_content import classify, pin_headers, replayable_search_event
from .native_error import ReceivedUpstreamError
from .native_refusal import NativeRefusal, PendingFirstBind
from .native_turn_authority import TurnWitness, read_witness
from .revocations import InvalidRevocationJournal
from .resolver import resolve_model_hub_turn
from .responses_sockets import AmbiguousWrite, AuthorizedTurn, Binding, NotSent, Parent, ResponsesSocketPool
from .stream_wire import extract_protocol_usage

GRANT_HEADER = "x-avibe-responses-grant"
HANDBACK_HEADER = "x-avibe-responses-handback"
FRESH = {"disposition": "not_sent", "require_fresh_grant": True}
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
# How long a Source that failed here one, two, three ... times in a row is served over HTTP only. Many relays speak
# Responses but no WebSocket: without this every request would first try, and a silent one would cost 30 s each time.
_REST_SECONDS = (60, 600, 3600, 21600)
_SEARCHED = "searched"
# How long a Source that has not answered here yet may stay silent after the first write. An answer begins at once
# (``response.created``); a proxy that takes the connection and knows nothing of it would hold a person for 600 s.
_FIRST_SIGN_SECONDS = 120
# Every request reads the engine's route under one lock, for some milliseconds. Two that meet wait for each other. An engine
# that is being replaced holds it longer, and nobody stands behind that.
_PATIENCE = (0.005,) * 50

logger = logging.getLogger(__name__)


@dataclass(frozen=True, repr=False)
class _Launch:
    secret: str
    witness: TurnWitness
    authorized: AuthorizedTurn
    requested: str
    identity: str
    credential_ref: str
    handback: str | None = None
    pinned_handback: bool = False


def _line(value):
    return (json.dumps(value, allow_nan=False, separators=(",", ":")) + "\n").encode()


def _result(value, status=200):
    return web.Response(status=status, body=_line(value), content_type="application/x-ndjson", headers=_HEADERS)


def _request(raw, model, pins, source):
    envelope = json.loads(raw, object_pairs_hook=wire._object)
    if not isinstance(envelope, dict) or set(envelope) != {"request", "parent"}:
        raise NotSent
    body, parent = envelope["request"], envelope["parent"]
    if (
        not isinstance(body, dict)
        or body.get("model") != model
        or body.get("stream") is not True
        or not isinstance(body.get("input"), list)
        or body.get("store") is not False
        or body.keys() & {"native_responses_grant", "authorization", "headers", "source", "auth_index", "receipt"}
    ):
        raise NotSent
    if parent is not None:
        if (
            not isinstance(parent, dict)
            or set(parent) != {"association", "response"}
            or not all(isinstance(v, str) and 0 < len(v) <= 1024 for v in parent.values())
        ):
            raise NotSent
        parent = Parent(**parent)
    content = classify(body, pins, source)
    if content.refusals:
        raise NotSent
    return body, parent, content


class NativeGateway:
    def __init__(self, gateway):
        self.gateway = gateway
        self.pool = ResponsesSocketPool()
        self.launches: dict[str, _Launch] = {}
        self.pending: set[str] = set()
        # Source identity, or that and _SEARCHED: failures in a row, and until when. A Source that refuses only a
        # conversation with a search in it still serves all others here.
        self.resting: dict[str | tuple[str, str], tuple[int, float]] = {}
        self.proven: set[str | tuple[str, str]] = set()  # Those whose last call here was answered.
        self.closed = False

    def _live(self, token, turn):
        return self.gateway.correlation.live_hosted_turn(
            backend="vibey", token=token, request_metadata={"avibe_turn_id": turn}
        )

    def _owns(self, token, turn, launch):
        return (
            not self.closed
            and self.launches.get(turn) is launch
            and self._live(token, turn) is not None
            and self.gateway.correlation.credential_scope("vibey", token) == "vibey:" + launch.witness.session
        )

    @staticmethod
    def _witness(witness):
        return read_witness(witness.session, witness.turn, witness.delivery)

    async def admit(self, launch, context, scope, turn, *, first_bind=None):
        service = self.gateway.service
        adapter = service.adapter
        supervisor = getattr(adapter, "supervisor", None)
        if not getattr(supervisor, "native_responses_enabled", False):
            return NativeRefusal.NO_GENERATION
        if self.closed:
            return NativeRefusal.GATEWAY_CLOSED
        if not scope.startswith("vibey:"):
            return NativeRefusal.SCOPE
        data = getattr(context, "platform_specific", None) or {}
        session = scope.removeprefix("vibey:")
        token = launch.gateway_token
        if launch.channel != "hub":
            return NativeRefusal.ROUTE
        if self._rests(launch.source_identity):
            return NativeRefusal.RESTING
        if not token:
            return NativeRefusal.TOKEN
        if self._live(token, turn) is None:
            return NativeRefusal.TURN
        if self.gateway.correlation.credential_scope("vibey", token) != scope:
            return NativeRefusal.SCOPE
        if data.get("turn_token") != turn:
            return NativeRefusal.TURN_CONTEXT
        if data.get("agent_session_id") != session:
            return NativeRefusal.SESSION
        if self.gateway.correlation.turn_speed(turn) is not None:
            return NativeRefusal.TIER
        witness = await run_owned_in_thread(
            read_witness,
            session,
            turn,
            data.get("delivery_id"),
            first_bind is not None,
        )
        if witness is None:
            return NativeRefusal.WITNESS
        if first_bind is not None and witness != first_bind[0]:
            return NativeRefusal.FIRST_BIND
        route = await run_owned_in_thread(supervisor.native_route, launch.source_id, launch.target_model)
        if route is None:
            return NativeRefusal.PROJECTION
        if first_bind is not None and (route != first_bind[1] or route.connection is not first_bind[1].connection):
            return NativeRefusal.STALE_ROUTE
        config = await run_owned_in_thread(self._read_authority_config)
        async with service._mutation_lock, adapter._routing_lock:
            for pause in _PATIENCE:
                if (current := supervisor.native_route_current(route)) is not None:
                    break
                await asyncio.sleep(pause)
            if not current:
                return NativeRefusal.STALE_ROUTE
            source = self._source(config, launch.requested_model, route, launch.source_identity, token=token)
            if isinstance(source, NativeRefusal):
                return source
            if self._live(token, turn) is None:
                return NativeRefusal.TURN
            if self.closed:
                return NativeRefusal.GATEWAY_CLOSED
            if first_bind is not None and turn in self.launches:
                return NativeRefusal.FIRST_BIND  # Never replace a later resolve's grant with a pending check.
            if turn not in self.launches and len(self.launches) >= 256:
                return NativeRefusal.CAPACITY
            if witness.first_bind_cut is not None:
                # No secret or registry slot for an unbound Session. Authorize only after reading
                # the exact expected self-bind, with the original input, cut events, parent and route.
                expected = replace(witness, cut=witness.first_bind_cut, first_bind_cut=None)
                consumed = False

                async def finish():
                    nonlocal consumed
                    if consumed:
                        return NativeRefusal.FIRST_BIND
                    consumed = True  # No retry, including after cancellation/refusal.
                    return await self.admit(launch, context, scope, turn, first_bind=(expected, route))

                return PendingFirstBind(finish)
            binding = Binding(
                session,
                witness.cut,
                source.id,
                launch.source_identity,
                route.launch,
                route.engine_version,
                route.model,
                route.routed_model,
            )
            secret = secrets.token_urlsafe(32)
            self.launches[turn] = _Launch(
                secret,
                witness,
                AuthorizedTurn(turn, binding, witness.predecessor),
                launch.requested_model,
                launch.source_identity,
                route.credential_ref,
            )
            return secret

    def _read_authority_config(self) -> ModelHubConfig | NativeRefusal:
        """Worker only: the config and revocation journal can both require file and lock I/O."""
        service = self.gateway.service
        try:
            config = service.store.load()
        except OSError:
            return NativeRefusal.CONFIG_READ
        except ValueError:
            return NativeRefusal.CONFIG_INVALID
        if not isinstance(config, ModelHubConfig):
            return NativeRefusal.CONFIG_INVALID
        try:
            pending = service.revocations.list()
        except (InvalidRevocationJournal, ValueError):
            return NativeRefusal.REVOCATION_INVALID
        except OSError:
            return NativeRefusal.REVOCATION_READ
        return NativeRefusal.REVOCATION_PENDING if pending else config

    def _source(self, config, requested, route, identity, generation=None, *, token) -> ModelHubSourceConfig | NativeRefusal:
        # Loop only: combine the fresh file snapshot with current, loop-owned recovery state.
        service = self.gateway.service
        if isinstance(config, NativeRefusal):
            return config
        if not service._engine_synced:
            return NativeRefusal.SYNC
        if config.agents["vibey"].mode != "hub":
            return NativeRefusal.MODE
        recovery = service.recovery.annotations(config)
        key = route.source, route.model
        if service.recovery.owns_claim(*key, generation) and key in recovery:
            recovery[key] = replace(recovery[key], in_flight=False)
        prepared = self.gateway.correlation.prepared_gateway_route(backend="vibey", token=token)
        plan = resolve_model_hub_turn(
            config, "vibey", requested, now=service.now(), supply_channel="hub", live_recovery=recovery,
            reasoning_effort=prepared.routing_effort if prepared else None,
        )
        hop = next(iter(plan.candidate_hops), None)
        if hop is None or hop.source is None:
            return NativeRefusal.NO_HOP
        if (hop.source_id, hop.model_id) != (route.source, route.model):
            return NativeRefusal.HOP
        if hop.source.kind != "api_key":
            return NativeRefusal.KIND
        if hop.source.protocol != "openai_responses":
            return NativeRefusal.PROTOCOL
        if hop.source.credential_ref != route.credential_ref:
            return NativeRefusal.CREDENTIAL
        if identity_digest(hop.source) != identity:
            return NativeRefusal.IDENTITY
        return hop.source

    def _rests(self, identity):
        return self.resting.get(identity, (0, 0.0))[1] > self.gateway.service.recovery.monotonic()

    def _learn(self, identity, binding, kind, *, parent, sent, failed, frame_bytes=0, why=None):
        """Rest a Source whose connection failed, and forget it with the next answer. An ended parent is no failure.

        ``why`` is one of our own labels, never a provider's text: what it said, or who let go.
        """
        if kind == "committed":
            self.resting.pop(identity, None)
            self.proven.add(identity)
            if parent is not None:
                logger.info(
                    "Model Hub sent only what is new: source=%s model=%s bytes=%s",
                    binding.source, binding.model, frame_bytes,
                )
            return
        if not sent or not (failed or kind == "unknown" or (parent is None and kind in ("not_sent", "not_begun"))):
            return
        now = self.gateway.service.recovery.monotonic()
        failures, until = self.resting.get(identity, (0, 0.0))
        if until > now:
            return  # It broke off together with the one that began this rest. A line that is cut once is one failure.
        self.proven.discard(identity)
        failures += 1
        seconds = _REST_SECONDS[min(failures, len(_REST_SECONDS)) - 1]
        self.resting[identity] = (failures, now + seconds)
        logger.info(
            "Model Hub sends whole conversations for %s s: source=%s model=%s reason=%s why=%s%s",
            seconds, binding.source, binding.model, "provider_error" if failed else kind, why or "-",
            " (only those with a search in them)" if isinstance(identity, tuple) else "",
        )

    def _revoke(self, grant):
        # A late request must never revoke the successor that now owns the turn.
        if self.launches.get(grant.witness.turn) is grant:
            del self.launches[grant.witness.turn]
        return FRESH

    def _offer_http(self, token, grant, pinned):
        """Convert—not copy—one live launch to a single-use full-HTTP handback."""
        turn = grant.witness.turn
        if not self._owns(token, turn, grant):
            return FRESH
        marker = secrets.token_hex(16)
        self.launches[turn] = replace(grant, secret="", handback=marker, pinned_handback=pinned)
        return {**FRESH, "http_handback": marker}

    def handback_for(self, request, token):
        turns = request.headers.getall("x-avibe-turn-id", [])
        markers = request.headers.getall(HANDBACK_HEADER, [])
        if len(turns) != 1 or len(markers) != 1 or len(markers[0]) != 32 or not markers[0].isascii():
            return None
        grant = self.launches.get(turns[0])
        if (grant is None or grant.handback is None or not secrets.compare_digest(markers[0], grant.handback)
                or not self._owns(token, turns[0], grant)):
            return None
        expected = ((PIN_SOURCE_HEADER, grant.authorized.binding.source),) if grant.pinned_handback else ()
        if pin_headers(request.headers) != expected:
            return None
        return grant

    async def take_handback(self, request, token, turn, model, requested):
        grant = self.handback_for(request, token)
        if (grant is None or grant.witness.turn != turn or grant.authorized.binding.model != model
                or grant.requested != requested):
            return False
        current = await run_owned_in_thread(self._witness, grant.witness)
        # A full body does not reference the old parent. Context staging can change
        # its cut or predecessor after launch without changing who owns this input.
        if current is None or current.input_owner != grant.witness.input_owner or not self._owns(token, turn, grant):
            return False
        # The consuming POST still uses ordinary routing and its current credential. It
        # cannot fall through to a credential-only uncorrelated route or reuse this marker.
        self.ordinary("vibey:" + grant.witness.session)
        return True

    def ordinary(self, scope):
        if scope and scope.startswith("vibey:"):
            session = scope.removeprefix("vibey:")
            self.pool.invalidate(session)
            # A native request can still be reading its body when ordinary transport supersedes it.
            for launch in tuple(self.launches.values()):
                if launch.witness.session == session:
                    self._revoke(launch)

    def finish(self, turn, canceled):
        grant = self.launches.pop(turn, None)
        if grant is not None and canceled:
            self.pool.invalidate(grant.witness.session)

    def close(self):
        self.closed = True
        self.launches.clear()
        self.pool.close()

    async def handle(self, request):
        token = self.gateway._authorized_token(request, "vibey")
        if token is None:
            return _result(FRESH, 401)
        turns = request.headers.getall("x-avibe-turn-id", [])
        grants = request.headers.getall(GRANT_HEADER, [])
        turn = turns[0] if len(turns) == 1 else ""
        grant = self.launches.get(turn)
        if (
            grant is None
            or grant.handback is not None
            or len(grants) != 1
            or not grants[0].isascii()
            or not secrets.compare_digest(grants[0], grant.secret)
            or not self._owns(token, turn, grant)
        ):
            return _result(FRESH)
        session = grant.witness.session
        if session in self.pending:
            # A concurrent owner may already have sent this logical request.
            return _result({"disposition": "not_sent"})
        pins = pin_headers(request.headers)
        if pins and pins != ((PIN_SOURCE_HEADER, grant.authorized.binding.source),):
            return _result({'disposition': 'not_sent'})
        if len(self.pending) >= 32:
            return _result(self._offer_http(token, grant, bool(pins)))
        if (
            request.content_length is None
            or request.content_length > 64 << 20
            or request.headers.get("Content-Encoding", "identity").lower() != "identity"
        ):
            return _result({"disposition": "not_sent"})
        self.pending.add(session)
        try:
            with self.gateway._own_turn_call(turn):
                try:
                    raw = await asyncio.wait_for(request.read(), timeout=20)
                    binding = grant.authorized.binding
                    body, parent, content = await run_owned_in_thread(_request, raw, binding.model, pins, binding.source)
                except (ValueError, RecursionError, NotSent, asyncio.TimeoutError, web.HTTPRequestEntityTooLarge):
                    return _result({"disposition": "not_sent"} if self._owns(token, turn, grant) else FRESH)
                # The parse-error path above cannot reinterpret a model attempt or start a second response.
                return await self._exchange(request, token, grant, body, parent, content)
        finally:
            self.pending.discard(session)

    async def _exchange(self, request, token, grant, body, parent, content):
        service = self.gateway.service
        search = content.search
        learns = (grant.identity, _SEARCHED) if content.searched else grant.identity
        adapter = service.adapter
        turn, binding = grant.witness.turn, grant.authorized.binding
        outcome = None
        response = None
        usage = None
        visible = False
        reusable = True
        work = None
        received = why = None
        gen = route = source = release_transport = None
        ended_here = False
        disposition = {"disposition": "unknown"}  # Including cancellation or unexpected loss after send starts.
        registry = self.gateway.correlation
        terminal = registry.gateway_terminalizer(backend="vibey", token=token, request_metadata={"avibe_turn_id": turn})
        with terminal, ExitStack() as owned:
            if (
                terminal.turn_id != turn
                or terminal.resolution_model(binding.model) != grant.requested
                or terminal.primary_origin is None
            ):
                terminal.hand_back()
                return _result(self._revoke(grant))

            # A delta may only continue the same declaration/pin policy as the committed physical connection.
            authorized = replace(grant.authorized, binding=replace(binding, tool_policy="pinned_search")) if search else grant.authorized

            def live():
                return authorized if self._owns(token, turn, grant) else None

            async def snapshot():
                if await run_owned_in_thread(self._witness, grant.witness) != grant.witness:
                    raise NotSent
                route = await run_owned_in_thread(adapter.supervisor.native_route, binding.source, binding.model)
                if (
                    route is None
                    or route.credential_ref != grant.credential_ref
                    or route.engine_version != binding.engine_version
                    or route.launch != binding.engine_generation
                    or route.routed_model != binding.routed_model
                ):
                    raise NotSent
                return route, await run_owned_in_thread(self._read_authority_config)

            def validate(route, config):
                if live() is None or registry.turn_speed(turn) is not None:
                    raise NotSent
                source = self._source(config, grant.requested, route, grant.identity, gen, token=token)
                if not isinstance(source, ModelHubSourceConfig):
                    raise NotSent
                if search:
                    # The original wire pin was matched to this binding before parsing. Resolve it as HTTP does,
                    # against immutable launch provenance, then re-read the Turn's policy and current call evidence.
                    primary = terminal.primary_origin
                    frozen = registry.turn_hosted_tools(turn)
                    if (terminal.pinned_hop(binding.source, None) != (route.source, route.model)
                            or primary.identity != grant.identity or frozen is None):
                        raise NotSent
                    policy = service.hosted_tools_for_hop(source, binding.model, frozen).get('web_search', {})
                    if policy.get('declaration') != {'type': 'web_search'}:
                        raise NotSent
                return source

            async def settled(step, *, under_locks=False):
                """Go on with a fresh snapshot, with no suspension between its last check and ``step``. Whoever reads or
                settles the same at this moment is waited for, with a new snapshot each time; a drain is not."""
                locks = service._mutation_lock, adapter._routing_lock
                for pause in _PATIENCE:
                    latest = await snapshot()
                    async with AsyncExitStack() as held:
                        if under_locks:
                            for lock in locks:
                                await held.enter_async_context(lock)
                        busy = not under_locks and any(lock.locked() for lock in locks)
                        current = None if busy else adapter.supervisor.native_route_current(latest[0])
                        if current:
                            return step(*latest)
                    if current is False:
                        break
                    await asyncio.sleep(pause)
                raise NotSent

            async def before_write():
                # Encoding and READY are complete. Do not queue a retained transport behind a drain.
                def ready(route, config):
                    validate(route, config)
                    if search and not registry.claim_pinned_identity(turn, binding.source, grant.identity, False):
                        raise NotSent

                await settled(ready)

            async def commit_check():
                # observe calls us only after a matched engine commit AND provider terminal. There
                # is no more engine I/O. Release transport ownership before refreshing snapshots;
                # a lifecycle drain never depends on a request waiting for its locks. Pool
                # ownership continues through disposition.
                nonlocal reusable
                release_transport()
                # The engine receipt names the previous write, not a new admission. A snapshot
                # comparison suffices here; each later write separately revalidates authority.
                try:
                    validate(*(await snapshot()))
                except NotSent:
                    if live() is None:
                        raise
                    # The answer is whole, paid for and already read. HTTP would keep it too. What has changed since
                    # only forbids building on it: the next request sends the whole conversation.
                    reusable = False

            async def emit(event):
                nonlocal visible, usage, reusable
                visible = True
                if search and reusable:
                    reusable = await run_owned_in_thread(replayable_search_event, event)
                report = extract_protocol_usage("openai_responses", event)
                if report is not None:
                    usage = report if usage is None else usage.merge(report)
                terminal.mark_stream_started()
                await response.write(await run_owned_in_thread(_line, {"event": event}))

            try:
                def begin(snapshot_route, config):
                    nonlocal route, source, work, release_transport, gen
                    if self._rests(learns):
                        raise NotSent
                    route = snapshot_route
                    source = validate(route, config)
                    work = owned.enter_context(self.pool.turn(live, parent))
                    try:
                        lease = adapter._engine_admission.retain()
                    except EngineUnavailableError:
                        # Refused at lease acquisition, before any dial or model write. Do not
                        # translate this exception around submit/observe: there it is ambiguous.
                        raise NotSent from None
                    release_transport = adapter._acquire_transport(lease)  # idempotent on every exit
                    owned.callback(release_transport)
                    lease.abort = lambda: self.pool.invalidate(binding.session)
                    gen = service._reserve_settlement_generation(source.id, source=source, model_id=binding.model)
                    if not service.recovery.claim(source, binding.model, gen):
                        raise NotSent
                    owned.callback(service.recovery.release, source.id, binding.model, gen)

                await settled(begin, under_locks=True)
                if work.ready is None:
                    work.bind_ready(await wire.negotiate(work, await wire.dial(route), route))
                event_id = await wire.submit(work, body, work.ready, parent, before_write)
                terminal.begin_attempt(
                    source_id=binding.source,
                    resolved_model_id=binding.model,
                    channel="hub",
                    via_mapping=False,
                    origin=terminal.primary_origin,
                )
                response = web.StreamResponse(
                    headers={
                        **_HEADERS,
                        "Content-Type": "application/x-ndjson",
                        **terminal.primary_origin.response_headers(),
                    }
                )
                await response.prepare(request)
                result = await wire.observe(
                    work, event_id, work.ready, parent, emit, commit_check,
                    **({} if learns in self.proven else {"first_wait": _FIRST_SIGN_SECONDS}),
                )
                if isinstance(result, ReceivedUpstreamError):
                    received = result
                    disposition = received.disposition()
                    why = f"{received.code}:{received.status}"
                else:
                    disposition = result
                    if disposition['disposition'] == 'committed' and not reusable:
                        # A successful call still settles and reaches the transcript. Its physical connection
                        # and server-side parent are retired before returning the receipt, even to a raw caller.
                        self.pool.invalidate(binding.session)
                        disposition['reusable'] = False
            except NotSent:
                ended_here = True  # After the write only our own authority says this.
                disposition = {"disposition": "unknown"} if work is not None and work.attempted else FRESH
            except AmbiguousWrite as lost:
                why = str(lost) or None
                # A Stop, a reader that has gone or a replaced engine says nothing about the Source.
                ended_here = (not self._owns(token, turn, grant) or request.transport is None
                              or request.transport.is_closing() or not adapter.supervisor.native_route_current(route))
                disposition = {"disposition": "unknown"}
            finally:
                if work is not None and work.attempted:
                    committed = disposition["disposition"] == "committed"
                    if committed and service.recovery.owns_claim(binding.source, binding.model, gen):
                        await service._record_recovery_success(
                            binding.source, gen, backend="vibey", model_id=grant.requested, target_model_id=binding.model,
                        )
                    if received or disposition["disposition"] == "unknown":
                        # A terminal post-write failure is never another native create capability.
                        self._revoke(grant)
                    status = (received.status or None) if received else None
                    outcome = RawCallOutcome(
                        kind=(RawOutcomeKind.SUCCESS if committed else RawOutcomeKind.HTTP_ERROR
                              if received and status is not None else RawOutcomeKind.PROTOCOL_ERROR),
                        model_id=binding.model,
                        source_id=binding.source,
                        http_status=200 if committed else status,
                        error_code=received.classification_code if received else None,
                        redacted_message=None,
                        stream_started=visible,
                        usage=usage,
                        recovery_verified=committed,
                    )
                    await service._meter_call(
                        source_id=binding.source, model_id=binding.model, outcome=outcome, observed=None
                    )
                    if received:
                        # Classification can acquire the engine and mutation locks. The strict
                        # stream is terminal: retire it and release its transport before re-entry.
                        owned.close()
                        listed = any(model.id == binding.model and not model.retired for model in source.models)
                        decision = await service._classify_source_outcome(source, outcome, inventory_member=listed)
                        if decision.reason is not None:
                            await service._settle_fallback_source(
                                source, decision, backend="vibey", model_id=grant.requested, target_model_id=binding.model,
                                settlement_generation=gen, outcome=outcome,
                            )
                        terminal.finish_attempt(outcome=outcome, decision=replace(decision, action="surface"))
                    elif committed or disposition["disposition"] == "unknown":
                        terminal.finish_attempt(
                            outcome=outcome, decision=ResolutionDecision("return" if committed else "surface")
                        )
                    else:
                        terminal.hand_back()
                else:
                    terminal.hand_back()
            kind = disposition["disposition"]
            if not ended_here:
                self._learn(
                    learns, binding, kind, parent=parent, sent=work is not None and work.attempted,
                    failed=received is not None, frame_bytes=disposition.get("frame_bytes", 0), why=why,
                )
            if kind in ("not_sent", "not_begun"):
                # No answer has begun. Ordinary HTTP sends the full request, and a refusal is classified,
                # explained and moved to the next Source there, not a second time here.
                owned.close()
                disposition = self._offer_http(token, grant, search)
                if "http_handback" in disposition:
                    disposition["disposition"] = kind
            if response is None:
                return _result(disposition)
            await response.write(_line(disposition))
            await response.write_eof()
            return response
