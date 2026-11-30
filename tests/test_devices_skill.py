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
        assert "use-system-schedule" not in prompt and "use-mobile-health" not in prompt, backend

    loaded = load_skill("use-devices", project)
    assert loaded is not None and loaded.directory == catalog / "use-devices"
    assert load_skill("use-system-schedule", project) is None
    assert load_skill("use-mobile-health", project) is None


def test_devices_skill_commands_parse_and_stay_thin():
    """Every command the Skill shows parses; what one capability needs lives in its --help."""

    text = SKILL.read_text()
    assert len(text.encode()) < 2048
    commands = re.findall(r"^vibe device .+$", text, re.MULTILINE)
    commands += [item for item in re.findall(r"`(vibe device [^`]+)`", text) if "--help" not in item]
    assert commands
    parser = cli.build_parser()
    for command in commands:
        assert parser.parse_args(shlex.split(command)[1:]).command == "device"
    for capability in re.findall(r"`vibe device (\w+) --help`", text):
        assert capability in {"alarm", "reminder", "health"}
    # The rules only the Skill carries: a later trim must not drop them.
    for rule in ("`device_required`", "Harness Task", "Read only what the", "`use-avibe-harness`", "computer-use"):
        assert rule in text, rule


def test_device_commands_keep_the_floors_of_the_commands_they_replace():
    """Editor as `vibe schedule` had, none for Health and requests as `vibe mobile` had: no stricter floor.

    A leaf missing from the floor table is admitted as Owner only, which would
    turn away the Editor Sessions that could use `vibe schedule`.
    """
    paths = [path for path, _parser in _leaves(cli.build_parser()) if path[:1] == ("device",)]
    assert ("device", "list") in paths and ("device", "health", "read") in paths
    floors = {path: cli._CLI_COMMAND_FLOORS.get(path, "missing") for path in paths}
    # `request` follows either kind; the service admits it by the request's own kind.
    assert floors == {path: None if path[1] in ("health", "request") else "editor" for path in paths}


def _leaves(parser, path=()):
    import argparse

    children = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
    if not children:
        yield path, parser
    for action in children:
        for name, child in action.choices.items():
            yield from _leaves(child, (*path, name))
