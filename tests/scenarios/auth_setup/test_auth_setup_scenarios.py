import asyncio
import errno
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
import queue
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import jwt
import pytest
import yaml
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric import rsa
from tests import hang_guard
from tests.codex_generation_support import init_generation_state, install_codex_transport
from tests.test_browser_channel import browser as browser_channel_origin  # noqa: F401
from tests.test_browser_channel_identity import account_socket, link_assertion, paired_config, synthetic_custody  # noqa: F401

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from config import paths
from config.v2_config import (
    AgentsConfig,
    ModelHubModelConfig,
    ModelHubRouteConfig,
    ModelHubRouteHopConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
    PlatformsConfig,
    RemoteAccessConfig,
    RuntimeConfig,
    SlackConfig,
    UiConfig,
    V2Config,
)
from tests.opencode_generation_fakes import ui_lease, lease_returning
from core.agent_auth_service import AgentAuthService
from core.handlers.model_hub.adapter import MODEL_PROTOCOLS
from core.handlers.model_hub.service import (
    ModelHubError,
    _NATIVE_VENDOR_BACKENDS,
    seeded_source_name,
)
from core.show_pages import ShowPageStore
from modules.agents.codex.agent import CodexAgent
from tests.scenario_harness.auth_setup import AuthSetupScenarioHarness, CliCommandObservations, FakeProcess, save_direct_auth_config
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.fake_pid_helpers import PID_LIMIT
from tests.scenario_harness.core import ScenarioExpect, ScenarioRunner, ScenarioStep
from tests.ui_server_test_helpers import _save_config, csrf_headers, remote_session_cookie
from tests.test_desktop_local_instance import desktop_host as desktop_host
from tests.test_personal_claims import callback_proof, claim_peer as claim_peer, owner_browser as owner_browser, service_adoptions as service_adoptions
from tests.test_remote_login_choices import KEY as ORDINARY_KEY, _chosen as choose_organisation, sent as sent
from tests.test_pairing_recovery import pairing_host as pairing_host
from tests.test_pairing_recovery import _response as pairing_redeem_response
from tests.test_cloudflared_runtime import _pin_test_cloudflared
from tests.test_claim_wire_rebind import issuer as issuer
from tests.test_device_health_consent import phones as phones
from tests.test_device_health_cleanup import install as install
from tests.test_rebind_routes import machine as rebind_machine
from tests.test_remote_rebind_cli import bound_terminal as bound_terminal, terminal as terminal
from tests.test_remote_sign_in_again import _grants as grant_avibe_again, damaged as damaged
from tests.test_system_secrets import custody as custody
from tests.test_vault_sources import home as source_home  # noqa: F401
from storage import remote_access_authorization_service
from tests.scenario_harness.model_hub_native_oauth import (
    CustodiedNativeOAuthScenarioHarness,
    HubOAuthScenarioHarness,
    HubOAuthStartForm,
    NativeOAuthScenarioHarness,
    engine_served_observation,
    hub_only_subscription_vendors,
)
from vibe.api import (
    get_claude_auth,
    save_claude_auth,
    test_backend_auth_async as probe_backend_auth_async,
)
from vibe.claude_config import (
    build_claude_subprocess_env,
    materialize_claude_subprocess_env,
    read_claude_settings_env,
)
from vibe import cli, remote_access, runtime, show_identity, ui_server
from vibe.ui_server import app
from vibe.model_hub_runtime.api_key_vendors import api_key_vendor_catalog
from vibe.model_hub_runtime.adapter import (
    _OAUTH_ENDPOINTS,
    _OAUTH_OBSERVABLE_VENDORS,
    hub_subscription_serving_protocol,
)


@pytest.fixture
def _auth_channel_listener(fresh_paired_home, monkeypatch):
    from tests.fixtures.device_serving_origin import paired_http_client

    with paired_http_client(monkeypatch, V2Config.default()) as native:
        yield native


@pytest.fixture
def _arrange_auth_storage(request, _isolate_vibe_remote_home):
    # Only scenarios requesting paired storage pay for startup. Finish the real
    # migration (including Linux's backup child) before installing auth fakes.
    if 'fresh_paired_home' in request.fixturenames:
        request.getfixturevalue('fresh_paired_home')
    if '_auth_channel_listener' in request.fixturenames:
        request.getfixturevalue('_auth_channel_listener')
    if '_auth_released_enrollment' in request.fixturenames:
        request.getfixturevalue('_auth_released_enrollment')
    if 'phones' in request.fixturenames:
        request.getfixturevalue('phones')  # starts the isolated device-seed writer before the process guard
    if '_ios_sign_in_fixture_result' in request.fixturenames:
        request.getfixturevalue('_ios_sign_in_fixture_result')


@pytest.fixture(autouse=True)
def _guard_native_auth_boundaries(monkeypatch, _arrange_auth_storage):
    """Scenario transports must be fakes, even when the suite runs on its own."""
    import subprocess

    import psutil

    from vibe import native_oauth_store

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Real native processes and process inventory are forbidden in auth scenarios")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess.Popen, "__init__", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden)
    monkeypatch.setattr(psutil, "process_iter", forbidden)
    monkeypatch.setattr(native_oauth_store, "_KEYCHAIN_STORE", native_oauth_store._FixtureKeychainStore())
    # Keep the existing no-process guard. Supply command evidence only at the
    # shared probe transport seam; production parsing/readiness remain real.
    CliCommandObservations().bind(monkeypatch)


@pytest.mark.skipif(os.environ.get("AVIBE_ANDROID_ACCOUNT_SCENARIO") != "1", reason="needs the isolated API 35 fixture")
@pytest.mark.parametrize("variant", ["password", "code", "mfa", "totp", "recovery", "lost-proof", "lost-code", "enroll", "normal", "stale"])
def test_android_onboarding_authenticates_before_opening_workbench(variant):
    """AUTH-SETUP-947: retry a failed discovery and honor MFA before selecting a Workbench."""
    from websockets.sync.client import connect

    devtools = "127.0.0.1:19235"
    mobile = "https://appassets.androidplatform.net/mobile/mobile.html"
    instance = "http://127.0.0.1:48651/"
    observations = "http://127.0.0.1:48652/__fixture/observations"

    def wait_for(probe, description):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            result = probe()
            if result:
                return result
            time.sleep(0.1)
        pytest.fail(f"Timed out waiting for {description}")

    with httpx.Client(trust_env=False, timeout=3) as inspector:
        def observed():
            return inspector.get(observations).raise_for_status().json()

        before = observed()
        account_kind = "normal" if variant == "stale" else variant

        def target(url):
            pages = inspector.get(f"http://{devtools}/json/list").raise_for_status().json()
            return next(
                (
                    page["id"] for page in pages
                    if page["type"] == "page"
                    and page["url"].split("#", 1)[0] == url
                    and re.fullmatch(r"[A-Za-z0-9_-]+", page["id"])
                ),
                None,
            )

        def evaluate(socket, script):
            socket.send(json.dumps({
                "id": 1, "method": "Runtime.evaluate",
                "params": {"expression": script, "awaitPromise": True, "returnByValue": True},
            }))
            while (reply := json.loads(socket.recv(timeout=4))).get("id") != 1:
                pass
            if "error" in reply or "exceptionDetails" in reply["result"]:
                pytest.fail("The isolated WebView failed to evaluate a scenario assertion")
            return reply["result"]["result"].get("value")

        mobile_id = wait_for(lambda: target(mobile), "bundled account WebView")
        with connect(f"ws://{devtools}/devtools/page/{mobile_id}", proxy=None) as socket:
            def press(label, *, prefix=False):
                name = json.dumps(label)
                match = f".startsWith({name})" if prefix else f" === {name}"
                wait_for(lambda: evaluate(socket, f"""(() => {{
                    const button = Array.from(document.querySelectorAll('button'))
                        .find(item => item.textContent.trim(){match});
                    if (!button || button.disabled) return false;
                    button.click();
                    return true;
                }})()"""), label)

            def fill(selector, value):
                wait_for(lambda: evaluate(socket, f"""(() => {{
                    const field = document.querySelector({json.dumps(selector)});
                    if (!field) return false;
                    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')
                        .set.call(field, {json.dumps(value)});
                    field.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    return true;
                }})()"""), selector)

            def verify_no_access():
                assert evaluate(socket, "!document.body.innerText.includes('Personal workstation')")
                assert inspector.get(instance + "api/session").status_code == 401
                assert target(instance) is None

            def showing(text):
                return evaluate(socket, f"document.body.innerText.includes({json.dumps(text)})")

            def uncertain():
                wait_for(lambda: showing("couldn’t confirm the result"), "uncertain sign-in result")
                assert evaluate(socket, "[...document.querySelectorAll('#mobile-login-password, #mobile-login-code, #mobile-recovery-code')].every(input => !input.value)")

            def resume_once():
                previous = observed()
                press("Retry")
                wait_for(lambda: observed()["reads"] == previous["reads"] + 1, "single discovery on retry")
                return previous

            wait_for(lambda: evaluate(socket, "window.avibeMobile?.authResume === true && !window.avibeNative"),
                     "native Android account bridge")
            if variant == "stale":
                # Hold the successful write's JS reply until after sign-out. Shorten
                # only the bridge deadline to avoid a real 90-second wait.
                assert evaluate(socket, """(() => {
                    window.crypto.randomUUID = () => '00000000-0000-4000-8000-000000000947';
                    const schedule = window.setTimeout.bind(window);
                    window.setTimeout = (fn, delay, ...args) => schedule(fn, delay === 90000 ? 1500 : delay, ...args);
                    const port = window.avibeMobilePort;
                    const deliver = port.onmessage;
                    port.onmessage = (event) => {
                        if (JSON.parse(event.data).result?.status === 'signedIn' && !window.fixtureDeliver) {
                            window.fixtureDeliver = () => deliver(event);
                        } else {
                            deliver(event);
                        }
                    };
                    return true;
                })()""")
            press("Continue with email")
            fill("#mobile-login-email", f"{account_kind}@example.test")
            if account_kind in {"code", "lost-code"}:
                press("Send verification code")
                fill("#mobile-login-code", "123456")
            else:
                press("Sign in with password")
                fill("#mobile-login-password", "fixture-password")
                press("Sign in")

            if variant in {"password", "code", "mfa", "enroll", "lost-code", "stale"}:
                uncertain()
                verify_no_access()
                assert observed()["grants"] == before["grants"] + 1
                assert observed()["callbacks"] == before["callbacks"] + 1
                if variant in {"password", "mfa"}:
                    previous = observed()
                    fill("#mobile-login-email", "normal@example.test")
                    press("Retry")
                    wait_for(lambda: showing("Enter the email you used for this sign-in"), "rejection before discovery")
                    assert observed() == previous
                    verify_no_access()
                    fill("#mobile-login-email", f"{account_kind}@example.test")
                if variant == "stale":
                    assert evaluate(socket, "window.avibeMobile.call('session.logout').then(value => value.status === 'signedOut')")
                    previous = observed()
                    assert evaluate(socket, "(window.fixtureDeliver(), true)")
                    assert evaluate(socket, "window.avibeMobile.call('auth.resume', {attemptId: '00000000-0000-4000-8000-000000000947', email: 'normal@example.test'}).then(() => false, error => error.code === 'stale_session')")
                    assert observed() == previous
                    verify_no_access()
                    return
                previous = resume_once()
                if variant == "code":
                    uncertain()
                    assert observed() == {**previous, "reads": previous["reads"] + 1, "discoveryFailures": previous["discoveryFailures"] + 1}
                    previous = resume_once()
                if variant == "lost-code":
                    wait_for(lambda: showing("Request a new email code"), "new code guidance after signed-out discovery")
                    assert observed() == {**previous, "reads": previous["reads"] + 1}
                    verify_no_access()
                    press("Resend")
                    wait_for(lambda: observed()["sends"] == before["sends"] + 2, "new email code request")
                    assert observed()["grants"] == before["grants"] + 1
                    return
                if variant == "enroll":
                    wait_for(lambda: showing("Turn on two-step verification first"), "required enrollment")
                    assert observed() == {**previous, "reads": previous["reads"] + 1}
                    verify_no_access()
                    return
                if variant in {"password", "code"}:
                    wait_for(lambda: showing("Organization lab"), "authorized instance list after retry")
                    assert observed() == {**previous, "reads": previous["reads"] + 1}

            if variant in {"mfa", "totp", "recovery", "lost-proof"}:
                wait_for(lambda: showing("Confirm it’s you"), "authenticator challenge")
                verify_no_access()
                recovery = variant in {"recovery", "lost-proof"}
                if recovery:
                    press("Use a recovery code")
                    fill("#mobile-recovery-code", "fixture-recovery")
                    press("Verify")
                else:
                    fill("#mobile-login-code", "654321")
                if variant in {"totp", "recovery", "lost-proof"}:
                    uncertain()
                    verify_no_access()
                    previous = resume_once()
                    if variant == "lost-proof":
                        wait_for(lambda: showing("Enter a new code to continue"), "challenge remains without the proof cookie")
                        assert evaluate(socket, "document.querySelector('#mobile-recovery-code')?.value === ''")
                        assert observed() == {**previous, "reads": previous["reads"] + 1}
                        verify_no_access()
                        # The synthetic service has already consumed the code. An explicit
                        # submission of that same code fails and cannot create proof.
                        fill("#mobile-recovery-code", "fixture-recovery")
                        press("Verify")
                        wait_for(lambda: observed()["factorPosts"] == before["factorPosts"] + 2, "explicit replay rejected")
                        wait_for(lambda: evaluate(socket, "!!document.querySelector('[role=alert]')"), "invalid recovery code")
                        verify_no_access()
                        return
                    wait_for(lambda: showing("Organization lab"), "verified account after retry")
                    assert observed() == {**previous, "reads": previous["reads"] + 1}
            wait_for(lambda: showing("Organization lab"), "authorized instance list")
            press("Personal workstation", prefix=True)

        runtime_id = wait_for(lambda: target(instance), "selected Workbench WebView")
        with connect(f"ws://{devtools}/devtools/page/{runtime_id}", proxy=None) as socket:
            wait_for(lambda: evaluate(socket, """(async () => {
                if (!window.avibeNative || window.avibeMobile) return false;
                const session = await fetch('/api/session');
                return session.ok && (await session.json()).authorization_state === 'current';
            })()"""), "authorized Workbench session with the instance bridge")
            wait_for(lambda: evaluate(socket, "!!document.querySelector('[contenteditable=true], textarea')"),
                     "Workbench composer")
        final = observed()
        assert final["grants"] == before["grants"] + 1
        assert final["callbacks"] == before["callbacks"] + 1
        assert final["factorPosts"] == before["factorPosts"] + (variant in {"mfa", "totp", "recovery"})


@pytest.fixture
def _ios_sign_in_fixture_result(tmp_path):
    """Run the native scenario in a prebuilt simulator fixture before the process guard."""
    import subprocess
    from uuid import UUID

    xctestrun = Path(os.environ["AVIBE_IOS_AUTH_SCENARIO_XCTESTRUN"]).resolve(strict=True)
    simulator = str(UUID(os.environ["AVIBE_IOS_AUTH_SCENARIO_SIMULATOR"])).upper()
    result = tmp_path / "ios-sign-in.xcresult"
    methods = (
        "testAcceptedCredentialsResumeWithOnlyOneSessionReadPerRetry",
        "testBundledRecoveryRetryKeepsTheChallengeWhenProofNeverReachesTheStore",
        "testReadbackRoutesOnlyTheBoundAccountsServerStage",
    )
    log = tmp_path / "xcodebuild.log"
    with log.open("w") as output:
        run = subprocess.run(
            [
                "xcodebuild", "test-without-building", "-xctestrun", str(xctestrun),
                "-destination", f"platform=iOS Simulator,id={simulator}",
                "-parallel-testing-enabled", "NO", "-testLanguage", "en",
                "-resultBundlePath", str(result),
                *(f"-only-testing:AvibeTests/MobileAuthTransportIntegrationTests/{method}" for method in methods),
            ],
            cwd=ROOT, stdout=output, stderr=subprocess.STDOUT, timeout=600, check=False,
        )
    if run.returncode:
        pytest.fail(f"The iOS sign-in fixture failed. See {log} and {result}")
    summary = subprocess.run(
        ["xcrun", "xcresulttool", "get", "test-results", "summary", "--path", str(result), "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, timeout=30, check=True,
    )
    return json.loads(summary.stdout), len(methods)


@pytest.mark.skipif(
    sys.platform != "darwin"
    or not all(os.environ.get(key) for key in ("AVIBE_IOS_AUTH_SCENARIO_XCTESTRUN", "AVIBE_IOS_AUTH_SCENARIO_SIMULATOR")),
    reason="needs the prebuilt iOS test bundle and an isolated simulator",
)
def test_ios_onboarding_resumes_the_bound_sign_in(_ios_sign_in_fixture_result):
    """AUTH-SETUP-948: submit real fixture credentials and retry the same session through WebKit."""
    summary, expected = _ios_sign_in_fixture_result
    assert summary["result"] == "Passed"
    assert summary["passedTests"] == summary["totalTestCount"] == expected


def test_personal_claim_redirect_through_pairing_journal(claim_peer, owner_browser, service_adoptions):
    """AUTH-SETUP-914: browser return, subject acceptance, key redemption and local publication.

    The owner's browser may be on this machine or another computer on an admitted home network."""
    import hashlib
    import base64
    import time
    from tests.test_personal_claims import _assert_bad_return, _start, callback_proof
    from vibe import remote_access
    from config.v2_config import V2Config

    origin, environ = owner_browser
    client = app.test_client()
    start = _start(client, origin, environ)
    assert start.status_code == 201 and start.headers["Cache-Control"] == "no-store"
    response = start.get_json()
    ident = response["claim_id"]
    peer_start = claim_peer.calls[0][1]
    form = response["form"]
    assert form["action"] == "https://avibe.bot/api/v1/claims/redirect-entry"
    assert form["method"] == "POST" and form["referrer_policy"] == "strict-origin"
    state = form["fields"]["redirect_state"]
    assert base64.urlsafe_b64encode(hashlib.sha256(state.encode()).digest()).decode().rstrip("=") == peer_start["redirect_state_challenge"]
    assert peer_start["return_origin"] == origin and peer_start["code_challenge"] != peer_start["redirect_state_challenge"]
    assert not claim_peer.decisions
    url = f"/remote/claim/callback?claim_id={ident}&state={callback_proof(response)}&return_token=" + "t" * 42 + "A"
    callback = client.get(url, base_url=origin, environ_base=environ)
    assert callback.status_code == 303 and callback.headers["Location"] == "/settings/remote-access"
    assert callback.headers["Referrer-Policy"] == "no-referrer"
    # Wait for publication and completion on the computer, not by disclosing
    # the result to the now-retired private origin. A replay is checked below
    # only after publication, so worker scheduling cannot change its meaning.
    end = time.monotonic() + 8
    while time.monotonic() < end:
        outcome = client.get('/api/remote-access/claims/' + ident, base_url='http://localhost').get_json()
        if outcome['state'] in ('error', 'bound'):
            break
        time.sleep(.02)
    assert outcome['state'] == 'bound', outcome
    replay = client.get(url, base_url=origin, environ_base=environ)
    if environ:
        poll = client.get('/api/remote-access/claims/' + ident, base_url=origin, environ_base=environ)
        assert poll.status_code == replay.status_code == 503
        assert poll.get_json() == replay.get_json() == {'ok': False, 'error': 'remote_access_host_mismatch'}
        assert 'Location' not in replay.headers
    else:
        _assert_bad_return(replay)
    assert service_adoptions == ["inst_A"]
    assert outcome["account"] == {"email": "actual@fixture.test"} and outcome["hostname"] == "fixture.avibe.bot"
    assert claim_peer.decisions == ["owner-id"]
    cloud = V2Config.load().remote_access.vibe_cloud
    assert cloud.instance_id == "inst_A" and cloud.enabled and cloud.is_runtime_paired()
    assert cloud.session_secret and cloud.tunnel_token and cloud.instance_secret
    assert remote_access._read_pending_pairing_record() == (None, None)
    assert all(s not in str(outcome) for s in (state, claim_peer.key, claim_peer.calls[-1][1]["code_verifier"], cloud.session_secret))


def _constrained_browser_return(peer):
    from tests.test_personal_claims import callback_proof
    from tests.test_rebind_routes import ROOT as claims_path, ORIGIN

    client = app.test_client()
    headers = csrf_headers(client, base_url=ORIGIN)
    start = client.post(claims_path, base_url=ORIGIN, headers=headers, json={})
    assert start.status_code == 201
    body = start.get_json()
    assert peer.calls[0][1]['predecessor']['instance_id'] == 'inst_A'
    returned = client.get('/remote/claim/callback', base_url=ORIGIN, params={
        'claim_id': body['claim_id'], 'state': callback_proof(body), 'callback_token': 'A' * 43})
    assert returned.status_code == 303 and returned.headers['Location'] == '/settings/remote-access'
    path = claims_path + '/' + body['claim_id']
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get(path, base_url=ORIGIN)
        assert response.status_code == 200
        view = response.get_json()
        if view['state'] in ('error', 'bound'):
            return client, headers, path, view
        time.sleep(.02)
    pytest.fail('constrained claim did not reach a terminal state')


def test_constrained_browser_rebind_publishes_replacement(rebind_machine):
    """AUTH-SETUP-213: the initiating local browser completes a predecessor-constrained rebind."""
    peer, redeems = rebind_machine
    before = V2Config.load().remote_access.vibe_cloud
    client, _, _, outcome = _constrained_browser_return(peer)
    assert outcome['state'] == 'bound' and outcome['binding_disposition'] == 'existing'
    after = V2Config.load().remote_access.vibe_cloud
    assert after.instance_id == before.instance_id and after.instance_secret != before.instance_secret
    assert not before.enabled and not after.enabled
    assert len(redeems) == 1 and redeems[0]['redeem_request_id']
    assert client.get('/api/remote-access/rebind').get_json()['binding_state'] == 'bound'
    assert remote_access._read_pending_pairing_record() == (None, None)


def test_constrained_browser_refusal_then_confirmed_reset(rebind_machine, monkeypatch):
    """AUTH-SETUP-214: a qualified refusal offers reset; preview alone never detaches the machine."""
    from tests.test_rebind_routes import ORIGIN
    from vibe import binding_admission, desktop_local_instance, direct_certificates

    peer, redeems = rebind_machine
    before = V2Config.load().remote_access.vibe_cloud
    peer.outcomes.append((409, {'error': 'installation_unverified', 'recovery': 'reset_as_new',
                                'reason': 'predecessor_unrecoverable'}, None))
    monkeypatch.setattr(remote_access, 'stop', lambda _: {'ok': True})
    monkeypatch.setattr(remote_access, '_stop_direct_lifecycle_before_pairing_discard', lambda _: None)
    monkeypatch.setattr(direct_certificates, 'discard_direct_certificates', lambda: None)
    from vibe import binding_unbind
    sends = []
    monkeypatch.setattr(binding_unbind, 'send_original', lambda cfg, op, **kw: sends.append(op) or 'unbound')
    client, headers, path, outcome = _constrained_browser_return(peer)
    assert outcome['state'] == 'error' and outcome['reason_code'] == 'predecessor_unrecoverable'
    status = '/api/remote-access/rebind'
    assert client.get(status, base_url=ORIGIN).get_json()['next_action'] == 'confirm_as_new'
    reset = path + '/reset/unbind'  # Bind as a new computer deletes on avibe.bot first.
    preview = client.post(reset + '/preview', base_url=ORIGIN, headers=headers, json={})
    assert preview.status_code == 200
    assert V2Config.load().remote_access.vibe_cloud == before and desktop_local_instance._installation_id()
    assert not binding_admission.reset_in_progress()
    proof = {'confirmation_id': preview.get_json()['confirmation_id']}
    response = client.post(reset, base_url=ORIGIN, headers=headers, json=proof)
    assert response.status_code == 202 and response.get_json() == {'state': 'unbinding'} and not sends
    remote_access._drive_pending_pairing()
    assert len(sends) == 1
    assert client.get(status, base_url=ORIGIN).get_json()['binding_state'] == 'unpaired'
    assert not desktop_local_instance._installation_id() and not V2Config.load().remote_access.vibe_cloud.instance_secret
    assert client.post(reset, base_url=ORIGIN, headers=headers, json=proof).status_code == 409
    assert not redeems and not binding_admission.reset_in_progress()


def test_cancel_at_avibe_bot_returns_the_initiating_browser_to_a_declined_rebind(rebind_machine):
    """AUTH-SETUP-215: cancelled on avibe.bot, the initiating browser comes back to a declined attempt."""
    from tests.test_personal_claims import callback_proof
    from tests.test_rebind_routes import ROOT as claims_path, ORIGIN

    peer, redeems = rebind_machine
    before = V2Config.load().remote_access.vibe_cloud
    client = app.test_client()
    headers = csrf_headers(client, base_url=ORIGIN)
    body = client.post(claims_path, base_url=ORIGIN, headers=headers, json={}).get_json()
    sent = len(peer.calls)
    back = client.get('/remote/claim/callback', base_url=ORIGIN, params={
        'claim_id': body['claim_id'], 'state': callback_proof(body), 'outcome': 'declined'})
    assert back.status_code == 303 and back.headers['Location'] == '/settings/remote-access'
    path = claims_path + '/' + body['claim_id']
    deadline = time.monotonic() + 5
    while (view := client.get(path, base_url=ORIGIN).get_json())['state'] not in ('declined', 'error', 'bound'):
        assert time.monotonic() < deadline
        time.sleep(.02)
    assert (view['state'], view['code']) == ('declined', 'declined')
    # Declined there already: nothing more asked of avibe.bot, nothing redeemed, the binding untouched.
    assert len(peer.calls) == sent and not redeems
    assert V2Config.load().remote_access.vibe_cloud == before
    status = client.get('/api/remote-access/rebind', base_url=ORIGIN).get_json()
    assert status['binding_state'] == 'bound' and status['can_start']
    assert remote_access._read_pending_pairing_record() == (None, None)


def test_terminal_rebind_resets_on_a_typed_yes_then_binds_the_accepted_account(bound_terminal, monkeypatch, capsys):
    """AUTH-SETUP-212: the command as typed, through the parser, admission and dispatch.

    Real reset, link claim, guarded redemption and publication in an isolated data
    root; only avibe.bot and the connector are peers. Two answers are typed: the
    word that discards the binding, then the acceptance of the account and domain
    avibe.bot reported. Read back through `vibe remote status`."""
    from config.v2_config import V2Config
    from vibe import binding_admission, cli, desktop_local_instance, remote_access

    def vibe(*argv):
        monkeypatch.setattr(sys, "argv", ["vibe", *argv])
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        return stopped.value.code, capsys.readouterr()

    before = V2Config.load().remote_access.vibe_cloud
    old_identity, old_session = desktop_local_instance._installation_id(), before.session_secret
    code, shown = vibe("remote", "status")
    assert code == 0 and "Bound: yes" in shown.out and "Binding:" not in shown.out

    # Declining first: the same command, nothing discarded, no request to avibe.bot.
    bound_terminal.answers = [""]
    code, shown = vibe("remote", "rebind")
    assert code == 0 and shown.out.rstrip().endswith("This computer's binding is as it was.")
    assert desktop_local_instance._installation_id() == old_identity and not bound_terminal.peer.calls

    bound_terminal.answers = ["yes", "y"]
    code, shown = vibe("remote", "rebind")
    assert code == 0 and not shown.err
    out = shown.out
    assert out.index("You lose:") < out.index("Type yes to bind as a new computer.") < out.index("no longer bound to any Avibe")
    assert out.index("https://avibe.bot/connect/ABCD234567") < out.index("Account: actual@fixture.test") < out.index("Bound.")
    assert [prompt[:8] for prompt in bound_terminal.prompts] == ["Type yes", "Type yes", "Bind thi"]
    assert bound_terminal.peer.decisions == ["owner-id"]

    # A new computer to avibe.bot: a new identity and new session authority, the same workspace root.
    cloud = V2Config.load().remote_access.vibe_cloud
    assert cloud.instance_id == "inst_A" and cloud.is_runtime_paired() and cloud.session_secret != old_session
    new_identity = desktop_local_instance._installation_id()
    assert new_identity and new_identity != old_identity
    assert bound_terminal.peer.calls[0][1]["installation_id"] == new_identity
    assert remote_access._read_pending_pairing_record() == (None, None) and not binding_admission.reset_in_progress()
    code, shown = vibe("remote", "status", "--json")
    assert code == 0 and json.loads(shown.out)["paired"] is True and "binding_state" not in shown.out
    assert all(secret not in out for secret in (old_identity, new_identity, cloud.session_secret, cloud.instance_secret,
                                                 bound_terminal.peer.key, bound_terminal.peer.calls[-1][1]["code_verifier"]))


def test_terminal_login_binds_a_fresh_server_with_one_yes(terminal, monkeypatch, capsys):
    """AUTH-SETUP-962: a server without a screen -> `vibe remote login` -> a stranger's sign-in is refused at the
    terminal -> the next link binds the account shown and accepted, Avibe is started, and no key is asked for."""
    from config.v2_config import V2Config
    from vibe import cli, desktop_local_instance, remote_access, runtime

    starts = []
    monkeypatch.setattr(runtime, "verified_service_running", lambda: bool(starts))
    monkeypatch.setattr(runtime, "ui_pid_file_points_to_running_ui", lambda: bool(starts))
    monkeypatch.setattr(cli, "_start_from_cli", lambda **_how: starts.append(True) or 0)
    monkeypatch.setattr(remote_access, "_is_cloudflared_pid", lambda _pid: True)  # The connector is a peer.
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: pytest.fail("a key was asked for"))

    def vibe(*argv):
        monkeypatch.setattr(sys, "argv", ["vibe", *argv])
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        return stopped.value.code, capsys.readouterr()

    # Somebody else opened the link first. Nothing is his: no binding, no start, one request declined.
    owner, terminal.peer.account = terminal.peer.account, {"subject": "stranger", "email": "stranger@fixture.test"}
    terminal.answers = ["n"]
    code, shown = vibe("remote", "login")
    assert code == 1 and "Account: stranger@fixture.test" in shown.out and terminal.peer.decisions == ["decline"]
    assert not V2Config.load().remote_access.vibe_cloud.instance_id and not starts
    first = desktop_local_instance._installation_id()

    terminal.peer.account, terminal.answers = owner, ["y"]
    code, shown = vibe("remote", "login")
    assert code == 0 and not shown.err and len(starts) == 1
    out = shown.out
    assert out.index("/connect/ABCD234567") < out.index("Account: actual@fixture.test") < out.index("Bound.") < out.index("Starting Avibe") < out.index("Ready.")
    cloud = V2Config.load().remote_access.vibe_cloud
    assert cloud.is_runtime_paired() and desktop_local_instance._installation_id() == first
    assert terminal.peer.decisions == ["decline", "owner-id"]
    assert all(secret not in out for secret in (first, cloud.session_secret, cloud.instance_secret, terminal.peer.key,
                                                terminal.peer.calls[-1][1]["code_verifier"]))

    # Again on the bound computer: he is told where it stands, and Enter sends and changes nothing.
    sent, terminal.answers = len(terminal.peer.calls), [""]
    code, shown = vibe("remote", "login")
    assert code == 0 and "already configured" in shown.out and len(terminal.peer.calls) == sent and len(starts) == 1
    assert "Sign in again?" in terminal.prompts[-1] and not terminal.answers
    assert V2Config.load().remote_access.vibe_cloud.instance_secret == cloud.instance_secret


@pytest.mark.parametrize("address", ["opens late", "does not open", "Ctrl+C"])
def test_a_fresh_server_is_bound_although_its_address_does_not_answer_yet(terminal, monkeypatch, capsys, address):
    """AUTH-SETUP-972: a fresh server -> signed in, accepted, bound, Avibe started, connected -> Cloudflare still shows its
    error page -> the terminal waits and says Ready once the address answers, or what to do when it has not. Bound in any
    case, with exit code 0, and the address and the account are the last words."""
    from config.v2_config import V2Config
    from tests.test_pairing_recovery import address_answers
    from vibe import cli, remote_access, remote_rebind, runtime

    starts, waits = [], remote_access._ADDRESS_QUESTION_SECONDS
    monkeypatch.setattr(runtime, "verified_service_running", lambda: bool(starts))
    monkeypatch.setattr(runtime, "ui_pid_file_points_to_running_ui", lambda: bool(starts))
    monkeypatch.setattr(cli, "_start_from_cli", lambda **_how: starts.append(True) or 0)
    monkeypatch.setattr(remote_access, "_is_cloudflared_pid", lambda _pid: True)
    asked = address_answers(monkeypatch, 530, *([530, 200] if address == "opens late" else []))
    if address != "opens late":
        opens = remote_access.address_opens

        def nothing(**how):  # The long wait, cut short by time or by him.
            if not how and address == "Ctrl+C":
                raise KeyboardInterrupt
            return opens(within=how.get("within", waits / 10))

        monkeypatch.setattr(remote_access, "address_opens", nothing)
    terminal.answers = ["y"]
    monkeypatch.setattr(sys, "argv", ["vibe", "remote", "login"])

    with pytest.raises(SystemExit) as stopped:
        cli.main()

    shown, late = capsys.readouterr(), address == "opens late"
    assert stopped.value.code == 0 and not shown.err and starts == [True] and len(asked) >= (3 if late else 1)
    assert V2Config.load().remote_access.vibe_cloud.is_runtime_paired() and not remote_access.pending_pairing_record_exists()
    assert shown.out.index("Bound.") < shown.out.index("Starting Avibe") < shown.out.index(remote_rebind.TEXT["address_wait"])
    assert ("Ready." in shown.out, remote_rebind.TEXT["address_soon"] in shown.out) == (late, not late)
    assert shown.out.rstrip().endswith("open https://fixture.avibe.bot\nand sign in as actual@fixture.test.")


def test_a_bound_computer_signs_in_again_for_the_same_avibe(damaged, terminal, monkeypatch, capsys):
    """AUTH-SETUP-971: a computer that is bound -> its owner types `vibe remote login` and says that he wants to sign in
    again -> avibe.bot gives another Avibe: declined, the binding stands -> the next link gives the same one: new
    credentials, the same address, and the sign-ins from before are over."""
    from sqlalchemy import select

    from config.v2_config import V2Config
    from storage.db import get_cached_sqlite_engine
    from storage.models import remote_device_sessions
    from vibe import cli, desktop_local_instance, remote_access, system_secrets

    damaged.back()  # Bound and whole, as after a restart.
    system_secrets.invalidate_remote_access_cache()
    monkeypatch.setattr(cli, "_generation_downgrade_blocks", lambda _command: False)
    monkeypatch.setattr("vibe.remote_login.start_avibe", lambda **_how: True)
    monkeypatch.setattr(remote_access, "_is_cloudflared_pid", lambda _pid: True)  # The connector is a peer.

    def login(*answers):
        terminal.answers = list(answers)
        monkeypatch.setattr(sys, "argv", ["vibe", "remote", "login"])
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        config = V2Config.load()
        cloud = config.remote_access.vibe_cloud
        with get_cached_sqlite_engine().connect() as conn:
            signed_in = conn.scalars(select(remote_device_sessions.c.session_id)).all()
        assert (cloud.instance_id, cloud.public_url) == ("inst_A", "https://fixture.avibe.bot")
        assert desktop_local_instance._installation_id() == damaged.installation
        return stopped.value.code, capsys.readouterr().out, system_secrets.require_remote_access(config).instance_secret, signed_in

    grant_avibe_again(damaged.peer, seen="inst_B")
    del damaged.peer.outcomes[1]  # It asks for no key after its no.
    code, said, secret, signed_in = login("y")
    assert code == 1 and "not the Avibe this computer had" in said and damaged.peer.decisions == ["decline"]
    assert secret == "fixture-secret-inst_A" and "a" * 32 in signed_in and not damaged.answer.sent

    grant_avibe_again(damaged.peer)
    damaged.answer.body = {**damaged.answer.body, "instance_secret": "fixture-secret-again"}
    code, said, secret, signed_in = login("y", "y")
    assert code == 0 and "Ready." in said and secret == "fixture-secret-again" and "a" * 32 not in signed_in


@pytest.mark.asyncio
async def test_a_damaged_binding_gets_its_avibe_back_by_signing_in(damaged):
    """AUTH-SETUP-966: the credentials of a binding are lost -> another device is told so, and the page at the computer
    offers to sign in -> avibe.bot gives another Avibe: declined, nothing changed -> the owner opens the next link ->
    the same Avibe answers at the same address -> the sign-in from before is refused, a new one is let in."""
    from config.v2_config import V2Config
    from vibe import remote_access, ui_server

    here, address = "http://127.0.0.1:5123", "https://fixture.avibe.bot"
    route = "/api/remote-access/rebind"
    headers = {"Origin": here, ui_server.CSRF_HEADER_NAME: "token", "Cookie": f"{ui_server.CSRF_COOKIE_NAME}=token"}

    def signed_in():
        return remote_access.make_session_cookie(V2Config.load(), "actual@fixture.test", "owner-id", session_claims={
            "vibe_instance_id": "inst_A", "vibe_instance_role": "owner", "vibe_instance_access_source": "owner",
            "vibe_instance_authorization_revision": 1})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_server.app), base_url=here) as computer, \
            httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_server.app), base_url=address) as phone:

        async def from_the_phone(cookie):
            return (await phone.get("/api/config", headers={
                "X-Forwarded-Proto": "https", "Cookie": f"{remote_access.SESSION_COOKIE_NAME}={cookie}"})).status_code

        async def sign_in():
            started = await computer.post(route + "/sign-in", json={"locale": "zh"}, headers=headers)
            assert started.status_code == 201 and started.json()["user_url"].startswith("https://avibe.bot/connect/")
            until = time.monotonic() + 10
            while (ended := (await computer.get(f"{route}/sign-in/{started.json()['claim_id']}")).json())["state"] not in ("bound", "error", "declined"):
                assert time.monotonic() < until
                await asyncio.sleep(0.01)
            return ended

        assert await from_the_phone(damaged.cookie) == 503
        shown = (await computer.get(route)).json()
        assert (shown["binding_state"], shown["can_sign_in"], shown["next_action"]) == ("needs_reentry", True, "confirm_as_new")

        grant_avibe_again(damaged.peer, seen="inst_B")
        del damaged.peer.outcomes[1]
        assert (await sign_in())["code"] == "other_avibe" and await from_the_phone(damaged.cookie) == 503
        assert (await computer.get(route)).json()["can_sign_in"] is True and not damaged.answer.sent

        grant_avibe_again(damaged.peer)
        ended = await sign_in()
        assert ended["state"] == "bound" and ended["hostname"] == "fixture.avibe.bot" and ended["health_reconnect"] is True
        assert (await computer.get(route)).json()["binding_state"] == "bound"
        assert V2Config.load().remote_access.vibe_cloud.instance_id == "inst_A"
        assert await from_the_phone(damaged.cookie) == 401 and await from_the_phone(signed_in()) == 200
        # Nothing is damaged any more, so there is nothing to sign in for.
        assert (await computer.post(route + "/sign-in", json={"locale": "zh"}, headers=headers)).status_code == 409


def test_a_page_on_the_computer_binds_it_into_an_organisation(claim_peer, sent, monkeypatch):
    """AUTH-SETUP-968: a program that Avibe started asks for what the page asks for, and nothing begins -> remote access
    turned on at the computer's own page -> he puts it into his organisation at avibe.bot -> a browser that did not begin it, and a return without its token, change nothing -> his browser comes
    back with the token -> the ordinary key is redeemed, once -> the page reads where the Avibe belongs -> his
    sign-in opens it at its address, and nobody without one -> that program cannot take the binding away either."""
    from config.v2_config import V2Config
    from vibe import local_caller, personal_claims, remote_access, ui_server

    here, address, token = "http://localhost", "https://fixture.avibe.bot", "t" * 42 + "A"
    computer, stranger = ui_server.app.test_client(), ui_server.app.test_client()

    def open_from_afar(**signed_in):
        return ui_server.app.test_client().get("/api/config", base_url=address, headers={"X-Forwarded-Proto": "https", **signed_in}).status_code

    def asks(who, path, body):
        monkeypatch.setattr(local_caller, "local_caller", lambda *_ends, **_how: who)
        return computer.post(path, base_url=here, json=body, headers=csrf_headers(computer, here))

    person, program = local_caller.Caller("Safari"), local_caller.Caller("curl", "started by Avibe", "ses1")
    choose_organisation(claim_peer, shared=True)
    for path, body in (("/api/remote-access/claims", {"locale": "zh"}), ("/api/remote-access/vibe-cloud/pair", {"pairing_key": ORDINARY_KEY})):
        assert asks(program, path, body).status_code == 403
    assert not claim_peer.calls and not sent.bodies and not remote_access.pending_pairing_record_exists()
    begun = asks(person, "/api/remote-access/claims", {"locale": "zh"})
    assert begun.status_code == 201
    claim = begun.get_json()
    back = "/remote/claim/callback?claim_id=" + claim["claim_id"] + "&state=" + callback_proof(claim)
    for client, url in ((stranger, back + "&return_token=" + token), (computer, back)):
        assert client.get(url, base_url=here).headers["Location"] == "/settings/remote-access?claim_error=invalid_return"
    assert not sent.bodies and not V2Config.load().remote_access.vibe_cloud.instance_id

    assert computer.get(back + "&return_token=" + token, base_url=here).headers["Location"] == "/settings/remote-access"
    until = time.monotonic() + 10
    while (ended := computer.get("/api/remote-access/claims/" + claim["claim_id"], base_url=here).get_json())["state"] not in ("bound", "error", "declined"):
        assert time.monotonic() < until
        time.sleep(0.01)
    assert (ended["state"], ended["hostname"], ended["organization"], ended["shared"]) == ("bound", "fixture.avibe.bot", "Example Studio", True)
    assert [body["pairing_key"] for body in sent.bodies] == [ORDINARY_KEY] and personal_claims.rebind_claims.overview()["binding_state"] == "bound"
    cookie = remote_access.make_session_cookie(V2Config.load(), "actual@fixture.test", "owner-id", session_claims={
        "vibe_instance_id": "inst_A", "vibe_instance_role": "owner", "vibe_instance_access_source": "owner",
        "vibe_instance_authorization_revision": 1})
    assert (open_from_afar(Cookie=f"{remote_access.SESSION_COOKIE_NAME}={cookie}"), open_from_afar()) == (200, 401)
    assert asks(program, "/api/remote-access/unbind/preview", {}).get_json()["error"] == "agent_opened_this"
    assert asks(person, "/api/remote-access/unbind/preview", {}).get_json()["instance_id"] == "inst_A"


def test_device_health_connect_read_and_erase_closed_loop(phones, monkeypatch, capsys):
    """AUTH-SETUP-936: signed-in owner -> caller environment -> `vibe device health`, against a linked phone.

    The real authority chain (session cookie, resource-user snapshot, Agent caller environment, CLI entry
    point) drives connect, a nonempty read and erase; a caller of another instance is refused on
    `vibe device request show|wait`. The phone side is the channel test phone with real consent
    (tests/test_device_health_consent.py).
    """
    from core.caller_context import CALLER_CONTEXT_ENV_NAMES, caller_env_for_platform_payload
    from core.handlers.device_health_transaction import live_writer
    from modules.im import MessageContext
    from storage import resource_access_service
    from tests.test_instance_device_registry import login
    from tests.test_mobile_health import upload_payload

    from storage.db import get_cached_sqlite_engine
    from storage.models import agent_sessions
    from storage.settings_service import upsert_scope

    store, add = phones
    phone = add("owner", "closed-loop").enroll()
    cfg = V2Config.load()
    session_id = "ses_device_closed_loop"
    now = datetime.now(timezone.utc).isoformat()
    with get_cached_sqlite_engine().begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_device_loop", now=now)
        conn.execute(agent_sessions.insert().values(
            id=session_id, scope_id=scope_id, agent_backend="codex", agent_variant="default",
            session_anchor="anchor_device_loop", native_session_id="", status="active", metadata_json="{}",
            created_at=now, updated_at=now, last_active_at=now,
        ))

    def caller_env(subject, instance_id=None):
        signed = remote_access.parse_session_cookie(cfg, login(cfg, subject, "owner"))
        actor = resource_access_service.current_resource_context(signed, is_remote=True)
        if instance_id is not None:
            actor = replace(actor, instance_id=instance_id)
        return caller_env_for_platform_payload(
            {"agent_session_id": session_id,
             "message_metadata": resource_access_service.metadata_with_resource_user_context({}, actor)},
            message=MessageContext(platform="avibe", channel_id=session_id, user_id=f"remote:{actor.subject}"),
        )

    def vibe(line, env):
        for name in CALLER_CONTEXT_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(sys, "argv", line.split())
        with pytest.raises(SystemExit) as exited:
            cli.main()
        out = capsys.readouterr()
        return int(exited.value.code or 0), json.loads(out.out or out.err)

    owner = caller_env("owner")
    assert owner["AVIBE_CALLER_REMOTE"] == "1" and "AVIBE_CALLER_RESOURCE_CONTEXT" in owner
    code, asked = vibe("vibe device health connect --wait 0", owner)
    request = asked["request"]
    assert code == 0 and request["operation"] == "health.connect" and request["next"]

    names = ["steps", "sleep"]
    claim = phone.claim(request["id"])
    grant = phone.consume(claim, names, phone.approve(claim, names))
    with live_writer() as w:
        day = datetime.fromtimestamp(w.now, timezone.utc).date().isoformat()
        w.upload(phone.token, dict(upload_payload(seq=1, day=day, names=tuple(names)), stream="recent", grant_id=grant))

    code, status = vibe("vibe device health status", owner)
    assert code == 0 and status["connected"] and status["device"]["id"] == phone.device
    code, read = vibe("vibe device health read --metric steps --period today", owner)
    assert code == 0 and read["metrics"]["steps"]["items"][0]["value"] == {"count": 987654321}

    # A caller of another instance learns nothing about this request.
    outsider = caller_env("owner", instance_id="another-instance")
    for line in (f"vibe device request show {request['id']}", f"vibe device request wait {request['id']} --wait 0"):
        code, refused = vibe(line, outsider)
        assert code == 1 and refused["ok"] is False and request["id"] not in json.dumps(refused)

    code, erased = vibe("vibe device health disconnect --erase", owner)
    assert code == 0 and erased["purged"] is True
    with store.transaction(read_only=True) as db:
        assert db.execute("SELECT count(*) FROM health_days").fetchone()[0] == 0
    code, after = vibe("vibe device health status", owner)
    assert after["connected"] is False and "vibe device health connect" in after["next"]


@pytest.fixture
def _auth_released_enrollment(instance_kind, stable_owner, tagged_device_seed, prepare_moved_device):
    # Run the isolated tagged writer and finish guarded startup in fixture setup.
    # Native-process and Keychain guards remain installed throughout the scenario.
    phase = f"auth-{instance_kind}-{'subject' if stable_owner else 'email'}"
    old = json.loads((tagged_device_seed(phase).parent / 'phone.json').read_text())
    return old, prepare_moved_device(phase)


@pytest.mark.parametrize("instance_kind", ["personal", "organization"])
@pytest.mark.parametrize("stable_owner", [False, True], ids=["email-cloud", "subject-cloud"])
def test_mobile_health_fake_device_connect_read_and_revoke_closed_loop(
    monkeypatch, instance_kind, stable_owner, _auth_released_enrollment,
):
    """AUTH-SETUP-186: the represented owner can erase retained Health; only personal can read it."""
    from core.caller_context import caller_env_for_platform_payload
    from core.handlers import devices
    from core.mobile_health_contract import MobileError
    from modules.im import MessageContext
    from storage import resource_access_service
    from storage.db import get_cached_sqlite_engine
    from storage.models import agent_sessions
    from storage.settings_service import upsert_scope
    from tests.test_device_channel_service import candidate
    from tests.test_device_health_cleanup import phone
    from vibe import permissions
    from vibe.authorization import invocation_authority

    old, moved = _auth_released_enrollment
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    assert cloud.instance_kind == instance_kind
    state = remote_access_authorization_service.reconcile_instance_binding(instance_id=cloud.instance_id,
                                                                           instance_kind=instance_kind)
    assert state['ready']
    subject, email = 'owner', 'owner@test.invalid'
    projection = {
        'instance': {'id': cloud.instance_id, 'name': 'Fixture', 'access_mode': 'allowlist',
                     'organization': {'id': 'org_synthetic'} if instance_kind == 'organization' else None},
        'access': {'owner': {'user_id': subject, 'email': None} if stable_owner else {'email': email},
                   'entries': [{'kind': 'email', 'value': 'colleague@example.test', 'role': 'member'}]
                              if instance_kind == 'organization' else []},
    }
    monkeypatch.setattr(permissions, 'get_current_permissions', lambda *_: SimpleNamespace(source='live', projection=projection))
    cookie, viewer, did = phone(config, 'test-iphone')
    signed = remote_access.parse_session_cookie(config, cookie)
    assert signed is not None and signed['sub'] == viewer[1] == subject
    actor = resource_access_service.current_resource_context(signed, is_remote=True)
    session_id = 'ses_mobile_synthetic'
    stamp = datetime.now(timezone.utc).isoformat()
    with get_cached_sqlite_engine().begin() as reg:
        scope = upsert_scope(reg, platform='avibe', scope_type='project', native_id='proj_mobile_synthetic', now=stamp)
        reg.execute(agent_sessions.insert().values(id=session_id, scope_id=scope, agent_backend='codex',
                    agent_variant='default', session_anchor='anchor_mobile', native_session_id='', status='active',
                    metadata_json='{}', created_at=stamp, updated_at=stamp, last_active_at=stamp))
    env = caller_env_for_platform_payload(
        {'agent_session_id': session_id, 'message_metadata': resource_access_service.metadata_with_resource_user_context({}, actor)},
        message=MessageContext(platform='avibe', channel_id=session_id, user_id=f'remote:{actor.subject}'))
    assert env['AVIBE_SESSION_ID'] == session_id
    assert env['AVIBE_CALLER_REMOTE'] == '1' and 'AVIBE_CALLER_RESOURCE_CONTEXT' in env
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('AVIBE_AGENT_NAME', '伙伴')
    store = moved.mobile_store()
    def days():
        with store.transaction(read_only=True) as db:
            return [tuple(row) for row in db.execute('SELECT device_id,metric,day,item FROM health_days ORDER BY 1,2,3')]
    before = days()
    assert before and {r[0] for r in before} == {old['device_id']}
    with store.transaction(read_only=True) as db:
        row = db.execute('SELECT owner_subject FROM devices WHERE id=?', (old['device_id'],)).fetchone()
        assert row is not None and row[0] == (subject if stable_owner else None)
    token, challenge = candidate()
    if not stable_owner:
        with pytest.raises(MobileError) as denied:
            devices.issue_paired_link(viewer, cloud.instance_id, {'challenge': challenge})
        assert (denied.value.status, denied.value.code) == (403, 'instance_not_eligible')
        assert days() == before
        projection['access']['owner']['user_id'] = subject
    code = devices.issue_paired_link(viewer, cloud.instance_id, {'challenge': challenge})['code']
    from storage.device_cutover import open_paired_source
    adopted = devices.redeem_link({'code': code, 'credential': token}, old['credential'], open_source=open_paired_source)
    assert adopted['device_id'] == did
    manifest = devices.report_manifest(token, dict(contract=1, app_version='1', os_version='1', timezone='UTC',
                                      capabilities={'health':'available'}), open_source=open_paired_source)
    assert bool(manifest.get('grant_id')) is (instance_kind == 'personal')
    assert days() == before
    projection['access']['owner']['email'] = 'changed@example.test'
    with invocation_authority(cli._cli_invocation_authority()):
        ctx = devices.invocation()
        assert ctx.authority.is_remote and ctx.authority.subject == subject and ctx.session_id == session_id
        day = old['days'][0]
        if instance_kind == 'organization':
            for operation, args in [(devices.health_status, ()), (devices.health_read, (['steps'],))]:
                with pytest.raises(MobileError) as refused:
                    operation(ctx, *args)
                assert (refused.value.status, refused.value.code) == (409, 'health_unavailable_on_organization')
            assert days() == before
        else:
            assert devices.health_status(ctx)['read_allowed']
            metrics = devices.health_read(ctx, ['steps', 'sleep', 'heart_rate', 'resting_heart_rate', 'hrv'],
                                          start=day, end=day)['metrics']
            assert metrics['steps']['items'][0]['value'] == {'count': 987654321}
            assert metrics['sleep']['items'][0]['value']['in_bed_minutes'] is None
            assert metrics['heart_rate']['items'][0]['value'] == {'min_bpm': 50, 'average_bpm': 72.5, 'max_bpm': 140}
            assert metrics['resting_heart_rate']['items'][0]['value'] == {'bpm': 55}
            assert metrics['hrv']['items'][0]['value'] == {'sdnn_ms': 42.5} and not metrics['hrv']['confirmation_required']
        with store.transaction(read_only=True) as db:
            audits = [dict(row) for row in db.execute('SELECT * FROM accesses')]
        assert any(r['operation'] == 'health.read' and r['caller'] == '伙伴' and r['session_id'] == session_id
                   for r in audits) is (instance_kind == 'personal')
        assert '987654321' not in json.dumps(audits)
        assert devices.erase_health(ctx) == {'purged': True}
    from tests.fixtures.device_storage.released_health_days import dated_upload
    stale_upload = dict(dated_upload(seq=22, day=day, names=['steps']),
                        grant_id=manifest.get('grant_id', '0' * 32), stream='recent')
    with pytest.raises(MobileError) as retired:
        devices.upload_health_days(token, stale_upload, open_source=open_paired_source)
    assert (retired.value.status, retired.value.code) == (
        409, 'grant_retired' if instance_kind == 'personal' else 'health_unavailable_on_organization')
    assert days() == [] and b'987654321' not in store.path.read_bytes()
    with store.transaction(read_only=True) as db:
        assert not db.execute('SELECT 1 FROM devices WHERE revoked_at IS NULL').fetchone()
        audits = [dict(row) for row in db.execute('SELECT * FROM accesses')]
    assert not any(r['operation'] == 'health.read' for r in audits)
    assert any(r['operation'] == 'health.revoke' and r['session_id'] == session_id for r in audits)
    assert '987654321' not in json.dumps(audits)


def test_selected_cli_health_refusal_recovers_through_setup_http(monkeypatch, tmp_path):
    """AUTH-SETUP-133: deterministic command boundary -> real HTTP setup projection.

    UI Wizard/final-admission consumption is covered separately; this does not
    claim the partial AUTH-SETUP-123 real-browser-to-real-API journey.
    """
    from vibe import api, internal_client

    selected = tmp_path / "selected CLI" / "codex"
    commands = CliCommandObservations().bind(monkeypatch)
    commands.replace(selected, stdout="", exit_code=1, stderr="Missing dependency\nNode.js v22.18.0")
    config = V2Config.default()
    config.agents.codex.enabled = True
    config.agents.codex.cli_path = str(selected)
    save_direct_auth_config(config)
    harness = AuthSetupScenarioHarness()
    client = app.test_client()
    auth = {"key": "fixture-only-key"}
    application = {"state": "applied"}
    monkeypatch.setattr(api, "get_codex_auth", lambda: {"ok": True, "active_auth_mode": "api_key" if auth["key"] else "none"})
    async def applied(*_args, **_kwargs):
        return {"status_code": 200, "body": {"ok": True, "state": application["state"], "controller_pid": 123}}
    monkeypatch.setattr(internal_client, "backend_application", applied)
    monkeypatch.setattr(api, "_backend_apply_receipts", {})
    monkeypatch.setattr(api, "_cached_latest", lambda _name: None)
    monkeypatch.setattr(api, "_codex_process_status", lambda _path: "stopped")
    runner = ScenarioRunner(harness)
    def refused(_h):
        runtime, connection = harness.cli_setup_snapshot(client, "codex", str(selected))
        assert runtime["installed"] and runtime["status"] == "broken" and runtime["current_version"] is None
        assert connection["cli_status"] == "broken" and not connection["entry_eligible"]
        assert V2Config.load().agents.codex.cli_path == str(selected)
        assert not V2Config.load().setup_completed
    def replace(_h):
        commands.replace(selected, stdout="codex-cli 0.162.1")
    def recovered(_h):
        runtime, connection = harness.cli_setup_snapshot(client, "codex", str(selected))
        assert runtime["status"] == "ok" and runtime["resolved_path"] == str(selected)
        assert connection["entry_eligible"] and connection["auth"] == "api_key"
        auth["key"] = None
        assert not harness.cli_setup_snapshot(client, "codex", str(selected))[1]["entry_eligible"]
        auth["key"] = "fixture-only-key"
        application["state"] = "draining"
        assert not harness.cli_setup_snapshot(client, "codex", str(selected))[1]["entry_eligible"]
        application["state"] = "applied"
        assert harness.cli_setup_snapshot(client, "codex", str(selected))[1]["entry_eligible"]
        hub = V2Config.load()
        hub.model_hub.agents["codex"].mode = "hub"
        hub.model_hub.sources = []
        hub.save()
        source_blocked = harness.cli_setup_snapshot(client, "codex", str(selected))[1]
        assert source_blocked["supply_mode"] == "hub" and not source_blocked["entry_eligible"]
        save_direct_auth_config()
        assert harness.cli_setup_snapshot(client, "codex", str(selected))[1]["entry_eligible"]
    def complete(_h):
        response = client.post("/api/config", json={"setup_completed": True}, headers=csrf_headers(client))
        assert response.status_code == 200 and V2Config.load().setup_completed
        assert V2Config.load().agents.codex.cli_path == str(selected)
    asyncio.run(runner.run(ScenarioStep("refuse", refused), ScenarioStep("replace", replace), ScenarioStep("reobserve-and-gates", recovered), ScenarioStep("complete", complete)))
    ScenarioExpect.step_history(runner, ["refuse", "replace", "reobserve-and-gates", "complete"])
    assert commands.calls and {path for _backend, path in commands.calls} == {str(selected)}


def test_setup_finishes_without_a_provider_closed_loop(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-161 — 「稍后再配」 through the real config boundary.

    A fresh install with no Model Hub source sends the one write the Wizard's
    Set up later sends, then reads back what the shell and the home read: the
    config's own setup projection, and the main Bot's backend connection whose
    `auth` is what the home's model card keys on.
    """
    from vibe import api, internal_client

    monkeypatch.setattr(
        internal_client, "reconcile_platforms",
        AsyncMock(return_value={"status_code": 200, "body": {"ok": True}}),
    )
    # The controller answers that the backend's config is applied; what the home
    # reads from the connection is the supply verdict, not process state.
    monkeypatch.setattr(
        internal_client, "backend_application",
        AsyncMock(return_value={"status_code": 200, "body": {"ok": True, "state": "applied", "controller_pid": 123}}),
    )
    monkeypatch.setattr(api, "_backend_apply_receipts", {})
    monkeypatch.setattr(
        ui_server, "_schedule_service_restart_for_config_fallback",
        Mock(side_effect=AssertionError("unexpected restart")),
    )
    V2Config.default().save()
    client = app.test_client()
    runner = ScenarioRunner(SimpleNamespace())

    def fresh(_h):
        envelope = client.get("/api/config").get_json()
        assert envelope["setup_completed"] is False
        assert envelope["setup_state"]["needs_setup"] is True
        assert V2Config.load().model_hub.sources == []

    def later(_h):
        response = client.post("/api/config", json={"setup_completed": True}, headers=csrf_headers(client))
        assert response.status_code == 200, response.get_json()

    def read_back(_h):
        envelope = client.get("/api/config").get_json()
        assert envelope["setup_completed"] is True
        assert envelope["setup_state"]["needs_setup"] is False
        saved = V2Config.load()
        # Finishing chose nothing about supply.
        assert saved.model_hub.sources == []

    def home_sees_no_model(_h):
        response = client.get("/api/backend/vibey/connection")
        assert response.status_code == 200, response.get_json()
        # `auth: none` is what the home's Getting started reads as "Give Vibey a model".
        assert response.get_json()["auth"] == "none"

    steps = [("fresh", fresh), ("later", later), ("read_back", read_back), ("home_sees_no_model", home_sees_no_model)]
    asyncio.run(runner.run(*(ScenarioStep(name, action) for name, action in steps)))
    ScenarioExpect.step_history(runner, [name for name, _ in steps])


def test_auth_setup_catalog_priorities_reference_live_scenarios():
    catalog = yaml.safe_load((ROOT / "tests/scenarios/auth_setup/catalog.yaml").read_text())
    live_ids = {scenario["id"] for scenario in catalog["scenarios"]}

    assert set(catalog.get("next_priority", [])) <= live_ids


def test_mcp_hub_oauth_login_completes_through_owner_callback(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-135 — add publishes needs_login; GET start and callback complete the grant."""
    from tests.scenario_harness.core import BaseScenarioHarness, ScenarioExpect, ScenarioRunner
    from tests.test_mcp_hub_oauth import _LoopbackOauth
    from core.mcp_hub import repository
    from core.mcp_hub.runtime import McpRuntime
    from tests.ui_server_test_helpers import csrf_headers, save_config
    from vibe import internal_client

    save_config(tmp_path).save()
    loopback = _LoopbackOauth()
    loopback.start()
    runtime = McpRuntime()

    async def forward(operation, payload, **_kwargs):
        status, body = await runtime.submit(operation, payload)
        assert status == 200
        return json.loads(body)

    monkeypatch.setattr(internal_client, "mcp_request", forward)
    harness = BaseScenarioHarness()
    runner = ScenarioRunner(harness)
    client = app.test_client()
    headers = csrf_headers(client)
    started = {}

    def start(_h):
        added = client.post(
            "/api/mcp",
            json={"text": json.dumps({"mcpServers": {"suno": {"url": f"{loopback.origin}/mcp"}}})},
            headers=headers,
        )
        body = added.get_json()
        assert added.status_code == 200 and body["ok"] and body["added"][0]["auth"] == "needs_login"
        assert repository.list_packages()[0]["auth"] == "needs_login"
        response = client.get("/api/mcp/suno/oauth/start", headers={"Sec-Fetch-Site": "same-origin"})
        assert response.status_code == 302
        location = response.headers["Location"]
        assert location.startswith(f"{loopback.origin}/authorize?")
        started["authorizeUrl"] = location

    def complete(_h):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(started["authorizeUrl"]).query)
        done = client.get(
            "/api/mcp/oauth/callback?"
            + urllib.parse.urlencode(
                {
                    "state": query["state"][0],
                    "code": "code-1",
                    "iss": loopback.origin,
                }
            ),
        )
        assert done.status_code == 302
        assert "/skills?mcp=suno&oauth=success" in done.headers["Location"]
        listed = repository.list_packages()[0]
        assert listed["auth"] == "ok" and listed["toolCount"] == 1

    try:
        start(harness)
        runner.history.append("start")
        complete(harness)
        runner.history.append("complete")
        ScenarioExpect.step_history(runner, ["start", "complete"])
    finally:
        runtime.stop()
        loopback.stop()


def test_mcp_hub_same_name_oauth_logins_stay_in_their_scope(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-138 — global and project `github` configure templates, then keep separate grants, tokens and return views."""
    from tests.scenario_harness.core import BaseScenarioHarness, ScenarioExpect, ScenarioRunner
    from tests.test_mcp_hub_oauth import _LoopbackOauth
    from core.mcp_hub import oauth as mcp_oauth
    from core.mcp_hub import scope as mcp_scope
    from core.mcp_hub.runtime import McpRuntime
    from storage import projects_service
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from tests.ui_server_test_helpers import csrf_headers, save_config
    from vibe import internal_client

    save_config(tmp_path).save()
    servers = {"global": _LoopbackOauth(), "project": _LoopbackOauth()}
    servers["project"].token_posts = 41  # issues access-42; the global server issues access-1
    for server in servers.values():
        server.start()
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {"github": {"url": "${MCP_URL}"}}}))
    ensure_sqlite_state()
    with create_sqlite_engine().begin() as conn:
        project_id = projects_service.create_project(conn, str(root))["id"]
    runtime = McpRuntime()

    async def forward(operation, payload, **_kwargs):
        status, body = await runtime.submit(operation, payload)
        assert status == 200
        return json.loads(body)

    monkeypatch.setattr(internal_client, "mcp_request", forward)
    harness = BaseScenarioHarness()
    runner = ScenarioRunner(harness)
    client = app.test_client()
    headers = csrf_headers(client)
    query = {"global": "", "project": f"?project={project_id}"}
    keys = {
        "global": mcp_scope.ScopedName(mcp_scope.Scope(), "github"),
        "project": mcp_scope.ScopedName(mcp_scope.project_scope(root, root), "github"),
    }
    started = {}

    def states():
        return {
            scope: client.get(f"/api/mcp{query[scope]}").get_json()["servers"][0]["state"] for scope in ("global", "project")
        }

    def start(_h):
        text = json.dumps({"mcpServers": {"github": {"url": "${MCP_URL}"}}})
        assert client.post("/api/mcp", json={"text": text}, headers=headers).get_json()["ok"]
        approved = client.post(f"/api/mcp/github/approve{query['project']}", headers=headers).get_json()
        assert approved["ok"], approved
        assert states() == {"global": "needs_config", "project": "needs_config"}
        for scope in ("global", "project"):
            configured = client.post(f"/api/mcp/github/configure{query[scope]}", json={
                "env": {"MCP_URL": f"{servers[scope].origin}/mcp"},
            }, headers=headers).get_json()
            assert configured["ok"], configured
            detail = client.get(f"/api/mcp/github{query[scope]}").get_json()
            assert detail["server"]["url"] == "${MCP_URL}"
            response = client.get(f"/api/mcp/github/oauth/start{query[scope]}", headers={"Sec-Fetch-Site": "same-origin"})
            assert response.status_code == 302
            assert response.headers["Location"].startswith(f"{servers[scope].origin}/authorize?")
            started[scope] = urllib.parse.parse_qs(urllib.parse.urlparse(response.headers["Location"]).query)
        assert started["global"]["state"] != started["project"]["state"]
        assert states() == {"global": "needs_login", "project": "needs_login"}

    def complete(scope):
        params = {"state": started[scope]["state"][0], "code": "code-1", "iss": servers[scope].origin}
        done = client.get("/api/mcp/oauth/callback?" + urllib.parse.urlencode(params))
        assert done.status_code == 302
        location = urllib.parse.urlparse(done.headers["Location"])
        back = {"mcp": ["github"], "oauth": ["success"]}
        if scope == "project":
            back.update(scope=["project"], project=[project_id])
        # Each login returns to the view it started from: same server name, its own scope.
        assert (location.path, urllib.parse.parse_qs(location.query)) == ("/skills", back)

    def complete_project(_h):
        complete("project")
        assert states() == {"global": "needs_login", "project": "ok"}
        assert f'"{servers["project"].access}"' in mcp_oauth.oauth_path(keys["project"]).read_text()
        assert "access_token" not in mcp_oauth.oauth_path(keys["global"]).read_text()

    def complete_global(_h):
        complete("global")
        assert states() == {"global": "ok", "project": "ok"}
        assert f'"{servers["global"].access}"' in mcp_oauth.oauth_path(keys["global"]).read_text()
        assert f'"{servers["global"].access}"' not in mcp_oauth.oauth_path(keys["project"]).read_text()

    try:
        for step, action in (("start", start), ("project", complete_project), ("global", complete_global)):
            action(harness)
            runner.history.append(step)
        ScenarioExpect.step_history(runner, ["start", "project", "global"])
    finally:
        runtime.stop()
        for server in servers.values():
            server.stop()


@pytest.mark.parametrize("vendor", ["openai", "anthropic", "gemini", "kimi", "xai"])
@pytest.mark.parametrize("identity_case", ["valid", "invalid_utf8", "token_whitespace"])
def test_subscription_identity_survives_oauth_completion_and_http_replay(monkeypatch, tmp_path, vendor, identity_case):
    """Scenario: AUTH-SETUP-124 — HTTP completion, custody, projection and replay."""
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineStateStore

    harness = HubOAuthScenarioHarness(tmp_path)
    harness.adapter.observation = replace(
        engine_served_observation("gemini", models=("identity-model",)),
        protocol={"openai": "openai_responses", "anthropic": "anthropic"}.get(vendor, "openai_chat"),
    )
    engine = EngineStateStore(tmp_path / "engine")
    runtime = CLIProxyEngineAdapter(supervisor=object(), state_store=engine)
    harness.adapter.subscription_account_label = runtime.subscription_account_label
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: harness.service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    headers = csrf_headers(client, base_url)
    created = []
    for index, email in enumerate(("first@example.com", "用户@example.com"), start=1):
        started = client.post(
            "/api/models/oauth/start", json={"vendor": vendor, "channel": "hub"},
            headers=headers, base_url=base_url,
        )
        assert started.status_code == 200
        flow = started.get_json()["flow"]
        ref = engine.bind_oauth_credential(flow["source_id"], vendor, f"account-{index}.json")
        identity = {"email": email}
        if identity_case == "invalid_utf8":
            identity = {"email": "\ud800@example.com"}
        elif identity_case == "token_whitespace":
            identity = {"username": "opaque-secret", "refresh_token": " opaque-secret "}
        engine.write_oauth_auth_file(f"account-{index}.json", {
            "type": _OAUTH_ENDPOINTS[vendor][2],
            "prefix": engine.credential_metadata(ref)["prefix"],
            # The pinned Kimi grant has a device ID, not an account label.
            **({"device_id": f"device-{index}"} if vendor == "kimi" else identity),
            "access_token": f"private-access-fixture-{index}",
        })
        harness.adapter.flows[flow["flow_id"]] = replace(
            harness.adapter.flows[flow["flow_id"]], state="success", credential_ref=ref,
        )
        endpoint = f"/api/models/oauth/status/{flow['flow_id']}"
        completed = client.get(endpoint, base_url=base_url)
        assert completed.status_code == 200
        source = completed.get_json()["source"]
        seed = seeded_source_name(vendor)
        assert source["display_name"] == (seed if index == 1 else f"{seed} {index}")
        assert source["account_label"] == (email if vendor != "kimi" and identity_case == "valid" else None)
        assert "private-access-fixture" not in json.dumps(completed.get_json())
        assert "opaque-secret" not in json.dumps(completed.get_json())
        assert client.get(endpoint, base_url=base_url).get_json()["source"] == source
        created.append(source)
    sources = client.get("/api/models/sources", base_url=base_url)
    assert sources.status_code == 200
    assert sources.get_json()["sources"] == created
    assert len(harness.store.config.sources) == 2
    assert len({source["id"] for source in created}) == 2
    assert [row["account_label"] for row in sources.get_json()["sources"]] == (
        ["first@example.com", "用户@example.com"] if vendor != "kimi" and identity_case == "valid" else [None, None]
    )
    assert harness.adapter.revoked == []


@pytest.mark.parametrize(
    ("access", "role"),
    [("local", "owner"), ("personal", "owner"), ("organization", "owner"), ("organization", "member")],
)
def test_setup_completion_uses_the_same_authorized_config_flow(monkeypatch, tmp_path, access, role):
    """Scenario: AUTH-SETUP-405 — real auth, CSRF, config persistence and read-back."""
    from config.v2_settings import SettingsStore
    from vibe import internal_client

    config = _save_config(tmp_path, paired=True, instance_kind="personal" if access == "local" else access)
    pairing = config.remote_access
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda *_args: None)
    reconcile = AsyncMock(return_value={"status_code": 200, "body": {"ok": True}})
    monkeypatch.setattr(internal_client, "reconcile_platforms", reconcile)
    # Any unintended runtime action must fail instead of starting a real process.
    monkeypatch.setattr(remote_access, "reconcile", Mock(side_effect=AssertionError("pairing changed")))
    monkeypatch.setattr(
        ui_server, "_schedule_service_restart_for_config_fallback",
        Mock(side_effect=AssertionError("unexpected restart")),
    )
    client = app.test_client()
    base_url = "http://localhost" if access == "local" else "https://alex.avibe.bot"
    peer = {"REMOTE_ADDR": "127.0.0.1" if access == "local" else "203.0.113.44"}
    if access != "local":
        client.set_cookie(
            remote_access.SESSION_COOKIE_NAME,
            remote_session_cookie(
                config, "owner@example.com", "owner-1",
                role=role,
                access_source="owner" if role == "owner" else "organization_group",
                organization_id="组织-甲" if access == "organization" else None,
                organization_member_id="成员-甲" if access == "organization" else None,
                organization_role=role if access == "organization" else None,
                group_ids=["研发组"] if access == "organization" else None,
            ),
            domain="alex.avibe.bot",
        )
    headers = csrf_headers(client, base_url=base_url)
    SettingsStore.reset_instance()
    try:
        session = client.get("/api/session", base_url=base_url, environ_base=peer).get_json()
        assert session["remote"] is (access != "local")
        assert session["capabilities"]["can_manage_instance"] is True
        initial = client.get("/api/config", base_url=base_url, environ_base=peer)
        assert initial.status_code == 200
        assert initial.get_json()["setup_state"]["needs_setup"] is True
        settings = client.get("/api/settings?platform=slack", base_url=base_url, environ_base=peer)
        assert settings.status_code == 200

        # Use the same narrow POSTs as the platform step and Summary.
        for payload in (
            {"slack": {"bot_token": "xoxb-setup-fixture", "app_token": "xapp-setup-fixture"}},
            {"setup_completed": True, "update": {"auto_update": False}},
        ):
            response = client.post(
                "/api/config", json=payload, headers=headers, base_url=base_url, environ_base=peer,
            )
            assert response.status_code == 200, response.get_json()
        assert response.get_json()["setup_state"]["needs_setup"] is False

        saved = V2Config.load()
        assert saved.setup_completed is True
        assert saved.slack.bot_token == "xoxb-setup-fixture"
        assert saved.remote_access == pairing
        assert saved.setup_state()["needs_setup"] is False
        reread = client.get("/api/config", base_url=base_url, environ_base=peer)
        assert reread.status_code == 200
        assert reread.get_json()["setup_state"]["needs_setup"] is False
        reconcile.assert_awaited()
    finally:
        SettingsStore.reset_instance()


def test_authorized_config_envelope_and_completion_persistence_closed_loop(monkeypatch, tmp_path):
    """AUTH-SETUP-123: Scenario: AUTH-SETUP-122 — the authorized `/api/config` envelope, and completion
    persistence that reads back.

    This is the producer half of setup's config prerequisite. Unauthenticated remote
    access is refused and persists nothing; an authorized read returns every field
    `readSetupConfig()` requires — a 200 missing one of them is unread state in the shell,
    so setup could never finish against it; the two narrow completion POSTs persist through
    CSRF; and the next read reports the new state rather than the old projection.

    What the 401 here is: remote authentication refusal. The server keeps no record that a
    prerequisite read happened, and nothing in this test implements or observes the shell's
    fresh-read rule — it would pass unchanged with that rule deleted from `Wizard.tsx`.

    Complementary coverage, not a journey. The browser half — unread or disabled evidence
    producing zero mutation and no completion, and recovery only through an explicit
    successful read — is asserted against controlled responses in the `fresh prerequisite
    boundary` cases of `ui/src/components/onboarding/WizardCompletion.test.tsx`. Neither
    layer exercises a real browser against this real boundary; that assembled journey is
    not covered here and stays with the integrated acceptance owner.
    """
    from config.v2_settings import SettingsStore
    from vibe import internal_client

    config = _save_config(tmp_path, paired=True, instance_kind="personal")
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda *_args: None)
    monkeypatch.setattr(
        internal_client, "reconcile_platforms",
        AsyncMock(return_value={"status_code": 200, "body": {"ok": True}}),
    )
    # Neither the refusal nor the completion may reach a real runtime action.
    monkeypatch.setattr(remote_access, "reconcile", Mock(side_effect=AssertionError("pairing changed")))
    monkeypatch.setattr(
        ui_server, "_schedule_service_restart_for_config_fallback",
        Mock(side_effect=AssertionError("unexpected restart")),
    )
    base_url = "https://alex.avibe.bot"
    peer = {"REMOTE_ADDR": "203.0.113.44"}
    SettingsStore.reset_instance()
    try:
        anonymous = app.test_client()
        # Authentication, not a prerequisite check: the refusal is about who is asking.
        # The shell classifies this answer as unread, but that classification is the
        # shell's, and this boundary is unaware of it.
        unauthenticated = anonymous.get("/api/config", base_url=base_url, environ_base=peer, follow_redirects=False)
        assert unauthenticated.status_code == 401
        assert unauthenticated.get_json()["error"] == "remote_access_login_required"

        refused = anonymous.post(
            "/api/config",
            json={"setup_completed": True, "slack": {"bot_token": "xoxb-must-not-persist"}},
            base_url=base_url, environ_base=peer, follow_redirects=False,
        )
        assert refused.status_code == 401
        blocked = V2Config.load()
        assert blocked.setup_completed is False
        assert blocked.slack.bot_token != "xoxb-must-not-persist"
        assert blocked.setup_state()["needs_setup"] is True

        client = app.test_client()
        client.set_cookie(
            remote_access.SESSION_COOKIE_NAME,
            remote_session_cookie(config, "owner@example.com", "owner-1", role="owner", access_source="owner"),
            domain="alex.avibe.bot",
        )
        headers = csrf_headers(client, base_url=base_url)
        read = client.get("/api/config", base_url=base_url, environ_base=peer)
        assert read.status_code == 200
        envelope = read.get_json()
        # The exact shape readSetupConfig() validates before setup may act on it.
        assert envelope["version"] == "v2"
        assert isinstance(envelope["setup_completed"], bool)
        assert isinstance(envelope["platforms"]["primary"], str)
        assert isinstance(envelope["platforms"]["enabled"], list)
        assert all(isinstance(name, str) for name in envelope["platforms"]["enabled"])
        assert isinstance(envelope["runtime"], dict)
        assert isinstance(envelope["agents"], dict)
        assert isinstance(envelope["capabilities"]["model_hub"]["enabled"], bool)
        assert isinstance(envelope["model_hub"]["enabled"], bool)
        assert envelope["setup_state"]["needs_setup"] is True

        # The same narrow POSTs the platform step and completion actually send.
        for payload in (
            {"slack": {"bot_token": "xoxb-fresh-prerequisite", "app_token": "xapp-fresh-prerequisite"}},
            {"setup_completed": True},
        ):
            completed = client.post(
                "/api/config", json=payload,
                headers=headers, base_url=base_url, environ_base=peer,
            )
            assert completed.status_code == 200, completed.get_json()
        assert completed.get_json()["setup_state"]["needs_setup"] is False
        saved = V2Config.load()
        assert saved.setup_completed is True
        assert saved.slack.bot_token == "xoxb-fresh-prerequisite"
        # The envelope is produced per call, so a read taken after the write reports the
        # new state. That is what makes an uncached re-read worth doing in the shell; this
        # boundary neither requires nor notices one.
        reread = client.get("/api/config", base_url=base_url, environ_base=peer)
        assert reread.status_code == 200
        assert reread.get_json()["setup_completed"] is True
        assert reread.get_json()["setup_state"]["needs_setup"] is False
    finally:
        SettingsStore.reset_instance()


def test_pet_window_reads_setup_finished_in_the_main_window_closed_loop(monkeypatch, tmp_path):
    """Scenarios: AUTH-SETUP-128 producer — the desktop pet leaves setup-pending once setup is
    finished in the main window.

    Two clients share one signed-in principal, as the pet and main windows share one
    session. The `/pet` document is the non-sensitive SPA shell, served without a
    session like every client route; what it shows is decided by `/api/config`, which
    refuses an unauthenticated read and, for the signed-in pet, reports setup pending
    with the `mode` and `setup_state` fields `isSetupComplete()` reads. The main window
    then finishes setup through the same narrow CSRF-gated POSTs as the wizard, with no
    message to the pet, and the pet's next read reports setup complete.

    What this proves is the server half the pet relies on: its re-read is answered per
    call, so a re-read after the main window's write sees it. When the pet re-reads
    (summon, focus, visibility), its exemption from the setup redirect, and how it
    orders overlapping reads are browser rules, asserted against controlled responses
    in `ui/src/pet/PetPage.test.tsx` and `ui/src/lib/remoteAuth.test.ts`. Neither layer
    runs the two real windows; that journey stays with the desktop shell PR.
    """
    from config.v2_settings import SettingsStore
    from vibe import internal_client

    config = _save_config(tmp_path, paired=True, instance_kind="personal")
    ui_dist = tmp_path / "dist"
    ui_dist.mkdir()
    (ui_dist / "index.html").write_text("<html>avibe</html>", encoding="utf-8")
    monkeypatch.setattr(ui_server, "get_ui_dist_path", lambda: ui_dist)
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda *_args: None)
    monkeypatch.setattr(
        internal_client, "reconcile_platforms",
        AsyncMock(return_value={"status_code": 200, "body": {"ok": True}}),
    )
    # Finishing setup may not reach a real runtime action.
    monkeypatch.setattr(remote_access, "reconcile", Mock(side_effect=AssertionError("pairing changed")))
    monkeypatch.setattr(
        ui_server, "_schedule_service_restart_for_config_fallback",
        Mock(side_effect=AssertionError("unexpected restart")),
    )
    base_url = "https://alex.avibe.bot"
    peer = {"REMOTE_ADDR": "203.0.113.44"}

    def signed_in():
        client = app.test_client()
        client.set_cookie(
            remote_access.SESSION_COOKIE_NAME,
            remote_session_cookie(config, "owner@example.com", "owner-1", role="owner", access_source="owner"),
            domain="alex.avibe.bot",
        )
        return client

    SettingsStore.reset_instance()
    try:
        anonymous = app.test_client()
        shell = anonymous.get("/pet", base_url=base_url, environ_base=peer, headers={"Accept": "text/html"})
        assert shell.status_code == 200
        assert shell.headers["Cache-Control"] == "no-store, private"
        refused = anonymous.get("/api/config", base_url=base_url, environ_base=peer)
        assert refused.status_code == 401
        assert refused.get_json()["error"] == "remote_access_login_required"

        pet, main = signed_in(), signed_in()
        pending = pet.get("/api/config", base_url=base_url, environ_base=peer)
        assert pending.status_code == 200
        assert pending.get_json()["mode"]
        assert pending.get_json()["setup_state"]["needs_setup"] is True

        headers = csrf_headers(main, base_url=base_url)
        for payload in (
            {"slack": {"bot_token": "xoxb-pet-fixture", "app_token": "xapp-pet-fixture"}},
            {"setup_completed": True},
        ):
            response = main.post("/api/config", json=payload, headers=headers, base_url=base_url, environ_base=peer)
            assert response.status_code == 200, response.get_json()

        reread = pet.get("/api/config", base_url=base_url, environ_base=peer)
        assert reread.status_code == 200
        assert reread.get_json()["mode"]
        assert reread.get_json()["setup_state"]["needs_setup"] is False
    finally:
        SettingsStore.reset_instance()


def test_limited_show_identity_closed_loop_installs_guest_lease(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-404"""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path)
    cloud = config.remote_access.vibe_cloud
    cloud.backend_url = "https://backend.test"
    cloud.issuer = "https://backend.test"
    cloud.jwks_uri = "https://backend.test/oauth/jwks.json"
    config.save()
    monkeypatch.setattr(
        ShowPageStore,
        "_resolve_instance_ownership",
        staticmethod(lambda: {"mode": "organization", "organization_id": "组织-甲"}),
    )

    store = ShowPageStore()
    try:
        page = store.ensure("limited-identity-scenario")
        access = store.get_access(page.session_id)
        assert access is not None
        applied = store.apply_access(
            page.session_id,
            expected_revision=access.revision,
            target_access_mode="limited",
            target_share_id=page.share_id,
            target_entries=[
                {
                    "kind": "group",
                    "value": "研发组",
                    "organization_id": "组织-甲",
                }
            ],
        )
        assert applied.status == "applied"
    finally:
        store.close()

    client = app.test_client()
    remote_peer = {"REMOTE_ADDR": "203.0.113.44"}
    navigation = client.get(
        f"/p/{page.share_id}/reports/daily?tab=1",
        base_url="https://alex.avibe.bot",
        environ_base=remote_peer,
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert navigation.status_code == 302
    authorize_url = urllib.parse.urlsplit(navigation.headers["Location"])
    assert authorize_url.path == (
        "/api/v1/instances/inst_123/show-identity/authorize"
    )
    authorize_query = urllib.parse.parse_qs(authorize_url.query)
    state = authorize_query["state"][0]
    nonce = authorize_query["nonce"][0]

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issued_at = int(time.time())
    assertion = jwt.encode(
        {
            "iss": cloud.issuer,
            "aud": f"avibe-show-identity:{cloud.client_id}",
            "sub": "访客-甲",
            "iat": issued_at,
            "exp": issued_at + 300,
            "jti": f"scenario-{time.time_ns()}",
            "nonce": nonce,
            "instance_id": cloud.instance_id,
            "verified_email": "viewer@example.com",
            "organization_id": "组织-甲",
            "organization_member_id": "成员-甲",
            "organization_role": "member",
            "group_ids": ["研发组"],
        },
        private_key,
        algorithm="RS256",
        headers={"typ": "JWT", "kid": "scenario"},
    )

    class ScenarioJwkClient:
        def __init__(self, uri, *, timeout):
            assert uri == cloud.jwks_uri
            assert timeout == 5

        def get_signing_key_from_jwt(self, token):
            assert token == assertion
            return SimpleNamespace(key=private_key.public_key())

    monkeypatch.setattr("vibe.account_assertion.PyJWKClient", ScenarioJwkClient)
    form = {"state": state, "assertion": assertion}
    callback = client.post(
        show_identity.CALLBACK_PATH,
        base_url="https://alex.avibe.bot",
        environ_base=remote_peer,
        data=form,
        follow_redirects=False,
    )
    assert callback.status_code == 303
    assert callback.headers["Location"] == f"/p/{page.share_id}/reports/daily?tab=1"
    assert show_identity.show_guest_cookie_name(page.share_id) in callback.headers[
        "Set-Cookie"
    ]

    admitted = client.get(
        f"/p/{page.share_id}/__show/me",
        base_url="https://alex.avibe.bot",
        environ_base=remote_peer,
    )
    assert admitted.status_code == 200
    assert admitted.get_json() == {"authenticated": False, "canAnnotate": False}

    replay = app.test_client().post(
        show_identity.CALLBACK_PATH,
        base_url="https://alex.avibe.bot",
        environ_base={"REMOTE_ADDR": "203.0.113.45"},
        data=form,
    )
    assert replay.status_code == 400
    assert replay.get_json()["error"] == "replayed_assertion"

    store = ShowPageStore()
    try:
        access = store.get_access(page.session_id)
        assert access is not None
        revoked = store.apply_access(
            page.session_id,
            expected_revision=access.revision,
            target_access_mode="limited",
            target_share_id=page.share_id,
            target_emails=["someone-else@example.com"],
        )
        assert revoked.status == "applied"
    finally:
        store.close()

    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(
            config,
            "viewer@example.com",
            "访客-甲",
            role="viewer",
        ),
        domain="alex.avibe.bot",
    )
    revoked_navigation = client.get(
        f"/p/{page.share_id}/",
        base_url="https://alex.avibe.bot",
        environ_base=remote_peer,
        headers={
            "Accept": "text/html",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
        },
        follow_redirects=False,
    )
    assert revoked_navigation.status_code == 403
    assert "Location" not in revoked_navigation.headers
    assert "You do not have access to this page" in revoked_navigation.text

    revoked_subresource = client.get(
        f"/p/{page.share_id}/app.js",
        base_url="https://alex.avibe.bot",
        environ_base=remote_peer,
    )
    assert revoked_subresource.status_code == 404


class _FakeNextTurnRuntime:
    def __init__(self):
        self.refreshed = False
        self.cleared_settings_keys = []

    async def refresh(self):
        self.refreshed = True

    async def clear_sessions(self, settings_key: str):
        self.cleared_settings_keys.append(settings_key)

    def run_turn(self, settings_key: str) -> str:
        assert self.refreshed, "Expected runtime to be refreshed before the next turn"
        assert settings_key in self.cleared_settings_keys, "Expected stale sessions to be cleared before the next turn"
        return "turn-ok"


class _FakeCodexNextTurnRuntime:
    def __init__(self):
        self.refreshed = False

    async def refresh(self):
        self.refreshed = True

    def run_turn(self) -> str:
        assert self.refreshed, "Expected Codex runtime to be refreshed before the next turn"
        return "turn-ok"


class _CodexProviderBindingSessions:
    def get_agent_session_id(self, *_args, **_kwargs):
        return "thread-existing"

    def ensure_agent_session_id(self, *_args, **_kwargs):
        return "ses-provider"

    def bind_agent_session(self, *_args, **_kwargs):
        return "ses-provider"


class _ReloadingV2ConfigController:
    @property
    def config(self):
        return V2Config.load()


async def _wait_for_flow_cancellation(_flow):
    """Keep an unfinished provider flow alive until the test tears it down."""
    await asyncio.Event().wait()


def _save_remote_web_auth_config() -> V2Config:
    config = V2Config(
        mode="self_host",
        version="v2",
        platform="slack",
        platforms=PlatformsConfig(enabled=["slack"], primary="slack"),
        slack=SlackConfig(bot_token=""),
        runtime=RuntimeConfig(default_cwd="."),
        agents=AgentsConfig(),
        ui=UiConfig(),
        remote_access=RemoteAccessConfig(),
    )
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.public_url = "https://alex.avibe.bot"
    cloud.client_id = "vr_client_123"
    cloud.instance_id = "inst_123"
    cloud.session_secret = "session-secret"
    cloud.authorization_endpoint = "https://backend.test/oauth/authorize"
    cloud.redirect_uri = "https://alex.avibe.bot/auth/callback"
    config.save()
    return config


@pytest.mark.parametrize("setup_host", ["192.0.2.5", "fd00::1", "2001:db8::5", "[2001:db8::5]"])
async def test_cloud_pairing_origin_reaches_effective_ui_listener(monkeypatch, setup_host):
    """Scenario: AUTH-SETUP-907 — every origin consumer reaches the widened UI bind."""
    ipv6 = ":" in setup_host
    if ipv6:
        if not socket.has_ipv6:
            pytest.skip("Platform has no IPv6 support")
        # Probe OS capability separately: failures in the produced bind or URL
        # below must fail the scenario, never become capability skips.
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
                probe.bind(("::1", 0))
        except OSError as exc:
            if exc.errno in {errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT, errno.EADDRNOTAVAIL}:
                pytest.skip(f"IPv6 loopback unavailable: {exc}")
            raise

    config = _save_remote_web_auth_config()
    config.ui.setup_host = setup_host
    config.save()
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(remote_access, "status", lambda cfg: {"running": True, "binary_found": True})
    monkeypatch.setattr(remote_access, "_observed_cloudflared_origin_service", lambda: None)
    requests_seen = []

    async def health(request):
        requests_seen.append(request.path)
        return web.json_response({"ok": True})

    local_ui = web.Application()
    local_ui.router.add_get("/health", health)
    runner = web.AppRunner(local_ui)
    await runner.setup()
    try:
        site = web.TCPSite(runner, host=runtime.effective_ui_bind_host(config), port=0)
        await site.start()
        listener = site._server.sockets[0]
        if ipv6:
            assert listener.family == socket.AF_INET6
            assert listener.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1
        monkeypatch.setenv("VIBE_UI_PORT", str(listener.getsockname()[1]))

        # Consume the persisted config and effective port just as pairing does.
        origin = remote_access.origin_service_for_pairing()
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            response = await client.get(f"{origin}/health")
            assert response.json() == {"ok": True}
        payload = await asyncio.to_thread(remote_access.runtime_status_payload, config)
        assert payload["expected_origin_service"] == origin
        assert payload["ui_healthy"] is True
        assert requests_seen == ["/health"]
    finally:
        await runner.cleanup()

    # Closing the disposable listener must remain visible as an unhealthy UI.
    payload = await asyncio.to_thread(remote_access.runtime_status_payload, config)
    assert payload["ui_healthy"] is False


@pytest.mark.parametrize("consumer", ["cli", "web"])
def test_cloud_pairing_recovery_closed_loop(monkeypatch, tmp_path, capsys, consumer):
    """Scenario: AUTH-SETUP-908 — HTTP failure, fresh CLI/Web retry, durable identity."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = V2Config(
        mode="self_host",
        version="v2",
        platform="slack",
        platforms=PlatformsConfig(enabled=["slack"], primary="slack"),
        slack=SlackConfig(bot_token=""),
        runtime=RuntimeConfig(default_cwd="."),
        agents=AgentsConfig(),
        ui=UiConfig(),
        remote_access=RemoteAccessConfig(),
    )
    config.save()
    monkeypatch.setattr(
        remote_access,
        "_resolve_pairing_backend_addresses",
        lambda host, port: (ipaddress.ip_address("93.184.216.34"),),
    )
    response = {
        "instance_id": "scenario-inst",
        "client_id": "scenario-client",
        "issuer": "https://backend.test",
        "authorization_endpoint": "https://backend.test/oauth/authorize",
        "token_endpoint": "https://backend.test/oauth/token",
        "jwks_uri": "https://backend.test/jwks.json",
        "public_url": "https://scenario.avibe.bot",
        "redirect_uri": "https://scenario.avibe.bot/auth/callback",
        "tunnel_token": "scenario-tunnel",
        "instance_secret": "scenario-secret",
        "instance_kind": "personal",
    }
    calls = []
    monkeypatch.setattr(
        remote_access,
        "_json_request",
        lambda url, payload, **kwargs: calls.append(payload["pairing_key"]) or dict(response),
    )
    monkeypatch.setattr(remote_access, "start", lambda next_config: {"ok": True, "running": True})
    monkeypatch.setattr(
        remote_access,
        "status",
        lambda next_config=None, **kwargs: {"ok": True, "paired": True, "running": True},
    )
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda: None)

    import config.v2_config as config_module

    original_write = config_module.write_atomic
    fail_once = [True]

    def write(path, content, **kwargs):
        if Path(path) == paths.get_config_path() and fail_once[0]:
            fail_once[0] = False
            raise OSError("scenario config publication failure")
        return original_write(path, content, **kwargs)

    monkeypatch.setattr(config_module, "write_atomic", write)
    harness = SimpleNamespace()
    runner = ScenarioRunner(harness)

    def redeem(current):
        client = app.test_client()
        response = client.post(
            "/api/remote-access/vibe-cloud/pair",
            json={"pairing_key": "scenario-key", "backend_url": "https://backend.test"},
            headers=csrf_headers(client),
        )
        assert response.status_code == 400
        current.first = response.get_json()
        assert current.first["error"] == "pairing_save_failed_after_redeem"
        assert not V2Config.load().remote_access.vibe_cloud.instance_id
        current.journal = json.loads(remote_access._pending_pairing_path().read_text())
        assert len(calls) == 1

    def retry_from_consumer(current):
        if consumer == "cli":
            exit_code = cli.cmd_remote_pair(SimpleNamespace(
                pairing_key=None,
                backend_url="https://avibe.bot",
                device_name="scenario",
                json=True,
            ))
            assert exit_code == 0
            current.second = json.loads(capsys.readouterr().out)
        else:
            client = app.test_client()
            pending = client.get("/api/remote-access/status").get_json()["pending_pairing"]
            assert pending == {"phase": "redeemed", "can_resume": True}
            response = client.post(
                "/api/remote-access/vibe-cloud/pair",
                json={"pairing_key": ""},
                headers=csrf_headers(client),
            )
            assert response.status_code == 200
            current.second = response.get_json()
        assert current.second["ok"] is True
        assert len(calls) == 1

    def verify_durable_identity(current):
        saved = V2Config.load().remote_access.vibe_cloud
        binding = remote_access_authorization_service.load_instance_binding_state(ensure=False)
        assert saved.instance_id == binding["instance_id"] == "scenario-inst"
        assert saved.instance_secret == "scenario-secret"
        assert saved.session_secret == current.journal["pairing"]["session_secret"]
        assert not remote_access.pending_pairing_record_exists()

    asyncio.run(runner.run(
        ScenarioStep("redeem_and_record_local_failure", redeem),
        ScenarioStep(f"retry_from_fresh_{consumer}_consumer", retry_from_consumer),
        ScenarioStep("verify_durable_identity_and_binding", verify_durable_identity),
    ))
    ScenarioExpect.step_history(
        runner,
        [
            "redeem_and_record_local_failure",
            f"retry_from_fresh_{consumer}_consumer",
            "verify_durable_identity_and_binding",
        ],
    )


@pytest.mark.parametrize("outcome", ["background", "closed-output", "stopped", "foreground-failure"])
def test_cli_pairing_reports_binding_while_connector_download_is_blocked(
    monkeypatch, tmp_path, capfd, outcome,
):
    """AUTH-SETUP-959: observe the binding while cloudflared has only partial bytes."""
    from core import cloudflared_runtime, managed_runtime

    V2Config.default().save()
    redeem = pairing_redeem_response()
    monkeypatch.setattr(remote_access, "_resolve_pairing_backend_addresses",
                        lambda *args: (ipaddress.ip_address("93.184.216.34"),))
    monkeypatch.setattr(remote_access, "_json_request", lambda *args, **kwargs: redeem)
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)
    # Use the real PID-file admission with a simulated UI process.
    ui_running = outcome != "foreground-failure"
    ui_pid = os.getpid()
    connector_pid = PID_LIMIT + 1
    if ui_running:
        runtime._write_runtime_pid(paths.get_runtime_ui_pid_path(), ui_pid)
        commands = {
            ui_pid: "python -c from vibe.ui_server import run_ui_server; run_ui_server()",
            connector_pid: "cloudflared tunnel run",
        }
        monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in commands)
        monkeypatch.setattr(runtime, "get_process_command", commands.get)
        monkeypatch.setattr(remote_access, "live_direct_status", lambda *args: None)

    version = "2026.10.0"
    binary = _pin_test_cloudflared(tmp_path, monkeypatch, version=version).read_bytes()
    monkeypatch.setattr(cloudflared_runtime, "_probe_cloudflared_version", lambda path: version)
    events = queue.SimpleQueue()
    release = threading.Event()

    def slow_download(url, target, **kwargs):
        target.write_bytes(binary[:16])
        events.put("download")
        hang_guard.wait(release, "the test to release the download")
        if not ui_running:
            raise OSError("simulated network loss")
        target.write_bytes(binary)

    monkeypatch.setattr(managed_runtime, "fetch_to_path", slow_download)

    def spawn_connector(command, pid_path, *args, **kwargs):
        runtime._write_runtime_pid(pid_path, connector_pid)
        return connector_pid

    spawn = Mock(side_effect=spawn_connector)
    monkeypatch.setattr(runtime, "spawn_background", spawn)

    def exit_code():
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        return stopped.value.code

    def pair():
        try:
            events.put(exit_code())
        except BaseException as exc:
            events.put(exc)

    pair_argv = ["vibe", "remote", "pair", "fixture-key", "--backend-url", "https://backend.test"]
    if outcome != "background":
        pair_argv.append("--json")
    monkeypatch.setattr(sys, "argv", pair_argv)
    command = threading.Thread(target=pair, daemon=True)
    worker = None
    try:
        with monkeypatch.context() as terminal:
            if outcome == "closed-output":
                stream = Mock(wraps=sys.stderr)
                stream.write.side_effect = BrokenPipeError("terminal closed at the binding notice")
                terminal.setattr(sys, "stderr", stream)
            command.start()
            observed = hang_guard.get(events, "pairing return or download start")
            if outcome == "closed-output":
                assert isinstance(observed, BrokenPipeError)
                assert "Binding saved" in stream.write.call_args.args[0]
            else:
                assert observed == (0 if ui_running else "download")
        bound = V2Config.load().remote_access.vibe_cloud
        assert bound.instance_id == redeem["instance_id"]
        assert remote_access_authorization_service.load_instance_binding_state(ensure=False)["instance_id"] == bound.instance_id
        output = capfd.readouterr()
        if outcome != "closed-output":
            assert "Binding saved" in (output.out if outcome == "background" else output.err)
        if ui_running:
            assert remote_access.connector_requested()
            if outcome == "background":
                assert "prepare and start the tunnel in the background" in output.out
                assert redeem["public_url"] in output.out
            elif outcome == "stopped":
                pairing = json.loads(output.out)
                assert pairing["ok"] and pairing["pairing"]["ok"]
                assert pairing["start"]["pending"] and not pairing["start"]["started"]
                assert not pairing["running"]

            def monitor():
                # Run the production UI monitor's retry step under its real request
                # and lifecycle locks. Advance the retry clock without a wall-clock sleep.
                current = V2Config.load()
                schedule = remote_access._ConnectorRestartSchedule()
                remote_access._restart_exited_connector(current, schedule, 0)
                remote_access._restart_exited_connector(current, schedule, schedule.delay_seconds)

            worker = threading.Thread(target=monitor, daemon=True)
            worker.start()
            assert hang_guard.get(events, "the UI monitor to start the download") == "download"
        else:
            assert not output.out

        monkeypatch.setattr(sys, "argv", ["vibe", "remote", "status"])
        assert exit_code() == 0
        assert f"downloading cloudflared (16 of {len(binary)} bytes)" in capfd.readouterr().out
        if outcome == "stopped":
            monkeypatch.setattr(sys, "argv", ["vibe", "remote", "stop"])
            assert exit_code() == 0
            assert not remote_access.connector_requested()
    finally:
        release.set()
        hang_guard.join_all([command, worker] if worker else [command], "download and pairing to finish")
    if outcome in {"background", "closed-output"}:
        spawn.assert_called_once()
        assert exit_code() == 0
        assert "Tunnel: running" in capfd.readouterr().out
    else:
        spawn.assert_not_called()
    if outcome == "foreground-failure":
        assert hang_guard.get(events, "foreground failure") == 1
        result = json.loads(capfd.readouterr().out)
        assert result["ok"] is False and result["pairing"]["ok"] is True
        assert result["error"] == "cloudflared_install_failed"


def test_remote_web_oauth_cold_launch_retry_is_single_owner(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-209"""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_remote_web_auth_config()
    ui_dist = tmp_path / "ui-dist"
    ui_dist.mkdir()
    (ui_dist / "index.html").write_text("<html><body>Avibe shell</body></html>", encoding="utf-8")
    monkeypatch.setattr(ui_server, "get_ui_dist_path", lambda: ui_dist)
    with ui_server._auth_ratelimit_lock:
        ui_server._auth_ratelimit.clear()

    harness = SimpleNamespace(
        primary=app.test_client(),
        retry=app.test_client(),
        base_url="https://alex.avibe.bot",
        peer={"REMOTE_ADDR": "203.0.113.10"},
        config=config,
    )
    runner = ScenarioRunner(harness)

    def cold_launch(current):
        response = current.primary.get(
            "/old-route",
            base_url=current.base_url,
            environ_base=current.peer,
            follow_redirects=False,
        )
        assert response.status_code == 200
        assert response.text.endswith("<html><body>Avibe shell</body></html>")
        assert 'name="avibe-home-mark"' in response.text
        assert response.headers.get("Location") is None
        assert ui_server.REMOTE_OAUTH_COOKIE_NAME not in response.headers.get("Set-Cookie", "")

    def start_background_providers(current):
        session = current.primary.get(
            "/api/session",
            base_url=current.base_url,
            environ_base=current.peer,
        )
        assert session.get_json() == {"remote": True, "authenticated": False}

        def request(path):
            return app.test_client().get(
                path,
                base_url=current.base_url,
                environ_base=current.peer,
                follow_redirects=False,
            )

        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = list(pool.map(request, ("/status", "/api/events", "/api/config")))
        for response in responses:
            assert response.status_code == 401
            assert response.get_json()["error"] == "remote_access_login_required"
            assert response.headers.get("Location") is None
            assert ui_server.REMOTE_OAUTH_COOKIE_NAME not in response.headers.get("Set-Cookie", "")

    def begin_explicit_login(current):
        response = current.primary.get(
            "/auth/login?next=/old-route",
            base_url=current.base_url,
            environ_base=current.peer,
            follow_redirects=False,
        )
        authorize = httpx.URL(response.headers["Location"])
        current.first_state = authorize.params["state"]
        state_payload = ui_server._read_oauth_state(
            current.config.remote_access.vibe_cloud.session_secret,
            current.first_state,
        )
        assert response.status_code == 302
        assert authorize.host == "backend.test"
        assert state_payload is not None
        assert state_payload["next"] == "/old-route"
        assert state_payload["retry"] is False

    def lose_browser_context_and_retry(current):
        response = current.retry.get(
            f"/auth/callback?code=lost-context&state={current.first_state}",
            base_url=current.base_url,
            environ_base=current.peer,
            follow_redirects=False,
        )
        retry_target = response.headers["Location"]
        assert response.status_code == 302
        assert retry_target == f"/old-route?{ui_server.REMOTE_OAUTH_RETRY_PARAM}=1"

        retry_shell = current.retry.get(
            retry_target,
            base_url=current.base_url,
            environ_base=current.peer,
            headers={"Accept": "text/html"},
            follow_redirects=False,
        )
        assert retry_shell.status_code == 200
        assert retry_shell.text.endswith("<html><body>Avibe shell</body></html>")
        assert 'name="avibe-home-mark"' in retry_shell.text

        login = current.retry.get(
            f"/auth/login?{httpx.QueryParams({'next': retry_target})}",
            base_url=current.base_url,
            environ_base=current.peer,
            follow_redirects=False,
        )
        authorize = httpx.URL(login.headers["Location"])
        current.retry_state = authorize.params["state"]
        current.retry_nonce = authorize.params["nonce"]
        state_payload = ui_server._read_oauth_state(
            current.config.remote_access.vibe_cloud.session_secret,
            current.retry_state,
        )
        assert login.status_code == 302
        assert authorize.host == "backend.test"
        assert state_payload is not None
        assert state_payload["next"] == "/old-route"
        assert state_payload["retry"] is True

    def complete_retry(current):
        def exchange(_config, code, _verifier, redirect_uri=None):
            return {
                "claims": {
                    "email": "alex@example.com",
                    "sub": "user-1",
                    "nonce": current.retry_nonce,
                    "code": code,
                },
                "session_claims": {
                    "vibe_instance_id": current.config.remote_access.vibe_cloud.instance_id,
                    "vibe_instance_role": "owner",
                    "vibe_instance_access_source": "owner",
                },
            }

        monkeypatch.setattr(
            remote_access,
            "exchange_oauth_code",
            exchange,
        )
        callback = current.retry.get(
            f"/auth/callback?code=accepted&state={current.retry_state}",
            base_url=current.base_url,
            environ_base=current.peer,
            follow_redirects=False,
        )
        assert callback.status_code == 302
        assert callback.headers["Location"] == "/old-route"

        session = current.retry.get(
            "/api/session",
            base_url=current.base_url,
            environ_base=current.peer,
        )
        assert session.get_json()["authenticated"] is True
        shell = current.retry.get(
            callback.headers["Location"],
            base_url=current.base_url,
            environ_base=current.peer,
            follow_redirects=False,
        )
        assert shell.status_code == 200
        assert shell.text.endswith("<html><body>Avibe shell</body></html>")
        assert 'name="avibe-home-mark"' in shell.text

    asyncio.run(
        runner.run(
            ScenarioStep("cold_launch_unknown_route", cold_launch),
            ScenarioStep("start_background_providers", start_background_providers),
            ScenarioStep("begin_explicit_login", begin_explicit_login),
            ScenarioStep("retry_after_browser_context_loss", lose_browser_context_and_retry),
            ScenarioStep("complete_retry", complete_retry),
        )
    )
    ScenarioExpect.step_history(
        runner,
        [
            "cold_launch_unknown_route",
            "start_background_providers",
            "begin_explicit_login",
            "retry_after_browser_context_loss",
            "complete_retry",
        ],
    )


@pytest.mark.parametrize(
    "selector_case",
    ["padded_path", "desktop_default", "desktop_padded_default"],
)
def test_web_claude_oauth_launches_the_persisted_cli_path(monkeypatch, tmp_path, selector_case):
    """Scenario: AUTH-SETUP-911"""
    import core.agent_auth_service as auth_module
    from vibe import api as vibe_api

    claude_home = tmp_path / "claude-home"
    claude_home.mkdir()
    if selector_case == "padded_path":
        # A path pasted into Settings keeps its surrounding whitespace on disk.
        configured_cli = tmp_path / "bin" / "claude-new"
        persisted_selector = f"  {configured_cli}  "
    else:
        # A GUI-launched desktop Runtime has no shell PATH; normal Agent turns
        # resolve the default selector to the user's installed executable.
        configured_cli = tmp_path / ".local" / "bin" / "claude"
        configured_cli.parent.mkdir(parents=True)
        configured_cli.write_text("#!/bin/sh\n", encoding="utf-8")
        configured_cli.chmod(0o755)
        persisted_selector = "  claude  " if selector_case == "desktop_padded_default" else "claude"
        monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
        monkeypatch.setenv("PATH", "")
        monkeypatch.setattr("vibe.cli_paths.Path.home", lambda: tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setattr("modules.claude_sdk_compat.CLAUDE_SDK_AVAILABLE", True)

    harness = SimpleNamespace(launches=[], control_requests=[], disconnects=0)

    class FakeClaudeSDKClient:
        def __init__(self, *, options):
            harness.launches.append(options)
            self._query = SimpleNamespace(_send_control_request=self._send_control_request)

        async def connect(self):
            return None

        async def _send_control_request(self, request, *, timeout):
            harness.control_requests.append(request["subtype"])
            if request["subtype"] == "claude_authenticate":
                return {"manualUrl": "https://claude.invalid/authorize"}
            # The login stays pending until the user cancels it.
            await asyncio.Event().wait()

        async def disconnect(self):
            harness.disconnects += 1

    # The Web surface builds its own service over the stub controller, which
    # re-reads persisted config and has no IM session handler.
    service = AgentAuthService(vibe_api._WebControllerStub())
    monkeypatch.setattr(vibe_api, "_get_oauth_service", lambda: service)
    monkeypatch.setattr("modules.claude_sdk_compat.ClaudeSDKClient", FakeClaudeSDKClient)
    runner = ScenarioRunner(harness)

    def save_cli_selector(current):
        config = V2Config(
            mode="self_host",
            version="v2",
            slack=SlackConfig(bot_token=""),
            runtime=RuntimeConfig(default_cwd=str(tmp_path)),
            agents=AgentsConfig(),
        )
        config.agents.claude.cli_path = persisted_selector
        save_direct_auth_config(config)

    async def start_web_oauth(current):
        current.start = await vibe_api.start_oauth_web_async("claude", force_reset=False)

    async def cancel_web_oauth(current):
        current.cancel = await vibe_api.cancel_oauth_web_async(current.start["flow_id"])

    asyncio.run(
        runner.run(
            ScenarioStep("save_cli_selector", save_cli_selector),
            ScenarioStep("start_web_oauth", start_web_oauth),
            ScenarioStep("cancel_web_oauth", cancel_web_oauth),
        )
    )

    assert harness.start["ok"] is True
    assert harness.start["state"] == "awaiting_code"
    assert harness.start["url"] == "https://claude.invalid/authorize"
    assert [options.cli_path for options in harness.launches] == [str(configured_cli)]
    assert harness.control_requests[0] == "claude_authenticate"
    assert harness.cancel["ok"] is True
    assert harness.disconnects == 1
    ScenarioExpect.step_history(
        runner,
        ["save_cli_selector", "start_web_oauth", "cancel_web_oauth"],
    )


def _save_remote_session_authorization_config(instance_kind: str) -> V2Config:
    config = _save_remote_web_auth_config()
    cloud = config.remote_access.vibe_cloud
    cloud.backend_url = "https://backend.test"
    cloud.instance_secret = "device-secret"
    cloud.instance_kind = instance_kind
    config.save()
    remote_access._clear_authorization_revision_cache()
    remote_access._replace_authorization_revision(config, 1)
    return config


def test_personal_remote_session_slides_without_interactive_reauthorization(
    monkeypatch,
    tmp_path,
):
    """Scenario: AUTH-SETUP-402."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_remote_session_authorization_config("personal")
    base = int(time.time())
    harness = SimpleNamespace(config=config, cookie=None, payload=None)
    runner = ScenarioRunner(harness)

    def sign_in_once(current):
        monkeypatch.setattr(remote_access.time, "time", lambda: base)
        current.cookie = remote_access.make_session_cookie(
            current.config,
            "owner@example.com",
            "owner-1",
            session_claims={
                "vibe_instance_id": "inst_123",
                "vibe_instance_role": "owner",
                "vibe_instance_access_source": "owner",
                "vibe_instance_authorization_revision": 1,
            },
        )

    def renew_after_a_day(current):
        monkeypatch.setattr(
            remote_access.time,
            "time",
            lambda: base + remote_access.SESSION_RENEW_AFTER_SECONDS + 1,
        )
        identity = remote_access.parse_session_identity(current.config, current.cookie)
        assert identity is not None
        resolution = remote_access.resolve_current_authorization(current.config, identity)
        assert resolution.current is True
        current.cookie = remote_access.renew_session_cookie(current.config, resolution.payload)

    def continue_after_original_expiry(current):
        monkeypatch.setattr(
            remote_access.time,
            "time",
            lambda: base + remote_access.PERSONAL_SESSION_TTL_SECONDS + 60,
        )
        identity = remote_access.parse_session_identity(current.config, current.cookie)
        assert identity is not None
        resolution = remote_access.resolve_current_authorization(current.config, identity)
        assert resolution.current is True
        assert resolution.policy == "personal"
        assert resolution.payload["claims_issued_at"] == base

    asyncio.run(
        runner.run(
            ScenarioStep("sign_in_once", sign_in_once),
            ScenarioStep("renew_after_a_day", renew_after_a_day),
            ScenarioStep("continue_after_original_expiry", continue_after_original_expiry),
        )
    )
    ScenarioExpect.step_history(
        runner,
        ["sign_in_once", "renew_after_a_day", "continue_after_original_expiry"],
    )


@pytest.mark.parametrize("kind", ["organization", "personal"])
def test_remote_session_recovers_and_revokes_without_oauth(
    monkeypatch,
    tmp_path,
    kind,
):
    """Scenario: AUTH-SETUP-403."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(remote_access, "_AUTHORIZATION_REFRESH_FAILURES", {})
    monkeypatch.setattr(remote_access, "_AUTHORIZATION_REFRESH_RESULTS", {})
    monkeypatch.setattr(remote_access, "_schedule_authorization_refresh", lambda *a, **kw: None)
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    config = _save_remote_session_authorization_config(kind)
    mode = {"value": "unavailable", "revision": 2}

    def claims(revision):
        grant = {
            "vibe_instance_id": "inst_123",
            "vibe_instance_role": "editor",
            "vibe_instance_access_source": "organization_group",
            "vibe_instance_authorization_revision": revision,
        }
        if kind == "personal":
            grant["vibe_instance_access_source"] = "email"
            grant["vibe_instance_role"] = "member" if revision == 1 else "viewer"
        else:
            grant.update({
                "vibe_organization_id": "org-1",
                "vibe_organization_member_id": "member-1",
                "vibe_organization_role": "member",
                "vibe_group_ids": ["group-1"],
                "vibe_membership_version": f"v{revision}",
            })
        return grant

    def device_request(_config, method, suffix, payload=None, *, timeout=8.0):
        assert (method, suffix, timeout) == ("POST", "authorization-context", 8.0)
        if mode["value"] == "unavailable":
            raise remote_access.BackendRequestError(503, {"error": "unavailable"})
        if mode["value"] == "revoked":
            raise remote_access.BackendRequestError(403, {"error": "access_denied"})
        return {
            "sub": payload["sub"],
            "email": payload["email"],
            "instance_kind": kind,
            **claims(mode["revision"]),
        }

    monkeypatch.setattr(remote_access, "_device_json_request", device_request)
    cookie = remote_access.make_session_cookie(
        config,
        "member@example.com",
        "member-1",
        session_claims=claims(1),
    )
    client = app.test_client()
    client.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie, domain="alex.avibe.bot")
    harness = SimpleNamespace(config=config, client=client)
    runner = ScenarioRunner(harness)

    def enter_control_plane_grace(current):
        nonlocal now
        now += 3600  # The last matching check, not sign-in, starts grace.
        assert remote_access_authorization_service.mark_matching_revision_checked(
            instance_id="inst_123",
            authorization_revision=1,
            checked_at=now,
        ) == 1
        now += 6 * 3600
        remote_access._replace_authorization_revision(current.config, 2)
        session = current.client.get(
            "/api/session",
            base_url="https://alex.avibe.bot",
        ).get_json()
        assert session["authenticated"] is True
        assert session["authorization_state"] == "current"
        assert session["authorization_policy"] == session["instance_kind"] == kind
        assert session["instance_role"] == "member"

    def expire_during_backoff(current):
        nonlocal now
        now += 1
        protected = current.client.get("/api/config", base_url="https://alex.avibe.bot")
        assert protected.status_code == 503
        assert protected.get_json()["error"] == "remote_access_authorization_unavailable"
        session = current.client.get("/api/session", base_url="https://alex.avibe.bot").get_json()
        assert session["authenticated"] is True
        assert session["authorization_state"] == "unavailable"
        assert session["instance_kind"] == kind

    def recover_silently(current):
        remote_access._AUTHORIZATION_REFRESH_FAILURES.clear()
        mode["value"] = "current"
        session = current.client.get(
            "/api/session",
            base_url="https://alex.avibe.bot",
        ).get_json()
        assert session["authenticated"] is True
        assert session["authorization_state"] == "current"
        assert session["authorization_policy"] == session["instance_kind"] == kind
        # The guest was downgraded; the Organization's legacy "editor" still means member.
        assert session["instance_role"] == ("viewer" if kind == "personal" else "member")

    def enforce_confirmed_revocation(current):
        mode.update(value="revoked", revision=3)
        remote_access._replace_authorization_revision(current.config, 3)
        protected = current.client.get(
            "/api/config",
            base_url="https://alex.avibe.bot",
        )
        session = current.client.get(
            "/api/session",
            base_url="https://alex.avibe.bot",
        ).get_json()
        assert protected.status_code == 403
        assert protected.get_json()["error"] == "remote_access_revoked"
        assert session["authenticated"] is True
        assert session["authorization_state"] == "revoked"

    asyncio.run(
        runner.run(
            ScenarioStep("enter_control_plane_grace", enter_control_plane_grace),
            ScenarioStep("expire_during_backoff", expire_during_backoff),
            ScenarioStep("recover_silently", recover_silently),
            ScenarioStep("enforce_confirmed_revocation", enforce_confirmed_revocation),
        )
    )
    ScenarioExpect.step_history(
        runner,
        ["enter_control_plane_grace", "expire_during_backoff", "recover_silently", "enforce_confirmed_revocation"],
    )


_REMOTE_SESSION_OWNER_CLAIMS = {
    "vibe_instance_id": "inst_123",
    "vibe_instance_role": "owner",
    "vibe_instance_access_source": "owner",
    "vibe_instance_authorization_revision": 1,
}


def _remote_session_set_cookie(response) -> tuple[str, int] | None:
    from http.cookies import SimpleCookie

    for header in response.headers.getlist("Set-Cookie"):
        if header.startswith(f"{remote_access.SESSION_COOKIE_NAME}="):
            jar = SimpleCookie()
            jar.load(header)
            morsel = jar[remote_access.SESSION_COOKIE_NAME]
            return morsel.value, int(morsel["max-age"])
    return None


def test_personal_remote_session_idles_out_renews_daily_and_ends_at_the_cap(
    monkeypatch,
    tmp_path,
):
    """Scenario: AUTH-SETUP-144."""

    _remote_session_lifetime_scenario(monkeypatch, tmp_path, "personal", 30 * 24 * 60 * 60)


def test_organization_remote_session_idles_out_renews_daily_and_ends_at_the_cap(
    monkeypatch,
    tmp_path,
):
    """Scenario: AUTH-SETUP-145."""

    _remote_session_lifetime_scenario(monkeypatch, tmp_path, "organization", 7 * 24 * 60 * 60)


@pytest.fixture
def device_owner_permissions(monkeypatch):
    """The Devices list now contacts the paired issuer, as well as the sign-in endpoints."""
    from vibe import permissions
    monkeypatch.setattr(permissions, '_get_current_permissions', lambda cfg: SimpleNamespace(
        source='live', projection={'instance': {'id': cfg.remote_access.vibe_cloud.instance_id},
                                   'access': {'owner': {'user_id': 'owner-1'}}}))
    grants = dict(_REMOTE_SESSION_OWNER_CLAIMS)

    def device_request(cfg, method, suffix, payload, **_):
        assert (method, suffix, payload['sub']) == ('POST', 'authorization-context', grants.get('sub', 'owner-1'))
        return {**grants, **payload, 'instance_kind': 'personal'}

    monkeypatch.setattr(remote_access, '_device_json_request', device_request)
    return grants


@pytest.mark.parametrize('caller_source', ['owner', 'email'])
def test_device_account_signout_from_verified_exchange(monkeypatch, tmp_path, caller_source, device_owner_permissions):
    """Scenario: AUTH-SETUP-915. The exchange, nonce, enrollment, routes and worker are real."""
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from tests.test_device_account_signout import fake_issuer
    from vibe import account_signout_worker
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    cfg = _save_remote_session_authorization_config('personal')
    cloud = cfg.remote_access.vibe_cloud
    cloud.issuer, cloud.token_endpoint, cloud.jwks_uri = 'https://issuer.invalid', 'https://issuer.invalid/token', 'https://issuer.invalid/keys'
    cfg.save()
    with ui_server._auth_ratelimit_lock:
        ui_server._auth_ratelimit.clear()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(remote_access, 'PyJWKClient', lambda _: SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())))
    a, b = app.test_client(), app.test_client()
    origin = cloud.public_url
    ref_a, ref_b = 'asr1_' + 'a' * 43, 'asr1_' + 'b' * 43
    def callback(client, ref, *, wrong_nonce=False, source='owner'):
        authorize = httpx.URL(client.get('/auth/login?next=/inbox', base_url=origin).headers['Location'])
        claims = {**_REMOTE_SESSION_OWNER_CLAIMS, 'iss': cloud.issuer, 'aud': cloud.client_id,
                  'sub':'owner-1', 'email':'owner@example.com', 'email_verified':True,
                  'nonce':'not-the-handshake' if wrong_nonce else authorize.params['nonce'],
                  'exp': int(time.time()) + 300, 'avibe_account_session_ref':ref, 'vibe_instance_access_source':source}
        token = jwt.encode(claims, key, algorithm='RS256')
        monkeypatch.setattr(remote_access.requests, 'post', lambda *args, **kwargs: SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: {'id_token': token}))
        return client.get('/auth/callback', base_url=origin, params={'code':'fixture','state':authorize.params['state']})
    bad = callback(app.test_client(), ref_a, wrong_nonce=True)
    assert bad.status_code == 400 and _remote_session_set_cookie(bad) is None
    for client, ref in ((a, ref_a), (b, ref_b)):
        response = callback(client, ref, source=caller_source if client is b else 'owner')
        assert response.status_code == 302 and ref not in _remote_session_set_cookie(response)[0]
    device_owner_permissions['vibe_instance_access_source'] = caller_source
    def view():
        return b.get('/api/devices', base_url=origin).get_json()
    target = next(row['id'] for row in view()['mine'] if row['kind'] != 'host' and not row['current'])
    calls = fake_issuer(monkeypatch, 204)
    result = b.post('/api/devices/' + target + '/sign-out', base_url=origin, headers=csrf_headers(b, origin), json={}).get_json()
    receipt, = result['sign_out_results']
    assert result['revoked_sessions'] == 1 and not calls
    assert a.get('/api/session', base_url=origin).get_json()['authenticated'] is False
    if caller_source != 'owner':
        # The same subject, role and eligible target as the positive case; only the actor's source differs.
        assert receipt['account_results'] == [{'status':'not_applicable', 'reason':'not_eligible', 'count':1}]
        assert not account_signout_worker.run_once(V2Config.load) and not calls
        assert callback(a, ref_a).status_code == 302  # No account fence either.
        return

    assert receipt['account_results'][0]['status'] == 'pending'
    from vibe import direct_lifecycle
    monkeypatch.setattr(remote_access, 'reconcile', lambda: {'ok': True})
    monkeypatch.setattr(ui_server, '_ensure_remote_access_monitoring', lambda *_: None)
    monkeypatch.setattr(direct_lifecycle, 'notify_config_changed', lambda *_: None)
    host = app.test_client()
    def settings(enabled):
        response = host.post('/api/config', base_url='http://localhost', headers=csrf_headers(host),
                             json={'remote_access': {'vibe_cloud': {'enabled': enabled}}})
        assert response.status_code == 200, response.text
        current = V2Config.load().remote_access.vibe_cloud
        assert current.enabled is enabled and current.instance_secret == cloud.instance_secret
        return current
    assert settings(False).session_secret != cloud.session_secret
    assert not account_signout_worker.run_once(V2Config.load) and not calls
    settings(True)
    assert callback(b, ref_b).status_code == 302  # The old B cookie was rotated by Settings.
    pending, = view()['recent_sign_outs']
    assert pending == receipt
    fenced = callback(app.test_client(), ref_a)
    assert fenced.status_code == 403 and _remote_session_set_cookie(fenced) is None
    assert ref_a not in fenced.text and 'account_session_signed_out' in fenced.text
    assert account_signout_worker.run_once(V2Config.load)
    assert [call[2] for call in calls] == [{'account_session_ref':ref_a}]
    history, = view()['recent_sign_outs']
    assert history['operation_id'] == receipt['operation_id'] and history['account_results'][0]['status'] == 'accepted'
    assert b.get('/api/session', base_url=origin).get_json()['authenticated'] is True



@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('role', ['viewer', 'editor', 'member', 'owner'])
def test_signed_account_reports_iphone_and_enrolls_then_withdraws_channel(monkeypatch, fresh_paired_home, device_owner_permissions, role, _auth_channel_listener):
    """Scenario: AUTH-SETUP-935. The cookie, installation report and channel registry are real."""
    import base64
    import hashlib
    import secrets
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from tests.device_channel_fixture import enable_channel
    from vibe import ui_device_channel_routes as routes

    import subprocess
    with pytest.raises(AssertionError, match='Real native processes and process inventory are forbidden'):
        subprocess.run([])  # No executable even if the guard regresses.
    assert Path(os.environ['AVIBE_HOME']) == fresh_paired_home
    enable_channel(monkeypatch)
    cfg = _save_remote_session_authorization_config('personal')
    cloud = cfg.remote_access.vibe_cloud
    cloud.issuer = 'https://issuer.invalid'
    cloud.token_endpoint = cloud.issuer + '/token'
    cloud.jwks_uri = cloud.issuer + '/keys'
    cfg.save()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(remote_access, 'PyJWKClient', lambda _: SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())))
    page, native = app.test_client(), _auth_channel_listener
    origin = cloud.public_url
    authorize = httpx.URL(page.get('/auth/login?next=/inbox', base_url=origin).headers['Location'])
    subject = 'owner-1' if role == 'owner' else 'phone-account'
    device_owner_permissions.update(sub=subject, vibe_instance_role=role,
                                    vibe_instance_access_source='owner' if role == 'owner' else 'email')
    claims = {**device_owner_permissions, 'iss': cloud.issuer, 'aud': cloud.client_id,
              'email': 'phone@example.invalid', 'email_verified': True,
              'nonce': authorize.params['nonce'], 'exp': int(time.time()) + 300}
    signed = jwt.encode(claims, key, algorithm='RS256')
    monkeypatch.setattr(remote_access.requests, 'post', lambda *a, **kw: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {'id_token': signed}))
    callback = page.get('/auth/callback', base_url=origin,
                        params={'state': authorize.params['state'], 'code': 'fixture'})
    assert callback.status_code == 302 and _remote_session_set_cookie(callback)
    assert page.get('/api/session', base_url=origin).get_json()['authenticated'] is True

    def signed_post(path, data):
        return page.post(path, base_url=origin, headers=csrf_headers(page, origin), json=data)

    report = signed_post('/api/devices/self', {'kind': 'iphone_app', 'display_name': 'Scenario iPhone',
                         'installation_id': 'scenario-phone', 'aliases': [], 'app_version': '1.0 (42)',
                         'system_version': 'iOS 26.1'})
    assert report.status_code == 200, report.text
    current, = [row for row in page.get('/api/devices', base_url=origin).get_json()['mine']
                if row['kind'] == 'iphone_app' and row['current']]
    credential = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(credential.encode()).digest()).decode().rstrip('=')
    issued = signed_post(routes.SIGNED_LINK_PATH, {'challenge': challenge})
    assert issued.status_code == 200, issued.text
    redeemed = native.post(routes.REDEEM_PATH,
                           json={'code': issued.get_json()['code'], 'credential': credential})
    assert redeemed.status_code == 200, redeemed.text
    assert redeemed.json()['device_channel'] == 1 and redeemed.json()['device_id'] == current['id']
    auth = {'Authorization': 'Bearer ' + credential}
    manifest = {'contract': 1, 'app_version': '1', 'os_version': '1', 'timezone': 'UTC',
                'capabilities': {'alarm': 'authorized'}}
    from core.handlers import devices
    monkeypatch.setattr(devices, '_existing_store', lambda: pytest.fail('manifest opened private Health storage'))
    live = native.put(routes.MANIFEST_PATH, headers=auth, json=manifest)
    assert live.status_code == 200, live.text
    recovered = live.json()
    assert recovered['device_channel'] == 1
    assert (recovered['device_id'], recovered['link_epoch']) == (current['id'], redeemed.json()['link_epoch'])
    assert 'grant_id' not in recovered and 'history' not in recovered
    closed = native.delete(routes.LINK_PATH, headers=auth)
    assert closed.status_code == 204 and not closed.content and closed.headers['cache-control'] == 'no-store'
    ended = native.put(routes.MANIFEST_PATH, headers=auth, json=manifest)
    assert ended.status_code == 403 and ended.json() == {'ok': False, 'code': 'link_revoked', 'device_channel': 1}


def test_the_same_browser_signing_in_again_keeps_one_device_row(monkeypatch, tmp_path, device_owner_permissions):
    """Scenario: AUTH-SETUP-917. The handshake, id_token verification, registry and routes are real."""
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from tests.test_device_relogin import set_authorization
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    cfg = _save_remote_session_authorization_config('personal')
    cloud = cfg.remote_access.vibe_cloud
    cloud.issuer, cloud.token_endpoint, cloud.jwks_uri = 'https://issuer.invalid', 'https://issuer.invalid/token', 'https://issuer.invalid/keys'
    cfg.save()
    with ui_server._auth_ratelimit_lock:
        ui_server._auth_ratelimit.clear()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(remote_access, 'PyJWKClient', lambda _: SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())))
    published = []
    monkeypatch.setattr(remote_access, 'publish_browser_session_revoked', published.append)
    origin = cloud.public_url

    def begin(client):
        return httpx.URL(client.get('/auth/login?next=/inbox', base_url=origin).headers['Location'])

    def complete(client, authorize):
        claims = {**_REMOTE_SESSION_OWNER_CLAIMS, 'iss': cloud.issuer, 'aud': cloud.client_id, 'sub': 'owner-1',
                  'email': 'owner@example.com', 'email_verified': True, 'nonce': authorize.params['nonce'],
                  'exp': int(time.time()) + 300}
        token = jwt.encode(claims, key, algorithm='RS256')
        monkeypatch.setattr(remote_access.requests, 'post', lambda *args, **kwargs: SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: {'id_token': token}))
        response = client.get('/auth/callback', base_url=origin, params={'code': 'fixture', 'state': authorize.params['state']})
        assert response.status_code == 302
        return _remote_session_set_cookie(response)[0]

    def rows(client):
        return sorted(row['id'] for row in client.get('/api/devices', base_url=origin).get_json()['mine'] if row['kind'] != 'host')

    def signed_in(cookie):
        probe = app.test_client()
        probe.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie, domain=httpx.URL(origin).host)
        return probe.get('/api/session', base_url=origin).get_json()['authenticated']

    browser, laptop = app.test_client(), app.test_client()
    old = complete(browser, begin(browser))
    complete(laptop, begin(laptop))
    before = rows(laptop)
    assert len(before) == 2
    # The browser's authorization stops being current, so /auth/login starts OAuth with its cookie on.
    set_authorization(cfg, old, lapsed=True)
    authorize = begin(browser)
    set_authorization(cfg, old, lapsed=False)
    new = complete(browser, authorize)
    assert new != old and rows(laptop) == before and rows(browser) == before
    assert signed_in(new) is True and signed_in(old) is False
    assert published == [remote_access.parse_session_identity(cfg, old, allow_revoked=True)['browser_session_id']]



def test_an_owner_sign_out_without_a_reference_is_finished_at_the_next_owner_sign_in(monkeypatch, tmp_path, device_owner_permissions):
    """Scenario: AUTH-SETUP-918. The handshake, id_token verification, registry, routes and worker are real;
    only avibe.bot's token, keys, permissions and revoke endpoints are fixtures."""
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from tests.test_device_account_signout import fake_issuer
    from vibe import account_signout_worker
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    cfg = _save_remote_session_authorization_config('personal')
    cloud = cfg.remote_access.vibe_cloud
    cloud.issuer, cloud.token_endpoint, cloud.jwks_uri = 'https://issuer.invalid', 'https://issuer.invalid/token', 'https://issuer.invalid/keys'
    cfg.save()
    with ui_server._auth_ratelimit_lock:
        ui_server._auth_ratelimit.clear()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(remote_access, 'PyJWKClient', lambda _: SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())))
    monkeypatch.setattr(remote_access, 'publish_browser_session_revoked', lambda _sid: None)
    origin = cloud.public_url
    old_ref, kept_ref, new_ref = 'asr1_' + 'o' * 43, 'asr1_' + 'k' * 43, 'asr1_' + 'n' * 43

    def callback(client, ref):
        authorize = httpx.URL(client.get('/auth/login?next=/inbox', base_url=origin).headers['Location'])
        claims = {**_REMOTE_SESSION_OWNER_CLAIMS, 'iss': cloud.issuer, 'aud': cloud.client_id, 'sub': 'owner-1',
                  'email': 'owner@example.com', 'email_verified': True, 'nonce': authorize.params['nonce'],
                  'exp': int(time.time()) + 300, **({'avibe_account_session_ref': ref} if ref else {})}
        token = jwt.encode(claims, key, algorithm='RS256')
        monkeypatch.setattr(remote_access.requests, 'post', lambda *args, **kwargs: SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: {'id_token': token}))
        return client.get('/auth/callback', base_url=origin, params={'code': 'fixture', 'state': authorize.params['state']})

    old_browser, laptop = app.test_client(), app.test_client()
    # Signed in before this instance recorded account references (as from 3.2.7): no reference.
    assert callback(old_browser, None).status_code == 302
    assert callback(laptop, kept_ref).status_code == 302
    target = next(row['id'] for row in laptop.get('/api/devices', base_url=origin).get_json()['mine']
                  if row['kind'] != 'host' and not row['current'])
    result = laptop.post('/api/devices/' + target + '/sign-out', base_url=origin,
                         headers=csrf_headers(laptop, origin), json={}).get_json()
    assert result['sign_out_results'][0]['account_results'][0]['reason'] == 'no_reference'
    # The signed-out browser comes back; avibe.bot signs its account session in silently.
    ended = callback(old_browser, old_ref)
    # Refused, and the old cookie is cleared: no session is issued.
    assert ended.status_code == 403 and _remote_session_set_cookie(ended) == ('', 0)
    calls = fake_issuer(monkeypatch, 204)
    assert account_signout_worker.run_once(V2Config.load)
    assert [call[2] for call in calls] == [{'account_session_ref': old_ref}]
    # That account session is refused here from now on; a new one (signed in again) is not ended.
    assert callback(old_browser, old_ref).status_code == 403
    assert callback(old_browser, new_ref).status_code == 302
    assert not account_signout_worker.run_once(V2Config.load) and len(calls) == 1
    assert laptop.get('/api/session', base_url=origin).get_json()['authenticated'] is True


def _remote_session_lifetime_scenario(monkeypatch, tmp_path, instance_kind, idle_seconds):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_remote_session_authorization_config(instance_kind)
    with ui_server._auth_ratelimit_lock:
        ui_server._auth_ratelimit.clear()
    base = int(time.time())
    clock = {"now": base}
    monkeypatch.setattr(remote_access.time, "time", lambda: clock["now"])

    def authorization_context(_config, method, suffix, payload=None, *, timeout=8.0):
        # The 12-hour organization claims refresh; the reader stays authorized.
        assert (method, suffix) == ("POST", "authorization-context")
        return {
            "sub": payload["sub"],
            "email": payload["email"],
            "instance_kind": instance_kind,
            **_REMOTE_SESSION_OWNER_CLAIMS,
        }

    monkeypatch.setattr(remote_access, "_device_json_request", authorization_context)
    day = 24 * 60 * 60
    cap = base + 90 * day
    harness = SimpleNamespace(
        config=config,
        client=app.test_client(),
        idle_copy=app.test_client(),
        base_url="https://alex.avibe.bot",
        expires_at=None,
    )
    runner = ScenarioRunner(harness)

    def session(client):
        return client.get("/api/session", base_url=harness.base_url).get_json()

    def sign_in_through_oauth(current):
        login = current.client.get("/auth/login?next=/inbox", base_url=current.base_url)
        authorize = httpx.URL(login.headers["Location"])

        def exchange(_config, _code, _verifier, redirect_uri=None):
            return {
                "claims": {
                    "email": "owner@example.com",
                    "sub": "owner-1",
                    "nonce": authorize.params["nonce"],
                },
                "session_claims": dict(_REMOTE_SESSION_OWNER_CLAIMS),
            }

        monkeypatch.setattr(remote_access, "exchange_oauth_code", exchange)
        callback = current.client.get(
            f"/auth/callback?code=accepted&state={authorize.params['state']}",
            base_url=current.base_url,
        )
        assert callback.status_code == 302
        cookie, max_age = _remote_session_set_cookie(callback)
        assert max_age == idle_seconds
        current.expires_at = base + idle_seconds
        assert session(current.client)["session_expires_at"] == current.expires_at
        current.idle_copy.set_cookie(
            remote_access.SESSION_COOKIE_NAME,
            cookie,
            domain="alex.avibe.bot",
        )

    def use_daily_while_an_idle_copy_lapses(current):
        events = [(base + k * (day + 1), "use") for k in range(1, 90)]
        events += [
            (base + idle_seconds - 1, "idle_copy_still_valid"),
            (base + idle_seconds, "idle_copy_lapsed"),
        ]
        for at, event in sorted(events):
            clock["now"] = at
            if event == "idle_copy_still_valid":
                assert session(current.idle_copy)["authenticated"] is True
                continue
            if event == "idle_copy_lapsed":
                assert session(current.idle_copy) == {"remote": True, "authenticated": False}
                continue
            response = current.client.get("/api/config", base_url=current.base_url)
            assert response.status_code == 200
            renewed = _remote_session_set_cookie(response)
            expected = min(at + idle_seconds, cap)
            if expected == current.expires_at:
                assert renewed is None
            else:
                assert renewed is not None
                assert renewed[1] == expected - at
                current.expires_at = expected
            assert session(current.client)["session_expires_at"] == current.expires_at
        assert current.expires_at == cap

    def reauthorize_at_the_cap(current):
        clock["now"] = cap
        response = current.client.get("/api/config", base_url=current.base_url)
        assert response.status_code == 401
        assert response.get_json()["error"] == "remote_access_login_required"
        assert session(current.client) == {"remote": True, "authenticated": False}

    asyncio.run(
        runner.run(
            ScenarioStep("sign_in_through_oauth", sign_in_through_oauth),
            ScenarioStep("use_daily_while_an_idle_copy_lapses", use_daily_while_an_idle_copy_lapses),
            ScenarioStep("reauthorize_at_the_cap", reauthorize_at_the_cap),
        )
    )
    ScenarioExpect.step_history(
        runner,
        ["sign_in_through_oauth", "use_daily_while_an_idle_copy_lapses", "reauthorize_at_the_cap"],
    )



def test_remote_page_load_renews_the_session_on_its_own_response(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-147."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_remote_session_authorization_config("personal")
    remote_access_authorization_service.reconcile_instance_binding(instance_id="inst_123", instance_kind="personal")
    proof_name = "__Host-avibe_device_proof"
    ui_dist = tmp_path / "dist"
    ui_dist.mkdir()
    (ui_dist / "index.html").write_text("<!doctype html><title>Avibe</title>", encoding="utf-8")
    monkeypatch.setattr(ui_server, "get_ui_dist_path", lambda: ui_dist)
    with ui_server._auth_ratelimit_lock:
        ui_server._auth_ratelimit.clear()
    base = int(time.time())
    clock = {"now": base}
    monkeypatch.setattr(remote_access.time, "time", lambda: clock["now"])
    day = 24 * 60 * 60
    idle = 30 * day
    cap = base + 90 * day
    base_url = "https://alex.avibe.bot"
    client = app.test_client()
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_access.make_session_cookie(
            config,
            "owner@example.com",
            "owner-1",
            session_claims=dict(_REMOTE_SESSION_OWNER_CLAIMS),
        ),
        domain="alex.avibe.bot",
    )
    page_load = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Accept": "text/html"}
    harness = SimpleNamespace(client=client, expires_at=base + idle)
    runner = ScenarioRunner(harness)

    def expiry(current):
        return current.client.get("/api/session", base_url=base_url).get_json()["session_expires_at"]

    def a_fetch_an_hour_later_keeps_the_daily_rule(current):
        clock["now"] = base + 60 * 60 + 1
        response = current.client.get(
            "/api/config",
            base_url=base_url,
            headers={"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
        )
        assert response.status_code == 200
        assert _remote_session_set_cookie(response) is None

    def an_iframe_load_is_not_a_page_load(current):
        response = current.client.get(
            "/inbox",
            base_url=base_url,
            headers={**page_load, "Sec-Fetch-Dest": "iframe"},
        )
        assert response.status_code == 200
        assert _remote_session_set_cookie(response) is None
        assert expiry(current) == current.expires_at
        assert proof_name not in current.client._client.cookies

    def the_page_load_renews_on_its_own_response(current):
        response = current.client.get("/inbox", base_url=base_url, headers=page_load)
        assert response.status_code == 200
        assert response.headers["Content-Type"].startswith("text/html")
        renewed = _remote_session_set_cookie(response)
        assert renewed is not None
        assert proof_name in current.client._client.cookies
        assert renewed[1] == idle
        current.expires_at = clock["now"] + idle
        assert expiry(current) == current.expires_at

    def page_loads_never_carry_it_past_the_cap(current):
        while clock["now"] + day < cap:
            clock["now"] += day
            response = current.client.get("/", base_url=base_url, headers=page_load)
            assert response.status_code == 200
            renewed = _remote_session_set_cookie(response)
            expected = min(clock["now"] + idle, cap)
            if expected == current.expires_at:
                assert renewed is None
            else:
                assert renewed is not None
                assert renewed[1] == expected - clock["now"]
                current.expires_at = expected
        assert current.expires_at == cap
        clock["now"] = cap
        assert current.client.get("/api/session", base_url=base_url).get_json() == {
            "remote": True,
            "authenticated": False,
        }

    asyncio.run(
        runner.run(
            ScenarioStep("a_fetch_an_hour_later_keeps_the_daily_rule", a_fetch_an_hour_later_keeps_the_daily_rule),
            ScenarioStep("an_iframe_load_is_not_a_page_load", an_iframe_load_is_not_a_page_load),
            ScenarioStep("the_page_load_renews_on_its_own_response", the_page_load_renews_on_its_own_response),
            ScenarioStep("page_loads_never_carry_it_past_the_cap", page_loads_never_carry_it_past_the_cap),
        )
    )
    ScenarioExpect.step_history(
        runner,
        [
            "a_fetch_an_hour_later_keeps_the_daily_rule",
            "an_iframe_load_is_not_a_page_load",
            "the_page_load_renews_on_its_own_response",
            "page_loads_never_carry_it_past_the_cap",
        ],
    )

def test_remote_sign_out_survives_an_instance_restart(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-146."""

    from storage.db import dispose_cached_sqlite_engines

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_remote_session_authorization_config("personal")
    base_url = "https://alex.avibe.bot"

    def browser(cookie):
        client = app.test_client()
        client.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie, domain="alex.avibe.bot")
        return client

    def sign_in():
        return remote_access.make_session_cookie(
            config,
            "owner@example.com",
            "owner-1",
            session_claims=dict(_REMOTE_SESSION_OWNER_CLAIMS),
        )

    laptop_cookie = sign_in()
    harness = SimpleNamespace(
        laptop=browser(laptop_cookie),
        laptop_cookie=laptop_cookie,
        phone=browser(sign_in()),
    )
    runner = ScenarioRunner(harness)

    def sign_out_on_the_laptop(current):
        response = current.laptop.post(
            "/auth/logout",
            base_url=base_url,
            json={},
            headers=csrf_headers(current.laptop, base_url),
        )
        assert response.status_code == 200
        assert response.get_json() == {"ok": True}

    def restart_the_instance(_current):
        # Process state goes; tests/test_remote_access_vibe_cloud.py proves the
        # same check from a separate process.
        dispose_cached_sqlite_engines()
        remote_access._clear_authorization_revision_cache()

    def replay_the_old_laptop_cookie(current):
        replay = browser(current.laptop_cookie)
        response = replay.get("/api/config", base_url=base_url)
        assert response.status_code == 401
        assert response.get_json()["error"] == "remote_access_login_required"
        assert replay.get("/api/session", base_url=base_url).get_json() == {
            "remote": True,
            "authenticated": False,
        }

    def phone_stays_signed_in(current):
        assert current.phone.get("/api/config", base_url=base_url).status_code == 200
        assert current.phone.get("/api/session", base_url=base_url).get_json()["authenticated"] is True

    asyncio.run(
        runner.run(
            ScenarioStep("sign_out_on_the_laptop", sign_out_on_the_laptop),
            ScenarioStep("restart_the_instance", restart_the_instance),
            ScenarioStep("replay_the_old_laptop_cookie", replay_the_old_laptop_cookie),
            ScenarioStep("phone_stays_signed_in", phone_stays_signed_in),
        )
    )
    ScenarioExpect.step_history(
        runner,
        [
            "sign_out_on_the_laptop",
            "restart_the_instance",
            "replay_the_old_laptop_cookie",
            "phone_stays_signed_in",
        ],
    )


@pytest.mark.asyncio
async def test_claude_login_retries_after_directory_recovers(tmp_path, monkeypatch, guard_loop_folders):
    """AUTH-SETUP-216: recovery alone cannot sign in; the next explicit attempt can."""
    from modules import claude_sdk_compat

    project = tmp_path / "project"
    home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    harness = AuthSetupScenarioHarness()
    service = harness.service
    harness.controller.session_handler = SimpleNamespace(get_working_path=lambda _: str(project))
    guard_loop_folders(project, home)
    release = threading.Event()
    workers = []
    exists = os.path.exists

    def wait_for_directory(path):
        if path == str(project) and not release.is_set():
            workers.append(threading.current_thread())
            release.wait(8)
        return exists(path)

    monkeypatch.setattr(os.path, "exists", wait_for_directory)
    client = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock())
    monkeypatch.setattr(claude_sdk_compat, "CLAUDE_SDK_AVAILABLE", True)
    monkeypatch.setattr(claude_sdk_compat, "ClaudeSDKClient", lambda **_: client)
    service._run_utility_command = AsyncMock(return_value=(True, None))
    service._verify_login = AsyncMock(return_value=(True, '{"loggedIn":true}'))
    service._refresh_backend_runtime = AsyncMock()
    submitted = asyncio.Event()

    async def request(_client, payload, **_kwargs):
        if payload["subtype"] == "claude_authenticate":
            return {"manualUrl": "https://example.invalid/authorize"}
        assert payload["subtype"] == "claude_oauth_wait_for_completion"
        await submitted.wait()
        return {}

    service._send_claude_control_request = request
    service._send_claude_callback = AsyncMock(side_effect=lambda *_: submitted.set())

    async def start():
        await service.start_setup(harness.context, backend="claude", force_reset=True, claude_login_method="console")

    try:
        await asyncio.wait_for(start(), 5)
        ScenarioExpect.text_contains(harness, service._t("error.folder_silent"))
        ScenarioExpect.flow_missing(harness, "C1:claude")
    finally:
        release.set()
        for worker in workers:
            if worker is not threading.current_thread():
                await asyncio.to_thread(worker.join, 2)
    assert len(workers) == 1 and not workers[0].is_alive()
    assert not project.exists()
    client.connect.assert_not_awaited()
    service._run_utility_command.assert_not_awaited()
    await start()
    flow = harness.flow("claude")
    assert project.is_dir()
    client.connect.assert_awaited_once()
    await service.maybe_consume_setup_reply(harness.context, "auth-code#oauth-state")
    await asyncio.wait_for(flow.waiter_task, 2)
    service._refresh_backend_runtime.assert_awaited_once_with("claude")
    ScenarioExpect.text_contains(harness, "claude login is active again")
    ScenarioExpect.flow_missing(harness, "C1:claude")


class AgentAuthSetupScenarioTests(unittest.IsolatedAsyncioTestCase):
    async def test_claude_oauth_to_explicit_auth_token_reaches_next_turn(self):
        """Scenario: AUTH-SETUP-904"""
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        home = Path(state_dir.name)
        claude_home = home / ".claude"
        claude_home.mkdir()
        credentials_path = claude_home / ".credentials.json"
        credentials_path.write_text(
            json.dumps(
                {
                    "claudeAiOauth": {
                        "accessToken": "oauth-access",
                        "refreshToken": "oauth-refresh",
                    }
                }
            ),
            encoding="utf-8",
        )
        harness = AuthSetupScenarioHarness()
        runner = ScenarioRunner(harness)
        cleanup_calls = []
        restart_calls = []

        def clear_oauth(service=None, *, lease=None):
            lease.assert_owned("claude")
            cleanup_calls.append(service)
            credentials_path.unlink()
            return {"ok": True}

        def restart_backend(name, *, metadata=None):
            restart_calls.append((name, metadata))
            return {"ok": True, "message": "refreshed"}

        def capture_oauth_state(current):
            current.before_switch = get_claude_auth()

        def save_auth_token(current):
            current.save_result = save_claude_auth(
                {
                    "auth_mode": "api_key",
                    "api_key": "relay-secret",
                    "credential_type": "auth_token",
                    "base_url": "https://relay.example/v1",
                }
            )

        def capture_next_turn_env(current):
            claude_config = V2Config.load().agents.claude
            current.next_turn_env = materialize_claude_subprocess_env(
                build_claude_subprocess_env(claude_config),
                base_env={"PATH": "/usr/bin"},
            )

        with (
            patch.dict(
                os.environ,
                {
                    "AVIBE_HOME": str(home / ".avibe"),
                    "CLAUDE_CONFIG_DIR": str(claude_home),
                },
            ),
            patch("vibe.api._get_oauth_service", return_value=harness.service),
            patch(
                "vibe.api._clear_claude_oauth_credentials_after_api_key_save",
                side_effect=clear_oauth,
            ),
            patch("vibe.api.restart_backend", side_effect=restart_backend),
        ):
            config = V2Config(
                mode="self_host",
                version="v2",
                slack=SlackConfig(bot_token=""),
                runtime=RuntimeConfig(default_cwd="."),
                agents=AgentsConfig(),
            )
            config.agents.claude.auth_mode = "oauth"
            config.agents.claude.auth_mode_set = True
            save_direct_auth_config(config)

            await runner.run(
                ScenarioStep("confirm_native_material_is_observed", capture_oauth_state),
                ScenarioStep("save_auth_token", save_auth_token),
                ScenarioStep("launch_next_turn", capture_next_turn_env),
            )

        self.assertEqual(harness.before_switch["oauth_store_state"], "present")
        self.assertEqual(harness.before_switch["active_auth_mode"], "none")
        self.assertTrue(harness.before_switch["auth_mode_uncertain"])
        self.assertEqual(harness.save_result["auth_mode"], "api_key")
        self.assertTrue(harness.save_result["has_api_key"])
        self.assertEqual(harness.save_result["credential_type"], "auth_token")
        self.assertEqual(
            harness.save_result["settings_env_key_var"],
            "ANTHROPIC_AUTH_TOKEN",
        )
        self.assertNotIn("relay-secret", json.dumps(harness.save_result))
        self.assertEqual(
            harness.next_turn_env["ANTHROPIC_AUTH_TOKEN"],
            "relay-secret",
        )
        self.assertEqual(
            harness.next_turn_env["ANTHROPIC_BASE_URL"],
            "https://relay.example/v1",
        )
        self.assertNotIn("ANTHROPIC_API_KEY", harness.next_turn_env)
        self.assertEqual(cleanup_calls, [harness.service])
        self.assertEqual(
            restart_calls,
            [
                (
                    "claude",
                    {"reason": "save_claude_auth", "source": "ui_api"},
                )
            ],
        )
        ScenarioExpect.step_history(
            runner,
            ["confirm_native_material_is_observed", "save_auth_token", "launch_next_turn"],
        )

    async def test_claude_oauth_to_api_key_probe_drops_stale_auth_token(self):
        """Scenario: AUTH-SETUP-905"""
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        home = Path(state_dir.name)
        claude_home = home / ".claude"
        claude_home.mkdir()
        credentials_path = claude_home / ".credentials.json"
        credentials_path.write_text(
            json.dumps(
                {
                    "claudeAiOauth": {
                        "accessToken": "oauth-access",
                        "refreshToken": "oauth-refresh",
                    }
                }
            ),
            encoding="utf-8",
        )

        harness = AuthSetupScenarioHarness()
        runner = ScenarioRunner(harness)
        service = AgentAuthService(_ReloadingV2ConfigController())
        cleanup_calls = []
        restart_calls = []

        def clear_oauth(cleanup_service=None, *, lease=None):
            lease.assert_owned("claude")
            cleanup_calls.append(cleanup_service)
            credentials_path.unlink()
            return {"ok": True}

        def restart_backend(name, *, metadata=None):
            restart_calls.append((name, metadata))
            return {"ok": True, "message": "refreshed"}

        def capture_oauth_state(current):
            current.before_switch = get_claude_auth()

        def save_api_key(current):
            current.save_result = save_claude_auth(
                {
                    "auth_mode": "api_key",
                    "api_key": "relay-api-key",
                    "credential_type": "api_key",
                    "base_url": "https://ai.coinsummer.com",
                }
            )

        async def run_connection_probe(current):
            current.test_result = await probe_backend_auth_async("claude")

        class FakeClaudeSDKClient:
            def __init__(self, *, options):
                harness.probe_options = options

            async def connect(self):
                return None

            async def query(self, text):
                harness.probe_query = text

            async def receive_response(self):
                yield SimpleNamespace(
                    is_error=False,
                    result="relay-probe-ok",
                    content=[],
                    error=None,
                )

            async def disconnect(self):
                return None

        with (
            patch.dict(
                os.environ,
                {
                    "AVIBE_HOME": str(home / ".avibe"),
                    "CLAUDE_CONFIG_DIR": str(claude_home),
                    "ANTHROPIC_API_KEY": "stale-parent-api-key",
                    "ANTHROPIC_AUTH_TOKEN": "stale-parent-auth-token",
                    "ANTHROPIC_BASE_URL": "https://stale-parent.example",
                },
            ),
            patch("vibe.api._get_oauth_service", return_value=service),
            patch(
                "vibe.api._clear_claude_oauth_credentials_after_api_key_save",
                side_effect=clear_oauth,
            ),
            patch("vibe.api.restart_backend", side_effect=restart_backend),
            patch("modules.claude_sdk_compat.ClaudeSDKClient", FakeClaudeSDKClient),
        ):
            config = V2Config(
                mode="self_host",
                version="v2",
                slack=SlackConfig(bot_token=""),
                runtime=RuntimeConfig(default_cwd=str(home)),
                agents=AgentsConfig(),
            )
            config.agents.claude.auth_mode = "oauth"
            config.agents.claude.auth_mode_set = True
            config.agents.claude.cli_path = "claude-probe"
            save_direct_auth_config(config)

            await runner.run(
                ScenarioStep("confirm_native_material_is_observed", capture_oauth_state),
                ScenarioStep("save_api_key", save_api_key),
                ScenarioStep("test_connection", run_connection_probe),
            )
            harness.saved_settings_env = read_claude_settings_env()

        self.assertEqual(harness.before_switch["oauth_store_state"], "present")
        self.assertEqual(harness.before_switch["active_auth_mode"], "none")
        self.assertTrue(harness.before_switch["auth_mode_uncertain"])
        self.assertEqual(harness.save_result["auth_mode"], "api_key")
        self.assertTrue(harness.save_result["has_api_key"])
        self.assertEqual(harness.save_result["credential_type"], "api_key")
        self.assertEqual(
            harness.save_result["settings_env_key_var"],
            "ANTHROPIC_API_KEY",
        )
        self.assertEqual(
            harness.saved_settings_env,
            {
                "ANTHROPIC_API_KEY": "relay-api-key",
                "ANTHROPIC_BASE_URL": "https://ai.coinsummer.com",
            },
        )
        self.assertTrue(harness.test_result["ok"])
        self.assertEqual(harness.test_result["excerpt"], "relay-probe-ok")
        self.assertEqual(harness.probe_query, "Hi")
        self.assertEqual(harness.probe_options.cli_path, "claude-probe")
        self.assertEqual(
            harness.probe_options.env["ANTHROPIC_API_KEY"],
            "relay-api-key",
        )
        self.assertEqual(harness.probe_options.env["ANTHROPIC_AUTH_TOKEN"], "")
        self.assertEqual(
            harness.probe_options.env["ANTHROPIC_BASE_URL"],
            "https://ai.coinsummer.com",
        )
        self.assertEqual(cleanup_calls, [service])
        self.assertEqual(
            restart_calls,
            [
                (
                    "claude",
                    {"reason": "save_claude_auth", "source": "ui_api"},
                )
            ],
        )
        ScenarioExpect.step_history(
            runner,
            ["confirm_native_material_is_observed", "save_api_key", "test_connection"],
        )

    async def test_codex_connection_probe_reuses_persistent_app_server(self):
        """Scenario: AUTH-SETUP-906"""
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        home = Path(state_dir.name)
        harness = AuthSetupScenarioHarness()
        runner = ScenarioRunner(harness)
        requests = []

        class FakeCodexTransport:
            is_initialized = True

            async def send_request(self, method, params):
                requests.append((method, params))
                if method == "thread/start":
                    return {"thread": {"id": "thread-probe"}}
                await agent._on_notification(
                    "item/completed",
                    {
                        "threadId": "thread-probe",
                        "turnId": "turn-probe",
                        "item": {"type": "agentMessage", "text": "codex-probe-ok"},
                    },
                )
                await agent._on_notification(
                    "turn/completed",
                    {
                        "threadId": "thread-probe",
                        "turn": {"id": "turn-probe", "status": "completed"},
                    },
                )
                return {"turn": {"id": "turn-probe"}}

            async def wait_closed(self):
                await asyncio.Event().wait()

        controller = _ReloadingV2ConfigController()
        agent = init_generation_state(object.__new__(CodexAgent))
        agent.controller = controller
        agent._connection_probes = {}
        agent._connection_probe_turns = {}
        controller.agent_service = SimpleNamespace(agents={"codex": agent})
        service = AgentAuthService(controller)
        installed = {}

        async def run_connection_probe(current):
            # The persistent app-server was started exactly as a direct launch
            # with the saved configuration would start it now.
            agent.codex_config = SimpleNamespace(binary="codex-probe", extra_args=[], auth_mode="oauth")
            installed["generation"] = install_codex_transport(
                agent,
                str(home),
                FakeCodexTransport(),
                digest=(await agent._launch_spec(str(home))).digest,
            )
            current.test_result = await probe_backend_auth_async(
                "codex",
                model="gpt-5.4-mini",
            )

        with (
            patch.dict(os.environ, {"AVIBE_HOME": str(home / ".avibe")}),
            patch("vibe.api._get_oauth_service", return_value=service),
        ):
            config = V2Config(
                mode="self_host",
                version="v2",
                slack=SlackConfig(bot_token=""),
                runtime=RuntimeConfig(default_cwd=str(home)),
                agents=AgentsConfig(),
            )
            config.agents.codex.cli_path = "codex-probe"
            save_direct_auth_config(config)
            await runner.run(ScenarioStep("test_connection", run_connection_probe))

        self.assertTrue(harness.test_result["ok"])
        self.assertEqual(harness.test_result["excerpt"], "codex-probe-ok")
        # The probe borrowed the running generation and started nothing.
        self.assertIs(agent._current_generation(str(home)), installed["generation"])
        self.assertEqual(installed["generation"].bindings, 0)
        self.assertEqual(
            requests,
            [
                (
                    "thread/start",
                    {
                        "cwd": str(
                            (home / ".avibe" / "runtime" / "codex-connection-probe").resolve()
                        ),
                        "approvalPolicy": "never",
                        "sandbox": "read-only",
                        "ephemeral": True,
                        "model": "gpt-5.4-mini",
                        "developerInstructions": (
                            "This is a connection probe. Do not use tools. "
                            "Reply with a short greeting."
                        ),
                    },
                ),
                (
                    "turn/start",
                    {
                        "threadId": "thread-probe",
                        "input": [{"type": "text", "text": "Hi"}],
                        "approvalPolicy": "never",
                        "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
                        "effort": "low",
                        "model": "gpt-5.4-mini",
                    },
                ),
            ],
        )
        ScenarioExpect.step_history(runner, ["test_connection"])

    async def test_legacy_codex_thread_rebinds_once_after_api_key_endpoint_switch(self):
        """Scenario: AUTH-SETUP-903"""
        agent = init_generation_state(object.__new__(CodexAgent))
        agent.controller = SimpleNamespace(
            config=SimpleNamespace(platform="avibe", reply_enhancements=True)
        )
        agent.codex_config = SimpleNamespace(
            default_model=None,
            auth_mode="api_key",
            base_url="https://relay.example/v1",
        )
        agent.sessions = _CodexProviderBindingSessions()
        agent._session_mgr = SimpleNamespace(set_thread_id=lambda *_args: None)
        async def build_thread_developer_instructions(_request):
            return None

        agent._build_thread_developer_instructions = build_thread_developer_instructions
        request = SimpleNamespace(
            working_path="/tmp/work",
            context=SimpleNamespace(
                platform="avibe",
                platform_specific={},
                user_id="U1",
                channel_id="C1",
                thread_id=None,
            ),
            base_session_id="base-provider",
            session_key="avibe::project::provider",
            subagent_name=None,
            subagent_model=None,
            subagent_reasoning_effort=None,
            vibe_agent_id=None,
            vibe_agent_name=None,
        )
        provider_config = {
            "name": "OpenAI",
            "base_url": "https://relay.example/v1",
            "wire_api": "responses",
            "requires_openai_auth": True,
            "supports_websockets": False,
        }

        calls = []

        async def send_request(method, params):
            calls.append((method, params))
            if method == "config/read":
                return {
                    "config": {
                        "model_provider": "openai-managed",
                        "model_providers": {"openai-managed": provider_config},
                    }
                }
            if method == "thread/read":
                return {
                    "thread": {
                        "id": "thread-existing",
                        "modelProvider": "openai-managed",
                    }
                }
            if method == "thread/resume":
                return {"thread": {"id": "thread-existing"}}
            raise AssertionError(f"Unexpected Codex request: {method}")

        thread_id = await agent._start_or_resume_thread(
            SimpleNamespace(send_request=send_request),
            request,
        )

        self.assertEqual(thread_id, "thread-existing")
        resume = next(params for method, params in calls if method == "thread/resume")
        self.assertEqual(resume["modelProvider"], "openai-managed")

    async def test_native_model_hub_reauth_confirms_before_honest_failure(self):
        """Scenario: AUTH-SETUP-106"""
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        harness = NativeOAuthScenarioHarness(
            Path(state_dir.name),
        )
        source = ModelHubSourceConfig(
            id="src_native0001",
            kind="subscription",
            vendor="anthropic",
            display_name="Claude subscription",
            protocol="anthropic",
            supply_channel="native_cli",
            billing="monthly",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[
                ModelHubModelConfig(
                    id="claude-opus-4-6",
                    provenance="discovered",
                )
            ],
        )
        harness.store.config.sources.append(source)
        harness.store.config.agents["claude"].sources.order.append(source.id)
        harness.store.config.agents["claude"].routes["claude-opus-4-6"] = (
            ModelHubRouteConfig(
                hops=(
                    ModelHubRouteHopConfig(source.id, "claude-opus-4-6"),
                )
            )
        )

        with self.assertRaises(ModelHubError) as refused:
            await harness.service.reauth_source(source.id, {})

        self.assertEqual(
            refused.exception.code,
            "reauth_confirmation_required",
        )
        self.assertEqual(harness.agent_auth.flows, {})
        self.assertEqual(harness.store.config.sources[0].state.status, "standby")
        self.assertEqual(
            [model.id for model in harness.store.config.sources[0].models],
            ["claude-opus-4-6"],
        )

        started = await harness.service.reauth_source(
            source.id,
            {"acknowledge_irreversible": True},
        )
        flow_id = started["flow"]["flow_id"]
        self.assertEqual(started["flow"]["intent"], "reauth")
        self.assertEqual(harness.agent_auth.start_calls, [("claude", True)])
        self.assertEqual(
            harness.store.config.sources[0].state.status,
            "needs_action",
        )
        self.assertEqual(
            harness.store.config.sources[0].state.detail_key,
            "models.source.needs_action.oauth_expired",
        )
        self.assertEqual([model.id for model in harness.store.config.sources[0].models], ["claude-opus-4-6"])

        harness.agent_auth.timeout(flow_id)
        failed = await harness.service.oauth_status(flow_id)

        self.assertEqual(failed["flow"]["state"], "failed")
        self.assertNotIn("source", failed)
        self.assertEqual(
            harness.store.config.sources[0].state.status,
            "needs_action",
        )
        self.assertEqual(
            harness.service.get_agent_sources("claude")["supply_status"],
            "interrupted",
        )

    async def test_native_reauth_reuses_a_pending_flow_and_cancel_commits_a_finished_one(self):
        """Scenario: AUTH-SETUP-107

        Pins the three server-side rules the 模型 page's re-auth dialog is built
        on, in the order a single abandoned journey meets them: a start REUSES a
        live pending flow, cancelling a pending flow destroys the very flow a
        successor would have reused, and the same cancel against a FINISHED flow
        materializes the re-auth instead of cancelling it.

        This is also the closed-loop evidence for the client-side ownership rules
        in `ui/src/components/settings/models/asyncLifetime.ts` (`releaseFlow`):
        the dialog only skips a teardown cancel when it no longer owns the source's
        flow, and never skips the refetch, and both of those are conclusions about
        the sequence asserted here. The dialog itself cannot be driven from this
        harness — it is React, and this is an asyncio TestCase with no DOM — so the
        UI-side interleavings are exercised in `asyncLifetime.test.ts` against the
        same rules.
        """
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        harness = NativeOAuthScenarioHarness(Path(state_dir.name))
        source = ModelHubSourceConfig(
            id="src_native0001",
            kind="subscription",
            vendor="anthropic",
            display_name="Claude subscription",
            protocol="anthropic",
            supply_channel="native_cli",
            billing="monthly",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[ModelHubModelConfig(id="claude-opus-4-6", provenance="discovered")],
        )
        harness.store.config.sources.append(source)
        harness.store.config.agents["claude"].sources.order.append(source.id)
        harness.store.config.agents["claude"].routes["claude-opus-4-6"] = (
            ModelHubRouteConfig(
                hops=(
                    ModelHubRouteHopConfig(source.id, "claude-opus-4-6"),
                )
            )
        )
        ack = {"acknowledge_irreversible": True}

        # 1. A second start for the same source is handed the SAME flow, and the
        #    irreversible half is not paid twice: one spawn, one marking.
        first = await harness.service.reauth_source(source.id, ack)
        flow_id = first["flow"]["flow_id"]
        self.assertEqual(harness.agent_auth.start_calls, [("claude", True)])
        self.assertEqual(harness.store.config.sources[0].state.status, "needs_action")
        self.assertEqual([model.id for model in harness.store.config.sources[0].models], ["claude-opus-4-6"])

        reused = await harness.service.reauth_source(source.id, ack)
        self.assertEqual(reused["flow"]["flow_id"], flow_id)
        self.assertEqual(harness.agent_auth.start_calls, [("claude", True)])
        # A start answers with the flow ALONE — no repair tail — which is why the
        # page has to re-read a start that comes back already finished.
        self.assertEqual(set(reused), {"flow"})

        # 2. Cancelling a still-pending flow destroys it, so the next start has to
        #    open a new one — and pay the irreversible half again.
        await harness.service.oauth_cancel(flow_id)
        self.assertEqual(harness.agent_auth.cancelled, [flow_id])

        restarted = await harness.service.reauth_source(source.id, ack)
        successor_flow_id = restarted["flow"]["flow_id"]
        self.assertNotEqual(successor_flow_id, flow_id)
        self.assertEqual(
            harness.agent_auth.start_calls,
            [("claude", True), ("claude", True)],
        )
        self.assertEqual(harness.store.config.sources[0].state.status, "needs_action")
        self.assertEqual([model.id for model in harness.store.config.sources[0].models], ["claude-opus-4-6"])

        # 3. The same call against a FINISHED flow is not a cancel at all: it
        #    materializes the re-auth. Nothing polls the status first, so this call
        #    is the only thing that could have written the row.
        harness.agent_auth.complete(successor_flow_id)
        await harness.service.oauth_cancel(successor_flow_id)

        self.assertEqual(harness.agent_auth.cancelled, [flow_id])
        repaired = harness.store.config.sources[0]
        self.assertEqual(repaired.state.status, "standby")
        self.assertIn("claude-opus-4-6", [model.id for model in repaired.models])
        self.assertEqual(
            harness.service.get_agent_sources("claude")["supply_status"],
            "ok",
        )

    async def test_duplicate_native_source_is_rejected_before_login_starts(self):
        """Scenario: AUTH-SETUP-108"""
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        harness = NativeOAuthScenarioHarness(Path(state_dir.name))
        source = ModelHubSourceConfig.from_payload(
            {
                "id": "src_native0001",
                "created_at": "2026-07-25T00:00:00+00:00",
                "last_discovered_at": "2026-07-25T00:00:00+00:00",
                "kind": "subscription",
                "vendor": "anthropic",
                "display_name": "Claude subscription",
                "protocol": "anthropic",
                "base_url": None,
                "supply_channel": "native_cli",
                "billing": "monthly",
                "state": {
                    "status": "standby",
                    "retry_at": None,
                    "detail_key": None,
                },
                "usage": {
                    "cycle_used_pct": None,
                    "month_spend_cents": None,
                    "currency": None,
                    "projected_exhaust_at": None,
                },
                "models": [
                    {
                        "id": "claude-opus-4-6",
                        "display_name": None,
                        "origin": "discovered",
                        "reasoning_efforts": [],
                        "discovered_at": "2026-07-25T00:00:00+00:00",
                    }
                ],
                "credential_ref": None,
                "account_label": None,
                "masked_credential": None,
            }
        )
        harness.store.config.sources.append(source)

        with self.assertRaises(ModelHubError) as refused:
            await harness.service.oauth_start(
                {"vendor": "anthropic", "channel": "native_cli"}
            )

        self.assertEqual(refused.exception.code, "native_source_already_exists")
        self.assertEqual(
            refused.exception.data,
            {"existing_source_id": source.id},
        )
        self.assertEqual(harness.agent_auth.start_calls, [])

        started = await harness.service.oauth_start(
            {"vendor": "openai", "channel": "native_cli"}
        )
        self.assertEqual(started["flow"]["channel"], "native_cli")
        self.assertEqual(harness.agent_auth.start_calls, [("codex", False)])

    async def test_hub_owned_native_subscription_create_closes_the_loop(self):
        """Scenario: AUTH-SETUP-910.

        On an install whose Claude backend is already Hub-routed, adding the
        Claude subscription "managed by the Agent" must reach the CLI login and
        end in one native Source. The login runs under the real CLI custody
        check, so a refusal there is exactly what the user saw as "the model
        gateway is not responding".

        The CLI finishes and releases its credential lease before any status
        read commits the Source. Until then the native slot still looks empty,
        so a second start in that window must not open another login over the
        credential this one just wrote.
        """
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        harness = CustodiedNativeOAuthScenarioHarness(Path(state_dir.name))
        start = {"vendor": "anthropic", "channel": "native_cli"}

        started = await harness.service.oauth_start(dict(start))

        flow = started["flow"]
        flow_id = flow["flow_id"]
        self.assertEqual(flow["channel"], "native_cli")
        self.assertEqual(flow["presentation"]["auth_url"], harness.auth_url)
        harness.agent_auth._start_claude_control_flow.assert_awaited_once()

        with self.assertRaises(ModelHubError) as busy:
            await harness.service.oauth_start(dict(start))
        self.assertEqual(busy.exception.code, "native_login_in_progress")

        await harness.service.oauth_submit(
            {"flow_id": flow_id, "value": "auth-code#oauth-state"}
        )
        await harness.login_settled(flow_id)
        self.assertEqual(harness.callbacks, [("auth-code", "oauth-state")])
        self.assertEqual(V2Config.load().model_hub.sources, [])

        with self.assertRaises(ModelHubError) as occupied:
            await harness.service.oauth_start(dict(start))

        self.assertEqual(occupied.exception.code, "native_source_already_exists")
        harness.agent_auth._start_claude_control_flow.assert_awaited_once()
        (source,) = V2Config.load().model_hub.sources
        self.assertEqual(occupied.exception.data, {"existing_source_id": source.id})
        self.assertEqual(source.id, flow["source_id"])
        self.assertEqual(
            (source.vendor, source.supply_channel, source.account_label),
            ("anthropic", "native_cli", None),
        )
        self.assertEqual(source.state.status, "standby")

        completed = await harness.service.oauth_status(flow_id)

        self.assertEqual(completed["flow"]["state"], "success")
        self.assertEqual(completed["source"]["id"], source.id)
        receipt = harness.agent_auth.get_web_flow_status(flow_id)
        self.assertTrue(receipt["authorization_completed"])
        self.assertTrue(receipt["source_status"]["signed_in"])
        harness.agent_auth._verify_login.assert_awaited_once()
        harness.auth_status_reader.assert_not_called()

    async def test_claude_receipt_separates_verification_commit_and_application(self):
        """Scenario: AUTH-SETUP-910 — one flow, not inventory, owns each fact."""
        for case in ("apply_failure", "commit_failure", "non_oauth", "unknown_method"):
            with self.subTest(case=case):
                state_dir = tempfile.TemporaryDirectory()
                self.addCleanup(state_dir.cleanup)
                harness = CustodiedNativeOAuthScenarioHarness(Path(state_dir.name))
                if case == "apply_failure":
                    harness.agent_auth._refresh_backend_runtime.side_effect = RuntimeError("fixture apply failed")
                elif case == "commit_failure":
                    harness.agent_auth._persist_backend_auth_mode = AsyncMock(side_effect=OSError("fixture commit failed"))
                else:
                    detail = {"loggedIn": True}
                    if case == "non_oauth":
                        detail["authMethod"] = "api-key"
                    harness.agent_auth._verify_login.return_value = (True, json.dumps(detail))
                started = await harness.service.oauth_start({"vendor": "anthropic", "channel": "native_cli"})
                flow_id = started["flow"]["flow_id"]
                await harness.service.oauth_submit({"flow_id": flow_id, "value": "auth-code#oauth-state"})
                await harness.login_settled(flow_id)

                receipt = harness.agent_auth.get_web_flow_status(flow_id)
                self.assertEqual(receipt["authorization_completed"], case != "commit_failure")
                completed = await harness.service.oauth_status(flow_id)
                if case == "commit_failure":
                    self.assertEqual(completed["flow"]["state"], "failed")
                    self.assertEqual(V2Config.load().model_hub.sources, [])
                elif case == "apply_failure":
                    self.assertEqual(completed["flow"]["state"], "success")
                    self.assertTrue(completed["flow"]["application_failed"])
                    self.assertEqual(completed["source"]["state"]["status"], "standby")
                    (source,) = V2Config.load().model_hub.sources
                    # Runtime application is retried explicitly, not by polling
                    # this receipt and not by creating another authorization.
                    harness.agent_auth._refresh_backend_runtime.side_effect = None
                    await harness.agent_auth._invoke_post_web_success_hook("claude", persist=False)
                    replayed = await harness.service.oauth_status(flow_id)
                    self.assertEqual(replayed["source"]["id"], source.id)
                    self.assertTrue(replayed["flow"]["application_failed"])
                    self.assertEqual(len(V2Config.load().model_hub.sources), 1)
                else:
                    self.assertFalse(receipt["source_status"]["signed_in"])
                    self.assertEqual(completed["source"]["state"]["status"], "needs_action")
                harness.agent_auth._verify_login.assert_awaited_once()
                harness.auth_status_reader.assert_not_called()

    async def test_hub_reauth_requires_acknowledgement_and_reaches_consistent_terminal(self):
        """Scenario: AUTH-SETUP-109.

        Prewritten against merged #1326 head ea26ee6a0; recheck at implementation head.
        """
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        harness = HubOAuthScenarioHarness(Path(state_dir.name))
        source = ModelHubSourceConfig.from_payload(
            {
                "id": "src_hubreauth01",
                "created_at": "2026-07-25T00:00:00+00:00",
                "last_discovered_at": "2026-07-25T00:00:00+00:00",
                "kind": "subscription",
                "vendor": "anthropic",
                "display_name": "Claude Hub subscription",
                "protocol": "anthropic",
                "base_url": None,
                "supply_channel": "hub",
                "billing": "monthly",
                "state": {
                    "status": "needs_action",
                    "retry_at": None,
                    "detail_key": "models.source.needs_action.oauth_expired",
                },
                "usage": {
                    "cycle_used_pct": None,
                    "month_spend_cents": None,
                    "currency": None,
                    "projected_exhaust_at": None,
                },
                "models": [
                    {
                        "id": "claude-opus-4-6",
                        "display_name": None,
                        "origin": "discovered",
                        "reasoning_efforts": [],
                        "discovered_at": "2026-07-25T00:00:00+00:00",
                    }
                ],
                "credential_ref": "cred_hubold01",
                "account_label": None,
                "masked_credential": None,
            }
        )
        harness.store.config.sources.append(source)
        harness.store.config.agents["claude"].sources.order.append(source.id)
        harness.store.config.agents["claude"].routes["claude-opus-4-6"] = (
            ModelHubRouteConfig(
                hops=(
                    ModelHubRouteHopConfig(source.id, "claude-opus-4-6"),
                )
            )
        )

        for acknowledgement in ({}, {"acknowledge_irreversible": False}):
            with self.assertRaises(ModelHubError) as refused:
                await harness.service.reauth_source(source.id, acknowledgement)
            self.assertEqual(refused.exception.code, "reauth_confirmation_required")
            self.assertEqual(harness.adapter.flows, {})
            self.assertEqual(harness.store.config.sources[0].state.status, "needs_action")

        started = await harness.service.reauth_source(
            source.id,
            {"acknowledge_irreversible": True},
        )
        self.assertEqual(started["flow"]["channel"], "hub")
        self.assertEqual(started["flow"]["intent"], "reauth")
        self.assertEqual(len(harness.adapter.flows), 1)

        flow_id = started["flow"]["flow_id"]
        harness.adapter.complete(flow_id)
        terminal = await harness.service.oauth_status(flow_id)

        self.assertEqual(terminal["flow"]["state"], "success")
        self.assertEqual(terminal["flow"]["intent"], "reauth")
        self.assertEqual(terminal["source"], harness.service.list_sources()[0])
        self.assertEqual(terminal["source"]["id"], source.id)
        self.assertEqual(terminal["source"]["credential_ref"], "cred_consent01")
        self.assertEqual(terminal["source"]["state"]["status"], "standby")
        self.assertIn(
            "claude-opus-4-6",
            [model["id"] for model in terminal["source"]["models"]],
        )
        agent = harness.service.get_agent_sources("claude")
        self.assertEqual(agent["sources"]["order"], [source.id])
        self.assertEqual(agent["supply_status"], "ok")

    async def test_quota_card_reauth_reaches_a_fresh_quota_reading(self):
        """Scenario: AUTH-SETUP-909.

        The quota tab is a second entry into Hub re-auth. An expired grant reads
        `auth_expired`; the same acknowledged re-auth as AUTH-SETUP-109 then
        commits, and the next quota read reaches the new grant at once instead
        of waiting out the old failure's refresh interval.
        """
        from core.handlers.model_hub.quota import SubscriptionQuotaError

        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        harness = HubOAuthScenarioHarness(Path(state_dir.name))
        source = ModelHubSourceConfig.from_payload(
            {
                "id": "src_hubquota01",
                "created_at": "2026-07-25T00:00:00+00:00",
                "last_discovered_at": "2026-07-25T00:00:00+00:00",
                "kind": "subscription",
                "vendor": "anthropic",
                "display_name": "Claude Hub subscription",
                "protocol": "anthropic",
                "base_url": None,
                "supply_channel": "hub",
                "billing": "monthly",
                "state": {
                    "status": "needs_action",
                    "retry_at": None,
                    "detail_key": "models.source.needs_action.oauth_expired",
                },
                "models": [],
                "credential_ref": "cred_hubold01",
                "account_label": None,
                "masked_credential": None,
            }
        )
        harness.store.config.sources.append(source)
        reads: list[str] = []

        async def subscription_quota(source_id, vendor, credential_ref):
            reads.append(credential_ref)
            if credential_ref == "cred_hubold01":
                raise SubscriptionQuotaError("auth_expired")
            return {"plan": "max", "windows": [{
                "id": "five_hour", "kind": "session", "label": "five_hour", "used_pct": 12.0,
                "window_seconds": 18000, "resets_at": "2026-07-25T05:00:00Z",
            }]}

        harness.adapter.subscription_quota = subscription_quota
        expired = (await harness.service.quota_summary())["sources"][0]
        self.assertEqual(expired["state"], "auth_expired")

        started = await harness.service.reauth_source(source.id, {"acknowledge_irreversible": True})
        flow_id = started["flow"]["flow_id"]
        harness.adapter.complete(flow_id)
        terminal = await harness.service.oauth_status(flow_id)
        self.assertEqual(terminal["flow"]["state"], "success")

        # Inside the old failure's five-minute interval, an unforced read still reaches the new grant.
        fresh = (await harness.service.quota_summary())["sources"][0]
        self.assertEqual(reads, ["cred_hubold01", "cred_consent01"])
        self.assertEqual(fresh["state"], "ok")
        self.assertEqual(fresh["windows"][0]["used_pct"], 12.0)

    async def test_hub_only_subscription_vendors_start_a_hub_flow_and_refuse_native_custody(self):
        """Scenario: AUTH-SETUP-115, AUTH-SETUP-116.

        The three hub-only subscription vendors take the same two-step journey
        the shipped ones do, only through the hub adapter: a start reaches the
        engine's own OAuth endpoint and comes back with the presentation form the
        engine declared, and the native channel refuses them before it would
        spawn any CLI login.

        Both halves are properties of the derived hub-only vocabulary, not of a
        list of vendor names, so a vendor that becomes hub-only later is covered
        by this case without editing it. The refusal is checked against the
        ``native_cli`` gate's own table too: a vendor that the native bridge
        cannot hand to a CLI is refused there, and if the two tables ever
        disagreed about who owns custody, this case would name the disagreement
        instead of quietly starting a CLI login.
        """
        vendors = hub_only_subscription_vendors()
        # Deriving the set proves nothing if it came back empty, and the two
        # shipped subscriptions are the rows that must stay out of it.
        self.assertTrue(vendors)
        self.assertFalse(set(vendors) & set(_NATIVE_VENDOR_BACKENDS))
        self.assertIn("anthropic", _NATIVE_VENDOR_BACKENDS)
        self.assertIn("openai", _NATIVE_VENDOR_BACKENDS)

        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)

        for form in (
            # Form C: the grant comes back through a redirect, so the flow asks
            # the user to paste the callback URL the provider landed on.
            HubOAuthStartForm(
                expects="paste_callback_url",
                auth_url="https://example.test/oauth",
                device_code=None,
                instructions_key=None,
            ),
            # Form B: the provider issued a device code, so there is nothing to
            # paste and the flow only has to be watched.
            HubOAuthStartForm(
                expects="none",
                auth_url="https://example.test/device",
                device_code="ABCD-1234",
                instructions_key=None,
            ),
        ):
            hub = HubOAuthScenarioHarness(Path(state_dir.name))
            hub.adapter.start_form = form
            native = NativeOAuthScenarioHarness(Path(state_dir.name))

            for vendor in vendors:
                with self.subTest(vendor=vendor, expects=form.expects):
                    started = await hub.service.oauth_start(
                        {"vendor": vendor, "channel": "hub"}
                    )

                    flow = started["flow"]
                    self.assertEqual(flow["vendor"], vendor)
                    self.assertEqual(flow["channel"], "hub")
                    self.assertEqual(flow["intent"], "create")
                    self.assertEqual(flow["state"], "awaiting_action")
                    self.assertEqual(flow["presentation"]["expects"], form.expects)
                    self.assertEqual(flow["presentation"]["auth_url"], form.auth_url)
                    self.assertEqual(flow["presentation"]["device_code"], form.device_code)
                    # The start reached the hub adapter — the engine's own OAuth
                    # endpoint — and not a CLI login.
                    self.assertEqual(hub.adapter.start_calls, [vendor])
                    # Nothing persisted yet: a started flow is a claim on the
                    # engine, not a Source.
                    self.assertEqual(hub.store.config.sources, [])
                    hub.adapter.start_calls.clear()

                    with self.assertRaises(ModelHubError) as refused:
                        await native.service.oauth_start(
                            {"vendor": vendor, "channel": "native_cli"}
                        )

                    self.assertEqual(refused.exception.code, "engine_down")
                    self.assertEqual(refused.exception.status, 503)
                    self.assertEqual(native.agent_auth.start_calls, [])

    async def test_unproven_hub_subscription_grant_refuses_and_leaves_no_source(self):
        """Scenario: AUTH-SETUP-117.

        A finished grant is not a Source. Persisting one needs an interface to
        talk to the upstream over, and the hub path can learn it three ways: a
        response-backed protocol observation, an engine-declared serving pin, or
        a protocol fixed by the vendor's native backend. A grant that reaches
        none of them ends in an honest refusal, and, just as importantly, in a
        clean one: the credential the grant produced is revoked and the flow is
        forgotten, so a retry starts from nothing.

        This is the negative that guards the whole start table rather than any
        vendor in it. The refusal is driven by an observation the fake adapter is
        told to return — the same terminal product the real adapter reaches when
        it can neither probe an upstream nor read a pin — so the case states what
        the service does with an unbindable grant, which is exactly what a start
        row added without a binding route would produce. That such a row cannot
        exist today is asserted separately, as a partition over the start table,
        in ``tests/test_model_hub_runtime.py``; the happy path the three shipped
        vendors actually take is AUTH-SETUP-118.
        """
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        harness = HubOAuthScenarioHarness(Path(state_dir.name))
        # The default observation is the unproven one, so this case needs no
        # setup at all; stating it keeps the intent visible next to the refusal.
        self.assertEqual(harness.adapter.observation.protocol, None)

        for vendor in hub_only_subscription_vendors():
            with self.subTest(vendor=vendor):
                started = await harness.service.oauth_start(
                    {"vendor": vendor, "channel": "hub"}
                )
                flow_id = started["flow"]["flow_id"]
                source_id = started["flow"]["source_id"]
                harness.adapter.complete(flow_id)

                with self.assertRaises(ModelHubError) as refused:
                    await harness.service.oauth_status(flow_id)

                self.assertEqual(refused.exception.code, "discovery_failed")
                self.assertEqual(refused.exception.status, 400)
                self.assertEqual(
                    refused.exception.detail, "modelHub.errors.discovery_failed"
                )
                # Observation was attempted for the finished grant, across the
                # whole protocol order: the refusal is a proof that failed, not
                # a path that was never taken.
                self.assertEqual(
                    harness.adapter.observation_calls,
                    [(vendor, None, MODEL_PROTOCOLS)],
                )
                # Clean: no Source, credential revoked and unjournaled, flow
                # forgotten so the same vendor can be started again.
                self.assertEqual(harness.store.config.sources, [])
                self.assertEqual(harness.adapter.revoked, ["cred_consent01"])
                self.assertEqual(harness.service.revocations.list(), [])
                with self.assertRaises(ModelHubError) as forgotten:
                    await harness.service.oauth_status(flow_id)
                self.assertEqual(forgotten.exception.code, "flow_not_found")
                self.assertEqual(forgotten.exception.status, 404)

                retried = await harness.service.oauth_start(
                    {"vendor": vendor, "channel": "hub"}
                )
                self.assertNotEqual(retried["flow"]["flow_id"], flow_id)
                self.assertNotEqual(retried["flow"]["source_id"], source_id)

                harness.adapter.start_calls.clear()
                harness.adapter.observation_calls.clear()
                harness.adapter.revoked.clear()

    async def test_hub_subscription_grant_binds_a_source_and_supplies_its_models(self):
        """Scenario: AUTH-SETUP-118.

        The happy path, end to end through the generic §1.4 states: authorize
        against a stubbed engine, and the finished grant becomes a hub Gateway
        Source carrying the engine-declared serving protocol, with the models
        that subscription supplies attached to it.

        The protocol is never named here. It comes from the same pin the adapter
        reads, so a pin the engine changes at the next bump flows into this case
        instead of being asserted against a frozen copy of it — and a vendor
        added to the pin table is covered without editing the case. The models
        are named, because a Source that binds and supplies nothing is not the
        outcome this scenario exists to prove.
        """
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)

        for vendor in hub_only_subscription_vendors():
            with self.subTest(vendor=vendor):
                harness = HubOAuthScenarioHarness(Path(state_dir.name))
                harness.adapter.observation = engine_served_observation(
                    vendor,
                    models=(f"{vendor}-plan-model",),
                )

                started = await harness.service.oauth_start(
                    {"vendor": vendor, "channel": "hub"}
                )
                flow_id = started["flow"]["flow_id"]
                harness.adapter.complete(flow_id)
                terminal = await harness.service.oauth_status(flow_id)

                self.assertEqual(terminal["flow"]["state"], "success")
                self.assertEqual(terminal["flow"]["intent"], "create")

                source = terminal["source"]
                self.assertEqual(source, harness.service.list_sources()[0])
                self.assertEqual(source["vendor"], vendor)
                self.assertEqual(source["supply_channel"], "hub")
                self.assertEqual(source["billing"], "monthly")
                self.assertIsNone(source["base_url"])
                self.assertEqual(
                    source["protocol"],
                    hub_subscription_serving_protocol(vendor),
                )
                # A name the user can read, not the routing key. Taken from the
                # same seed the api-key path uses, so this reads `xAI` and not
                # `xai` — asserted through the seed rather than a literal, for
                # the same reason as the protocol above.
                self.assertEqual(source["display_name"], seeded_source_name(vendor))
                self.assertEqual(source["credential_ref"], "cred_consent01")
                self.assertEqual(
                    [model["id"] for model in source["models"]],
                    [f"{vendor}-plan-model"],
                )
                self.assertEqual(
                    [model["origin"] for model in source["models"]],
                    ["discovered"],
                )
                # The grant was observed once, and the credential it produced was
                # kept: a bound Source is the opposite of AUTH-SETUP-117's clean
                # refusal, which revokes.
                self.assertEqual(len(harness.adapter.observation_calls), 1)
                observed_vendor, observed_base_url, _order = (
                    harness.adapter.observation_calls[0]
                )
                self.assertEqual((observed_vendor, observed_base_url), (vendor, None))
                self.assertEqual(harness.adapter.revoked, [])
                self.assertEqual(harness.service.revocations.list(), [])
                # The Source reached the Gateway as an upstream, not just the
                # config file.
                self.assertEqual(
                    [binding.source_id for binding in harness.adapter.synced[-1]],
                    [source["id"]],
                )

    async def test_lost_model_hub_oauth_start_response_reuses_nonce_flow(self):
        """Scenario: AUTH-SETUP-210.

        Prewritten against merged #1326 head ea26ee6a0; recheck at implementation head.
        """
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        harness = NativeOAuthScenarioHarness(Path(state_dir.name))
        start_request = {
            "vendor": "anthropic",
            "channel": "native_cli",
            "client_nonce": "ofn_01j5w8z7p4n6q2rt",
        }

        provider_started = asyncio.Event()
        retry_started = asyncio.Event()
        release_provider = asyncio.Event()
        provider_calls = 0
        original_start = harness.agent_auth.start_web_setup

        async def blocked_provider_start(*args, **kwargs):
            nonlocal provider_calls
            provider_calls += 1
            provider_started.set()
            await release_provider.wait()
            return await original_start(*args, **kwargs)

        harness.agent_auth.start_web_setup = blocked_provider_start
        first_task = asyncio.create_task(harness.service.oauth_start(start_request))
        await asyncio.wait_for(provider_started.wait(), timeout=1)

        async def retry_after_lost_response():
            retry_started.set()
            return await harness.service.oauth_start(dict(start_request))

        retry_task = asyncio.create_task(retry_after_lost_response())
        await asyncio.wait_for(retry_started.wait(), timeout=1)
        await asyncio.sleep(0)
        self.assertFalse(retry_task.done())

        release_provider.set()
        lost_response, recovered_response = await asyncio.gather(
            first_task,
            retry_task,
        )

        lost_flow = lost_response["flow"]
        recovered_flow = recovered_response["flow"]
        self.assertEqual(lost_flow["client_nonce"], start_request["client_nonce"])
        self.assertEqual(recovered_flow["client_nonce"], start_request["client_nonce"])
        self.assertEqual(recovered_flow, lost_flow)
        self.assertEqual(provider_calls, 1)

    async def test_same_service_instance_native_login_conflict_is_localized(self):
        """Scenario: AUTH-SETUP-211; both callers share one service instance."""
        harness = AuthSetupScenarioHarness()
        harness.controller.config.language = "zh"
        process = FakeProcess()
        harness.service._start_codex_process = AsyncMock(return_value=process)
        harness.service._read_codex_output_web = AsyncMock()
        harness.service._wait_for_codex_completion_web = AsyncMock(side_effect=_wait_for_flow_cancellation)

        web_flow = await harness.service.start_web_setup(
            "codex",
            force_reset=False,
            owner_ref="protected-source",
        )
        self.addAsyncCleanup(harness.service.cancel_web_flow, web_flow.flow_id)
        await harness.service.start_setup(
            harness.context,
            backend="codex",
            force_reset=False,
        )

        self.assertEqual(harness.service._start_codex_process.await_count, 1)
        ScenarioExpect.text_contains(harness, "登录正在进行中")
        await harness.service.cancel_web_flow(web_flow.flow_id)

    async def test_codex_failure_scenario_emits_reset_path(self):
        """Scenario: AUTH-SETUP-202"""
        harness = AuthSetupScenarioHarness()
        fake_process = FakeProcess()
        runner = ScenarioRunner(harness)
        harness.service._start_codex_process = AsyncMock(return_value=fake_process)
        harness.service._read_codex_output = AsyncMock(return_value=None)
        harness.service._verify_login = AsyncMock(return_value=(False, "not logged in"))
        harness.service._refresh_backend_runtime = AsyncMock()

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(h.context, backend="codex", force_reset=True),
            ),
            ScenarioStep(
                "emit_device_url",
                lambda h: h.service._handle_process_text(
                    h.context,
                    "codex",
                    "Open this URL to authenticate: https://auth.openai.com/codex/device",
                ),
            ),
        )

        fake_process.finish(0)
        await harness.flow("codex").waiter_task

        harness.service._refresh_backend_runtime.assert_not_awaited()
        ScenarioExpect.step_history(runner, ["start_setup", "emit_device_url"])
        ScenarioExpect.text_contains(harness, "failed")
        ScenarioExpect.text_contains(harness, "not logged in")
        ScenarioExpect.button_callback_contains(harness, "auth_setup:codex")
        ScenarioExpect.flow_missing(harness, "C1:codex")

    async def test_claude_startup_cleanup_failure_emits_reset_path(self):
        """Scenario: AUTH-SETUP-208"""
        harness = AuthSetupScenarioHarness()
        runner = ScenarioRunner(harness)
        harness.service._start_claude_control_flow = AsyncMock(
            side_effect=RuntimeError("Failed to clear Claude Code settings env")
        )

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(
                    h.context,
                    backend="claude",
                    force_reset=True,
                    claude_login_method="console",
                ),
            ),
        )

        ScenarioExpect.step_history(runner, ["start_setup"])
        ScenarioExpect.text_contains(harness, "starting claude", index=0)
        ScenarioExpect.text_contains(harness, "failed", index=1)
        ScenarioExpect.text_contains(harness, "Failed to clear Claude Code settings env", index=1)
        ScenarioExpect.button_callback_contains(harness, "auth_setup:claude")
        ScenarioExpect.flow_missing(harness, "C1:claude")

    async def test_codex_reentry_scenario_replaces_existing_flow(self):
        """Scenario: AUTH-SETUP-201"""
        harness = AuthSetupScenarioHarness()
        first_process = FakeProcess()
        second_process = FakeProcess()
        runner = ScenarioRunner(harness)
        harness.service._start_codex_process = AsyncMock(side_effect=[first_process, second_process])
        harness.service._read_codex_output = AsyncMock(return_value=None)

        await runner.run(
            ScenarioStep(
                "start_first_setup",
                lambda h: h.service.start_setup(h.context, backend="codex", force_reset=True),
            ),
        )
        first_flow = harness.flow("codex")
        self.assertFalse(first_flow.waiter_task.done())

        await runner.run(
            ScenarioStep(
                "start_second_setup",
                lambda h: h.service.start_setup(h.context, backend="codex", force_reset=True),
            ),
        )

        second_flow = harness.flow("codex")
        self.assertIsNot(first_flow, second_flow)
        self.assertTrue(first_flow.waiter_task.cancelled())
        self.assertGreaterEqual(first_process.terminate_calls, 1)
        ScenarioExpect.step_history(runner, ["start_first_setup", "start_second_setup"])
        ScenarioExpect.text_contains(harness, "starting codex", index=0)
        ScenarioExpect.text_contains(harness, "starting codex", index=1)

    async def test_codex_device_auth_scenario_reaches_terminal_success(self):
        """Scenario: AUTH-SETUP-001"""
        harness = AuthSetupScenarioHarness()
        fake_process = FakeProcess()
        runner = ScenarioRunner(harness)
        harness.service._start_codex_process = AsyncMock(return_value=fake_process)
        harness.service._read_codex_output = AsyncMock(return_value=None)
        harness.service._verify_login = AsyncMock(return_value=(True, "Logged in using ChatGPT"))
        harness.service._refresh_backend_runtime = AsyncMock()
        harness.service._persist_backend_auth_mode = AsyncMock()

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(h.context, backend="codex", force_reset=True),
            ),
            ScenarioStep(
                "emit_device_url",
                lambda h: h.service._handle_process_text(
                    h.context,
                    "codex",
                    "Open this URL to authenticate: https://auth.openai.com/codex/device",
                ),
            ),
            ScenarioStep(
                "emit_device_code",
                lambda h: h.service._handle_process_text(
                    h.context,
                    "codex",
                    "Then enter this code: T74L-XU61D",
                ),
            ),
        )

        flow = harness.flow("codex")
        self.assertFalse(flow.waiter_task.done())
        fake_process.finish(0)
        await flow.waiter_task

        harness.service._persist_backend_auth_mode.assert_awaited_once_with("codex", "oauth")
        harness.service._refresh_backend_runtime.assert_awaited_once_with("codex")
        ScenarioExpect.step_history(runner, ["start_setup", "emit_device_url", "emit_device_code"])
        ScenarioExpect.text_contains(harness, "starting codex", index=0)
        ScenarioExpect.text_contains(harness, "https://auth.openai.com/codex/device", index=1)
        ScenarioExpect.text_contains(harness, "T74L-XU61D", index=1)
        ScenarioExpect.text_contains(harness, "codex login is active again")
        ScenarioExpect.flow_missing(harness, "C1:codex")

    async def test_codex_successful_setup_refreshes_runtime_before_the_next_turn(self):
        """Scenario: AUTH-SETUP-901"""
        harness = AuthSetupScenarioHarness()
        fake_process = FakeProcess()
        runtime = _FakeCodexNextTurnRuntime()
        runner = ScenarioRunner(harness)
        async def renew(_runtime_config, **_kwargs):
            await runtime.refresh()

        harness.controller.agent_service.agents["codex"] = SimpleNamespace(renew_runtime=AsyncMock(side_effect=renew))
        harness.service._load_backend_runtime_config = Mock(return_value=SimpleNamespace(enabled=True))
        harness.service._start_codex_process = AsyncMock(return_value=fake_process)
        harness.service._read_codex_output = AsyncMock(return_value=None)
        harness.service._verify_login = AsyncMock(return_value=(True, "Logged in using ChatGPT"))

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(h.context, backend="codex", force_reset=True),
            ),
            ScenarioStep(
                "emit_device_url",
                lambda h: h.service._handle_process_text(
                    h.context,
                    "codex",
                    "Open this URL to authenticate: https://auth.openai.com/codex/device",
                ),
            ),
        )

        flow = harness.flow("codex")
        fake_process.finish(0)
        await flow.waiter_task

        await runner.run(
            ScenarioStep(
                "next_turn_after_success",
                lambda h: runtime.run_turn(),
            ),
        )

        harness.controller.agent_service.agents["codex"].renew_runtime.assert_awaited_once()
        ScenarioExpect.step_history(runner, ["start_setup", "emit_device_url", "next_turn_after_success"])
        ScenarioExpect.text_contains(harness, "codex login is active again")
        ScenarioExpect.flow_missing(harness, "C1:codex")

    async def test_claude_wrong_user_cannot_submit_callback_into_active_flow(self):
        """Scenario: AUTH-SETUP-103"""
        harness = AuthSetupScenarioHarness()
        fake_client = SimpleNamespace(disconnect=AsyncMock())
        runner = ScenarioRunner(harness)
        callback_payloads = []
        harness.service._start_claude_control_flow = AsyncMock(
            return_value=(fake_client, "https://platform.claude.com/oauth/code/callback", None)
        )
        harness.service._wait_for_claude_completion = AsyncMock(side_effect=_wait_for_flow_cancellation)
        harness.service._send_claude_callback = AsyncMock(
            side_effect=lambda client, authorization_code, state: callback_payloads.append((client, authorization_code, state))
        )

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(
                    h.context,
                    backend="claude",
                    force_reset=True,
                    claude_login_method="console",
                ),
            ),
        )

        flow = harness.flow("claude")
        self.addAsyncCleanup(harness.service._terminate_flow, flow)
        intruder_context = harness.make_context(user_id="U2")
        consumed = await harness.service.maybe_consume_setup_reply(intruder_context, "auth-code#oauth-state")
        self.assertFalse(consumed)
        self.assertEqual(callback_payloads, [])

        await runner.run(
            ScenarioStep(
                "intruder_submit_callback",
                lambda h: h.service.submit_code(intruder_context, "auth-code#oauth-state", backend_hint="claude"),
            ),
        )

        ScenarioExpect.step_history(runner, ["start_setup", "intruder_submit_callback"])
        ScenarioExpect.text_contains(harness, "starting claude", index=0)
        ScenarioExpect.text_contains(harness, "https://platform.claude.com/oauth/code/callback", index=1)
        ScenarioExpect.text_contains(harness, "only the user who started this setup flow")
        self.assertIn("C1:claude", harness.service._flows)
        self.assertFalse(flow.native_closing)
        flow.native_lease.assert_owned("claude")
        self.assertEqual(callback_payloads, [])

    async def test_callback_submission_and_fallback_command_do_not_double_consume_claude_flow(self):
        """Scenario: AUTH-SETUP-105"""
        harness = AuthSetupScenarioHarness()
        fake_client = SimpleNamespace(disconnect=AsyncMock())
        completion_released = asyncio.Event()
        callback_payloads = []
        runner = ScenarioRunner(harness)

        harness.service._start_claude_control_flow = AsyncMock(
            return_value=(fake_client, "https://platform.claude.com/oauth/code/callback", None)
        )

        async def fake_control_request(client, request, timeout=900.0):
            self.assertIs(client, fake_client)
            if request["subtype"] == "claude_oauth_wait_for_completion":
                await completion_released.wait()
                return {}
            raise AssertionError(f"unexpected control request: {request}")

        async def fake_send_callback(client, authorization_code, state):
            self.assertIs(client, fake_client)
            callback_payloads.append((authorization_code, state))
            completion_released.set()

        harness.service._send_claude_control_request = AsyncMock(side_effect=fake_control_request)
        harness.service._send_claude_callback = AsyncMock(side_effect=fake_send_callback)
        harness.service._verify_login = AsyncMock(return_value=(True, '{"loggedIn": true}'))
        harness.service._refresh_backend_runtime = AsyncMock()
        harness.service._disconnect_claude_client = AsyncMock()

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(
                    h.context,
                    backend="claude",
                    force_reset=True,
                    claude_login_method="console",
                ),
            ),
            ScenarioStep(
                "submit_plain_callback",
                lambda h: h.service.maybe_consume_setup_reply(h.context, "auth-code#oauth-state"),
            ),
        )

        flow = harness.flow("claude")
        await flow.waiter_task
        self.assertEqual(callback_payloads, [("auth-code", "oauth-state")])

        await runner.run(
            ScenarioStep(
                "submit_fallback_after_completion",
                lambda h: h.service.handle_setup_command(h.context, "code auth-code#oauth-state"),
            ),
        )

        ScenarioExpect.step_history(runner, ["start_setup", "submit_plain_callback", "submit_fallback_after_completion"])
        ScenarioExpect.text_contains(harness, "submitted")
        ScenarioExpect.text_contains(harness, "there is no active setup flow")
        self.assertEqual(callback_payloads, [("auth-code", "oauth-state")])
        ScenarioExpect.flow_missing(harness, "C1:claude")

    async def test_claude_manual_callback_scenario_accepts_plain_reply_and_completes(self):
        """Scenario: AUTH-SETUP-002"""
        harness = AuthSetupScenarioHarness()
        fake_client = SimpleNamespace(disconnect=AsyncMock())
        completion_released = asyncio.Event()
        callback_payloads = []
        runner = ScenarioRunner(harness)

        harness.service._start_claude_control_flow = AsyncMock(
            return_value=(fake_client, "https://platform.claude.com/oauth/code/callback", None)
        )

        async def fake_control_request(client, request, timeout=900.0):
            self.assertIs(client, fake_client)
            if request["subtype"] == "claude_oauth_wait_for_completion":
                await completion_released.wait()
                return {}
            raise AssertionError(f"unexpected control request: {request}")

        async def fake_send_callback(client, authorization_code, state):
            self.assertIs(client, fake_client)
            callback_payloads.append((authorization_code, state))
            completion_released.set()

        harness.service._send_claude_control_request = AsyncMock(side_effect=fake_control_request)
        harness.service._send_claude_callback = AsyncMock(side_effect=fake_send_callback)
        harness.service._verify_login = AsyncMock(return_value=(True, '{"loggedIn": true}'))
        harness.service._refresh_backend_runtime = AsyncMock()
        harness.service._disconnect_claude_client = AsyncMock()

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(
                    h.context,
                    backend="claude",
                    force_reset=True,
                    claude_login_method="console",
                ),
            ),
            ScenarioStep(
                "submit_callback_reply",
                lambda h: h.service.maybe_consume_setup_reply(h.context, "auth-code#oauth-state"),
            ),
        )

        flow = harness.flow("claude")
        self.assertFalse(flow.waiter_task.done())
        await flow.waiter_task

        self.assertEqual(callback_payloads, [("auth-code", "oauth-state")])
        harness.service._refresh_backend_runtime.assert_awaited_once_with("claude")
        harness.service._disconnect_claude_client.assert_awaited_once_with(fake_client, strict=True)
        ScenarioExpect.step_history(runner, ["start_setup", "submit_callback_reply"])
        ScenarioExpect.text_contains(harness, "starting claude", index=0)
        ScenarioExpect.text_contains(harness, "https://platform.claude.com/oauth/code/callback", index=1)
        ScenarioExpect.text_contains(harness, "submitted", index=2)
        ScenarioExpect.text_contains(harness, "claude login is active again")
        ScenarioExpect.flow_missing(harness, "C1:claude")

    async def test_claude_malformed_callback_keeps_flow_active_and_instructs_retry(self):
        """Scenario: AUTH-SETUP-102"""
        harness = AuthSetupScenarioHarness()
        fake_client = SimpleNamespace(disconnect=AsyncMock())
        runner = ScenarioRunner(harness)
        harness.service._start_claude_control_flow = AsyncMock(
            return_value=(fake_client, "https://platform.claude.com/oauth/code/callback", None)
        )
        harness.service._wait_for_claude_completion = AsyncMock(side_effect=_wait_for_flow_cancellation)
        harness.service._send_claude_callback = AsyncMock()

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(
                    h.context,
                    backend="claude",
                    force_reset=True,
                    claude_login_method="console",
                ),
            ),
            ScenarioStep(
                "submit_malformed_callback",
                lambda h: h.service.submit_code(h.context, "not-a-valid-callback", backend_hint="claude"),
            ),
        )

        flow = harness.flow("claude")
        self.addAsyncCleanup(harness.service._terminate_flow, flow)
        harness.service._send_claude_callback.assert_not_awaited()
        ScenarioExpect.step_history(runner, ["start_setup", "submit_malformed_callback"])
        ScenarioExpect.text_contains(harness, "authorizationCode#state")
        self.assertIn("C1:claude", harness.service._flows)
        self.assertFalse(flow.native_closing)
        flow.native_lease.assert_owned("claude")

    async def test_concurrent_setup_flows_route_replies_to_the_matching_backend(self):
        """Scenario: AUTH-SETUP-205"""
        harness = AuthSetupScenarioHarness()
        fake_client = SimpleNamespace(disconnect=AsyncMock())
        completion_released = asyncio.Event()
        callback_payloads = []
        runner = ScenarioRunner(harness)

        harness.service._start_claude_control_flow = AsyncMock(
            return_value=(fake_client, "https://platform.claude.com/oauth/code/callback", None)
        )
        harness.service._resolve_opencode_provider = AsyncMock(return_value="opencode")
        harness.service._install_opencode_api_key = AsyncMock()
        harness.service._refresh_backend_runtime = AsyncMock()
        harness.service._clear_backend_sessions_for_context = AsyncMock()

        async def fake_control_request(client, request, timeout=900.0):
            self.assertIs(client, fake_client)
            if request["subtype"] == "claude_oauth_wait_for_completion":
                await completion_released.wait()
                return {}
            raise AssertionError(f"unexpected control request: {request}")

        async def fake_send_callback(client, authorization_code, state):
            self.assertIs(client, fake_client)
            callback_payloads.append((authorization_code, state))
            completion_released.set()

        harness.service._send_claude_control_request = AsyncMock(side_effect=fake_control_request)
        harness.service._send_claude_callback = AsyncMock(side_effect=fake_send_callback)
        harness.service._verify_login = AsyncMock(return_value=(True, '{"loggedIn": true}'))

        await runner.run(
            ScenarioStep(
                "start_claude_setup",
                lambda h: h.service.start_setup(
                    h.context,
                    backend="claude",
                    force_reset=True,
                    claude_login_method="console",
                ),
            ),
            ScenarioStep(
                "start_opencode_setup",
                lambda h: h.service.start_setup(h.context, backend="opencode", force_reset=True),
            ),
        )

        consumed_callback = await harness.service.maybe_consume_setup_reply(harness.context, "auth-code#oauth-state")
        self.assertTrue(consumed_callback)
        self.assertEqual(callback_payloads, [("auth-code", "oauth-state")])
        self.assertTrue(harness.flow("opencode").awaiting_code)
        self.assertIn("C1:claude", harness.service._flows)

        consumed_credential = await harness.service.maybe_consume_setup_reply(
            harness.context,
            "oc_live_Abcdef1234567890",
        )
        self.assertTrue(consumed_credential)

        await harness.flow("claude").waiter_task

        harness.service._install_opencode_api_key.assert_awaited_once_with("opencode", "oc_live_Abcdef1234567890")
        harness.service._clear_backend_sessions_for_context.assert_any_await("opencode", harness.context)
        ScenarioExpect.step_history(runner, ["start_claude_setup", "start_opencode_setup"])
        ScenarioExpect.text_contains(harness, "starting claude", index=0)
        ScenarioExpect.text_contains(harness, "starting opencode", index=2)
        ScenarioExpect.text_contains(harness, "submitted")
        ScenarioExpect.text_contains(harness, "opencode login is active again")
        ScenarioExpect.text_contains(harness, "claude login is active again")
        ScenarioExpect.flow_missing(harness, "C1:claude")
        ScenarioExpect.flow_missing(harness, "C1:opencode")

    async def test_claude_timeout_emits_recoverable_terminal_state(self):
        """Scenario: AUTH-SETUP-203"""
        harness = AuthSetupScenarioHarness()
        fake_client = SimpleNamespace(disconnect=AsyncMock())
        runner = ScenarioRunner(harness)
        completion_started = asyncio.Event()
        release_completion = asyncio.Event()

        harness.service.setup_timeout_seconds = 0.01
        harness.service._start_claude_control_flow = AsyncMock(
            return_value=(fake_client, "https://platform.claude.com/oauth/code/callback", None)
        )

        async def fake_control_request(client, request, timeout=900.0):
            self.assertIs(client, fake_client)
            if request["subtype"] == "claude_oauth_wait_for_completion":
                completion_started.set()
                await release_completion.wait()
                return {}
            raise AssertionError(f"unexpected control request: {request}")

        harness.service._send_claude_control_request = AsyncMock(side_effect=fake_control_request)
        harness.service._disconnect_claude_client = AsyncMock()

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(
                    h.context,
                    backend="claude",
                    force_reset=True,
                    claude_login_method="console",
                ),
            ),
        )

        flow = harness.flow("claude")
        await completion_started.wait()
        await flow.waiter_task

        ScenarioExpect.step_history(runner, ["start_setup"])
        ScenarioExpect.text_contains(harness, "timed out")
        ScenarioExpect.button_callback_contains(harness, "auth_setup:claude")
        ScenarioExpect.flow_missing(harness, "C1:claude")
        harness.service._disconnect_claude_client.assert_awaited_once_with(fake_client, strict=True)

    async def test_opencode_direct_key_scenario_installs_key_and_refreshes_runtime(self):
        """Scenario: AUTH-SETUP-003"""
        harness = AuthSetupScenarioHarness()
        runner = ScenarioRunner(harness)
        harness.service._resolve_opencode_provider = AsyncMock(return_value="opencode")
        harness.service._install_opencode_api_key = AsyncMock()
        harness.service._refresh_backend_runtime = AsyncMock()
        harness.service._clear_backend_sessions_for_context = AsyncMock()

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(h.context, backend="opencode", force_reset=True),
            ),
        )
        flow = harness.flow("opencode")
        self.assertTrue(flow.awaiting_code)
        self.assertEqual(flow.url, "https://opencode.ai/auth")

        await runner.run(
            ScenarioStep(
                "submit_direct_credential",
                lambda h: h.service.maybe_consume_setup_reply(
                    h.context,
                    "oc_live_Abcdef1234567890",
                ),
            ),
        )

        harness.service._install_opencode_api_key.assert_awaited_once_with("opencode", "oc_live_Abcdef1234567890")
        harness.service._refresh_backend_runtime.assert_awaited_once_with("opencode")
        harness.service._clear_backend_sessions_for_context.assert_awaited_once_with("opencode", harness.context)
        ScenarioExpect.step_history(runner, ["start_setup", "submit_direct_credential"])
        ScenarioExpect.text_contains(harness, "starting opencode", index=0)
        ScenarioExpect.text_contains(harness, "https://opencode.ai/auth", index=1)
        ScenarioExpect.text_contains(harness, "opencode login is active again")
        ScenarioExpect.flow_missing(harness, "C1:opencode")

    async def test_opencode_invalid_reply_keeps_flow_recoverable_until_valid_retry(self):
        """Scenario: AUTH-SETUP-104"""
        harness = AuthSetupScenarioHarness()
        runner = ScenarioRunner(harness)
        harness.service._resolve_opencode_provider = AsyncMock(return_value="opencode")
        harness.service._install_opencode_api_key = AsyncMock()
        harness.service._refresh_backend_runtime = AsyncMock()
        harness.service._clear_backend_sessions_for_context = AsyncMock()

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(h.context, backend="opencode", force_reset=True),
            ),
        )

        flow = harness.flow("opencode")
        before_count = len(harness.rendered_texts())
        consumed_invalid = await harness.service.maybe_consume_setup_reply(harness.context, "--------------------")
        self.assertFalse(consumed_invalid)
        self.assertTrue(flow.awaiting_code)
        self.assertEqual(len(harness.rendered_texts()), before_count)
        harness.service._install_opencode_api_key.assert_not_awaited()

        await runner.run(
            ScenarioStep(
                "submit_valid_retry",
                lambda h: h.service.maybe_consume_setup_reply(
                    h.context,
                    "oc_live_Abcdef1234567890",
                ),
            ),
        )

        harness.service._install_opencode_api_key.assert_awaited_once_with("opencode", "oc_live_Abcdef1234567890")
        harness.service._refresh_backend_runtime.assert_awaited_once_with("opencode")
        harness.service._clear_backend_sessions_for_context.assert_awaited_once_with("opencode", harness.context)
        ScenarioExpect.step_history(runner, ["start_setup", "submit_valid_retry"])
        ScenarioExpect.text_contains(harness, "opencode login is active again")
        ScenarioExpect.flow_missing(harness, "C1:opencode")

    async def test_successful_setup_refreshes_runtime_before_the_next_turn(self):
        """Scenario: AUTH-SETUP-204"""
        harness = AuthSetupScenarioHarness()
        runtime = _FakeNextTurnRuntime()
        runner = ScenarioRunner(harness)

        async def renew(_runtime_config, **_kwargs):
            await runtime.refresh()

        # The new credential reaches the runtime by renewal: the next turn
        # starts a generation that loaded it.
        agent = SimpleNamespace(
            clear_sessions=AsyncMock(side_effect=runtime.clear_sessions),
            renew_runtime=AsyncMock(side_effect=renew),
        )
        harness.controller.agent_service.agents["opencode"] = agent
        harness.service._resolve_opencode_provider = AsyncMock(return_value="opencode")
        harness.service._install_opencode_api_key = AsyncMock()
        harness.service._load_backend_runtime_config = Mock(return_value=SimpleNamespace(enabled=True))

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(h.context, backend="opencode", force_reset=True),
            ),
            ScenarioStep(
                "submit_direct_credential",
                lambda h: h.service.maybe_consume_setup_reply(
                    h.context,
                    "oc_live_Abcdef1234567890",
                ),
            ),
            ScenarioStep(
                "next_turn_after_success",
                lambda h: runtime.run_turn(h.context.channel_id),
            ),
        )

        harness.service._install_opencode_api_key.assert_awaited_once_with("opencode", "oc_live_Abcdef1234567890")
        agent.renew_runtime.assert_awaited_once()
        ScenarioExpect.step_history(runner, ["start_setup", "submit_direct_credential", "next_turn_after_success"])
        ScenarioExpect.text_contains(harness, "opencode login is active again")
        ScenarioExpect.flow_missing(harness, "C1:opencode")

    async def test_timed_out_flow_allows_clean_restart_without_stale_state(self):
        """Scenario: AUTH-SETUP-206"""
        harness = AuthSetupScenarioHarness()
        first_client = object()
        second_client = object()
        first_started = asyncio.Event()
        first_release = asyncio.Event()
        second_started = asyncio.Event()
        second_release = asyncio.Event()
        runner = ScenarioRunner(harness)

        harness.service.setup_timeout_seconds = 0.01
        harness.service._start_claude_control_flow = AsyncMock(
            side_effect=[
                (first_client, "https://platform.claude.com/oauth/code/callback?attempt=1", None),
                (second_client, "https://platform.claude.com/oauth/code/callback?attempt=2", None),
            ]
        )

        async def fake_control_request(client, request, timeout=900.0):
            if request["subtype"] != "claude_oauth_wait_for_completion":
                raise AssertionError(f"unexpected control request: {request}")
            if client is first_client:
                first_started.set()
                await first_release.wait()
                return {}
            if client is second_client:
                second_started.set()
                await second_release.wait()
                return {}
            raise AssertionError(f"unexpected client: {client!r}")

        harness.service._send_claude_control_request = AsyncMock(side_effect=fake_control_request)
        harness.service._disconnect_claude_client = AsyncMock()
        harness.service._verify_login = AsyncMock(return_value=(True, '{"loggedIn": true}'))
        harness.service._refresh_backend_runtime = AsyncMock()

        await runner.run(
            ScenarioStep(
                "start_first_setup",
                lambda h: h.service.start_setup(
                    h.context,
                    backend="claude",
                    force_reset=True,
                    claude_login_method="console",
                ),
            ),
        )

        first_flow = harness.flow("claude")
        await first_started.wait()
        await first_flow.waiter_task
        ScenarioExpect.flow_missing(harness, "C1:claude")

        await runner.run(
            ScenarioStep(
                "start_second_setup",
                lambda h: h.service.start_setup(
                    h.context,
                    backend="claude",
                    force_reset=True,
                    claude_login_method="console",
                ),
            ),
        )

        second_flow = harness.flow("claude")
        await second_started.wait()
        self.assertIsNot(first_flow, second_flow)
        self.assertIs(second_flow.claude_client, second_client)
        self.assertTrue(second_flow.login_prompt_sent)
        self.assertEqual(harness.service._start_claude_control_flow.await_count, 2)
        ScenarioExpect.step_history(runner, ["start_first_setup", "start_second_setup"])
        ScenarioExpect.text_contains(harness, "attempt=1")
        ScenarioExpect.text_contains(harness, "timed out")
        ScenarioExpect.text_contains(harness, "attempt=2")
        await harness.service._terminate_flow(second_flow)

    async def test_failed_codex_setup_does_not_leave_stale_runtime_for_next_attempt(self):
        """Scenario: AUTH-SETUP-207"""
        harness = AuthSetupScenarioHarness()
        first_process = FakeProcess()
        second_process = FakeProcess()
        runner = ScenarioRunner(harness)
        harness.service._start_codex_process = AsyncMock(side_effect=[first_process, second_process])
        harness.service._read_codex_output = AsyncMock(return_value=None)
        harness.service._verify_login = AsyncMock(side_effect=[(False, "not logged in"), (True, "Logged in using ChatGPT")])
        harness.service._refresh_backend_runtime = AsyncMock()

        await runner.run(
            ScenarioStep(
                "start_first_setup",
                lambda h: h.service.start_setup(h.context, backend="codex", force_reset=True),
            ),
            ScenarioStep(
                "emit_first_device_url",
                lambda h: h.service._handle_process_text(
                    h.context,
                    "codex",
                    "Open this URL to authenticate: https://auth.openai.com/codex/device?attempt=1",
                ),
            ),
        )

        first_flow = harness.flow("codex")
        first_process.finish(0)
        await first_flow.waiter_task
        ScenarioExpect.flow_missing(harness, "C1:codex")
        harness.service._refresh_backend_runtime.assert_not_awaited()

        await runner.run(
            ScenarioStep(
                "start_second_setup",
                lambda h: h.service.start_setup(h.context, backend="codex", force_reset=True),
            ),
            ScenarioStep(
                "emit_second_device_url",
                lambda h: h.service._handle_process_text(
                    h.context,
                    "codex",
                    "Open this URL to authenticate: https://auth.openai.com/codex/device?attempt=2",
                ),
            ),
        )

        second_flow = harness.flow("codex")
        second_process.finish(0)
        await second_flow.waiter_task

        harness.service._refresh_backend_runtime.assert_awaited_once_with("codex")
        ScenarioExpect.step_history(
            runner,
            ["start_first_setup", "emit_first_device_url", "start_second_setup", "emit_second_device_url"],
        )
        ScenarioExpect.text_contains(harness, "not logged in")
        ScenarioExpect.text_contains(harness, "codex login is active again")
        ScenarioExpect.flow_missing(harness, "C1:codex")

    async def test_opencode_waiting_key_scenario_ignores_plain_chat(self):
        """Scenario: AUTH-SETUP-101"""
        harness = AuthSetupScenarioHarness()
        runner = ScenarioRunner(harness)
        harness.service._resolve_opencode_provider = AsyncMock(return_value="opencode")
        harness.service._install_opencode_api_key = AsyncMock()
        harness.service._refresh_backend_runtime = AsyncMock()
        harness.service._clear_backend_sessions_for_context = AsyncMock()

        await runner.run(
            ScenarioStep(
                "start_setup",
                lambda h: h.service.start_setup(h.context, backend="opencode", force_reset=True),
            ),
        )
        flow = harness.flow("opencode")
        self.assertTrue(flow.awaiting_code)
        before_count = len(harness.rendered_texts())

        consumed = await harness.service.maybe_consume_setup_reply(harness.context, "hello world")

        self.assertFalse(consumed)
        self.assertTrue(flow.awaiting_code)
        self.assertEqual(len(harness.rendered_texts()), before_count)
        harness.service._install_opencode_api_key.assert_not_awaited()
        ScenarioExpect.step_history(runner, ["start_setup"])


class CodexRelayRoundTripScenarioTests(unittest.IsolatedAsyncioTestCase):
    """Scenario: AUTH-SETUP-110.

    Closed loop for the reported regression: a relay user completes the
    OAuth transition (Settings web flow success hook), reloads Settings,
    saves API-key auth exactly the way the React form does (explicit
    ``base_url`` from the reloaded state), and the on-disk launch config
    the next ``codex app-server`` reads must point back at the relay —
    not at ``api.openai.com`` with a relay key (the 401 trap).

    Runs against BOTH relay shapes a real install can be in: a
    hand-rolled ``[model_providers.OpenAI]`` section, and the
    ``openai-managed`` provider the Settings API-key save itself creates
    (the OAuth cleanup deletes the managed section outright, which is
    why recovery rides the explicit ``oauth_relay_marker``).
    """

    def _seed_hand_rolled_relay(self) -> None:
        # The file credential store pin comes from the API-key save
        # that configured the relay (or codex's own login) and survives
        # the OAuth transition — the marker gate requires it.
        (self.home / ".codex" / "config.toml").write_text(
            "\n".join(
                [
                    'model_provider = "OpenAI"',
                    'cli_auth_credentials_store = "file"',
                    "",
                    "[model_providers.OpenAI]",
                    'name = "OpenAI"',
                    'base_url = "https://relay.example/v1"',
                    'wire_api = "responses"',
                ]
            ),
            encoding="utf-8",
        )

    def _seed_managed_relay(self) -> None:
        # The shape ``apply_codex_auth(api_key, base_url=...)`` writes:
        # pointer at our managed section. The OAuth pass later deletes
        # the whole section, leaving no on-disk relay evidence at all.
        (self.home / ".codex" / "config.toml").write_text(
            "\n".join(
                [
                    'model_provider = "openai-managed"',
                    'cli_auth_credentials_store = "file"',
                    "",
                    "[model_providers.openai-managed]",
                    'name = "OpenAI"',
                    'wire_api = "responses"',
                    'requires_openai_auth = true',
                    'base_url = "https://relay.example/v1"',
                    "supports_websockets = false",
                ]
            ),
            encoding="utf-8",
        )

    def setUp(self) -> None:
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        self.home = Path(state_dir.name)
        codex_home = self.home / ".codex"
        codex_home.mkdir(parents=True)
        # AVIBE_HOME isolation: the V2Config writes in this scenario go
        # through the cross-process config transaction, which resolves
        # config.json from AVIBE_HOME — keep them on the test's temp dir.
        self._codex_home_env = patch.dict(
            os.environ,
            {"CODEX_HOME": str(codex_home), "AVIBE_HOME": str(self.home)},
        )
        self._codex_home_env.start()
        self.addCleanup(self._codex_home_env.stop)

        # Seed the pre-OAuth state: API-key auth against a relay. The
        # token blob makes the post-OAuth state carry live OAuth
        # credentials — the marker gate requires them.
        (codex_home / "auth.json").write_text(
            json.dumps(
                {
                    "auth_mode": "apikey",
                    "OPENAI_API_KEY": "sk-relay",
                    "tokens": {"id_token": "seed"},
                }
            ),
            encoding="utf-8",
        )
        self._seed_hand_rolled_relay()

        self.harness = AuthSetupScenarioHarness()
        self.codex_cfg = SimpleNamespace(
            auth_mode="api_key",
            api_key="sk-relay",
            base_url=None,
            oauth_relay_marker=None,
        )
        self.harness.controller.config.agents.codex = self.codex_cfg
        self.harness.controller.config.save = lambda: None
        # Seed the real (isolated) config with the api_key pre-state: the
        # transaction computes its needs/marker decisions from the
        # lock-fresh file, so the transition must be warranted on disk.
        from config.v2_config import V2Config

        real_cfg = V2Config.default()
        real_cfg.agents.codex.auth_mode = "api_key"
        real_cfg.agents.codex.api_key = "sk-relay"
        save_direct_auth_config(real_cfg)

    def _api_module(self):
        from vibe import api as vibe_api

        return vibe_api

    def _reload_settings(self, api) -> None:
        with patch.object(api, "load_config", lambda: self.harness.controller.config):
            self._settings_state = api.get_codex_auth()

    def _save_api_key(self, api, base_url: str) -> dict:
        with (
            patch.object(api, "load_config", lambda: self.harness.controller.config),
            patch.object(api, "restart_backend", lambda name, **kwargs: {"ok": True}),
        ):
            return api.save_codex_auth(
                {
                    "auth_mode": "api_key",
                    "api_key": "sk-relay-2",
                    "base_url": base_url,
                }
            )

    async def _run_round_trip(self, runner, api) -> None:
        # Step 1 — OAuth transition: the web flow's success hook runs the
        # real persistence path (relay identity capture → pointer clear /
        # managed-section drop → V2Config marker write), exactly as after
        # a Settings "Sign in" completes.
        await runner.run(
            ScenarioStep(
                "oauth_transition",
                lambda h: h.service._invoke_post_web_success_hook("codex"),
            ),
        )

        toml = (self.home / ".codex" / "config.toml").read_text(encoding="utf-8")
        top_level_pointer = [
            line for line in toml.splitlines() if line.startswith("model_provider")
        ]
        self.assertEqual(top_level_pointer, [])
        self.assertEqual(self.codex_cfg.auth_mode, "oauth")
        self.assertEqual(
            self.codex_cfg.oauth_relay_marker,
            {"provider_id": self._expected_provider_id, "base_url": "https://relay.example/v1"},
        )

        # Step 2 — Settings reload: the Settings page refetches auth
        # state to pre-populate the form (marker-backed while the disk
        # chain is empty).
        await runner.run(
            ScenarioStep(
                "settings_reload",
                lambda h: self._reload_settings(api),
            )
        )
        state = self._settings_state
        self.assertTrue(state["ok"])
        self.assertEqual(state["base_url"], "https://relay.example/v1")

        # Step 3 — API-key save the way the React form sends it: the
        # Base URL input carries the reloaded value, so the payload
        # includes it explicitly (null here would mean "clear").
        await runner.run(
            ScenarioStep(
                "api_key_save",
                lambda h: self._save_api_key(api, state["base_url"]),
            )
        )

        # Step 4 — launch config: the next ``codex app-server`` process
        # reads these files. The captured provider identity is restored:
        # the hand-rolled section keeps its own settings and the pointer;
        # the managed shape rebuilds the managed provider. Either way
        # the relay URL survives, and the one-shot marker is consumed.
        toml = (self.home / ".codex" / "config.toml").read_text(encoding="utf-8")
        auth = json.loads((self.home / ".codex" / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(auth["OPENAI_API_KEY"], "sk-relay-2")
        self.assertEqual(auth["auth_mode"], "apikey")
        if self._expected_provider_id == "openai-managed":
            self.assertIn('model_provider = "openai-managed"', toml)
            self.assertIn('base_url = "https://relay.example/v1"', toml)
            self.assertIn("supports_websockets = false", toml)
        else:
            pointer = [line for line in toml.splitlines() if line.startswith("model_provider")]
            self.assertEqual(pointer, ['model_provider = "OpenAI"'])
            self.assertIn('base_url = "https://relay.example/v1"', toml)
            # The user's provider settings survive the round trip.
            self.assertIn('wire_api = "responses"', toml)
            self.assertNotIn("[model_providers.openai-managed]", toml)
        from config.v2_config import V2Config

        self.assertIsNone(V2Config.load().agents.codex.oauth_relay_marker)

        ScenarioExpect.step_history(
            runner, ["oauth_transition", "settings_reload", "api_key_save"]
        )

    _expected_provider_id = "OpenAI"

    async def test_codex_oauth_api_key_relay_round_trip_scenario(self) -> None:
        """AUTH-SETUP-110: Codex OAuth round trip keeps the relay base URL through settings save and relaunch config."""

        runner = ScenarioRunner(self.harness)
        api = self._api_module()
        await self._run_round_trip(runner, api)

    async def test_codex_oauth_api_key_round_trip_managed_provider_shape(self) -> None:
        """Same loop starting from the Settings-created managed relay —
        the shape whose on-disk evidence the OAuth cleanup deletes."""
        self._seed_managed_relay()
        self._expected_provider_id = "openai-managed"
        self.codex_cfg.base_url = "https://relay.example/v1"
        runner = ScenarioRunner(self.harness)
        api = self._api_module()
        await self._run_round_trip(runner, api)


def test_catalog_api_key_setup_observe_then_create_closed_loop(monkeypatch, tmp_path):
    """Scenarios: AUTH-SETUP-111; AUTH-SETUP-126 source-inventory producer."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    _save_config(tmp_path)

    from core.handlers.model_hub.adapter import (
        ObservationDiscovery,
        ObservationOutcome,
        SourceObservation,
    )
    from tests.test_model_hub_api import _service

    class _CatalogAPIKeySetupHarness(SimpleNamespace):
        pass

    def make_harness(state_dir: Path) -> _CatalogAPIKeySetupHarness:
        service, store, adapter = _service(state_dir)
        return _CatalogAPIKeySetupHarness(
            service=service,
            store=store,
            adapter=adapter,
            client=app.test_client(),
            base_url="http://127.0.0.1:15131",
        )

    harness = make_harness(tmp_path / "catalog-api-key-flow")
    runner = ScenarioRunner(harness)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: harness.service)

    def read_empty_inventory(h) -> None:
        response = h.client.get("/api/models/sources", base_url=h.base_url)
        assert response.status_code == 200
        assert response.get_json()["sources"] == []

    def read_created_inventory(h) -> None:
        response = h.client.get("/api/models/sources", base_url=h.base_url)
        assert response.status_code == 200
        sources = response.get_json()["sources"]
        assert len(sources) == 1
        assert sources[0]["id"] == h.store.config.sources[0].id
        assert sources[0]["state"]["status"] in {"active", "standby"}

    def observe_catalog_pin(h) -> None:
        response = h.client.post(
            "/api/models/sources/observe",
            json={
                "vendor": "qwen",
                "key": "sk-test-auth-setup-qwen",
            },
            headers=csrf_headers(h.client, h.base_url),
            base_url=h.base_url,
        )

        assert response.status_code == 200
        observation = response.get_json()["observation"]
        assert observation["outcome"] == "observed"
        assert observation["protocol"] == "openai_chat"
        assert h.store.config.sources == []
        assert h.adapter.observed_protocol_orders == [("openai_chat",)]
        assert h.adapter.revoked == ["cred_test001"]

    def create_catalog_pin(h) -> None:
        response = h.client.post(
            "/api/models/sources",
            json={
                "kind": "api_key",
                "vendor": "qwen",
                "key": "sk-test-auth-setup-qwen",
            },
            headers=csrf_headers(h.client, h.base_url),
            base_url=h.base_url,
        )

        assert response.status_code == 201
        source = response.get_json()["source"]
        assert source["vendor"] == "qwen"
        assert source["display_name"] == "Qwen"
        assert source["protocol"] == "openai_chat"
        assert len(h.store.config.sources) == 1
        assert h.store.config.sources[0].vendor == "qwen"
        assert h.store.config.sources[0].protocol == "openai_chat"
        assert h.store.config.sources[0].credential_ref == "cred_test003"
        assert h.adapter.observed_protocol_orders == [
            ("openai_chat",),
            ("openai_chat",),
        ]
        assert h.adapter.revoked == ["cred_test001", "cred_test002"]

    def observe_auth_failure(h) -> None:
        h.adapter.observation = SourceObservation(
            outcome=ObservationOutcome.AUTHENTICATION_FAILED,
            reachable=True,
            authenticated=False,
            protocol=None,
            discovery=ObservationDiscovery.NOT_ATTEMPTED,
            models=(),
        )
        response = h.client.post(
            "/api/models/sources/observe",
            json={
                "vendor": "qwen",
                "key": "sk-test-auth-setup-qwen-invalid",
            },
            headers=csrf_headers(h.client, h.base_url),
            base_url=h.base_url,
        )

        assert response.status_code == 200
        observation = response.get_json()["observation"]
        assert observation["outcome"] == "authentication_failed"
        assert observation["authenticated"] == "rejected"
        assert len(h.store.config.sources) == 1
        assert h.adapter.observed_protocol_orders == [
            ("openai_chat",),
            ("openai_chat",),
            ("openai_chat",),
        ]
        assert h.store.config.sources[0].credential_ref == "cred_test003"
        assert h.adapter.revoked == ["cred_test001", "cred_test002", "cred_test004"]

    def create_auth_failure(h) -> None:
        response = h.client.post(
            "/api/models/sources",
            json={
                "kind": "api_key",
                "vendor": "qwen",
                "key": "sk-test-auth-setup-qwen-invalid",
            },
            headers=csrf_headers(h.client, h.base_url),
            base_url=h.base_url,
        )

        assert response.status_code == 422
        body = response.get_json()
        assert body["error"] == "discovery_failed"
        assert len(h.store.config.sources) == 1
        assert h.store.config.sources[0].vendor == "qwen"
        assert h.store.config.sources[0].protocol == "openai_chat"
        assert h.store.config.sources[0].credential_ref == "cred_test003"
        assert h.adapter.observed_protocol_orders == [
            ("openai_chat",),
            ("openai_chat",),
            ("openai_chat",),
            ("openai_chat",),
        ]
        assert h.adapter.revoked == [
            "cred_test001",
            "cred_test002",
            "cred_test004",
            "cred_test005",
        ]

    asyncio.run(
        runner.run(
            ScenarioStep("read_empty_inventory", read_empty_inventory),
            ScenarioStep("observe_catalog_pin", observe_catalog_pin),
            ScenarioStep("observation_is_not_supply", read_empty_inventory),
            ScenarioStep("create_catalog_pin", create_catalog_pin),
            ScenarioStep("read_created_inventory", read_created_inventory),
            ScenarioStep("observe_auth_failure", observe_auth_failure),
            ScenarioStep("create_auth_failure", create_auth_failure),
            ScenarioStep("failed_create_preserves_inventory", read_created_inventory),
        )
    )

    ScenarioExpect.step_history(
        runner,
        [
            "read_empty_inventory",
            "observe_catalog_pin",
            "observation_is_not_supply",
            "create_catalog_pin",
            "read_created_inventory",
            "observe_auth_failure",
            "create_auth_failure",
            "failed_create_preserves_inventory",
        ],
    )


@pytest.mark.parametrize(
    ("vendor", "protocol"),
    [(entry.id, entry.protocol) for entry in api_key_vendor_catalog() if entry.protocol in MODEL_PROTOCOLS]
    + [("custom", protocol) for protocol in MODEL_PROTOCOLS],
)
@pytest.mark.parametrize("auth_before_validation", [True, False])
@pytest.mark.parametrize("public_inventory", [False, True])
@pytest.mark.parametrize("valid_key", ["test-model-free-key", "!@#$%^&*"])
def test_api_key_setup_does_not_schedule_a_model(
    monkeypatch, tmp_path, vendor, protocol, auth_before_validation, public_inventory, valid_key,
):
    """Scenario: AUTH-SETUP-112"""
    from tests.test_model_hub_api import _service
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineStateStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    state_store = EngineStateStore(tmp_path / "engine-state")
    transport = CLIProxyEngineAdapter(supervisor=Mock(lifecycle=None, _published_release=None), state_store=state_store)
    service, store, adapter = _service(tmp_path)
    # Keep engine lifecycle simulated; exercise real credential custody, HTTP
    # observation, inventory discovery, and Source admission together.
    for method in ("provision_credential", "provision_transient_credential", "revoke_credential", "observe_source", "discover_models", "check_api_key_models"):
        monkeypatch.setattr(adapter, method, getattr(transport, method))

    async def scenario():
        requests = []
        observed_credentials = set()
        key_syntax = r"[a-z-]+" if valid_key[0].isalpha() else r"[^\w\s]+"
        paths = {
            "anthropic": "/v1/messages",
            "openai_responses": "/v1/responses",
            "openai_chat": "/v1/chat/completions",
        }
        listing_path = "/v1beta/models" if protocol == "google" else "/v1/models"
        # The Google REST collection is not part of a routing id, regardless of vendor.
        listed_id = "relay-model"

        async def upstream(request):
            body = await request.json() if request.method == "POST" else None
            requests.append((request.method, request.path, body))
            supplied_key = (
                request.headers.get("x-goog-api-key")
                if protocol == "google"
                # At this custom origin the engine sends an Anthropic key as Bearer too.
                else request.headers.get("Authorization", "").removeprefix("Bearer ")
            ) or ""
            observed_credentials.add(supplied_key)
            if not supplied_key:
                # An absent credential is not a malformed one: a public
                # inventory answers it and every protected surface refuses it.
                if not (request.method == "GET" and public_inventory):
                    return web.json_response({"code": "INVALID_API_KEY"}, status=401)
            elif not re.fullmatch(key_syntax, supplied_key):
                return web.json_response({"code": "INVALID_API_KEY"}, status=401)
            if request.method == "POST" and not auth_before_validation and "model" not in body:
                return web.json_response(
                    {"error": {"type": "invalid_request_error", "message": "model is required"}},
                    status=400,
                )
            if supplied_key != valid_key and not (request.method == "GET" and public_inventory):
                return web.json_response({"code": "INVALID_API_KEY"}, status=401)
            if request.method == "GET":
                if protocol == "google":
                    return web.json_response({"models": [{"name": "models/relay-model"}]})
                return web.json_response({"data": [{"id": "relay-model"}]})
            if "model" in body:
                return web.json_response(
                    {"error": {"type": "rate_limit_error", "message": "No available model capacity"}},
                    status=429,
                )
            return web.json_response(
                {"error": {"type": "invalid_request_error", "message": "model is required"}},
                status=400,
            )

        upstream_app = web.Application()
        if protocol == "google":
            # An unexpected generation request must be observed, not hidden by
            # a 404: explicit Google observation has only a listing witness.
            upstream_app.router.add_post("/{path:.*}", upstream)
        else:
            upstream_app.router.add_post(paths[protocol], upstream)
        upstream_app.router.add_get(listing_path, upstream)
        web_runner = web.AppRunner(upstream_app)
        await web_runner.setup()
        site = web.TCPSite(web_runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        draft = {
            "vendor": vendor,
            "protocol": protocol,
            "base_url": f"http://127.0.0.1:{port}",
            "key": valid_key,
        }
        harness = SimpleNamespace()
        runner = ScenarioRunner(harness)
        # The interface has an owner either way, so the only open question is
        # the credential -- and the model-less probe never answers it. The
        # listing does, but only while it is gated by that credential: a public
        # inventory answers whoever asks and so names no key.
        gated_inventory = not public_inventory

        async def observe(h):
            result = await service.observe_source(draft)
            observation = result["observation"]
            if gated_inventory:
                assert observation["outcome"] == "observed"
                assert observation["authenticated"] == "authenticated"
                assert observation["protocol"] == protocol
                assert observation["models"] == [listed_id]
            else:
                assert observation["outcome"] != "observed"
                assert observation["authenticated"] == "unknown"
            assert not store.config.sources

        async def confirm(h):
            if gated_inventory:
                created = (await service.create_source({"kind": "api_key", **draft}))["source"]
                assert "verification_pending" not in created
            else:
                with pytest.raises(ModelHubError):
                    await service.create_source({
                        "kind": "api_key", **draft, "accept_unavailable_inventory": True,
                    })
                before = len(requests)
                await service.create_source({"kind": "api_key", **draft, "save_unverified": True})
                # Save reuses the models witness, without a model-less POST or
                # an inference call. A public catalogue still cannot verify it.
                assert requests[before:] == [("GET", listing_path, None)] * 2
            assert len(store.config.sources) == 1
            h.source = store.config.sources[0].to_payload()
            assert h.source["protocol"] == protocol
            # Both paths end up holding the listing's inventory; only the one
            # the listing authenticated ends up without the pending marker.
            assert [model["id"] for model in h.source["models"]] == [listed_id]
            assert bool(h.source.get("verification_pending")) is not gated_inventory
            assert state_store.read_api_key(h.source["credential_ref"]) == valid_key

        async def reject_invalid_key(h):
            invalid = {**draft, "key": "invalid-test-key" if valid_key[0].isalpha() else "!!??"}
            result = await service.observe_source(invalid)
            assert result["observation"]["outcome"] != "observed"
            assert result["observation"]["authenticated"] != "authenticated"
            with pytest.raises(ModelHubError):
                await service.create_source({
                    "kind": "api_key", **invalid, "accept_unavailable_inventory": True,
                })
            assert [source.to_payload() for source in store.config.sources] == ([h.source] if h.source else [])

        try:
            await runner.run(
                ScenarioStep("observe", observe),
                ScenarioStep("confirm", confirm),
                ScenarioStep("reject_invalid_key", reject_invalid_key),
            )
            ScenarioExpect.step_history(runner, ["observe", "confirm", "reject_invalid_key"])
            assert observed_credentials == {
                valid_key,
                "invalid-test-key" if valid_key[0].isalpha() else "!!??",
                # Reading the listing as a witness also asks it with nothing at
                # all, which is what tells a gated inventory from a public one.
                "",
            }
            if protocol == "google":
                assert all((method, path, body) == ("GET", listing_path, None) for method, path, body in requests)
            else:
                assert all(
                    path == (paths[protocol] if method == "POST" else "/v1/models")
                    for method, path, _ in requests
                )
            assert all("model" not in body for _, _, body in requests if body is not None)
        finally:
            await web_runner.cleanup()

    asyncio.run(scenario())


def test_setup_key_check_names_a_rejected_key_and_replaces_it_closed_loop(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-164

    The service refuses a known-bad key at save, permits an offline pending save,
    later names its refusal, preserves it on a rejected replacement, then accepts
    the right replacement and removes the Source.
    """
    from tests.test_model_hub_api import _service
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineStateStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    state_store = EngineStateStore(tmp_path / "engine-state")
    transport = CLIProxyEngineAdapter(supervisor=Mock(lifecycle=None, _published_release=None), state_store=state_store)
    service, store, adapter = _service(tmp_path)
    # Engine lifecycle stays simulated; custody, listing and replacement are real.
    for method in (
        "provision_credential", "credential_auth_scheme", "revoke_credential",
        "revoke_api_key_credential", "discover_models", "check_api_key_models",
    ):
        monkeypatch.setattr(adapter, method, getattr(transport, method))

    right_key, wrong_key, other_wrong_key = "right-test-key", "wrong-test-key", "other-wrong-test-key"

    async def scenario():
        presented = []
        listing_available = True

        async def models(request):
            supplied = request.headers.get("Authorization", "").removeprefix("Bearer ")
            presented.append(supplied)
            if not listing_available:
                return web.Response(status=503)
            if supplied != right_key:
                return web.json_response({"error": {
                    "code": "invalid_api_key", "message": "This key cannot list models.",
                }}, status=401)
            return web.json_response({"data": [{"id": "relay-model-a"}, {"id": "relay-model-b"}]})

        upstream_app = web.Application()
        upstream_app.router.add_get("/v1/models", models)
        web_runner = web.AppRunner(upstream_app)
        await web_runner.setup()
        site = web.TCPSite(web_runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        harness = SimpleNamespace(source_id=None)
        runner = ScenarioRunner(harness)

        def stored_key(h):
            [source] = store.config.sources
            return state_store.read_api_key(source.credential_ref)

        draft = {
            "kind": "api_key", "vendor": "custom", "protocol": "openai_chat",
            "base_url": f"http://127.0.0.1:{port}", "key": wrong_key, "save_unverified": True,
        }

        async def refuse_known_wrong_key(h):
            with pytest.raises(ModelHubError) as refused:
                await service.create_source(draft)
            assert refused.value.status == 422
            assert refused.value.detail == "modelHub.errors.authentication_failed"
            assert not store.config.sources

        async def save_wrong_key(h):
            # An unavailable listing cannot reject a key; the saved Source stays
            # pending until a later check or real invocation can answer it.
            nonlocal listing_available
            listing_available = False
            try:
                created = (await service.create_source(draft))["source"]
            finally:
                listing_available = True
            h.source_id = created["id"]
            assert created["state"]["status"] == "standby"
            assert created["verification_pending"]
            assert created["models"] == []

        async def check_names_the_refusal(h):
            with pytest.raises(ModelHubError) as refused:
                await service.refresh_source(h.source_id)
            assert refused.value.code == "discovery_failed"
            assert refused.value.detail == "modelHub.errors.authentication_failed"
            assert refused.value.data == {"upstream_status": 401, "upstream_detail": "This key cannot list models."}
            assert store.config.sources[0].state.status == "error"

        async def refused_replacement_keeps_the_key(h):
            with pytest.raises(ModelHubError) as refused:
                await service.replace_credential(h.source_id, {"key": other_wrong_key})
            assert refused.value.detail == "modelHub.errors.authentication_failed"
            assert refused.value.status == 422
            assert refused.value.data == {}
            assert stored_key(h) == wrong_key

        async def right_replacement_lists_models(h):
            replaced = (await service.replace_credential(h.source_id, {"key": right_key}))["source"]
            assert [model["id"] for model in replaced["models"]] == ["relay-model-a", "relay-model-b"]
            assert replaced["state"]["status"] == "standby"
            assert "verification_pending" not in replaced
            assert stored_key(h) == right_key

        async def check_passes(h):
            refreshed = (await service.refresh_source(h.source_id))["source"]
            assert len([model for model in refreshed["models"] if not model.get("retired")]) == 2

        async def remove(h):
            try:
                await service.delete_source(h.source_id)
            except ModelHubError as guarded:
                await service.delete_source(
                    h.source_id,
                    force=True,
                    confirmed_remove_hops=guarded.data.get("would_remove_hops"),
                    confirmed_interruptions=guarded.data.get("would_interrupt"),
                )
            assert store.config.sources == []

        steps = [
            ("refuse_known_wrong_key", refuse_known_wrong_key),
            ("save_wrong_key", save_wrong_key),
            ("check_names_the_refusal", check_names_the_refusal),
            ("refused_replacement_keeps_the_key", refused_replacement_keeps_the_key),
            ("right_replacement_lists_models", right_replacement_lists_models),
            ("check_passes", check_passes),
            ("remove", remove),
        ]
        try:
            await runner.run(*(ScenarioStep(name, action) for name, action in steps))
            ScenarioExpect.step_history(runner, [name for name, _ in steps])
            assert set(presented) == {wrong_key, other_wrong_key, right_key, ""}
        finally:
            await web_runner.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (400, {"error": {"type": "invalid_request_error", "param": "model"}}),
        (401, {"error": {"code": "invalid_api_key"}}),
        (403, {"message": "Request blocked by regional policy"}),
        (429, {"error": {"type": "rate_limit_error"}}),
        (502, {"error": {"type": "upstream_error"}}),
        (200, {"ok": True}),
    ],
)
@pytest.mark.parametrize("validation_before_auth", [False, True])
@pytest.mark.parametrize("vendor", sorted(_OAUTH_OBSERVABLE_VENDORS))
@pytest.mark.parametrize("credential_valid", [True, False])
def test_hub_oauth_model_free_observation_closed_loop(
    monkeypatch, tmp_path, caplog, status, body, validation_before_auth, vendor, credential_valid,
):
    """Scenario: AUTH-SETUP-113

    Scoped to the vendors whose protocol is proved by a response, because what
    this asserts is a property of the request that proves it: no `model` field.
    A vendor bound by an engine-declared serving pin issues no such request at
    all — the completed grant is its evidence — so its closed loop is
    AUTH-SETUP-118. `_OAUTH_OBSERVABLE_VENDORS` keeps the routes apart rather
    than a list here.
    """
    from tests.test_model_hub_api import _service
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineStateStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    state_store = EngineStateStore(tmp_path / "engine-state")
    api_calls = []
    inventory_calls = []
    is_openai = vendor in {"openai", "codex"}
    protocol = "openai_responses" if is_openai else "anthropic"
    if vendor == "anthropic" and "error" in body:
        body = {"type": "error", **body}
    signing_key = "test-oauth-signature-key-with-32-bytes"
    bound_token = (
        jwt.encode({"sub": "account-test", "exp": time.time() + (3600 if credential_valid else -3600)}, signing_key)
        if is_openai
        else "sk-ant-oat01-test-valid" if credential_valid else "sk-ant-oat01-test-expired"
    )
    auth_name = "oauth-test.json"
    grant = {
        "type": "codex" if is_openai else "claude",
        "access_token": bound_token,
        "refresh_token": "test-refresh-grant",
    }
    state_store._secure_write_json(state_store.auth_dir / auth_name, grant)

    def management_request(method, path, *, query=None, payload=None, timeout=None):
        if path == "/auth-files":
            return {"files": [{
                "id": "codex-test", "auth_index": "auth-index-test",
                "name": auth_name, "provider": "codex" if is_openai else "claude",
                "id_token": {"chatgpt_account_id": "account-test"},
            }]}
        if path == "/api-call":
            assert method == "POST"
            assert payload["auth_index"] == "auth-index-test"
            assert payload["url"] == (
                "https://chatgpt.com/backend-api/codex/responses" if is_openai
                else "https://api.anthropic.com/v1/messages?beta=true"
            )
            if is_openai:
                assert payload["header"]["Chatgpt-Account-Id"] == "account-test"
            assert "model" not in json.loads(payload["data"])
            api_calls.append(payload)
            token = payload["header"]["Authorization"].removeprefix("Bearer ").replace("$TOKEN$", bound_token)
            try:
                if is_openai:
                    jwt.decode(token, options={"verify_signature": False})
                elif not re.fullmatch(r"sk-ant-oat01-[a-z-]+", token):
                    raise ValueError("Malformed opaque token")
            except (jwt.PyJWTError, ValueError):
                return {"status_code": 401, "body": '{"error":{"code":"invalid_api_key"}}'}
            if validation_before_auth and status == 400:
                return {"status_code": status, "body": json.dumps(body)}
            try:
                if is_openai:
                    jwt.decode(token, signing_key, algorithms=["HS256"])
                elif token != "sk-ant-oat01-test-valid":
                    raise ValueError("Invalid opaque token")
            except (jwt.PyJWTError, ValueError):
                return {"status_code": 401, "body": '{"error":{"code":"invalid_api_key"}}'}
            return {"status_code": status, "body": json.dumps(body)}
        if path == "/auth-files/models":
            assert query == {"name": auth_name}
            inventory_calls.append(query)
            return {"models": [{"id": "gpt-5.6"}]}
        raise AssertionError((method, path))

    client = Mock()
    client.management_request.side_effect = management_request
    supervisor = Mock(lifecycle=None, _published_release=None)
    supervisor.client.return_value = client
    transport = CLIProxyEngineAdapter(supervisor=supervisor, state_store=state_store)
    service, store, adapter = _service(tmp_path)
    # Simulate consent and engine lifecycle, but run the actual bound-credential
    # probe, evidence parser, discovery, and terminal Source materialization.
    monkeypatch.setattr(adapter, "observe_source", transport.observe_source)
    monkeypatch.setattr(adapter, "discover_models", transport.discover_models)
    harness = SimpleNamespace()
    runner = ScenarioRunner(harness)

    async def start_login(h):
        started = await service.oauth_start({"vendor": vendor, "channel": "hub"})
        h.flow_id = started["flow"]["flow_id"]
        assert not store.config.sources

    async def complete_consent(h):
        flow = adapter.flows[h.flow_id]
        h.credential_ref = state_store.bind_oauth_credential(flow.source_id, vendor, auth_name)
        grant["prefix"] = state_store.credential_metadata(h.credential_ref)["prefix"]
        state_store._secure_write_json(state_store.auth_dir / auth_name, grant)
        adapter.flows[h.flow_id] = replace(flow, state="success", credential_ref=h.credential_ref)

    async def materialize_source(h):
        terminal = await service.oauth_status(h.flow_id)
        source = terminal["source"]
        assert terminal["flow"]["state"] == "success"
        assert source["protocol"] == protocol
        assert source["supply_channel"] == "hub"
        assert source["credential_ref"] == h.credential_ref
        assert source["verification_pending"]
        # A request-level access-token rejection is not refresh-grant evidence.
        # Retain the completed OAuth grant as unverified and use best-effort
        # inventory; neither a 401 nor a schema response proves it unusable.
        assert source["state"]["status"] == "standby"
        assert [model["id"] for model in source["models"]] == ["gpt-5.6"]
        assert service.list_sources() == [source]
        assert all(
            grant[key] not in json.dumps(terminal)
            for key in ("access_token", "refresh_token")
        )
        assert (await service.oauth_status(h.flow_id))["source"] == source
        assert adapter.revoked == []
        assert len(api_calls) == 1
        assert api_calls[0]["header"]["Authorization"] == "Bearer $TOKEN$"
        assert len(inventory_calls) == 1
        assert json.loads((state_store.auth_dir / auth_name).read_text()) == grant
        assert all(secret not in caplog.text for secret in grant.values())

    asyncio.run(runner.run(
        ScenarioStep("start_login", start_login),
        ScenarioStep("complete_consent", complete_consent),
        ScenarioStep("materialize_source", materialize_source),
    ))
    ScenarioExpect.step_history(runner, ["start_login", "complete_consent", "materialize_source"])


def test_hub_oauth_loopback_callback_signs_in_without_a_paste(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-165

    A browser on the Avibe machine signs in. The provider redirects it to the
    loopback callback, where the engine's forwarder (started because Avibe asks
    for every sign-in as a Web-UI one) hands the grant to the engine. Avibe never
    receives a paste: its status poll alone sees the sign-in and materializes the
    subscription Source, which is what lets the dialog fold the paste field.
    """
    from tests.test_model_hub_api import _service
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineStateStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    state_store = EngineStateStore(tmp_path / "engine-state")
    auth_name = "codex-account-loopback.json"
    engine = SimpleNamespace(files=[], posted=[], fields=[], start_queries=[], signed_in=False)

    def management_request(method, path, *, query=None, payload=None):
        if path == "/auth-files":
            return {"files": list(engine.files)}
        if path == "/codex-auth-url":
            engine.start_queries.append(dict(query or {}))
            return {
                "state": "loopback-state",
                "url": "https://auth.openai.com/oauth/authorize?redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback&state=loopback-state",
            }
        if path == "/get-auth-status":
            assert query == {"state": "loopback-state"}
            return {"status": "ok" if engine.signed_in else "wait"}
        if path == "/oauth-callback":
            engine.posted.append(dict(payload))
            return {"status": "ok"}
        if (method, path) == ("PATCH", "/auth-files/fields"):
            engine.fields.append(dict(payload))
            return {"status": "ok"}
        raise AssertionError((method, path))

    def forwarder_delivers_the_redirect():
        # What the engine does once its loopback forwarder receives the browser's
        # redirect: exchange the code and save the grant as an auth file.
        state_store._secure_write_json(
            state_store.auth_dir / auth_name,
            {"type": "codex", "access_token": "test-access", "refresh_token": "test-refresh"},
        )
        engine.files.append({
            "id": auth_name, "auth_index": "auth-index-loopback", "name": auth_name, "provider": "codex",
            "account": "user@example.test", "id_token": {"chatgpt_account_id": "account-test"},
        })
        engine.signed_in = True

    client = Mock()
    client.management_request.side_effect = management_request
    supervisor = Mock(lifecycle=None, _published_release=None)
    supervisor.client.return_value = client
    transport = CLIProxyEngineAdapter(supervisor=supervisor, state_store=state_store)
    service, store, adapter = _service(tmp_path)
    for method in ("start_oauth", "oauth_status", "submit_oauth", "cancel_oauth"):
        monkeypatch.setattr(adapter, method, getattr(transport, method))
    submitted = Mock(side_effect=AssertionError("a loopback sign-in needs no paste"))
    monkeypatch.setattr(service, "oauth_submit", submitted)
    harness = SimpleNamespace()
    runner = ScenarioRunner(harness)

    async def start_login(h):
        started = await service.oauth_start({"vendor": "openai", "channel": "hub"})
        h.flow_id = started["flow"]["flow_id"]
        h.source_id = started["flow"]["source_id"]
        presentation = started["flow"]["presentation"]
        assert presentation["expects"] == "paste_callback_url"
        # The redirect the dialog reads to know the callback can come back by itself.
        assert "redirect_uri=http%3A%2F%2Flocalhost%3A1455" in presentation["auth_url"]
        assert engine.start_queries == [{"is_webui": "true"}]
        assert (await service.oauth_status(h.flow_id))["flow"]["state"] == "awaiting_action"

    async def browser_signs_in_on_this_machine(h):
        forwarder_delivers_the_redirect()

    async def poll_materializes_source(h):
        terminal = await service.oauth_status(h.flow_id)
        assert terminal["flow"]["state"] == "success"
        source = terminal["source"]
        assert source["id"] == h.source_id
        assert (source["vendor"], source["kind"], source["supply_channel"]) == ("openai", "subscription", "hub")
        assert source["credential_ref"] == state_store.oauth_credential_ref(auth_name)
        assert [listed["id"] for listed in service.list_sources()] == [h.source_id]
        # Nothing reached the engine through Avibe: no paste, no callback post.
        assert engine.posted == []
        submitted.assert_not_called()

    steps = [
        ("start_login", start_login),
        ("browser_signs_in_on_this_machine", browser_signs_in_on_this_machine),
        ("poll_materializes_source", poll_materializes_source),
    ]
    asyncio.run(runner.run(*(ScenarioStep(name, action) for name, action in steps)))
    ScenarioExpect.step_history(runner, [name for name, _ in steps])


@pytest.mark.parametrize("offers_models", [True, False], ids=["offers_models", "offers_no_model"])
def test_hub_sign_in_beside_a_broken_record_refuses_its_account_and_takes_another(monkeypatch, tmp_path, offers_models):
    """Scenario: AUTH-SETUP-958, a new Source beside the broken one, which may not even be projected."""
    _broken_hub_credential_scenario(monkeypatch, tmp_path, ending=None, offers_models=offers_models)


@pytest.mark.parametrize("saved", [True, False], ids=["saved", "cannot_be_saved"])
def test_hub_reauth_over_a_broken_credential_record_reaches_an_honest_terminal(monkeypatch, tmp_path, saved):
    """Scenario: AUTH-SETUP-958, the owner of the broken record signs in again."""
    _broken_hub_credential_scenario(monkeypatch, tmp_path, ending="saved" if saved else "cannot_be_saved")


def _broken_hub_credential_scenario(monkeypatch, tmp_path, *, ending, offers_models=True):
    """Both AUTH-SETUP-958 tests.

    The stored record of one subscription has broken contents; another subscription
    is intact. The broken one's account cannot be taken by a new Source, while any
    other account can sign in. Its owner signs in to it again with the same account, so the engine rewrites the
    same grant file. A saved replacement retires the broken record. One that cannot
    be saved leaves the Source, the broken record and the grant file as they were.
    """
    from config.v2_config import ModelHubModelConfig, ModelHubSourceConfig, ModelHubSourceStateConfig
    from core.handlers.model_hub.service import ModelHubError
    from tests.test_model_hub_api import _refresh_fixture_routes, _service
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineCredentialStorageError, EngineStateStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    state_store = EngineStateStore(tmp_path / "engine-state")
    saved = ending == "saved"
    grants = {"src_brokenplan1": "codex-alice.json", "src_intactplan1": "codex-bob.json"}
    accounts = [*grants.values(), "codex-carol.json"]
    engine = SimpleNamespace(states=0, signed_in=set(), revision={}, deleted=[])

    def grant_file(name):
        return state_store.auth_dir / name

    def management_request(method, path, *, query=None, payload=None, **_kwargs):
        if (method, path) == ("GET", "/auth-files"):
            return {"files": [
                {
                    "id": name, "auth_index": f"index-{name}", "name": name, "provider": "codex",
                    "account": f"{name}@example.test", "id_token": {"chatgpt_account_id": f"account-{name}"},
                    "last_refresh": engine.revision.get(name, 0),
                }
                for name in accounts if grant_file(name).exists()
            ]}
        if path == "/codex-auth-url":
            engine.states += 1
            state = f"browser-state-{engine.states}"
            return {"state": state, "url": f"https://auth.openai.com/oauth/authorize?state={state}"}
        if path == "/get-auth-status":
            return {"status": "ok" if query["state"] in engine.signed_in else "wait"}
        if (method, path) == ("PATCH", "/auth-files/fields"):
            current = json.loads(grant_file(payload["name"]).read_text())
            state_store._secure_write_json(grant_file(payload["name"]), {**current, "prefix": payload["prefix"]})
            return {"status": "ok"}
        if (method, path) == ("DELETE", "/auth-files"):
            engine.deleted.append(query["name"])
            return {"status": "ok"}
        raise AssertionError((method, path))

    def signs_in(name):
        # CLIProxyAPI saves a repeated login over the account's file and keeps its other fields.
        engine.revision[name] = engine.revision.get(name, 0) + 1
        current = json.loads(grant_file(name).read_text()) if grant_file(name).exists() else {"type": "codex"}
        state_store._secure_write_json(grant_file(name), {**current, "access_token": f"test-{engine.revision[name]}"})
        engine.signed_in.add(f"browser-state-{engine.states}")

    client = Mock()
    client.management_request.side_effect = management_request
    supervisor = Mock(lifecycle=None, _published_release=None)
    supervisor.client.return_value = client
    supervisor.with_engine_excluded.side_effect = lambda operation: operation(client)
    transport = CLIProxyEngineAdapter(supervisor=supervisor, state_store=state_store)
    service, store, adapter = _service(tmp_path)
    for method in (
        "start_oauth", "oauth_status", "submit_oauth", "cancel_oauth", "revoke_credential",
        "cleanup_orphaned_oauth_material",
    ):
        monkeypatch.setattr(adapter, method, getattr(transport, method))
    refused = set()

    async def sync_sources(bindings):
        if any(binding.credential_ref in refused for binding in bindings):
            raise EngineCredentialStorageError("credential_storage_unavailable")
        await asyncio.to_thread(state_store.sync_sources, bindings)

    monkeypatch.setattr(adapter, "sync_sources", sync_sources)
    refs = {}
    for source_id, name in grants.items():
        refs[source_id] = state_store.bind_oauth_credential(source_id, "openai", name)
        state_store.write_oauth_auth_file(name, {
            "type": "codex", "prefix": state_store.credential_metadata(refs[source_id])["prefix"],
        })
        store.config.sources.append(ModelHubSourceConfig(
            id=source_id, kind="subscription", vendor="openai", display_name=name, protocol="openai_responses",
            supply_channel="hub", billing="monthly", state=ModelHubSourceStateConfig(status="standby"),
            models=(
                [ModelHubModelConfig(id="gpt-5.6-sol", provenance="discovered")]
                if offers_models or source_id != "src_brokenplan1" else []
            ),
            credential_ref=refs[source_id],
        ))
    _refresh_fixture_routes(store.config)
    asyncio.run(service._sync_sources(store.config))
    assert (state_store.get_source("src_brokenplan1") is not None) is offers_models
    broken = state_store.root / "credentials" / f"{refs['src_brokenplan1']}.json"
    intact = state_store.root / "credentials" / f"{refs['src_intactplan1']}.json"
    untouched = intact.read_bytes(), grant_file("codex-bob.json").read_bytes()
    broken.write_text("{not-json")
    runner = ScenarioRunner(SimpleNamespace())

    async def account_of_the_broken_record_is_still_taken(h):
        started = await service.oauth_start({"vendor": "openai", "channel": "hub"})
        signs_in("codex-alice.json")
        flow = (await service.oauth_status(started["flow"]["flow_id"]))["flow"]
        assert (flow["state"], flow["error_key"]) == ("failed", "models.oauth.account_already_added")
        assert [source.id for source in store.config.sources] == list(grants)
        assert broken.exists() and grant_file("codex-alice.json").exists()

    async def another_account_signs_in(h):
        started = await service.oauth_start({"vendor": "openai", "channel": "hub"})
        signs_in("codex-carol.json")
        terminal = await service.oauth_status(started["flow"]["flow_id"])
        assert terminal["flow"]["state"] == "success"
        assert terminal["source"]["credential_ref"] == state_store.oauth_credential_ref("codex-carol.json")
        assert [source.id for source in store.config.sources][:2] == list(grants)
        assert broken.read_text() == "{not-json"

    async def owner_signs_in_again(h):
        started = await service.reauth_source("src_brokenplan1", {"acknowledge_irreversible": True})
        h.flow_id = started["flow"]["flow_id"]
        signs_in("codex-alice.json")

    async def terminal_is_honest(h):
        if not saved:
            bind = state_store.bind_oauth_credential

            def bind_unsavable(*args):
                refused.add(bind(*args))
                return bind(*args)

            monkeypatch.setattr(state_store, "bind_oauth_credential", bind_unsavable)
            with pytest.raises(ModelHubError):
                await service.oauth_status(h.flow_id)
            assert store.config.sources[0].credential_ref == refs["src_brokenplan1"]
            assert broken.read_text() == "{not-json"
            assert not any((broken.parent / f"{ref}.json").exists() for ref in refused)
        else:
            terminal = await service.oauth_status(h.flow_id)
            replacement = terminal["source"]["credential_ref"]
            assert terminal["flow"]["state"] == "success" and terminal["source"]["id"] == "src_brokenplan1"
            assert replacement == state_store.oauth_credential_ref("codex-alice.json") != refs["src_brokenplan1"]
            assert not broken.exists()

    async def every_grant_is_still_there(h):
        assert engine.deleted == [] and service.revocations.list() == []
        assert grant_file("codex-alice.json").exists()
        assert (intact.read_bytes(), grant_file("codex-bob.json").read_bytes()) == untouched

    steps = [
        ("account_of_the_broken_record_is_still_taken", account_of_the_broken_record_is_still_taken),
        ("another_account_signs_in", another_account_signs_in),
        *([("owner_signs_in_again", owner_signs_in_again), ("terminal_is_honest", terminal_is_honest)] if ending else []),
        ("every_grant_is_still_there", every_grant_is_still_there),
    ]
    asyncio.run(runner.run(*(ScenarioStep(name, action) for name, action in steps)))
    ScenarioExpect.step_history(runner, [name for name, _ in steps])


def test_hub_oauth_mispaste_stays_recoverable_and_schemeless_address_signs_in(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-127

    A user on another device pastes the callback address back. The first paste
    answers an earlier sign-in link; the second is the right address with its
    scheme dropped by the browser. Neither may end the flow: the first is refused
    before it reaches the provider, and the second signs in and materializes the
    subscription Source.
    """
    from core.handlers.model_hub.service import ModelHubError
    from tests.test_model_hub_api import _service
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineStateStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    state_store = EngineStateStore(tmp_path / "engine-state")
    auth_name = "codex-account-test-plus.json"
    engine = SimpleNamespace(files=[], callbacks=[], fields=[], signed_in=False)

    # The engine's side of the browser flow: it exchanges a callback only when
    # the address carries the code its own authorization issued, then saves
    # the grant as an auth file, the way CLIProxyAPI does.
    def management_request(method, path, *, query=None, payload=None):
        if path == "/auth-files":
            return {"files": list(engine.files)}
        if path == "/codex-auth-url":
            return {
                "state": "browser-state",
                "url": "https://auth.openai.com/oauth/authorize?state=browser-state",
            }
        if path == "/get-auth-status":
            assert query == {"state": "browser-state"}
            return {"status": "ok" if engine.signed_in else "wait"}
        if path == "/oauth-callback":
            engine.callbacks.append(dict(payload))
            query_code = urllib.parse.parse_qs(urllib.parse.urlsplit(payload.get("redirect_url", "")).query).get("code")
            code = query_code[0] if query_code else payload.get("code")
            if code == "ac_issued":
                state_store._secure_write_json(
                    state_store.auth_dir / auth_name,
                    {"type": "codex", "access_token": "test-access", "refresh_token": "test-refresh"},
                )
                engine.files.append({
                    "id": auth_name,
                    "auth_index": "auth-index-test",
                    "name": auth_name,
                    "provider": "codex",
                    "account": "user@example.test",
                    "id_token": {"chatgpt_account_id": "account-test"},
                })
                engine.signed_in = True
            return {"status": "ok"}
        if (method, path) == ("PATCH", "/auth-files/fields"):
            engine.fields.append(dict(payload))
            return {"status": "ok"}
        raise AssertionError((method, path))

    client = Mock()
    client.management_request.side_effect = management_request
    supervisor = Mock(lifecycle=None, _published_release=None)
    supervisor.client.return_value = client
    transport = CLIProxyEngineAdapter(supervisor=supervisor, state_store=state_store)
    service, store, adapter = _service(tmp_path)
    for method in ("start_oauth", "oauth_status", "submit_oauth", "cancel_oauth"):
        monkeypatch.setattr(adapter, method, getattr(transport, method))
    harness = SimpleNamespace()
    runner = ScenarioRunner(harness)

    async def start_login(h):
        started = await service.oauth_start({"vendor": "openai", "channel": "hub"})
        h.flow_id = started["flow"]["flow_id"]
        h.source_id = started["flow"]["source_id"]
        assert started["flow"]["presentation"]["expects"] == "paste_callback_url"

    async def paste_earlier_link_address(h):
        with pytest.raises(ModelHubError) as rejected:
            await service.oauth_submit({
                "flow_id": h.flow_id,
                "value": "http://localhost:1455/auth/callback?code=ac_old&state=earlier-state",
            })
        assert (rejected.value.code, rejected.value.status) == ("submission_rejected", 422)
        assert rejected.value.detail == "modelHub.errors.submission_rejected_other_attempt"
        assert engine.callbacks == []
        assert (await service.oauth_status(h.flow_id))["flow"]["state"] == "awaiting_action"

    async def paste_schemeless_address(h):
        await service.oauth_submit({
            "flow_id": h.flow_id,
            "value": "localhost:1455/auth/callback?code=ac_issued&scope=openid&state=browser-state",
        })
        assert engine.callbacks == [{
            "provider": "codex",
            "state": "browser-state",
            "redirect_url": "http://localhost:1455/auth/callback?code=ac_issued&scope=openid&state=browser-state",
        }]

    async def materialize_source(h):
        terminal = await service.oauth_status(h.flow_id)
        assert terminal["flow"]["state"] == "success"
        source = terminal["source"]
        assert source["id"] == h.source_id
        assert (source["vendor"], source["kind"], source["supply_channel"]) == ("openai", "subscription", "hub")
        credential_ref = state_store.oauth_credential_ref(auth_name)
        assert source["credential_ref"] == credential_ref
        assert engine.fields == [{
            "name": auth_name,
            "prefix": state_store.credential_metadata(credential_ref)["prefix"],
        }]
        assert [listed["id"] for listed in service.list_sources()] == [h.source_id]

    asyncio.run(runner.run(
        ScenarioStep("start_login", start_login),
        ScenarioStep("paste_earlier_link_address", paste_earlier_link_address),
        ScenarioStep("paste_schemeless_address", paste_schemeless_address),
        ScenarioStep("materialize_source", materialize_source),
    ))
    ScenarioExpect.step_history(
        runner,
        ["start_login", "paste_earlier_link_address", "paste_schemeless_address", "materialize_source"],
    )


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("policy_body", ["<html>Request blocked</html>", '{"message":"Regional policy"}'])
@pytest.mark.parametrize("competing_protocol", [False, True])
def test_custom_auto_policy_response_cannot_reject_or_exclude_credentials(
    monkeypatch, tmp_path, status, policy_body, competing_protocol,
):
    """Scenario: AUTH-SETUP-114"""
    from tests.test_model_hub_api import _service
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineStateStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    transport = CLIProxyEngineAdapter(
        supervisor=Mock(lifecycle=None, _published_release=None), state_store=EngineStateStore(tmp_path / "engine-state"),
    )
    service, store, adapter = _service(tmp_path)
    for method in ("provision_credential", "provision_transient_credential", "revoke_credential", "observe_source"):
        monkeypatch.setattr(adapter, method, getattr(transport, method))

    async def scenario():
        paths = []

        async def upstream(request):
            assert request.method == "POST", "Unknown protocol evidence must not reach model discovery"
            assert "model" not in await request.json()
            paths.append(request.path)
            if competing_protocol and request.path == "/v1/responses":
                if request.headers.get("Authorization") != "Bearer test-policy-key":
                    return web.Response(status=401, text="Invalid control")
                return web.json_response(
                    {"error": {"type": "invalid_request_error", "param": "model"}}, status=400,
                )
            if competing_protocol and request.path == "/v1/chat/completions":
                return web.Response(status=404)
            return web.Response(status=status, text=policy_body)

        upstream_app = web.Application()
        upstream_app.router.add_route("*", "/{path:.*}", upstream)
        web_runner = web.AppRunner(upstream_app)
        await web_runner.setup()
        site = web.TCPSite(web_runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        draft = {"vendor": "custom", "base_url": f"http://127.0.0.1:{port}", "key": "test-policy-key"}
        runner = ScenarioRunner(SimpleNamespace())

        async def observe(h):
            result = await service.observe_source(draft)
            observation = result["observation"]
            assert observation["outcome"] == "ambiguous"
            assert observation["protocol"] is None
            assert observation["authenticated"] == "unknown"
            assert not store.config.sources

        async def confirm(h):
            with pytest.raises(ModelHubError):
                await service.create_source({"kind": "api_key", **draft, "accept_unavailable_inventory": True})
            before = len(paths)
            with pytest.raises(ModelHubError):
                await service.create_source({"kind": "api_key", **draft, "save_unverified": True})
            assert len(paths) == before
            assert not store.config.sources

        try:
            await runner.run(ScenarioStep("observe", observe), ScenarioStep("confirm", confirm))
            ScenarioExpect.step_history(runner, ["observe", "confirm"])
            assert set(paths) == {"/v1/messages", "/v1/responses", "/v1/chat/completions"}
        finally:
            await web_runner.cleanup()

    asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize("role", ["member", "owner"])
def test_instance_manager_backend_credentials_round_trip(monkeypatch, tmp_path, role):
    """AUTH-SETUP-301: signed remote management reaches native credential storage."""
    import json
    from tests.ui_server_test_helpers import _save_config, csrf_headers, remote_peer, remote_session_cookie
    from vibe import api, remote_access
    from vibe.ui_server import app

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True, instance_kind="organization")
    save_direct_auth_config(config)
    client = app.test_client()
    base_url = "https://alex.avibe.bot"
    client.set_cookie(remote_access.SESSION_COOKIE_NAME, remote_session_cookie(
        config, f"{role}@example.com", role, role=role, access_source="organization_group",
        organization_id="org-1", organization_member_id=f"membership-{role}",
        organization_role="member", group_ids=[],
    ), domain="alex.avibe.bot")
    headers = csrf_headers(client, base_url=base_url)

    def request(method, path, *, payload=None):
        return client.request(method, path, json=payload, headers=headers, base_url=base_url, environ_base=remote_peer())
    from vibe import claude_config
    native_dir = tmp_path / "test-claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(native_dir))
    monkeypatch.setattr(api, "_get_oauth_service", lambda: SimpleNamespace(
        _recover_interrupted_claude_oauth_settings_backup=Mock(),
    ))
    monkeypatch.setattr(api, "_clear_claude_oauth_credentials_after_api_key_save", lambda service, **kw: {"ok": True})
    refreshed = []
    monkeypatch.setattr(api, "restart_backend", lambda name, **kw: refreshed.append(name) or {"ok": True})
    response = request("POST", "/api/backend/claude/auth", payload={
        "auth_mode": "api_key", "api_key": "isolated-test-credential", "base_url": "https://provider.invalid",
    })
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["ok"], response.get_json()
    saved = json.loads((native_dir / "settings.json").read_text())
    assert saved["env"]["ANTHROPIC_API_KEY"] == "isolated-test-credential"
    assert refreshed == ["claude"]
    readback = request("GET", "/api/backend/claude/auth")
    assert readback.status_code == 200
    assert "isolated-test-credential" not in json.dumps(readback.get_json())


def test_manual_provider_connection_reaches_controller_confirmed_readiness(monkeypatch, tmp_path):
    """AUTH-SETUP-119: runtime manual-code transport -> native store -> apply -> read."""
    from core.backend_restart import BackendRestartCoordinator
    from core.internal_server import create_app
    from modules.agents.opencode.server import OpenCodeServerClient
    from vibe import api, internal_client
    from vibe.opencode_config import get_opencode_auth_path, upsert_opencode_provider_api_key
    from tests.test_backend_restart import _AgentService, _controller

    isolated = tmp_path / "测试 用户"
    isolated.mkdir()
    monkeypatch.setenv("HOME", str(isolated))
    monkeypatch.setenv("AVIBE_HOME", str(isolated / "avibe"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(isolated / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(isolated / "data"))
    config = V2Config.default()
    config.agents.opencode.enabled = True
    save_direct_auth_config(config)
    upsert_opencode_provider_api_key("test-provider", "old-test-key")
    api.setup_opencode_permission()
    monkeypatch.setattr(api, "resolve_cli_path", lambda _: str(isolated / "bin/opencode"))
    monkeypatch.setattr(api, "_backend_apply_receipts", {})

    async def scenario():
        service = _AgentService()
        service.agents = {"opencode": object()}
        service.active = True
        controller = _controller(service)
        renew = AsyncMock()
        coordinator = BackendRestartCoordinator(controller, AsyncMock(), renew=renew, poll_interval=0.001)
        controller.backend_restart_coordinator = coordinator
        internal_app = create_app(controller)
        callbacks = []

        async def callback(request):
            body = await request.json()
            callbacks.append(body)
            assert body == {"deployment": "fixture", "method": 1, "code": "test-consent-code"}
            auth_path = get_opencode_auth_path()
            auth_path.parent.mkdir(parents=True, exist_ok=True)
            auth_path.write_text(json.dumps({"test-provider": {"type": "oauth", "access": "test-access", "refresh": "test-refresh"}}))
            return web.json_response({"ok": True})

        upstream = web.Application()
        upstream.router.add_post('/provider/test-provider/oauth/callback', callback)
        server = web.AppRunner(upstream)
        await server.setup()
        site = web.TCPSite(server, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        transport = SimpleNamespace(base_url=f"http://127.0.0.1:{port}")

        class Provider:
            async def get_provider_auth(self):
                return {"test-provider": [{"type": "api"}, {"type": "oauth"}]}

            async def start_provider_oauth(self, provider_id, **kwargs):
                assert provider_id == "test-provider" and kwargs["method"] == 1
                return {"method": "code", "url": "https://provider.invalid/authorize"}

            async def wait_provider_oauth(self, provider_id, **kwargs):
                return await OpenCodeServerClient.wait_provider_oauth(transport, provider_id, **kwargs)

        harness = AuthSetupScenarioHarness()
        auth = harness.service
        monkeypatch.setattr(auth, "_lease_opencode_server", lease_returning(Provider()))
        monkeypatch.setattr(auth, "_OPENCODE_OAUTH_PROMPT_ANSWERS", {"test-provider": {"deployment": "fixture", "method": 999, "code": "must-not-override"}})
        # No-hook consumers retain the existing coordinator application owner.
        monkeypatch.setattr(auth, "_refresh_backend_runtime", coordinator.request_restart)
        monkeypatch.setattr(api, "load_config", V2Config.load)

        async def projection(name):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=internal_app), base_url="http://localhost") as client:
                response = await client.get(f"/internal/backend-application/{name}")
                return {"status_code": response.status_code, "body": response.json()}

        monkeypatch.setattr(internal_client, "backend_application", projection)
        runner = ScenarioRunner(harness)

        async def start(h):
            h.web_flow = await auth.start_web_setup("opencode", provider_id="test-provider", force_reset=False)
            assert h.web_flow.callback_kind == "code"
            assert h.web_flow.waiter_task is not None
            assert not callbacks

        async def submit(h):
            result = await auth.submit_web_code(h.web_flow.flow_id, "test-consent-code")
            assert result["ok"]
            duplicate = await auth.submit_web_code(h.web_flow.flow_id, "test-consent-code")
            assert not duplicate["ok"]
            await h.web_flow.waiter_task
            assert h.web_flow.state == "success"
            state = await api.get_backend_connection("opencode")
            assert state["auth"] == "subscription"
            # Work still running on OpenCode never holds the new credential back.
            assert state["application"] == "applied" and state["ready"]

        async def apply(h):
            from vibe import opencode_config

            renew.assert_awaited_once_with("opencode", False)
            assert len(callbacks) == 1
            providers_cfg = opencode_config.load_first_opencode_user_config().providers
            assert opencode_config.opencode_provider_settings(providers_cfg.get("test-provider")).get("apiKey") is None

        try:
            await runner.run(ScenarioStep("start", start), ScenarioStep("submit", submit), ScenarioStep("apply", apply))
            ScenarioExpect.step_history(runner, ["start", "submit", "apply"])
        finally:
            await server.cleanup()

    asyncio.run(scenario())


def test_setup_completion_preserves_canonical_and_legacy_platform_configuration(monkeypatch, tmp_path):
    """AUTH-SETUP-120: no mandatory IM; a saved invalid IM neither gates nor is lost."""
    from config.v2_config import DiscordConfig
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import internal_client
    monkeypatch.setattr(internal_client, "reconcile_platforms", AsyncMock(return_value={
        "status_code": 200, "body": {"ok": True},
    }))

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "配置 空间"))
    config = V2Config.default()
    assert config.platforms.enabled == []
    config.save()
    client = app.test_client()
    result = client.post('/api/config', json={"setup_completed": True}, headers=csrf_headers(client))
    assert result.status_code == 200, result.get_json()
    assert V2Config.load().setup_completed
    assert V2Config.load().platforms.enabled == []

    config = V2Config.load()
    config.setup_completed = False
    config.platforms.enabled = ["slack"]
    config.slack.bot_token = ""
    config.save()
    # A saved messaging platform is not a gate on the workspace. Completion goes
    # through on the config it was given, and the incomplete platform stays saved,
    # enabled and repairable from settings rather than blocking the way in.
    result = client.post('/api/config', json={"setup_completed": True}, headers=csrf_headers(client))
    assert result.status_code == 200, result.get_json()
    assert V2Config.load().setup_completed
    assert V2Config.load().platforms.enabled == ["slack"]
    assert V2Config.load().slack.bot_token == ""

    # The actual embedded form sends only changed credential leaves. Another
    # actor's unrelated update between read and repair must survive.
    config = V2Config.load()
    config.setup_completed = False
    config.runtime.default_cwd = str(tmp_path / "并发工作目录")
    config.slack.app_token = "xapp-test-app-token"
    config.save()
    repair = client.post('/api/config', json={"slack": {"bot_token": "xoxb-test-bot-token"}}, headers=csrf_headers(client))
    assert repair.status_code == 200, repair.get_json()
    assert not V2Config.load().setup_completed
    assert V2Config.load().runtime.default_cwd == str(tmp_path / "并发工作目录")
    result = client.post('/api/config', json={"setup_completed": True}, headers=csrf_headers(client))
    assert result.status_code == 200, result.get_json()
    restored = V2Config.load()
    assert restored.platforms.enabled == ["slack"]
    assert restored.slack.bot_token == "xoxb-test-bot-token"

    # Discord's same embedded form has an auxiliary guild-settings write. The
    # credential patch cannot persist that selection by itself. Exercise the
    # real settings owner before completion (Wizard consumer covers failure and
    # retry of that second write with the mounted selected checkboxes).
    config = V2Config.load()
    config.setup_completed = False
    config.platforms.enabled = ["discord"]
    config.discord = DiscordConfig(bot_token="")
    config.save()
    settings = client.post('/api/settings', json={"platform": "discord", "guilds": {"old": {"enabled": True}}}, headers=csrf_headers(client))
    assert settings.status_code == 200
    repair = client.post('/api/config', json={"discord": {"bot_token": "fixture-discord-token"}}, headers=csrf_headers(client))
    assert repair.status_code == 200, repair.get_json()
    assert not V2Config.load().setup_completed
    assert client.get('/api/settings?platform=discord').get_json()["guild_allowlist"] == ["old"]
    for selected in ({"selected": {"enabled": True}}, {}):
        saved = client.post('/api/settings', json={"platform": "discord", "guilds": selected}, headers=csrf_headers(client))
        assert saved.status_code == 200, saved.get_json()
        assert client.get('/api/settings?platform=discord').get_json()["guild_allowlist"] == list(selected)
        assert V2Config.load().platforms.enabled == ["discord"]
        assert V2Config.load().slack.bot_token == "xoxb-test-bot-token"
    result = client.post('/api/config', json={"setup_completed": True}, headers=csrf_headers(client))
    assert result.status_code == 200, result.get_json()


@pytest.mark.parametrize("provider", ["anthropic", "poe"])
@pytest.mark.parametrize("model_id", ["explicit-model", "family/custom-model"])
def test_explicit_opencode_model_recovery_preserves_agent_and_completes(monkeypatch, tmp_path, provider, model_id):
    """AUTH-SETUP-121: compatible model -> real Agent/default -> route -> completion."""
    from core.vibe_agents import VibeAgentStore
    from modules.agents.opencode.agent import resolve_opencode_model_dict
    from vibe import api
    from vibe.opencode_config import upsert_opencode_provider_api_key, upsert_opencode_provider_model

    config = V2Config.default()
    config.agents.opencode.enabled = True
    config.agents.opencode.default_provider = provider
    # This scenario repairs native provider-qualified routing, not Hub supply.
    config.model_hub.agents["opencode"].mode = "direct"
    config.save()
    upsert_opencode_provider_api_key(provider, "fixture-only-key")
    if model_id == "family/custom-model":
        # A user-managed model absent from the vendor catalog is a real route
        # only when registered in the existing native provider config owner.
        upsert_opencode_provider_model(provider, model_id)
    api.setup_opencode_permission()
    server = SimpleNamespace(
        get_providers=AsyncMock(return_value={"all": [
            {"id": provider, "name": provider}, {"id": "openai", "name": "OpenAI"},
        ], "connected": [provider]}),
        get_provider_auth=AsyncMock(return_value={provider: [{"type": "api"}]}),
        get_native_available_models=AsyncMock(return_value={"providers": [
            {"id": provider, "models": {"explicit-model": {}}},
        ]}),
        close_http_session=AsyncMock(),
    )
    monkeypatch.setattr(api, "_opencode_lease", ui_lease(AsyncMock(return_value=server)))
    monkeypatch.setattr(api, "resolve_cli_path", lambda _: str(tmp_path / "测试/bin/opencode"))
    # Isolated application evidence, never the machine's running controller.
    from vibe import internal_client
    monkeypatch.setattr(internal_client, "backend_application", AsyncMock(return_value={
        "status_code": 200, "body": {"ok": True, "state": "applied", "controller_pid": 123},
    }))
    monkeypatch.setattr(api, "_backend_apply_receipts", {})
    client = app.test_client()
    headers = csrf_headers(client)
    rows = client.get('/api/agents').get_json()
    agent = next(row for row in rows["agents"] if row["backend"] == "opencode")
    assert agent["model"] == "openai/gpt-5.6-sol"
    client.post('/api/agents/default', json={"name": agent["name"]}, headers=headers)
    store = VibeAgentStore()
    try:
        before = store.require(agent["name"])
        catalog = asyncio.run(api.get_opencode_providers_async())
        assert catalog["ok"]
        connected = {row["id"] for row in catalog["providers"] if row["active_auth_type"] in {"api", "oauth"}}
        assert connected == {provider}
        route = resolve_opencode_model_dict(before.model, provider)
        assert route["providerID"] not in connected
        assert not V2Config.load().setup_completed
        # Opening, cancelling and a rejected edit do not alter the old row.
        invalid = client.patch(f'/api/agents/{agent["name"]}', json={"backend": "claude"}, headers=headers)
        assert invalid.status_code == 400
        assert store.require(agent["name"]).model == before.model
        selected = next(row for row in catalog["providers"] if row["id"] == provider)
        assert model_id in selected["models"]
        result = client.patch(f'/api/agents/{agent["name"]}', json={"model": f"{provider}/{model_id}"}, headers=headers)
        assert result.status_code == 200, result.get_json()
        persisted = store.require(agent["name"])
        assert persisted.model == f"{provider}/{model_id}"
        assert persisted.reasoning_effort == before.reasoning_effort
        assert persisted.system_prompt == before.system_prompt
        assert persisted.metadata == before.metadata
        assert store.get_default_agent().name == before.name
        route = resolve_opencode_model_dict(persisted.model, provider)
        assert route == {"providerID": provider, "modelID": model_id}
        assert route["modelID"] in selected["models"]
        assert route["providerID"] in connected
        assert asyncio.run(api.get_backend_connection('opencode'))["ready"]
        completed = client.post('/api/config', json={"setup_completed": True}, headers=headers)
        assert completed.status_code == 200, completed.get_json()
        assert V2Config.load().setup_completed
        assert V2Config.load().platforms.enabled == []
        assert store.get_default_agent().name == before.name
    finally:
        store.close()


def test_a_new_install_starts_on_vibey_and_setup_completes_without_choosing_a_default(monkeypatch, tmp_path):
    """AUTH-SETUP-132: first Agent read -> Vibey default -> runnable route -> completion keeps Vibey.

    A fresh install records the built-in Vibey Agent as its default on the first read; setup
    never writes a default for it. Once Vibey can run, setup
    completes and Vibey is still the confirmed default. Every step is the HTTP route setup
    calls; the browser's rule of keeping a recorded default that can run is the supporting test.
    """
    from core.vibe_agents import VibeAgentStore
    from tests.test_model_hub_api import _service

    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    V2Config.default().save()
    service, store, _adapter = _service(tmp_path / "hub")
    agents = VibeAgentStore()
    service.named_agents_override = lambda backend: [
        (agent.name, agent.model)
        for agent in agents.list_agents(include_disabled=False)
        if agent.backend == backend
    ]
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    source = ModelHubSourceConfig(
        id="src_vibey132",
        kind="api_key",
        vendor="custom",
        display_name="Mock Lab",
        protocol="openai_chat",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="mock-large", provenance="discovered")],
        credential_ref="cred_vibey132",
    )
    store.config.sources = [source]
    store.config.agents["vibey"].sources.order = [source.id]
    client = app.test_client()
    headers = csrf_headers(client)
    try:
        listed = client.get("/api/agents").get_json()
        # The built-in Vibey Agent, not the main Bot's Agent beside it (docs/plans/bots.md D9).
        vibey = next(row for row in listed["agents"] if row["backend"] == "vibey" and row["bot"] is None)
        assert listed["default_agent_name"] == vibey["name"]

        candidate = next(
            row for row in client.get("/api/models/agents/vibey/models/candidates").get_json()["candidates"]["providers"]
            if row["id"] == "mock-large"
        )
        added = {
            "id": candidate["id"], "display_name": candidate["display_name"], "origin": candidate["origin"],
            "models_dev_id": None, "context_window": None, "max_output_tokens": None,
            "input_modalities": [], "output_modalities": [], "supports_tools": None,
            "supports_reasoning": None, "reasoning_efforts": list(candidate["reasoning_efforts"]),
            "locked": False, "routeable": True,
        }
        suppliers = [{"source_id": row["source_id"], "model_id": row["model_id"]} for row in candidate["suppliers"]]
        written = client.put(
            "/api/models/agents/vibey/models",
            json={"baseline": [], "models": [added], "expected_suppliers": {"mock-large": suppliers}},
            headers=headers,
        )
        assert written.status_code == 200, written.get_json()
        named = client.patch(f"/api/agents/{vibey['name']}", json={"model": "mock-large"}, headers=headers)
        assert named.status_code == 200, named.get_json()
        supply = next(row for row in client.get("/api/models/agents").get_json()["agents"] if row["backend"] == "vibey")
        route = next(row for row in supply["named_agents"] if row["name"] == vibey["name"])
        assert route["supply_status"] in {"ok", "degraded"}

        # Setup writes no default: completion keeps the one the new install recorded.
        completed = client.post("/api/config", json={"setup_completed": True}, headers=headers)
        assert completed.status_code == 200, completed.get_json()
        assert V2Config.load().setup_completed
        assert client.get("/api/agents").get_json()["default_agent_name"] == vibey["name"]
        assert agents.get_default_agent().name == vibey["name"]
    finally:
        agents.close()


def test_a_new_install_starts_with_cli_assistants_off_and_a_tick_enables_one(monkeypatch, tmp_path):
    """AUTH-SETUP-160: first-run seed -> setup reads -> one switch ticked -> only that assistant on.

    Vibey is built in and is a new install's default, so the first config leaves Claude Code,
    Codex and OpenCode off and the assistants screen starts with every CLI switch clear. Ticking
    one sends the merge patch the card's switch sends: that assistant and its built-in Agent turn
    on, the other two stay off, and the default stays Vibey.
    """
    from vibe import internal_client

    async def no_controller(_backends):
        raise internal_client.InternalServerUnavailable("no controller in this scenario")

    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    monkeypatch.setattr(internal_client, "reconcile_agent_backends", no_controller)
    monkeypatch.setattr(runtime, "service_process_running", lambda: False)
    cli._ensure_config()
    client = app.test_client()
    headers = csrf_headers(client)

    def switches() -> dict[str, bool]:
        agents = client.get("/api/config").get_json()["agents"]
        return {backend: agents[backend]["enabled"] for backend in ("claude", "codex", "opencode")}

    def enabled_agents() -> dict:
        return client.get("/api/agents").get_json()

    assert switches() == {"claude": False, "codex": False, "opencode": False}
    first = enabled_agents()
    assert {row["backend"] for row in first["agents"]} == {"vibey"}
    vibey = next(row for row in first["agents"] if row["bot"] is None)
    assert first["default_agent_name"] == vibey["name"]

    ticked = client.post("/api/config", json={"agents": {"claude": {"enabled": True}}}, headers=headers)
    assert ticked.status_code == 200, ticked.get_json()
    assert ticked.get_json()["agent_backend_runtime"]["apply_on_next_start"] is True

    assert switches() == {"claude": True, "codex": False, "opencode": False}
    after = enabled_agents()
    assert {row["backend"] for row in after["agents"]} == {"vibey", "claude"}
    assert after["default_agent_name"] == vibey["name"]


def test_builtin_vibey_model_pick_completes_setup_without_a_cli(monkeypatch, tmp_path):
    """AUTH-SETUP-129: Vibey candidates -> catalog write -> Agent model -> runnable route -> completion.

    The setup card for the built-in backend reads its candidates, adds a pick its catalog
    lacks with the suppliers it displayed, names it as the built-in Agent's model and then
    lets setup finish on that Agent alone. Every step here is the HTTP route the card
    calls; the Hub service is wired to the real Agent store the way the controller wires it.
    """
    from core.vibe_agents import VibeAgentStore
    from tests.test_model_hub_api import _service

    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    V2Config.default().save()
    service, store, _adapter = _service(tmp_path / "hub")
    agents = VibeAgentStore()
    service.named_agents_override = lambda backend: [
        (agent.name, agent.model)
        for agent in agents.list_agents(include_disabled=False)
        if agent.backend == backend
    ]
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    source = ModelHubSourceConfig(
        id="src_vibey001",
        kind="api_key",
        vendor="custom",
        display_name="Mock Lab",
        protocol="openai_chat",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model, provenance="discovered") for model in ("mock-large", "mock-mini")],
        credential_ref="cred_vibey001",
    )
    store.config.sources = [source]
    store.config.agents["vibey"].sources.order = [source.id]
    client = app.test_client()
    headers = csrf_headers(client)
    try:
        listed = client.get("/api/agents").get_json()
        # The built-in Vibey Agent, not the main Bot's Agent beside it (docs/plans/bots.md D9).
        vibey = next(row for row in listed["agents"] if row["backend"] == "vibey" and row["bot"] is None)
        assert vibey["model"] is None

        candidates = client.get("/api/models/agents/vibey/models/candidates").get_json()["candidates"]
        pick = next(row for row in candidates["providers"] if row["id"] == "mock-mini")
        suppliers = [{"source_id": row["source_id"], "model_id": row["model_id"]} for row in pick["suppliers"]]
        assert suppliers == [{"source_id": source.id, "model_id": "mock-mini"}]

        def vibey_supply():
            rows = client.get("/api/models/agents").get_json()["agents"]
            return next(row for row in rows if row["backend"] == "vibey")

        baseline = vibey_supply()["catalog_models"]
        assert baseline == []
        # The row the card builds for a candidate: what the candidate states, nothing more.
        added = {
            "id": pick["id"], "display_name": pick["display_name"], "origin": pick["origin"],
            "models_dev_id": None, "context_window": None, "max_output_tokens": None,
            "input_modalities": [], "output_modalities": [], "supports_tools": None,
            "supports_reasoning": None, "reasoning_efforts": list(pick["reasoning_efforts"]),
            "locked": False, "routeable": True,
        }
        before = store.config.to_payload()
        stale = client.put(
            "/api/models/agents/vibey/models",
            json={"baseline": baseline, "models": [*baseline, added], "expected_suppliers": {"mock-mini": []}},
            headers=headers,
        )
        # A pick whose suppliers moved after the card showed them commits nothing.
        assert stale.status_code == 409, stale.get_json()
        assert stale.get_json()["error"] == "candidate_suppliers_changed"
        assert store.config.to_payload() == before

        written = client.put(
            "/api/models/agents/vibey/models",
            json={"baseline": baseline, "models": [*baseline, added], "expected_suppliers": {"mock-mini": suppliers}},
            headers=headers,
        )
        assert written.status_code == 200, written.get_json()
        assert [row["id"] for row in vibey_supply()["catalog_models"]] == ["mock-mini"]

        named = client.patch(f"/api/agents/{vibey['name']}", json={"model": "mock-mini"}, headers=headers)
        assert named.status_code == 200, named.get_json()
        assert agents.require(vibey["name"]).model == "mock-mini"
        supply = vibey_supply()
        assert supply["cli_present"] is False
        route = next(row for row in supply["named_agents"] if row["name"] == vibey["name"])
        assert route["effective_model_id"] == "mock-mini"
        assert route["supply_status"] in {"ok", "degraded"}
        assert route["route_reason"] != "route_unconfigured"

        # With no CLI assistant able to run, setup enters on the built-in Agent.
        chosen = client.post("/api/agents/default", json={"name": vibey["name"]}, headers=headers)
        assert chosen.status_code == 200, chosen.get_json()
        completed = client.post("/api/config", json={"setup_completed": True}, headers=headers)
        assert completed.status_code == 200, completed.get_json()
        assert V2Config.load().setup_completed
        assert agents.get_default_agent().name == vibey["name"]
    finally:
        agents.close()


def test_cli_assistant_default_model_pick_makes_its_agent_runnable_and_completes_setup(monkeypatch, tmp_path):
    """AUTH-SETUP-163: CLI card's Default model -> candidates -> catalog write -> Agent model -> runnable route -> completion.

    In the setup wizard a Hub-owned CLI assistant's Default model card opens the model
    picker instead of the route editor. Its Agent starts on a model no provider supplies,
    so its route is unconfigured; the pick reads the backend's candidates, adds the model
    its catalog lacks with the suppliers it displayed, names it as the Agent's model, and
    the Agent can then run and setup completes on it. Every step is the HTTP route the
    card calls; the Hub service is wired to the real Agent store.
    """
    from core.vibe_agents import VibeAgentStore
    from tests.test_model_hub_api import _service

    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    config = V2Config.default()
    config.agents.claude.enabled = True
    config.save()
    service, store, _adapter = _service(tmp_path / "hub")
    agents = VibeAgentStore()
    service.named_agents_override = lambda backend: [
        (agent.name, agent.model)
        for agent in agents.list_agents(include_disabled=False)
        if agent.backend == backend
    ]
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    source = ModelHubSourceConfig(
        id="src_claude161",
        kind="api_key",
        vendor="custom",
        display_name="Mock Relay",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model, provenance="discovered") for model in ("relay-opus", "relay-sonnet")],
        credential_ref="cred_claude161",
    )
    store.config.sources = [source]
    store.config.agents["claude"].sources.order = [source.id]
    client = app.test_client()
    headers = csrf_headers(client)
    try:
        listed = client.get("/api/agents?include_disabled=1").get_json()
        claude = next(row for row in listed["agents"] if row["backend"] == "claude" and row["bot"] is None)
        # The card's Agent sits on a model nothing supplies: its route has no hop yet.
        unsupplied = client.patch(f"/api/agents/{claude['name']}", json={"model": "not-supplied"}, headers=headers)
        assert unsupplied.status_code == 200, unsupplied.get_json()

        def claude_supply():
            rows = client.get("/api/models/agents").get_json()["agents"]
            return next(row for row in rows if row["backend"] == "claude")

        def claude_route():
            return next(row for row in claude_supply()["named_agents"] if row["name"] == claude["name"])

        assert claude_route()["supply_status"] not in {"ok", "degraded"}

        candidates = client.get("/api/models/agents/claude/models/candidates").get_json()["candidates"]
        pick = next(row for row in candidates["providers"] if row["id"] == "relay-sonnet")
        suppliers = [{"source_id": row["source_id"], "model_id": row["model_id"]} for row in pick["suppliers"]]
        assert suppliers == [{"source_id": source.id, "model_id": "relay-sonnet"}]

        baseline = claude_supply()["catalog_models"]
        added = {
            "id": pick["id"], "display_name": pick["display_name"], "origin": pick["origin"],
            "models_dev_id": None, "context_window": None, "max_output_tokens": None,
            "input_modalities": [], "output_modalities": [], "supports_tools": None,
            "supports_reasoning": None, "reasoning_efforts": list(pick["reasoning_efforts"]),
            "locked": False, "routeable": True,
        }
        written = client.put(
            "/api/models/agents/claude/models",
            json={"baseline": baseline, "models": [*baseline, added], "expected_suppliers": {"relay-sonnet": suppliers}},
            headers=headers,
        )
        assert written.status_code == 200, written.get_json()
        assert "relay-sonnet" in [row["id"] for row in claude_supply()["catalog_models"]]

        named = client.patch(f"/api/agents/{claude['name']}", json={"model": "relay-sonnet"}, headers=headers)
        assert named.status_code == 200, named.get_json()
        assert agents.require(claude["name"]).model == "relay-sonnet"
        route = claude_route()
        assert route["effective_model_id"] == "relay-sonnet"
        assert route["supply_status"] in {"ok", "degraded"}
        assert route["route_reason"] != "route_unconfigured"

        completed = client.post("/api/config", json={"setup_completed": True}, headers=headers)
        assert completed.status_code == 200, completed.get_json()
        assert V2Config.load().setup_completed
    finally:
        agents.close()


@pytest.mark.parametrize(
    ("model_id", "origin", "row"),
    [
        # A model the catalog knows that no provider lists, described by the catalog.
        ("mock-xl", "models_dev", {"display_name": "Mock XL", "models_dev_id": "mocklab/mock-xl",
                                    "context_window": 400000, "max_output_tokens": 64000,
                                    "input_modalities": ["text"], "output_modalities": ["text"],
                                    "supports_tools": True, "supports_reasoning": True,
                                    "reasoning_efforts": ["low", "high"]}),
        # An ID typed when nothing matched, on the custom-model editor's defaults.
        ("my-finetune-v3", "manual", {"display_name": None, "models_dev_id": None,
                                      "context_window": None, "max_output_tokens": None,
                                      "input_modalities": ["text"], "output_modalities": ["text"],
                                      "supports_tools": True, "supports_reasoning": False,
                                      "reasoning_efforts": []}),
    ],
)
def test_setup_cannot_finish_on_a_model_no_provider_lists(monkeypatch, tmp_path, model_id, origin, row):
    """AUTH-SETUP-166: setup offers no model that no provider lists, so it cannot finish on one.

    Setup's picker offers only supplied candidates: never a catalog model or a typed ID
    that no Source lists (the picker case the row cites). This is the server half. The
    candidates read setup draws from gives neither ID a supplier, and an Agent made to
    select one anyway (the Settings write path) keeps the model but has an unconfigured,
    interrupted named route, which the entry gate refuses. Nothing forwards the ID
    without an explicit manual route.
    """
    from core.vibe_agents import VibeAgentStore
    from tests.test_model_hub_api import _service

    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    V2Config.default().save()
    service, store, _adapter = _service(tmp_path / "hub")
    agents = VibeAgentStore()
    service.named_agents_override = lambda backend: [
        (agent.name, agent.model)
        for agent in agents.list_agents(include_disabled=False)
        if agent.backend == backend
    ]
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    source = ModelHubSourceConfig(
        id="src_vibey164",
        kind="api_key",
        vendor="custom",
        display_name="Mock Lab",
        protocol="openai_chat",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model, provenance="discovered") for model in ("mock-large", "mock-mini")],
        credential_ref="cred_vibey164",
    )
    store.config.sources = [source]
    store.config.agents["vibey"].sources.order = [source.id]
    client = app.test_client()
    headers = csrf_headers(client)
    try:
        listed = client.get("/api/agents").get_json()
        vibey = next(row for row in listed["agents"] if row["backend"] == "vibey" and row["bot"] is None)
        candidates = client.get("/api/models/agents/vibey/models/candidates").get_json()["candidates"]
        rows = [row for group in candidates.values() for row in group]
        # Setup offers the supplied rows: the Source's models, never the unlisted ID.
        supplied = {row["id"] for row in rows if row["suppliers"]}
        assert {"mock-large", "mock-mini"} <= supplied
        assert model_id not in {row["id"] for row in rows}

        def vibey_supply():
            rows = client.get("/api/models/agents").get_json()["agents"]
            return next(row for row in rows if row["backend"] == "vibey")

        baseline = vibey_supply()["catalog_models"]
        added = {"id": model_id, "origin": origin, "locked": False, "routeable": True, **row}
        written = client.put(
            "/api/models/agents/vibey/models",
            json={"baseline": baseline, "models": [*baseline, added]},
            headers=headers,
        )
        assert written.status_code == 200, written.get_json()
        named = client.patch(f"/api/agents/{vibey['name']}", json={"model": model_id}, headers=headers)
        assert named.status_code == 200, named.get_json()
        route = next(row for row in vibey_supply()["named_agents"] if row["name"] == vibey["name"])
        # The selection stands, but no inventory match supplies it: nothing to enter on.
        assert route["effective_model_id"] == model_id
        assert route["supply_status"] == "interrupted"
        assert route["route_reason"] == "route_unconfigured"
        assert model_id not in store.config.agents["vibey"].routes
    finally:
        agents.close()


def test_vibey_starts_on_a_sources_tool_capable_model_and_setup_completes_without_a_pick(monkeypatch, tmp_path):
    """AUTH-SETUP-131: add source -> seed -> catalog change -> Agent model -> runnable route -> completion.

    The setup's first source lists no model a built-in Agent runs, yet the built-in Vibey
    Agent can run as soon as it is placed: the seed starts Vibey on the first listed model
    models.dev describes as taking tool calls and answering in text, announces the catalog
    change, and the controller gives the Agent that model. Setup then completes on the
    Vibey default with no pick. Every step is the HTTP route setup calls, and the Hub
    service is wired to the real Agent store and catalog-change handler as the controller
    wires them.
    """
    from core.controller import Controller
    from core.vibe_agents import VibeAgentStore
    from tests.test_model_hub_api import _service

    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    V2Config.default().save()
    service, store, _adapter = _service(tmp_path / "hub")
    # The fake upstream lists claude-opus-4-6 then claude-sonnet-4-6; models.dev knows only the second.
    service.models_dev_catalog = lambda: {"anthropic": {"name": "Anthropic", "models": {
        "claude-sonnet-4-6": {"name": "Claude Sonnet 4.6", "tool_call": True,
                              "modalities": {"input": ["text"], "output": ["text"]}},
    }}}
    agents = VibeAgentStore()
    controller = Controller.__new__(Controller)
    controller.config = V2Config.load()
    controller.vibe_agent_store = agents
    controller.model_hub_service = service
    service.builtin_agent_models_override = controller._builtin_agent_models
    service.backend_catalog_changed = controller._model_hub_catalog_changed
    service.named_agents_override = lambda backend: [
        (agent.name, agent.model)
        for agent in agents.list_agents(include_disabled=False)
        if agent.backend == backend
    ]
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    headers = csrf_headers(client)
    try:
        vibey = next(
            row for row in client.get("/api/agents").get_json()["agents"] if row["backend"] == "vibey" and row["bot"] is None
        )
        assert vibey["model"] is None
        # A new install records the built-in Agent as its default.
        recorded = client.post("/api/agents/default", json={"name": vibey["name"]}, headers=headers)
        assert recorded.status_code == 200, recorded.get_json()

        created = client.post(
            "/api/models/sources",
            json={"kind": "api_key", "vendor": "anthropic", "key": "sk-test-auth-setup-anthropic"},
            headers=headers,
        )
        assert created.status_code == 201, created.get_json()

        # No pick: the seed chose the first describable tool-capable model and the Agent took it.
        assert agents.require(vibey["name"]).model == "claude-sonnet-4-6"
        supply = next(row for row in client.get("/api/models/agents").get_json()["agents"] if row["backend"] == "vibey")
        assert [row["id"] for row in supply["catalog_models"]] == ["claude-sonnet-4-6"]
        route = next(row for row in supply["named_agents"] if row["name"] == vibey["name"])
        assert route["effective_model_id"] == "claude-sonnet-4-6"
        assert route["supply_status"] in {"ok", "degraded"}
        assert route["route_reason"] != "route_unconfigured"

        completed = client.post("/api/config", json={"setup_completed": True}, headers=headers)
        assert completed.status_code == 200, completed.get_json()
        assert V2Config.load().setup_completed
        assert agents.get_default_agent().name == vibey["name"]
    finally:
        agents.close()


@pytest.mark.parametrize("setup_host", ["192.0.2.5", "fd00::1", "2001:db8::5", "[2001:db8::5]"])
async def test_cloud_pairing_origin_reaches_effective_ui_listener(monkeypatch, setup_host):
    """Scenario: AUTH-SETUP-907 — every origin consumer reaches the widened UI bind."""
    ipv6 = ":" in setup_host
    if ipv6:
        if not socket.has_ipv6:
            pytest.skip("Platform has no IPv6 support")
        # Probe OS capability separately: failures in the produced bind or URL
        # below must fail the scenario, never become capability skips.
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
                probe.bind(("::1", 0))
        except OSError as exc:
            if exc.errno in {errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT, errno.EADDRNOTAVAIL}:
                pytest.skip(f"IPv6 loopback unavailable: {exc}")
            raise

    config = _save_remote_web_auth_config()
    config.ui.setup_host = setup_host
    config.save()
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(remote_access, "status", lambda cfg: {"running": True, "binary_found": True})
    monkeypatch.setattr(remote_access, "_observed_cloudflared_origin_service", lambda: None)
    requests_seen = []

    async def health(request):
        requests_seen.append(request.path)
        return web.json_response({"ok": True})

    local_ui = web.Application()
    local_ui.router.add_get("/health", health)
    runner = web.AppRunner(local_ui)
    await runner.setup()
    try:
        site = web.TCPSite(runner, host=runtime.effective_ui_bind_host(config), port=0)
        await site.start()
        listener = site._server.sockets[0]
        if ipv6:
            assert listener.family == socket.AF_INET6
            assert listener.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1
        monkeypatch.setenv("VIBE_UI_PORT", str(listener.getsockname()[1]))

        # Consume the persisted config and effective port just as pairing does.
        origin = remote_access.origin_service_for_pairing()
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            response = await client.get(f"{origin}/health")
            assert response.json() == {"ok": True}
        payload = await asyncio.to_thread(remote_access.runtime_status_payload, config)
        assert payload["expected_origin_service"] == origin
        assert payload["ui_healthy"] is True
        assert requests_seen == ["/health"] * 2
    finally:
        await runner.cleanup()

    # Closing the disposable listener must remain visible as an unhealthy UI.
    payload = await asyncio.to_thread(remote_access.runtime_status_payload, config)
    assert payload["ui_healthy"] is False


def test_avault_keychain_authorization_recovers_a_failed_vault_call(monkeypatch, tmp_path):
    """AUTH-SETUP-134: failed Vault call -> recorded requirement -> Authorize avault -> retry succeeds.

    avault is a fake honoring the 0.1.8 contract, answered in process under this
    suite's no-process guard; nothing here touches a real Keychain or avault.
    Nothing authorizes until the explicit Web action.
    """
    from tests.scenario_harness.avault_keychain import use_fake_avault_on_mac

    avault = use_fake_avault_on_mac(monkeypatch, tmp_path)
    avault.bind_in_process(monkeypatch)
    client = app.test_client()

    blocked = client.get("/api/vault/pubkey")
    assert blocked.status_code == 409
    assert blocked.get_json()["code"] == "avault_authorization_required"
    status = client.get("/api/vault/avault-authorization").get_json()
    assert status["required"] is True and status["attempt"] is None
    assert "key authorize" not in avault.calls()

    started = client.post("/api/vault/avault-authorization", json={}, headers=csrf_headers(client))
    assert started.status_code == 200, started.get_json()
    deadline = time.monotonic() + 10
    while (attempt := client.get("/api/vault/avault-authorization").get_json()["attempt"])["state"] == "running":
        assert time.monotonic() < deadline, attempt
        time.sleep(0.05)
    assert attempt["state"] == "succeeded"
    assert client.get("/api/vault/avault-authorization").get_json()["required"] is False

    retried = client.get("/api/vault/pubkey")
    assert retried.status_code == 200
    assert retried.get_json()["public_key"] == "pk"
    assert avault.calls().count("key authorize") == 1


def test_onepassword_setup_recovery_replacement_and_disconnect(source_home, monkeypatch, tmp_path):
    """AUTH-SETUP-217: recover from a resident Keychain refusal with a fresh approval.
    AUTH-SETUP-004: connect and read back both vaults after reopening SQLite.
    AUTH-SETUP-168: a refused replacement leaves the original connection intact.
    AUTH-SETUP-005: the accepted replacement keeps the entry and its restrictions.
    AUTH-SETUP-006: disconnect the replacement and retire the resident reference.
    """
    from sqlalchemy import select
    from storage.models import state_meta, vault_secrets
    from storage.vault_sources import ENVELOPE_KEY
    from tests.scenario_harness.avault_keychain import use_fake_avault_on_mac
    from tests.test_vault_sources import A, B, BOX, LOGIN, SECOND, SID

    engine, agent = source_home
    mac = use_fake_avault_on_mac(monkeypatch, tmp_path, version="0.1.23")
    mac.bind_in_process(monkeypatch)
    monkeypatch.setattr("vibe.system_secrets.wake_after_authorization", lambda: None)
    owner, reader = app.test_client(), app.test_client()
    headers = csrf_headers(owner)
    prefix = "/api/vault/sources/"
    auth = "/api/vault/avault-authorization"

    def connect(sid, replaces=None):
        target = dict(source_id=sid, replace_source_id=replaces)
        challenge = owner.post(prefix + "challenge", json=target, headers=headers)
        assert challenge.status_code == 200
        key = challenge.get_json()
        assert key["public_key"] == "test"
        approval = {k: key[k] for k in ("nonce", "expires_at_unix")}
        # The browser supplies a new opaque box for each approval. Only the resident opens it.
        box = {**BOX, "ct": f"fixture-box-{len(agent.calls)}"}
        start = len(agent.calls)
        response = owner.post(prefix + "connect", headers=headers, json={**target, "approval": approval, "blind_box": box})
        assert agent.calls[start] == dict(type="source.connect", source_id=sid, approval=approval, blind_box=box)
        return response

    def inventory(sid=None):
        engine.dispose()  # Neither the writer's response nor an uncommitted connection is evidence.
        response = reader.get("/api/vault/secrets")
        assert response.status_code == 200
        listed = response.get_json()
        with engine.connect() as conn:
            envelopes = conn.scalars(select(state_meta.c.key).where(state_meta.c.key.startswith(ENVELOPE_KEY))).all()
            assert envelopes == ([] if sid is None else [ENVELOPE_KEY + sid])
        if sid is None:
            assert listed["sources"] == listed["secrets"] == []
            return
        source, = listed["sources"]
        assert source["source_id"] == sid
        assert [(v["id"], v["active_items"]) for v in source["vaults"]] == [(A, 1), (B, 0)]
        entry, = listed["secrets"]
        origin = entry["onepassword"]
        assert (entry["name"], origin["source_id"], origin["vault_id"], origin["item_id"]) == ("WORK", sid, A, LOGIN)
        return entry

    agent.failure = ("source.connect", "keychain_authorization_required")
    blocked = connect(SID)
    assert blocked.status_code == 409 and blocked.get_json()["code"] == "avault_authorization_required"
    inventory()
    status = owner.get(auth).get_json()
    assert status["required"] and status["attempt"] is None and "key authorize" not in mac.calls()
    assert owner.post(auth, headers=headers, json={}).status_code == 200
    deadline = time.monotonic() + 10
    while (status := owner.get(auth).get_json())["attempt"]["state"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert status["attempt"]["state"] == "succeeded" and not status["required"]
    assert mac.calls().count("key authorize") == 1
    agent.failure = None
    assert connect(SID).status_code == 200
    assert agent.calls[0]["approval"]["nonce"] != agent.calls[1]["approval"]["nonce"]
    assert inventory(SID)["onepassword"]["title"] == "Work"

    settings = {"tags": ["ops"], "policy": {"allowed_hosts": ["api.example.test"]}, "always_ask": True}
    assert owner.patch("/api/vault/secrets/WORK", headers=headers, json=settings).status_code == 200
    with engine.connect() as conn:
        original_id = conn.execute(select(vault_secrets.c.id)).scalar_one()

    def check_settings(sid):
        entry = inventory(sid)
        assert entry["tags"] == ["ops"] and entry["policy"]["always_ask"] is True
        assert entry["policy"]["allowed_hosts"] == ["api.example.test"]
        with engine.connect() as conn:
            assert conn.execute(select(vault_secrets.c.id)).scalar_one() == original_id
        return entry["onepassword"]["title"]

    agent.failure = ("source.connect", "token_refused")
    refused = connect(SECOND, SID)
    assert refused.status_code == 409 and refused.get_json()["code"] == "token_refused"
    assert check_settings(SID) == "Work"
    agent.failure = None
    agent.entries[A][0]["title"] = "Renamed"
    assert connect(SECOND, SID).status_code == 200
    assert check_settings(SECOND) == "Renamed"
    assert agent.calls[-1] == {"type": "source.forget", "source_id": SID}
    assert owner.delete(prefix + SECOND, headers=headers).status_code == 200
    inventory()
    assert agent.calls[-1] == {"type": "source.forget", "source_id": SECOND}


def test_avault_keychain_authorization_recovers_paused_platform_credentials(monkeypatch, tmp_path):
    """AUTH-SETUP-940: paused ref-backed platform -> /api/health needs_mac_approval -> Approve now -> recovered.

    Exercises the real HTTP health and authorization routes, real SystemSecretStore,
    and real Controller._recover_platform_credentials() reconciliation against an
    in-process fake avault honoring the 0.1.15 contract (exit 77 on unauthorized
    system seal/unseal, only explicit key authorize may grant access). Nothing here
    spawns a child process or touches a real macOS Keychain.
    """
    from config.v2_config import DiscordConfig, update_config_fields
    from core import internal_server
    from tests.scenario_harness.avault_keychain import use_fake_avault_on_mac
    from tests.test_controller_platform_reconcile import _controller, _Descriptor
    from vibe import api, internal_client, system_secrets as secrets
    from vibe.avault_agent import AvaultAgentError

    avault = use_fake_avault_on_mac(monkeypatch, tmp_path, version="0.1.15")
    avault.bind_in_process(monkeypatch)
    # Keep the resident-agent path off under the suite's no-process guard so
    # SystemSecretStore falls through to the real one-shot CLI contract above.
    monkeypatch.setattr(
        api._avault_agent_manager(),
        "ensure_running",
        lambda: (_ for _ in ()).throw(AvaultAgentError("disabled in no-process scenario")),
    )
    monkeypatch.setattr("core.controller.get_platform_descriptor", _Descriptor)

    # Seed an authorized installation with one sealed Slack token and one untouched Discord token.
    avault.flag("authorized", True)

    def seed(cfg):
        cfg.platforms.enabled = ["slack", "discord"]
        cfg.platforms.primary = "slack"
        cfg.discord = DiscordConfig(bot_token="fixture-discord-untouched")

    update_config_fields(seed)
    store = secrets.SystemSecretStore()
    store.put_and_commit({"sys.im.slack.default.bot_token": "xoxb-scenario-recovery-token"})
    saved = V2Config.load()
    persisted_before = store.config_path.read_bytes()

    # Revoke Keychain approval (e.g. re-signed avault upgrade) before booting the Controller.
    avault.flag("authorized", False)
    controller = _controller(secrets.controller_config(saved))
    assert "slack" not in controller.im_clients
    assert set(controller.im_clients) == {"discord", "avibe"}
    discord_client, web_client = controller.im_clients["discord"], controller.im_clients["avibe"]

    internal_app = internal_server.create_app(controller)

    async def health_identity():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=internal_app), base_url="http://test") as ic:
            return (await ic.get("/internal/health")).json()

    monkeypatch.setattr(internal_client, "health_identity", health_identity)
    client = app.test_client()
    headers = csrf_headers(client)

    initial_health = client.get("/api/health")
    assert initial_health.status_code == 200
    initial_body = initial_health.get_json()
    assert initial_body["ok"] is True
    assert initial_body["system_credentials"]["state"] == "needs_mac_approval"
    assert initial_body["system_credentials"]["affected_platforms"] == ["slack"]
    assert initial_body["system_credentials"]["remote_access"] == "ok"
    status = client.get("/api/vault/avault-authorization").get_json()
    assert status["required"] is True and status["attempt"] is None
    assert "key authorize" not in avault.calls()

    def run_authorize_attempt() -> dict:
        started = client.post("/api/vault/avault-authorization", json={}, headers=headers)
        assert started.status_code == 200, started.get_json()
        deadline = time.monotonic() + 10
        while (attempt := client.get("/api/vault/avault-authorization").get_json()["attempt"])["state"] == "running":
            assert time.monotonic() < deadline, attempt
            time.sleep(0.05)
        return attempt

    # Denied dialog: attempt reports failure with reason, Slack stays paused.
    avault.flag("deny", True)
    denied_attempt = run_authorize_attempt()
    assert denied_attempt["state"] == "failed"
    assert denied_attempt["reason"] == "not_completed"
    asyncio.run(controller._recover_platform_credentials())
    assert "slack" not in controller.im_clients
    denied_health = client.get("/api/health").get_json()
    assert denied_health["ok"] is True
    assert denied_health["system_credentials"]["state"] == "needs_mac_approval"
    assert denied_health["system_credentials"]["affected_platforms"] == ["slack"]
    assert denied_health["system_credentials"]["remote_access"] == "ok"

    # Approved dialog: attempt succeeds, controller reconciles Slack online, health clears.
    avault.flag("deny", False)
    approved_attempt = run_authorize_attempt()
    assert approved_attempt["state"] == "succeeded"
    assert client.get("/api/vault/avault-authorization").get_json()["required"] is False

    asyncio.run(controller._recover_platform_credentials())
    assert controller.im_clients["slack"].config.bot_token == "xoxb-scenario-recovery-token"
    assert controller.im_clients["discord"] is discord_client
    assert controller.im_clients["avibe"] is web_client
    recovered_health = client.get("/api/health").get_json()
    assert recovered_health["ok"] is True
    assert recovered_health["system_credentials"]["state"] == "ok"
    assert recovered_health["system_credentials"]["affected_platforms"] == []
    assert recovered_health["system_credentials"]["remote_access"] == "ok"
    assert avault.calls().count("key authorize") == 2
    assert store.config_path.read_bytes() == persisted_before


def test_vault_shared_setup_reload_policy_confirmation_and_last_delete_close_loop(monkeypatch):
    """AUTH-SETUP-167: setup-required -> durable setup -> reload -> proof -> zero items.

    Existing signing unit tests do not cross the management routes or reconcile
    setup acknowledgement with the sandbox's actual lingering establishing flag.
    The ceremony uses synthetic public registration/assertion bytes; verifier,
    transactions and HTTP serialization stay real. No browser consent is claimed.
    """
    import base64

    from sqlalchemy import select
    from storage import vault_policy, vault_service
    from storage.models import vault_auth_factors
    from storage.vault_crypto import Sealed
    from tests.vault_webauthn_helpers import WebAuthnTestCredential
    from vibe import api

    credential = WebAuthnTestCredential(rp_id="sandbox.avibe.bot", origin="https://sandbox.avibe.bot")
    monkeypatch.setattr(ui_server, "_vault_sandbox_webauthn_origin", lambda: credential.origin)
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="CONFIRM_KEY", kind="keypair", signer_kind="local",
            sealed=Sealed("synthetic", "nonce", "wrap"), policy={"always_ask": True}, public_meta={
                "signing_public_key": {"curve": "secp256k1", "public_key": "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"},
            })
    client = app.test_client()
    headers = csrf_headers(client)
    path = "/api/vault/secrets/CONFIRM_KEY/signing-policy"
    blocked = client.post(path + "/challenge", json={"always_ask": False}, headers=headers)
    assert blocked.status_code == 409 and blocked.get_json()["code"] == "vault_policy_setup_required"
    options = client.post("/api/vault/authz/factors/webauthn/options", json={}, headers=headers).get_json()
    registration = credential.registration_payload(challenge_id=options["challenge_id"], challenge_b64=options["webauthn"]["challenge"])
    setup = client.post("/api/vault/setup", json={"wrap_meta": credential.wrap_meta(), "authz_factor_registration": registration}, headers=headers)
    assert setup.status_code == 200
    root = setup.get_json()
    # Simulated page reload: another HTTP client reads only persisted state.
    client = app.test_client()
    headers = csrf_headers(client)
    assert client.get("/api/vault/vmk").get_json() == root
    with api._vault_engine().connect() as conn:
        factor_id = conn.execute(select(vault_auth_factors.c.id)).scalar_one()
    for count in (2, 3):
        context = client.post(path + "/challenge", json={"always_ask": False}, headers=headers).get_json()["context"]
        authorization = credential.assertion_authz(challenge_id=context["challengeId"], factor_id=factor_id,
            challenge_b64=base64.b64encode(vault_policy.challenge_bytes(context)).decode(), sign_count=count)
        payload = {"context": context, "authorization": authorization}
        lowered = client.post(path, json=payload, headers=headers)
        assert lowered.status_code == 200 and lowered.get_json()["secret"]["policy"]["always_ask"] is False
        assert client.post(path, json=payload, headers=headers).get_json()["code"] == "vault_policy_authz_used"
        if count == 2:
            assert client.patch("/api/vault/secrets/CONFIRM_KEY", json={"always_ask": True}, headers=headers).status_code == 200
            # Actual seal payload may still mark the VMK as establishing. The
            # Web adapter drops consumed registration but keeps exact root bytes.
            create = client.post("/api/vault/secrets", json={
                "name": "TEMP_PROTECTED", "protection": "protected", "establishing_vmk": True,
                "sealed": {"ciphertext": "synthetic", "nonce": "record-nonce", "wrap_meta": {
                    **credential.wrap_meta(), "wrapped_dek": "synthetic-dek", "dek_nonce": "record-dek-nonce",
                }},
            }, headers=headers)
            assert create.status_code == 200
            assert client.delete("/api/vault/secrets/TEMP_PROTECTED", headers=headers).status_code == 200
            assert client.get("/api/vault/vmk").get_json() == root
    with api._vault_engine().connect() as conn:
        factor = conn.execute(select(vault_auth_factors)).mappings().one()
        assert factor["disabled_at"] is None and factor["sign_count"] == 3


@pytest.mark.parametrize("operation", ["legacy", "single", "add", "replace", "revoke"])
def test_vault_passkey_change_replaces_live_policy_authority(operation):
    """AUTH-SETUP-960: fresh policy challenges accept every retained/new key, not a removed one."""
    import base64

    from storage import vault_policy, vault_service
    from storage.vault_crypto import Sealed
    from tests.test_vault_two_passkeys import Custody
    from tests.vault_passkey_change_helpers import ORIGIN, RP
    from tests.vault_webauthn_helpers import WebAuthnTestCredential
    from vibe import api

    flow = Custody()
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn, name="CONFIRM_KEY", kind="keypair", signer_kind="local", policy={"always_ask": True},
            sealed=Sealed("synthetic", "nonce", "wrap"), public_meta={"signing_public_key": {
                "curve": "secp256k1", "public_key": "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
            }},
        )
    first = (flow.old, flow.old_user["id"])
    path = "/api/vault/secrets/CONFIRM_KEY/signing-policy"
    enrollment = "/api/vault/authz/factors/webauthn"
    extra = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"authorization-only")
    options = flow.post(enrollment + "/options", {})
    auth = options["authorization"]
    registration = extra.registration_payload(challenge_id=options["challenge_id"], challenge_b64=options["webauthn"]["challenge"])
    registration["authz"] = flow.old.assertion_authz(
        challenge_id=auth["challenge_id"], factor_id=flow.status()["keys"][0]["id"],
        challenge_b64=auth["webauthn"]["challenge"], user_handle=first[1], sign_count=2,
    )
    extra_id = flow.post(enrollment, registration)["factor"]["id"]
    prior = flow.post(path + "/challenge", {"always_ask": False})["context"]
    assert {"factorId": extra_id, "credentialId": extra.credential_id_b64} in prior["factors"]
    removed = None
    if operation in ("legacy", "single"):
        if operation == "legacy":
            flow.post("commit", flow.stage(flow.authorize(flow.begin(count=3))))
        else:
            flow.start("replace")
            flow.post("commit", flow.verify_candidate(flow.candidate()))
        removed = first
        active = [(flow.new, flow.handle)]
    else:
        _, second_key = flow.add()
        second = (flow.new, flow.handle)
        active = [first, second]
        if operation == "add":
            active.append((extra, first[1]))
        else:
            # A challenge issued immediately before removal includes the outgoing key.
            prior = flow.post(path + "/challenge", {"always_ask": False})["context"]
            removed = second
            active = [first]
            flow.start("replace", second_key["id"])
            if operation == "revoke":
                flow.post("revoke", flow.candidate(revoke=True))
            else:
                flow.new = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"replacement-2")
                flow.post("commit", flow.verify_candidate(flow.candidate()))
                active.append((flow.new, flow.handle))
    assert flow.status()["protected_count"] == 1
    assert flow.status()["extra_authz_factor_count"] == int(operation == "add")

    def lower(context, factor_id, signer, status):
        credential, handle = signer
        authorization = credential.assertion_authz(
            challenge_id=context["challengeId"], factor_id=factor_id, sign_count=5,
            challenge_b64=base64.b64encode(vault_policy.challenge_bytes(context)).decode(),
            user_handle=handle,
        )
        return flow.post(path, {"context": context, "authorization": authorization}, status)

    if removed:
        previous = {f["credentialId"]: f["factorId"] for f in prior["factors"]}
        assert lower(prior, previous[removed[0].credential_id_b64], removed, 403)["code"] == "vault_policy_authz_invalid"
        assert lower(prior, extra_id, (extra, first[1]), 403)["code"] == "vault_policy_authz_invalid"
    for index, signer in enumerate(active):
        if index:
            assert flow.client.patch("/api/vault/secrets/CONFIRM_KEY", json={"always_ask": True}, headers=flow.headers).status_code == 200
        context = flow.post(path + "/challenge", {"always_ask": False})["context"]
        factors = {f["credentialId"]: f["factorId"] for f in context["factors"]}
        assert set(factors) == {credential.credential_id_b64 for credential, _ in active}
        factor_id = factors[signer[0].credential_id_b64]
        if removed:
            assert lower(context, factor_id, removed, 403)["code"] == "vault_policy_authz_invalid"
        assert lower(context, factor_id, signer, 200)["secret"]["policy"]["always_ask"] is False
    if operation == "revoke":
        assert flow.status()["revoke_rollback_pending"] is True  # Policy UV never proves the new VMK opened.


@pytest.mark.parametrize("resolution", ["resume", "cancel"])
def test_vault_passkey_deferred_verification_resume_and_cancel(resolution):
    """AUTH-SETUP-961: staged rotation survives deferred verification to commit or cancel cleanly."""
    import base64
    import json

    from storage import vault_policy, vault_service
    from storage.vault_crypto import Sealed
    from tests.test_vault_two_passkeys import Custody
    from vibe import api

    flow = Custody()
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn, name="CONFIRM_KEY", kind="keypair", signer_kind="local", policy={"always_ask": True},
            sealed=Sealed("synthetic", "nonce", "wrap"), public_meta={"signing_public_key": {
                "curve": "secp256k1", "public_key": "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
            }},
        )
        vault_service.create_secret(
            conn, name="STD_ITEM", kind="static", sealed=Sealed("std-ct", "std-nonce", "std-wrap"),
            protection="standard",
        )
    first = (flow.old, flow.old_user["id"])
    path = "/api/vault/secrets/CONFIRM_KEY/signing-policy"
    upgrade_challenge_path = "/api/vault/secrets/STD_ITEM/upgrade-protection/challenge"
    upgrade_payload = {"recipient_public_key": base64.b64encode(b"\x11" * 32).decode()}

    # Steps 1 + 2 complete and persist `/stage`, then verification is deferred (e.g. desktop focus loss).
    flow.start("add")
    staged = flow.post("stage", flow.candidate())
    assert json.loads(staged["staged_new_wrap_meta"]) == flow.replacement
    deferred_status = flow.status()
    assert deferred_status["staged_change_state"] is not None
    assert len(deferred_status["keys"]) == 1
    assert flow.client.get("/api/vault/vmk").get_json()["wrap_meta"] == json.dumps(flow.base)

    # While deferred, Standard-to-Protected upgrades are fenced by the active staged rotation.
    blocked_upgrade = flow.post(upgrade_challenge_path, upgrade_payload, 409)
    assert blocked_upgrade["code"] == "passkey_change_in_flight"

    def lower(context, factor_id, signer, status):
        credential, handle = signer
        authorization = credential.assertion_authz(
            challenge_id=context["challengeId"], factor_id=factor_id, sign_count=6,
            challenge_b64=base64.b64encode(vault_policy.challenge_bytes(context)).decode(),
            user_handle=handle,
        )
        return flow.post(path, {"context": context, "authorization": authorization}, status)

    if resolution == "resume":
        # User clicks "Test-open with new passkey" in a separate verification window -> commits cleanly.
        verify_context = staged["verify_context"]
        commit_res = flow.post("commit", {**flow.assertion(verify_context, verify=True), "tag2": flow.proof()})
        assert commit_res["changed"] is True
        after = flow.status()
        assert after["staged_change_state"] is None
        assert len(after["keys"]) == 2
        assert after["protected_count"] == 1
        assert json.loads(flow.client.get("/api/vault/vmk").get_json()["wrap_meta"]) == flow.replacement
        second = (flow.new, flow.handle)
        for index, signer in enumerate([first, second]):
            if index:
                assert flow.client.patch("/api/vault/secrets/CONFIRM_KEY", json={"always_ask": True}, headers=flow.headers).status_code == 200
            context = flow.post(path + "/challenge", {"always_ask": False})["context"]
            factors = {f["credentialId"]: f["factorId"] for f in context["factors"]}
            assert set(factors) == {first[0].credential_id_b64, second[0].credential_id_b64}
            assert lower(context, factors[signer[0].credential_id_b64], signer, 200)["secret"]["policy"]["always_ask"] is False
        assert flow.post(upgrade_challenge_path, upgrade_payload, 200)["ok"] is True
    else:
        # User cancels or Settings dismisses/unmounts -> scoped /cancel frees slot and preserves Key 1.
        cancelled = flow.post("cancel", {"rotation_id": flow.rotation_id})
        assert cancelled["ok"] is True
        after = flow.status()
        assert after["staged_change_state"] is None
        assert len(after["keys"]) == 1
        assert after["protected_count"] == 1
        assert json.loads(flow.client.get("/api/vault/vmk").get_json()["wrap_meta"]) == flow.base

        # Original Key 1 still authorizes live policy changes; Key 2 is never accepted.
        context = flow.post(path + "/challenge", {"always_ask": False})["context"]
        factors = {f["credentialId"]: f["factorId"] for f in context["factors"]}
        assert set(factors) == {first[0].credential_id_b64}
        assert lower(context, factors[first[0].credential_id_b64], first, 200)["secret"]["policy"]["always_ask"] is False

        # Slot is immediately free for Standard-to-Protected upgrades without waiting for 5-minute TTL expiry.
        assert flow.post(upgrade_challenge_path, upgrade_payload, 200)["ok"] is True


def test_vault_passkey_reset_reenrollment_restores_signing_policy(monkeypatch, tmp_path):
    """AUTH-SETUP-950: only explicit Owner reset forgets setup; replacement proof works.

    AUTH-SETUP-167 stops after last deletion, before any handle rotation or
    attempt to authorize an existing Standard key under replacement credentials.
    """
    import base64

    from storage import vault_policy, vault_service
    from storage.vault_crypto import Sealed
    from tests.vault_record_helpers import vault_member_request
    from tests.vault_webauthn_helpers import WebAuthnTestCredential
    from vibe import api

    member = vault_member_request(monkeypatch, tmp_path)
    origin = "https://sandbox.avibe.bot"
    monkeypatch.setattr(ui_server, "_vault_sandbox_webauthn_origin", lambda: origin)
    client = app.test_client()
    headers = csrf_headers(client)
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn, name="CONFIRM_KEY", kind="keypair", signer_kind="local", policy={"always_ask": True},
            sealed=Sealed("synthetic", "nonce", "wrap"), public_meta={"signing_public_key": {
                "curve": "secp256k1", "public_key": "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
            }},
        )

    def enroll(label):
        cred = WebAuthnTestCredential(rp_id="sandbox.avibe.bot", origin=origin, credential_id=label)
        options = client.post("/api/vault/authz/factors/webauthn/options", json={}, headers=headers).get_json()
        registration = cred.registration_payload(challenge_id=options["challenge_id"], challenge_b64=options["webauthn"]["challenge"])
        response = client.post("/api/vault/setup", headers=headers, json={
            "wrap_meta": cred.wrap_meta(), "authz_factor_registration": registration,
        })
        assert response.status_code == 200
        return cred, options["webauthn"]["user"], response.get_json()

    first, old_user, root = enroll(b"original")
    created = client.post("/api/vault/secrets", headers=headers, json={
        "name": "REMOVE", "protection": "protected",
        "sealed": {"ciphertext": "opaque", "nonce": "nonce", "wrap_meta": {
            **first.wrap_meta(), "wrapped_dek": "record", "dek_nonce": "n",
        }},
    })
    assert created.status_code == 200
    assert client.delete("/api/vault/secrets/REMOVE", headers=headers).status_code == 200
    reset = "/api/vault/passkey/reset"
    assert member("POST", reset, json={}).status_code == 403
    assert client.get("/api/vault/vmk").get_json() == root
    assert client.post(reset, headers=headers, json={}).status_code == 200

    client = app.test_client()
    headers = csrf_headers(client)
    assert client.get("/api/vault/vmk").get_json()["exists"] is False
    path = "/api/vault/secrets/CONFIRM_KEY/signing-policy"
    blocked = client.post(path + "/challenge", json={"always_ask": False}, headers=headers)
    assert blocked.status_code == 409 and blocked.get_json()["code"] == "vault_policy_setup_required"
    replacement, new_user, _ = enroll(b"replacement")
    assert new_user["id"] != old_user["id"]  # Display tags are not identifiers across resets.
    context = client.post(path + "/challenge", json={"always_ask": False}, headers=headers).get_json()["context"]
    factor, = context["factors"]
    authorization = replacement.assertion_authz(
        challenge_id=context["challengeId"], factor_id=factor["factorId"],
        challenge_b64=base64.b64encode(vault_policy.challenge_bytes(context)).decode(), sign_count=2,
    )
    lowered = client.post(path, json={"context": context, "authorization": authorization}, headers=headers)
    assert lowered.status_code == 200 and lowered.get_json()["secret"]["policy"]["always_ask"] is False


def test_vault_guided_setup_recovery_lost_reply_expired_registration_and_protected_create_close_loop(monkeypatch):
    """AUTH-SETUP-406: guided setup recovery -> same-setup retry after a lost reply; a refused
    (expired) registration persists nothing and a fresh ceremony then succeeds.

    The Web retries the exact uncommitted setup only when the commit got no answer, and starts a
    fresh ceremony after any server refusal. This drives both branches through the real management
    routes, registration-challenge expiry and persisted setup state, with synthetic WebAuthn bytes.
    """
    from sqlalchemy import func, select, update
    from storage.models import vault_auth_factors, vault_operation_challenges
    from tests.vault_webauthn_helpers import WebAuthnTestCredential
    from vibe import api

    credential = WebAuthnTestCredential(rp_id="sandbox.avibe.bot", origin="https://sandbox.avibe.bot")
    monkeypatch.setattr(ui_server, "_vault_sandbox_webauthn_origin", lambda: credential.origin)
    client = app.test_client()
    headers = csrf_headers(client)

    def factors() -> int:
        with api._vault_engine().connect() as conn:
            return conn.execute(select(func.count()).select_from(vault_auth_factors)).scalar_one()

    # Refused: the registration challenge is expired before the commit. Nothing persists.
    options = client.post("/api/vault/authz/factors/webauthn/options", json={}, headers=headers).get_json()
    # The first-time setup registration has its dedicated 30-minute window; do not regress it to
    # the 120-second fresh-authorization window used by existing-factor operations.
    expires_at = datetime.fromisoformat(options["expires_at"].replace("Z", "+00:00"))
    assert expires_at - datetime.now(timezone.utc) >= timedelta(seconds=1790)
    stale = credential.registration_payload(challenge_id=options["challenge_id"], challenge_b64=options["webauthn"]["challenge"])
    with api._vault_engine().begin() as conn:
        conn.execute(update(vault_operation_challenges).where(vault_operation_challenges.c.id == options["challenge_id"])
                     .values(expires_at="2000-01-01T00:00:00+00:00"))
    refused = client.post("/api/vault/setup", json={"wrap_meta": credential.wrap_meta(), "authz_factor_registration": stale}, headers=headers)
    assert refused.status_code == 403 and refused.get_json()["code"] == "invalid_protected_authz"
    assert client.get("/api/vault/vmk").get_json()["exists"] is False and factors() == 0
    # Retrying that same registration can never succeed: the Web must start a fresh ceremony.
    again = client.post("/api/vault/setup", json={"wrap_meta": credential.wrap_meta(), "authz_factor_registration": stale}, headers=headers)
    assert again.status_code == 403 and factors() == 0

    # Fresh ceremony: new options and registration; the commit's reply is lost, so the Web posts the
    # same setup again, which the server answers with the same durable root and no second factor.
    options = client.post("/api/vault/authz/factors/webauthn/options", json={}, headers=headers).get_json()
    registration = credential.registration_payload(challenge_id=options["challenge_id"], challenge_b64=options["webauthn"]["challenge"])
    payload = {"wrap_meta": credential.wrap_meta(), "authz_factor_registration": registration}
    first = client.post("/api/vault/setup", json=payload, headers=headers)
    assert first.status_code == 200
    retried = client.post("/api/vault/setup", json=payload, headers=headers)
    assert retried.status_code == 200 and retried.get_json() == first.get_json()
    assert factors() == 1
    # The durable setup is now complete: the first protected create reuses the root and sends no
    # registration proof, even though this scenario only models the opaque browser seal payload.
    created = client.post("/api/vault/secrets", json={
        "name": "AFTER_SETUP",
        "protection": "protected",
        "sealed": {"ciphertext": "synthetic", "nonce": "record-nonce", "wrap_meta": {
            **credential.wrap_meta(), "wrapped_dek": "synthetic-dek", "dek_nonce": "record-dek-nonce",
        }},
    }, headers=headers)
    assert created.status_code == 200, created.get_json()
    assert factors() == 1
    # Another tab's different setup after that is refused as already initialized.
    other = WebAuthnTestCredential(rp_id="sandbox.avibe.bot", origin="https://sandbox.avibe.bot")
    options = client.post("/api/vault/authz/factors/webauthn/options", json={}, headers=headers).get_json()
    late = client.post("/api/vault/setup", json={"wrap_meta": other.wrap_meta(), "authz_factor_registration": other.registration_payload(
        challenge_id=options["challenge_id"], challenge_b64=options["webauthn"]["challenge"])}, headers=headers)
    assert late.status_code == 409 and late.get_json()["code"] == "vault_already_initialized"
    assert client.get("/api/vault/vmk").get_json() == first.get_json() and factors() == 1


@pytest.mark.parametrize("first_outcome", ["lost_reply", "pending"])
def test_desktop_enrollment_recovery_and_relogin_closed_loop(desktop_host, monkeypatch, first_outcome):
    """AUTH-SETUP-172, AUTH-SETUP-174: lost reply -> recovered pair -> Off -> relogin.

    The real HTTP/config/recovery owners run; the backend and connector are
    fixture peers. Actual cross-product transport evidence belongs to S1.
    """
    from tests.test_desktop_local_instance import _prepare, _pair_body
    from tests.test_pairing_recovery import _response

    starts = []
    def start(config):
        starts.append(config.remote_access.vibe_cloud.instance_id)
        assert config.remote_access.vibe_cloud.enabled
        remote_access._connector_requested_path().touch()
        return {"ok": True, "running": True}
    monkeypatch.setattr(remote_access, "start", start)
    prepared = _prepare(desktop_host).get_json()
    calls = []

    def redeem(_url, payload, **_kwargs):
        saved, error = remote_access._read_pending_pairing_record()
        assert error is None and saved["redeem_request"] == payload
        calls.append(dict(payload))
        if len(calls) == 1:
            if first_outcome == "pending":
                raise remote_access.BackendRequestError(409, {
                    "error": "pairing_redeem_pending", "retry_after_seconds": 1,
                })
            raise OSError("fixture dropped reply after device creation")
        return _response("唯一实例")

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    first = desktop_host.post("/api/remote-access/vibe-cloud/pair",
                              json=_pair_body(prepared), headers=csrf_headers(desktop_host))
    assert first.get_json()["pairing"]["recoverable"] is True
    assert first.status_code == 400
    if first_outcome == "pending":
        assert first.get_json() == {
            "ok": False, "error": "pairing_redeem_pending", "status": 409,
            "retry_after_seconds": 1,
            "pairing": {"ok": False, "recoverable": True, "cause": "pairing_redeem_pending"},
        }
    snapshot = desktop_host.get("/api/desktop/local-instance").get_json()
    assert snapshot["enrollment"]["state"] == "redeeming"
    assert calls[0]["redeem_request_id"] not in json.dumps(snapshot)
    assert calls[0]["pairing_key"] not in json.dumps(snapshot)
    # No UI-provided key, no memory cache, and no recomputed device/origin inputs.
    client = ui_server.app.test_client()
    resumed = client.post("/api/remote-access/vibe-cloud/pair", json={"pairing_key": ""},
                          headers=csrf_headers(client))
    assert resumed.status_code == 200, resumed.get_json()
    assert calls[0] == calls[1]
    assert client.get("/api/desktop/local-instance").get_json()["pairing"]["instance_id"] == "唯一实例"
    assert V2Config.load().remote_access.vibe_cloud.instance_secret == "fixture-secret-唯一实例"
    assert not remote_access._pending_pairing_path().exists()


    assert starts == ["唯一实例"]
    # stop() owns durable intent. No connector was launched by this fixture.
    assert remote_access.stop()["ok"]
    before = V2Config.load().remote_access
    relogin = _prepare(client).get_json()
    assert relogin["operation_id"] is None
    assert relogin["local"]["remote_access"]["requested"] is False
    assert V2Config.load().remote_access == before
    assert starts == ["唯一实例"]


def test_antigravity_auth_settings_and_passive_status_closed_loop(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-932 — Antigravity HTTP settings save, passive status, ADC check, and API-key removal."""
    from core import agent_auth_service
    from core.command_runner import SupervisedCommandResult
    from vibe import api, cli_health, internal_client

    fake_home = tmp_path / "home"
    fake_home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)

    selected = tmp_path / "bin" / "agy"
    selected.parent.mkdir(parents=True, exist_ok=True)
    selected.write_text("#!/bin/sh\necho 1.5.16\n", encoding="utf-8")
    selected.chmod(0o755)

    async def fake_cli_probe(*, command, **_kwargs):
        assert command == [str(selected), "--version"]
        return SupervisedCommandResult(stdout="1.5.16\n", stderr="", exit_code=0, timed_out=False)

    monkeypatch.setattr(cli_health, "run_supervised_command", fake_cli_probe)

    config = V2Config.default()
    config.agents.antigravity.enabled = True
    config.agents.antigravity.cli_path = str(selected)
    config.agents.antigravity.auth_mode = "oauth-personal"
    config.save()

    probe_state = {"authenticated": False, "calls": []}

    async def fake_passive_probe(binary, *, config=None, auth_mode=None, **_kwargs):
        probe_state["calls"].append(
            {
                "binary": binary,
                "auth_mode": auth_mode,
                "api_key": getattr(config, "api_key", None),
                "base_url": getattr(config, "base_url", None),
                "gcp_project": getattr(config, "gcp_project", None),
            }
        )
        return {
            "ok": True,
            "authenticated": probe_state["authenticated"],
            "credentials_present": probe_state["authenticated"],
            "catalog_available": False,
            "inference_verified": False,
            "uncertain": False,
            "auth_methods": list(agent_auth_service.ANTIGRAVITY_AUTH_MODES),
            "supports_logout": True,
            "error": None if probe_state["authenticated"] else "not_logged_in",
        }

    monkeypatch.setattr(agent_auth_service, "probe_antigravity_passive_status", fake_passive_probe)
    monkeypatch.setattr(api, "restart_backend", lambda *_args, **_kwargs: {"ok": True})
    monkeypatch.setattr(
        internal_client,
        "backend_application",
        AsyncMock(return_value={"status_code": 200, "body": {"ok": True, "state": "applied", "controller_pid": 99}}),
    )
    monkeypatch.setattr(api, "_backend_apply_receipts", {})

    client = app.test_client()
    headers = csrf_headers(client)
    runner = ScenarioRunner(SimpleNamespace())

    def initial_passive_unauthenticated(_h):
        auth = client.get("/api/backend/antigravity/auth").get_json()
        assert auth["ok"] is True
        assert auth["authenticated"] is False
        assert auth["catalog_available"] is False
        assert auth["inference_verified"] is False
        conn = client.get("/api/backend/antigravity/connection").get_json()
        assert conn["auth"] == "none" and conn["ready"] is False

    def save_api_key_and_read_back(_h):
        saved = client.post(
            "/api/backend/antigravity/auth",
            json={
                "auth_mode": "gemini-api-key",
                "api_key": "AIza-scenario-key-5678",
                "base_url": "https://relay.scenario.test/v1",
            },
            headers=headers,
        ).get_json()
        assert saved["ok"] is True
        assert saved["auth_mode"] == "gemini-api-key"
        assert saved["has_api_key"] is True
        assert saved["base_url"] == "https://relay.scenario.test/v1"
        assert "AIza-scenario-key-5678" not in json.dumps(saved)
        assert not (fake_home / ".gemini").exists()

        probe_state["authenticated"] = True
        auth = client.get("/api/backend/antigravity/auth").get_json()
        assert auth["authenticated"] is True
        assert auth["active_auth_mode"] == "gemini-api-key"
        assert auth["catalog_available"] is False
        assert auth["inference_verified"] is False
        conn = client.get("/api/backend/antigravity/connection").get_json()
        assert conn["auth"] == "api_key" and conn["ready"] is True

    def save_agent_platform_and_detect_adc(_h):
        saved = client.post(
            "/api/backend/antigravity/auth",
            json={
                "auth_mode": "agent-platform",
                "gcp_project": "proj-scenario",
                "gcp_location": "us-central1",
            },
            headers=headers,
        ).get_json()
        assert saved["ok"] is True
        assert saved["adc_present"] is False
        assert saved["adc_command"] == agent_auth_service.ANTIGRAVITY_ADC_LOGIN_COMMAND

        adc_path = fake_home / ".config" / "gcloud" / "application_default_credentials.json"
        adc_path.parent.mkdir(parents=True, exist_ok=True)
        adc_path.write_text('{"type":"authorized_user"}', encoding="utf-8")
        auth = client.get("/api/backend/antigravity/auth").get_json()
        assert auth["cli_installed"] is True
        assert auth["cli_version"] == "1.5.16"
        assert auth["adc_present"] is True
        assert auth["adc_command"] is None
        assert auth["gcp_project"] == "proj-scenario"

    def remove_api_key_resets_fields(_h):
        removed = client.post(
            "/api/backend/antigravity/auth/api-key/remove",
            json={},
            headers=headers,
        ).get_json()
        assert removed["ok"] is True
        persisted = V2Config.load().agents.antigravity
        assert persisted.api_key is None
        assert persisted.base_url is None

    steps = [
        ("initial-passive", initial_passive_unauthenticated),
        ("save-api-key", save_api_key_and_read_back),
        ("save-agent-platform", save_agent_platform_and_detect_adc),
        ("remove-api-key", remove_api_key_resets_fields),
    ]
    asyncio.run(runner.run(*(ScenarioStep(name, fn) for name, fn in steps)))
    ScenarioExpect.step_history(runner, [name for name, _ in steps])


@pytest.mark.parametrize("version", ["1.5.27", "1.5.28"])
def test_antigravity_auth_error_recovery_and_explicit_probe_closed_loop(monkeypatch, tmp_path, version):
    """Scenario: AUTH-SETUP-931 — recovery, probe, manual-link Web re-login, callback URL and catalog cutover."""
    from tests.helpers.antigravity_harness import FakeAgyAuthFixture
    from modules.im import MessageContext
    import httpx
    from vibe import api

    fake_agy = FakeAgyAuthFixture(tmp_path)
    config = V2Config.default()
    config.agents.antigravity.enabled = True
    config.agents.antigravity.cli_path = str(fake_agy.binary)
    config.agents.antigravity.auth_mode = "oauth-personal"
    config.save()

    sent_buttons = []

    class _ImStub:
        async def send_message(self, _ctx, _text):
            return "m-plain"

        async def send_message_with_buttons(self, _ctx, text, keyboard):
            sent_buttons.append((text, keyboard.buttons[0][0].callback_data))
            return "m-btn"

    controller = SimpleNamespace(
        config=config,
        im_client=_ImStub(),
        emit_agent_message=AsyncMock(),
        agent_service=None,
        session_handler=None,
    )
    service = AgentAuthService(controller)
    service._post_web_success_hook = lambda _backend: None
    monkeypatch.setattr(api, "_get_oauth_service", lambda: service)

    from modules.agents import acp
    from tests.helpers.acp_probe_stub import make_probe_client

    # This suite forbids child processes. Reuse the agy fixture's state and
    # protocol script through the existing in-process transport boundary.
    choices = [{"value": "gemini-4-neon"}]
    Client, observed = make_probe_client(
        options=[{"id": "model", "category": "model", "currentValue": "gemini-4-neon", "options": choices}],
        chunks=[("sess-probe-1", "echo:Hi")],
        authenticated=lambda: json.loads(fake_agy.state_file.read_text())["authenticated"],
    )
    class LoginProbeClient(Client):
        auth_methods = [{"id": "oauth-personal"}]
        supports_logout = False
        supports_list = True
        agent_info = {"version": "fixture"}

        async def session_list(self):
            if not json.loads(fake_agy.state_file.read_text())["authenticated"]:
                raise acp.AcpRpcError(acp.ACP_AUTH_REQUIRED, "Authentication required")
            return {"sessions": []}

    monkeypatch.setattr(acp, "AcpClient", LoginProbeClient)
    ctx = MessageContext(user_id="u1", channel_id="c1", platform="slack")

    async def _run():
        recovered = await service.maybe_emit_auth_recovery_message(
            ctx,
            "antigravity",
            "ACP RPC error -32000: Authentication required",
        )
        assert recovered is True
        assert sent_buttons and sent_buttons[-1][1] == "auth_setup:antigravity"

        fake_agy.set_state(authenticated=False)
        r_auth = await service.test_web_auth("antigravity", model="gemini-4-neon")
        assert r_auth["ok"] is False
        assert r_auth["authenticated"] is False
        assert r_auth["catalog_available"] is False
        assert r_auth["inference_verified"] is False

        fake_agy.set_state(authenticated=True)
        r_bad_model = await service.test_web_auth("antigravity", model="unknown-model")
        assert r_bad_model["ok"] is False
        assert r_bad_model["authenticated"] is True
        assert r_bad_model["catalog_available"] is True
        assert r_bad_model["inference_verified"] is False

        r_ok = await service.test_web_auth("antigravity", model="gemini-4-neon")
        assert r_ok["ok"] is True
        assert r_ok["authenticated"] is True
        assert r_ok["catalog_available"] is True
        assert r_ok["inference_verified"] is True
        assert "echo:Hi" in r_ok["excerpt"]

        from modules.agents.antigravity.models import read_antigravity_live_models

        assert read_antigravity_live_models(config) is None  # The live probe succeeded, but OAuth has no account key.
        assert api.antigravity_models(schedule_refresh=False)["models"] == ["gemini-4-neon"]
        choices.append({"value": "gemini-4-carbon"})
        observed["prompt_called"] = False
        # Exercise the Web wire contract with valid credentials: the HTTP
        # start must publish the CLI URL and accept code before committing.
        process = FakeProcess()
        login_url = "https://accounts.google.com/o/oauth2/auth?state=scenario-relogin"
        process.stdout = SimpleNamespace(readline=AsyncMock(side_effect=[
            f"Open URL: {login_url}\nPaste code: ".encode(), b"",
        ]))
        codes = []

        def accept_code(payload):
            codes.append(payload)
            process.finish()

        process.stdin = SimpleNamespace(
            is_closing=lambda: False, write=accept_code, drain=AsyncMock(),
        )
        from vibe import cli_health

        monkeypatch.setattr(cli_health, "probe_cli", AsyncMock(return_value=cli_health.CliHealth(
            True, str(fake_agy.binary), "ok", version=version,
        )))
        # AUTH-SETUP-931: both versions must present a link without opening the system browser.
        async def launch(*command, **kwargs):
            if version == "1.5.28":
                assert command == (str(fake_agy.binary), "login", "--no-browser")
                assert "avibe-agy-login-" not in kwargs["env"]["PATH"]
            else:
                assert command == (str(fake_agy.binary), "acp", "--login", "--disable-telemetry")
            assert kwargs["stdin"] == asyncio.subprocess.PIPE
            assert kwargs["stdout"] == asyncio.subprocess.PIPE
            assert kwargs["stderr"] == asyncio.subprocess.STDOUT
            if version == "1.5.27" and os.name != "nt":
                from pathlib import Path
                directory = Path(kwargs["env"]["PATH"].split(os.pathsep)[0])
                assert directory.name.startswith("avibe-agy-login-")
                assert all((directory / name).is_file() for name in ("open", "xdg-open"))
            return process

        start_login = AsyncMock(side_effect=launch)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", start_login)
        monkeypatch.setattr(os, "openpty", lambda: pytest.fail("Login must not open a PTY/browser"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            token = (await client.get("/api/csrf-token")).json()["csrf_token"]
            client.cookies.set("vibe_csrf_token", token, domain="localhost")
            headers = {"Origin": "http://localhost", "X-Vibe-CSRF-Token": token}
            base = "/api/backend/antigravity/auth/oauth"
            started = (await client.post(f"{base}/start", headers=headers, json={
                "force_reset": False, "auth_mode": "oauth-personal",
            })).json()
            assert started["ok"] is True
            flow_id = started["flow_id"]
            try:
                for _ in range(100):
                    status = (await client.get(f"{base}/status/{flow_id}")).json()
                    if status.get("url"):
                        break
                    await asyncio.sleep(0.01)
                assert status["state"] == "awaiting_code" and status["url"] == login_url
                assert status["authorization_completed"] is False
                start_login.assert_awaited_once()
                assert process.returncode is None and not process.stdin.is_closing()
                invalid = (await client.post(f"{base}/submit-code", headers=headers, json={
                    "flow_id": flow_id, "code": "https://antigravity.google/oauth-callback?state=scenario",
                })).json()
                assert invalid == {"ok": False, "error": "invalid_format"} and codes == []
                submitted = (await client.post(f"{base}/submit-code", headers=headers, json={
                    "flow_id": flow_id, "code": "  https://antigravity.google/oauth-callback?code=replacement-account-code&state=scenario  ",
                })).json()
                assert submitted == {"ok": True} and codes == [b"replacement-account-code\n"]
                for _ in range(100):
                    status = (await client.get(f"{base}/status/{flow_id}")).json()
                    if status["state"] in {"success", "failed"}:
                        break
                    await asyncio.sleep(0.01)
                assert status["state"] == "success" and status["authorization_completed"] is True
                assert V2Config.load().agents.antigravity.auth_mode == "oauth-personal"
                assert read_antigravity_live_models(config) is None
                menu = (await client.get("/api/antigravity/models")).json()
                assert menu["models"] == ["gemini-4-neon", "gemini-4-carbon"]
                assert not observed["prompt_called"]
            finally:
                await service.cancel_web_flow(flow_id)

        for command, env in observed["commands"]:
            assert "--dangerously-skip-permissions" not in command and "--disable-telemetry" in command
            assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"

    asyncio.run(_run())


def test_owner_unbind_survives_a_lost_reply_and_clears_on_the_exact_receipt(pairing_host, monkeypatch):
    """Scenario: AUTH-SETUP-930"""
    import http.client
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import binding_admission, desktop_local_instance, direct_certificates, remote_access, ui_server

    root, _ = pairing_host
    assert remote_access.pair("key_A", "https://avibe.bot")["ok"]
    desktop_local_instance.ensure_installation_id()
    workspace = root / "untouched-workspace"
    workspace.write_text("keep")
    stopped = []
    monkeypatch.setattr(remote_access, "stop", lambda cfg: stopped.append(binding_admission.reset_in_progress()) or {"ok": True})
    monkeypatch.setattr(remote_access, "_stop_direct_lifecycle_before_pairing_discard", lambda cfg: None)
    monkeypatch.setattr(direct_certificates, "discard_direct_certificates", lambda: None)
    monkeypatch.setattr(remote_access, "_validated_backend_proxy_url", lambda url: None)
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda: None)
    from vibe import permissions

    def offline(*args, **kwargs):
        raise permissions.PermissionsError("offline")  # The Devices list reads no account here.

    monkeypatch.setattr(permissions, "get_current_permissions", offline)
    posts = []

    class Issuer:
        def connect(self):
            pass

        def request(self, method, path, *, body, headers):
            posts.append((method, path, body, headers["X-Vibe-Device-Secret"]))

        def getresponse(self):
            if len(posts) == 1:
                raise http.client.RemoteDisconnected()
            data = {"status": "unbound", **json.loads(posts[-1][2]), "release_at": "2026-12-25T00:00:00Z"}
            return SimpleNamespace(status=200, read=lambda size: json.dumps(data).encode(),
                                   getheader=lambda key: {"Content-Type": "application/json"}.get(key))

        def close(self):
            pass

    monkeypatch.setattr(remote_access, "_validated_backend_connections", lambda *args: [Issuer()])
    browser = ui_server.app.test_client()
    headers = csrf_headers(browser)
    preview = browser.post("/api/remote-access/unbind/preview", headers=headers, json={})
    assert preview.status_code == 200 and not posts
    committed = browser.post("/api/remote-access/unbind/commit", headers=headers,
                             json={"confirmation_id": preview.get_json()["confirmation_id"]})
    assert committed.status_code == 202 and stopped == [True] and not posts
    assert browser.get("/api/devices").get_json()["unbind"] == {"state": "unbinding"}
    remote_access._drive_pending_pairing()
    assert len(posts) == 1 and V2Config.load().remote_access.vibe_cloud.instance_id == "inst_A"
    remote_access._drive_pending_pairing()
    assert len(posts) == 2 and posts[0] == posts[1]
    assert posts[0][:2] == ("POST", "/api/v1/paired-instance/unbind")
    assert not binding_admission.reset_in_progress()
    assert not V2Config.load().remote_access.vibe_cloud.instance_id
    assert desktop_local_instance._installation_id() is None and workspace.read_text() == "keep"
    # The completion names the old domain and the date avibe.bot froze with its receipt.
    assert browser.get("/api/devices").get_json()["unbind"] == {
        "state": "unbound", "host": "fixture.avibe.bot", "release_at": "2026-12-25T00:00:00Z"}


@pytest.mark.asyncio
async def test_abandoned_web_login_can_restart_and_complete(monkeypatch):
    """AUTH-SETUP-934: returning to Settings recovers without an old flow id.

    The API must return a fresh usable flow and commit its successful login;
    unit ownership tests cannot cover the public start/status response loop.
    """
    from vibe import api as vibe_api

    harness = AuthSetupScenarioHarness()
    service = harness.service
    processes = []

    async def spawn(**_kwargs):
        process = FakeProcess()
        process.stdout.readline.side_effect = [
            b"https://auth.openai.com/codex/device\n", b"ABCD-12345\n", b"",
        ]
        processes.append(process)
        return process

    service._start_codex_process = spawn
    service._verify_web_login = AsyncMock(return_value=(True, "signed in"))
    service._invoke_post_web_success_hook = AsyncMock()
    monkeypatch.setattr(vibe_api, "_get_oauth_service", lambda: service)

    first = await vibe_api.start_oauth_web_async("codex", force_reset=False)
    assert first["ok"] is True
    old = service._flows_by_id[first["flow_id"]]
    await old.reader_task
    assert vibe_api.get_oauth_web_status(old.flow_id)["state"] == "awaiting_code"
    # Closing the browser sends no cancel request. Return with no stored flow id.
    second = await vibe_api.start_oauth_web_async("codex", force_reset=False)
    assert second["ok"] is True
    assert second["flow_id"] != first["flow_id"]
    new = service._flows_by_id[second["flow_id"]]
    try:
        await new.reader_task
        status = vibe_api.get_oauth_web_status(new.flow_id)
        assert status["state"] == "awaiting_code"
        assert status["url"] == "https://auth.openai.com/codex/device"
        assert old.state == "cancelled"
        assert processes[0].terminate_calls == 1
        processes[1].finish()
        await new.waiter_task
        status = vibe_api.get_oauth_web_status(new.flow_id)
        assert status["state"] == "success"
        assert status["authorization_completed"] is True
        assert V2Config.load().agents.codex.auth_mode == "oauth"
        service._invoke_post_web_success_hook.assert_awaited_once_with("codex", persist=False)
    finally:
        await service.cancel_web_flow(new.flow_id)


def _voice_hardware_codec(monkeypatch):
    """This machine's libopus stands in for the installed codec: this suite forbids the installer's
    load probe (a child process), so the scenarios name the library directly."""
    import ctypes.util

    from core import voice_codec_runtime

    try:
        found = ctypes.util.find_library("opus")
    except AssertionError:  # Linux resolves names through a child process, which this suite forbids.
        found = None
    if not found or not Path(found).is_absolute():
        pytest.skip("no libopus resolvable here without a child process")
    monkeypatch.setattr(voice_codec_runtime, "verified_library", lambda: Path(found))
    return Path(found)


def _voice_hardware_plugin(monkeypatch):
    pytest.importorskip("audioop")
    _voice_hardware_codec(monkeypatch)
    monkeypatch.syspath_prepend(str(ROOT / "packaging" / "avibe-device"))
    from tests.test_device_pairing_v2 import Device, _pinned_context, _port

    return Device, _pinned_context, _port


async def _voice_hardware_listener(root, port):
    from avibe_device.v2_server import serve_v2

    stopped, ready = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(serve_v2(root, bind="127.0.0.1", port=port, stopped=stopped, host=object(),
                                        ready=ready))
    await asyncio.wait_for(ready.wait(), 10)
    return stopped, task


def test_voice_hardware_code_pairing_closed_loop(monkeypatch):
    """AUTH-SETUP-937."""
    Device, pinned, free_port = _voice_hardware_plugin(monkeypatch)
    import aiohttp
    from avibe_device import v2_service
    from avibe_device.v2 import Identity

    async def scenario(root: Path):
        port = free_port()
        stopped, task = await _voice_hardware_listener(root, port)
        board = Device(Identity(root).fingerprint())
        base = f"https://127.0.0.1:{port}/device/v2"
        async with aiohttp.ClientSession() as client:
            async with client.post(base + "/claim", json=board.claim_body(), ssl=pinned(root)) as reply:
                shown = await reply.json()
            assert shown["state"] == "code" and v2_service.status(root)["paired"] is False
            assert v2_service.bind(root, code=shown["code"], bot="main")["binding"]["device_id"] == board.device_id
            stopped.set()
            await task
            stopped, task = await _voice_hardware_listener(root, port)  # The device never saw "bound".
            try:
                async with client.post(base + "/claim", json=board.claim_body(), ssl=pinned(root)) as reply:
                    assert await reply.json() == {"state": "bound"}
                async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pinned(root)) as ws:
                    await ws.close()
                status = v2_service.status(root)
                assert status["binding"]["confirmed_at"] is not None
                assert shown["code"] not in json.dumps(status) and board.public not in json.dumps(status)
            finally:
                stopped.set()
                await task

    with tempfile.TemporaryDirectory(prefix="avsc-", dir="/tmp") as root:
        asyncio.run(scenario(Path(root)))


def test_voice_hardware_pairing_refusals_closed_loop(monkeypatch):
    """AUTH-SETUP-938."""
    Device, pinned, free_port = _voice_hardware_plugin(monkeypatch)
    import aiohttp
    from avibe_device import v2_service
    from avibe_device.v2 import FAILURE_LIMIT, Identity, PairingError

    async def scenario(root: Path):
        other = root / "other"
        port, other_port = free_port(), free_port()
        stopped, task = await _voice_hardware_listener(root, port)
        other_stopped, other_task = await _voice_hardware_listener(other, other_port)
        board = Device(Identity(root).fingerprint())
        neighbor = Device(Identity(other).fingerprint())
        base = f"https://127.0.0.1:{port}/device/v2"
        try:
            async with aiohttp.ClientSession() as client:
                with pytest.raises(aiohttp.ClientConnectorCertificateError):
                    await client.post(base + "/claim", json=board.claim_body(), ssl=pinned(other))
                async with client.post(base + "/claim", json=board.claim_body(), ssl=pinned(root)) as reply:
                    code = (await reply.json())["code"]
                # The other instance is running and has a live request of its own; this instance's
                # code still means nothing there, and its own pending request is untouched.
                async with client.post(f"https://127.0.0.1:{other_port}/device/v2/claim",
                                       json=neighbor.claim_body(), ssl=pinned(other)) as reply:
                    neighbor_code = (await reply.json())["code"]
                if neighbor_code != code:
                    with pytest.raises(PairingError, match="wrong_or_expired"):
                        v2_service.bind(other, code=code, bot="main")
                assert v2_service.status(other)["paired"] is False
                assert v2_service.bind(other, code=neighbor_code, bot="main")["binding"]["device_id"] == (
                    neighbor.device_id)
                wrong = f"{(int(code) + 1) % 10**6:06d}"
                for _ in range(FAILURE_LIMIT):
                    with pytest.raises(PairingError, match="wrong_or_expired"):
                        v2_service.bind(root, code=wrong, bot="main")
                with pytest.raises(PairingError, match="too_many_attempts"):
                    v2_service.bind(root, code=code, bot="main")
                # The lockout ends with time (simulated here); the live code died with it.
                row_path = root / "v2.json"
                row = json.loads(row_path.read_text())
                row["locked_until"] = 0
                row_path.write_text(json.dumps(row))
                with pytest.raises(PairingError, match="wrong_or_expired"):
                    v2_service.bind(root, code=code, bot="main")
                async with client.post(base + "/claim", json=board.claim_body(), ssl=pinned(root)) as reply:
                    fresh = (await reply.json())["code"]
                v2_service.bind(root, code=fresh, bot="main")
                headers = board.ws_headers()
                async with client.ws_connect(base + "/ws", headers=headers, ssl=pinned(root)) as ws:
                    await ws.close()
                with pytest.raises(aiohttp.WSServerHandshakeError):
                    await client.ws_connect(base + "/ws", headers=headers, ssl=pinned(root))
                intruder = Device(board.fingerprint)
                async with client.post(base + "/claim", json=intruder.claim_body(), ssl=pinned(root)) as reply:
                    assert reply.status == 409
                v2_service.unpair(root, binding_id=v2_service.status(root)["binding"]["binding_id"])
                async with client.post(base + "/claim", json=board.claim_body(), ssl=pinned(root)) as reply:
                    assert (await reply.json())["state"] == "code"  # Asks again; only a new code.
                assert v2_service.status(root)["paired"] is False
                with pytest.raises(PairingError, match="binding_changed"):
                    v2_service.unpair(root, binding_id="0" * 32)
        finally:
            stopped.set()
            other_stopped.set()
            await task
            await other_task

    with tempfile.TemporaryDirectory(prefix="avsc-", dir="/tmp") as root:
        asyncio.run(scenario(Path(root)))


def test_owner_pairs_voice_hardware_through_settings_closed_loop(monkeypatch, tmp_path, caplog):
    """AUTH-SETUP-939."""
    pytest.importorskip("audioop")
    library = _voice_hardware_codec(monkeypatch)
    monkeypatch.syspath_prepend(str(ROOT / "packaging" / "avibe-device"))
    import threading
    import types

    from vibe import voicebox_settings

    plugin, reason = voicebox_settings.load_plugin()
    assert plugin is not None, f"in-repo plugin does not satisfy the settings contract: {reason}"
    import aiohttp
    from avibe_device.v2 import Identity
    from avibe_device.v2_server import serve_v2
    from tests.test_device_pairing_v2 import Device, _pinned_context, _port
    from tests.test_member_management_parity import management_http as connector

    class InThreadListener:
        """The plugin's real listener, served from a thread: auth scenarios forbid child processes,
        so only the detached spawn is replaced; status, bind, unpair and the TLS listener are real."""

        def __init__(self):
            self.thread = self.loop = self.stopped = None

        def start(self, root, *, bind, port):
            ready = threading.Event()

            def run():
                self.loop = asyncio.new_event_loop()
                self.stopped = asyncio.Event()

                async def serve():
                    started = asyncio.Event()
                    waiter = asyncio.ensure_future(started.wait())
                    waiter.add_done_callback(lambda _: ready.set())
                    await serve_v2(root, bind=bind, port=_port(), stopped=self.stopped, host=object(), ready=started)

                self.loop.run_until_complete(serve())
                self.loop.close()

            self.thread = threading.Thread(target=run, daemon=True)
            self.thread.start()
            assert ready.wait(10)
            return plugin.status(root)

        def stop(self, root):
            if self.thread is not None:
                self.loop.call_soon_threadsafe(self.stopped.set)
                self.thread.join(10)
                self.thread = None
            return plugin.status(root)

    spawn = InThreadListener()
    service = types.SimpleNamespace(**{name: getattr(plugin, name) for name in plugin.OPERATIONS})
    service.start, service.stop = spawn.start, spawn.stop
    monkeypatch.setattr(voicebox_settings, "load_plugin", lambda: (service, None))
    from core import bots as bot_module
    from core import voice_codec_runtime

    # The codec contract as Desktop answers it: shipped, off until the Owner installs it. Installing
    # really runs as the background job the page polls; only its load probe is this suite's stand-in.
    codec_state = {"state": "missing"}

    def codec_status():
        return {"state": codec_state["state"], "source": "shipped",
                "version": "1.5.2" if codec_state["state"] == "installed" else None, "download_size": None}

    def codec_install(progress=lambda step: None):
        for step in ("verify", "enable"):
            progress(step)
        codec_state["state"] = "installed" if library.is_file() else "missing"
        return {"ok": codec_state["state"] == "installed", **codec_status()}

    monkeypatch.setattr(voice_codec_runtime, "status", codec_status)
    monkeypatch.setattr(voice_codec_runtime, "install", codec_install)

    # The main Bot's home is a Git repository; creating it would run git, which this suite forbids.
    monkeypatch.setattr(bot_module, "init_bot_repository", lambda directory: None)
    fixture = connector.__wrapped__(tmp_path, monkeypatch)
    connect = next(fixture)
    from tests.test_voicebox_settings import give_main_a_model

    give_main_a_model()  # Voice talks only with a Bot that has a model.
    base = "/api/settings/experimental/voicebox"
    with tempfile.TemporaryDirectory(prefix="avso-", dir="/tmp") as short:  # AF_UNIX path limit.
        root = Path(short) / "voicebox"
        monkeypatch.setattr(voicebox_settings, "state_dir", lambda model="m5stack-cores3": root)
        monkeypatch.setattr(voicebox_settings, "lan_address", lambda: "127.0.0.1")
        monkeypatch.setattr(voicebox_settings, "host_name", lambda: "Studio Mac")  # scutil is a child process.
        owner, member = connect("owner"), connect("member")
        try:
            import time

            # Off by default: nothing to install, nothing to pair, until the Owner turns it on.
            off = owner("GET", base).get_json()
            assert off["enabled"] is False and off["installed"] is False and off["models"][0]["name"] == "M5Stack CoreS3"
            assert member("PUT", base + "/enabled", payload={"enabled": True}).status_code == 403
            assert member("POST", base + "/plugin", payload={"action": "install"}).status_code == 403
            assert owner("PUT", base + "/enabled", payload={"enabled": True}).get_json()["plugin"]["state"] == "missing"
            job = owner("POST", base + "/plugin", payload={"action": "install", "model": "m5stack-cores3"}).get_json()["job"]
            for _ in range(500):
                polled = owner("GET", f"{base}/plugin/{job['job_id']}").get_json()["job"]
                if polled["status"] != "running":
                    break
                time.sleep(0.01)
            assert polled["status"] == "succeeded" and polled["step"] == "enable"
            opened = owner("GET", base).get_json()
            assert opened["installed"] and not opened["running"] and spawn.thread is None
            for method, route, payload in (("POST", "/listener", {"action": "start"}),
                                           ("POST", "/bind", {"code": "123456", "bot_id": "main"}),
                                           ("DELETE", "/pairing", {"binding_id": "0" * 32})):
                assert member(method, base + route, payload=payload).status_code == 403
            started = owner("POST", base + "/listener", payload={"action": "start"}).get_json()
            assert started["running"] and started["ota_address"].endswith("#" + Identity(root).fingerprint())
            board = Device(Identity(root).fingerprint())
            url = started["ota_address"].split("#")[0] + "/"

            async def device(action):
                async with aiohttp.ClientSession() as client:
                    if action == "claim":
                        async with client.post(url + "claim", json=board.claim_body(), ssl=_pinned_context(root)) as reply:
                            return await reply.json()
                    async with client.ws_connect(url + "ws", headers=board.ws_headers(), ssl=_pinned_context(root)) as ws:
                        await ws.close()
                    return "upgraded"

            shown = asyncio.run(device("claim"))
            assert shown["state"] == "code"
            wrong = f"{(int(shown['code']) + 1) % 10**6:06d}"
            assert owner("POST", base + "/bind", payload={"code": wrong, "bot_id": "main"}).status_code == 422
            bound = owner("POST", base + "/bind", payload={"code": shown["code"], "bot_id": "main"}).get_json()
            assert bound["paired"] and bound["binding"]["device_id"] == board.device_id
            assert asyncio.run(device("claim")) == {"state": "bound"}
            assert asyncio.run(device("ws")) == "upgraded"
            assert owner("GET", base).get_json()["binding"]["confirmed"] is True
            assert owner("DELETE", base + "/pairing", payload={"binding_id": "0" * 32}).status_code == 409
            gone = owner("DELETE", base + "/pairing", payload={"binding_id": bound["binding"]["binding_id"]}).get_json()
            assert gone["paired"] is False
            assert asyncio.run(device("claim"))["state"] == "code"
            transcript = json.dumps([opened, started, bound, gone]) + caplog.text
            assert shown["code"] not in transcript and board.public not in transcript
            assert owner("POST", base + "/listener", payload={"action": "stop"}).get_json()["running"] is False
        finally:
            spawn.stop(root)
            fixture.close()


def test_database_migrating_readiness_and_auth_setup_recovery_closed_loop(monkeypatch, tmp_path):
    """AUTH-SETUP-941: real /ready, /status, /health, /api/session, and /api/config through migration -> ready recovery."""
    from vibe import runtime

    configured_home = tmp_path / "configured"
    configured_home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(configured_home))

    cfg = V2Config(
        mode="self_host",
        version="v2",
        slack=SlackConfig(),
        runtime=RuntimeConfig(default_cwd=str(configured_home)),
        agents=AgentsConfig(),
        platforms=PlatformsConfig(enabled=[], primary=""),
        ui=UiConfig(setup_host="127.0.0.1", setup_port=5123),
        setup_completed=True,
    )
    cfg.save()

    state = {"migrating": True, "controller_ready": False}
    owner_pid = os.getpid()

    monkeypatch.setattr(
        runtime,
        "resolve_service_owner_pid",
        lambda *, include_starting=False: owner_pid,
    )
    monkeypatch.setattr(
        runtime,
        "extra_service_process_pids",
        lambda *, owner_pid=None: [],
    )
    monkeypatch.setattr(
        runtime,
        "service_instance_still_starting",
        lambda pid: state["migrating"] and pid == owner_pid,
    )
    monkeypatch.setattr(
        runtime,
        "service_instance_migrating",
        lambda pid: state["migrating"] and pid == owner_pid,
    )

    async def health_identity():
        if not state["controller_ready"]:
            return None
        return {"ok": True, "service": "vibe-remote-internal", "version": 1}

    monkeypatch.setattr("vibe.internal_client.health_identity", health_identity)

    client = app.test_client()
    base_url = "http://127.0.0.1:5123"

    # Phase 1: startup database migration in progress -> /ready reports 503 database_migrating,
    # /status reports state=starting, /health stays 200 ok.
    ready_migrating = client.get("/ready", base_url=base_url)
    assert ready_migrating.status_code == 503
    assert ready_migrating.headers.get("Cache-Control") == "no-store"
    assert ready_migrating.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": False,
        "code": "database_migrating",
    }

    status_migrating = client.get("/status", base_url=base_url)
    assert status_migrating.status_code == 200
    status_migrating_json = status_migrating.get_json()
    assert status_migrating_json["state"] == "starting"
    assert status_migrating_json["running"] is False

    health_migrating = client.get("/health", base_url=base_url)
    assert health_migrating.status_code == 200
    assert health_migrating.get_json()["status"] == "ok"

    # Phase 2: migration finishes and Controller answers -> /ready 200 ready=true,
    # /status state=running, and /api/session + /api/config confirm the configured instance.
    state["migrating"] = False
    state["controller_ready"] = True

    ready_ok = client.get("/ready", base_url=base_url)
    assert ready_ok.status_code == 200
    assert ready_ok.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": True,
    }

    status_ok = client.get("/status", base_url=base_url)
    assert status_ok.status_code == 200
    status_ok_json = status_ok.get_json()
    assert status_ok_json["state"] == "running"
    assert status_ok_json["running"] is True

    session_ok = client.get("/api/session", base_url=base_url)
    assert session_ok.status_code == 200
    assert session_ok.get_json()["remote"] is False

    config_ok = client.get("/api/config", base_url=base_url)
    assert config_ok.status_code == 200
    assert config_ok.get_json()["setup_state"]["needs_setup"] is False

    # Phase 3: a genuinely unconfigured home still reports needs_setup=true.
    fresh_home = tmp_path / "unconfigured"
    fresh_home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(fresh_home))
    config_fresh = client.get("/api/config", base_url=base_url)
    assert config_fresh.status_code == 200
    assert config_fresh.get_json()["setup_state"]["needs_setup"] is True


def test_opencode_v2_oauth_attempt_completion_cancellation_and_readback(monkeypatch, tmp_path):
    """AUTH-SETUP-942: OpenCode V2 OAuth attemptID -> code completion / cancel -> V2 SQLite -> apply -> Settings readback."""
    import sqlite3
    from core.backend_restart import BackendRestartCoordinator
    from core.internal_server import create_app
    from modules.agents.native_sessions.opencode import OpenCodeNativeSessionProvider
    from modules.agents.opencode.v2_client import OpenCodeV2ServerClient
    from vibe import api, internal_client
    from vibe.opencode_config import upsert_opencode_provider_api_key
    from tests.test_backend_restart import _AgentService, _controller

    isolated = tmp_path / "opencode_v2_oauth_user"
    isolated.mkdir()
    monkeypatch.setenv("HOME", str(isolated))
    monkeypatch.setenv("AVIBE_HOME", str(isolated / "avibe"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(isolated / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(isolated / "data"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls, h=isolated: h))
    config = V2Config.default()
    config.agents.opencode.enabled = True
    save_direct_auth_config(config)
    upsert_opencode_provider_api_key("test-provider", "old-v2-test-key", home=isolated)
    api.setup_opencode_permission()
    cli_version = {"value": "2.0.32"}
    monkeypatch.setattr(api, "resolve_cli_path", lambda _: str(isolated / "bin/opencode"))
    monkeypatch.setattr(
        api,
        "detect_cli_async",
        AsyncMock(
            side_effect=lambda *_a, **_k: {
                "found": True,
                "path": str(isolated / "bin/opencode"),
                "status": "ok",
                "version": cli_version["value"],
            }
        ),
    )
    monkeypatch.setattr(api, "_backend_apply_receipts", {})
    db_path = isolated / "data" / "opencode" / "opencode.db"
    monkeypatch.setattr(OpenCodeNativeSessionProvider, "default_db_path", classmethod(lambda cls, p=db_path: p))

    async def scenario():
        service = _AgentService()
        service.agents = {"opencode": object()}
        service.active = True
        controller = _controller(service)
        renew = AsyncMock()
        coordinator = BackendRestartCoordinator(controller, AsyncMock(), renew=renew, poll_interval=0.001)
        controller.backend_restart_coordinator = coordinator
        internal_app = create_app(controller)

        attempts_started: list[tuple[str, dict]] = []
        completed_calls: list[tuple[str, str, dict]] = []
        cancelled_calls: list[tuple[str, str]] = []
        connected_state = {"oauth_active": False}

        def _write_v2_oauth_credential() -> None:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS credential (
                        id TEXT PRIMARY KEY,
                        integration_id TEXT,
                        active INTEGER,
                        connector_id TEXT,
                        method_id TEXT,
                        value TEXT
                    )
                    """
                )
                conn.execute(
                    "INSERT OR REPLACE INTO credential VALUES (?, ?, ?, ?, ?, ?)",
                    ("cred_v2_oauth_1", "test-provider", 1, "oauth", "code-oauth", "SYNTHETIC_SECRET"),
                )

        async def handle_providers(_req):
            return web.json_response(
                {
                    "data": [
                        {
                            "id": "test-provider",
                            "name": "Test Provider",
                            "integrationID": "test-provider",
                            "activation": "enabled" if connected_state["oauth_active"] else "disabled",
                        }
                    ]
                }
            )

        async def handle_models(_req):
            return web.json_response(
                {
                    "data": [
                        {
                            "id": "test-model",
                            "name": "Test Model",
                            "providerID": "test-provider",
                            "variants": [{"id": "high"}],
                        }
                    ]
                }
            )

        async def handle_integrations(_req):
            conns = (
                [{"type": "credential", "id": "cred_v2_oauth_1", "label": "OAuth", "method": "oauth"}]
                if connected_state["oauth_active"]
                else []
            )
            return web.json_response(
                {
                    "data": [
                        {
                            "id": "test-provider",
                            "methods": [
                                {"id": "api-key", "type": "api", "label": "API Key"},
                                {"id": "code-oauth", "type": "oauth", "label": "OAuth Code"},
                            ],
                            "connections": conns,
                        }
                    ]
                }
            )

        async def handle_oauth_start(req):
            body = await req.json()
            attempt_id = f"att_v2_{len(attempts_started) + 1}"
            attempts_started.append((attempt_id, body))
            return web.json_response(
                {
                    "data": {
                        "attemptID": attempt_id,
                        "url": f"https://provider.invalid/v2/{attempt_id}",
                        "mode": "code",
                    }
                }
            )

        async def handle_oauth_complete(req):
            body = await req.json()
            iid = req.match_info["iid"]
            aid = req.match_info["aid"]
            completed_calls.append((iid, aid, body))
            connected_state["oauth_active"] = True
            _write_v2_oauth_credential()
            return web.json_response({"data": {"status": "complete"}})

        async def handle_oauth_cancel(req):
            cancelled_calls.append((req.match_info["iid"], req.match_info["aid"]))
            return web.Response(status=204)

        upstream = web.Application()
        upstream.router.add_get("/api/provider", handle_providers)
        upstream.router.add_get("/api/model", handle_models)
        upstream.router.add_get("/api/integration", handle_integrations)
        upstream.router.add_post("/api/integration/{iid}/connect/oauth", handle_oauth_start)
        upstream.router.add_post("/api/integration/{iid}/connect/oauth/{aid}/complete", handle_oauth_complete)
        upstream.router.add_delete("/api/integration/{iid}/connect/oauth/{aid}", handle_oauth_cancel)
        server = web.AppRunner(upstream)
        await server.setup()
        site = web.TCPSite(server, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        v2_client = OpenCodeV2ServerClient(f"http://127.0.0.1:{port}", auth_secret="v2-scenario-secret")

        harness = AuthSetupScenarioHarness()
        auth = harness.service
        monkeypatch.setattr(auth, "_lease_opencode_server", lease_returning(v2_client))
        monkeypatch.setattr(api, "_opencode_lease", ui_lease(AsyncMock(return_value=v2_client)))
        monkeypatch.setattr(auth, "_refresh_backend_runtime", coordinator.request_restart)
        monkeypatch.setattr(api, "load_config", V2Config.load)

        async def projection(name):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=internal_app), base_url="http://localhost") as client:
                response = await client.get(f"/internal/backend-application/{name}")
                return {"status_code": response.status_code, "body": response.json()}

        monkeypatch.setattr(internal_client, "backend_application", projection)
        runner = ScenarioRunner(harness)

        async def start_v2(h):
            h.web_flow = await auth.start_web_setup("opencode", provider_id="test-provider", force_reset=False)
            assert h.web_flow.callback_kind == "code"
            assert h.web_flow.url == "https://provider.invalid/v2/att_v2_1"
            assert h.web_flow.waiter_task is not None
            assert attempts_started == [("att_v2_1", {"methodID": "code-oauth"})]
            assert not completed_calls

        async def complete_and_readback(h):
            from vibe import opencode_config

            res = await auth.submit_web_code(h.web_flow.flow_id, "v2-consent-code")
            assert res["ok"] is True
            await h.web_flow.waiter_task
            assert h.web_flow.state == "success"
            assert completed_calls == [("test-provider", "att_v2_1", {"code": "v2-consent-code"})]
            renew.assert_awaited_once_with("opencode", False)
            providers_cfg = opencode_config.load_first_opencode_user_config().providers
            assert opencode_config.opencode_provider_settings(providers_cfg.get("test-provider")).get("apiKey") is None

            conn_state = await api.get_backend_connection("opencode")
            assert conn_state["auth"] == "subscription"
            assert conn_state["application"] == "applied"
            assert conn_state["ready"] is True

            # Downgrading to OpenCode 1.x cannot use V2 SQLite-only OAuth credentials.
            cli_version["value"] = "1.19.6"
            v1_conn = await api.get_backend_connection("opencode")
            assert v1_conn["auth"] == "none"
            assert v1_conn["ready"] is False
            assert v1_conn["entry_eligible"] is False
            cli_version["value"] = "2.0.32"

            catalog = await api.get_opencode_providers_async()
            assert catalog["ok"] is True
            row = next(p for p in catalog["providers"] if p["id"] == "test-provider")
            assert row["configured"] is True
            assert row["has_auth"] is True
            assert row["active_auth_type"] == "oauth"

        async def cancel_second_attempt(h):
            second = await auth.start_web_setup("opencode", provider_id="test-provider", force_reset=False)
            assert second.url == "https://provider.invalid/v2/att_v2_2"
            assert (await auth.submit_web_code(second.flow_id, "second-code"))["ok"]
            # Cancel before the queued callback can dispatch. Only this attempt is revoked.
            cancel_res = await auth.cancel_web_flow(second.flow_id)
            assert cancel_res["ok"] is True
            assert second.state == "cancelled"
            assert cancelled_calls == [("test-provider", "att_v2_2")]
            assert len(completed_calls) == 1
            renew.assert_awaited_once_with("opencode", False)

        try:
            await runner.run(
                ScenarioStep("start_v2", start_v2),
                ScenarioStep("complete_and_readback", complete_and_readback),
                ScenarioStep("cancel_second_attempt", cancel_second_attempt),
            )
            ScenarioExpect.step_history(runner, ["start_v2", "complete_and_readback", "cancel_second_attempt"])
        finally:
            await v2_client.close_http_session()
            await server.cleanup()

    asyncio.run(scenario())


def test_browser_instance_admission_to_live_connection(browser_channel_origin):
    """Scenario: AUTH-SETUP-943. Connect starting from an issued browser admission."""
    from fastapi import WebSocketDisconnect
    from tests.test_browser_channel import _connect, _protocols
    from vibe import remote_access

    browser = browser_channel_origin
    protocols = _protocols(browser)
    with pytest.raises(WebSocketDisconnect) as refusal, _connect(
        browser, protocols=protocols, headers={"Cookie": f"{remote_access.SESSION_COOKIE_NAME}=other-login"},
    ):
        pytest.fail("the instance accepted a Web cookie on the browser channel")
    assert refusal.value.code == 1008
    with _connect(browser, protocols=protocols) as socket:
        assert socket.receive_json() == {"type": "ready", "device_id": "browser"}
    with pytest.raises(WebSocketDisconnect) as replay, _connect(browser, protocols=protocols):
        pytest.fail("the instance accepted a second use of the channel ticket")
    assert replay.value.code == 1008


def test_browser_account_assertion_to_authenticated_connection(account_socket):
    """Scenario: AUTH-SETUP-946. Link and reconnect inside Noise over credential-free HTTP."""
    from tests.test_browser_channel_identity import assert_account_link_and_reconnect_keep_credentials_inside_noise

    assert_account_link_and_reconnect_keep_credentials_inside_noise(account_socket)


def test_opencode_v2_oauth_prompt_answers_and_scoped_offline_provider_auth(tmp_path, monkeypatch):
    """Scenario: AUTH-SETUP-944. Forward declared OAuth prompt answers in V2 shape and scope V2 credential cleanup."""
    import sqlite3
    from aiohttp import web
    from core.agent_auth_service import AgentAuthService
    from modules.agents.native_sessions.opencode import OpenCodeNativeSessionProvider
    from modules.agents.opencode.v2_client import OpenCodeV2ServerClient
    from vibe import api, opencode_config

    isolated = tmp_path / "isolated_v2_auth_944"
    (isolated / "home" / ".config" / "opencode").mkdir(parents=True, exist_ok=True)
    (isolated / "avibe").mkdir(parents=True, exist_ok=True)
    (isolated / "data" / "opencode").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(isolated / "home"))
    monkeypatch.setenv("AVIBE_HOME", str(isolated / "avibe"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(isolated / "home" / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(isolated / "data"))
    monkeypatch.setattr("pathlib.Path.home", lambda: isolated / "home")
    db_path = isolated / "data" / "opencode" / "opencode.db"
    monkeypatch.setattr(OpenCodeNativeSessionProvider, "default_db_path", classmethod(lambda cls, p=db_path: p))

    cfg = V2Config.default()
    cfg.agents.opencode.enabled = True
    cfg.model_hub.agents["opencode"].mode = "direct"
    cfg.save()

    async def scenario():
        oauth_requests: list[tuple[str, dict]] = []

        async def handle_providers(_req):
            return web.json_response({"data": [{"id": "github-copilot", "integrationID": "github-copilot"}]})

        async def handle_credentials(_req):
            with sqlite3.connect(db_path) as con:
                rows = con.execute("SELECT id, integration_id FROM credential WHERE active = 1").fetchall()
            return web.json_response({"data": [{"id": cid, "integrationID": iid} for cid, iid in rows]})

        async def remove_credential(req):
            with sqlite3.connect(db_path) as con:
                con.execute("DELETE FROM credential WHERE id = ?", (req.match_info["cid"],))
            return web.Response(status=204)

        async def handle_config(_req):
            return web.json_response([])

        async def handle_integrations(_req):
            return web.json_response(
                {
                    "data": [
                        {
                            "id": "github-copilot",
                            "name": "GitHub Copilot",
                            "methods": [
                                {"type": "env", "names": ["GITHUB_TOKEN"]},
                                {
                                    "id": "device",
                                    "type": "oauth",
                                    "label": "Login with GitHub Copilot",
                                    "form": [{"key": "deploymentType", "required": True, "type": "string"}],
                                },
                            ],
                            "connections": [],
                        }
                    ]
                }
            )

        async def handle_oauth_start(req):
            body = await req.json()
            oauth_requests.append((req.match_info["iid"], body))
            if (body.get("answer") or {}).get("deploymentType") != "github.com":
                return web.json_response({"error": {"message": "Missing required form field: deploymentType"}}, status=400)
            return web.json_response(
                {
                    "data": {
                        "attemptID": "att_gh_1",
                        "url": "https://github.com/login/device",
                        "instructions": "Enter code: ABCD-1234",
                        "mode": "auto",
                    }
                }
            )

        async def handle_oauth_status(_req):
            await asyncio.sleep(5)
            return web.json_response({"data": {"status": "pending"}})

        async def handle_oauth_cancel(_req):
            return web.Response(status=204)

        app = web.Application()
        app.router.add_get("/api/provider", handle_providers)
        app.router.add_get("/api/credential", handle_credentials)
        app.router.add_delete("/api/credential/{cid}", remove_credential)
        app.router.add_get("/api/config", handle_config)
        app.router.add_get("/api/integration", handle_integrations)
        app.router.add_post("/api/integration/{iid}/connect/oauth", handle_oauth_start)
        app.router.add_get("/api/integration/{iid}/connect/oauth/{aid}", handle_oauth_status)
        app.router.add_delete("/api/integration/{iid}/connect/oauth/{aid}", handle_oauth_cancel)
        runner_web = web.AppRunner(app)
        await runner_web.setup()
        site = web.TCPSite(runner_web, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        v2_client = OpenCodeV2ServerClient(
            base_url=f"http://127.0.0.1:{port}",
            auth_secret="synth-v2-secret",
            generation_id="ocg_944",
        )
        monkeypatch.setattr(
            api,
            "_opencode_lease",
            AsyncMock(return_value=SimpleNamespace(server=v2_client, release=AsyncMock())),
        )
        auth = AgentAuthService(SimpleNamespace(config=cfg))
        monkeypatch.setattr(auth, "_lease_opencode_server", lease_returning(v2_client))
        try:
            flow = await auth.start_web_setup("opencode", provider_id="github-copilot", force_reset=False)
            assert flow.url == "https://github.com/login/device"
            assert oauth_requests == [
                ("github-copilot", {"methodID": "device", "answer": {"deploymentType": "github.com"}})
            ]
            await auth.cancel_web_flow(flow.flow_id)

            # Seed an unrelated active github-copilot V2 credential and verify disabled OpenCode
            # still allows saving and deleting openai static key + baseURL.
            with sqlite3.connect(db_path) as con:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS credential("
                    "id TEXT PRIMARY KEY, integration_id TEXT, active INTEGER, "
                    "connector_id TEXT, method_id TEXT, value TEXT)"
                )
                con.execute(
                    "INSERT OR REPLACE INTO credential VALUES "
                    "('cred_gh_944', 'github-copilot', 1, 'github-copilot', 'device', '{\"type\":\"oauth\"}')"
                )
            monkeypatch.setattr(api, "detect_cli_async", AsyncMock(return_value={"version": "2.0.32"}))
            monkeypatch.setattr(api, "_refresh_opencode_provider_catalog_async", AsyncMock(return_value={"ok": True}))
            monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=None))
            monkeypatch.setattr(api, "restart_backend", lambda _b: {"ok": True, "apply_on_next_start": True})
            save_res = await api.save_opencode_provider_auth_async(
                "openai", {"api_key": "sk-synth-944", "base_url": "https://relay.example/v1"}
            )
            assert save_res["ok"] is True
            saved_cfg = opencode_config.load_first_opencode_user_config().config
            assert saved_cfg["provider"]["openai"]["options"]["apiKey"] == "sk-synth-944"
            assert saved_cfg["provider"]["openai"]["options"]["baseURL"] == "https://relay.example/v1"

            # AUTH-SETUP-944: a failed replacement must leave the active login usable for retry.
            monkeypatch.setattr(
                api, "_opencode_lease", AsyncMock(return_value=SimpleNamespace(server=v2_client, release=AsyncMock()))
            )
            replacement = {"api_key": "fixture-replacement"}
            with patch.object(opencode_config, "_write_opencode_config", side_effect=OSError("disk full")):
                failed = await api.save_opencode_provider_auth_async("github-copilot", replacement)
            assert failed["ok"] is False
            with sqlite3.connect(db_path) as con:
                assert con.execute("SELECT active FROM credential WHERE id='cred_gh_944'").fetchone() == (1,)
            providers_cfg = opencode_config.load_first_opencode_user_config().providers
            assert opencode_config.opencode_provider_settings(providers_cfg.get("github-copilot")).get("apiKey") is None

            retry = await api.save_opencode_provider_auth_async("github-copilot", replacement)
            assert retry["ok"] is True
            providers_cfg = opencode_config.load_first_opencode_user_config().providers
            assert opencode_config.opencode_provider_settings(providers_cfg.get("github-copilot")).get("apiKey") == replacement["api_key"]
            with sqlite3.connect(db_path) as con:
                assert con.execute("SELECT id FROM credential WHERE id='cred_gh_944'").fetchone() is None
        finally:
            await v2_client.close_http_session()
            await runner_web.cleanup()

    asyncio.run(scenario())


def test_standard_to_protected_signing_key_two_passkey_conversion_and_cancel_closed_loop(tmp_path, monkeypatch):
    """AUTH-SETUP-945: Real FastAPI + SQLite two-Passkey Standard->Protected signing-key handoff & cancel loop."""
    import base64
    import hashlib
    import json
    import os
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from sqlalchemy import select
    from storage import vault_service, vault_standard_upgrade
    from storage.models import vault_secrets, vault_standard_upgrade_staged
    from tests.test_vault_standard_upgrade import _setup_durable_passkey, _std_sealed
    from vibe import api, ui_server

    home = tmp_path / "avibe-945"
    home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(home))

    origin = "https://sandbox.avibe.bot"
    monkeypatch.setattr(ui_server, "_vault_sandbox_webauthn_origin", lambda: origin)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    # Set up Owner Passkey root (real VMK + AES-GCM wrap_meta) and a Standard Ed25519 signing key.
    vmk = os.urandom(32)
    cred, _factor_id = _setup_durable_passkey()

    ed_seed = bytes(range(20, 52))
    ed_pk_hex = Ed25519PrivateKey.from_private_bytes(ed_seed).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    std_sealed = _std_sealed("SOL_SCENARIO_945")
    std_ct = std_sealed.ciphertext
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="SOL_SCENARIO_945",
            kind="keypair",
            protection="standard",
            signer_kind="local",
            sealed=std_sealed,
            public_meta={"signing_public_key": {"curve": "ed25519", "chain": "solana", "public_key": ed_pk_hex}},
            policy={"always_ask": False},
        )

    # Model a verified avault 0.1.19 helper explicitly and stub only the external avault CLI boundary.
    sandbox_pubkey = base64.b64encode(bytes(range(1, 33))).decode("ascii")
    sandbox_pubkey_sha = hashlib.sha256(base64.b64decode(sandbox_pubkey)).hexdigest()
    monkeypatch.setattr(api, "avault_status", lambda: {"installed": True, "version": "0.1.19", "path": "/fake/avault"})
    monkeypatch.setattr(
        api,
        "avault_rebox_key",
        lambda **kw: {
            "name": kw["name"],
            "mode": kw["mode"],
            "blind_box": {
                "scheme": "hpke-x25519-hkdf-sha256-aes256gcm-v1",
                "enc": base64.b64encode(b"E" * 32).decode("ascii"),
                "ct": base64.b64encode(ed_seed + b"T" * 16).decode("ascii"),
            },
        },
    )

    def _seal_for_sandbox(seed_bytes: bytes, wrap_meta_root: str) -> dict:
        dek = os.urandom(32)
        dek_nonce = os.urandom(12)
        wrapped_dek = AESGCM(vmk).encrypt(dek_nonce, dek, None)
        ct_nonce = os.urandom(12)
        ct = AESGCM(dek).encrypt(ct_nonce, seed_bytes, None)
        base = json.loads(wrap_meta_root)
        base["scheme"] = "machine-aesgcm-v1"
        base["dek_nonce"] = base64.b64encode(dek_nonce).decode("ascii")
        base["wrapped_dek"] = base64.b64encode(wrapped_dek).decode("ascii")
        base["record_meta"] = {"kind": "keypair", "public_key": ed_pk_hex, "curve": "ed25519"}
        return {
            "ciphertext": base64.b64encode(ct).decode("ascii"),
            "nonce": base64.b64encode(ct_nonce).decode("ascii"),
            "wrap_meta": json.dumps(base, separators=(",", ":"), sort_keys=True),
        }

    def _fresh_instance_unseal_and_sign(staged_env: dict, vctx: dict) -> dict:
        # Independent fresh-instance decrypt of the EXACT staged wire bytes under VMK -> sign server proof nonce!
        wm = json.loads(staged_env["wrap_meta"])
        dek = AESGCM(vmk).decrypt(base64.b64decode(wm["dek_nonce"]), base64.b64decode(wm["wrapped_dek"]), None)
        recovered_seed = AESGCM(dek).decrypt(
            base64.b64decode(staged_env["nonce"]), base64.b64decode(staged_env["ciphertext"]), None
        )
        assert len(recovered_seed) == 32
        actual_sha = vault_standard_upgrade.compute_staged_envelope_sha256(
            ciphertext=staged_env["ciphertext"],
            nonce=staged_env["nonce"],
            wrap_meta=staged_env["wrap_meta"],
        )
        assert actual_sha == vctx["stagedEnvelopeSha256"]
        msg = vault_standard_upgrade.build_key_upgrade_proof_message(
            verify_challenge_id=vctx["verifyChallengeId"],
            secret_id=vctx["secretId"],
            name=vctx["name"],
            proof_nonce_hex=vctx["proofNonce"],
            actual_envelope_sha256_hex=actual_sha,
            slot="local:ed25519",
        )
        sig = Ed25519PrivateKey.from_private_bytes(recovered_seed).sign(msg).hex()
        return {
            "verify_challenge_id": vctx["verifyChallengeId"],
            "actual_envelope_sha256": actual_sha,
            "signatures": {"local:ed25519": {"signature": sig}},
        }

    def _passkey1_auth(ctx: dict) -> dict:
        ch_b64 = base64.b64encode(vault_standard_upgrade.key_challenge_bytes(ctx)).decode("ascii")
        next_count = getattr(cred, "_test_sign_count", 1) + 1
        cred._test_sign_count = next_count
        return cred.assertion_authz(
            challenge_id=ctx["challengeId"],
            factor_id=ctx["factors"][0]["factorId"],
            challenge_b64=ch_b64,
            sign_count=next_count,
        )

    client = ui_server.app.test_client()
    base_url = "http://127.0.0.1:5123"
    csrf = "test-csrf-945"
    headers = {
        "Origin": base_url,
        ui_server.CSRF_HEADER_NAME: csrf,
        "Cookie": f"{ui_server.CSRF_COOKIE_NAME}={csrf}",
    }

    # 1. Phase 1 -> Stage -> Cancel before Step 2: staged row deleted, Standard key untouched and usable!
    r_ch1 = client.post(
        "/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/challenge",
        base_url=base_url,
        headers=headers,
        json={"recipient_public_key": sandbox_pubkey},
    )
    assert r_ch1.status_code == 200
    assert r_ch1.headers.get("cache-control") == "no-store"
    ctx1 = r_ch1.get_json()["context"]

    r_rebox1 = client.post(
        "/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/rebox",
        base_url=base_url,
        headers=headers,
        json={
            "context": ctx1,
            "recipient_public_key": sandbox_pubkey,
            "authorization": _passkey1_auth(ctx1),
        },
    )
    assert r_rebox1.status_code == 200
    rb1 = r_rebox1.get_json()
    env1 = _seal_for_sandbox(ed_seed, rb1["wrap_meta"])

    r_stage1 = client.post(
        "/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/stage",
        base_url=base_url,
        headers=headers,
        json={
            "commit_token": rb1["commit_token"],
            "recipient_public_key_sha256": sandbox_pubkey_sha,
            "envelope": env1,
        },
    )
    assert r_stage1.status_code == 200
    vctx1 = r_stage1.get_json()["verify_context"]

    # Cancel before Step 2 -> deletes staged row and keeps Standard row intact!
    r_cancel = client.post(
        "/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/cancel",
        base_url=base_url,
        headers=headers,
        json={"verify_challenge_id": vctx1["verifyChallengeId"]},
    )
    assert r_cancel.status_code == 200
    assert r_cancel.get_json()["cancelled"] == 1
    with api._vault_engine().connect() as conn:
        row_after_cancel = conn.execute(select(vault_secrets).where(vault_secrets.c.name == "SOL_SCENARIO_945")).mappings().one()
        assert row_after_cancel["protection"] == "standard"
        assert row_after_cancel["ciphertext"] == std_ct
        assert conn.execute(select(vault_standard_upgrade_staged)).all() == []
        # Confirm the Standard signing key remains directly usable for Standard signing after cancel!
        env_after_cancel = vault_service.get_signing_envelope(conn, "SOL_SCENARIO_945")
        assert env_after_cancel.ciphertext == std_ct

    # Non-owner / synthetic unauthenticated callers MUST be rejected 403 on all 5 conversion routes.
    with monkeypatch.context() as mp:
        mp.setattr(ui_server, "_is_direct_loopback_connection", lambda: False)
        mp.setattr(ui_server, "_is_trusted_docker_loopback_request", lambda: False)
        mp.setattr(ui_server, "_trusted_public_origin_local_request", lambda _cfg: False)
        for route, body in (
            ("/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/challenge", {"recipient_public_key": sandbox_pubkey}),
            ("/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/rebox", {}),
            ("/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/stage", {}),
            ("/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/cancel", {"verify_challenge_id": vctx1["verifyChallengeId"]}),
            ("/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/commit", {}),
        ):
            denied = client.post(route, base_url=base_url, headers=headers, json=body)
            assert denied.status_code == 403, f"expected 403 on {route}, got {denied.status_code}"
            assert denied.headers.get("cache-control") == "no-store"

    # 2. Fresh Phase 1 -> Stage -> Fresh-instance Phase 2 decrypt & sign -> Atomic Commit!
    r_ch2 = client.post(
        "/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/challenge",
        base_url=base_url,
        headers=headers,
        json={"recipient_public_key": sandbox_pubkey},
    )
    assert r_ch2.status_code == 200
    ctx2 = r_ch2.get_json()["context"]
    r_rebox2 = client.post(
        "/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/rebox",
        base_url=base_url,
        headers=headers,
        json={
            "context": ctx2,
            "recipient_public_key": sandbox_pubkey,
            "authorization": _passkey1_auth(ctx2),
        },
    )
    assert r_rebox2.status_code == 200
    rb2 = r_rebox2.get_json()
    env2 = _seal_for_sandbox(ed_seed, rb2["wrap_meta"])
    r_stage2 = client.post(
        "/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/stage",
        base_url=base_url,
        headers=headers,
        json={
            "commit_token": rb2["commit_token"],
            "recipient_public_key_sha256": sandbox_pubkey_sha,
            "envelope": env2,
        },
    )
    assert r_stage2.status_code == 200
    st2 = r_stage2.get_json()
    commit_payload = _fresh_instance_unseal_and_sign(st2["staged_envelope"], st2["verify_context"])

    r_commit = client.post(
        "/api/vault/secrets/SOL_SCENARIO_945/upgrade-protection/commit",
        base_url=base_url,
        headers=headers,
        json=commit_payload,
    )
    assert r_commit.status_code == 200
    committed = r_commit.get_json()
    assert committed["ok"] is True
    assert committed["verified_standard_row_removed"] is True
    assert committed["secret"]["protection"] == "protected"
    assert committed["secret"]["policy"]["always_ask"] is True
    with api._vault_engine().connect() as conn:
        final_row = conn.execute(select(vault_secrets).where(vault_secrets.c.name == "SOL_SCENARIO_945")).mappings().one()
        assert final_row["protection"] == "protected"
        assert final_row["ciphertext"] == st2["staged_envelope"]["ciphertext"]
        assert final_row["nonce"] == st2["staged_envelope"]["nonce"]
        assert final_row["wrap_meta"] == st2["staged_envelope"]["wrap_meta"]
        assert conn.execute(select(vault_standard_upgrade_staged)).all() == []


def test_hub_api_key_onboarding_while_engine_download_is_blocked(monkeypatch, tmp_path):
    """Scenario: AUTH-SETUP-967, closed-loop API key setup during a blocked engine download."""
    from datetime import datetime, timezone
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import socket
    import threading

    from core.handlers.model_hub.events import BoundedEventLog
    from core.handlers.model_hub.oauth import OAuthFlowRegistry
    from core.handlers.model_hub.provenance import BoundedProvenanceStore
    from core.handlers.model_hub.revocations import CredentialRevocationJournal
    from core.handlers.model_hub.service import ModelHubError, ModelHubService
    from core.handlers.model_hub.usage import BoundedUsageLedger
    from tests.test_model_hub_api import FakeAdapter, MemoryStore
    from vibe.model_hub_runtime.adapter import EngineHealth, EngineStatus
    from vibe.model_hub_runtime.client import probe_models

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))

    # Reserve a closed local port to simulate an unreachable provider while offline.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
        probe_sock.bind(("127.0.0.1", 0))
        closed_port = probe_sock.getsockname()[1]

    class _BlockedEngineAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self._engine_ready = False
            self._secrets: dict[str, str] = {}

        async def status(self):
            if self._engine_ready:
                return await super().status()
            return EngineStatus(
                health=EngineHealth.DOWN,
                installed_version=None,
                verified=False,
                listen_host=None,
                listen_port=None,
                last_check_iso="2026-07-23T03:40:00+00:00",
                error_reason="model_hub_engine_archive_download_failed",
                download_progress=None,
            )

        async def provision_credential(self, vendor, protocol, secret, base_url):
            ref = await super().provision_credential(vendor, protocol, secret, base_url)
            self._secrets[ref] = secret
            return ref

        async def discover_models(self, vendor, protocol, base_url, credential_ref, *, start_engine=True):
            from vibe.model_hub_runtime.adapter import ModelDiscoveryError
            from vibe.model_hub_runtime.client import EngineClientError

            self.discovery_credential_refs.append(credential_ref)
            secret = self._secrets[credential_ref]
            try:
                return await probe_models(
                    vendor=vendor,
                    protocol=protocol,
                    base_url=base_url,
                    secret=secret,
                    timeout=3.0,
                )
            except EngineClientError as exc:
                rejected = exc.status_code if exc.status_code in (401, 403) else None
                raise ModelDiscoveryError(
                    str(exc),
                    rejected_status=rejected,
                    upstream_status=exc.status_code,
                    upstream_detail=exc.upstream_detail,
                ) from exc

        async def check_api_key_models(
            self, vendor, protocol, base_url, *, secret=None, credential_ref=None, timeout,
        ):
            from vibe.model_hub_runtime.adapter import ApiKeyModelsCheck
            from vibe.model_hub_runtime.client import EngineClientError

            resolved_secret = secret if secret is not None else self._secrets[credential_ref]
            try:
                models = await probe_models(
                    vendor=vendor,
                    protocol=protocol,
                    base_url=base_url,
                    secret=resolved_secret,
                    timeout=min(timeout, 3.0),
                )
            except EngineClientError as exc:
                return ApiKeyModelsCheck(authenticated=False if exc.status_code in (401, 403) else None)
            return ApiKeyModelsCheck(authenticated=True, models=tuple(models))

    adapter = _BlockedEngineAdapter()
    store = MemoryStore()
    announced: list[str] = []

    async def _on_catalog(backend: str) -> None:
        announced.append(backend)

    service = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        provenance=BoundedProvenanceStore(tmp_path / "provenance.json"),
        usage=BoundedUsageLedger(
            tmp_path / "usage.json",
            now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        ),
        native_oauth_adapter=adapter,
        oauth_flows=OAuthFlowRegistry(
            tmp_path / "oauth_flows.json",
            now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        ),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        migration_home=tmp_path / "native-home",
    )
    service.backend_catalog_changed = _on_catalog
    service.models_dev_catalog = lambda: {
        "openai": {
            "name": "OpenAI",
            "models": {
                "gpt-6.3-astra": {
                    "name": "GPT 6.3 Astra",
                    "tool_call": True,
                    "modalities": {"input": ["text"], "output": ["text"]},
                }
            },
        }
    }

    async def _run():
        # 1. Save API key while engine download is blocked and upstream is offline.
        created = await service.create_source(
            {
                "kind": "api_key",
                "vendor": "openai",
                "protocol": "openai_responses",
                "display_name": "OpenAI",
                "base_url": f"http://127.0.0.1:{closed_port}/v1",
                "key": "sk-good-loopback-key",
                "save_unverified": True,
            }
        )
        source_id = created["source"]["id"]
        assert created["source"]["state"]["status"] == "standby"
        assert created["source"]["verification_pending"] is not None
        assert store.load().vibey_supply_pending is True
        assert announced == []

        # 1b. Also save a bad API key while offline (cannot be checked yet -> standby).
        bad_offline = await service.create_source(
            {
                "kind": "api_key",
                "vendor": "openai",
                "protocol": "openai_responses",
                "display_name": "Bad Offline OpenAI",
                "base_url": f"http://127.0.0.1:{closed_port}/v1",
                "key": "sk-wrong-loopback-key",
                "save_unverified": True,
            }
        )
        bad_id = bad_offline["source"]["id"]
        assert bad_offline["source"]["state"]["status"] == "standby"

        # 2. First check hits real loopback connection-refused transport failure:
        #    source remains standby/unverified and vibey_supply_pending stays True.
        with pytest.raises(ModelHubError) as offline_exc:
            await service.refresh_source(source_id)
        assert offline_exc.value.code == "discovery_failed"
        stored_offline = service._source(store.load(), source_id)
        assert stored_offline.state.status == "standby"
        assert stored_offline.verification_pending is not None
        assert store.load().vibey_supply_pending is True

        # 3. Start a real loopback HTTP provider serving /v1/models on the same port
        #    (good key -> 200 with gpt-6.3-astra, bad key -> 401) while engine is STILL blocked.
        class _LoopbackModelsHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return None

            def do_GET(self):
                if self.path.rstrip("/") != "/v1/models":
                    self.send_response(404)
                    self.end_headers()
                    return
                auth = self.headers.get("Authorization", "")
                if auth != "Bearer sk-good-loopback-key":
                    body = json.dumps({"error": {"message": "Incorrect API key provided"}}).encode()
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = json.dumps({"object": "list", "data": [{"id": "gpt-6.3-astra", "object": "model"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", closed_port), _LoopbackModelsHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            # 4. Late check succeeds while engine is STILL download-blocked:
            #    models land, Vibey is seeded once, and Vibey supply is runnable.
            refreshed = await service.refresh_source(source_id)
            assert refreshed["source"]["state"]["status"] == "standby"
            assert [m["id"] for m in refreshed["source"]["models"]] == ["gpt-6.3-astra"]
            cfg = store.load()
            assert cfg.vibey_supply_pending is False
            assert cfg.agents["vibey"].sources.order == [source_id, bad_id]
            assert [m.id for m in cfg.agents["vibey"].models] == ["gpt-6.3-astra"]
            assert announced == ["vibey"]
            supplies = {row["backend"]: row for row in service.list_agents()}
            assert [m["id"] for m in supplies["vibey"]["catalog_models"]] == ["gpt-6.3-astra"]
            assert supplies["vibey"]["catalog_models"][0]["routeable"] is True
            assert (await adapter.status()).verified is False

            # 5a. The bad key saved offline is rejected 401 on late check and flipped to error (not standby).
            with pytest.raises(ModelHubError) as rejected_exc:
                await service.refresh_source(bad_id)
            assert rejected_exc.value.detail == "modelHub.errors.authentication_failed"
            assert service._source(store.load(), bad_id).state.status == "error"

            # 5b. A bad key submitted while online is refused immediately with 422 authentication_failed.
            with pytest.raises(ModelHubError) as online_rejected:
                await service.create_source(
                    {
                        "kind": "api_key",
                        "vendor": "openai",
                        "protocol": "openai_responses",
                        "display_name": "Bad Online OpenAI",
                        "base_url": f"http://127.0.0.1:{closed_port}/v1",
                        "key": "sk-wrong-online-key",
                        "save_unverified": True,
                    }
                )
            assert online_rejected.value.detail == "modelHub.errors.authentication_failed"

            # 6. Engine download recovers: seeded Vibey supply remains intact and ready for first turn.
            adapter._engine_ready = True
            assert (await adapter.status()).health == EngineHealth.OK
            supplies_after = {row["backend"]: row for row in service.list_agents()}
            assert [m["id"] for m in supplies_after["vibey"]["catalog_models"]] == ["gpt-6.3-astra"]
            assert supplies_after["vibey"]["catalog_models"][0]["routeable"] is True
            assert announced == ["vibey"]
        finally:
            httpd.shutdown()
            httpd.server_close()

    asyncio.run(_run())
