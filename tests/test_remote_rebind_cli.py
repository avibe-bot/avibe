"""`vibe remote rebind` at a terminal, in an isolated data root.

The backend functions are the real ones; avibe.bot is the contract peer from
``test_personal_claims``. No real account, connector, clipboard or keychain.
"""
import argparse
import builtins
import json
import sys
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config
from tests.test_pairing_recovery import pairing_host as pairing_host
from tests.test_personal_claims import claim_peer as claim_peer
from vibe import binding_admission as gate, binding_reset, cli, desktop_local_instance as local
from vibe import personal_claims, remote_access, remote_rebind


class _Terminal:
    """Both ends are a terminal; what is printed still goes to the captured streams."""

    def __init__(self, stdin=True, stdout=True):
        self.stdin = SimpleNamespace(isatty=lambda: stdin)
        self.stdout = SimpleNamespace(isatty=lambda: stdout)

    @property
    def stderr(self):
        return sys.stderr


@pytest.fixture
def terminal(claim_peer, monkeypatch):
    """A terminal on a computer that is not bound, with scripted answers."""
    from vibe import direct_certificates

    tty = _Terminal()
    monkeypatch.setattr(remote_rebind, "sys", tty)
    monkeypatch.setattr(binding_reset, "sys", tty)
    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda: None)
    monkeypatch.setattr(remote_access, "stop", lambda _: {"ok": True})
    monkeypatch.setattr(remote_access, "_stop_direct_lifecycle_before_pairing_discard", lambda _: None)
    monkeypatch.setattr(direct_certificates, "discard_direct_certificates", lambda: None)
    script = SimpleNamespace(answers=[], prompts=[], peer=claim_peer)

    def answer(prompt=""):
        script.prompts.append(prompt)
        print(prompt, end="")
        reply = script.answers.pop(0)
        if isinstance(reply, type) and issubclass(reply, BaseException):
            raise reply()
        return reply

    monkeypatch.setattr(builtins, "input", answer)
    return script


@pytest.fixture
def bound_terminal(terminal):
    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    local.ensure_installation_id()
    return terminal


def _instance():
    return V2Config.load().remote_access.vibe_cloud.instance_id


def _no_link(monkeypatch):
    monkeypatch.setattr(personal_claims, "run_link", lambda **_: pytest.fail("a bind request was started"))


#: What Avibe puts on a process it starts for an Agent of this Owner, for a Run and for a command Task.
CALLERS = {"AVIBE_SESSION_ID": "sesagent12345", "AVIBE_RUN_ID": "run_1", "AVIBE_CALLER_SOURCE": "task"}


@pytest.mark.parametrize("name", CALLERS)
def test_an_agent_with_a_terminal_of_its_own_is_not_the_person(bound_terminal, monkeypatch, capsys, name):
    monkeypatch.setenv(name, CALLERS[name])
    monkeypatch.setattr(remote_rebind, "read_state", lambda: pytest.fail("state was read"))
    _no_link(monkeypatch)

    assert remote_rebind.run() == 1 and remote_rebind.run_reset() == 1
    for entry in (binding_reset.reset_interactively, binding_reset.unbind_interactively, binding_reset.reset_local_only_interactively):
        with pytest.raises(personal_claims.ClaimError, match="local_operator_required"):
            entry(confirm=lambda: pytest.fail("it was asked"))

    assert "It does not run from an Agent" in capsys.readouterr().err
    assert _instance() == "inst_A" and not bound_terminal.prompts and not bound_terminal.peer.calls


@pytest.mark.parametrize("kind", ["stdin", "stdout", "agent"])
def test_refuses_outside_a_terminal_before_reading_or_changing_anything(bound_terminal, monkeypatch, capsys, kind):
    if kind == "agent":
        monkeypatch.setattr(cli, "_cli_invocation_authority", lambda: object())
    else:
        monkeypatch.setattr(remote_rebind, "sys", _Terminal(**{kind: False}))
    monkeypatch.setattr(remote_rebind, "read_state", lambda: pytest.fail("state was read"))
    _no_link(monkeypatch)

    assert remote_rebind.run() == 1

    captured = capsys.readouterr()
    assert "It does not run from an Agent, a Task, a script or a pipe." in captured.err
    assert captured.err.rstrip().endswith("Nothing changed.") and not captured.out
    assert _instance() == "inst_A" and not bound_terminal.prompts


@pytest.mark.parametrize("answer", ["", "y", "no", "YES please", EOFError, KeyboardInterrupt])
def test_reset_question_declines_on_anything_but_yes(bound_terminal, monkeypatch, capsys, answer):
    bound_terminal.answers = [answer]
    _no_link(monkeypatch)

    assert remote_rebind.run() == 0

    out = capsys.readouterr().out
    assert len(bound_terminal.prompts) == 1 and out.rstrip().endswith("This computer's binding is as it was.")
    assert _instance() == "inst_A" and local._installation_id() and not gate.reset_in_progress()


def _walk(script, answers):
    script.answers = list(answers)
    return remote_rebind.run()


def test_yes_resets_then_binds_only_after_the_account_and_domain_are_accepted(bound_terminal, capsys):
    """Scenario: AUTH-SETUP-212."""
    assert _walk(bound_terminal, ["yes", "y"]) == 0

    out = capsys.readouterr().out
    # What is lost is on screen before the one question that discards it.
    question = out.index("Type yes to bind as a new computer.")
    for loss in ("Remote access through fixture.avibe.bot stops at once.", "signed out", "can no longer open this computer",
                 "The Avibe on avibe.bot is not deleted.", "No credential is changed",
                 "whoever holds the copy can still use it", "This cannot be undone."):
        assert out.index(loss) < question, loss
    # The browser way comes first and says who may have to sign in once more.
    assert out.index("1. Bind remote access again") < out.index("2. Bind as a new computer") < question
    assert "ssh -L 5123:127.0.0.1:5123" in out and "phones and browsers may have to sign in once more." in out
    # The account and domain shown are the ones avibe.bot reported, before anything is accepted.
    link = out.index("https://avibe.bot/connect/ABCD234567")
    account = out.index("Account: actual@fixture.test")
    assert question < out.index("no longer bound to any Avibe") < link < account < out.index("[y/N]")
    assert out.index("Address: fixture.avibe.bot") > account
    assert "Bound. This computer's Avibe is at https://fixture.avibe.bot, owned by actual@fixture.test." in out
    assert bound_terminal.peer.decisions == ["owner-id"] and _instance() == "inst_A"
    # Names: thirty days in general words, nothing promised, and never the margin.
    assert "for 30 days" in out and "48 hours" not in out and "it is not guaranteed" in out


@pytest.mark.parametrize("answer", ["", "n", "yes?", EOFError, KeyboardInterrupt])
def test_account_question_declines_and_leaves_the_computer_unbound(terminal, capsys, answer):
    assert _walk(terminal, [answer]) == 1

    out = capsys.readouterr().out
    assert "Account: actual@fixture.test" in out and "nothing was bound" in out
    assert out.rstrip().endswith("vibe remote login")
    assert terminal.peer.decisions == ["decline"] and not _instance()


def test_output_and_logs_carry_no_identity_or_proof(bound_terminal, capsys, caplog):
    cloud = V2Config.load().remote_access.vibe_cloud
    secrets = {local._installation_id(), cloud.instance_secret, cloud.tunnel_token, cloud.session_secret,
               bound_terminal.peer.key}
    caplog.set_level("DEBUG")

    assert _walk(bound_terminal, ["yes", "y"]) == 0

    claim = bound_terminal.peer.calls[-1][1]
    new = V2Config.load().remote_access.vibe_cloud
    secrets |= {local._installation_id(), claim["claim_id"], claim["code_verifier"], new.session_secret}
    captured = capsys.readouterr()
    shown = captured.out + captured.err + caplog.text
    assert len(secrets) >= 8 and all(secrets)
    assert [value for value in secrets if value in shown] == []


LINK_REFUSALS = [
    ("active_pairing_recent", "active in\nthe last 15 minutes", "quit Avibe on that computer, wait 15 minutes"),
    ("paired_installation_loopback_required", "not through a link", "ssh -L 5123:127.0.0.1:5123"),
    ("control_plane_unreachable", "could not be reached, so nothing was bound", "vibe remote login"),
    ("rate_limited", "Wait 42\nseconds", "vibe remote login"),
    ("pairing_recovery_required", "may have completed on avibe.bot", "Do not start another one."),
    ("expired", "expired before it was approved", "vibe remote login"),
    ("fresh_claim_required", "lost after you accepted", "approve once more"),
    ("claim_in_progress", "already open", "Finish or cancel that one first."),
    (
        "name_taken",
        "This name is already registered. Nothing was bound.\nRun this and choose another:\n  vibe remote login",
        "vibe remote login",
    ),
    ("binding_unavailable", "gave no reason", "vibe remote login"),
    ("some_new_code", "did not complete this request", "(code: some_new_code)"),
    ("Not A Code!", "did not complete this request", "(code: unknown)"),
]


@pytest.mark.parametrize("code,truth,way_out", LINK_REFUSALS, ids=[row[0] for row in LINK_REFUSALS])
def test_each_link_refusal_says_what_is_true_and_the_way_out(terminal, monkeypatch, capsys, code, truth, way_out):
    monkeypatch.setattr(personal_claims, "run_link",
                        lambda **_: {"state": "error", "code": code, "retry_after_seconds": 42})

    assert remote_rebind.run() == 1

    out = capsys.readouterr().out
    assert truth in out and way_out in out
    if code == "name_taken":
        assert remote_rebind.TEXT["name_taken"] == truth
    # A computer with nothing left on it has nothing to reset, so nothing is asked.
    assert not terminal.prompts and "reset" not in out.lower()


def test_new_computer_after_the_loopback_refusal_is_a_separate_question_that_defaults_to_no(terminal, monkeypatch, capsys):
    local.ensure_installation_id()  # What an earlier binding leaves behind.
    before = local._installation_id()
    monkeypatch.setattr(personal_claims, "run_link",
                        lambda **_: {"state": "error", "code": "paired_installation_loopback_required"})

    assert _walk(terminal, [""]) == 1

    out = capsys.readouterr().out
    assert len(terminal.prompts) == 1 and "Type yes to bind as a new computer." in terminal.prompts[0]
    assert "This computer is not bound now." in out and "Nothing changed." in out
    assert local._installation_id() == before


def test_unexplained_refusal_infers_nothing_and_offers_no_reset(terminal, monkeypatch, capsys):
    # The identity exists from the first request, so it proves no earlier binding.
    local.ensure_installation_id()
    monkeypatch.setattr(personal_claims, "run_link", lambda **_: {"state": "error", "code": "binding_unavailable"})
    monkeypatch.setattr(binding_reset, "reset_interactively", lambda **_: pytest.fail("a reset was offered"))

    assert remote_rebind.run() == 1

    refusal = capsys.readouterr().out.split("avibe.bot refused", 1)[1]
    assert "gave no reason" in refusal and "Nothing was bound." in refusal and not terminal.prompts
    assert not any(word in refusal for word in ("before", "belongs", "new computer", "account"))


def test_interrupt_while_waiting_says_where_the_computer_stands(terminal, monkeypatch, capsys):
    def interrupted(**_):
        raise KeyboardInterrupt

    monkeypatch.setattr(personal_claims, "run_link", interrupted)

    assert remote_rebind.run() == 1

    out = capsys.readouterr().out
    assert "Stopped. Nothing was bound; this computer is not bound." in out
    assert out.rstrip().endswith("vibe remote login")


def test_reset_stopped_midway_names_its_state_and_the_same_command_continues_it(bound_terminal, monkeypatch, capsys):
    with monkeypatch.context() as patch:
        patch.setattr(personal_claims, "run_link", lambda **_: pytest.fail("a bind request was started"))
        patch.setattr(binding_reset, "_advance", lambda _: (_ for _ in ()).throw(OSError("fixture crash")))
        assert _walk(bound_terminal, ["yes"]) == 1
    first = capsys.readouterr().out
    assert "The reset started and did not finish." in first and "stays off" in first
    assert first.rstrip().endswith("vibe remote rebind") and "fixture crash" not in first
    assert gate.reset_in_progress() and len(bound_terminal.prompts) == 1

    # The same command finishes that reset without asking again, then binds as usual.
    assert _walk(bound_terminal, ["y"]) == 0
    second = capsys.readouterr().out
    assert "Binding: a reset is unfinished" in second and "Finishing it now." in second
    assert "Type yes" not in second and second.index("no longer bound to any Avibe") < second.index("Open this link on your phone")
    assert not gate.reset_in_progress() and bound_terminal.peer.decisions == ["owner-id"]


UNFINISHED = [
    ("pairing_recovery_required", {"state": "bound"}, None, "Finished. This computer is bound:", 0, False),
    ("pairing_recovery_required", {"state": "idle"}, "unpaired", "Nothing is left to continue", 0, True),
    ("pairing_recovery_required", {"state": "idle"}, "pairing_recovery_required", "working on it right now", 1, False),
    ("pairing_recovery_required", {"state": "operation_in_progress"}, None, "working on it right now", 1, False),
    ("pairing_recovery_required", {"state": "pairing_recovery_required", "reason_code": "exact_replay_pending"},
     None, "It has not finished", 1, False),
    ("resetting", {"state": "unpaired"}, None, "no longer bound to any Avibe", 0, True),
    ("resetting", {"state": "resetting"}, None, "It could not finish yet.", 1, False),
    ("resetting", {"state": "operation_in_progress"}, None, "working on it right now", 1, False),
    ("resetting", {"state": "idle"}, "resetting", "working on it right now", 1, False),
    ("resetting", {"state": "mystery"}, None, "(code: mystery)", 1, False),
]


@pytest.mark.parametrize("start,resumed,reread,sentence,code,binds", UNFINISHED)
def test_unfinished_work_is_continued_not_restarted(terminal, monkeypatch, capsys, start, resumed, reread, sentence, code, binds):
    states = iter([start, reread])
    monkeypatch.setattr(remote_rebind, "read_state", lambda: (next(states, "bound"), True, None))
    monkeypatch.setattr(remote_rebind, "_resume", lambda **_: resumed)
    monkeypatch.setattr(binding_reset, "reset_interactively", lambda **_: pytest.fail("a reset was offered"))
    linked = []
    monkeypatch.setattr(remote_rebind, "_link", lambda ctx, **kw: linked.append(kw) or 0)

    assert remote_rebind.run() == code

    out = capsys.readouterr().out
    assert sentence in out and bool(linked) is binds and not terminal.prompts
    # "Finished" is said only when the step itself reported the binding complete.
    assert ("Finished." in out) is (resumed == {"state": "bound"})


def _unfinished_attempt(monkeypatch, issuer):
    """A binding accepted on avibe.bot whose saving on this computer was cut short."""
    from uuid import uuid4

    sends = []

    def request(_url, payload, **_kw):
        sends.append(dict(payload))
        return issuer(len(sends))

    monkeypatch.setattr(remote_access, "_json_request", request)
    cfg, ident = V2Config.load(), local.ensure_installation_id()
    result = remote_access.pair_personal_claim(
        key="vrp2_" + "A" * 43, backend_url="https://backend.test", device="test",
        revision=local.claim_revision(cfg, ident, None), installation=ident, subject="owner",
        claim_id=str(uuid4()), instance_id="inst_A", hostname="fixture.avibe.bot", binding_disposition="existing")
    assert not result["ok"]
    return sends


def test_an_attempt_avibe_bot_refused_for_good_is_said_once_and_is_not_called_unrecorded(bound_terminal, monkeypatch, capsys):
    def refuse(_n):
        raise remote_access.BackendRequestError(409, {"error": "registration_indeterminate"})

    sends = _unfinished_attempt(monkeypatch, refuse)
    _no_link(monkeypatch)

    assert _walk(bound_terminal, [""]) == 0

    out = capsys.readouterr().out
    # The refused request no longer holds the binding: the state is the ordinary one.
    assert "Binding: bound" in out and "unfinished" not in out
    assert out.count("has refused an earlier attempt to bind this computer, for good.") == 1
    # It is not called unrecorded: it may have taken effect, and the way out is named.
    assert "It may still have taken effect on avibe.bot. If remote\naccess stops working, bind again." in out
    # No dialogue of its own: the same two ways and the same question, default no.
    assert out.index("for good.") < out.index("1. Bind remote access again") < out.index("Type yes")
    assert len(bound_terminal.prompts) == 1 and len(sends) == 1 and _instance() == "inst_A"


@pytest.mark.parametrize("identity", ["missing", "replaced"])
def test_a_saved_binding_this_computer_can_no_longer_finish_still_reaches_the_reset_question(
        bound_terminal, monkeypatch, capsys, identity):
    from tests.test_pairing_recovery import _fail_config_publication_once, _response

    # avibe.bot accepted, the answer was sealed, and saving it on this computer failed.
    _fail_config_publication_once(monkeypatch)
    sends = _unfinished_attempt(monkeypatch, lambda _n: {**_response(), "binding_disposition": "existing"})
    assert remote_access._read_pending_pairing_record()[0]["phase"] == "redeemed"
    local._identity_path().unlink()
    if identity == "replaced":
        local.ensure_installation_id()

    with monkeypatch.context() as patch:
        _no_link(patch)
        assert _walk(bound_terminal, [""]) == 0
    out = capsys.readouterr().out
    assert "Binding: an earlier attempt is unfinished" in out
    assert "cannot be used on this computer" in out and "will not guess whether it completed" in out
    # Not a dead end: the one way out is offered, with everything a reset says, default no.
    assert out.index("Binding as a new computer clears that record.") < out.index("You lose:") < out.index("Type yes")
    assert len(sends) == 1 and _instance() == "inst_A" and remote_access._pending_pairing_path().exists()

    assert _walk(bound_terminal, ["yes", "y"]) == 0
    assert "Bound. This computer's Avibe is at" in capsys.readouterr().out
    assert not remote_access._pending_pairing_path().exists() and bound_terminal.peer.decisions == ["owner-id"]


def test_an_expired_attempt_is_never_reported_as_a_finished_binding(bound_terminal, monkeypatch, capsys):
    # Approved, cut short, and by the time the command runs the key has expired:
    # the backend settles the record itself and the old binding is untouched.
    def issuer(n):
        if n == 1:
            raise TimeoutError
        raise remote_access.BackendRequestError(400, {"error": "pairing_key_expired"})

    sends = _unfinished_attempt(monkeypatch, issuer)
    old_secret = V2Config.load().remote_access.vibe_cloud.session_secret
    _no_link(monkeypatch)

    assert _walk(bound_terminal, [""]) == 0

    out = capsys.readouterr().out
    assert len(sends) == 2 and not remote_access._pending_pairing_path().exists()
    assert "Finished" not in out and "Nothing is left to continue" in out and "did not complete it" in out
    # It then shows where the computer stands and offers the ordinary ways, default no.
    after = out[out.index("Nothing is left to continue"):]
    assert after.index("Binding: bound") < after.index("1. Bind remote access again") < after.index("Type yes")
    assert V2Config.load().remote_access.vibe_cloud.session_secret == old_secret and _instance() == "inst_A"


def test_a_state_this_command_does_not_know_stops_without_offering_anything(bound_terminal, monkeypatch, capsys):
    monkeypatch.setattr(personal_claims.rebind_claims, "overview",
                        lambda: {"binding_state": "quarantined", "connector_still_running": False})
    monkeypatch.setattr(binding_reset, "reset_interactively", lambda **_: pytest.fail("a reset was offered"))
    _no_link(monkeypatch)

    assert remote_rebind.run() == 1

    out = capsys.readouterr().out
    assert "could not tell what state" in out and "(code: quarantined)" in out and "damaged" not in out
    assert not bound_terminal.prompts


def test_a_computer_that_is_not_bound_is_not_told_it_loses_a_binding(terminal, monkeypatch, capsys):
    remote_access._pending_pairing_path().parent.mkdir(parents=True, exist_ok=True)
    remote_access._pending_pairing_path().write_text("left over, unreadable")
    _no_link(monkeypatch)

    assert _walk(terminal, [""]) == 0

    out = capsys.readouterr().out
    assert "the binding record on this computer is damaged" in out and "This computer is not bound now." in out
    for untrue in ("forgets the Avibe it is bound to", "Remote access through", "Everyone you gave access to"):
        assert untrue not in out


def test_completing_an_earlier_binding_is_its_own_question_never_the_reset_question(bound_terminal, monkeypatch, capsys):
    from tests.test_pairing_recovery import _response

    def issuer(n):
        if n == 1:
            raise TimeoutError
        return {**_response(), "binding_disposition": "existing"}

    sends = _unfinished_attempt(monkeypatch, issuer)
    gate.reset_intent_path().write_text("{")
    before = (gate.reset_intent_path().read_bytes(), remote_access._pending_pairing_path().read_bytes())
    _no_link(monkeypatch)
    monkeypatch.setattr(binding_reset, "reset_interactively", lambda **_: pytest.fail("the reset question was used"))

    for answer in ("", "yes please", EOFError, KeyboardInterrupt):
        assert _walk(bound_terminal, [answer]) == 0
        out = capsys.readouterr().out
        assert "Two unfinished things are on this computer:" in out
        assert "      Address: fixture.avibe.bot" in out and "its record on this computer is damaged." in out
        assert "Answer yes to complete the binding and drop the reset." in out
        assert "Type yes to bind as a new computer" not in out and "You lose:" not in out
        assert out.rstrip().endswith("Both are as they were, with remote access off.")
        assert before == (gate.reset_intent_path().read_bytes(), remote_access._pending_pairing_path().read_bytes())
    assert len(sends) == 1 and all("Complete the binding and drop the reset?" in prompt for prompt in bound_terminal.prompts)

    # The domain that was shown is the one handed back for the backend to hold the answer to.
    asked_for = []
    original = remote_rebind._resume
    monkeypatch.setattr(remote_rebind, "_resume", lambda **kw: asked_for.append(kw.get("expected_hostname")) or original(**kw))
    assert _walk(bound_terminal, ["y"]) == 0
    out = capsys.readouterr().out
    assert asked_for == [None, "fixture.avibe.bot"]
    assert "The reset was dropped." in out and "Finished. This computer is bound: https://fixture.avibe.bot" in out
    # Completing the binding does not claim remote access is back: it names the command that starts it.
    assert out.rstrip().endswith("vibe remote start") and "restored" not in out
    assert len(sends) == 2 and sends[0] == sends[1] and not gate.reset_in_progress() and _instance() == "inst_A"


def test_stopping_after_yes_to_completing_a_binding_says_where_the_computer_stands(bound_terminal, monkeypatch, capsys):
    from vibe import binding_recovery

    _unfinished_attempt(monkeypatch, lambda _n: (_ for _ in ()).throw(TimeoutError()))
    gate.reset_intent_path().write_text("{")
    monkeypatch.setattr(binding_recovery, "_run_pair", lambda _record: (_ for _ in ()).throw(KeyboardInterrupt()))
    _no_link(monkeypatch)

    assert _walk(bound_terminal, ["y"]) == 1

    out = capsys.readouterr().out
    # The reset record is already gone and the binding is still to be completed.
    assert not gate.reset_in_progress() and remote_access._pending_pairing_path().exists()
    assert "nothing was done" not in out.lower() and "The reset was dropped." in out
    assert "It has not finished" in out and out.rstrip().endswith("vibe remote rebind")


@pytest.mark.parametrize("damage,category", [
    ("record", "its record on this computer is damaged."),
    ("config", "this computer's binding changed after it was started."),
])
def test_a_reset_that_cannot_continue_is_replaced_only_by_asking_for_a_new_reset(bound_terminal, monkeypatch, capsys, damage, category):
    from config.v2_config import config_file_lock

    cfg = V2Config.load()
    with gate.admitted("reset"), config_file_lock():
        binding_reset._seal(cfg)
    if damage == "record":
        gate.reset_intent_path().write_text("{")
    else:
        cfg.remote_access.vibe_cloud.instance_secret = "changed-key"
        cfg.save()
    before = gate.reset_intent_path().read_bytes()

    with monkeypatch.context() as patch:
        _no_link(patch)
        assert _walk(bound_terminal, [""]) == 0
    out = capsys.readouterr().out
    assert "Binding: a reset cannot finish" in out and category in out
    # It reads as a reset of this computer, with everything a reset says, not as a repair.
    assert "What follows is a new reset of this computer as it is now." in out
    assert out.index("You lose:") < out.index("This cannot be undone.") < out.index("Type yes to bind as a new computer.")
    assert "repair" not in out.lower()
    # Declining leaves the earlier reset unfinished, and says so.
    assert "The earlier reset is still unfinished, and remote access on\nthis computer stays off." in out
    assert "binding is as it was" not in out
    assert gate.reset_intent_path().read_bytes() == before and _instance() == "inst_A"

    assert _walk(bound_terminal, ["yes", "y"]) == 0
    out = capsys.readouterr().out
    assert out.index("no longer bound to any Avibe") < out.index("Open this link on your phone")
    assert not gate.reset_in_progress() and bound_terminal.peer.decisions == ["owner-id"]


def test_stopping_after_yes_to_a_new_reset_does_not_say_nothing_changed(bound_terminal, monkeypatch, capsys):
    from config.v2_config import config_file_lock
    from vibe import binding_recovery

    with gate.admitted("reset"), config_file_lock():
        binding_reset._seal(V2Config.load())
    gate.reset_intent_path().write_text("{")
    resume_reset = binding_recovery._resume_reset
    calls = []

    def interrupted_after_sealing():
        calls.append(1)
        if len(calls) == 2:  # The first call only reports why the old reset cannot continue.
            raise KeyboardInterrupt
        return resume_reset()

    monkeypatch.setattr(binding_recovery, "_resume_reset", interrupted_after_sealing)
    _no_link(monkeypatch)

    assert _walk(bound_terminal, ["yes"]) == 1

    out = capsys.readouterr().out
    assert binding_reset._read()["phase"] == "retire"  # The new reset is sealed and has not run.
    assert "Nothing changed" not in out and "The reset started and did not finish." in out
    assert out.rstrip().endswith("vibe remote rebind")


@pytest.mark.parametrize("verifiable", [True, False])
def test_a_reset_is_replaced_only_where_its_scope_can_be_verified(bound_terminal, monkeypatch, capsys, verifiable):
    from config.v2_config import config_file_lock

    with gate.admitted("reset"), config_file_lock():
        binding_reset._seal(V2Config.load())
    marker = gate.reset_intent_path()
    marker.write_text("{")
    remote_access._pending_pairing_path().write_text("not a pairing record")
    if not verifiable:
        # A record that is a link elsewhere says nothing safe about this data root.
        elsewhere = marker.with_name("elsewhere.json")
        marker.rename(elsewhere)
        marker.symlink_to(elsewhere)
    _no_link(monkeypatch)

    assert _walk(bound_terminal, [""]) == (0 if verifiable else 1)

    out = capsys.readouterr().out
    if verifiable:
        # As wide as a first reset: the same question with the same weight, default no.
        assert out.index("You lose:") < out.index("Type yes to bind as a new computer.")
        assert out.rstrip().endswith("this computer stays off.") and len(bound_terminal.prompts) == 1
    else:
        assert "neither be finished nor\nreplaced by a new one safely from here" in out and "docs.avibe.bot" in out
        assert not bound_terminal.prompts
    assert gate.reset_in_progress() and _instance() == "inst_A"


def test_status_start_and_pair_say_what_the_binding_needs(bound_terminal, monkeypatch, capsys):
    json_off = SimpleNamespace(json=False)
    monkeypatch.setattr(remote_rebind, "read_state", lambda: ("binding_rejected", True, None))
    refused_line = "Remote access isn't connected: this computer's binding is no longer valid. Bind again to restore it."
    direct_block = {
        "enabled": True,
        "state": "running",
        "reason": "published",
        "transport_running": True,
    }

    # Refused AND running: address can still open this Avibe, so keep running status + Binding refusal line.
    monkeypatch.setattr(
        remote_access,
        "status",
        lambda config=None: {
            "ok": True,
            "provider": "vibe_cloud",
            "enabled": True,
            "public_url": "https://fixture-app.avibe.bot",
            "paired": True,
            "running": True,
            "pid": 1234,
            "pid_state": "cloudflared",
            "binary_found": True,
        },
    )
    monkeypatch.setattr(remote_access, "connector_requested", lambda: True)
    monkeypatch.setattr(remote_access, "_running_connector_has_metrics", lambda pid: True)
    monkeypatch.setattr(remote_access, "connector_connects", lambda **_kw: True)
    monkeypatch.setattr(remote_access, "avibe_state", lambda **_kw: "running")
    monkeypatch.setattr(remote_access, "live_direct_status", lambda _cfg: dict(direct_block))
    assert cli.cmd_remote_status(json_off) == 0
    running_out = capsys.readouterr().out
    assert "  Status: running" in running_out
    assert "  Tunnel: connected" in running_out
    assert "  Direct paths: enabled" in running_out
    assert "  Binding: refused by avibe.bot. Bind again, with the same address if you like: vibe remote login" in running_out
    assert refused_line not in running_out
    assert "  Next: vibe remote login" not in running_out

    assert cli.cmd_remote_status(SimpleNamespace(json=True)) == 0
    running_payload = json.loads(capsys.readouterr().out)
    assert running_payload["binding_state"] == "binding_rejected"
    assert running_payload["running"] is True
    assert running_payload["tunnel_connected"] is True
    assert running_payload["direct"] == direct_block

    # Refused AND unknown process state (`pid_state == "unknown"`): never claim "not connected".
    monkeypatch.setattr(
        remote_access,
        "status",
        lambda config=None: {
            "ok": True,
            "provider": "vibe_cloud",
            "enabled": True,
            "public_url": "https://fixture-app.avibe.bot",
            "paired": True,
            "running": False,
            "pid": None,
            "pid_state": "unknown",
            "connector_presence": "unknown",
            "binary_found": True,
        },
    )
    assert cli.cmd_remote_status(json_off) == 0
    unknown_out = capsys.readouterr().out
    assert refused_line not in unknown_out
    assert "  Next: vibe remote login" not in unknown_out
    assert "  Tunnel: stopped" not in unknown_out
    assert "  Binding: refused by avibe.bot. Bind again, with the same address if you like: vibe remote login" in unknown_out

    # Refused AND active dead (`running: False`, `pid_state: "dead"`) while secondary connector is alive (`connector_presence: "running"`):
    # never claim "not connected" or "Tunnel: stopped"; report running + Binding refusal line.
    monkeypatch.setattr(
        remote_access,
        "status",
        lambda config=None: {
            "ok": True,
            "provider": "vibe_cloud",
            "enabled": True,
            "public_url": "https://fixture-app.avibe.bot",
            "paired": True,
            "running": False,
            "pid": None,
            "pid_state": "dead",
            "connector_presence": "running",
            "binary_found": True,
        },
    )
    assert cli.cmd_remote_status(json_off) == 0
    secondary_out = capsys.readouterr().out
    assert "  Status: running" in secondary_out
    assert "  Tunnel: running" in secondary_out
    assert "  Tunnel: stopped" not in secondary_out
    assert "  Tunnel: connected" not in secondary_out
    assert refused_line not in secondary_out
    assert "  Next: vibe remote login" not in secondary_out
    assert "  Binding: refused by avibe.bot. Bind again, with the same address if you like: vibe remote login" in secondary_out

    # `_print_remote_already_configured` follows the same secondary-presence rule.
    cli._print_remote_already_configured({
        "ok": True,
        "paired": True,
        "enabled": True,
        "running": False,
        "pid_state": "dead",
        "connector_presence": "running",
        "public_url": "https://fixture-app.avibe.bot",
    })
    already_secondary = capsys.readouterr().out
    assert "Tunnel: running" in already_secondary
    assert "Tunnel: stopped" not in already_secondary

    cli._print_remote_already_configured({
        "ok": True,
        "paired": True,
        "enabled": True,
        "running": False,
        "pid_state": "dead",
        "connector_presence": "unknown",
        "public_url": "https://fixture-app.avibe.bot",
    })
    assert "Tunnel: stopped" not in capsys.readouterr().out

    # Refused AND running: False with missing or newer/unreadable `connector_presence`: never claim stopped or not connected.
    for extra in ({}, {"connector_presence": "unknown"}, {"connector_presence": "newer_state"}):
        monkeypatch.setattr(
            remote_access,
            "status",
            lambda config=None, _extra=extra: {
                "ok": True,
                "provider": "vibe_cloud",
                "enabled": True,
                "public_url": "https://fixture-app.avibe.bot",
                "paired": True,
                "running": False,
                "pid": None,
                "pid_state": "dead",
                "binary_found": True,
                **_extra,
            },
        )
        assert cli.cmd_remote_status(json_off) == 0
        unconfirmed_out = capsys.readouterr().out
        assert refused_line not in unconfirmed_out
        assert "  Tunnel: stopped" not in unconfirmed_out
        assert "  Tunnel: waiting" not in unconfirmed_out
        assert "  Next: vibe remote login" not in unconfirmed_out
        assert "  Binding: refused by avibe.bot. Bind again, with the same address if you like: vibe remote login" in unconfirmed_out

    # Refused AND confirmed stopped (`connector_presence: "stopped"`): short refused result, probes skipped in human mode, raw JSON preserved.
    monkeypatch.setattr(
        remote_access,
        "status",
        lambda config=None: {
            "ok": True,
            "provider": "vibe_cloud",
            "enabled": True,
            "public_url": "https://fixture-app.avibe.bot",
            "paired": True,
            "running": False,
            "pid": None,
            "pid_state": "none",
            "connector_presence": "stopped",
            "binary_found": True,
            "direct": dict(direct_block),
        },
    )
    monkeypatch.setattr(remote_access, "connector_connects", lambda **_kw: pytest.fail("probed tunnel on refused stopped human output"))
    monkeypatch.setattr(remote_access, "avibe_state", lambda **_kw: pytest.fail("probed avibe on refused stopped human output"))
    monkeypatch.setattr(remote_access, "live_direct_status", lambda *_a, **_kw: pytest.fail("probed live direct on refused stopped human output"))
    assert cli.cmd_remote_status(json_off) == 0
    out = capsys.readouterr().out
    assert f"  Status: {refused_line}" in out
    assert "  Next: vibe remote login" in out
    assert "  Bound: yes" in out
    assert "  Enabled: yes" in out
    assert "  Status: running" not in out
    assert "  Status: bound" not in out
    assert "  Tunnel:" not in out
    assert "  Avibe:" not in out
    assert "  Direct " not in out
    assert "  Binding: refused by avibe.bot" not in out

    # Even when a caller already holds `avibe` or `direct` in the dict, `_print_remote_status` suppresses both when confirmed stopped.
    cli._print_remote_status({
        "ok": True,
        "paired": True,
        "enabled": True,
        "running": False,
        "pid_state": "none",
        "connector_presence": "stopped",
        "binding_state": "binding_rejected",
        "avibe": "not_running",
        "direct": dict(direct_block),
    })
    direct_out = capsys.readouterr().out
    assert "  Avibe:" not in direct_out
    assert "  Direct " not in direct_out

    monkeypatch.setattr(remote_access, "connector_connects", lambda **_kw: False)
    monkeypatch.setattr(remote_access, "avibe_state", lambda **_kw: "not_running")
    monkeypatch.setattr(remote_access, "live_direct_status", lambda _cfg: dict(direct_block))
    assert cli.cmd_remote_status(SimpleNamespace(json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["binding_state"] == "binding_rejected"
    assert payload["running"] is False
    assert payload["paired"] is True
    assert payload["enabled"] is True
    assert payload["connector_requested"] is True
    assert payload["avibe"] == "not_running"
    assert payload["direct"] == direct_block

    for error, sentence in (("binding_rejected", "avibe.bot is refusing this computer's binding."),
                            ("reset_in_progress", "a reset of this computer's binding has not finished.")):
        monkeypatch.setattr(remote_access, "start", lambda error=error: {"ok": False, "error": error})
        assert cli.cmd_remote_start(json_off) == 1
        err = capsys.readouterr().err
        assert sentence in err and "vibe remote rebind" in err and error not in err

    # Pairing over a computer whose remote access was switched off keeps it off: not a failed start.
    monkeypatch.setattr(remote_access, "pair", lambda *_: {"ok": True, "paired": True, "enabled": True,
                                                           "pairing": {"ok": True}})
    args = SimpleNamespace(json=False, pairing_key="key_B", backend_url="https://backend.test", device_name="avibe")
    assert cli.cmd_remote_pair(args) == 0
    captured = capsys.readouterr()
    assert "Remote access was off on this computer and stays off." in captured.out and not captured.err
    assert captured.out.rstrip().endswith("vibe remote start")

    # Disabled in settings is a different state: `vibe remote start` refuses it, so the
    # hint names the setting and its file, and the start command says the same.
    monkeypatch.setattr(remote_access, "pair", lambda *_: {"ok": True, "paired": True, "enabled": False,
                                                           "pairing": {"ok": True}})
    assert cli.cmd_remote_pair(args) == 0
    out = capsys.readouterr().out
    assert "is disabled in this computer's settings and stays disabled." in out and "Turn it on with" not in out
    assert "vibe remote start does not turn it on." in out and "remote_access.vibe_cloud.enabled to true" in out
    assert str(cli.paths.get_config_path()) in out and out.rstrip().endswith("vibe remote start")

    # The same state when the pairing did try a start and the setting refused it: the same words.
    monkeypatch.setattr(remote_access, "pair", lambda *_: {
        "ok": True, "paired": True, "enabled": False, "pairing": {"ok": True},
        "start": {"ok": False, "error": "remote_access_disabled"}})
    assert cli.cmd_remote_pair(args) == 0
    captured = capsys.readouterr()
    assert captured.out == out and not captured.err


def test_a_completed_binding_on_a_computer_disabled_in_settings_does_not_point_at_start_alone(bound_terminal, monkeypatch, capsys):
    config = V2Config.load()
    config.remote_access.vibe_cloud.enabled = False
    config.save()
    monkeypatch.setattr(remote_rebind, "read_state", lambda: ("bound", False, None))

    remote_rebind._say_bound_now()

    out = capsys.readouterr().out
    assert "Finished. This computer is bound:" in out and "tunnel is not running" not in out
    assert "is disabled in this computer's settings and stays disabled." in out
    assert "vibe remote start does not turn it on." in out and out.rstrip().endswith("vibe remote start")


@pytest.mark.parametrize("case", ["bound", "unbound", "reset_record_damaged", "pairing_record_damaged"])
def test_start_on_a_computer_disabled_in_settings_names_the_setting_only_on_a_plain_bound_computer(
        monkeypatch, tmp_path, capsys, case):
    from tests.test_remote_access_vibe_cloud import _config

    # The real start against a real settings file, with no connector to launch.
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *_a, **_k: None)
    config = _config()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = False
    cloud.instance_secret = "fixture-secret"
    cloud.tunnel_token = "" if case == "unbound" else "fixture-tunnel"
    if case == "unbound":
        cloud.instance_id = cloud.instance_secret = ""
    config.save()
    if case == "reset_record_damaged":
        gate.reset_intent_path().parent.mkdir(parents=True, exist_ok=True)
        gate.reset_intent_path().write_text("{")
    elif case == "pairing_record_damaged":
        remote_access._pending_pairing_path().parent.mkdir(parents=True, exist_ok=True)
        remote_access._pending_pairing_path().write_text("not a pairing record")

    assert cli.cmd_remote_start(SimpleNamespace(json=False)) == 1

    err = capsys.readouterr().err
    if case == "bound":
        assert "Remote access was not started: it is disabled in this computer's settings." in err
        assert "remote_access.vibe_cloud.enabled to true" in err and str(cli.paths.get_config_path()) in err
        assert "remote_access_disabled" not in err
    elif case == "unbound":
        # Nothing to enable on a computer that is not bound; that output is unchanged here.
        assert "settings file" not in err and "remote_access_disabled" in err
    else:
        assert "settings file" not in err and "enabled" not in err and "remote_access_disabled" not in err
        assert err.startswith("Remote access was not started") and err.rstrip().endswith("vibe remote rebind")
        assert ("a reset of this computer's binding has not finished" in err) is (case == "reset_record_damaged")


_REAL_START, _REAL_STATUS = remote_access.start, remote_access.status


@pytest.mark.parametrize("unfinished,sentence", [
    ("reset", "a reset of this computer's binding has not finished.\nContinue it: vibe remote rebind"),
    ("pairing", "an earlier attempt to bind this computer has not finished.\nContinue it: vibe remote rebind"),
    ("refused", "avibe.bot is refusing this computer's binding.\nSee what can be done: vibe remote rebind"),
])
def test_start_never_sends_a_person_to_edit_the_setting_while_binding_work_stands_in_the_way(
        bound_terminal, monkeypatch, capsys, unfinished, sentence):
    """The setting is part of what a reset and a saved pairing compare: editing it would break them."""
    import time

    from config.v2_config import config_file_lock
    from tests.test_pairing_recovery import _fail_config_publication_once, _response
    from vibe import binding_health
    from vibe.account_session_revoke import pairing_epoch

    config = V2Config.load()
    config.remote_access.vibe_cloud.enabled = False
    config.save()
    if unfinished == "reset":
        with gate.admitted("reset"), config_file_lock():
            binding_reset._seal(V2Config.load())
    elif unfinished == "pairing":
        # Accepted and redeemed on avibe.bot, not yet published on this computer.
        _fail_config_publication_once(monkeypatch)
        _unfinished_attempt(monkeypatch, lambda _n: {**_response(), "binding_disposition": "existing"})
        assert remote_access._read_pending_pairing_record()[0]["phase"] == "redeemed"
    else:
        binding_health._path().write_text(json.dumps({"epoch": pairing_epoch(V2Config.load()), "since": time.time()}))
    before = remote_rebind.read_state()[0]
    assert before == {"reset": "resetting", "pairing": "pairing_recovery_required", "refused": "binding_rejected"}[unfinished]
    monkeypatch.setattr(remote_access, "start", _REAL_START)
    monkeypatch.setattr(remote_access, "status", _REAL_STATUS)
    settings = cli.paths.get_config_path().read_bytes()

    assert cli.cmd_remote_start(SimpleNamespace(json=False)) == 1

    err = capsys.readouterr().err
    assert err == "Remote access was not started: " + sentence + "\n"
    # Nothing was changed, and the unfinished work is still where it was.
    assert cli.paths.get_config_path().read_bytes() == settings and remote_rebind.read_state()[0] == before


@pytest.mark.parametrize("email,shown", [
    ("b@example.test", True), (None, False), ("b@example.test\nInjected line", False), ("a***@b***", False),
])
def test_other_account_names_only_the_confirming_address_and_offers_no_reset(terminal, monkeypatch, capsys, email, shown):
    # A computer whose installation still maps to someone's Avibe, joined in the browser from another account.
    local.ensure_installation_id()
    monkeypatch.setattr(personal_claims, "run_link", lambda **_: {
        "state": "error", "code": "other_account", **({"confirming_account_email": email} if email else {})})
    monkeypatch.setattr(binding_reset, "reset_interactively", lambda **_: pytest.fail("a reset was offered"))

    assert remote_rebind.run() == 1

    out = capsys.readouterr().out
    assert not terminal.prompts and "new computer" not in out
    if shown:
        assert "not under b@example.test" in out
        # The way that works for a computer bound before; a link would be refused again.
        assert "ssh -L 5123:127.0.0.1:5123" in out and "go to Devices and turn on remote\naccess." in out
        assert "vibe remote rebind" not in out
    else:
        assert "gave no reason" in out and "not under" not in out and "Injected" not in out and "***" not in out


def test_rebind_help_says_binding_as_new_deletes_first(monkeypatch):
    """Since 3.2.8 binding as new deletes the Avibe on avibe.bot first; the help must not say otherwise."""
    monkeypatch.setenv("COLUMNS", "80")
    remote = next(a for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction)).choices["remote"]
    rebind = next(a for a in remote._actions if isinstance(a, argparse._SubParsersAction)).choices["rebind"]
    shown = " ".join(rebind.format_help().split())

    assert "Deletes this computer's Avibe on avibe.bot first" in shown
    assert "is not deleted" not in shown and "delete the old Avibe on avibe.bot first" not in shown


@pytest.mark.parametrize("open_mailbox", [True, False])
@pytest.mark.parametrize("ending", ["reset", "unbind", "local"])
def test_open_mailboxes_are_among_what_is_lost_before_the_question(bound_terminal, monkeypatch, capsys, ending, open_mailbox):
    from core import mail_names

    monkeypatch.setattr(mail_names, "has_open_mailbox", lambda: open_mailbox, raising=False)
    question = remote_rebind.TEXT["local_reset_question"]
    if ending == "local":
        bound_terminal.answers = [""]
        assert remote_rebind.run_reset() == 0
    else:
        ctx = remote_rebind._context()
        if ending == "reset":
            remote_rebind._print_reset_disclosure(ctx, None, bound=True)
        else:
            remote_rebind._print_unbind_disclosure(ctx)

    out = capsys.readouterr().out
    closes = "Every mailbox on this Avibe closes, and friends have to be added again."
    stays = "Letters already here stay; those still on their way to it are lost."
    assert (closes in out, stays in out) == (open_mailbox, open_mailbox)
    lost, kept = out.index(remote_rebind.TEXT["reset_lose_heading"]), out.index("You keep:")
    if open_mailbox:
        assert lost < out.index(closes) < out.index(stays) < kept
    if ending == "local":
        # The way out is still offered, once, and Enter changes nothing.
        assert bound_terminal.prompts == [question] and kept < out.index(question)
        assert _instance() == "inst_A" and not gate.reset_in_progress()
