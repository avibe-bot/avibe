"""The Bot prompt sections and the Bots and Agents roster (``docs/plans/bots.md`` "Prompt drafts")."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

from core.system_prompt_injection import BotPromptInfo, bot_for_turn, build_system_prompt_blocks
from modules.im.base import MessageContext
from storage.importer import ensure_sqlite_state
from vibe import cli


def _context(session_id: str = "sesabc1234567", *, fork_of: str | None = None) -> MessageContext:
    target = {"metadata": {"fork_source_session_id": fork_of}} if fork_of else None
    return MessageContext(
        user_id="user",
        channel_id="channel",
        platform="avibe",
        platform_specific={"agent_session_id": session_id, **({"agent_session_target": target} if target else {})},
    )


_ROSTER = [
    {"name": "main", "backend": "vibey", "description": "The user's main Bot and first point of contact.",
     "bot": {"handle": "main", "display_name": "", "builtin": True}},
    {"name": "cso", "backend": "vibey", "description": "Reviews security risks.",
     "bot": {"handle": "cso", "display_name": "首席安全官"}},
    {"name": "vibey", "backend": "vibey", "description": "Vibey, the official agent of Avibe."},
    {"name": "reviewer", "backend": "codex", "description": "Reviews code."},
]

_MAIN = BotPromptInfo(
    handle="main", display_name="", role="The user's main Bot and first point of contact.",
    session_id="ses_main", builtin=True,
)
_CSO = BotPromptInfo(
    handle="cso", display_name="首席安全官", role="Reviews security risks", session_id="ses_cso",
)


def _blocks(**kwargs):
    return {block.module_id: block.text for block in build_system_prompt_blocks(context=_context(), **kwargs)}


def test_the_roster_lists_each_bot_once_as_a_bot():
    roster = _blocks(enabled_agents=_ROSTER)["harness-agents-prompt"]
    bots, agents = roster.split("| Agent Name | Backend | Agent Description |")
    assert "| main | Vibey | The user's main Bot and first point of contact. |" in bots
    assert bots.index("| main |") < bots.index("| cso | 首席安全官 | Reviews security risks. |")
    assert "| reviewer | codex |" in agents and "| vibey | vibey |" in agents
    assert "| main |" not in agents and "| cso |" not in agents
    assert "`@<bot:main>`, `@<agent:vibey>` and `#<sesabc1234567>` name a Bot, an Agent and a Session" in roster
    assert "an untyped `@<name>` in older messages is an Agent." in roster


@pytest.mark.parametrize("bot", [_MAIN, _CSO], ids=["main", "custom"])
def test_only_a_worker_is_told_it_can_just_do_what_it_readily_can(bot):
    # A Bot's own section explains how it balances quick checks against bringing in a dedicated Session;
    # the roster every Session carries stops before the worker-only clause for Bots.
    ending = "or when another perspective improves the outcome"
    clause = "; what you can readily do yourself, you can often just do."
    worker = _blocks(enabled_agents=_ROSTER)["harness-agents-prompt"]
    assert ending + clause in worker
    roster = _blocks(enabled_agents=_ROSTER, bot=bot)["harness-agents-prompt"]
    assert ending + "." in roster and "you can often just do" not in roster
    assert roster.replace(ending + ".", ending + clause) == worker


def test_bot_sections_appear_only_for_a_bot_and_the_main_section_only_for_the_main_bot():
    worker = _blocks(enabled_agents=_ROSTER)
    assert not {"bot-identity-prompt", "bot-memory-prompt", "bot-main-prompt", "bot-harness-prompt"} & set(worker)
    assert "session-title-prompt" in worker

    main = _blocks(enabled_agents=_ROSTER, bot=_MAIN)
    assert "You are Vibey, the Bot `@<bot:main>`. Your role: The user's main Bot and first point of contact." in (
        main["bot-identity-prompt"]
    )
    assert "Session `ses_main`" in main["bot-identity-prompt"]
    # The permanent Session is named once; the directory is the environment block's cwd, not a prompt value.
    assert "".join(text for module, text in main.items() if module.startswith("bot-")).count("ses_main") == 1
    assert "## You are the user's main Bot" in main["bot-main-prompt"]
    assert [module for module in main if module.startswith("bot-")] == [
        "bot-identity-prompt", "bot-memory-prompt", "bot-main-prompt", "bot-harness-prompt",
    ]
    # A Bot's Session is titled by its display name.
    assert "session-title-prompt" not in main

    cso = _blocks(enabled_agents=_ROSTER, bot=_CSO)
    assert "You are 首席安全官, the Bot `@<bot:cso>`. Your role: Reviews security risks. Your one" in (
        cso["bot-identity-prompt"]
    )
    assert "bot-main-prompt" not in cso and "bot-harness-prompt" in cso


def test_a_bots_sections_are_byte_stable_across_its_turns_and_its_forks():
    def bot_text(context):
        return [
            block.text
            for block in build_system_prompt_blocks(context=context, enabled_agents=_ROSTER, bot=_CSO)
            if block.module_id.startswith("bot-")
        ]

    first = bot_text(_context("ses_cso"))
    assert first == bot_text(_context("ses_cso"))
    assert first == bot_text(_context("sesfork123456", fork_of="ses_cso"))
    # They come before anything that names the Session, so a fork shares that prefix.
    order = [block.module_id for block in build_system_prompt_blocks(context=_context(), bot=_CSO)]
    assert order.index("bot-memory-prompt") < order.index("session-start-prompt")


def _argv(example: str) -> list[str]:
    # A placeholder is a value; `...` after a flag is its value, and a trailing one stands for the rest.
    # A heredoc marker ends the command line: its text is not an argument.
    tokens = shlex.split(re.sub(r"<[^>]+>", "x", re.sub(r"\s*<<'MSG_END'\s*$", "", example)))
    return [
        "x" if token == "..." else token
        for index, token in enumerate(tokens)
        if token != "..." or tokens[index - 1].startswith("--")
    ]


def test_prompt_cli_examples_parse_against_the_real_cli(capsys):
    """Every `vibe` command the roster, mention, and Bot sections teach is a live caller: an example parses, a bare
    command name is a real command, a flag "Handing out work" names on its own is a `vibe agent run` flag, and
    messages to a Bot or an existing Session go through `vibe send`."""
    blocks = _blocks(enabled_agents=_ROSTER, bot=_MAIN)
    text = blocks["harness-agents-prompt"] + "".join(t for module, t in blocks.items() if module.startswith("bot-"))
    fragments = re.findall(r"`(--[a-z][^`]*)`", blocks["bot-harness-prompt"])
    examples = re.findall(r"`(vibe [^`]+)`", text) + [f"vibe agent run {f}" for f in fragments if " " in f]
    assert "vibe send sesabc1234567 <<'MSG_END'" in examples and not any("--bot" in example for example in examples)
    # Fresh-Session dispatches name `--title` (the roster's example, the Bot block's flag list): both must parse.
    assert sum("--title" in example for example in examples) >= 2
    # Message text is taught as a quoted heredoc on `--message-file -`, so a quoted command in it is never run.
    assert sum("--message-file - <<'MSG_END'" in example for example in examples) >= 1
    assert "vibe who --all" in examples and "vibe who set '<line>'" in examples
    refused = {attr for attr, _flag in cli._BOT_RUN_CONFLICTS}
    parser = cli.build_parser()
    for example in examples:
        argv = _argv(example)[1:]
        if not any(token.startswith("-") or token == "x" for token in argv):
            with pytest.raises(SystemExit) as named:
                parser.parse_args([*argv, "--help"])
            assert named.value.code == 0, example
            continue
        if argv[:2] == ["agent", "run"] and not {"--message", "--message-file"} & set(argv):
            argv += ["--message", "x"]
        args = parser.parse_args(argv)
        if getattr(args, "bot", None):
            assert not [attr for attr in refused if getattr(args, attr, None) not in (None, False, "")], example
    capsys.readouterr()
    with pytest.raises(SystemExit):
        parser.parse_args(["agent", "run", "--help"])
    run_flags = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", capsys.readouterr().out))
    assert {"--queue", "--visible", "--model"} <= run_flags
    for fragment in fragments:
        assert set(re.findall(r"--[a-z][a-z-]*", fragment)) <= run_flags, fragment


def test_roster_prompt_matches_plan_drafts_and_teaches_one_reporting_mechanism():
    root = Path(__file__).resolve().parents[1]
    plan = (root / "docs/plans/bots.md").read_text()
    section = plan.split("### Bots and Agents (`harness-agents.md`, every Session)\n", 1)[1]
    roster = section.split("```markdown\n", 1)[1].split("\n```", 1)[0]
    mentions = section.split("### Mentions (replaces the current section)", 1)[1]
    mentions = mentions.split("```markdown\n", 1)[1].split("\n```", 1)[0]
    prompt = (root / "core/prompts/harness-agents.md").read_text()
    assert prompt == roster + "\n\n" + mentions + "\n"
    assert "--callback" not in prompt and "--no-callback" not in prompt
    assert "read receipt" in prompt and "--no-reply" in prompt


@pytest.mark.parametrize("source,heading", [
    ("bot-memory.md", "### Your memory (every Bot)\n"),
    ("bot-main.md", "### The main Bot\n"),
    ("bot-harness.md", "### How you work (every Bot, after the main Bot's section)\n"),
])
def test_bot_prompts_match_their_plan_drafts(source, heading):
    root = Path(__file__).resolve().parents[1]
    prompt = (root / "core/prompts" / source).read_text()
    plan = (root / "docs/plans/bots.md").read_text()
    section = plan.split(heading, 1)[1]
    draft = section.split("```markdown\n", 1)[1].split("\n```", 1)[0] + "\n"
    assert prompt == draft


@pytest.mark.parametrize("bot", [_MAIN, _CSO], ids=["main", "custom"])
def test_every_bot_keeps_the_owner_approved_opening_once(bot):
    """Owner-approved wording (2026-12-23): judge quick checks vs dedicated Sessions by context crowding,
    reply latency, and parallelism instead of a mechanical one-read threshold."""
    blocks = _blocks(enabled_agents=_ROSTER, bot=bot)
    shared = blocks["bot-harness-prompt"]
    bot_text = "".join(text for module, text in blocks.items() if module.startswith("bot-"))
    opening = (
        "You are the user's standing partner here: think and decide with them, keep your memory, and see through what"
        " they bring—whether you do it yourself or through other Sessions. Your conversation here is permanent and"
        " shared with the user: heavy tool output crowds out context, and long execution slows your replies. Handle"
        " quick checks and lightweight lookups yourself when that gives a faster, better answer; bring in a dedicated"
        " Session (in a fitting Project or folder) for sustained, noisy, multi-part, or parallel work."
    )
    assert bot_text.count(opening) == 1 and shared.startswith("## How you work\n" + opening)
    assert "you do no work yourself" not in bot_text and "one read or one command" not in bot_text
    assert "Be honest about what you checked firsthand versus what another Session reported." in shared


@pytest.mark.parametrize("bot", [_MAIN, _CSO], ids=["main", "custom"])
def test_every_bot_keeps_the_record_based_memory_and_agreement_rules_once(bot):
    """Owner-approved wording (2026-12-23): evergreen knowledge base with progressive disclosure, synthesis over
    transcripts, agreements with rationale, and no unshipped memory Bot or permanent-only lock."""
    blocks = _blocks(enabled_agents=_ROSTER, bot=bot)
    memory = blocks["bot-memory-prompt"]
    bot_text = "".join(text for module, text in blocks.items() if module.startswith("bot-"))
    for line in (
        "- **Synthesis, not transcripts**: Past conversations are already queryable via `vibe data query`, so do not"
        " copy them. Capture what raw logs cannot give back: decisions and their rationale, current state, and what"
        " you have learned about the user, the work, and yourself. Update notes in place and prune what is done.\n",
        "- **Agreements with rationale**: Record working agreements with why they exist. When an agreement or habit"
        " starts costing the user more than it saves, say so with evidence and propose a change.\n",
    ):
        assert bot_text.count(line) == 1 and line in memory
    for superseded in (
        "lasts only if you write it here",
        "Keep what you cannot look up",
        "Keep it true",
        "memory Bot",
        "Only your permanent Session",
    ):
        assert superseded not in bot_text


@pytest.mark.parametrize("bot", [_MAIN, _CSO], ids=["main", "custom"])
def test_every_bot_keeps_the_brief_and_user_message_rules_once(bot):
    """Owner-approved wording (2026-12-25): self-contained briefs, 24/7 async delivery without artificial holding,
    and restraint on unprompted messages."""
    blocks = _blocks(enabled_agents=_ROSTER, bot=bot)
    shared = blocks["bot-harness-prompt"]
    bot_text = "".join(text for module, text in blocks.items() if module.startswith("bot-"))
    for line in (
        "(the goal, what is decided, what it may decide on its own, and what to report)",
        "When the user writes while you are working, prioritize answering them."
        " Avibe is asynchronous and 24/7; the user's own notification and Do Not Disturb settings control"
        " interruption. Move work forward and deliver updates or questions as soon as they are ready, day or"
        ' night—never hold them back for "office hours" or guess when the user is awake. When reaching out'
        " unprompted, share only what genuinely merits their attention—not routine progress.",
    ):
        assert bot_text.count(line) == 1 and line in shared
    if bot is _MAIN:
        assert "pull-based continuous flow" in blocks["bot-main-prompt"]
        assert "a deadline is an upper bound, not a start time" in blocks["bot-main-prompt"]


@pytest.mark.parametrize("bot", [_MAIN, _CSO], ids=["main", "custom"])
def test_every_bot_always_passes_a_model_and_effort(bot):
    """A run that starts a Session names its title, model, and effort whenever supported."""
    shared = _blocks(enabled_agents=_ROSTER, bot=bot)["bot-harness-prompt"]
    assert "pass `--title '<job>'`, `--model`, and `--reasoning-effort` when supported" in shared
    assert "`delegate-work` helps; user preference comes first" in shared


def test_a_bot_learns_read_receipts_from_the_roster_once():
    """The Bot section does not repeat the roster pointer to read receipt and `--no-reply` semantics."""
    blocks = _blocks(enabled_agents=_ROSTER, bot=_CSO)
    text = "".join(blocks.values())
    assert text.count("read receipt") == 1 and "read receipt" not in blocks["bot-harness-prompt"]
    assert text.count("`--no-reply`") == 1


def test_bots_get_no_messaging_guidance_in_their_system_prompt():
    """bots.md D4 (2026-11-03): where a result goes is said on each input, not in the system prompt."""
    bot = _blocks(enabled_agents=_ROSTER, bot=_CSO)
    identity = bot["bot-identity-prompt"]
    assert "begin with a `[Harness: ...]` line naming the sender" in identity
    roster = _blocks(enabled_agents=_ROSTER)["harness-agents-prompt"]
    cli_line = roster[roster.index("Collaborating via CLI:"): roster.index("### Mentions")]
    for text in (identity, cli_line):
        assert "callback" not in text and "report" not in text and "silent" not in text
    # Handing out work says a dispatched Session reports back, never to ask for a callback (owner, 2026-11-08).
    assert "callback" not in bot["bot-harness-prompt"]


@pytest.fixture()
def bots(monkeypatch, tmp_path):
    from core.bots import BotService
    from core.vibe_agents import VibeAgentStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    store = VibeAgentStore()
    store.ensure_builtin_default_agents([])
    with BotService(store) as service:
        yield service
    store.close()


def test_a_turn_runs_as_a_bot_only_in_the_bots_directory(bots, tmp_path):
    main = bots.ensure_main_bot()
    vibey = bots.store.get_builtin_default_agent_for_backend("vibey")
    info = bot_for_turn(bots.store, agent_id=main.agent.id, cwd=str(tmp_path / "bots" / "main"))
    assert info == BotPromptInfo(
        handle="main", display_name="", role=main.role, session_id="ses_main", builtin=True,
    )
    # A fresh --agent Session of the Bot's Agent elsewhere, or another Agent in the directory, is a worker.
    assert bot_for_turn(bots.store, agent_id=main.agent.id, cwd=str(tmp_path)) is None
    assert bot_for_turn(bots.store, agent_id=vibey.id, cwd=str(tmp_path / "bots" / "main")) is None
    bots.update_bot("main", display_name="歪比")
    assert bot_for_turn(bots.store, agent_id=main.agent.id, cwd=str(tmp_path / "bots" / "main")).display_name == "歪比"
