"""The first-open rounds measurement (`ios-first-open-rounds.yml`).

Contracts guarded here, all with public values only:

* the DEBUG-only hooks (`AvibeDirectBindDelayMs`, `AvibeDirectPathMode`) and the DEBUG-only path
  log line occur in the App's sources only inside `#if DEBUG` regions, in the direct path's file;
  the round test passes neither hook (its arm is the tap delay), and the App's log line is the one
  `host_evidence.py`'s template reads;
* `ios/scripts/first_open_rounds.py` is the one place the rounds' public output is made: its round,
  shape and summary lines keep a closed form whatever the log, record or crash-report names hold;
* the rounds step writes records the script reads, the second open's steps and the sign-in page's
  controls included (driven here with stub `xcrun`/`xcodebuild`);
* a missing awaiting line is explained by counts and one structural signature only;
* the workflow is dispatch-only from master, its secrets reach the rounds step only, nothing is
  uploaded, and the Release build is checked for both hooks.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ios/scripts/first_open_rounds.py"
WORKFLOW = ROOT / ".github/workflows/ios-first-open-rounds.yml"
APP_SOURCES = ROOT / "ios/Avibe"
ROUND_TEST = ROOT / "ios/AvibeRealGateUITests/FirstOpenRoundUITests.swift"
DIRECT_PATH = ROOT / "ios/Avibe/DirectPathController.swift"
PBXPROJ = ROOT / "ios/Avibe.xcodeproj/project.pbxproj"
HOOK = "AvibeDirectBindDelayMs"
MODE_HOOK = "AvibeDirectPathMode"
PATH_LOG = "route_before_first_load"
HOST_EVIDENCE = ROOT / "ios/scripts/host_evidence.py"

SPEC = importlib.util.spec_from_file_location("first_open_rounds", SCRIPT)
assert SPEC and SPEC.loader
rounds = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rounds)

STEPS_TEXT = (
    r"cancel_found=(true|false) back_via=(cancel|menu|none) back_at_list=(true|false) row_found=(true|false) "
    r"row_tapped=(true|false) second_class=(workbench|signin|instance-list|consent|error|unknown|none) "
)
ROUND_LINE = re.compile(
    r"\[rounds\] round=[0-9]{1,2} tap_delay=(0|3|8) row_online_after=([0-9]{1,3}|none) "
    r"(landed=signin second=(workbench|signin|other) " + STEPS_TEXT +
    r"|landed=(workbench|other|none) second=none )"
    r"path_first_load=(direct|webkit|unknown) "
    r"mode_seen=(automatic|webkit|unknown) "
    r"late_route=(true|false|unknown) ms=([0-9]{1,9}|none) "
    r"(networking_crash_new=[0-9]{1,3} legacy_new=[0-9]{1,3} crash_offsets=(none|-?[0-9]{1,6}(;-?[0-9]{1,6}){0,9})"
    r"|networking_crash_new=unknown legacy_new=unknown crash_offsets=unknown) "
    r"fresh=(true|false|none) test=(passed|failed) stage=(none|config|sign-in|open-instance|other) "
    r"start=[0-9]{9,11} end=[0-9]{9,11}"
)
SHAPE_LINE = re.compile(
    r"\[rounds\] shape (round=[0-9]{1,2} tap_delay=(0|3|8) (keyword_lines=[0-9]{1,3} template_matches=[0-9]{1,3}"
    r"|unified log unavailable)"
    r"|job (keyword_lines=[0-9]{1,3} template_matches=[0-9]{1,3}|unified log unavailable))"
)
SUMMARY_LINE = re.compile(
    r"\[rounds\] tap_delay=(0|3|8) n=[0-9]{1,2} signin=[0-9]{1,2} workbench=[0-9]{1,2} other=[0-9]{1,2} "
    r"late_route=[0-9]{1,2} networking_crash=[0-9]{1,2} no_result=[0-9]{1,2} "
    r"second_workbench=[0-9]{1,2} second_signin=[0-9]{1,2} second_other=[0-9]{1,2} "
    r"first_load_direct=[0-9]{1,2} first_load_webkit=[0-9]{1,2} "
    r"awaiting_cookie_false=[0-9]{1,2} awaiting_cookie_true=[0-9]{1,2} awaiting_absent=[0-9]{1,2}"
)
AWAITING_LINE = re.compile(
    r"\[rounds\] awaiting round=[0-9]{1,2} tap_delay=(0|3|8) "
    r"(awaiting_line=present store_current=(true|false) b_has_avibe_session=(true|false) "
    r"b_has_sb_auth=(true|false) route_writes=[0-9]{1,6} late_route=(true|false)"
    r"|awaiting_line=(absent|unknown) store_current=none b_has_avibe_session=none b_has_sb_auth=none "
    r"route_writes=none late_route=none)"
)
CONTROLS_LINE = re.compile(
    r"\[rounds\] controls round=[0-9]{1,2} tap_delay=(0|3|8) "
    r"banner=(true|false) banner_button=(true|false) cancel_any=(true|false) cancel_in_web=(true|false) "
    r"instance_options=(true|false) refresh_instances=(true|false) back_button=(true|false) keyboard=(true|false) "
    r"webview_count=[0-9]{1,2} signin_web_buttons=[0-9]{1,2} signin_web_statics=[0-9]{1,2} "
    r"onboarding_welcome=(true|false) app_list=(true|false) web_login=(true|false)"
)
SIGNATURE = r"(A[0-9]{1,4}|N[0-9]{1,4}|[_.:;()+-]){1,200}"
AWAITING_LOG_LINE = re.compile(
    r"\[rounds\] awaiting_log round=[0-9]{1,2} tap_delay=(0|3|8) log_window_s=[0-9]{1,4} "
    r"(app_log_lines_in_window=[0-9]{1,4} awaiting_keyword_lines=[0-9]{1,3} awaiting_keyword_after_cut=[0-9]{1,3} "
    r"(awaiting_template_miss=false signature=none|awaiting_template_miss=true signature=(none|" + SIGNATURE + r"))"
    r"|unified log unavailable)"
)
OTHER_LINES = re.compile(
    r"\[rounds\] (crash_outside_rounds=([0-9]{1,4}|unknown)|unmatched record lines=[0-9]{1,3}"
    r"|no rounds recorded|report unavailable)"
)
LINE_PATTERNS = (ROUND_LINE, AWAITING_LINE, CONTROLS_LINE, AWAITING_LOG_LINE, SHAPE_LINE, SUMMARY_LINE, OTHER_LINES)

LATE = (
    "2026-12-05 08:00:{s:02d}.123 Df Avibe[4321:1f2e] [bot.avibe.ios:DirectPath] "
    "Direct path: the first bind was confirmed after the first load, {ms} ms after it started"
)
OPEN = (
    "2026-12-05 08:00:{s:02d}.100 Df Avibe[4321:1f2e] [bot.avibe.ios:DirectPath] "
    "Direct path: debug open route_before_first_load={routed} webkit_mode={webkit}"
)
AWAIT = (
    "2026-12-05 08:00:{s:02d}.200 Df Avibe[4321:1f2e] [bot.avibe.ios:RuntimeOpen] "
    "Runtime open: awaiting the user: store_current=true b_has_avibe_session={session} "
    "b_has_sb_auth=true route_writes_during_open=1 late_route=false"
)
POISON_LOG = [
    "2026-12-05 08:00:03.000 Df Avibe[4321:1f2e] [bot.avibe.ios:DirectPath] cookie avibe_session=abc123 first bind was confirmed",
    "2026-12-05 08:00:03.100 Df Avibe[4321:1f2e] [bot.avibe.ios:Web] GET https://health-demo-app.avibe.bot/oauth/authorize?token=s3cr3t",
    "2026-12-05 08:00:03.200 Df Avibe[4321:1f2e] [bot.avibe.ios:Auth] first bind was confirmed for owner@example.com",
    "2026-12-05 08:00:03.300 Df Avibe[4321:1f2e] [bot.avibe.ios:Auth] first bind was confirmed /Users/runner/Library/x",
    "2026-12-05 08:00:03.400 Df Avibe[4321:1f2e] [bot.avibe.ios:Net] first bind was confirmed 0x00007ff8a1b2c3d4 Bearer eyJhbGciOi",
    "first bind was confirmed \x1b[31m\r\x00 \u0430vibe_session=\uff11\uff12 \u202e",
    # Lookalikes of the path line: another subsystem, a value outside 0/1, trailing text, no prefix.
    OPEN.format(s=3, routed=1, webkit=0).replace("bot.avibe.ios", "com.apple.WebKit"),
    OPEN.format(s=3, routed=2, webkit=0),
    OPEN.format(s=3, routed=1, webkit=0) + " avibe_session=abc123",
    "Direct path: debug open route_before_first_load=1 webkit_mode=0",
    # Lookalikes of the awaiting line: another subsystem, trailing text, a cookie value, a URL, an
    # email in a field, no prefix.
    AWAIT.format(s=3, session="false").replace("bot.avibe.ios", "com.apple.WebKit"),
    AWAIT.format(s=3, session="false") + " avibe_session=abc123",
    AWAIT.format(s=3, session="avibe_session=abc123"),
    AWAIT.format(s=3, session="https://health-demo-app.avibe.bot/oauth/authorize?token=s3cr3t"),
    AWAIT.format(s=3, session="owner@example.com"),
    AWAIT.format(s=3, session="false").split("] ", 2)[2],
]
POISON_TOKENS = (
    "avibe_session", "abc123", "s3cr3t", "token", "oauth", "owner", "example", "/Users", "runner",
    "0x00007ff8", "Bearer", "eyJ", "health-demo-app", "avibe.bot", "https", "cookie", "@", "/", "\x1b", "\x00",
)


# --- The hook is DEBUG-only -------------------------------------------------------------------


def outside_debug_lines(text: str, needle: str) -> list[int]:
    """Line numbers where `needle` occurs outside every `#if DEBUG` branch.

    A frame is pushed for every `#if`; it counts as DEBUG only while it is the branch of an exact
    `#if DEBUG` (an `#elseif` or `#else` leaves it). A line is inside DEBUG when any open frame is.
    """
    frames: list[bool] = []
    bad: list[int] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith("#if"):
            frames.append(line == "#if DEBUG")
            continue
        if line.startswith("#elseif") or line == "#else":
            if not frames:
                raise AssertionError(f"line {number}: {line} without #if")
            frames[-1] = False
            continue
        if line == "#endif":
            if not frames:
                raise AssertionError(f"line {number}: #endif without #if")
            frames.pop()
            continue
        if needle in raw and not any(frames):
            bad.append(number)
    if frames:
        raise AssertionError("unterminated #if")
    return bad


def test_the_scanner_is_strict():
    assert outside_debug_lines("#if DEBUG\nX\n#endif\n", "X") == []
    assert outside_debug_lines("X\n", "X") == [1]
    assert outside_debug_lines("#if DEBUG\n#else\nX\n#endif\n", "X") == [3]
    assert outside_debug_lines("#if DEBUG\n#elseif os(iOS)\nX\n#endif\n", "X") == [3]
    assert outside_debug_lines("#if !DEBUG\nX\n#endif\n", "X") == [2]
    assert outside_debug_lines("#if DEBUG && false\nX\n#endif\n", "X") == [2]
    assert outside_debug_lines("#if os(iOS)\nX\n#endif\n", "X") == [2]
    assert outside_debug_lines("#if DEBUG\n#if os(iOS)\nX\n#endif\n#endif\n", "X") == []
    assert outside_debug_lines("#if os(iOS)\n#if DEBUG\n#endif\nX\n#endif\n", "X") == [4]
    with pytest.raises(AssertionError):
        outside_debug_lines("#if DEBUG\nX\n", "X")


@pytest.mark.parametrize("needle", [HOOK, MODE_HOOK, PATH_LOG, "debug open"])
def test_the_hooks_and_the_path_line_are_only_inside_debug_regions(needle):
    carriers = []
    for path in sorted(APP_SOURCES.rglob("*.swift")):
        text = path.read_text(encoding="utf-8")
        if needle in text:
            carriers.append(path)
        assert outside_debug_lines(text, needle) == [], (needle, path.relative_to(ROOT))
    # Each is there (the measurement needs it), in the direct path's file and nowhere else.
    assert carriers == [DIRECT_PATH]


def test_the_hooks_are_read_where_the_measurement_needs_them():
    source = DIRECT_PATH.read_text(encoding="utf-8")
    # The bind delay, once, in the first bind; the path mode by its string value, once to keep the
    # host off the route and once for the path line. Neither writes anything back.
    assert source.count(f'UserDefaults.standard.integer(forKey: "{HOOK}")') == 1
    assert source.count(f'UserDefaults.standard.string(forKey: "{MODE_HOOK}") == "webkit"') == 2
    assert f'UserDefaults.standard.set' not in source


def test_the_round_test_passes_no_hook_argument():
    # The arm is the tap delay: no round launches the App with either DEBUG-only hook, so every
    # round's `mode_seen` (read from the App) is `automatic`.
    test = ROUND_TEST.read_text(encoding="utf-8")
    assert MODE_HOOK not in test and HOOK not in test
    assert 'launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]' in test
    assert "launchArguments +=" not in test


def test_the_apps_path_line_is_the_one_the_template_reads():
    """The App's DEBUG log text, with its two integers filled in, is matched whole by the
    allowlisted template, and only 0/1 values are."""
    source = DIRECT_PATH.read_text(encoding="utf-8")
    literal = re.search(r'"(Direct path: debug open [^"]*)"', source).group(1)
    # Whatever the interpolated names, the text has exactly two interpolations.
    holes = re.findall(r"\\\([^)]*\)", literal)
    assert len(holes) == 2, literal
    pattern = rounds.host_evidence.TEMPLATES["direct debug_open"]
    for routed in (0, 1):
        for webkit in (0, 1):
            message = literal.replace(holes[0], str(routed), 1).replace(holes[1], str(webkit), 1)
            assert pattern.fullmatch(message), message
    assert not pattern.fullmatch("Direct path: debug open route_before_first_load=2 webkit_mode=0")
    assert "route_before_first_load" in HOST_EVIDENCE.read_text(encoding="utf-8")


def test_the_round_test_is_in_the_gate_ui_test_target_only():
    project = PBXPROJ.read_text(encoding="utf-8")
    sources = project.split("/* Begin PBXSourcesBuildPhase section */", 1)[1].split(
        "/* End PBXSourcesBuildPhase section */", 1
    )[0]
    gate_sources = sources.split("/* Real Gate UI Tests Sources */ = {", 1)[1].split("};", 1)[0]
    assert "FirstOpenRoundUITests.swift in Sources" in gate_sources
    assert sources.count("FirstOpenRoundUITests.swift in Sources") == 1


# --- The script -------------------------------------------------------------------------------


def test_round_order_rotates_the_tap_delays_and_is_bounded():
    assert rounds.round_order(1) == [(1, "0"), (1, "3"), (1, "8")]
    assert rounds.round_order(2) == [(1, "0"), (1, "3"), (1, "8"), (2, "0"), (2, "3"), (2, "8")]
    order = rounds.round_order(10)
    assert len(order) == 30 and [delay for _, delay in order] == ["0", "3", "8"] * 10
    for bad in (0, 11, 12, -1, True, "3", 2.0):
        with pytest.raises(ValueError):
            rounds.round_order(bad)


@pytest.mark.parametrize("value", ["0", "11", "12", "99", "1x", "", "-1", "\uff11", "1 2", "01;rm"])
def test_plan_refuses_out_of_range_rounds(value, capsys):
    assert rounds.main(["plan", "--rounds", value]) == 2
    output = capsys.readouterr().out
    assert output == "[rounds] rounds must be an integer 1..10\n"


def test_plan_prints_only_the_order(capsys):
    assert rounds.main(["plan", "--rounds", "2"]) == 0
    assert capsys.readouterr().out.splitlines() == ["1 0", "1 3", "1 8", "2 0", "2 3", "2 8"]


# The six steps and the epoch second the second open began (never printed).
NO_STEPS = "none none none none none none none"
STEPS_OK = "false menu true true true signin 1800000050"
SIX_NONE = "none none none none none none"
WINDOW = "1800000000 1800000100"
# The fourteen controls of the sign-in page, as a sign-in round records them, and as any other does.
CONTROLS_OK = "true true true false false false false false 1 12 30 false false true"
NO_CONTROLS = " ".join(["none"] * 14)


def with_controls(line: str) -> str:
    """The record with the page's controls after the second open's start (the 12th field): a
    sign-in round's values, `none` for any other."""
    fields = line.split(" ")
    landed = fields[3] if len(fields) > 3 else ""
    return " ".join([*fields[:12], CONTROLS_OK if landed == "signin" else NO_CONTROLS, *fields[12:]])


def test_records_are_matched_whole():
    good = [
        f"1 1 0 signin workbench true cancel true true true workbench 1800000050 true 0 none {WINDOW} 1",
        f"2 1 3 workbench none {NO_STEPS} true 0 none {WINDOW} 1",
        # No way back: no screen class, and the second is `other`.
        f"3 1 8 signin other false none false false false none 1800000000 true 0 none {WINDOW} 1",
        f"4 2 0 none none {NO_STEPS} none none sign-in {WINDOW} 0",
    ]
    hostile = [
        f"5 1 0 signin workbench {STEPS_OK} true 0 none {WINDOW} 1 owner@example.com",
        f"5 1 3 https://x.avibe.bot none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 11 8 other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"31 1 0 other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 3 other none {NO_STEPS} true 0 none 1800000100 1800000000 1",
        f"5 1 8 other none {NO_STEPS} true 0 sign-in;rm {WINDOW} 0",
        f"5 1 0 \uff57orkbench none {NO_STEPS} true 0 none {WINDOW} 1",
        # The retired arms and tap delays outside the closed set.
        f"5 1 automatic other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 webkit other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 5 other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 03 other none {NO_STEPS} true 0 none {WINDOW} 1",
        # A second open after a first that did not land on sign-in, a bad second.
        f"5 1 3 workbench signin {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 3 signin https://x {STEPS_OK} true 0 none {WINDOW} 1",
        # The v2 record shape (no steps).
        f"5 1 0 signin workbench true 0 none {WINDOW} 1",
        # Steps without a sign-in landing, a sign-in landing without steps, half-filled steps, a
        # screen class with no way back and a way back with no screen class.
        f"5 1 0 workbench none {STEPS_OK} true 0 none {WINDOW} 1",
        f"5 1 0 signin other {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 0 signin other false menu none true true signin 1800000050 true 0 none {WINDOW} 1",
        f"5 1 0 signin other false none false false false unknown 1800000050 true 0 none {WINDOW} 1",
        f"5 1 0 signin other true cancel true true true none 1800000050 true 0 none {WINDOW} 1",
        # The second open's start: missing after a sign-in landing, present without one, outside
        # the round's window.
        f"5 1 0 signin other false menu true true true signin none true 0 none {WINDOW} 1",
        f"5 1 0 workbench none none none none none none none 1800000050 true 0 none {WINDOW} 1",
        f"5 1 0 signin other false menu true true true signin 1799999999 true 0 none {WINDOW} 1",
        f"5 1 0 signin other false menu true true true signin 1800000101 true 0 none {WINDOW} 1",
        # The row's offline time: missing on a measured round, present on one with no line, outside
        # its closed form.
        f"5 1 3 workbench none {NO_STEPS} true none none {WINDOW} 1",
        f"5 1 3 none none {NO_STEPS} none 4 sign-in {WINDOW} 0",
        f"5 1 3 workbench none {NO_STEPS} true 1000 none {WINDOW} 1",
        f"5 1 3 workbench none {NO_STEPS} true -1 none {WINDOW} 1",
        f"5 1 3 workbench none {NO_STEPS} true \uff14 none {WINDOW} 1",
        f"5 1 3 workbench none {NO_STEPS} true 4s none {WINDOW} 1",
        "avibe_session=abc",
    ]
    # Each step's position, poisoned: a value outside its closed set is not a record.
    poison = ("owner@example.com", "https://x.avibe.bot", "TRUE", "-1", "sign-in", "instance_list", "\uff54rue", "",
              "\uff11800000050")
    steps = STEPS_OK.split()
    for index in range(len(steps)):
        for value in poison:
            bad_steps = [*steps]
            bad_steps[index] = value
            hostile.append(f"5 1 0 signin other {' '.join(bad_steps)} true 0 none {WINDOW} 1")
    hostile = [with_controls(line) for line in hostile]
    # The page's controls: on a round not on sign-in, a value not read followed by one read (the
    # round reads them in order until its time runs out), a count outside 0..99, the v3 record (no
    # controls); and each position poisoned.
    signin = f"5 1 0 signin other {STEPS_OK}"
    hostile += [
        f"5 1 3 workbench none {NO_STEPS} {CONTROLS_OK} true 0 none {WINDOW} 1",
        f"5 1 3 workbench none {NO_STEPS} {NO_CONTROLS.replace('none', 'true', 1)} true 0 none {WINDOW} 1",
        f"{signin} {CONTROLS_OK.replace('true', 'none', 1)} true 0 none {WINDOW} 1",
        f"{signin} {' '.join([*CONTROLS_OK.split()[:5], 'none', *CONTROLS_OK.split()[6:]])} true 0 none {WINDOW} 1",
        f"{signin} {CONTROLS_OK.replace(' 12 ', ' 100 ')} true 0 none {WINDOW} 1",
        f"{signin} {CONTROLS_OK.replace(' 12 ', ' -1 ')} true 0 none {WINDOW} 1",
        f"{signin} true 0 none {WINDOW} 1",
    ]
    controls = CONTROLS_OK.split()
    for index, name in enumerate(rounds.CONTROLS):
        # A count where a boolean belongs and the other way round, `none` alone before a value read,
        # and the poison.
        for value in (*poison, "true" if name in rounds.COUNTS else "1", *(("none",) if index < 13 else ())):
            bad_controls = [*controls]
            bad_controls[index] = value
            hostile.append(f"{signin} {' '.join(bad_controls)} true 0 none {WINDOW} 1")
    good = [with_controls(line) for line in good]
    # On sign-in, the values the round read in time and `none` for the rest: none at all, the last
    # nine, or only the last one.
    late = [f"{signin} {NO_CONTROLS} true 0 none {WINDOW} 1",
            f"{signin} {' '.join([*controls[:5], *['none'] * 9])} true 0 none {WINDOW} 1",
            f"{signin} {' '.join([*controls[:13], 'none'])} true 0 none {WINDOW} 1"]
    records, bad = rounds.parse_records("\n".join([*good, *late, *hostile, ""]))
    six = tuple(NO_STEPS.split()[:6])
    assert [(r.seq, r.k, r.tap_delay, r.landed, r.second, tuple(r.steps.values()), r.second_from, r.ok)
            for r in records] == [
        (1, 1, "0", "signin", "workbench", ("true", "cancel", "true", "true", "true", "workbench"), 1800000050, True),
        (2, 1, "3", "workbench", "none", six, None, True),
        (3, 1, "8", "signin", "other", ("false", "none", "false", "false", "false", "none"), 1800000000, True),
        (4, 2, "0", "none", "none", six, None, False),
        *[(5, 1, "0", "signin", "other", ("false", "menu", "true", "true", "true", "signin"), 1800000050, True)] * 3,
    ]
    assert bad == len(hostile)
    assert [tuple(r.controls.values()) for r in records] == [
        tuple(controls), tuple(["none"] * 14), tuple(controls), tuple(["none"] * 14),
        tuple(["none"] * 14), (*controls[:5], *["none"] * 9), (*controls[:13], "none")]


def test_the_awaiting_line_comes_only_from_the_apps_own_line():
    # Poison and lookalikes alone are no awaiting line; the round's first real one decides it.
    assert rounds.analyze_log("\n".join(POISON_LOG)).awaiting is None
    found = rounds.analyze_log("\n".join([*POISON_LOG, AWAIT.format(s=5, session="true"),
                                          AWAIT.format(s=50, session="false")]))
    assert found.awaiting == {"store_current": "true", "b_has_avibe_session": "true", "b_has_sb_auth": "true",
                              "route_writes": "1", "late_route": "false"}


def test_a_busy_first_open_keeps_its_awaiting_line():
    # More allowlisted lines before it than the shared 20-line bound of the gate's evidence.
    busy = [OPEN.format(s=n % 60, routed=1, webkit=0) for n in range(rounds.host_evidence.MAX_LOG_LINES + 5)]
    found = rounds.analyze_log("\n".join([*busy, AWAIT.format(s=59, session="false")]))
    assert found.awaiting is not None and found.awaiting["b_has_avibe_session"] == "false"
    assert len(rounds.host_evidence.template_lines("\n".join(busy))) == rounds.host_evidence.MAX_LOG_LINES


def test_the_awaiting_line_is_the_first_opens_only():
    """A line stamped after the second open began is not the first open's: with no earlier line the
    first open's is absent (the App drops it when the Cancel retires the attempt first)."""
    began = 1_800_000_040

    def at(epoch: int, session: str) -> str:
        return AWAIT.format(s=0, session=session).replace("2026-12-05 08:00:00", rounds._local(epoch), 1)

    second_only = "\n".join([at(began + 5, "true"), at(began + 30, "false")])
    assert rounds.analyze_log(second_only, began).awaiting is None
    both = "\n".join([at(began - 25, "false"), at(began + 5, "true")])
    assert rounds.analyze_log(both, began).awaiting["b_has_avibe_session"] == "false"
    # Without a second open the whole window is the first open's.
    assert rounds.analyze_log(second_only, None).awaiting["b_has_avibe_session"] == "true"


AWAITING_MESSAGE = (
    "Runtime open: awaiting the user: store_current=true b_has_avibe_session=false b_has_sb_auth=false "
    "route_writes_during_open=1 late_route=false"
)


def _app_line(epoch: int, message: str, subsystem: str = "bot.avibe.ios:RuntimeOpen") -> str:
    return f"{rounds._local(epoch)}.200 Df Avibe[4321:1f2e] [{subsystem}] {message}"


def _why(text: str, began: int) -> tuple:
    log = rounds.analyze_log(text, began).awaiting_log
    return log.app_lines, log.keyword_lines, log.keyword_after_cut, log.template_miss, log.miss_signature


def test_a_missing_awaiting_line_says_why():
    began = 1_800_000_040
    other = _app_line(began - 30, "Direct path: route ready", "bot.avibe.ios:DirectPath")
    # The App never wrote it: App lines in the window, no keyword line.
    assert _why("\n".join([other, _app_line(began - 20, "Web: page loaded", "bot.avibe.ios:Web")]), began) == (
        2, 0, 0, False, None)
    # Stamped only after the cut (the second open had begun): counted after it. The round does not
    # record when the second open landed, so this may be the first open's line written late or one
    # the second open wrote; the count alone does not say which.
    assert _why("\n".join([other, _app_line(began + 5, AWAITING_MESSAGE)]), began) == (1, 0, 1, False, None)
    # Written and matched before the cut.
    found = rounds.analyze_log("\n".join([other, _app_line(began - 5, AWAITING_MESSAGE)]), began)
    assert found.awaiting is not None and _why("\n".join([other, _app_line(began - 5, AWAITING_MESSAGE)]), began) == (
        2, 1, 0, False, None)
    # Its message drifted (one more field): written, not matched, and its shape shows.
    drift = _app_line(began - 10, AWAITING_MESSAGE + " attempt=2")
    assert _why("\n".join([other, drift]), began) == (
        2, 1, 0, True,
        "N4-N2-N2_N2:N2:N2.N3_A2_A5N4:N1A1N1A1_A3.A5.A3:A11_A7_A4:_A8_A3_A4:_A5A7A4_A1A3A5A7A5_A1A3A2A4A5_"
        "A5A6A6A4N1_A4A5A5_A7N1",
    )
    # Its prefix drifted (no process id): not an App line by the template's line form, still a
    # keyword line, so the miss and its shape show.
    bare = f"{rounds._local(began - 10)}.200 Df Avibe [bot.avibe.ios:RuntimeOpen] {AWAITING_MESSAGE}"
    assert _why("\n".join([other, bare]), began) == (
        1, 1, 0, True,
        "N4-N2-N2_N2:N2:N2.N3_A2_A5_A3.A5.A3:A11_A7_A4:_A8_A3_A4:_A5A7A4_A1A3A5A7A5_A1A3A2A4A5_A5A6A6A4N1_A4A5A5",
    )
    # A matched line wins over a lookalike before it: no miss.
    assert _why("\n".join([drift, _app_line(began - 5, AWAITING_MESSAGE)]), began)[3] is False
    # A line with no stamp (a continuation line), whatever it starts with, is counted nowhere: not
    # as an App line, not as a keyword line before or after the cut.
    for lead in (" ", "\t", "0", "1", "Runtime"):
        unstamped = f"{lead}Runtime open: awaiting the user: {AWAITING_MESSAGE}"
        assert _why("\n".join([other, unstamped]), began) == (1, 0, 0, False, None), repr(lead)
    # The counts are clamped.
    many = "\n".join(_app_line(began - 30, "Runtime open: step") for _ in range(1200))
    assert _why(many, began)[:3] == (1200, 999, 0)


def test_the_why_of_a_missing_awaiting_line_prints_no_text(tmp_path, capsys):
    """Poisoned keyword lines (a cookie value, a URL, an email, a path, another subsystem's) reach
    the report only as counts and the closed signature; the summary still counts the round's
    awaiting line as absent."""
    began = 1_800_000_040
    poison = [
        _app_line(began - 9, "Runtime open: awaiting the user: avibe_session=abc123 Bearer eyJhbGciOi"),
        _app_line(began - 8, "Runtime open: GET https://health-demo-app.avibe.bot/oauth/authorize?token=s3cr3t"),
        _app_line(began - 7, "Runtime open: awaiting the user for owner@example.com /Users/runner/Library/x"),
        _app_line(began - 6, AWAITING_MESSAGE, "com.apple.WebKit:Net"),
        "Runtime open: awaiting the user \x1b[31m\r\x00 \u0430vibe_session=\uff11\uff12 \u202e",
    ]
    # Three App lines carry the words; the other subsystem's does not count, nor does an unstamped
    # line (on neither side of the cut).
    assert _why("\n".join(poison), began)[:4] == (3, 3, 0, True)
    record = rounds.parse_records(
        f"1 1 0 signin other false none false false false none {began} {CONTROLS_OK} true 0 none "
        f"{began - 40} {began + 100} 1"
    )[0]
    assert len(record) == 1
    rounds.report(record, 0, "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", tmp_path, tmp_path, began - 100, began + 200,
                  run=lambda command: "\n".join(poison))
    lines = capsys.readouterr().out.splitlines()
    why = [line for line in lines if line.startswith("[rounds] awaiting_log ")]
    assert len(why) == 1 and AWAITING_LOG_LINE.fullmatch(why[0]), why
    assert why[0].startswith(
        "[rounds] awaiting_log round=1 tap_delay=0 log_window_s=40 app_log_lines_in_window=3 awaiting_keyword_lines=3 "
        "awaiting_keyword_after_cut=0 awaiting_template_miss=true signature=N4-N2-N2_N2:N2:N2.N3_A2_A5N4:N1A1N1A1_"
    )
    for line in lines:
        assert any(p.fullmatch(line) for p in LINE_PATTERNS), line
        public = re.sub(r" (b_has_avibe_session|awaiting_cookie_(true|false))=", " ", line)
        for token in (*POISON_TOKENS, "WebKit", "apple", "Runtime", "awaiting the user"):
            assert token not in public, (token, line)
    assert ("[rounds] tap_delay=0 n=1 signin=1 workbench=0 other=0 late_route=0 networking_crash=0 no_result=0 "
            "second_workbench=0 second_signin=0 second_other=1 first_load_direct=0 first_load_webkit=0 "
            "awaiting_cookie_false=0 awaiting_cookie_true=0 awaiting_absent=1") in lines


def test_the_first_load_path_comes_only_from_the_apps_own_line():
    # Poison and lookalikes alone name no path; the round's first real line decides it.
    poisoned = rounds.analyze_log("\n".join(POISON_LOG))
    assert (poisoned.path_first_load, poisoned.mode_seen) == ("unknown", "unknown")
    for routed, webkit, expected in ((1, 0, ("direct", "automatic")), (0, 1, ("webkit", "webkit")),
                                     (0, 0, ("webkit", "automatic"))):
        found = rounds.analyze_log("\n".join([*POISON_LOG, OPEN.format(s=5, routed=routed, webkit=webkit),
                                              OPEN.format(s=50, routed=1 - routed, webkit=1 - webkit)]))
        assert (found.path_first_load, found.mode_seen) == expected


def _write(path: Path, text: str, mtime: int) -> None:
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))


def _fixture(tmp_path: Path) -> tuple[Path, Path, int]:
    crash_dir = tmp_path / "DiagnosticReports"
    names_dir = tmp_path / "names"
    crash_dir.mkdir()
    names_dir.mkdir()
    start = 1_800_000_000
    old = "com.apple.WebKit.Networking-2026-12-05-070000.ips"
    modern = "com.apple.WebKit.Networking-2026-12-05-080030.ips"
    legacy = "com.apple.WebKit.Networking_2026-12-05-080040_runner-owner@example.com.crash"
    stray = "WebKit.Networking-2026-12-05-090000.ips"
    _write(crash_dir / old, "x", start - 600)
    _write(crash_dir / modern, "Path: /Users/runner/secret avibe_session=abc", start + 30)
    _write(crash_dir / legacy, "x", start + 40)
    _write(crash_dir / stray, "x", start + 1000)
    (names_dir / "before-1.txt").write_text(f"{crash_dir / old}\n", encoding="utf-8")
    (names_dir / "after-1.txt").write_text(f"{crash_dir / old}\n{crash_dir / modern}\n{crash_dir / legacy}\n", encoding="utf-8")
    (names_dir / "before-2.txt").write_text((names_dir / "after-1.txt").read_text(encoding="utf-8"), encoding="utf-8")
    (names_dir / "after-2.txt").write_text((names_dir / "after-1.txt").read_text(encoding="utf-8"), encoding="utf-8")
    (names_dir / "records.txt").write_text(
        "\n".join([
            f"1 1 0 signin workbench true cancel true true true workbench {start + 30} {CONTROLS_OK} true 0 none {start} "
            f"{start + 150} 1",
            f"2 1 3 workbench none {NO_STEPS} {NO_CONTROLS} true 12 none {start + 160} {start + 300} 1",
            f"3 1 8 none none {NO_STEPS} {NO_CONTROLS} none none sign-in {start + 310} {start + 400} 0",
            "4 2 0 https://leak owner@example.com",
        ]) + "\n",
        encoding="utf-8",
    )
    return crash_dir, names_dir, start


def test_new_reports_count_modern_and_other_names_apart(tmp_path):
    crash_dir, names_dir, start = _fixture(tmp_path)
    first = rounds.new_reports(names_dir, 1, crash_dir, start)
    assert (first.modern, first.legacy, first.offsets) == (1, 1, [30, 40])
    second = rounds.new_reports(names_dir, 2, crash_dir, start + 160)
    assert (second.modern, second.legacy, second.offsets) == (0, 0, [])
    assert rounds.new_reports(names_dir, 3, crash_dir, start) is None


def _fake_log(start: int) -> callable:
    def run(command: list[str]) -> str:
        assert command[:4] == ["xcrun", "simctl", "spawn", "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"]
        assert command[-2:] == ["--predicate", 'subsystem == "bot.avibe.ios"']
        if "--last" in command:
            return "\n".join([LATE.format(s=1, ms=3512), *POISON_LOG, LATE.format(s=9, ms=3499)])
        window_start = command[command.index("--start") + 1]
        if window_start == rounds._local(start - 2):
            # The first open's lines come first; the second open's (after the Cancel) do not count.
            return "\n".join([*POISON_LOG, OPEN.format(s=1, routed=1, webkit=0), LATE.format(s=1, ms=3512),
                              AWAIT.format(s=20, session="false"), OPEN.format(s=40, routed=0, webkit=0),
                              AWAIT.format(s=59, session="true")])
        if window_start == rounds._local(start + 160 - 2):
            return "\n".join([POISON_LOG[1], OPEN.format(s=9, routed=0, webkit=1)])
        raise subprocess.CalledProcessError(1, command, "secret avibe_session=abc")
    return run


def test_the_report_prints_closed_lines_only(tmp_path, capsys):
    crash_dir, names_dir, start = _fixture(tmp_path)
    records, bad = rounds.parse_records((names_dir / "records.txt").read_text(encoding="utf-8"))
    rounds.report(records, bad, "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", crash_dir, names_dir, start - 100, start + 2000,
                  run=_fake_log(start))
    lines = capsys.readouterr().out.splitlines()
    for line in lines:
        assert any(p.fullmatch(line) for p in LINE_PATTERNS), line
        assert len(line) <= len(rounds.PREFIX) + rounds.LINE_LIMIT
        # The awaiting fields' names are the only public spellings of the cookie's name.
        public = re.sub(r" (b_has_avibe_session|awaiting_cookie_(true|false))=", " ", line)
        for token in POISON_TOKENS:
            assert token not in public, (token, line)
        assert "Networking" not in line and ".ips" not in line and ".crash" not in line
    assert lines[0] == (
        f"[rounds] round=1 tap_delay=0 row_online_after=0 landed=signin second=workbench cancel_found=true back_via=cancel "
        f"back_at_list=true row_found=true row_tapped=true second_class=workbench "
        f"path_first_load=direct mode_seen=automatic "
        f"late_route=true ms=3512 networking_crash_new=1 legacy_new=1 "
        f"crash_offsets=30;40 fresh=true test=passed stage=none start={start} end={start + 150}"
    )
    assert lines[1] == ("[rounds] awaiting round=1 tap_delay=0 awaiting_line=present store_current=true "
                        "b_has_avibe_session=false b_has_sb_auth=true route_writes=1 late_route=false")
    # The page's controls as the round recorded them, and why an awaiting line would be missing:
    # every App line of the window is before the cut (the second open began 30 s in), and the
    # awaiting lines and their stamped lookalikes (not the other subsystem's; an unstamped line is
    # on neither side of the cut) are counted, never printed.
    assert lines[2] == (
        "[rounds] controls round=1 tap_delay=0 banner=true banner_button=true cancel_any=true cancel_in_web=false "
        "instance_options=false refresh_instances=false back_button=false keyboard=false webview_count=1 "
        "signin_web_buttons=12 signin_web_statics=30 onboarding_welcome=false app_list=false web_login=true"
    )
    assert lines[3] == (
        "[rounds] awaiting_log round=1 tap_delay=0 log_window_s=30 app_log_lines_in_window=16 "
        "awaiting_keyword_lines=6 awaiting_keyword_after_cut=0 awaiting_template_miss=false signature=none"
    )
    assert lines[4] == "[rounds] shape round=1 tap_delay=0 keyword_lines=6 template_matches=1"
    assert ("[rounds] awaiting round=1 tap_delay=3 awaiting_line=absent store_current=none b_has_avibe_session=none "
            "b_has_sb_auth=none route_writes=none late_route=none") in lines
    assert ("[rounds] awaiting round=1 tap_delay=8 awaiting_line=unknown store_current=none "
            "b_has_avibe_session=none b_has_sb_auth=none route_writes=none late_route=none") in lines
    # The steps are printed only after a first open that landed on sign-in.
    assert lines[5].startswith("[rounds] round=1 tap_delay=3 row_online_after=12 landed=workbench second=none path_first_load=webkit "
                               "mode_seen=webkit late_route=false ms=none "
                               "networking_crash_new=0 legacy_new=0 crash_offsets=none")
    assert "[rounds] shape round=1 tap_delay=8 unified log unavailable" in lines
    assert any(line.startswith("[rounds] round=1 tap_delay=8 row_online_after=none landed=none second=none path_first_load=unknown "
                               "mode_seen=unknown late_route=unknown ms=none networking_crash_new=unknown")
               and "test=failed stage=sign-in" in line for line in lines)
    assert sum("cancel_found=" in line for line in lines) == 1
    assert sum(line.startswith("[rounds] controls ") for line in lines) == 1
    assert sum(line.startswith("[rounds] awaiting_log ") for line in lines) == 1
    assert "[rounds] shape job keyword_lines=7 template_matches=2" in lines
    summaries = [line for line in lines if SUMMARY_LINE.fullmatch(line)]
    assert summaries == [
        "[rounds] tap_delay=0 n=1 signin=1 workbench=0 other=0 late_route=1 networking_crash=1 no_result=0 "
        "second_workbench=1 second_signin=0 second_other=0 first_load_direct=1 first_load_webkit=0 "
        "awaiting_cookie_false=1 awaiting_cookie_true=0 awaiting_absent=0",
        "[rounds] tap_delay=3 n=1 signin=0 workbench=1 other=0 late_route=0 networking_crash=0 no_result=0 "
        "second_workbench=0 second_signin=0 second_other=0 first_load_direct=0 first_load_webkit=1 "
        "awaiting_cookie_false=0 awaiting_cookie_true=0 awaiting_absent=0",
        "[rounds] tap_delay=8 n=0 signin=0 workbench=0 other=0 late_route=0 networking_crash=0 no_result=1 "
        "second_workbench=0 second_signin=0 second_other=0 first_load_direct=0 first_load_webkit=0 "
        "awaiting_cookie_false=0 awaiting_cookie_true=0 awaiting_absent=0",
    ]
    # The old report predates the job; the stray one is after every round's window.
    assert "[rounds] crash_outside_rounds=1" in lines
    assert "[rounds] unmatched record lines=1" in lines


def test_a_wedged_unified_log_is_asked_once(tmp_path, capsys):
    crash_dir, names_dir, start = _fixture(tmp_path)
    records, bad = rounds.parse_records((names_dir / "records.txt").read_text(encoding="utf-8"))
    calls = []

    def hang(command: list[str]) -> str:
        calls.append(command)
        raise subprocess.TimeoutExpired(command, 90, output="avibe_session=abc")

    rounds.report(records, bad, "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", crash_dir, names_dir, start - 100, start + 2000,
                  run=hang)
    lines = capsys.readouterr().out.splitlines()
    assert len(calls) == 1
    assert [line for line in lines if "unified log unavailable" in line] == [
        "[rounds] awaiting_log round=1 tap_delay=0 log_window_s=30 unified log unavailable",
        "[rounds] shape round=1 tap_delay=0 unified log unavailable",
        "[rounds] shape round=1 tap_delay=3 unified log unavailable",
        "[rounds] shape round=1 tap_delay=8 unified log unavailable",
        "[rounds] shape job unified log unavailable",
    ]
    assert "avibe_session" not in "\n".join(lines).replace(" b_has_avibe_session=", " ")


def test_the_report_command_never_fails_and_prints_no_exception(tmp_path):
    empty = tmp_path / "bin"
    empty.mkdir()
    env = {"PATH": str(empty), "HOME": str(tmp_path), "SIMULATOR_ID": "not-a-udid",
           "CRASH_REPORT_DIR": str(tmp_path / "missing"), "JOB_START_EPOCH": "soon"}
    for records in (tmp_path / "missing.txt", tmp_path):
        done = subprocess.run([sys.executable, str(SCRIPT), "report", "--records", str(records), "--names", str(tmp_path)],
                              env=env, capture_output=True, text=True)
        assert done.returncode == 0 and done.stderr == ""
        for line in done.stdout.splitlines():
            assert any(p.fullmatch(line) for p in LINE_PATTERNS), line


# --- The rounds step writes what the script reads ------------------------------------------------


def _steps() -> list[dict]:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert list(jobs) == ["rounds"]
    return jobs["rounds"]["steps"]


def _step(name_part: str) -> dict:
    return next(s for s in _steps() if name_part in s.get("name", ""))


def _executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_the_rounds_step_records_what_the_report_reads(tmp_path):
    temp = tmp_path / "runner-temp"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    for d in (temp, home / "Library/Logs/DiagnosticReports", bin_dir):
        d.mkdir(parents=True)
    (temp / "first-open-rounds-plan.txt").write_text("1 0\n1 3\n1 8\n2 0\n2 3\n2 8\n3 0\n3 3\n", encoding="utf-8")
    _executable(bin_dir / "xcrun", "exit 0\n")
    # A stub test run: round 1/0 lands on sign-in and its second open, back by Cancel, on the
    # workbench; 1/3 prints steps with a poisoned value (the line does not count); 1/8 lands on
    # sign-in with no way back and read only part of its controls in time; 2/0 prints another round's line; 2/3 lands on the workbench; 2/8
    # prints a poisoned control (the line does not count); 3/0 fails at sign-in (no line), the
    # second failure in a row, so 3/3 never runs. Each echoes a credential-like line that must never
    # reach a record.
    reach = ("banner=false banner_button=true cancel_any=true cancel_in_web=false instance_options=false "
             "refresh_instances=false back_button=false keyboard=false webview_count=1 signin_web_buttons=9 "
             "signin_web_statics=21 onboarding_welcome=false app_list=false web_login=true")
    _executable(bin_dir / "xcodebuild", f"REACH='{reach}'\n" + r'''
cat > /dev/null
echo "Type 'owner@example.com' into TextField"
case "$TEST_RUNNER_ROUND_INDEX $TEST_RUNNER_ROUND_TAP_DELAY" in
  "1 0") echo "2026-12-05 08:00:00.000 [rounds] round=1 tap_delay=0 first=signin second=workbench fresh=true row_online_after=0 cancel_found=true back_via=cancel back_at_list=true row_found=true row_tapped=true second_class=workbench second_from=$(date +%s) $REACH";;
  "1 3") echo "[rounds] round=1 tap_delay=3 first=signin second=other fresh=true row_online_after=2 cancel_found=false back_via=menu back_at_list=true row_found=true row_tapped=false second_class=owner@example.com second_from=$(date +%s) $REACH";;
  "1 8") echo "[rounds] round=1 tap_delay=8 first=signin second=other fresh=true row_online_after=11 cancel_found=false back_via=none back_at_list=false row_found=false row_tapped=false second_class=none second_from=$(date +%s) ${REACH/app_list=false web_login=true/app_list=none web_login=none}";;
  "2 0") echo "[rounds] round=9 tap_delay=0 first=workbench second=none fresh=true row_online_after=0";;
  "2 3") echo "[rounds] round=2 tap_delay=3 first=workbench second=none fresh=true row_online_after=0";;
  "2 8") echo "[rounds] round=2 tap_delay=8 first=signin second=other fresh=true row_online_after=0 cancel_found=false back_via=none back_at_list=false row_found=false row_tapped=false second_class=none second_from=$(date +%s) ${REACH/web_login=true/web_login=owner@example.com}";;
  "3 0") echo "error: -[AvibeRealGateUITests.FirstOpenRoundUITests testOneRound] : failed - Stage 2 (sign-in): password sign-in rejected by avibe.bot (rate_limited)"; exit 65;;
  *) echo "[rounds] round=3 tap_delay=3 first=workbench second=none fresh=true row_online_after=0";;
esac
''')
    run = _step("Run the rounds")["run"].replace("/usr/bin/xcodebuild", "xcodebuild").replace("sleep 5", ":")
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home), "RUNNER_TEMP": str(temp),
        "SIMULATOR_ID": "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
        "TEST_RUNNER_GATE_EMAIL": "owner@example.com", "TEST_RUNNER_GATE_PASSWORD": "pw",
    }
    done = subprocess.run(["bash", "-c", run], env=env, capture_output=True, text=True, cwd=tmp_path)
    assert done.returncode == 1
    assert "owner@example.com" not in done.stdout + done.stderr
    assert done.stdout.splitlines() == [
        "::error::Two rounds in a row could not measure; the remaining rounds were not run.",
        "::error::4 round(s) could not measure (see the report step).",
    ]
    text = (temp / "first-open-rounds/records.txt").read_text(encoding="utf-8")
    assert "owner" not in text and "avibe.bot" not in text
    records, bad = rounds.parse_records(text)
    assert bad == 0
    assert [r.second_from is None for r in records] == [False, True, False, True, True, True, True]
    assert [r.row_online_after for r in records] == ["0", "none", "11", "none", "0", "none", "none"]
    reached = tuple(value.split("=", 1)[1] for value in reach.split())
    assert [tuple(r.controls.values()) for r in records] == [
        reached, tuple(["none"] * 14), (*reached[:12], "none", "none"), *[tuple(["none"] * 14)] * 4]
    assert [(r.seq, r.k, r.tap_delay, r.landed, r.second, " ".join(r.steps.values()), r.fresh, r.stage, r.ok)
            for r in records] == [
        (1, 1, "0", "signin", "workbench", "true cancel true true true workbench", "true", "none", True),
        # A poisoned step: the line is not read at all.
        (2, 1, "3", "none", "none", SIX_NONE, "none", "none", False),
        (3, 1, "8", "signin", "other", "false none false false false none", "true", "none", True),
        # A line naming another round is not this round's.
        (4, 2, "0", "none", "none", SIX_NONE, "none", "none", False),
        (5, 2, "3", "workbench", "none", SIX_NONE, "true", "none", True),
        # A poisoned control: the line is not read at all.
        (6, 2, "8", "none", "none", SIX_NONE, "none", "none", False),
        (7, 3, "0", "none", "none", SIX_NONE, "none", "sign-in", False),
    ]
    for seq in range(1, 8):
        assert (temp / f"first-open-rounds/before-{seq}.txt").is_file()
        assert (temp / f"first-open-rounds/after-{seq}.txt").is_file()
    assert not (temp / "raw-round.log").exists() and not (temp / "FirstOpenRound.xcresult").exists()


def test_the_round_test_prints_the_line_the_step_reads():
    test = ROUND_TEST.read_text(encoding="utf-8")
    # The printed bytes, whatever the interpolated names.
    hole = r"\\\([^\n]*?\)"
    assert len(re.findall(rf'"\[rounds\] round={hole} tap_delay={hole} first={hole} second={hole} fresh={hole} row_online_after={hole}"',
                          test)) == 1
    assert len(re.findall(rf'" cancel_found={hole} back_via={hole} back_at_list={hole} row_found={hole} '
                          rf'row_tapped={hole} second_class={hole} second_from={hole}"', test)) == 1
    assert test.count("print(") == 1
    # The sign-in page's controls: one literal, the report's names in its order, each value a hole,
    # appended to the round line only when the first open landed on sign-in.
    reach = re.findall(r'^\s+"(banner=[^"\n]*)"$', test, re.M)
    assert len(reach) == 1
    assert re.findall(r"(\w+)=\\\(", reach[0]) == list(rounds.CONTROLS)
    assert re.fullmatch(r"(\w+=\\\(\w+\) ?)+", reach[0]), reach[0]
    # They are read in that same order (a read cut short leaves `none` only at the end), each once.
    holes = re.findall(r"\\\((\w+)\)", reach[0])
    assert re.findall(r"^\s+\(\\\.(\w+), \{", test, re.M) == holes
    assert re.findall(r"^\s+case (\w+)$", test, re.M) == ["workbench", "signin", "other"]
    # The printed step values the test spells itself (the ways back, the sign-in screen class as
    # the line spells it); the other classes are the gate's own printed values.
    for literal in ('"cancel"', '"menu"', '"none"', '"signin"'):
        assert literal in test, literal
    # The arms the test accepts are the plan's.
    assert "[0, 3, 8]" in test
    # The way back from the sign-in banner is a Cancel button found inside the banner element.
    assert re.search(r'\["runtime-open-awaiting-user"\]\.firstMatch\n\s+let \w+ = \w+\.buttons\["Cancel"\]', test)
    run = _step("Run the rounds")["run"]
    assert '"\\[rounds\\] round=$k tap_delay=$delay $fields"' in run
    assert ("fields='first=(workbench|signin|other) second=(workbench|signin|other|none) fresh=(true|false) "
            "row_online_after=([0-9]{1,3})"
            "( cancel_found=(true|false) back_via=(cancel|menu|none) back_at_list=(true|false) row_found=(true|false) "
            "row_tapped=(true|false) second_class=(workbench|signin|instance-list|consent|error|unknown|none) "
            "second_from=([0-9]{9,11}) "
            + " ".join(f"{name}=([0-9]{{1,2}}|none)" if name in rounds.COUNTS else f"{name}=(true|false|none)"
                       for name in rounds.CONTROLS)
            + ")?$'") in run
    assert 'controls="${BASH_REMATCH[*]:13:14}"' in run
    assert 'echo "$seq $k $delay $landed $second $steps $controls $fresh $online_after $stage $start $end $ok"' in run
    assert "-only-testing:AvibeRealGateUITests/FirstOpenRoundUITests/testOneRound" in run


# --- The workflow -------------------------------------------------------------------------------


def test_the_workflow_is_dispatch_only_from_master_with_closed_inputs():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    assert list(triggers) == ["workflow_dispatch"]
    assert set(triggers["workflow_dispatch"]["inputs"]) == {"source_sha", "instance_url", "rounds"}
    assert triggers["workflow_dispatch"]["inputs"]["rounds"]["default"] == "8"
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["rounds"]
    assert job["environment"] == "ios-real-pairing" and job["runs-on"] == "xcode-27"
    verify = _step("Verify master dispatch")["run"]
    for guard in (
        '[ "$GITHUB_REF" = "refs/heads/master" ]',
        '[[ "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]]',
        '[ "$(git rev-parse HEAD)" = "$SOURCE_SHA" ]',
        'git merge-base --is-ancestor "$SOURCE_SHA" origin/master',
        'not 1 <= int(raw_rounds) <= 10',
    ):
        assert guard in verify
    # The inputs reach the shell only through env, never interpolated into a script.
    for step in job["steps"]:
        assert "${{ inputs." not in step.get("run", ""), step.get("name")


def test_secrets_reach_only_the_rounds_step_and_nothing_is_uploaded():
    steps = _steps()
    with_secrets = [s["name"] for s in steps if "secrets." in yaml.safe_dump(s) or "AVIBE_CI_PAIRING" in yaml.safe_dump(s)]
    assert with_secrets == ["Run the rounds"]
    step = _step("Run the rounds")
    assert set(step["env"]) == {"TEST_RUNNER_GATE_EMAIL", "TEST_RUNNER_GATE_PASSWORD", "TEST_RUNNER_GATE_INSTANCE_URL"}
    run = step["run"]
    # No repository script, no printing of the test log, no `set -x`.
    assert "ios/scripts/" not in run and "python" not in run and "set -x" not in run
    assert not re.search(r"\bcat\b|\btee\b", run)
    assert "test-without-building" in run and "build-for-testing" not in run
    assert 'rm -rf "$xcresult" "$raw_log"' in run and "trap cleanup EXIT INT TERM" in run
    for s in steps:
        assert "upload-artifact" not in s.get("uses", ""), s.get("name")
        assert "xcresulttool" not in s.get("run", "")
    uses = {s["uses"].split("@", 1)[0] for s in steps if "uses" in s}
    assert uses == {"actions/checkout", "actions/setup-node"}
    # The CI account does not stay signed in on the host.
    cleanup = steps[-1]
    assert cleanup["if"] == "${{ always() }}"
    assert 'xcrun simctl uninstall "$SIMULATOR_ID" bot.avibe.ios' in cleanup["run"]
    assert 'xcrun simctl keychain "$SIMULATOR_ID" reset' in cleanup["run"]
    assert _steps()[1]["with"]["persist-credentials"] is False


def test_the_report_runs_the_shared_script_from_the_workflow_revision():
    plan = _step("plan the rounds")["run"]
    assert 'git show "$GITHUB_SHA:ios/scripts/first_open_rounds.py"' in plan
    assert 'git show "$GITHUB_SHA:ios/scripts/host_evidence.py"' in plan
    report = _step("Report the rounds")
    assert report["if"] == "${{ always() && !cancelled() && steps.rounds.outcome != 'skipped' }}"
    assert report["continue-on-error"] is True and 0 < report["timeout-minutes"] <= 15
    assert "env" not in report
    assert '"$ROUNDS_TOOLS/first_open_rounds.py" report' in report["run"]
    assert '|| echo "[rounds] report unavailable"' in report["run"]
    names = [s.get("name", "") for s in _steps()]
    assert names.index("Run the rounds") < names.index("Report the rounds (closed alphabet)")


def test_the_release_build_is_checked_for_both_hooks():
    debug = _step("Build the Debug App")["run"]
    assert "-configuration Debug" in debug and "echo \"[rounds] debug build carries the hooks=true\"" in debug
    for hook in (HOOK, MODE_HOOK):
        assert f'grep -r -a -F -l "{hook}" "$debug_app"' in debug
    step = _step("Build the Release App")
    run = step["run"]
    # Built and checked before any secret is loaded, unconditionally: a hook in Release stops the run.
    names = [s.get("name", "") for s in _steps()]
    assert names.index(step["name"]) < names.index("Run the rounds")
    assert "if" not in step and "continue-on-error" not in step
    for part in ("-scheme Avibe \\", "-configuration Release", "CODE_SIGNING_ALLOWED=NO",
                 "Release-iphonesimulator/Avibe.app", 'strings -a "$app/Avibe" > "$RUNNER_TEMP/release-strings.txt"',
                 "for hook in AvibeDirectBindDelayMs AvibeDirectPathMode; do",
                 'grep -F -q "$hook" "$RUNNER_TEMP/release-strings.txt" || binary=$?',
                 'grep -r -a -F -l "$hook" "$app" > /dev/null || bundle=$?',
                 'echo "[rounds] release build excludes the hooks=true"',
                 'echo "[rounds] release build excludes the hooks=false"'):
        assert part in run, part
    assert "|| true" not in run.split("[ -f \"$app/Avibe\" ]", 1)[1]
    assert "secrets." not in yaml.safe_dump(step)
    # The rounds run the Debug build only.
    assert "-configuration Debug" in _step("Run the rounds")["run"]
    assert "Release" not in _step("Run the rounds")["run"]
