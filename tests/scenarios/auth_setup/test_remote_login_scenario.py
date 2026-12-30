"""AUTH-SETUP-963 in a file of its own: its subject is a process that outlives the command that started it,
and ``test_auth_setup_scenarios.py`` forbids every real process. Nothing here reaches a network, a native
credential store or a service: see ``tests/helpers/remote_login_child.py``."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from sqlalchemy import select

from config import paths
from config.v2_config import V2Config
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import messages
from tests.test_pairing_recovery import pairing_host as pairing_host
from vibe.launcher_path import CURRENT_VIBE_EXECUTABLE_ENV
from vibe.ui_server import app


@pytest.mark.skipif(os.name == "nt", reason="the stand-in launcher is a POSIX script; the command is covered in test_remote_login_agent")
def test_an_agent_outside_avibe_binds_a_server_for_the_account_it_named(pairing_host, tmp_path_factory):
    """AUTH-SETUP-963: an Agent in a server's shell -> a link at once -> the waiting process -> a stranger's sign-in
    declined -> the named account bound -> the owner told of it when he first opens his main chat. Commands and the
    waiting half are processes of their own, and nothing but files and exit codes passes between them."""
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
