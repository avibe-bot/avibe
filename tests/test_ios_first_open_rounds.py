"""The first-open rounds measurement (`ios-first-open-rounds.yml`).

Contracts guarded here, all with public values only:

* the DEBUG-only hooks (`AvibeDirectBindDelayMs`, `AvibeDirectPathMode`) and the DEBUG-only path
  log line occur in the App's sources only inside `#if DEBUG` regions, in the direct path's file;
  the round test passes neither hook, and the App's log line is the one `host_evidence.py`'s
  template reads;
* the cookie probes (`AvibeCookieProbes`, the `Cookie probe:` line and every call into them) occur
  only inside `#if DEBUG` regions, in the three files they belong to; the retired experiment (its
  flush and session-probe arguments, its log texts and WebKit's private flush selector) is in no
  tracked file at all; the probe line and the sign-in guard's line (every build) are the ones their
  templates read; the round test passes exactly its arm's arguments;
* `ios/scripts/first_open_rounds.py` is the one place the rounds' public output is made: its round,
  shape and summary lines keep a closed form whatever the log, record or crash-report names hold;
* the rounds step writes records the script reads, the second open's steps and the sign-in page's
  controls included (driven here with stub `xcrun`/`xcodebuild`);
* a missing awaiting line is explained by counts and one structural signature only;
* the workflow is dispatch-only from master, its secrets reach the rounds step only, nothing is
  uploaded, the Release build is checked for every DEBUG-only hook and the probe's log text, and the
  tree for the retired experiment.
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
DIAGNOSTICS = ROOT / "ios/Avibe/AwaitingUserDiagnostics.swift"
MOBILE_ACCOUNT = ROOT / "ios/Avibe/MobileAccount.swift"
APP_MODEL = ROOT / "ios/Avibe/AppModel.swift"
PROBES_HOOK = "AvibeCookieProbes"
PROBE_TEXT = "Cookie probe:"
GUARD_TEXT = "Sign-in guard:"
# Every string the Release build must not carry, as the workflow spells them.
RELEASE_EXCLUDED = (HOOK, MODE_HOOK, PROBES_HOOK, PROBE_TEXT)
# The retired cookie experiment, which no tracked file may carry: each spelled in two pieces, so
# this file does not carry it either.
RETIRED = ("_flush" "CookiesToDiskWithCompletionHandler", "AvibeCookie" "FlushBeforeSignedIn",
           "AvibeSession" "Probe", "Cookie" " flush:", "Session" " probe:")

SPEC = importlib.util.spec_from_file_location("first_open_rounds", SCRIPT)
assert SPEC and SPEC.loader
rounds = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rounds)

STEPS_TEXT = (
    r"cancel_found=(true|false) back_via=(cancel|menu|none) back_at_list=(true|false) row_found=(true|false) "
    r"row_tapped=(true|false) second_class=(workbench|signin|instance-list|consent|error|unknown|none) "
)
ROUND_LINE = re.compile(
    r"\[rounds\] round=[0-9]{1,2} arm=(probes_off|probes_on) row_online_after=([0-9]{1,3}|none) "
    r"(landed=signin other_view=none other_view_count=0 second=(workbench|signin|other) " + STEPS_TEXT +
    r"|landed=(workbench|none) other_view=none other_view_count=(0|none) second=none "
    r"|landed=other other_view=(" + "|".join(rounds.OTHER_VIEWS) + r") other_view_count=[0-9] second=none )"
    r"path_first_load=(direct|webkit|unknown) "
    r"mode_seen=(automatic|webkit|unknown) "
    r"late_route=(true|false|unknown) ms=([0-9]{1,9}|none) "
    r"(networking_crash_new=[0-9]{1,3} legacy_new=[0-9]{1,3} crash_offsets=(none|-?[0-9]{1,6}(;-?[0-9]{1,6}){0,9})"
    r"|networking_crash_new=unknown legacy_new=unknown crash_offsets=unknown) "
    r"fresh=(true|false|none) test=(passed|failed) stage=(none|config|sign-in|open-instance|other) "
    r"start=[0-9]{9,11} end=[0-9]{9,11}"
)
SHAPE_LINE = re.compile(
    r"\[rounds\] shape (round=[0-9]{1,2} arm=(probes_off|probes_on) (keyword_lines=[0-9]{1,3} template_matches=[0-9]{1,3}"
    r"|unified log unavailable)"
    r"|job (keyword_lines=[0-9]{1,3} template_matches=[0-9]{1,3}|unified log unavailable))"
)
SUMMARY_LINE = re.compile(
    r"\[rounds\] arm=(probes_off|probes_on) n=[0-9]{1,2} signin=[0-9]{1,2} workbench=[0-9]{1,2} other=[0-9]{1,2} "
    r"late_route=[0-9]{1,2} networking_crash=[0-9]{1,2} legacy_crash=[0-9]{1,2} no_result=[0-9]{1,2} "
    r"second_workbench=[0-9]{1,2} second_signin=[0-9]{1,2} second_other=[0-9]{1,2} "
    r"first_load_direct=[0-9]{1,2} first_load_webkit=[0-9]{1,2} "
    r"awaiting_cookie_false=[0-9]{1,2} awaiting_cookie_true=[0-9]{1,2} awaiting_absent=[0-9]{1,2}"
)
AWAITING_LINE = re.compile(
    r"\[rounds\] awaiting round=[0-9]{1,2} arm=(probes_off|probes_on) "
    r"(awaiting_line=present store_current=(true|false) b_has_avibe_session=(true|false) "
    r"b_has_sb_auth=(true|false) route_writes=[0-9]{1,6} late_route=(true|false)"
    r"|awaiting_line=(absent|unknown) store_current=none b_has_avibe_session=none b_has_sb_auth=none "
    r"route_writes=none late_route=none)"
)
CONTROLS_LINE = re.compile(
    r"\[rounds\] controls round=[0-9]{1,2} arm=(probes_off|probes_on) "
    r"banner=(true|false) banner_button=(true|false) cancel_any=(true|false) cancel_in_web=(true|false) "
    r"instance_options=(true|false) refresh_instances=(true|false) back_button=(true|false) keyboard=(true|false) "
    r"webview_count=[0-9]{1,2} signin_web_buttons=[0-9]{1,2} signin_web_statics=[0-9]{1,2} "
    r"onboarding_welcome=(true|false) app_list=(true|false) web_login=(true|false)"
)
SIGNATURE = r"(A[0-9]{1,4}|N[0-9]{1,4}|[_.:;()+-]){1,200}"
AWAITING_LOG_LINE = re.compile(
    r"\[rounds\] awaiting_log round=[0-9]{1,2} arm=(probes_off|probes_on) log_window_s=[0-9]{1,4} "
    r"(app_log_lines_in_window=[0-9]{1,4} awaiting_keyword_lines=[0-9]{1,3} awaiting_keyword_after_cut=[0-9]{1,3} "
    r"(awaiting_template_miss=false signature=none|awaiting_template_miss=true signature=(none|" + SIGNATURE + r"))"
    r"|unified log unavailable)"
)
OTHER_LINES = re.compile(
    r"\[rounds\] (crash_outside_rounds=([0-9]{1,4}|unknown)|unmatched record lines=[0-9]{1,3}"
    r"|no rounds recorded|report unavailable)"
)
ARM = r"arm=(probes_off|probes_on)"
PROBE_VALUE = r"([01]:[01]:[0-9]{1,2}|none|unknown)"
OFFSET = r"(-?[0-9]{1,5}|none|unknown)"
COUNT = r"([0-9]{1,3}|unknown)"
COOKIES_LINE = re.compile(
    r"\[rounds\] cookies round=[0-9]{1,2} " + ARM
    + f" probe_signin={PROBE_VALUE} probe_tap={PROBE_VALUE} probe_first_load={PROBE_VALUE} "
    r"sign_in_guard=((true|false):(true|false):[0-9]{1,4}|none|unknown) "
    r"(networking_pids=[0-9]{1,3} networking_restart=(true|false) destroy_session=[0-9]{1,4} did_close=[0-9]{1,4} "
    r"failed_connection=[0-9]{1,4}|networking_pids=unknown networking_restart=unknown destroy_session=unknown "
    r"did_close=unknown failed_connection=unknown) "
    + f"cookie_file_mtime_offsets=({OFFSET};{OFFSET};{OFFSET}|unknown) "
    + f"webkit_cookie_file_counts=({COUNT};{COUNT};{COUNT}|unknown) webkit_cookie_files={COUNT} "
    + f"other_cookie_files={COUNT}"
)
COOKIES_SUMMARY = re.compile(
    r"\[rounds\] cookies " + ARM + r" n=[0-9]{1,2} signin=[0-9]{1,2} workbench=[0-9]{1,2} "
    r"guard_ms_median=([0-9]{1,4}|none) guard_ms_worst=([0-9]{1,4}|none) guard_verified=[0-9]{1,2} "
    r"guard_failed=[0-9]{1,2} guard_repeated=[0-9]{1,2} guard_none=[0-9]{1,2} probe_signin_cookie_true=[0-9]{1,2} "
    r"probe_tap_cookie_true=[0-9]{1,2} probe_before_first_load_cookie_true=[0-9]{1,2} networking_restart=[0-9]{1,2} "
    r"met=(true|false)"
)
# The legacy-name kind classifies an embedded Networking name without exposing any part of it.
KINDS = r"(avibe-app|webkit-networking|webkit-networking-legacy-name|webkit-webcontent|webkit-gpu|xctest-runner|simulator-system|other)"
CRASHES_LINE = re.compile(
    r"\[rounds\] crashes round=[0-9]{1,2} arm=(probes_off|probes_on) "
    rf"crash_kinds=(none|unknown|{KINDS}(;{KINDS}){{0,7}})"
)
CRASH_KINDS_SUMMARY = re.compile(
    r"\[rounds\] crash_kinds arm=(probes_off|probes_on) avibe-app=[0-9]{1,2} webkit-networking=[0-9]{1,2} "
    r"webkit-networking-legacy-name=[0-9]{1,2} webkit-webcontent=[0-9]{1,2} webkit-gpu=[0-9]{1,2} "
    r"xctest-runner=[0-9]{1,2} simulator-system=[0-9]{1,2} other=[0-9]{1,2} unknown=[0-9]{1,2}"
)
LOG_MARKERS = (
    "awaiting-user", "sign-in-guard", "direct-open", "direct-late-route", "open-preparing-route", "open-connecting",
    "open-authenticating", "open-loading-page", "open-showing-cached", "open-showing-cached-live",
    "open-cached-unreachable", "open-cached-offline", "open-awaiting-user", "open-document-loaded", "open-failed",
)
NORESULT_LINE = re.compile(
    r"\[rounds\] noresult round=[0-9]{1,2} " + ARM + r" (?:"
    r"noresult_view=none noresult_view_count=none noresult_app_log=none noresult_app_log_lines=none|"
    r"(?:noresult_view=unknown noresult_view_count=0|noresult_view=(?:" + "|".join(rounds.OTHER_VIEWS[:-1]) +
    r") noresult_view_count=[1-9]) (?:noresult_app_log=unknown noresult_app_log_lines=unknown|noresult_app_log="
    + ";".join(f"{token}:[0-9]" for token in LOG_MARKERS) + r" noresult_app_log_lines=[0-9]{1,2}))"
)
NORESULT_SUMMARY = re.compile(
    r"\[rounds\] noresult " + ARM + r" by_stage="
    + ";".join(f"{stage}:[0-9]{{1,2}}" for stage in ("none", "config", "sign-in", "open-instance", "other"))
    + r" by_view=" + ";".join(f"{view}:[0-9]{{1,2}}" for view in (*rounds.OTHER_VIEWS[:-1], "unknown"))
)
LINE_PATTERNS = (ROUND_LINE, AWAITING_LINE, CONTROLS_LINE, AWAITING_LOG_LINE, SHAPE_LINE, SUMMARY_LINE, COOKIES_LINE,
                 COOKIES_SUMMARY, CRASHES_LINE, CRASH_KINDS_SUMMARY, NORESULT_LINE, NORESULT_SUMMARY, OTHER_LINES)


def _public(line: str) -> str:
    """The values of a report line: the prefix, the line's kind and every `name=` removed (the names
    are fixed by `LINE_PATTERNS`; poison could only reach the values)."""
    return re.sub(r"(^\[rounds\] ([a-z_]+ (?=[a-z_]+=))?|[a-z_0-9]+=)", "", line)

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


@pytest.mark.parametrize(("needle", "files"), [
    # The launch argument is read in the probes' file; the call sites' comments name it.
    (PROBES_HOOK, [APP_MODEL, DIAGNOSTICS, MOBILE_ACCOUNT]),
    (PROBE_TEXT, [DIAGNOSTICS]),
    # The probes' type, and the App's calls into it at the three points.
    ("CookieProbes", [APP_MODEL, DIAGNOSTICS, MOBILE_ACCOUNT]),
    ("cookieProbe", [APP_MODEL, MOBILE_ACCOUNT]),
])
def test_the_cookie_probes_are_only_inside_debug_regions(needle, files):
    carriers = []
    for path in sorted(APP_SOURCES.rglob("*.swift")):
        text = path.read_text(encoding="utf-8")
        if needle in text:
            carriers.append(path)
        assert outside_debug_lines(text, needle) == [], (needle, path.relative_to(ROOT))
    assert carriers == files


def test_the_probes_launch_argument_is_these_bytes_and_the_guard_line_is_in_every_build():
    """The launch argument the round test passes is the bytes the App reads; the sign-in guard's
    line is written in every build (no `#if DEBUG` around it), once."""
    source = DIAGNOSTICS.read_text(encoding="utf-8")
    assert source.count(f'UserDefaults.standard.integer(forKey: "{PROBES_HOOK}") == 1') == 1
    assert "UserDefaults.standard.set" not in source
    assert source.count(f'"{GUARD_TEXT} ') == 1
    assert len(outside_debug_lines(source, f'"{GUARD_TEXT} ')) == 1


def _tracked_files() -> list[Path]:
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    return [ROOT / name for name in listed.decode("utf-8").split("\0") if name]


def test_the_retired_experiment_is_in_no_tracked_file():
    """WebKit's private flush selector, the flush and session-probe launch arguments and their log
    texts: no tracked file carries them, tests and docs included (this file spells them in pieces)."""
    files = _tracked_files()
    assert SCRIPT in files and WORKFLOW in files and Path(__file__).resolve() in files
    carriers = []
    for path in files:
        try:
            data = path.read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            continue
        carriers += [(path.relative_to(ROOT).as_posix(), text) for text in RETIRED if text.encode() in data]
    assert carriers == []


def test_the_hooks_are_read_where_the_measurement_needs_them():
    source = DIRECT_PATH.read_text(encoding="utf-8")
    # The bind delay, once, in the first bind; the path mode by its string value, once to keep the
    # host off the route and once for the path line. Neither writes anything back.
    assert source.count(f'UserDefaults.standard.integer(forKey: "{HOOK}")') == 1
    assert source.count(f'UserDefaults.standard.string(forKey: "{MODE_HOOK}") == "webkit"') == 2
    assert f'UserDefaults.standard.set' not in source


def test_the_round_test_passes_exactly_its_arms_arguments():
    # No round launches the App with a direct-path hook, so every round's `mode_seen` (read from the
    # App) is `automatic`; the arm adds its probes argument, or nothing.
    test = ROUND_TEST.read_text(encoding="utf-8")
    assert MODE_HOOK not in test and HOOK not in test
    assert ('launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]'
            '\n            + armArguments') in test
    assert "launchArguments +=" not in test
    arms = re.search(r"static let armArguments: \[String: \[String\]\] = \[\n(.*?)\n    \]", test, re.S).group(1)
    assert [line.strip() for line in arms.splitlines()] == [
        '"probes_off": [],',
        f'"probes_on": ["-{PROBES_HOOK}", "1"],',
    ]
    assert tuple(re.findall(r'"(\w+)": \[', arms)) == rounds.ARMS


def _literal(source: str, opening: str) -> str:
    """The one string literal in `source` that starts with `opening`."""
    found = re.findall(r'"(' + re.escape(opening) + r'(?:[^"\\]|\\.)*)"', source)
    assert len(found) == 1, (opening, found)
    return found[0]


def _fill(literal: str, values: tuple[str, ...]) -> str:
    holes = re.findall(r"\\\([^)]*\)", literal)
    assert len(holes) == len(values), literal
    for hole, value in zip(holes, values):
        literal = literal.replace(hole, value, 1)
    return literal


@pytest.mark.parametrize(("opening", "template", "good", "bad"), [
    ("Cookie probe: point=", "cookie probe",
     [("signin", "0", "0", "0"), ("tap", "1", "1", "99"), ("before_first_load", "1", "0", "7")],
     [("signin", "2", "0", "0"), ("tap", "1", "1", "100"), ("first_load", "1", "0", "7"),
      ("signin", "true", "0", "0"), ("signin", "1", "0", "-1"), ("signin", "1", "0", "avibe_session=abc123")]),
    ("Sign-in guard: verified=", "sign_in guard",
     [("true", "false", "0"), ("false", "true", "9999"), ("true", "true", "12")],
     [("yes", "false", "1"), ("true", "false", "10000"), ("true", "false", "-1"),
      ("true", "false", "1 avibe_session=abc123"), ("TRUE", "false", "1")]),
])
def test_the_apps_lines_are_the_ones_the_templates_read(opening, template, good, bad):
    """The App's text (the DEBUG probe, the guard's line), its holes filled with every closed value,
    is matched whole by its allowlisted template; values outside the closed sets are not."""
    literal = _literal(DIAGNOSTICS.read_text(encoding="utf-8"), opening)
    pattern = rounds.host_evidence.TEMPLATES[template]
    for values in good:
        assert pattern.fullmatch(_fill(literal, values)), values
    for values in bad:
        assert not pattern.fullmatch(_fill(literal, values)), values


def test_the_apps_lines_print_only_their_closed_fields():
    line = "2026-12-05 08:00:04.000 Df Avibe[4321:1f2e] [bot.avibe.ios:CookieProbes] {}"
    assert rounds.host_evidence.template_lines("\n".join(line.format(m) for m in (
        "Cookie probe: point=before_first_load b_has_avibe_session=1 b_has_sb_auth=0 cp_cookies=7",
        "Sign-in guard: verified=false repeated=true ms=37",
    ))) == [
        "cookie probe point=before_first_load b_has_avibe_session=1 b_has_sb_auth=0 cp_cookies=7",
        "sign_in guard verified=false repeated=true ms=37",
    ]
    poisoned = [
        "Cookie probe: point=signin b_has_avibe_session=1 b_has_sb_auth=0 cp_cookies=7 avibe_session=abc123",
        "Cookie probe: point=owner@example.com b_has_avibe_session=1 b_has_sb_auth=0 cp_cookies=7",
        "Cookie probe: point=signin b_has_avibe_session=abc123 b_has_sb_auth=0 cp_cookies=7",
        "Sign-in guard: verified=true repeated=false ms=1 avibe_session=abc123",
        "Sign-in guard: verified=/Users/runner/Library/WebKit repeated=false ms=1",
        "Sign-in guard: verified=true repeated=false ms=1 0F3C9A2E-1B2C-4D5E-8F90-ABCDEF012345",
        "Sign-in guard: verified=true repeated=false ms=\uff11\uff12",
        "Sign-in guard: verified=true repeated=false ms=12345",
    ]
    assert rounds.host_evidence.template_lines("\n".join(line.format(m) for m in poisoned)) == []
    # The same text from another subsystem prints nothing.
    other = line.replace("bot.avibe.ios", "com.apple.WebKit").format("Sign-in guard: verified=true repeated=false ms=1")
    assert rounds.host_evidence.template_lines(other) == []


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


def test_round_order_alternates_the_arms_and_is_bounded():
    assert rounds.round_order(1) == [(1, "probes_off"), (1, "probes_on")]
    assert rounds.round_order(2) == [(1, "probes_off"), (1, "probes_on"), (2, "probes_off"), (2, "probes_on")]
    order = rounds.round_order(10)
    assert len(order) == 20 and [arm for _, arm in order] == ["probes_off", "probes_on"] * 10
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
    assert capsys.readouterr().out.splitlines() == ["1 probes_off", "1 probes_on", "2 probes_off", "2 probes_on"]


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
    sign-in round's values, `none` for any other; and the landing's view and count before the stage
    (the fourth field from the end): `none none` without a line, `none 0` otherwise."""
    fields = line.split(" ")
    landed = fields[3] if len(fields) > 3 else ""
    return " ".join([*fields[:12], CONTROLS_OK if landed == "signin" else NO_CONTROLS, *fields[12:-4],
                     *("none none" if landed == "none" else "none 0").split(), *fields[-4:]])


def with_noresult(line: str) -> str:
    """Give older fixtures the new fields without hiding malformed inputs to the existing schema."""
    fields = line.split(" ")
    view_fields = "unknown 0" if len(fields) > 3 and (fields[3] == "none" or fields[-1] == "0") else "none none"
    return " ".join([*fields[:-4], view_fields, *fields[-4:]])


def test_records_are_matched_whole():
    good = [
        f"1 1 probes_off signin workbench true cancel true true true workbench 1800000050 true 0 none {WINDOW} 1",
        f"2 1 probes_on workbench none {NO_STEPS} true 0 none {WINDOW} 1",
        # No way back: no screen class, and the second is `other`.
        f"3 1 probes_off signin other false none false false false none 1800000000 true 0 none {WINDOW} 1",
        f"4 2 probes_off none none {NO_STEPS} none none sign-in {WINDOW} 0",
    ]
    hostile = [
        f"5 1 probes_off signin workbench {STEPS_OK} true 0 none {WINDOW} 1 owner@example.com",
        f"5 1 probes_on https://x.avibe.bot none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 11 probes_off other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"31 1 probes_off other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 probes_on other none {NO_STEPS} true 0 none 1800000100 1800000000 1",
        f"5 1 probes_off other none {NO_STEPS} true 0 sign-in;rm {WINDOW} 0",
        f"5 1 probes_off \uff57orkbench none {NO_STEPS} true 0 none {WINDOW} 1",
        # The retired arms (path modes, tap delays, flushes) and arms outside the closed set.
        f"5 1 baseline other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 flush1 other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 automatic other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 webkit other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 0 other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 8 other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 probes_maybe other none {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 Probes_off other none {NO_STEPS} true 0 none {WINDOW} 1",
        # A second open after a first that did not land on sign-in, a bad second.
        f"5 1 probes_on workbench signin {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 probes_on signin https://x {STEPS_OK} true 0 none {WINDOW} 1",
        # The v2 record shape (no steps).
        f"5 1 probes_off signin workbench true 0 none {WINDOW} 1",
        # Steps without a sign-in landing, a sign-in landing without steps, half-filled steps, a
        # screen class with no way back and a way back with no screen class.
        f"5 1 probes_off workbench none {STEPS_OK} true 0 none {WINDOW} 1",
        f"5 1 probes_off signin other {NO_STEPS} true 0 none {WINDOW} 1",
        f"5 1 probes_off signin other false menu none true true signin 1800000050 true 0 none {WINDOW} 1",
        f"5 1 probes_off signin other false none false false false unknown 1800000050 true 0 none {WINDOW} 1",
        f"5 1 probes_off signin other true cancel true true true none 1800000050 true 0 none {WINDOW} 1",
        # The second open's start: missing after a sign-in landing, present without one, outside
        # the round's window.
        f"5 1 probes_off signin other false menu true true true signin none true 0 none {WINDOW} 1",
        f"5 1 probes_off workbench none none none none none none none 1800000050 true 0 none {WINDOW} 1",
        f"5 1 probes_off signin other false menu true true true signin 1799999999 true 0 none {WINDOW} 1",
        f"5 1 probes_off signin other false menu true true true signin 1800000101 true 0 none {WINDOW} 1",
        # The row's offline time: missing on a measured round, present on one with no line, outside
        # its closed form.
        f"5 1 probes_on workbench none {NO_STEPS} true none none {WINDOW} 1",
        f"5 1 probes_on none none {NO_STEPS} none 4 sign-in {WINDOW} 0",
        f"5 1 probes_on workbench none {NO_STEPS} true 1000 none {WINDOW} 1",
        f"5 1 probes_on workbench none {NO_STEPS} true -1 none {WINDOW} 1",
        f"5 1 probes_on workbench none {NO_STEPS} true \uff14 none {WINDOW} 1",
        f"5 1 probes_on workbench none {NO_STEPS} true 4s none {WINDOW} 1",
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
            hostile.append(f"5 1 probes_off signin other {' '.join(bad_steps)} true 0 none {WINDOW} 1")
    hostile = [with_controls(line) for line in hostile]
    # The page's controls: on a round not on sign-in, a value not read followed by one read (the
    # round reads them in order until its time runs out), a count outside 0..99, the v3 record (no
    # controls); and each position poisoned.
    signin = f"5 1 probes_off signin other {STEPS_OK}"
    hostile += [
        f"5 1 probes_on workbench none {NO_STEPS} {CONTROLS_OK} true 0 none 0 none {WINDOW} 1",
        f"5 1 probes_on workbench none {NO_STEPS} {NO_CONTROLS.replace('none', 'true', 1)} true 0 none 0 none {WINDOW} 1",
        f"{signin} {CONTROLS_OK.replace('true', 'none', 1)} true 0 none 0 none {WINDOW} 1",
        f"{signin} {' '.join([*CONTROLS_OK.split()[:5], 'none', *CONTROLS_OK.split()[6:]])} true 0 none 0 none {WINDOW} 1",
        f"{signin} {CONTROLS_OK.replace(' 12 ', ' 100 ')} true 0 none 0 none {WINDOW} 1",
        f"{signin} {CONTROLS_OK.replace(' 12 ', ' -1 ')} true 0 none 0 none {WINDOW} 1",
        f"{signin} true 0 none 0 none {WINDOW} 1",
    ]
    controls = CONTROLS_OK.split()
    for index, name in enumerate(rounds.CONTROLS):
        # A count where a boolean belongs and the other way round, `none` alone before a value read,
        # and the poison.
        for value in (*poison, "true" if name in rounds.COUNTS else "1", *(("none",) if index < 13 else ())):
            bad_controls = [*controls]
            bad_controls[index] = value
            hostile.append(f"{signin} {' '.join(bad_controls)} true 0 none 0 none {WINDOW} 1")
    good = [with_controls(line) for line in good]
    # On sign-in, the values the round read in time and `none` for the rest: none at all, the last
    # nine, or only the last one.
    late = [f"{signin} {NO_CONTROLS} true 0 none 0 none {WINDOW} 1",
            f"{signin} {' '.join([*controls[:5], *['none'] * 9])} true 0 none 0 none {WINDOW} 1",
            f"{signin} {' '.join([*controls[:13], 'none'])} true 0 none 0 none {WINDOW} 1"]
    records, bad = rounds.parse_records("\n".join(map(with_noresult, [*good, *late, *hostile])))
    six = tuple(NO_STEPS.split()[:6])
    assert [(r.seq, r.k, r.arm, r.landed, r.second, tuple(r.steps.values()), r.second_from, r.ok)
            for r in records] == [
        (1, 1, "probes_off", "signin", "workbench", ("true", "cancel", "true", "true", "true", "workbench"), 1800000050, True),
        (2, 1, "probes_on", "workbench", "none", six, None, True),
        (3, 1, "probes_off", "signin", "other", ("false", "none", "false", "false", "false", "none"), 1800000000, True),
        (4, 2, "probes_off", "none", "none", six, None, False),
        *[(5, 1, "probes_off", "signin", "other", ("false", "menu", "true", "true", "true", "signin"), 1800000050, True)] * 3,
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
    record = rounds.parse_records(with_noresult(
        f"1 1 probes_off signin other false none false false false none {began} {CONTROLS_OK} true 0 none 0 none "
        f"{began - 40} {began + 100} 1"
    ))[0]
    assert len(record) == 1
    rounds.report(record, 0, "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", tmp_path, tmp_path, began - 100, began + 200,
                  run=lambda command: "\n".join(poison))
    lines = capsys.readouterr().out.splitlines()
    why = [line for line in lines if line.startswith("[rounds] awaiting_log ")]
    assert len(why) == 1 and AWAITING_LOG_LINE.fullmatch(why[0]), why
    assert why[0].startswith(
        "[rounds] awaiting_log round=1 arm=probes_off log_window_s=40 app_log_lines_in_window=3 awaiting_keyword_lines=3 "
        "awaiting_keyword_after_cut=0 awaiting_template_miss=true signature=N4-N2-N2_N2:N2:N2.N3_A2_A5N4:N1A1N1A1_"
    )
    for line in lines:
        assert any(p.fullmatch(line) for p in LINE_PATTERNS), line
        public = _public(line)
        for token in (*POISON_TOKENS, "WebKit", "apple", "Runtime", "awaiting the user"):
            assert token not in public, (token, line)
    assert ("[rounds] arm=probes_off n=1 signin=1 workbench=0 other=0 late_route=0 networking_crash=0 legacy_crash=0 "
            "no_result=0 second_workbench=0 second_signin=0 second_other=1 first_load_direct=0 first_load_webkit=0 "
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


def _report_list(path: Path, *entries: Path) -> None:
    path.write_bytes(b"".join(os.fsencode(entry) + b"\0" for entry in entries))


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
    _report_list(names_dir / "before-1.txt", crash_dir / old)
    _report_list(names_dir / "after-1.txt", crash_dir / old, crash_dir / modern, crash_dir / legacy)
    _report_list(names_dir / "before-2.txt", crash_dir / old, crash_dir / modern, crash_dir / legacy)
    _report_list(names_dir / "after-2.txt", crash_dir / old, crash_dir / modern, crash_dir / legacy)
    (names_dir / "records.txt").write_text(
        "\n".join(map(with_noresult, [
            f"1 1 probes_off signin workbench true cancel true true true workbench {start + 30} {CONTROLS_OK} true 0 none 0 none "
            f"{start} {start + 150} 1",
            f"2 1 probes_on workbench none {NO_STEPS} {NO_CONTROLS} true 12 none 0 none {start + 160} {start + 300} 1",
            f"3 2 probes_off none none {NO_STEPS} {NO_CONTROLS} none none none none sign-in {start + 310} {start + 400} 0",
            "4 2 probes_on https://leak owner@example.com",
            # A first open that landed on `other`: the closed name of what the App showed and how many.
            f"5 3 probes_off other none {NO_STEPS} {NO_CONTROLS} true 3 open-timeout 2 none {start + 410} {start + 500} 1",
        ])) + "\n",
        encoding="utf-8",
    )
    # Round 1's marks and cookie file samples (newest mtime and count; poisoned lines are not read);
    # round 2's samples without marks; round 3 has neither.
    # The sign-in was first seen at start + 29, before the second open began (start + 30).
    (names_dir / "marks-1.txt").write_text(f"{start + 10} {start + 11} {start + 29}\n", encoding="utf-8")
    (names_dir / "cookie-1.txt").write_text("\n".join([
        f"{start + 9} none 0", f"{start + 10} none 0", f"{start + 12} {start + 11} 2",
        f"{start + 30} /Users/runner/Library/WebKit/WebsiteDataStore/0F3C9A2E-1B2C-4D5E-8F90-ABCDEF012345 1",
        f"{start + 35} {start + 11} owner@example.com", f"{start + 41} {start + 11} 2", "files 3 owner@example.com",
        "files 1", "files 1 2", "files /Users/runner 1",
    ]) + "\n", encoding="utf-8")
    (names_dir / "cookie-2.txt").write_text(f"{start + 170} {start + 171} 1\nfiles 0 1\n", encoding="utf-8")
    return crash_dir, names_dir, start


def test_new_reports_count_modern_and_other_names_apart(tmp_path):
    crash_dir, names_dir, start = _fixture(tmp_path)
    first = rounds.new_reports(names_dir, 1, crash_dir, start)
    assert (first.modern, first.legacy, first.offsets) == (1, 1, [30, 40])
    second = rounds.new_reports(names_dir, 2, crash_dir, start + 160)
    assert (second.modern, second.legacy, second.offsets) == (0, 0, [])
    assert rounds.new_reports(names_dir, 3, crash_dir, start) is None


EXPERIMENT = "2026-12-05 08:00:{s:02d}.300 Df Avibe[4321:1f2e] [bot.avibe.ios:CookieProbes] {message}"


def _networking(epoch: int, pid: int, message: str) -> str:
    return f"{rounds._local(epoch)}.123 Df com.apple.WebKit.Networking[{pid}:2a3b] [com.apple.WebKit:Process] {message}"


def _fake_log(start: int) -> callable:
    def run(command: list[str]) -> str:
        assert command[:4] == ["xcrun", "simctl", "spawn", "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"]
        if command[-1] == 'process == "com.apple.WebKit.Networking"':
            assert "--info" in command and "--debug" in command
            if command[command.index("--start") + 1] != rounds._local(start - 2):
                raise subprocess.CalledProcessError(1, command, "secret avibe_session=abc")
            # Round 1: one process through the sign-in, a second one after the row was seen online
            # (start + 10); a poisoned line and another process's do not count.
            return "\n".join([
                _networking(start + 5, 111, "NetworkProcess::initialize"),
                _networking(start + 20, 111, "NetworkSession::destroySession avibe_session=abc123 https://avibe.bot"),
                _networking(start + 24, 222, "NetworkConnectionToWebProcess::didClose owner@example.com"),
                # From when the sign-in was first seen (start + 29) and after the second open began
                # (start + 30): not the first open's.
                _networking(start + 29, 222, "Failed to get connection to /Users/runner/x"),
                _networking(start + 31, 444, "NetworkSession::destroySession after the Cancel"),
                "destroySession didClose Failed to get connection 0F3C9A2E-1B2C-4D5E-8F90-ABCDEF012345",
                _networking(start + 32, 333, "x").replace("com.apple.WebKit.Networking", "com.apple.WebKit.WebContent"),
            ])
        assert command[-2:] == ["--predicate", 'subsystem == "bot.avibe.ios"']
        if "--last" in command:
            return "\n".join([LATE.format(s=1, ms=3512), *POISON_LOG, LATE.format(s=9, ms=3499)])
        window_start = command[command.index("--start") + 1]
        if window_start == rounds._local(start - 2):
            # The first open's lines come first; the second open's (after the Cancel) do not count.
            return "\n".join([*POISON_LOG, OPEN.format(s=1, routed=1, webkit=0), LATE.format(s=1, ms=3512),
                              EXPERIMENT.format(s=2, message="Cookie probe: point=signin b_has_avibe_session=1 "
                                                              "b_has_sb_auth=1 cp_cookies=5"),
                              EXPERIMENT.format(s=2, message="Sign-in guard: verified=true repeated=false ms=41"),
                              EXPERIMENT.format(s=3, message="Cookie probe: point=tap b_has_avibe_session=1 "
                                                              "b_has_sb_auth=1 cp_cookies=5"),
                              EXPERIMENT.format(s=4, message="Cookie probe: point=before_first_load "
                                                              "b_has_avibe_session=0 b_has_sb_auth=0 cp_cookies=0"),
                              AWAIT.format(s=20, session="false"),
                              # A later, poisoned guard line: neither read nor printed.
                              f"{rounds._local(start + 27)}.500 Df Avibe[4321:1f2e] [bot.avibe.ios:SignInGuard] "
                              "Sign-in guard: verified=false repeated=false ms=1 avibe_session=abc123",
                              OPEN.format(s=40, routed=0, webkit=0),
                              AWAIT.format(s=59, session="true")])
        if window_start == rounds._local(start + 160 - 2):
            return "\n".join([POISON_LOG[1], OPEN.format(s=9, routed=0, webkit=1),
                              EXPERIMENT.format(s=9, message="Sign-in guard: verified=false repeated=true ms=7"),
                              EXPERIMENT.format(s=9, message="Cookie probe: point=signin b_has_avibe_session=1 "
                                                              "b_has_sb_auth=0 cp_cookies=6 avibe_session=abc123")])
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
        public = _public(line)
        for token in POISON_TOKENS:
            assert token not in public, (token, line)
        assert "Networking" not in line and ".ips" not in line and ".crash" not in line
    assert lines[0] == (
        f"[rounds] round=1 arm=probes_off row_online_after=0 landed=signin other_view=none other_view_count=0 second=workbench cancel_found=true back_via=cancel "
        f"back_at_list=true row_found=true row_tapped=true second_class=workbench "
        f"path_first_load=direct mode_seen=automatic "
        f"late_route=true ms=3512 networking_crash_new=1 legacy_new=1 "
        f"crash_offsets=30;40 fresh=true test=passed stage=none start={start} end={start + 150}"
    )
    assert lines[1] == ("[rounds] awaiting round=1 arm=probes_off awaiting_line=present store_current=true "
                        "b_has_avibe_session=false b_has_sb_auth=true route_writes=1 late_route=false")
    # The page's controls as the round recorded them, and why an awaiting line would be missing:
    # every App line of the window is before the cut (the second open began 30 s in), and the
    # awaiting lines and their stamped lookalikes (not the other subsystem's; an unstamped line is
    # on neither side of the cut) are counted, never printed.
    assert lines[2] == (
        "[rounds] controls round=1 arm=probes_off banner=true banner_button=true cancel_any=true cancel_in_web=false "
        "instance_options=false refresh_instances=false back_button=false keyboard=false webview_count=1 "
        "signin_web_buttons=12 signin_web_statics=30 onboarding_welcome=false app_list=false web_login=true"
    )
    assert lines[3] == (
        "[rounds] awaiting_log round=1 arm=probes_off log_window_s=30 app_log_lines_in_window=21 "
        "awaiting_keyword_lines=6 awaiting_keyword_after_cut=0 awaiting_template_miss=false signature=none"
    )
    assert lines[4] == "[rounds] shape round=1 arm=probes_off keyword_lines=6 template_matches=1"
    # The first open's probe lines and its first guard line, Networking's two processes (a restart
    # after the row was seen online) and the cookie files' newest mtime and count at the three marks;
    # never a log text or a path.
    assert lines[5] == (
        "[rounds] cookies round=1 arm=probes_off probe_signin=1:1:5 probe_tap=1:1:5 probe_first_load=0:0:0 "
        "sign_in_guard=true:false:41 networking_pids=2 networking_restart=true "
        "destroy_session=1 did_close=1 failed_connection=0 cookie_file_mtime_offsets=none;11;11 "
        "webkit_cookie_file_counts=0;2;2 webkit_cookie_files=1 other_cookie_files=2"
    )
    assert lines[6] == "[rounds] crashes round=1 arm=probes_off crash_kinds=webkit-networking"
    assert ("[rounds] cookies round=1 arm=probes_on probe_signin=none probe_tap=none probe_first_load=none "
            "sign_in_guard=false:true:7 networking_pids=unknown "
            "networking_restart=unknown destroy_session=unknown did_close=unknown failed_connection=unknown "
            "cookie_file_mtime_offsets=unknown webkit_cookie_file_counts=unknown webkit_cookie_files=0 "
            "other_cookie_files=1") in lines
    assert ("[rounds] cookies round=2 arm=probes_off probe_signin=unknown probe_tap=unknown probe_first_load=unknown "
            "sign_in_guard=unknown networking_pids=unknown "
            "networking_restart=unknown destroy_session=unknown did_close=unknown failed_connection=unknown "
            "cookie_file_mtime_offsets=unknown webkit_cookie_file_counts=unknown webkit_cookie_files=unknown "
            "other_cookie_files=unknown") in lines
    assert ("[rounds] awaiting round=1 arm=probes_on awaiting_line=absent store_current=none b_has_avibe_session=none "
            "b_has_sb_auth=none route_writes=none late_route=none") in lines
    assert ("[rounds] awaiting round=2 arm=probes_off awaiting_line=unknown store_current=none "
            "b_has_avibe_session=none b_has_sb_auth=none route_writes=none late_route=none") in lines
    # The steps are printed only after a first open that landed on sign-in.
    assert lines[7] == ("[rounds] noresult round=1 arm=probes_off noresult_view=none noresult_view_count=none "
                        "noresult_app_log=none noresult_app_log_lines=none")
    assert lines[8].startswith("[rounds] round=1 arm=probes_on row_online_after=12 landed=workbench other_view=none other_view_count=0 second=none "
                               "path_first_load=webkit "
                               "mode_seen=webkit late_route=false ms=none "
                               "networking_crash_new=0 legacy_new=0 crash_offsets=none")
    assert "[rounds] shape round=2 arm=probes_off unified log unavailable" in lines
    # A first open that landed on `other` prints the closed name of what the App showed, and how many.
    assert any(line.startswith("[rounds] round=3 arm=probes_off row_online_after=3 landed=other other_view=open-timeout "
                               "other_view_count=2 second=none ") for line in lines)
    assert any(line.startswith("[rounds] round=2 arm=probes_off row_online_after=none landed=none other_view=none other_view_count=none second=none "
                               "path_first_load=unknown "
                               "mode_seen=unknown late_route=unknown ms=none networking_crash_new=unknown")
               and "test=failed stage=sign-in" in line for line in lines)
    assert sum("cancel_found=" in line for line in lines) == 1
    assert sum(line.startswith("[rounds] controls ") for line in lines) == 1
    assert sum(line.startswith("[rounds] awaiting_log ") for line in lines) == 1
    assert "[rounds] shape job keyword_lines=7 template_matches=2" in lines
    summaries = [line for line in lines if SUMMARY_LINE.fullmatch(line)]
    assert summaries == [
        "[rounds] arm=probes_off n=2 signin=1 workbench=0 other=1 late_route=1 networking_crash=1 legacy_crash=0 no_result=1 "
        "second_workbench=1 second_signin=0 second_other=0 first_load_direct=1 first_load_webkit=0 "
        "awaiting_cookie_false=1 awaiting_cookie_true=0 awaiting_absent=0",
        "[rounds] arm=probes_on n=1 signin=0 workbench=1 other=0 late_route=0 networking_crash=0 legacy_crash=0 no_result=0 "
        "second_workbench=0 second_signin=0 second_other=0 first_load_direct=0 first_load_webkit=1 "
        "awaiting_cookie_false=0 awaiting_cookie_true=0 awaiting_absent=0",
    ]
    # The guard's milliseconds, verdicts and repeats per arm, and the target: at most one sign-in
    # landing in eight rounds (one in one is not).
    assert [line for line in lines if COOKIES_SUMMARY.fullmatch(line)] == [
        "[rounds] cookies arm=probes_off n=2 signin=1 workbench=0 guard_ms_median=41 guard_ms_worst=41 "
        "guard_verified=1 guard_failed=0 guard_repeated=0 guard_none=0 probe_signin_cookie_true=1 "
        "probe_tap_cookie_true=1 probe_before_first_load_cookie_true=0 networking_restart=1 met=false",
        "[rounds] cookies arm=probes_on n=1 signin=0 workbench=1 guard_ms_median=7 guard_ms_worst=7 "
        "guard_verified=0 guard_failed=1 guard_repeated=1 guard_none=0 probe_signin_cookie_true=0 "
        "probe_tap_cookie_true=0 probe_before_first_load_cookie_true=0 networking_restart=0 met=true",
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
        "[rounds] awaiting_log round=1 arm=probes_off log_window_s=30 unified log unavailable",
        "[rounds] shape round=1 arm=probes_off unified log unavailable",
        "[rounds] shape round=1 arm=probes_on unified log unavailable",
        "[rounds] shape round=2 arm=probes_off unified log unavailable",
        "[rounds] shape round=3 arm=probes_off unified log unavailable",
        "[rounds] shape job unified log unavailable",
    ]
    assert "avibe_session" not in "\n".join(_public(line) for line in lines)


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
    (temp / "first-open-rounds-plan.txt").write_text(
        "1 probes_off\n1 probes_on\n2 probes_off\n2 probes_on\n3 probes_off\n3 probes_on\n4 probes_off\n4 probes_on\n",
        encoding="utf-8")
    _executable(bin_dir / "xcrun", "exit 0\n")
    # A stub test run: round 1/off lands on sign-in and its second open, back by Cancel, on the
    # workbench; 1/on prints steps with a poisoned value (the line does not count); 2/off lands on
    # sign-in with no way back and read only part of its controls in time; 2/on prints another
    # round's line; 3/off lands on the workbench; 3/on prints a poisoned control (the line does not
    # count); 4/off emits a landing but fails in teardown, the second failure in a row, so 4/on never runs.
    # 2/on prints a valid no-result view; 1/on and 3/on print poisoned observations. An
    # observation on 3/off is ignored because the test passed, and 4/off has none; a failure
    # after its landing line cannot supply a fresh view. Each
    # echoes a credential-like line that must never reach a record. Round 1/off prints its marks,
    # 2/off poisoned marks, 3/off another round's marks.
    reach = ("banner=false banner_button=true cancel_any=true cancel_in_web=false instance_options=false "
             "refresh_instances=false back_button=false keyboard=false webview_count=1 signin_web_buttons=9 "
             "signin_web_statics=21 onboarding_welcome=false app_list=false web_login=true")
    _executable(bin_dir / "xcodebuild", f"REACH='{reach}'\n" + r'''
cat > /dev/null
echo "Type 'owner@example.com' into TextField"
case "$TEST_RUNNER_ROUND_INDEX $TEST_RUNNER_ROUND_ARM" in
  "1 probes_off") echo "2026-12-05 08:00:00.000 [rounds] round=1 arm=probes_off first=signin second=workbench fresh=true row_online_after=0 other_view=none other_view_count=0 cancel_found=true back_via=cancel back_at_list=true row_found=true row_tapped=true second_class=workbench second_from=$(date +%s) $REACH"; echo "[rounds] marks round=1 arm=probes_off list_at=1800000010 tap_at=1800000011 landed_at=1800000040";;
  "1 probes_on") echo "[rounds] round=1 arm=probes_on first=signin second=other fresh=true row_online_after=2 other_view=none other_view_count=0 cancel_found=false back_via=menu back_at_list=true row_found=true row_tapped=false second_class=owner@example.com second_from=$(date +%s) $REACH"; echo "[rounds] noresult round=1 arm=probes_on noresult_view=owner@example.com noresult_view_count=1";;
  "2 probes_off") echo "[rounds] round=2 arm=probes_off first=signin second=other fresh=true row_online_after=11 other_view=none other_view_count=0 cancel_found=false back_via=none back_at_list=false row_found=false row_tapped=false second_class=none second_from=$(date +%s) ${REACH/app_list=false web_login=true/app_list=none web_login=none}"; echo "[rounds] marks round=2 arm=probes_off list_at=/Users/runner tap_at=1800000011 landed_at=1800000040";;
  "2 probes_on") echo "[rounds] round=9 arm=probes_on first=workbench second=none fresh=true row_online_after=0 other_view=none other_view_count=0"; echo "[rounds] noresult round=2 arm=probes_on noresult_view=instance-list noresult_view_count=2";;
  "3 probes_off") echo "[rounds] round=3 arm=probes_off first=other second=none fresh=true row_online_after=0 other_view=loading other_view_count=3"; echo "[rounds] noresult round=3 arm=probes_off noresult_view=loading noresult_view_count=3"; echo "[rounds] marks round=4 arm=probes_off list_at=1800000010 tap_at=1800000011 landed_at=1800000040";;
  "3 probes_on") echo "[rounds] round=3 arm=probes_on first=signin second=other fresh=true row_online_after=0 other_view=none other_view_count=0 cancel_found=false back_via=none back_at_list=false row_found=false row_tapped=false second_class=none second_from=$(date +%s) ${REACH/web_login=true/web_login=owner@example.com}"; echo "[rounds] noresult round=3 arm=probes_on noresult_view=loading noresult_view_count=10"; echo "[rounds] noresult round=3 arm=probes_on noresult_view=loading noresult_view_count=2 owner@example.com";;
  "4 probes_off") echo "[rounds] round=4 arm=probes_off first=workbench second=none fresh=true row_online_after=7 other_view=none other_view_count=0"; echo "[rounds] noresult round=4 arm=probes_off noresult_view=workbench noresult_view_count=1"; echo "error: -[AvibeRealGateUITests.FirstOpenRoundUITests testOneRound] : failed - App termination failed"; exit 65;;
  *) echo "[rounds] round=4 arm=probes_on first=workbench second=none fresh=true row_online_after=0 other_view=none other_view_count=0";;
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
    assert [r.row_online_after for r in records] == ["0", "none", "11", "none", "0", "none", "7"]
    # The landing's closed view and count: `none 0` for a first open that was not `other`, the round's
    # own for `other` (here the one stub round that landed there), `none none` for no line.
    assert [(r.other_view, r.other_view_count) for r in records] == [
        ("none", "0"), ("none", "none"), ("none", "0"), ("none", "none"), ("loading", "3"), ("none", "none"),
        ("none", "0")]
    assert [(r.noresult_view, r.noresult_view_count) for r in records] == [
        ("none", "none"), ("unknown", "0"), ("none", "none"), ("instance-list", "2"), ("none", "none"),
        ("unknown", "0"), ("unknown", "0")]
    reached = tuple(value.split("=", 1)[1] for value in reach.split())
    assert [tuple(r.controls.values()) for r in records] == [
        reached, tuple(["none"] * 14), (*reached[:12], "none", "none"), *[tuple(["none"] * 14)] * 4]
    assert [(r.seq, r.k, r.arm, r.landed, r.second, " ".join(r.steps.values()), r.fresh, r.stage, r.ok)
            for r in records] == [
        (1, 1, "probes_off", "signin", "workbench", "true cancel true true true workbench", "true", "none", True),
        # A poisoned step: the line is not read at all.
        (2, 1, "probes_on", "none", "none", SIX_NONE, "none", "none", False),
        (3, 2, "probes_off", "signin", "other", "false none false false false none", "true", "none", True),
        # A line naming another round is not this round's.
        (4, 2, "probes_on", "none", "none", SIX_NONE, "none", "none", False),
        (5, 3, "probes_off", "other", "none", SIX_NONE, "true", "none", True),
        # A poisoned control: the line is not read at all.
        (6, 3, "probes_on", "none", "none", SIX_NONE, "none", "none", False),
        (7, 4, "probes_off", "workbench", "none", SIX_NONE, "true", "other", False),
    ]
    for seq in range(1, 8):
        assert (temp / f"first-open-rounds/before-{seq}.txt").is_file()
        assert (temp / f"first-open-rounds/after-{seq}.txt").is_file()
        # The cookie files' samples (no data container from the stub: no file) end with their count.
        samples = (temp / f"first-open-rounds/cookie-{seq}.txt").read_text(encoding="utf-8").splitlines()
        assert samples[-1] == "files 0 0" and all(re.fullmatch(r"[0-9]{9,11} none 0", line) for line in samples[:-1])
    # Only round 1's own marks were recorded.
    names = temp / "first-open-rounds"
    assert sorted(path.name for path in names.glob("marks-*.txt")) == ["marks-1.txt"]
    assert (names / "marks-1.txt").read_text(encoding="utf-8") == "1800000010 1800000011 1800000040\n"
    assert rounds.round_marks(names, 1) == (1800000010, 1800000011, 1800000040)
    assert not (temp / "raw-round.log").exists() and not (temp / "FirstOpenRound.xcresult").exists()


def test_wedged_round_is_bounded_and_its_failure_is_recorded(tmp_path, capsys):
    temp, home, bin_dir = (tmp_path / name for name in ("runner-temp", "home", "bin"))
    crash_dir = home / "Library/Logs/DiagnosticReports"
    for directory in (temp, crash_dir, bin_dir):
        directory.mkdir(parents=True)
    (temp / "first-open-rounds-plan.txt").write_text("1 probes_off\n1 probes_on\n", encoding="utf-8")
    _executable(bin_dir / "xcrun", "exit 0\n")
    # The first invocation reports a Stage 3 failure and wedges before the view is emitted. It
    # leaves a crash basename with a newline before an otherwise modern-looking suffix. The second
    # invocation must still run. All raw data remains off stdout/stderr.
    _executable(bin_dir / "xcodebuild", r'''
case "$TEST_RUNNER_ROUND_ARM" in
  probes_off)
    touch "$HOME/Library/Logs/DiagnosticReports/"$'owner@example.com\033[31m\nWebKit.Networking-2026-12-06-210002.ips'
    mkdir "$RUNNER_TEMP/FirstOpenRound.xcresult"
    echo "error: testOneRound : failed - Stage 3 (open-instance): owner@example.com"
    sleep 20
    ;;
  probes_on)
    echo "[rounds] round=1 arm=probes_on first=workbench second=none fresh=true row_online_after=0 other_view=none other_view_count=0"
    ;;
esac
''')
    run = (_step("Run the rounds")["run"].replace("/usr/bin/xcodebuild", "xcodebuild")
           .replace("round_timeout=540", "round_timeout=2").replace("sleep 5", ":"))
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home), "RUNNER_TEMP": str(temp),
           "SIMULATOR_ID": "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
           "TEST_RUNNER_GATE_EMAIL": "owner@example.com", "TEST_RUNNER_GATE_PASSWORD": "pw"}
    done = subprocess.run(["bash", "-c", run], env=env, capture_output=True, text=True, cwd=tmp_path, timeout=12)
    assert done.returncode == 1 and not done.stderr
    assert done.stdout == "::error::1 round(s) could not measure (see the report step).\n"
    names = temp / "first-open-rounds"
    records, bad = rounds.parse_records((names / "records.txt").read_text(encoding="utf-8"))
    assert bad == 0
    assert [(r.arm, r.ok, r.stage, r.noresult_view, r.noresult_view_count) for r in records] == [
        ("probes_off", False, "open-instance", "unknown", "0"), ("probes_on", True, "none", "none", "none")]
    assert not (temp / "raw-round.log").exists() and not (temp / "FirstOpenRound.xcresult").exists()
    assert len((names / "after-1.txt").read_bytes().split(b"\0")) == 2  # exactly one name
    assert (recreated := rounds.new_reports(names, 1, crash_dir, records[0].start)) is not None
    assert recreated.kinds == ["webkit-networking-legacy-name"]
    assert (recreated.modern, recreated.legacy, len(recreated.offsets)) == (0, 1, 1)
    rounds.report(records, bad, env["SIMULATOR_ID"], crash_dir, names, records[0].start - 10, records[1].end + 20,
                  run=lambda command: "")
    public = capsys.readouterr().out
    assert "[rounds] crashes round=1 arm=probes_off crash_kinds=webkit-networking-legacy-name\n" in public
    assert "owner@example.com" not in public and "210002.ips" not in public and "\x1b" not in public


def test_the_round_test_prints_the_line_the_step_reads():
    test = ROUND_TEST.read_text(encoding="utf-8")
    # The printed bytes, whatever the interpolated names.
    hole = r"\\\([^\n]*?\)"
    assert len(re.findall(rf'"\[rounds\] round={hole} arm={hole} first={hole} second={hole} fresh={hole} row_online_after={hole} '
                          rf'other_view={hole} other_view_count={hole}"',
                          test)) == 1
    assert len(re.findall(rf'" cancel_found={hole} back_via={hole} back_at_list={hole} row_found={hole} '
                          rf'row_tapped={hole} second_class={hole} second_from={hole}"', test)) == 1
    assert test.count("print(") == 2
    assert re.search(rf'"\[rounds\] noresult round={hole} arm={hole} noresult_view={hole} noresult_view_count={hole}"', test)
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
    # The marks line, appended to the same print: epoch seconds only.
    assert len(re.findall(rf'"\\n\[rounds\] marks round={hole} arm={hole} list_at={hole} tap_at={hole} '
                          rf'landed_at={hole}"', test)) == 1
    # The way back from the sign-in banner is a Cancel button found inside the banner element.
    assert re.search(r'\["runtime-open-awaiting-user"\]\.firstMatch\n\s+let \w+ = \w+\.buttons\["Cancel"\]', test)
    run = _step("Run the rounds")["run"]
    assert '"\\[rounds\\] round=$k arm=$arm $fields"' in run
    assert ('"\\[rounds\\] marks round=$k arm=$arm list_at=[0-9]{9,11} tap_at=[0-9]{9,11} landed_at=[0-9]{9,11}$"'
            in run)
    assert 'TEST_RUNNER_ROUND_INDEX="$k" TEST_RUNNER_ROUND_ARM="$arm"' in run
    assert ("fields='first=(workbench|signin|other) second=(workbench|signin|other|none) fresh=(true|false) "
            "row_online_after=([0-9]{1,3}) other_view=('\"$views\"'|none) other_view_count=([0-9])"
            "( cancel_found=(true|false) back_via=(cancel|menu|none) back_at_list=(true|false) row_found=(true|false) "
            "row_tapped=(true|false) second_class=(workbench|signin|instance-list|consent|error|unknown|none) "
            "second_from=([0-9]{9,11}) "
            + " ".join(f"{name}=([0-9]{{1,2}}|none)" if name in rounds.COUNTS else f"{name}=(true|false|none)"
                       for name in rounds.CONTROLS)
            + ")?$'") in run
    assert 'controls="${BASH_REMATCH[*]:15:14}"' in run
    assert ('echo "$seq $k $arm $landed $second $steps $controls $fresh $online_after $other_view $other_view_count '
            '$noresult_view $noresult_view_count $stage $start $end $ok"') in run
    assert "-only-testing:AvibeRealGateUITests/FirstOpenRoundUITests/testOneRound" in run


def _other_view_source(test: str) -> str:
    """The Swift function that reads the landing, found by its public tokens (the first one's read to
    the next declaration or doc comment at the type's indent), not by any private name."""
    lines = test.splitlines()
    first = next(i for i, line in enumerate(lines) if re.match(r'\s+\("system-alert", \{', line))
    start = next(i for i in range(first, -1, -1) if re.match(r"\s+(private |static |fileprivate )*func ", lines[i]))
    end = next(i for i in range(first, len(lines)) if re.match(r"    (///|(private |static )*func )", lines[i]))
    return "\n".join(lines[start:end])


def test_a_landing_on_other_is_named_from_the_apps_own_identifiers_and_nothing_else():
    test = ROUND_TEST.read_text(encoding="utf-8")
    views = list(rounds.OTHER_VIEWS[:-1])
    # One closed list, in one order: the round test's (the array literal that opens with the first
    # token), the read's, the script's (`none` is the absence of a name) and the workflow's step.
    listed = re.search(r'\[\s*("system-alert"[^\]]*)\]', test)
    assert listed and re.findall(r'"([a-z-]+)"', listed.group(1)) == views
    body = _other_view_source(test)
    assert re.findall(r'^\s+\("([a-z-]+)", \{', body, re.M) == views
    assert len(views) == len(set(views)) and "none" not in views
    run = _step("Run the rounds")["run"]
    assert "views='" + "|".join(views) + "'" in run
    assert 'noresult_fields="noresult_view=($views|unknown) noresult_view_count=([0-9])$"' in run
    # Only existence queries and state: nothing is tapped, typed, printed, attached or read as text.
    for forbidden in (".tap()", ".label", ".value", "typeText", "print(", "screenshot", "attach", "XCTAttachment",
                      "XCUIScreen", "debugDescription", "swipe"):
        assert forbidden not in body, forbidden
    # Every identifier it asks for is one the App itself sets, so a token cannot name a view the App
    # does not have.
    asked = set(re.findall(r'\w+\("([^"]+)"\)', body)) - set(views)
    assert asked == {"health.allow", "listener-recovery-failure", "runtime-open-timeout-notice", "runtime-open-slow",
                     "runtime-cached-offline", "runtime-cached-timeout", "runtime-open-progress",
                     "listener-recovery-progress", "held-retry-progress", "runtime-skeleton"}
    app = "\n".join(path.read_text(encoding="utf-8") for path in sorted(APP_SOURCES.glob("*.swift")))
    for identifier in asked:
        assert f'.accessibilityIdentifier("{identifier}")' in app, identifier
    # Read only for a first open that landed on `other`, before the sign-in page's controls are read.
    other = re.search(r"first == \.other \? \w+\(in: \w+\) : \w+\(\)", test)
    signin = re.search(r"first == \.signin \? \w+\(in: \w+\) : nil", test)
    assert other and signin and other.start() < signin.start()
    # The no-result reader also uses that exact function, before terminating the App.
    teardown = test[test.index("override func tearDown()") : test.index("/// Set by the expected-failure matcher")]
    assert re.search(r"otherView\(in: \$0, requireComplete: true\)", teardown)
    assert teardown.index("noresult_view=") < teardown.index(".terminate()")
    assert "capturesScreenshots: Bool { false }" in test


def test_the_landing_view_is_a_closed_name_that_agrees_with_its_count():
    def record(landed: str, view: str, count: str, second: str = "none", steps: str = NO_STEPS,
               controls: str = NO_CONTROLS, online: str = "0") -> str:
        return (f"1 1 probes_on {landed} {second} {steps} {controls} true {online} {view} {count} none "
                f"{WINDOW} 1")

    good = [
        record("other", "loading", "3"), record("other", "none", "0"), record("other", "no-webview", "1"),
        record("other", "open-timeout", "9"), record("workbench", "none", "0"),
        record("signin", "none", "0", "workbench", STEPS_OK.replace("1800000050", "1800000050"), CONTROLS_OK),
        f"2 1 probes_on none none {NO_STEPS} {NO_CONTROLS} none none none none sign-in {WINDOW} 0",
    ]
    assert [r.other_view for r in rounds.parse_records("\n".join(map(with_noresult, good)))[0]] == [
        "loading", "none", "no-webview", "open-timeout", "none", "none", "none"]
    poison = ("owner@example.com", "https://x.avibe.bot", "Loading", "\uff4coading", "loading;rm", "-1", "", "workbench-x",
              "sign-in", "instance_list", "TRUE", "true")
    bad = []
    for value in poison:
        bad.append(record("other", value, "1"))
        bad.append(record("other", "loading", value))
    bad += [
        # A name with no count, a count with no name, and a count outside 0..9.
        record("other", "loading", "0"), record("other", "none", "1"), record("other", "loading", "10"),
        record("other", "loading", "none"), record("other", "none", "none"),
        # A view named for a first open that was not `other`, or a count other than 0 for it.
        record("workbench", "loading", "1"), record("workbench", "none", "1"),
        record("signin", "consent", "1", "workbench", STEPS_OK, CONTROLS_OK),
        record("signin", "none", "none", "workbench", STEPS_OK, CONTROLS_OK),
        # A line with no first open carries neither.
        f"2 1 probes_on none none {NO_STEPS} {NO_CONTROLS} none none loading 1 sign-in {WINDOW} 0",
        f"2 1 probes_on none none {NO_STEPS} {NO_CONTROLS} none none none 0 sign-in {WINDOW} 0",
        # The v4 record (no view fields).
        f"1 1 probes_on other none {NO_STEPS} {NO_CONTROLS} true 0 none {WINDOW} 1",
    ]
    records, unmatched = rounds.parse_records("\n".join(map(with_noresult, bad)))
    assert records == [] and unmatched == len(bad)


def test_noresult_record_requires_a_closed_view_and_a_consistent_count():
    failed = f"5 3 probes_off none none {NO_STEPS} {NO_CONTROLS} none none none none"
    landed = f"6 3 probes_on workbench none {NO_STEPS} {NO_CONTROLS} true 0 none 0"
    good = [f"{failed} instance-list 9 open-instance {WINDOW} 0",
            f"{failed} unknown 0 other {WINDOW} 0",
            f"{landed} unknown 0 other {WINDOW} 0",  # failure after the landing line
            f"{landed} none none none {WINDOW} 1"]
    records, bad = rounds.parse_records("\n".join(good))
    assert bad == 0
    assert [(r.no_result, r.noresult_view, r.noresult_view_count) for r in records] == [
        (True, "instance-list", "9"), (True, "unknown", "0"), (True, "unknown", "0"), (False, "none", "none")]
    poison = ("owner@example.com", "https://x.avibe.bot", "instance-list;owner", "Loading", "\uff19", "10", "-1", "")
    hostile = [f"{failed} {pair} open-instance {WINDOW} 0" for pair in
               (*[f"{v} 1" for v in poison], *[f"loading {v}" for v in poison], "unknown 1", "loading 0", "none none")]
    hostile.append(f"{landed} loading 1 none {WINDOW} 1")
    hostile.append(f"{landed} loading 1 other {WINDOW} 0")
    assert rounds.parse_records("\n".join(hostile)) == ([], len(hostile))


def test_noresult_app_counts_only_complete_markers_and_clamps_entries():
    start, end = 1_800_000_000, 1_800_000_100

    def signpost(message: str, at: int = start, category: str = "ColdStart") -> str:
        # Compact OSSignposter format, including the metadata before the event name.
        return _app_line(at, message, f"bot.avibe.ios:{category}").replace(" Df ", " Sp ")

    stage = "[spid excl, process, event] runtime open stage: "
    guard = "Sign-in guard: verified=true repeated=false ms=48"
    awaiting = ("Runtime open: awaiting the user: store_current=true b_has_avibe_session=false "
                "b_has_sb_auth=true route_writes_during_open=1 late_route=false")
    lines = [
        "Timestamp               Ty Process[PID:TID]", "unified log continuation",
        _app_line(start - 1, awaiting), _app_line(end + 1, awaiting),
        _app_line(start, awaiting, "com.apple.WebKit:RuntimeOpen"),
        _app_line(start, awaiting), _app_line(end, guard, "bot.avibe.ios:SignInGuard"),
        _app_line(end, guard + " owner@example.com", "bot.avibe.ios:SignInGuard"),
        _app_line(end, guard),  # valid shape, wrong category
        _app_line(start, "Direct path: debug open route_before_first_load=1 webkit_mode=0", "bot.avibe.ios:DirectPath"),
        _app_line(start, "Direct path: the first bind was confirmed after the first load, 780 ms after it started",
                  "bot.avibe.ios:DirectPath"),
        signpost(stage + "loadingPage", end), signpost(stage + "failed"),
        signpost(stage + "loadingPage /Users/runner"), signpost(stage + "unknown"),
        signpost(stage + "loadingPage", category="RuntimeOpen"), _app_line(start, stage + "loadingPage", "bot.avibe.ios:ColdStart"),
        signpost("[spid 0x55, process, end] runtime open stage: loadingPage"),
    ]
    marked = {"awaiting-user": 1, "sign-in-guard": 1, "direct-open": 1, "direct-late-route": 1,
              "open-loading-page": 1, "open-failed": 1}
    marker_text, count = rounds.noresult_app_log("\n".join(lines), start, end)
    assert marker_text == ";".join(f"{token}:{marked.get(token, 0)}" for token in LOG_MARKERS)
    assert count == 13
    more = [signpost(stage + "preparingRoute")] * 110
    marker_text, count = rounds.noresult_app_log("\n".join([*lines, *more]), start, end)
    assert "open-preparing-route:9;open-connecting:0" in marker_text and count == 99


def test_replay_run_47803719181_probes_off_round_3(tmp_path, capsys):
    # The public record has no landing or view observation. It retains stage=open-instance,
    # one Networking pid (no restart), and the timestamps, but not the raw App log. Replay the
    # known data without guessing what the missing App/runner evidence was.
    start, end = 1_796_642_356, 1_796_642_549
    row = f"5 3 probes_off none none {NO_STEPS} {NO_CONTROLS} none none none none unknown 0 open-instance {start} {end} 0"
    records, bad = rounds.parse_records(row)
    assert len(records) == 1 and bad == 0

    def run(command):
        if command[-1] == 'process == "com.apple.WebKit.Networking"':
            return _networking(start + 5, 87654321, "avibe_session=abc")
        if "--start" in command:
            assert "--signpost" in command
            raise subprocess.CalledProcessError(1, command, "owner@example.com")
        return ""

    rounds.report(records, bad, "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", tmp_path, tmp_path, start - 100, end + 200, run)
    lines = capsys.readouterr().out.splitlines()
    assert all(any(p.fullmatch(line) for p in LINE_PATTERNS) for line in lines)
    assert "test=failed stage=open-instance start=1796642356 end=1796642549" in lines[0]
    assert ("[rounds] noresult round=3 arm=probes_off noresult_view=unknown noresult_view_count=0 "
            "noresult_app_log=unknown noresult_app_log_lines=unknown") in lines
    assert any(line.startswith("[rounds] cookies round=3 arm=probes_off ") and
               "networking_pids=1 networking_restart=false" in line for line in lines)
    summary = next(line for line in lines if line.startswith("[rounds] noresult arm=probes_off "))
    assert "by_stage=none:0;config:0;sign-in:0;open-instance:1;other:0" in summary and summary.endswith(";unknown:1")
    assert "87654321" not in "\n".join(lines) and "owner@example.com" not in "\n".join(lines)


def test_failed_round_with_a_landing_line_still_reports_noresult(tmp_path, capsys):
    start, end = 1_800_000_000, 1_800_000_100
    row = (f"1 1 probes_off workbench none {NO_STEPS} {NO_CONTROLS} true 0 none 0 "
           f"unknown 0 other {start} {end} 0")
    records, bad = rounds.parse_records(row)
    assert len(records) == 1 and bad == 0

    def run(command):
        if command[-1] == 'subsystem == "bot.avibe.ios"' and "--start" in command:
            assert "--signpost" in command
            return _app_line(start + 4, "Sign-in guard: verified=true repeated=false ms=7462", "bot.avibe.ios:SignInGuard")
        return ""

    rounds.report(records, bad, "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", tmp_path, tmp_path, start - 100, end + 200, run)
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("[rounds] arm=probes_off n=0 signin=0 workbench=0 other=0 ") and "no_result=1 " in line
               for line in lines)
    log_counts = ";".join(f"{token}:{int(token == 'sign-in-guard')}" for token in LOG_MARKERS)
    assert ("[rounds] noresult round=1 arm=probes_off noresult_view=unknown noresult_view_count=0 "
            f"noresult_app_log={log_counts} noresult_app_log_lines=1") in lines
    summary = next(line for line in lines if line.startswith("[rounds] noresult arm=probes_off "))
    assert "by_stage=none:0;config:0;sign-in:0;open-instance:0;other:1" in summary
    assert ";instance-list:0;" in summary and summary.endswith(";unknown:1")


@pytest.mark.parametrize("name,kind", [
    ("Avibe-2026-12-06-210000.ips", "avibe-app"),
    ("Avibe_2026-12-06-210000_runner.crash", "avibe-app"),
    ("Avibe.ips", "avibe-app"),
    ("AvibeRealGateUITests-Runner-2026-12-06-210000.ips", "xctest-runner"),
    ("xctest-2026-12-06-210000.ips", "xctest-runner"),
    ("xctrunner-2026-12-06-210000.ips", "xctest-runner"),
    ("testmanagerd-2026-12-06-210000.ips", "xctest-runner"),
    ("com.apple.WebKit.Networking-2026-12-06-210000.ips", "webkit-networking"),
    ("WebKit.Networking_2026-12-06-210000_runner.crash", "webkit-networking"),
    ("com.apple.WebKit.WebContent-2026-12-06-210000.ips", "webkit-webcontent"),
    ("com.apple.WebKit.WebContent.Development-2026-12-06-210000.ips", "webkit-webcontent"),
    ("com.apple.WebKit.GPU-2026-12-06-210000.ips", "webkit-gpu"),
    ("CoreSimulator-2026-12-06-210000.ips", "simulator-system"),
    ("launchd_sim-2026-12-06-210000.ips", "simulator-system"),
    ("SpringBoard-2026-12-06-210000.ips", "simulator-system"),
    ("backboardd-2026-12-06-210000.ips", "simulator-system"),
    ("com.apple.CoreSimulator.CoreSimulatorService-2026-12-06-210000.ips", "simulator-system"),
    ("Safari-2026-12-06-210000.ips", "other"),
    ("AvibeX-2026-12-06-210000.ips", "other"),
    # Only Networking accepts an embedded match; hostile surrounding text never reaches output.
    ("x-Avibe-2026.ips", "other"),
    ("owner@example.com-WebKit.Networking.ips", "webkit-networking-legacy-name"),
    ("ExcUserFault_com.apple.WebKit.Networking-2026-12-06-210002.ips", "webkit-networking-legacy-name"),
    ("SpringBoard-WebKit.Networking.ips", "webkit-networking-legacy-name"),
    ("\uff21vibe-2026.ips", "other"),
    ("webkit.networking-2026.ips", "other"),
    ("https://x.avibe.bot", "other"),
    ("avibe-2026.ips", "other"),
    (".DS_Store", None),
    (".Avibe-2026.ips", None),
    ("", None),
])
def test_a_report_name_is_classified_into_a_closed_kind(name, kind):
    assert rounds.crash_kind(name) == kind
    assert kind in (None, *rounds.CRASH_KINDS)


def test_new_report_kinds_are_distinct_in_vocabulary_order_and_never_a_name(tmp_path, capsys):
    crash_dir = tmp_path / "DiagnosticReports"
    names = tmp_path / "names"
    crash_dir.mkdir()
    names.mkdir()
    start = 1_800_000_000
    old = ["Avibe-2026-12-05-070000.ips", "com.apple.WebKit.GPU-2026-12-05-070000.ips"]
    new = [
        # Written in the reverse of the vocabulary's order, twice over, plus hostile names.
        "SpringBoard-2026-12-06-210001.ips", "SpringBoard-2026-12-06-210002.ips",
        "AvibeRealGateUITests-Runner-2026-12-06-210003.ips", "com.apple.WebKit.WebContent-2026-12-06-210004.ips",
        "com.apple.WebKit.Networking-2026-12-06-210005.ips", "Avibe-2026-12-06-210006.ips",
        "owner@example.com-WebKit.Networking.crash", "owner@example.com avibe_session=abc Bearer eyJ.crash", ".hidden",
    ]
    for name in new:
        _write(crash_dir / name, "x /Users/runner/secret avibe_session=abc", start + 30)
    _report_list(names / "before-1.txt", *(crash_dir / n for n in old))
    _report_list(names / "after-1.txt", *(crash_dir / n for n in [*old, *new]))
    found = rounds.new_reports(names, 1, crash_dir, start)
    assert found.kinds == ["avibe-app", "webkit-networking", "webkit-networking-legacy-name", "webkit-webcontent",
                           "xctest-runner", "simulator-system", "other"]
    assert (found.modern, found.legacy, found.offsets) == (1, 1, [30, 30])
    records, bad = rounds.parse_records(
        f"1 1 probes_off workbench none {NO_STEPS} {NO_CONTROLS} true 0 none 0 none none none {start} {start + 100} 1\n")
    assert len(records) == 1 and bad == 0
    rounds.report(records, bad, "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", crash_dir, names, start - 100, start + 200,
                  run=lambda command: "")
    lines = capsys.readouterr().out.splitlines()
    for line in lines:
        assert any(p.fullmatch(line) for p in LINE_PATTERNS), line
        public = _public(line)
        # ("runner" is also a word of the closed `xctest-runner` kind.)
        for token in (*(t for t in POISON_TOKENS if t != "runner"), "SpringBoard", "UITests", "hidden", "2026"):
            assert token not in public, (token, line)
    assert ("[rounds] crashes round=1 arm=probes_off crash_kinds=avibe-app;webkit-networking;webkit-networking-legacy-name;webkit-webcontent;"
            "xctest-runner;simulator-system;other") in lines
    # Per arm: how many rounds had each kind (a missing list is counted apart).
    assert ("[rounds] crash_kinds arm=probes_off avibe-app=1 webkit-networking=1 webkit-networking-legacy-name=1 webkit-webcontent=1 webkit-gpu=0 "
            "xctest-runner=1 simulator-system=1 other=1 unknown=0") in lines
    assert ("[rounds] crash_kinds arm=probes_on avibe-app=0 webkit-networking=0 webkit-networking-legacy-name=0 webkit-webcontent=0 webkit-gpu=0 "
            "xctest-runner=0 simulator-system=0 other=0 unknown=0") in lines


def test_networking_kinds_distinguish_modern_prefix_and_embedded_name_without_changing_counts(tmp_path):
    crash_dir = tmp_path / "DiagnosticReports"
    names = tmp_path / "names"
    crash_dir.mkdir()
    names.mkdir()
    start = 1_800_000_000
    modern = "com.apple.WebKit.Networking-2026-12-06-210001.ips"
    prefixed = "ExcUserFault_com.apple.WebKit.Networking-2026-12-06-210002.ips"
    for name, at in ((modern, 10), (prefixed, 20)):
        _write(crash_dir / name, "x", start + at)
    _report_list(names / "before-1.txt")
    _report_list(names / "after-1.txt", crash_dir / modern, crash_dir / prefixed)
    found = rounds.new_reports(names, 1, crash_dir, start)
    assert (found.modern, found.legacy, found.offsets) == (1, 1, [10, 20])
    assert found.kinds == ["webkit-networking", "webkit-networking-legacy-name"]


def test_the_rounds_step_lists_every_report_file_without_printing_names():
    run = _step("Run the rounds")["run"]
    assert run.count('find "$reports" -maxdepth 1 -type f -print0 > ') == 1
    assert run.count('list_reports "$dir/') == 2
    assert "-name '*WebKit.Networking*'" not in run
    # The vocabulary is the script's one place; nothing of a name is ever printed.
    assert len(rounds.CRASH_KINDS) == len(set(rounds.CRASH_KINDS)) == 8


@pytest.mark.parametrize("how", ["missing", "unreadable", "readable"])
def test_no_report_list_is_left_when_the_directory_cannot_be_read_so_the_kinds_are_unknown(tmp_path, how, capsys):
    temp = tmp_path / "runner-temp"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    for d in (temp, home, bin_dir):
        d.mkdir(parents=True)
    reports = home / "Library/Logs/DiagnosticReports"
    if how != "missing":
        reports.mkdir(parents=True)
        (reports / "Avibe-2026-12-06-210000.ips").write_text("x", encoding="utf-8")
    if how == "unreadable":
        reports.chmod(0)
    try:
        (temp / "first-open-rounds-plan.txt").write_text("1 probes_off\n", encoding="utf-8")
        _executable(bin_dir / "xcrun", "exit 0\n")
        _executable(bin_dir / "xcodebuild", "cat > /dev/null\n"
                    'echo "[rounds] round=1 arm=probes_off first=workbench second=none fresh=true row_online_after=0 '
                    'other_view=none other_view_count=0"\n')
        run = _step("Run the rounds")["run"].replace("/usr/bin/xcodebuild", "xcodebuild").replace("sleep 5", ":")
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home), "RUNNER_TEMP": str(temp),
               "SIMULATOR_ID": "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
               "TEST_RUNNER_GATE_EMAIL": "owner@example.com", "TEST_RUNNER_GATE_PASSWORD": "pw"}
        done = subprocess.run(["bash", "-c", run], env=env, capture_output=True, text=True, cwd=tmp_path)
        assert done.returncode == 0, done.stdout + done.stderr
        names = temp / "first-open-rounds"
        listed = [(names / f"before-1.txt").is_file(), (names / f"after-1.txt").is_file()]
        if how == "readable" or os.geteuid() == 0:
            # (root reads a mode-0 directory: the step cannot tell it from a readable one)
            assert listed == [True, True] or how == "unreadable"
        else:
            assert listed == [False, False]
        records, bad = rounds.parse_records((names / "records.txt").read_text(encoding="utf-8"))
        assert bad == 0 and len(records) == 1
        crash_dir = tmp_path / "crash-dir-for-the-report"
        crash_dir.mkdir()
        rounds.report(records, bad, "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", crash_dir, names, 1, 2, run=lambda c: "")
    finally:
        if how == "unreadable":
            reports.chmod(0o755)
    lines = capsys.readouterr().out.splitlines()
    kinds = next(line for line in lines if line.startswith("[rounds] crashes "))
    if listed == [True, True]:
        # Both lists exist (the same files before and after): nothing new, so `none`.
        assert kinds.endswith("crash_kinds=none")
    else:
        assert kinds.endswith("crash_kinds=unknown")
        assert "networking_crash_new=unknown legacy_new=unknown crash_offsets=unknown" in "\n".join(lines)
        assert "unknown=1" in next(line for line in lines if line.startswith("[rounds] crash_kinds arm=probes_off"))


def test_the_arm_summary_counts_crashes_as_named(tmp_path, capsys):
    """The 16-round run in which probes_on showed `networking_crash=1` with every round's
    `networking_crash_new=0`: round 5 had one crash report with a name of another shape (`legacy_new=1`),
    and round 4 landed on `other` without one. The summary's `networking_crash` is the rounds with a
    modern-named report, as the round lines' own `networking_crash_new` says; the other-named one is
    `legacy_crash`; a landing on `other` is no crash."""
    crash_dir = tmp_path / "DiagnosticReports"
    names = tmp_path / "names"
    crash_dir.mkdir()
    names.mkdir()
    start = 1_800_000_000
    rows = []
    for k in range(1, 9):
        begin = start + (k - 1) * 200
        landed = "other" if k == 4 else "workbench"
        view, count = ("none", "0")
        rows.append(f"{k} {k} probes_on {landed} none {NO_STEPS} {NO_CONTROLS} true 0 {view} {count} none none none "
                    f"{begin} {begin + 150} 1")
        _report_list(names / f"before-{k}.txt")
        legacy = "ExcUserFault_com.apple.WebKit.Networking-2026-12-06-210000.ips"
        if k == 5:
            _write(crash_dir / legacy, "x", begin + 123)
            _report_list(names / f"after-{k}.txt", crash_dir / legacy)
        else:
            _report_list(names / f"after-{k}.txt")
    records, bad = rounds.parse_records("\n".join(rows) + "\n")
    assert bad == 0 and len(records) == 8
    rounds.report(records, bad, "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", crash_dir, names, start - 100, start + 2000,
                  run=lambda command: "")
    lines = capsys.readouterr().out.splitlines()
    for line in lines:
        assert any(p.fullmatch(line) for p in LINE_PATTERNS), line
    rounds_lines = [line for line in lines if re.match(r"\[rounds\] round=[0-9]+ ", line)]
    assert len(rounds_lines) == 8
    assert all("networking_crash_new=0" in line for line in rounds_lines)
    assert [("legacy_new=1 crash_offsets=123" in line) for line in rounds_lines] == [k == 5 for k in range(1, 9)]
    assert "[rounds] round=4 arm=probes_on row_online_after=0 landed=other other_view=none other_view_count=0 " in (
        next(line for line in rounds_lines if line.startswith("[rounds] round=4 ")) + " ")
    # Round 5 had an embedded Networking name; nothing else was new in any round.
    assert [line for line in lines if line.startswith("[rounds] crashes ")] == [
        f"[rounds] crashes round={k} arm=probes_on crash_kinds={'webkit-networking-legacy-name' if k == 5 else 'none'}"
        for k in range(1, 9)]
    assert ("[rounds] crash_kinds arm=probes_on avibe-app=0 webkit-networking=0 webkit-networking-legacy-name=1 "
            "webkit-webcontent=0 webkit-gpu=0 xctest-runner=0 simulator-system=0 other=0 unknown=0") in lines
    summary = next(line for line in lines if line.startswith("[rounds] arm=probes_on "))
    assert ("n=8 signin=0 workbench=7 other=1 late_route=0 networking_crash=0 legacy_crash=1 no_result=0 ") in summary
    off = next(line for line in lines if line.startswith("[rounds] arm=probes_off "))
    assert "networking_crash=0 legacy_crash=0 " in off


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
    # Only the trusted inline watchdog; no checkout script, raw log output, or shell tracing.
    assert "ios/scripts/" not in run and "set -x" not in run
    assert run.count("/usr/bin/python3") == 1 and "/usr/bin/python3 -I - \"$@\" <<'PY'" in run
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


def _hook_list(run: str) -> tuple[str, ...]:
    found = re.search(r"^DEBUG_ONLY_HOOKS=\((.*?)\)$", run, re.M | re.S)
    assert found, run[:200]
    return tuple(word.strip('"') for word in re.findall(r'"[^"]*"|\S+', found.group(1)))


def test_the_release_build_is_checked_for_every_hook():
    debug = _step("Build the Debug App")["run"]
    assert "-configuration Debug" in debug and 'echo "[rounds] debug build carries the hooks=$carries"' in debug
    # The positive control and the Release search use the same list: every DEBUG-only hook and the
    # probe's log text.
    assert _hook_list(debug) == RELEASE_EXCLUDED
    assert _hook_list(_step("Build the Release App")["run"]) == RELEASE_EXCLUDED
    assert 'for hook in "${DEBUG_ONLY_HOOKS[@]}"; do\n  grep -r -a -F -l "$hook" "$debug_app" >/dev/null || carries=false' in debug
    assert 'if [ "$carries" != true ]; then' in debug
    # The source carries the probes and the guard's line before anything is built.
    verify = _step("Verify master dispatch")["run"]
    assert 'for hook in AvibeCookieProbes "Cookie probe:" "Sign-in guard:"; do' in verify
    step = _step("Build the Release App")
    run = step["run"]
    # Built and checked before any secret is loaded, unconditionally: a hook in Release stops the run.
    names = [s.get("name", "") for s in _steps()]
    assert names.index(step["name"]) < names.index("Run the rounds")
    assert "if" not in step and "continue-on-error" not in step
    for part in ("-scheme Avibe \\", "-configuration Release", "CODE_SIGNING_ALLOWED=NO",
                 "Release-iphonesimulator/Avibe.app", 'strings -a "$app/Avibe" > "$RUNNER_TEMP/release-strings.txt"',
                 'for hook in "${DEBUG_ONLY_HOOKS[@]}"; do',
                 'grep -F -q "$hook" "$RUNNER_TEMP/release-strings.txt" || binary=$?',
                 'grep -r -a -F -l "$hook" "$app" > /dev/null || bundle=$?',
                 'echo "[rounds] release build excludes the hooks=true"',
                 'echo "[rounds] release build excludes the hooks=false"',
                 'git grep -a -q -F -e "$retired" -- . || code=$?',
                 'echo "[rounds] tree excludes the retired experiment=true"'):
        assert part in run, part
    # The tree search spells each retired string in two pieces, and they join to exactly `RETIRED`.
    found = re.search(r"^RETIRED=\((.*?)\)$", run, re.M | re.S)
    assert found
    assert tuple("".join(re.findall(r'"([^"]*)"', piece)) for piece in re.findall(r'(?:"[^"]*")+', found.group(1))) == RETIRED
    assert "|| true" not in run.split("[ -f \"$app/Avibe\" ]", 1)[1]
    assert "secrets." not in yaml.safe_dump(step)
    # The rounds run the Debug build only.
    assert "-configuration Debug" in _step("Run the rounds")["run"]
    assert "Release" not in _step("Run the rounds")["run"]


def _release_step(tmp_path: Path, planted: str | None, tracked: str | None) -> subprocess.CompletedProcess:
    """The Release step, run on a stand-in App bundle (the build stubbed) in a stand-in Git tree:
    `planted` goes into the App, `tracked` into a tracked file."""
    temp = tmp_path / "runner-temp"
    app = temp / "ReleaseDerivedData/Build/Products/Release-iphonesimulator/Avibe.app"
    bin_dir = tmp_path / "bin"
    tree = tmp_path / "tree"
    for d in (app, bin_dir, tree):
        d.mkdir(parents=True)
    (app / "Avibe").write_bytes(b"\x00binary Cookie probe without colon Sign-in guard: verified=true\x00")
    (app / "Info.plist").write_text("plain", encoding="utf-8")
    if planted is not None:
        target = app / ("Avibe" if len(planted) % 2 else "Info.plist")
        target.write_bytes(target.read_bytes() + b"\x00" + planted.encode() + b"\x00")
    (tree / "README.md").write_text("Cookie probe: and Sign-in guard: stay\n" + (tracked or ""), encoding="utf-8")
    git = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(tmp_path)}
    subprocess.run(["git", "init", "-q"], cwd=tree, check=True, env={**os.environ, **git})
    subprocess.run(["git", "add", "README.md"], cwd=tree, check=True, env={**os.environ, **git})
    _executable(bin_dir / "xcodebuild", "exit 0\n")
    _executable(bin_dir / "strings", 'tr -c "[:print:]" "\\n" < "$2"\n')
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "RUNNER_TEMP": str(temp), "SIMULATOR_ID": "X", **git}
    return subprocess.run(["bash", "-c", _step("Build the Release App")["run"]], env=env, capture_output=True,
                          text=True, cwd=tree)


@pytest.mark.parametrize(("planted", "verdict", "code"), [
    (None, "[rounds] release build excludes the hooks=true", 0),
    *[(hook, "[rounds] release build excludes the hooks=false", 1) for hook in RELEASE_EXCLUDED],
])
def test_the_release_search_stops_the_run_on_any_hook(tmp_path, planted, verdict, code):
    """Any one of the excluded strings, a text with a space included, in the binary or in another
    file stops it; the guard's line (in every build) does not."""
    done = _release_step(tmp_path, planted, None)
    assert done.returncode == code, done.stdout + done.stderr
    assert "[rounds] tree excludes the retired experiment=true" in done.stdout.splitlines()
    assert verdict in done.stdout.splitlines()


@pytest.mark.parametrize("retired", RETIRED)
def test_the_tree_search_stops_the_run_on_any_retired_string(tmp_path, retired):
    done = _release_step(tmp_path, None, f"see {retired}\n")
    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stdout.splitlines() == ["[rounds] tree excludes the retired experiment=false",
                                        "::error::A tracked file still carries the retired cookie experiment"]


def test_the_tree_search_fails_outside_a_git_tree(tmp_path):
    temp = tmp_path / "runner-temp"
    temp.mkdir()
    done = subprocess.run(["bash", "-c", _step("Build the Release App")["run"]],
                          env={"PATH": "/usr/bin:/bin", "RUNNER_TEMP": str(temp), "GIT_CEILING_DIRECTORIES": str(tmp_path)},
                          capture_output=True, text=True, cwd=tmp_path)
    assert done.returncode == 1
    assert done.stdout.splitlines() == ["::error::The tree could not be searched for the retired experiment"]
