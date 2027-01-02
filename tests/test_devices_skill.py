"""The use-devices Skill: listed for every backend, and its commands are real callers."""

from pathlib import Path
import re
import shlex

from core.managed_skills import (
    BUILTIN_SKILLS_ROOT_ENV,
    load_skill,
    publish_builtin_skills,
)
from core.system_prompt_injection import build_system_prompt_injection
from modules.agents.catalog import AGENT_BACKENDS
from modules.im import MessageContext
from vibe import cli


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills/use-devices/SKILL.md"


def test_devices_skill_is_listed_for_every_backend_and_routes_later_work_to_harness(tmp_path, monkeypatch):
    """The catalog line is the only place that tells alarms from Tasks (#4510).

    Generic resolver coverage uses synthetic skills and misses omitting this
    built-in from publication, or a catalog line that no longer names Harness.
    """
    catalog = publish_builtin_skills(source_root=ROOT / "skills", destination_root=tmp_path / "builtin-skills")
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(catalog))
    project = tmp_path / "project"
    project.mkdir()
    context = MessageContext(
        user_id="fixture-user",
        channel_id="fixture-channel",
        platform="avibe",
        platform_specific={"agent_session_id": "fixture-session"},
    )

    for backend in AGENT_BACKENDS:
        prompt = build_system_prompt_injection(backend=backend, context=context, skills_cwd=project)
        line = next(row for row in prompt.splitlines() if row.startswith("- use-devices: "))
        assert "alarms, reminders, health data" in line and "use-avibe-harness" in line, backend
        assert "a tab open in the user's own Chrome" in line, "nothing else tells an Agent that it can ask for one"
        assert "use-system-schedule" not in prompt and "use-mobile-health" not in prompt, backend

    loaded = load_skill("use-devices", project)
    assert loaded is not None and loaded.directory == catalog / "use-devices"
    assert load_skill("use-system-schedule", project) is None
    assert load_skill("use-mobile-health", project) is None


def test_devices_skill_commands_parse_and_stay_thin():
    """Every command the Skill shows parses; what one capability needs lives in its --help."""

    text = SKILL.read_text()
    assert len(text.encode()) < 4096
    commands = re.findall(r"^vibe device .+$", text, re.MULTILINE)
    commands += [item for item in re.findall(r"`(vibe device [^`]+)`", text) if "--help" not in item]
    assert commands
    parser = cli.build_parser()
    for command in commands:
        if command == "vibe device voicebox":  # named only to say it is not for phones; it is not parsed here
            continue
        assert parser.parse_args(shlex.split(command)[1:]).command == "device"
    for capability in re.findall(r"`vibe device (\w+) --help`", text):
        assert capability in {"alarm", "reminder", "health", "tab"}
    # The rules only the Skill carries: a later trim must not drop them.
    for rule in ("`device_required`", "Harness Task", "Read only what the", "`use-avibe-harness`", "computer-use"):
        assert rule in text, rule


def test_devices_skill_carries_the_literal_sentences_the_prompt_check_asked_for():
    """Each is a literal example, so a model copies the wording instead of inventing it (#4510 prompt check)."""

    text = " ".join(SKILL.read_text().split())
    for line in (
        # No iPhone linked: how to link one, with the MacBook as the alternative.
        "open the Avibe App on your iPhone, sign in and open this instance, then tell me; or I can set it on this "
        "MacBook instead",
        # Erasing Health data: the command, what it erases, one confirming question.
        "`vibe device health disconnect --erase`",
        "deletes their days stored on this Avibe; the iPhone's own Health records stay",
        "Ask the user ONE question first",
        "Delete your Health data stored on this Avibe? Your iPhone's own Health records stay.",
        # Everybody's own, and how to read somebody else's.
        "Everyone here has their own Health; without `--person` a command is about the user you are talking with. "
        "`vibe device health people` says who has connected; `--person` reads one of them",
        "run it only on a yes",
        # Only five words are the phone family; `voice` is a separate optional hardware entry.
        "For phones use only `list`, `alarm`, `reminder`, `health` and `request`",
        "`vibe device voicebox` is a separate, optional hardware entry, not for phones",
        # An alarm that `list` does not show.
        "`vibe device alarm list` (or `vibe device reminder list`) does not show, it may have been set outside Avibe: "
        "tell them to delete it in Clock or Reminders. If it is listed, cancel it with `vibe device alarm cancel ID` "
        "(or `reminder cancel ID`)",
        # A phone linked on an older version.
        "open the Avibe App on the iPhone and connect Health again; the days stored earlier are kept. If a "
        "command's `next` says instead that reconnecting deletes the stored data, follow that `next`: ask the user "
        "first",
        # The Mac is offered only where the instance runs on one.
        "Offer the Mac only if this instance runs on one",
        # A home that must be restarted once: give only that, ask the user to do it, never run it.
        "If `next` says to restart Avibe, give only that, in the user's language, and ask the user to do it "
        "(a restart stops every running Agent; do not run it yourself unless they ask); then run `vibe device list` "
        "again and, if it still shows no iPhone, give the steps above",
        # The status diagnostic.
        "`health_approved_waiting_for_phone`",
        "open the Avibe App on the iPhone once; do not retry in a loop",
    ):
        assert line in text, line


def test_no_packaged_skill_directs_an_agent_to_a_removed_command():
    """After the switch `vibe mobile` and `vibe schedule` are unknown: no Skill, reference or script names them."""

    hits = [
        str(path.relative_to(ROOT))
        for path in sorted((ROOT / "skills").rglob("*"))
        if path.is_file() and path.suffix in {".md", ".py", ".mjs", ".json", ".yaml", ".yml"}
        and re.search(r"vibe (mobile|schedule)\b", path.read_text(errors="ignore"))
    ]
    assert hits == []


def test_device_commands_keep_the_floors_of_the_commands_they_replace():
    """Member for schedule/device commands, none for Health and requests: no stricter floor.

    A leaf missing from the floor table is admitted as Owner only, which would
    turn away Member Sessions that use `vibe device`.
    """
    paths = [path for path, _parser in _leaves(cli.build_parser()) if path[:1] == ("device",)]
    assert ("device", "list") in paths and ("device", "health", "read") in paths
    floors = {path: cli._CLI_COMMAND_FLOORS.get(path, "missing") for path in paths}
    # `request` follows either kind; the service admits it by the request's own kind.
    assert floors == {path: None if path[1] in ("health", "request") else "member" for path in paths}


def _leaves(parser, path=()):
    import argparse

    children = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
    if not children:
        yield path, parser
    for action in children:
        for name, child in action.choices.items():
            yield from _leaves(child, (*path, name))
