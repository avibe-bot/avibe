"""``vibe bot`` and ``vibe agent run --bot`` (``docs/plans/bots.md`` D4)."""

from __future__ import annotations

import core.scheduled_tasks as scheduled_tasks
import core.vibe_agents as vibe_agents


import json
import re
import shlex
import sys
from unittest.mock import patch

import pytest

import vibe.cli as cli

pytestmark = pytest.mark.usefixtures("in_process_cli_control")
from storage.importer import ensure_sqlite_state


@pytest.fixture()
def home(monkeypatch, tmp_path):
    for key in ("AVIBE_SESSION_ID", "AVIBE_RUN_ID", "AVIBE_CALLER_SOURCE", "AVIBE_CALLER_BACKEND"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    store = vibe_agents.VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
    finally:
        store.close()
    return tmp_path


def _run(monkeypatch, capsys, *argv: str) -> tuple[int, dict]:
    monkeypatch.setattr(sys, "argv", ["vibe", *argv])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    captured = capsys.readouterr()
    return exc.value.code, json.loads(captured.out or captured.err)


def test_bot_commands_print_json_envelopes(home, monkeypatch, capsys):
    code, created = _run(
        monkeypatch, capsys, "bot", "create", "--name", "首席安全官", "--handle", "cso", "--role", "Reviews security."
    )
    assert code == 0, created
    assert (created["kind"], created["bot"]["handle"], created["bot"]["directory"]) == (
        "bot", "cso", str(home / "bots" / "cso"),
    )
    code, listed = _run(monkeypatch, capsys, "bot", "list")
    assert [bot["handle"] for bot in listed["bots"]] == ["main", "cso"]
    code, updated = _run(monkeypatch, capsys, "bot", "update", "cso", "--emoji", "🛡️", "--hue", "210")
    assert updated["bot"]["avatar"] == {"kind": "emoji", "emoji": "🛡️", "hue": 210}
    code, shown = _run(monkeypatch, capsys, "bot", "show", "main")
    assert (code, shown["bot"]["session_id"]) == (0, "ses_main")
    code, removed = _run(monkeypatch, capsys, "bot", "remove", "cso")
    assert (code, removed["kind"], removed["session_id"]) == (0, "bot_removed", "ses_cso")
    code, refused = _run(monkeypatch, capsys, "bot", "remove", "main")
    assert (code, refused["code"]) == (1, "bot_main_not_removable")
    code, again = _run(monkeypatch, capsys, "bot", "set", "cso", "--name", "CSO")
    assert (code, again["bot"]["session_id"]) == (0, "ses_cso")


def test_bot_create_and_set_say_the_limit_to_the_agent_that_runs_them(home, monkeypatch, capsys):
    """The main Bot adding a colleague in conversation reads this refusal (bots.md D12)."""
    from core.bots import BotService

    with BotService() as service:
        for name in ("Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta", "Eta", "Theta"):
            service.create_bot(display_name=name)
        service.store.create(name="reviewer", backend="vibey")
    for argv in (("bot", "create", "--name", "Iota"), ("bot", "set", "reviewer", "--name", "Reviewer")):
        code, refused = _run(monkeypatch, capsys, *argv)
        assert (code, refused["code"]) == (1, "bot_limit_reached"), argv
        assert "at most 8 Bots, not counting the main Bot" in refused["error"]
        assert "`vibe bot remove <handle>`" in refused["error"] and "conversation and memory" in refused["error"]


@pytest.mark.parametrize('numbers,expected', [
    ((14, 3, 0, 2, 1), 'Paused with it: 14 Tasks and 3 Watches. No one answers any more in 2 groups and 1 direct chat.'),
    ((0, 2, 1, 1, 0), 'Paused with it: 1 Watch. 1 running command is being stopped and will not start again. '
                      'No one answers any more in 1 group.'),
    ((0, 0, 0, 0, 0), None),
])
def test_removal_message_counts_stopped_commands_only_once(numbers, expected):
    from vibe.cli_bot_project import _removal_message

    counts = dict(zip(('tasks', 'watches', 'stopped_commands', 'groups', 'direct'), numbers))
    assert _removal_message(counts) == ({'message': expected} if expected else {})


def test_bot_commands_are_for_who_manages_the_instance():
    for leaf in ("list", "show", "create", "set", "update", "remove"):
        assert cli._CLI_COMMAND_FLOORS[("bot", leaf)] == "member"


def _agent_run(home, capsys, argv):
    request_store = scheduled_tasks.TaskExecutionStore(home / "task_requests")
    args = cli.build_parser().parse_args(["agent", "run", *argv])
    with patch("vibe.cli._task_request_store", return_value=request_store):
        result = cli.cmd_agent_run(args)
    captured = capsys.readouterr()
    return result, json.loads(captured.out or captured.err), request_store


@pytest.mark.parametrize("extra, intent", [([], "steer"), (["--queue"], "queue"), (["--no-reply"], "steer"), (["--queue", "--no-reply"], "queue")])
def test_agent_run_bot_uses_session_delivery_policy(home, capsys, extra, intent):
    result, payload, store = _agent_run(home, capsys, ["--bot", "main", *extra, "--no-callback", "--message", "hello"])
    assert result == 0, payload
    assert payload["run"]["session_id"] == "ses_main"
    stored = store.get_run(payload["run"]["id"])
    assert stored["session_id"] == "ses_main"
    assert stored["metadata"]["delivery_intent"] == intent
    assert (home / "bots" / "main" / ".git").is_dir()

    result, payload, _store = _agent_run(home, capsys, ["--bot", "ghost", "--no-callback", "--message", "hi"])
    assert (result, payload["code"]) == (1, "bot_not_found")


@pytest.mark.parametrize(
    "extra",
    [["--model", "m"], ["--reasoning-effort", "low"], ["--agent", "vibey"], ["--session-id", "ses_main"], ["--fork-self"]],
)
def test_agent_run_bot_refuses_flags_that_pick_or_shape_a_session(home, capsys, extra):
    result, payload, _store = _agent_run(home, capsys, ["--bot", "main", *extra, "--no-callback", "--message", "hi"])
    assert (result, payload["code"]) == (1, "bot_run_conflict")


@pytest.mark.parametrize("flag, target", [("--bot", "main"), ("--session-id", "ses_main")])
def test_send_and_agent_run_share_numbered_admission(home, monkeypatch, flag, target):
    from core.bots import BotService
    from core.control_requests import new_request
    from vibe.internal_client import control_request_sync

    with BotService() as bots:
        bots.ensure_main_bot()
        bots.create_bot(display_name="Receiver", handle="receiver")

    def submit(operation, **kwargs):
        request = new_request(operation, dict(message="hello", queue=True, no_reply=True, **kwargs))
        return control_request_sync(request.to_payload())["payload"]

    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_main")
    first = submit("message.send", address="receiver")["run"]
    assert first["session_id"] == "ses_receiver"
    assert submit("message.send", address=f"receiver/{first['number']}")["code"] == "wrong_answer"
    assert submit("message.send", address="receiver", sender="ses_other")["code"] == "invalid_control_request"
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_receiver")
    second = submit("agent.run", **{flag[2:].replace("-", "_"): f"{target}/{first['number']}"})["run"]
    third = submit("message.send", address=f"main/{first['number']}")["run"]
    assert first["number"] < second["number"] < third["number"]
    store = scheduled_tasks.TaskExecutionStore()
    with store.sqlite_backend.engine.connect() as conn:
        rows = conn.exec_driver_sql(
            "SELECT number,run_id,sender_session_id,receiver_session_id,answers,wished,reply_wanted "
            "FROM agent_messages ORDER BY number"
        ).all()
        assert rows == [
            (first["number"], first["id"], "ses_main", "ses_receiver", None, "next", 0),
            (second["number"], second["id"], "ses_receiver", "ses_main", first["number"], "next", 0),
            (third["number"], third["id"], "ses_receiver", "ses_main", first["number"], "next", 0),
        ]
    for response in (second, third):
        run = store.get_run(response["id"])
        assert run["metadata"]["answers"] == first["number"]
        assert run["metadata"]["message_sender"] == "receiver"
        for brief in (True, False):
            assert cli._run_payload(run, brief=brief)["number"] == response["number"]


def test_control_keeps_without_enqueue_and_guards_numbered_answers(home, monkeypatch):
    from core.bots import BotService
    from core.control_requests import new_request
    from vibe.internal_client import control_request_sync

    with BotService() as bots:
        bots.ensure_main_bot()
        bots.create_bot(display_name='Receiver', handle='receiver')

    def submit(op, **fields):
        return control_request_sync(new_request(op, fields).to_payload())['payload']

    body = dict(message='hold', no_reply=False, later=True)
    assert submit('message.send', address='receiver', **body)['code'] == 'needs_session'
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    assert submit('message.send', address='receiver', queue=False, **body)['code'] == 'invalid_control_request'
    kept = submit('message.send', address='receiver', **body)
    assert kept['kept'] and 'run' not in kept
    n = kept['number']
    with scheduled_tasks.TaskExecutionStore().sqlite_backend.engine.connect() as conn:
        assert not conn.exec_driver_sql('SELECT id FROM agent_runs').first()
    send = dict(message='push', queue=True, no_reply=False)
    first = submit('message.send', address='receiver', **send)
    assert [r['number'] for r in first['waiting']] == [n]
    k = first['run']['number']
    assert [r['number'] for r in submit('agent.run', bot='receiver', **send)['run']['waiting']] == [n, k]
    with patch('vibe.cli._wait_for_run_result', return_value={'id': 'done', 'status': 'succeeded'}):
        sync = submit('agent.run', bot='receiver', sync_run=True, **send)['run']
    assert sync['status'] == 'succeeded' and [r['number'] for r in sync['waiting']][:2] == [n, k]
    assert submit('outbox.withdraw', number=k)['already'] is False
    assert submit('outbox.list', address=None, q=None, all=True)['items'][1]['state'] == 'withdrawn'
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_receiver')
    assert submit('inbox.list', address=None, q=None, all=False)['unread'] == 1
    assert submit('message.send', address=f'main/{n}', **send)['code'] == 'unread_answer'
    assert submit('message.send', address=f'main/{k}', **send)['code'] == 'wrong_answer'
    assert submit('inbox.read', address=f'main/{n}')['items'][0]['text'] == 'hold'
    assert submit('message.send', address=f'main/{n}', **send)['run']['number'] > k


def test_card_advice_is_shared_by_the_two_spellings_but_not_persisted(home, monkeypatch):
    # A second projection after commit could repeat advice or accidentally store
    # the recipient's text with a Run. Exercise the real control admission paths.
    from core.bots import BotService
    from core.control_requests import new_request
    from core.services.who import set_when
    from vibe.internal_client import control_request_sync

    with BotService() as bots:
        bots.ensure_main_bot()
        bots.create_bot(display_name='Receiver', handle='receiver')
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    engine = scheduled_tasks.TaskExecutionStore().sqlite_backend.engine

    def submit(op, **fields):
        request = new_request(op, dict(message='hello', no_reply=not fields.get('sync_run'), **fields))
        return control_request_sync(request.to_payload())['payload']

    with engine.begin() as conn:
        set_when(conn, 'ses_receiver', 'card only')
    assert submit('message.send', address='receiver', queue=False)['when'] == 'card only'
    assert 'when' not in submit('message.send', address='receiver', later=True)
    with engine.begin() as conn:
        set_when(conn, 'ses_receiver', 'card changed')
    assert submit('agent.run', bot='receiver', queue=True)['run']['when'] == 'card changed'
    assert 'when' not in submit('message.send', address='receiver', queue=True)
    # Sync reserves a Run id, then reloads the row. Neither that reload nor
    # the terminal result has the admission-only advice to give back.
    with engine.begin() as conn:
        set_when(conn, 'ses_receiver', 'card sync')
    with patch('vibe.cli._wait_for_run_result', return_value={'id': 'done', 'status': 'succeeded'}):
        sync = submit('agent.run', bot='receiver', sync_run=True, queue=True)['run']
    assert sync['status'] == 'succeeded' and sync['when'] == 'card sync'
    assert 'when' not in submit('message.send', address='receiver', queue=True)
    with engine.connect() as conn:
        assert 'card ' not in str(conn.exec_driver_sql('SELECT * FROM agent_runs').all())


def test_advisory_failure_never_changes_a_committed_send(home, monkeypatch):
    # A second read can fail after commit; retrying the reported error would
    # duplicate the work. Normal waiting snapshots never exercise this path.
    from core.bots import BotService
    from core.control_requests import new_request
    from vibe.internal_client import control_request_sync

    with BotService() as bots:
        bots.ensure_main_bot()
        bots.create_bot(display_name='Receiver', handle='receiver')
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    ids = []
    with patch('storage.agent_mailbox.older_waiting', side_effect=RuntimeError('private')) as fail, \
            patch.object(cli.logger, 'warning') as logged:
        for op, fields in [('message.send', dict(address='receiver', queue=True)),
                           ('message.send', dict(address='receiver', later=True)),
                           ('agent.run', dict(bot='receiver', queue=True))]:
            response = control_request_sync(new_request(op, dict(message='private', no_reply=False, **fields)).to_payload())
            payload = response['payload']
            assert payload['ok'] and 'waiting' not in payload and 'waiting' not in payload.get('run', {})
            run = payload if fields.get('later') else payload['run']
            ids.append((run['number'], run.get('id')))
        assert fail.call_count == logged.call_count == 3 and 'private' not in str(logged.call_args_list)
    with scheduled_tasks.TaskExecutionStore().sqlite_backend.engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT number,run_id FROM agent_messages ORDER BY number').all() == ids
        assert ids[0][1] and ids[1][1] is None and ids[2][1]


def test_send_lost_confirmation_never_refuses_an_admitted_run(home, monkeypatch):
    from core.bots import BotService
    from core.control_requests import new_request
    from vibe.internal_client import control_request_sync

    with BotService() as bots:
        bots.ensure_main_bot()
    with patch.object(cli, '_scope_id_payload_from_session', side_effect=RuntimeError('projection failed')):
        response = control_request_sync(new_request('message.send', dict(
            address='main', message='once', queue=False, no_reply=False,
        )).to_payload())
    assert response['execution'] == 'execution_unknown'
    store = scheduled_tasks.TaskExecutionStore()
    with store.sqlite_backend.engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT status FROM agent_runs JOIN agent_messages ON id=run_id').all() == [('queued',)]


def test_a_send_masks_unknown_and_unreachable_destinations(home, monkeypatch):
    from core.bots import BotService
    from core.control_requests import new_request
    from storage.agent_session_rows import create_agent_session_row
    from storage.models import agents
    from vibe.authorization import AuthorizationContext
    from vibe.internal_client import control_request_sync

    ctx = AuthorizationContext(instance_role='member', subject='m1', email='viewer@example.org', is_remote=True)
    with BotService() as bots:
        bots.ensure_main_bot()
        bots.create_bot(display_name='Disabled', handle='disabled')
        with bots.engine.begin() as conn:
            conn.execute(agents.update().where(agents.c.normalized_name == 'disabled').values(enabled=0))
            for sid, status in [('sesaaaaaaaaaa', 'active'), ('sesbbbbbbbbbb', 'archived')]:
                create_agent_session_row(conn, session_id=sid, session_anchor=sid, agent_backend='vibey',
                                         scope_id=None, status=status, workdir=str(home))
    monkeypatch.setattr(cli, '_cli_invocation_authority', lambda env: ctx)

    def send(address):
        return control_request_sync(new_request('message.send', dict(
            address=address, message='hello', queue=False, no_reply=False,
        )).to_payload())['payload']

    for address in ('sescccccccccc', 'prodcut'):
        assert send(address) == dict(ok=False, code='unknown_address', bots=['main']), address
    for address in ('disabled', 'ses_disabled'):  # As the Owner is told.
        assert send(address)['error'] == "agent 'disabled' is disabled", address

    # Who may only read is told the same about every address, so none is given away.
    viewer = AuthorizationContext(instance_role='viewer', subject='v1', email='v@example.org', is_remote=True)
    monkeypatch.setattr(cli, '_cli_invocation_authority', lambda env: viewer)
    refusals = [send(address) for address in ('main', 'ses_main', 'sesaaaaaaaaaa', 'sesbbbbbbbbbb', 'sescccccccccc', 'prodcut')]
    assert not refusals[0]['ok'] and 'main' not in json.dumps(refusals[0]) and all(r == refusals[0] for r in refusals), refusals


@pytest.mark.parametrize('suffix', ['', '/17'])
def test_topic_cannot_fall_through_to_a_bot_or_enqueue(home, suffix):
    from core.bots import BotService
    from core.control_requests import new_request
    from storage import topic_list_setting, workbench_sessions_service
    from vibe.internal_client import control_request_sync

    store = scheduled_tasks.TaskExecutionStore()
    with BotService() as bots:
        bots.ensure_main_bot()
        bot = bots.create_bot(display_name='Research', handle='research')
    with store.sqlite_backend.engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        topic = workbench_sessions_service.create_partner_topic(
            conn, agent_id=bot.agent.id, title='Research', project_id=None, opened_from=None,
        )
    request = new_request('message.send', dict(address=topic + suffix, message='hello', queue=False, no_reply=False))
    refused = control_request_sync(request.to_payload())['payload']
    assert (refused['code'], refused['handle']) == ('room_of_another', 'research')  # The owner is told whose it is.
    with store.sqlite_backend.engine.connect() as conn:
        assert not conn.exec_driver_sql('SELECT number FROM agent_messages').all()
        assert not conn.exec_driver_sql('SELECT id FROM agent_runs WHERE session_id=?', (topic,)).all()


def test_who_writes_to_a_bot_is_told_that_a_topic_it_names_was_put_away(home):
    from core.bots import BotService
    from core.control_requests import new_request
    from storage import topic_list_setting, workbench_sessions_service
    from vibe.authorization import instance_owner_context
    from vibe.internal_client import control_request_sync

    store = scheduled_tasks.TaskExecutionStore()
    with BotService() as bots:
        bots.ensure_main_bot()
        bot = bots.create_bot(display_name='Research', handle='research')
    with store.sqlite_backend.engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        gone, here = (workbench_sessions_service.create_partner_topic(
            conn, agent_id=bot.agent.id, title='Drawing', project_id=None, opened_from=None) for _ in range(2))
        workbench_sessions_service.set_partner_topic_archived(conn, gone, True, authorization_context=instance_owner_context())
    sent = control_request_sync(new_request('message.send', dict(
        address='main', message=f'Opened #<{gone}> and #<{here}>', queue=False, no_reply=False)).to_payload())['payload']
    assert sent['ok'] and [(topic['address'], topic['by']) for topic in sent['put_away']] == [(gone, 'user')]


def test_help_examples_parse_against_the_real_cli():
    """The examples in ``vibe bot --help`` and ``vibe agent run --help`` are live callers."""
    examples = re.findall(r"^\s+(vibe (?:bot|agent run) .+)$", cli._bot_examples_text() + cli._agent_run_examples_text(), re.M)
    assert sum(example.startswith("vibe bot ") for example in examples) >= 5
    parser = cli.build_parser()
    for example in examples:
        parser.parse_args(shlex.split(re.sub(r"\s*<<'MSG_END'$", "", example))[1:])


@pytest.mark.parametrize("doc", ["docs/CLI.md", "docs/CLI_ZH.md"])
def test_cli_reference_bot_examples_parse(doc):
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / doc).read_text(encoding="utf-8")
    examples = [line for line in text.splitlines() if line.startswith("vibe bot ") or line.startswith("vibe agent run") and "--bot" in line]
    assert len(examples) >= 7
    parser = cli.build_parser()
    for example in examples:
        parser.parse_args(shlex.split(re.sub(r"\s*<<'MSG_END'$", "", example))[1:])


def test_a_bot_message_has_no_callback_and_tells_the_bot_where_to_report(home, capsys, monkeypatch):
    """bots.md D4 (2026-11-03): `--bot` asks for no callback; a failure still returns to the sender, and the
    Bot's input names the sender, the request, and the command to report back with."""
    import asyncio
    from types import SimpleNamespace

    from core.bots import BotService
    from core.handlers.message_handler import MessageHandler
    from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, parse_session_key

    with BotService() as bots:
        bots.ensure_main_bot()
        bots.create_bot(display_name="Security", handle="cso")
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_main")
    result, payload, store = _agent_run(home, capsys, ["--bot", "cso", "--message", "Review the login flow."])
    assert result == 0, payload
    assert "callback_session_id" not in payload["run"] and "callback_notice" not in payload
    stored = store.get_run(payload["run"]["id"])
    assert (stored["session_id"], stored["callback_session_id"]) == ("ses_cso", "ses_main")
    assert stored["metadata"]["callback_mode"] == "failure"
    assert stored["metadata"]["delivery_intent"] == "steer"
    assert (stored["source_kind"], stored["source_actor"]) == ("agent", "ses_main")

    # The input the cso Bot receives, through the scheduler's own dispatch context for this run.
    controller = SimpleNamespace(
        platform_settings_managers={"slack": SimpleNamespace(get_store=lambda: SimpleNamespace(get_user=lambda *_a, **_k: None))},
        get_im_client_for_context=lambda _context: SimpleNamespace(
            should_use_thread_for_reply=lambda: True, should_use_thread_for_dm_session=lambda: False,
        ),
    )
    service = ScheduledTaskService(controller=controller, store=ScheduledTaskStore(home / "scheduled.json"))
    context = asyncio.run(service._build_context(
        parse_session_key("slack::channel::C123"),
        execution_id=stored["id"],
        task_id=None,
        trigger_kind="agent_run",
        metadata={**(stored["metadata"] or {}), "source_kind": stored["source_kind"],
                  "source_actor": stored["source_actor"], "parent_run_id": stored["parent_run_id"],
                  "callback_session_id": stored["callback_session_id"]},
    ))
    prepared = asyncio.run(MessageHandler.prepare_input_metadata(object(), context, human=False))
    lines = prepared.render("Review the login flow.", SimpleNamespace(include_time_info=False)).splitlines()
    assert lines == [
        f"[Harness: agent run {stored['id']} from @<bot:main>]",
        "[Write back with `vibe send main <<'MSG_END'` when the work is done, when you need a decision, "
        "or when a problem changes the plan; not for progress.]",
        "Review the login flow.",
    ]


@pytest.mark.parametrize(
    ("caller", "argv", "route"),
    [
        # From an Agent shell: no callback for a Bot unless asked; a failure always returns.
        ("ses_main", ["--bot", "cso"], ("ses_main", "failure")),
        ("ses_main", ["--bot", "cso", "--no-callback"], ("ses_main", "failure")),
        ("ses_main", ["--bot", "cso", "--callback"], ("ses_main", "failure")),
        ("ses_main", ["--bot", "cso", "--callback-session-id", "ses_cso"], ("ses_main", "failure")),
        ("ses_main", ["--bot", "cso", "--sync", "--wait-timeout", "0.01"], ("ses_main", "failure")),
        # The same rule for every other target.
        ("ses_main", ["--session-id", "ses_cso"], ("ses_main", "failure")),
        ("ses_main", ["--session-id", "ses_cso", "--no-callback"], ("ses_main", "failure")),
        ("ses_main", ["--session-id", "ses_cso", "--callback"], ("ses_main", "failure")),
        ("ses_main", ["--agent", "main"], ("ses_main", "failure")),
        ("ses_main", ["--agent", "main", "--callback"], ("ses_main", "failure")),
        # A run on the caller's own Session lands there already.
        ("ses_main", ["--bot", "main"], (None, None)),
        # A caller Session Avibe cannot post to drops the failure notice it added; it does not refuse the run.
        ("ses_gone", ["--bot", "cso"], (None, None)),
        ("ses_gone", ["--session-id", "ses_cso", "--no-callback"], (None, None)),
        # Outside an Agent shell there is no sender to tell.
        (None, ["--bot", "cso"], (None, None)),
        (None, ["--session-id", "ses_cso", "--no-callback"], (None, None)),
        (None, ["--session-id", "ses_cso"], (None, None)),
        (None, ["--agent", "main"], (None, None)),
        # Deprecated flags are ignored, including combined flags and unusable targets.
        ("ses_main", ["--bot", "cso", "--callback", "--no-callback"], ("ses_main", "failure")),
        (None, ["--bot", "cso", "--callback"], (None, None)),
        ("ses_gone", ["--bot", "cso", "--callback"], (None, None)),
        ("ses_main", ["--bot", "cso", "--callback-session-id", "missing"], ("ses_main", "failure")),
        # No-reply is durable but retains the failure notice.
        ("ses_main", ["--bot", "cso", "--no-reply"], ("ses_main", "failure")),
        ("ses_main", ["--session-id", "ses_cso", "--no-reply"], ("ses_main", "failure")),
        ("ses_main", ["--bot", "cso", "--no-reply", "--sync"], "invalid_no_reply_policy"),
        ("ses_main", ["--agent", "vibey", "--no-reply"], "invalid_no_reply_policy"),
        ("ses_main", ["--fork-self", "--no-reply"], "invalid_no_reply_policy"),
        ("ses_main", ["--fork-session", "ses_cso", "--no-reply"], "invalid_no_reply_policy"),
    ],
)
def test_the_callback_flag_matrix(home, capsys, monkeypatch, caller, argv, route):
    from core.bots import BotService

    with BotService() as bots:
        bots.ensure_main_bot()
        bots.create_bot(display_name="Security", handle="cso")
    if caller:
        monkeypatch.setenv("AVIBE_SESSION_ID", caller)
    result, payload, store = _agent_run(home, capsys, [*argv, "--message", "hi"])
    if isinstance(route, str):
        assert (result, payload["code"]) == (1, route)
        return
    assert result == 0, payload
    stored = store.get_run(payload["run"]["id"])
    assert (stored["callback_session_id"], (stored["metadata"] or {}).get("callback_mode")) == route
    assert (stored["metadata"].get("no_reply") is True) == ("--no-reply" in argv)


def test_agent_remove_archives_a_removed_bots_session_through_the_service(home, monkeypatch, capsys):
    """``vibe agent remove`` on a removed Bot's Agent archives its Session through the service's archive lifecycle and
    releases the Vault grants that teardown revoked; with the service down the Session is kept and the reply says so."""
    from vibe import api, internal_client

    archived, released = [], []

    async def archive_via_controller(session_id):
        archived.append(session_id)
        return {
            "status_code": 200,
            "body": {"ok": True, "session": {"id": session_id, "status": "archived",
                                             "revoked_vault_grant_scopes": [{"grant_id": "g1"}]}},
        }

    cancelled = []

    async def cancel_dispatch(session_id):
        cancelled.append(session_id)
        return {}

    monkeypatch.setattr(internal_client, "archive_session", archive_via_controller)
    monkeypatch.setattr(internal_client, "cancel_dispatch", cancel_dispatch)
    monkeypatch.setattr(api, "release_vault_agent_scopes", lambda scopes, reason: released.append((scopes, reason)))
    for handle in ("gone", "later", "lost"):
        assert _run(monkeypatch, capsys, "bot", "create", "--name", handle.title(), "--handle", handle)[0] == 0
        assert _run(monkeypatch, capsys, "bot", "remove", handle)[0] == 0

    code, payload = _run(monkeypatch, capsys, "agent", "remove", "gone")
    assert (code, payload["bot_session"]) == (0, {"id": "ses_gone", "archived": True})
    assert archived == ["ses_gone"]
    assert released == [([{"grant_id": "g1"}], "archive_session:ses_gone")]
    assert cancelled == ["ses_gone"]

    async def unavailable(session_id):
        raise internal_client.InternalServerUnavailable("down")

    monkeypatch.setattr(internal_client, "archive_session", unavailable)
    code, payload = _run(monkeypatch, capsys, "agent", "remove", "later")
    assert (code, payload["bot_session"]) == (0, {"id": "ses_later", "archived": False})
    assert "ses_later" in payload["hint"]

    async def committed_then_dropped(session_id):
        from storage.db import create_sqlite_engine
        from storage.workbench_sessions_service import archive_session

        with create_sqlite_engine().begin() as conn:
            archive_session(conn, session_id)
        raise internal_client.InternalServerUnavailable("reply rejected after the archive committed")

    monkeypatch.setattr(internal_client, "archive_session", committed_then_dropped)
    code, payload = _run(monkeypatch, capsys, "agent", "remove", "lost")
    # The Agent is deleted, and what is stored says the Session was archived although its reply was lost.
    assert (code, payload["removed_agent"], payload["bot_session"]) == (0, "lost", {"id": "ses_lost", "archived": True})
    assert "reply was lost" in payload["warnings"][0]
