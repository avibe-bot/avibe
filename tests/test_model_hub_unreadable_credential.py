"""One stored credential that certainly cannot be opened leaves the other Sources running.

The metadata, transactions, filesystem, supervisor and adapter are real. Only the Rust
custody boundary (``custody``) and the engine binary (``_fixture_supervisor``) are fixtures.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

from config.v2_config import (
    ModelHubModelConfig,
    ModelHubRouteConfig,
    ModelHubRouteHopConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
)
from core.handlers.model_hub.oauth import OAuthFlowState
from core.handlers.model_hub.provenance import render_turn_outcome_copy
from core.handlers.model_hub.service import ModelHubError
from tests.test_model_hub_runtime import _binding, _fixture_supervisor, _key_routes
from tests.test_model_hub_system_secrets import _envelopes, _record, _storage_adapter, custody  # noqa: F401
from vibe import api, system_secrets
from vibe.avault_agent import AvaultAgentClient
from vibe.i18n import t as i18n_t
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.client import EngineClient
from vibe.model_hub_runtime.state import EngineCredentialDamagedError, EngineCredentialStorageError, EngineStateError

ORIGIN = "https://api.example.test/v1"
DAMAGED = "src_damaged123"
GOOD = "src_healthy123"
ADDED = "src_another123"
CERTAIN = ["record_missing", "record_broken", "envelope_missing", "envelope_broken", "corrupt_envelope", "key_mismatch",
           "invalid_domain", "record_hollow"]


def _damage(store, ref, how, monkeypatch):
    if how == "record_missing":
        _record(store, ref).unlink()
    elif how in {"record_broken", "record_hollow"}:
        _record(store, ref).write_text("{not-json" if how == "record_broken" else "{}")
    elif how in {"envelope_missing", "envelope_broken"}:
        [envelope] = _envelopes().glob(f"{ref}.*")
        envelope.unlink() if how == "envelope_missing" else envelope.write_text("{not-json")
    else:
        unseal = api.avault_system_unseal

        def verdict(key, envelope):
            if key == f"sys.model_hub.source.{ref}.api_key":
                raise api.AvaultSystemEnvelopeError(how)
            return unseal(key, envelope)

        monkeypatch.setattr(api, "avault_system_unseal", verdict)


def _custody_files(store, ref):
    """Every stored byte of one credential, by file name."""
    paths = [*store.root.glob(f"credentials/{ref}*"), *_envelopes().glob(f"{ref}.*")]
    return {path.name: path.read_bytes() for path in paths}


@pytest.fixture
def hub(custody, tmp_path):  # noqa: F811
    supervisor, store = _fixture_supervisor(tmp_path / "real")
    yield supervisor, store, CLIProxyEngineAdapter(supervisor=supervisor, state_store=store)
    supervisor.stop()


def _served(supervisor):
    return EngineClient(supervisor._connection).list_model_ids()


@pytest.mark.reap_processes
@pytest.mark.parametrize("damaged_first", [True, False], ids=["first", "last"])
@pytest.mark.parametrize("how", CERTAIN)
def test_an_unreadable_source_is_left_out_and_stays_as_it_was(hub, monkeypatch, how, damaged_first):
    supervisor, store, adapter = hub
    damaged_ref, good_ref, added_ref = (
        store.store_api_key(value, base_url=ORIGIN) for value in ("fixture-damaged", "fixture-good", "fixture-added")
    )
    damaged = _binding(damaged_ref, source_id=DAMAGED, model_ids=("model-a", "model-b"), route_model_ids=("model-c",))

    def ordered(*others):
        return [damaged, *others] if damaged_first else [*others, damaged]

    good = _binding(good_ref, source_id=GOOD)
    store.sync_sources(ordered(good))
    record = store.get_source(DAMAGED)
    _damage(store, damaged_ref, how, monkeypatch)
    files = _custody_files(store, damaged_ref)

    def untouched(*others):
        sources = store.list_sources()
        assert [source.source_id for source in sources] == [binding.source_id for binding in ordered(*others)]
        assert store.get_source(DAMAGED) == record
        assert _custody_files(store, damaged_ref) == files

    # A start, then a save, an addition and a removal of other Sources, in one running engine.
    supervisor.ensure_running()
    process = supervisor._process
    prefix = store.get_source(GOOD).prefix
    assert _served(supervisor) == _key_routes(prefix, "model-a")
    untouched(good)

    good = _binding(good_ref, source_id=GOOD, model_ids=("model-a", "model-new"))
    asyncio.run(adapter.sync_sources(ordered(good)))
    assert _served(supervisor) == _key_routes(prefix, "model-a", "model-new")
    untouched(good)

    added = _binding(added_ref, source_id=ADDED, model_ids=("model-x",))
    asyncio.run(adapter.sync_sources(ordered(good, added)))
    assert _served(supervisor) == (
        _key_routes(prefix, "model-a", "model-new") | _key_routes(store.get_source(ADDED).prefix, "model-x")
    )
    untouched(good, added)

    asyncio.run(adapter.sync_sources(ordered(good)))
    assert _served(supervisor) == _key_routes(prefix, "model-a", "model-new")
    untouched(good)
    assert supervisor._process is process


@pytest.mark.reap_processes
@pytest.mark.parametrize("how", ["record_missing", "record_broken", "record_hollow"])
def test_an_unreadable_subscription_record_leaves_the_api_keys_running(hub, monkeypatch, how):
    supervisor, store, adapter = hub
    grant_ref = store.bind_oauth_credential(DAMAGED, "anthropic", "claude-account.json")
    subscription = _binding(
        grant_ref, source_id=DAMAGED, vendor="anthropic", protocol="anthropic", base_url=None,
        allowed_origins=("claude",),
    )
    good = _binding(store.store_api_key("fixture-good", base_url=ORIGIN), source_id=GOOD)
    store.sync_sources([subscription, good])
    record = store.get_source(DAMAGED)
    _damage(store, grant_ref, how, monkeypatch)
    files = _custody_files(store, grant_ref)

    supervisor.ensure_running()
    asyncio.run(adapter.sync_sources([subscription, good]))
    assert _key_routes(store.get_source(GOOD).prefix, "model-a") <= _served(supervisor)
    assert store.list_sources()[0] == record
    assert _custody_files(store, grant_ref) == files


UNPROVEN = [
    "avault_unavailable", "keychain_authorization_required", "outside_gui_session", "stale_login_session",
    "envelope_missing", "master_key_damaged", "invalid_key", "some_later_code",
]


@pytest.mark.parametrize("why", [*UNPROVEN, "batch_failed", "answer_missing", "envelope_busy", "record_replaced"])
def test_a_failure_that_proves_nothing_about_one_credential_leaves_nothing_out(custody, monkeypatch, why):  # noqa: F811
    ref, other = (custody.store_api_key(value, base_url=ORIGIN) for value in ("fixture-one", "fixture-two"))
    unseal, read_bytes = system_secrets._unseal, Path.read_bytes

    def answer(items):
        if why == "batch_failed":
            raise api.AvaultError("avault timed out")
        first, *rest = unseal(items)
        return rest if why == "answer_missing" else [{"key": first["key"], "ok": False, "code": why}, *rest]

    def refuse(path):
        if path.name.startswith(f"{ref}.api_key."):
            raise PermissionError(13, "busy")
        return read_bytes(path)

    if why == "envelope_busy":
        monkeypatch.setattr(Path, "read_bytes", refuse)
    elif why == "record_replaced":
        # The envelope goes with the record it belonged to, between the two reads.
        [envelope] = _envelopes().glob(f"{ref}.*")
        envelope.unlink()
        read, reads = custody.credential_metadata, []

        def replaced(name):
            reads.append(name)
            return {**read(name), "system_secret_generation": "0" * 32} if reads.count(ref) == 2 else read(name)

        monkeypatch.setattr(custody, "credential_metadata", replaced)
    else:
        monkeypatch.setattr(system_secrets, "_unseal", answer)

    left_out = set()
    with pytest.raises(EngineCredentialStorageError) as failure:
        custody.read_api_keys([ref, other], left_out=left_out)
    assert not isinstance(failure.value, EngineCredentialDamagedError)
    assert left_out == set()


def test_an_answer_of_the_resident_helper_without_a_code_is_no_verdict(monkeypatch, tmp_path):
    client = AvaultAgentClient(tmp_path / "socket")
    monkeypatch.setattr(client, "request", lambda _body: {"items": [{"key": "sys.fixture", "ok": False}]})
    assert client.system_unseal(items=[{"key": "sys.fixture", "envelope": {}}])[0]["code"] == "avault_unavailable"


# ---- the same through the service: route, mark, sentence, return ----

MODEL = "claude-opus-4-6"


def _hub_source(source_id, name, ref, kind="api_key"):
    own = kind == "subscription"
    return ModelHubSourceConfig(
        id=source_id, kind=kind, vendor="anthropic" if own else "custom", display_name=name, protocol="anthropic",
        base_url=None if own else ORIGIN, supply_channel="hub", billing="monthly" if own else "metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=MODEL, provenance="discovered")], credential_ref=ref,
    )


@pytest.fixture
def running(hub, tmp_path):
    from tests.test_model_hub_api import _refresh_fixture_routes, _service

    supervisor, state, adapter = hub

    def build(*sources):
        service, store, _adapter = _service(tmp_path / "service", adapter)
        store.config.sources.extend(sources)
        _refresh_fixture_routes(store.config)
        for agent in store.config.agents.values():
            agent.sources.order = [source.id for source in sources]
        store.config.agents["claude"].routes[MODEL] = ModelHubRouteConfig(
            hops=tuple(ModelHubRouteHopConfig(source.id, MODEL) for source in sources)
        )
        service._engine_synced = False
        return service, store

    return supervisor, state, build


def _key(state, value):
    return state.store_api_key(value, vendor="custom", protocol="anthropic", base_url=ORIGIN)


async def _ask(service):
    resolved = await service.resolve(
        backend="claude", model_id=MODEL,
        request={"protocol": "anthropic", "model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
    )
    return resolved.source_id


def _marks(service):
    return {
        row["id"]: row["state"]["detail_key"] for row in service.list_sources() if row["state"]["status"] == "needs_action"
    }


MARK = "models.source.needs_action.credential_unreadable"


@pytest.mark.reap_processes
@pytest.mark.parametrize("engine_first", [True, False], ids=["engine_running", "engine_not_started"])
def test_a_chat_goes_on_to_the_next_source_and_the_unreadable_one_comes_back_by_itself(running, engine_first):
    supervisor, state, build = running
    damaged, good = _key(state, "fixture-damaged"), _key(state, "fixture-good")
    service, store = build(_hub_source(DAMAGED, "Damaged", damaged), _hub_source(GOOD, "Healthy", good))
    [envelope] = _envelopes().glob(f"{damaged}.*")
    sealed = envelope.read_bytes()

    async def scenario():
        envelope.write_text("{not-json")
        if engine_first:
            await service._ensure_engine_synced()
            supervisor.ensure_running()
        before = store.config.to_payload()
        assert await _ask(service) == GOOD
        process = supervisor._process
        assert _marks(service) == {DAMAGED: MARK}
        assert await _ask(service) == GOOD
        # Only a view: the settings still say what they said, and no listing is thought stale.
        assert store.config.to_payload()["sources"] == before["sources"]
        assert service._stale_listings == {}

        await service._restore_readable_credentials_logged()
        assert _marks(service) == {DAMAGED: MARK}
        envelope.write_bytes(sealed)
        waiting, load, on_loop = service.recovery.changed, store.load, []

        def loading():
            on_loop.append(threading.current_thread() is threading.main_thread())
            return load()

        store.load = loading
        await service._restore_readable_credentials_logged()
        store.load = load
        assert waiting.is_set()  # A request waiting for another Source looks again.
        assert on_loop and not any(on_loop)  # Settings grow with use: never read on the controller's loop.
        assert _marks(service) == {} and supervisor._process is process
        assert await _ask(service) == DAMAGED

    asyncio.run(scenario())


@pytest.mark.reap_processes
def test_a_source_readable_again_while_the_engine_is_stopped_is_offered_again(running):
    supervisor, state, build = running
    ref = _key(state, "fixture-damaged")
    service, _store = build(_hub_source(DAMAGED, "Damaged", ref))
    [envelope] = _envelopes().glob(f"{ref}.*")
    sealed = envelope.read_bytes()

    async def scenario():
        envelope.write_text("{not-json")
        with pytest.raises(ModelHubError):
            await _ask(service)
        supervisor.stop()
        envelope.write_bytes(sealed)
        await service._restore_readable_credentials_logged()
        assert _marks(service) == {} and supervisor._process is None
        assert await _ask(service) == DAMAGED

    asyncio.run(scenario())


@pytest.mark.reap_processes
def test_without_a_next_source_the_chat_hears_the_sentence_with_the_name(running):
    supervisor, state, build = running
    ref = _key(state, "fixture-damaged")
    service, store = build(_hub_source(DAMAGED, "Work key", ref))
    _record(state, ref).write_text("{not-json")

    def heard(error, language):
        return render_turn_outcome_copy(error.value.turn_outcome, language)

    async def scenario():
        with pytest.raises(ModelHubError) as alone:
            await _ask(service)
        for language, colon in (("en", ": "), ("zh", "：")):
            sentence = i18n_t("modelHub.errors.credential_storage_unreadable", language)
            assert heard(alone, language) == f"Work key{colon}{sentence}"

        # A second cause: today's list of causes, with the label on the unreadable one.
        store.config.sources.append(_hub_source(GOOD, "Old key", _key(state, "fixture-good")))
        store.config.sources[1].state = ModelHubSourceStateConfig(
            status="needs_action", detail_key="models.source.needs_action.credential_revoked",
        )
        route = store.config.agents["claude"].routes[MODEL]
        route.hops = (*route.hops, ModelHubRouteHopConfig(GOOD, MODEL))
        with pytest.raises(ModelHubError) as both:
            await _ask(service)
        assert "Work key: Can't read credential, Old key: " in heard(both, "en")

    asyncio.run(scenario())


@pytest.mark.reap_processes
def test_a_wrong_master_key_leaves_a_subscription_answering_and_every_key_returns(running, monkeypatch):
    supervisor, state, build = running
    refs = [_key(state, f"fixture-{index}") for index in range(2)]
    grant = state.bind_oauth_credential(ADDED, "anthropic", "claude-account.json")
    state.write_oauth_auth_file("claude-account.json", {"type": "claude", "prefix": state.credential_metadata(grant)["prefix"]})
    service, store = build(
        _hub_source(DAMAGED, "One", refs[0]), _hub_source(GOOD, "Two", refs[1]),
        _hub_source(ADDED, "Subscription", grant, "subscription"),
    )
    files = [_custody_files(state, ref) for ref in refs]
    unseal, wrong = api.avault_system_unseal, [True]

    def refuse(key, envelope):
        if wrong:
            raise api.AvaultSystemEnvelopeError("corrupt_envelope")
        return unseal(key, envelope)

    monkeypatch.setattr(api, "avault_system_unseal", refuse)

    async def scenario():
        assert await _ask(service) == ADDED
        assert _marks(service) == {DAMAGED: MARK, GOOD: MARK}
        assert [source.source_id for source in state.list_sources()] == [DAMAGED, GOOD, ADDED]
        assert [_custody_files(state, ref) for ref in refs] == files
        wrong.clear()
        await service._restore_readable_credentials_logged()
        assert _marks(service) == {}
        assert await _ask(service) == DAMAGED

    asyncio.run(scenario())


@pytest.mark.reap_processes
@pytest.mark.parametrize("how", ["record_missing", "record_broken", "record_hollow", "envelope_broken"])
def test_entering_the_key_again_is_applied_at_once_and_retires_the_unreadable_one(hub, monkeypatch, how):
    supervisor, store, adapter = hub
    old = store.store_api_key("fixture-old", base_url=ORIGIN)
    store.sync_sources([_binding(old, source_id=DAMAGED)])
    supervisor.ensure_running()
    _damage(store, old, how, monkeypatch)
    again = store.store_api_key("fixture-again", base_url=ORIGIN)

    asyncio.run(adapter.sync_sources([_binding(again, source_id=DAMAGED)]))
    assert _served(supervisor) == _key_routes(store.get_source(DAMAGED).prefix, "model-a")
    asyncio.run(adapter.revoke_credential(old))
    assert _custody_files(store, old) == {} and _custody_files(store, again)


@pytest.mark.reap_processes
def test_the_mark_stays_while_an_engine_that_is_still_settling_runs_without_the_source(running):
    supervisor, state, build = running
    ref = _key(state, "fixture-damaged")
    service, _store = build(_hub_source(DAMAGED, "Damaged", ref))
    [envelope] = _envelopes().glob(f"{ref}.*")
    sealed = envelope.read_bytes()

    async def scenario():
        envelope.write_text("{not-json")
        with pytest.raises(ModelHubError):
            await _ask(service)
        envelope.write_bytes(sealed)
        # A lifecycle that has launched the process but not yet published it offers no client.
        supervisor.client_if_running = lambda: None
        assert await service.adapter.restore_readable_credentials() is True
        assert _marks(service) == {DAMAGED: MARK}

    asyncio.run(scenario())


@pytest.mark.reap_processes
@pytest.mark.parametrize("second_cause", [False, True], ids=["alone", "beside_a_revoked_key"])
def test_a_chat_without_a_next_source_still_launches_and_hears_it_once_from_the_gateway(running, second_cause):
    """Refused before the launch, the input would be held at the head of the queue, and every later one behind it."""
    import aiohttp

    from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
    from modules.agents.model_hub import ModelHubRuntimeRouter, refusal_fixed_in_models

    supervisor, state, build = running
    ref = _key(state, "fixture-damaged")
    sources = [_hub_source(DAMAGED, "Work key", ref)]
    if second_cause:
        sources.append(_hub_source(GOOD, "Old key", _key(state, "fixture-revoked")))
        sources[1].state = ModelHubSourceStateConfig(
            status="needs_action", detail_key="models.source.needs_action.credential_revoked",
        )
    service, _store = build(*sources)
    [envelope] = _envelopes().glob(f"{ref}.*")
    sealed = envelope.read_bytes()
    envelope.write_text("{not-json")

    async def scenario():
        gateway = ModelHubTurnGateway(service)
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)

        async def turn(turn_id):
            launch = await router.resolve("claude", MODEL, process_scope="fixture", turn_id=turn_id)
            async with aiohttp.ClientSession() as client, client.post(
                f"{launch.gateway_base_url}/v1/messages", headers={"Authorization": f"Bearer {launch.gateway_token}"},
                json={"model": MODEL, "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]},
            ) as response:
                body = await response.json(content_type=None)
            return response.status, (body.get("error") or {}).get("message", "")

        try:
            await service._ensure_engine_synced()
            supervisor.ensure_running()
            assert _marks(service)[DAMAGED] == MARK  # Known before the launch, as in a running chat.
            for turn_id in ("turn-one", "turn-two"):
                status, heard = await turn(turn_id)
                assert status >= 400
                sentence = i18n_t("modelHub.errors.credential_storage_unreadable", "en")
                assert heard == f"Work key: {sentence}" if not second_cause else (
                    "Work key: Can't read credential, Old key: " in heard and sentence not in heard
                )
            with pytest.raises(ModelHubError) as refused:
                await _ask(service)
            assert refusal_fixed_in_models(outcome=refused.value.turn_outcome)
            envelope.write_bytes(sealed)
            await service._restore_readable_credentials_logged()
            assert (await turn("turn-three"))[0] == 200
        finally:
            await gateway.close()

    asyncio.run(scenario())


@pytest.mark.reap_processes
def test_trying_a_left_out_credential_again_holds_up_no_request_and_yields_to_a_newer_config(hub, monkeypatch):
    supervisor, store, adapter = hub
    refs = [store.store_api_key(value, base_url=ORIGIN) for value in ("fixture-one", "fixture-two")]
    bindings = [_binding(refs[0], source_id=DAMAGED), _binding(refs[1], source_id=GOOD)]
    store.sync_sources(bindings)
    [envelope] = _envelopes().glob(f"{refs[0]}.*")
    sealed = envelope.read_bytes()
    envelope.write_text("{not-json")
    supervisor.ensure_running()
    assert store.unreadable == {refs[0]}
    envelope.write_bytes(sealed)
    read, reading, answer = store.read_api_keys, threading.Event(), threading.Event()

    def hanging(asked, **kwargs):
        if list(asked) == [refs[0]]:
            reading.set()
            assert answer.wait(10)
        return read(asked, **kwargs)

    monkeypatch.setattr(store, "read_api_keys", hanging)

    async def scenario():
        again = asyncio.create_task(adapter.restore_readable_credentials())
        try:
            assert await asyncio.to_thread(reading.wait, 5)
            assert not adapter._routing_lock.locked()
            # A save applied meanwhile already brought the credential back: this older answer changes nothing.
            await asyncio.wait_for(adapter.sync_sources(bindings), 5)
            assert store.unreadable == frozenset()
        finally:
            answer.set()
        assert await again is False and store.unreadable == frozenset()

    asyncio.run(scenario())
