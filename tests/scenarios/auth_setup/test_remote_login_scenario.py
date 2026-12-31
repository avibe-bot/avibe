"""AUTH-SETUP-963 to 965 in a file of their own: their subject is a process that outlives the command that started it,
and ``test_auth_setup_scenarios.py`` forbids every real process. Nothing here reaches a network, a native
credential store or a service: see ``tests/helpers/remote_login_child.py``."""
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from config import paths
from config.v2_config import V2Config
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import messages
from tests.test_pairing_recovery import pairing_host as pairing_host
from vibe import binding_health, desktop_local_instance as local, remote_access, remote_login
from vibe.launcher_path import CURRENT_VIBE_EXECUTABLE_ENV
from vibe.ui_server import app


pytestmark = pytest.mark.skipif(os.name == "nt", reason="the stand-in launcher is a POSIX script; the command is covered in test_remote_login_agent")


@pytest.fixture
def server(pairing_host, tmp_path_factory):
    """A computer whose ``vibe`` runs as processes of its own, and what somebody at avibe.bot does meanwhile."""
    stage, repo = tmp_path_factory.mktemp("server"), Path(__file__).resolve().parents[3]
    launcher = stage / "vibe"
    launcher.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(repo)!r})\n"
                        f"from tests.helpers.remote_login_child import main\nmain({str(launcher)!r})\n")
    launcher.chmod(0o755)
    ensure_sqlite_state()
    env = {**os.environ, CURRENT_VIBE_EXECUTABLE_ENV: str(launcher)}

    def vibe(*argv, **extra):
        done = subprocess.run([str(launcher), "remote", *argv], env={**env, **extra}, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout, done.stderr

    def confirm(subject, email):
        (stage / "confirmed.json").write_text(json.dumps({"subject": subject, "email": email}))

    def bound():
        return V2Config.load().remote_access.vibe_cloud.instance_id

    return SimpleNamespace(stage=stage, env=env, vibe=vibe, confirm=confirm, bound=bound)


def test_an_agent_outside_avibe_binds_a_server_for_the_account_it_named(server):
    """AUTH-SETUP-963: an Agent in a server's shell -> a link at once -> the waiting process -> a stranger's sign-in
    declined -> the named account bound -> the owner told of it when he first opens his main chat. Commands and the
    waiting half are processes of their own, and nothing but files and exit codes passes between them."""
    stage, vibe, confirm, bound = server.stage, server.vibe, server.confirm, server.bound
    named = ("login", "--account", "Actual@fixture.test")

    # Inside Avibe there is no such road, and avibe.bot hears nothing of it.
    code, _, said = vibe(*named, AVIBE_CALLER_SOURCE="task")
    assert code == 1 and "Devices" in said and not (stage / "asked.jsonl").exists()

    code, link, _ = vibe(*named)
    assert code == 0 and "https://avibe.bot/connect/ABCD234567" in link and not bound()
    confirm("stranger", "stranger@fixture.test")
    code, _, said = vibe("login", "--wait")
    assert code == 1 and "not the one you named" in said and "stranger" not in said and not bound()

    (stage / "confirmed.json").unlink()
    assert vibe(*named)[0] == 0
    confirm("owner-id", "actual@fixture.test")
    code, said, _ = vibe("login", "--wait")
    assert code == 0 and "open https://fixture.avibe.bot" in said and bound() == "inst_A" and (stage / "started").exists()
    asked = [json.loads(line) for line in (stage / "asked.jsonl").read_text().splitlines()]
    assert [step["accepted"] for step in asked if step["accepted"]] == ["owner-id"] and sum(step["decline"] for step in asked) == 1

    # No main chat existed when it was bound. He opens it, and reads to whom his computer belongs; once.
    client = app.test_client()
    assert [client.get("/api/sessions/main").status_code for _ in range(2)] == [200, 200]
    with get_cached_sqlite_engine().connect() as conn:
        told = [text for text, number in conn.execute(select(messages.c.content_text, messages.c.native_message_id))
                if (number or "").startswith("binding:")]
    assert len(told) == 1 and "actual@fixture.test" in told[0] and "https://fixture.avibe.bot" in told[0]
    assert "stranger" not in "".join(path.read_text() for path in paths.get_state_dir().glob("*.json"))


def test_a_server_goes_into_an_organisation_although_the_first_answer_is_lost(server):
    """AUTH-SETUP-964: he chooses his organisation at avibe.bot -> the ordinary key is redeemed and its answer lost ->
    the Agent is told to have him confirm once more -> a new link takes the place of the record -> bound, and the
    result says where it belongs."""
    stage, vibe = server.stage, server.vibe
    named = ("login", "--account", "owner@fixture.test")
    (stage / "organization").write_text("Example Studio")
    (stage / "lose-answer").touch()

    assert vibe(*named)[0] == 0
    server.confirm("owner-id", "owner@fixture.test")
    code, _, said = vibe("login", "--wait")
    assert code == 1 and "confirm once more" in said and not server.bound() and not (stage / "started").exists()
    # A state in which nobody but a new link or key helps, told apart from an attempt that can be continued.
    assert remote_login.state() == "unanswered"

    assert vibe(*named)[0] == 0
    code, said, _ = vibe("login", "--wait")
    assert code == 0 and "belongs to the organization Example Studio" in said and "open https://fixture.avibe.bot" in said
    assert server.bound() == "inst_A" and remote_login.state() == "bound" and not remote_access.pending_pairing_record_exists()
    # Two keys, each sent once, as one from the Console would be: without a request id.
    sent = [json.loads(line) for line in (stage / "paired.jsonl").read_text().splitlines()]
    assert len(sent) == 2 and not any("redeem_request_id" in fields for fields in sent)


def test_an_avibe_that_was_moved_away_comes_back_with_the_same_command(server):
    """AUTH-SETUP-965: a computer bound by a key -> its Avibe is moved to another one and avibe.bot refuses the binding
    here -> `vibe remote login` at its terminal says what clearing costs -> a typed yes -> a link -> the question names
    the computer it leaves -> bound again, as a computer that avibe.bot has not seen before."""
    import pty

    assert remote_access.pair("vrp_before", "https://avibe.bot")["ok"]
    first = local.ensure_installation_id()
    binding_health._set(V2Config.load(), rejected=True)
    (server.stage / "replaces").write_text("ubuntu-server")
    server.confirm("owner-id", "owner@fixture.test")

    # An Agent cannot do it, and nothing is asked of avibe.bot.
    assert server.vibe("login", "--account", "owner@fixture.test")[0] == 1 and not (server.stage / "asked.jsonl").exists()

    ours, theirs = pty.openpty()
    command = subprocess.Popen([str(server.stage / "vibe"), "remote", "login"], env=server.env, stdin=theirs, stdout=theirs, stderr=theirs, close_fds=True)
    os.close(theirs)
    said, answers = b"", [(b"get a link", b"yes\n"), (b"[y/N]", b"y\n")]
    try:
        while True:
            try:
                part = os.read(ours, 4096)
            except OSError:  # Linux says so when the other end is closed.
                break
            if not part:
                break
            said += part
            if answers and answers[0][0] in said:
                os.write(ours, answers.pop(0)[1])
    finally:
        os.close(ours)
    assert command.wait(60) == 0 and not answers
    shown = said.decode().replace("\r\n", "\n")
    assert shown.index("refuses this computer's binding") < shown.index("https://avibe.bot/connect/") < shown.index("opens ubuntu-server now")
    assert server.bound() == "inst_A" and remote_login.state() == "bound" and local._installation_id() != first
    asked = [json.loads(line) for line in (server.stage / "asked.jsonl").read_text().splitlines()]
    assert asked[0]["installation"] == local._installation_id()
