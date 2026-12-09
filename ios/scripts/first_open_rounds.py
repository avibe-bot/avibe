#!/usr/bin/env python3
"""Plan and report the rounds of ``ios-first-open-rounds.yml``, in a closed alphabet.

The workflow measures where the first open of the instance lands after a fresh sign-in, the row
tapped as soon as it is seen online (no delay), by arm (``ARMS``: ``probes_off``, no argument;
``probes_on``, the App's DEBUG-only ``-AvibeCookieProbes 1``, which turns on its cookie probes),
what the App's sign-in guard said (its ``Sign-in guard:`` line, Release builds included), where
the store's avibe.bot cookies are on the way (the probes, ``probes_on`` only), what WebKit's
Networking process and the App's cookie files did meanwhile, and, when the first open landed on
avibe.bot's sign-in, where a second open lands after a person's Cancel and tap, step by step. This
one script is everything that workflow prints about the rounds:

* ``plan --rounds N`` writes the order of the rounds, one ``<k> <arm>`` line each: for k in
  1..N, ``probes_off`` then ``probes_on``, so any drift over the job hits both arms alike. N is the
  rounds per arm, 1..10.
* ``report --records FILE --names DIR`` reads the records the rounds step wrote (``<seq> <k>
  <arm> <landed> <second> <cancel_found> <back_via> <back_at_list> <row_found> <row_tapped>
  <second_class> <second_from> <controls...> <fresh> <row_online_after> <other_view> <other_view_count>
  <noresult_view> <noresult_view_count> <stage> <start> <end> <ok>`` per line
  (``second_from``: the integer epoch second the second open began, never printed; ``controls``: the
  fourteen ``CONTROLS`` values, booleans and counts 0..99, or ``none`` for a value the round did
  not read in time), every field matched whole; any
  other line is only counted), the lists of WebKit Networking crash report names the rounds step
  took before and after each round (``before-<seq>.txt``, ``after-<seq>.txt``; never printed), the
  round's marks (``marks-<seq>.txt``: ``<list_at> <tap_at> <landed_at>`` epoch seconds, from the
  round test) and the samples of the App's cookie files (``cookie-<seq>.txt``: ``<epoch>
  <newest mtime|none> <count>`` every 0.5 s, over WebKit's ``*.binarycookies`` under the App's
  ``Library/WebKit``, and one ``files <webkit> <other>`` line, ``other`` counting the rest under
  ``Library``), each line matched whole, and prints, prefixed ``[rounds] ``:

  - one line per round: its ``arm``, how many whole seconds the instance row was listed
    offline before it was first seen online (``row_online_after``), where
    the first open landed and, when it landed on ``other``, the one closed name of what the App then
    showed (``other_view``, one of ``OTHER_VIEWS``, the first true in their order, from existence
    queries on the App's own identifiers; ``none`` for any other landing or when none was true) and
    how many of them were true (``other_view_count``, 0..9), where the second landed
    (``none`` when there was none) and, only when the first landed on sign-in, each step of the
    second open (``cancel_found``, ``back_via``, ``back_at_list``, ``row_found``, ``row_tapped``,
    ``second_class``), which path the first load took (``path_first_load``) and which mode the App
    ran in (``mode_seen``), both from the App's DEBUG-only ``direct debug_open`` line, whether the
    round had the late-route line (its ``ms``) - App log lines only through ``host_evidence.py``'s
    allowlisted templates - the crash reports that are new after the round (modern names counted as
    ``networking_crash_new``, any other name only as ``legacy_new``) with each one's modification
    time as integer seconds after the round's start, and the round's window as integer epoch seconds
    (``networking_crash_new`` counts the modern names and ``legacy_new`` any other name; the arm
    summary's ``networking_crash`` is the rounds with a modern one, ``legacy_crash`` the rounds with
    only another Networking name); the counts and offsets still read names containing
    ``WebKit.Networking`` anywhere;
  - one ``noresult`` line per round: the same view queries as ``other_view`` for a failed test
    or missing landing, and counts of fixed App-log markers (0..9) and of App-subsystem entries
    (0..99) in the round window. ``unknown`` means no view observation or no log, respectively;
    all four fields are ``none`` for a successful landing. A separate per-arm line counts these
    rounds by failure stage and by view;
  - one ``crashes`` line per round: ``crash_kinds``, the distinct kinds of the reports new after the
    round, in ``CRASH_KINDS`` order (``none``, or ``unknown`` when a list is missing). Most kinds
    match the prefix alone; a non-modern-prefixed name containing ``WebKit.Networking`` is
    ``webkit-networking-legacy-name``. No name, path, process id or report content is printed,
    and the arm's ``crash_kinds`` line counts the rounds with each kind;
  - one ``controls`` line per round whose first open landed on sign-in: which controls a person
    could reach on that page, read by the round before the second open's first tap (``CONTROLS``:
    the banner, a button carrying the banner's identifier, Cancel anywhere and in the web view,
    Instance options, Refresh instances, a back button, the keyboard, the web view count, the web
    view's buttons and texts, a text only the App's onboarding shows, the App's instance list, a
    control only avibe.bot's login page has); the round reads them in this order within a time limit,
    so a value it did not read is ``none``, and so is every value after it;
  - one ``awaiting`` line per round: the first open's ``runtime awaiting_user`` App log line (the
    first one in the round's window that is stamped before the second open began; the
    App writes it when an open switches to awaiting the user, reading the store's cookies by name
    and domain only, after the sign-in page has come): ``awaiting_line=present`` with its five
    closed fields, ``absent`` with the fields ``none``, or ``unknown`` when the log was unavailable;
  - one ``awaiting_log`` line per round whose first open landed on sign-in, so a missing awaiting
    line says why: the seconds from the round's start to the cut (``log_window_s``, when the second
    open began), the App-subsystem lines before the cut, the stamped lines before it and after it
    that contain ``awaiting the user`` or ``Runtime open`` (counts only; after the cut runs to the
    round's end, so it can hold a line the second open wrote), and, when such a line came
    before the cut but none matched the template, ``awaiting_template_miss=true`` and the
    STRUCTURAL SIGNATURE of the first one (``signature``: letters as ``A<n>``, digits as ``N<n>``,
    a space as ``_``, only ``.:;()+-`` kept) so a drift of its shape shows without its text;
  - one ``cookies`` line per round: the first open's three ``Cookie probe:`` lines (``probe_signin``,
    ``probe_tap``, ``probe_first_load``, each ``<avibe_session 0|1>:<sb auth 0|1>:<control-plane
    cookies 0..99>`` or ``none``), the sign-in guard's line (``sign_in_guard=<verified>:<repeated>:<ms>``,
    ``:`` because the final filter keeps no ``/``; ``none`` when absent), WebKit Networking's process
    ids in the first open's part of the round (up to the second open's start, and for a sign-in
    landing up to when the sign-in was first seen, whichever was first; ``networking_pids``:
    distinct ids; ``networking_restart``: more than one id after the instance row was seen online;
    counts of lines containing ``destroySession``, ``didClose`` and ``Failed to get connection``;
    never their text), and WebKit's cookie files at the three marks: the newest modification time
    (``cookie_file_mtime_offsets``: seconds after the round's start, ``none`` while there was no
    file) and how many there were (``webkit_cookie_file_counts``), with, at the round's end, how
    many WebKit's are (``webkit_cookie_files``) and how many others (``other_cookie_files``:
    Foundation's own among them, so they say nothing about a second WebKit store);
  - one ``shape`` line per round: how many App log lines in the window contain the words ``first
    bind was confirmed`` and how many of them matched the template;
  - one ``shape job`` line with the same two counts over the whole job (``--last``), so a per-round
    window that missed its lines shows;
  - one summary line per ``arm`` (with the second opens and the awaiting lines -
    ``b_has_avibe_session`` false or true, or no line - counted over the rounds whose first open
    landed on sign-in) and one ``cookies`` summary line per arm (its sign-in and workbench landings,
    the sign-in guard's median and worst ``ms``, how many rounds it repeated, verified and failed,
    how many probes at each point saw ``avibe_session``, the Networking restarts, and ``met``: at
    most one sign-in landing in eight rounds), the crash reports written in the job but in no
    round's window, and a count of record lines that did not match.

Nothing else is printed: no log text, cookie, URL, host, address, path, token or crash report name
(only modern-shaped names are even recognised, by ``host_evidence.CRASH_NAME``; other names are
counted). Every line passes one final filter (``PUBLIC_UNSAFE``, 520 characters). App log lines are
read without the shared 20-line bound (every round's line is a bounded summary), so a busy first
open cannot push its awaiting line out of reach. The script never
fails its job and never prints an exception text. Nothing is uploaded.

WebKit Networking's log is read with ``--info --debug`` for the process only; its lines are counted
and their process ids compared, never printed.

Environment for ``report``: ``SIMULATOR_ID``, ``JOB_START_EPOCH``; ``CRASH_REPORT_DIR`` is for
tests only.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Callable

PREFIX = "[rounds] "
# The arms, in plan order: no argument, `-AvibeCookieProbes 1`.
ARMS = ("probes_off", "probes_on")
# Rounds per arm.
MAX_ROUNDS = 10
MAX_RECORDS = len(ARMS) * MAX_ROUNDS
# The App's cookie probe points, in the order a first open passes them.
POINTS = ("signin", "tap", "before_first_load")
# WebKit Networking lines counted by these words (never printed).
NETWORKING_WORDS = (("destroy_session", "destroySession"), ("did_close", "didClose"),
                    ("failed_connection", "Failed to get connection"))
LANDED = ("workbench", "signin", "other", "none")
# What the App shows when a first open landed on `other`, in the order the round names the first true
# one (`FirstOpenRoundUITests.otherViews`; the workflow's step reads these tokens); `none` when no
# token was true (or the round did not read in time) and for any other landing.
OTHER_VIEWS = ("system-alert", "not-foreground", "health-consent", "listener-failure", "open-timeout",
               "open-notice", "loading", "web-error", "consent", "instance-list", "signin-page",
               "onboarding-welcome", "workbench", "web-blank", "no-webview", "none")
NORESULT_VIEWS = (*OTHER_VIEWS[:-1], "unknown")
SECOND = ("workbench", "signin", "other")
# Each step of the second open, in the order the round line prints them; `none` in a record means
# there was no second open.
STEPS = ("cancel_found", "back_via", "back_at_list", "row_found", "row_tapped", "second_class")
# What the sign-in page offered, in the order the round line prints and reads them: booleans, and the
# three counts (`COUNTS`) clamped to 0..99 by the round; all `none` when the first open was not on
# sign-in, and on sign-in `none` from the first value the round did not read in time to the end.
CONTROLS = ("banner", "banner_button", "cancel_any", "cancel_in_web", "instance_options", "refresh_instances",
            "back_button", "keyboard", "webview_count", "signin_web_buttons", "signin_web_statics",
            "onboarding_welcome", "app_list", "web_login")
COUNTS = ("webview_count", "signin_web_buttons", "signin_web_statics")
# The final filter every printed line passes, after the prefix: letters, digits and `_=;:.()+ -`.
PUBLIC_UNSAFE = re.compile(r"[^A-Za-z0-9_=;:.()+ -]")
LINE_LIMIT = 520
KEYWORD = "first bind was confirmed"
# Words of the App's awaiting line, counted (never printed) to tell a line never written from one
# the template or the window missed.
AWAITING_KEYWORDS = ("awaiting the user", "Runtime open")
SIGNATURE_LIMIT = 200
# The stamp `log show --style compact` starts a line with (the runner's local time, as `_local`).
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}")
# A crash report written just after a round ended (ReportCrash takes a moment) still belongs to it.
CRASH_GRACE_SECONDS = 15
STAGES = ("none", "config", "sign-in", "open-instance", "other")
RECORD = re.compile(
    r"(?P<seq>[0-9]{1,2}) (?P<k>[0-9]{1,2}) (?P<arm>probes_off|probes_on) (?P<landed>workbench|signin|other|none) "
    r"(?P<second>workbench|signin|other|none) "
    r"(?P<cancel_found>true|false|none) (?P<back_via>cancel|menu|none) (?P<back_at_list>true|false|none) "
    r"(?P<row_found>true|false|none) (?P<row_tapped>true|false|none) "
    r"(?P<second_class>workbench|signin|instance-list|consent|error|unknown|none) "
    r"(?P<second_from>[0-9]{9,11}|none) "
    + "".join(f"(?P<{name}>[0-9]{{1,2}}|none) " if name in COUNTS else f"(?P<{name}>true|false|none) "
              for name in CONTROLS) +
    r"(?P<fresh>true|false|none) (?P<row_online_after>[0-9]{1,3}|none) "
    r"(?P<other_view>" + "|".join(OTHER_VIEWS) + r") (?P<other_view_count>[0-9]|none) "
    r"(?P<noresult_view>" + "|".join((*NORESULT_VIEWS, "none")) + r") (?P<noresult_view_count>[0-9]|none) "
    r"(?P<stage>none|config|sign-in|open-instance|other) "
    r"(?P<start>[0-9]{9,11}) (?P<end>[0-9]{9,11}) (?P<ok>[01])"
)

_HERE = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location("host_evidence", _HERE / "host_evidence.py")
assert _SPEC and _SPEC.loader
host_evidence = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(host_evidence)


def out(line: str) -> None:
    print(PREFIX + PUBLIC_UNSAFE.sub("", line)[:LINE_LIMIT], flush=True)


def round_order(rounds: int) -> list[tuple[int, str]]:
    """(k, arm) for k in 1..rounds, the arms in `ARMS` order within each k."""
    if not isinstance(rounds, int) or isinstance(rounds, bool) or not 1 <= rounds <= MAX_ROUNDS:
        raise ValueError(f"rounds must be an integer 1..{MAX_ROUNDS}")
    return [(k, arm) for k in range(1, rounds + 1) for arm in ARMS]


class Record:
    def __init__(self, seq: int, k: int, arm: str, landed: str, second: str, steps: dict[str, str], fresh: str,
                 stage: str, start: int, end: int, ok: bool, second_from: int | None = None,
                 row_online_after: str = "none", controls: dict[str, str] | None = None,
                 other_view: str = "none", other_view_count: str = "none",
                 noresult_view: str = "none", noresult_view_count: str = "none") -> None:
        self.seq, self.k, self.arm, self.landed, self.second = seq, k, arm, landed, second
        self.controls = controls or {name: "none" for name in CONTROLS}
        self.steps, self.fresh, self.stage, self.second_from = steps, fresh, stage, second_from
        self.row_online_after = row_online_after
        self.other_view, self.other_view_count = other_view, other_view_count
        self.noresult_view, self.noresult_view_count = noresult_view, noresult_view_count
        self.start, self.end, self.ok = start, end, ok

    @property
    def no_result(self) -> bool:
        return not self.ok or self.landed == "none"


def _steps_consistent(landed: str, steps: dict[str, str]) -> bool:
    """Every step is `none` exactly when there was no second open (a first open not on sign-in);
    after one, every step has a value, and no way back means no screen class."""
    unset = [steps[name] == "none" for name in STEPS if name not in ("back_via", "second_class")]
    if landed != "signin":
        return all(steps[name] == "none" for name in STEPS)
    if any(unset):
        return False
    return (steps["back_via"] == "none") == (steps["second_class"] == "none")


def _controls_consistent(landed: str, values: list[str]) -> bool:
    """All `none` without a sign-in landing; after one, the values read (in order) and then `none`
    for the rest, once the round's time for them ran out."""
    if landed != "signin":
        return all(value == "none" for value in values)
    read = [value != "none" for value in values]
    return read == sorted(read, reverse=True)


def _other_view_consistent(landed: str, view: str, count: str) -> bool:
    """No line, no view (`none none`); a first open that was not `other`, `none` and 0; `other`, a name
    exactly when at least one was true (`none` exactly when none was)."""
    if landed == "none":
        return view == "none" and count == "none"
    if landed != "other":
        return view == "none" and count == "0"
    return count != "none" and (view == "none") == (count == "0")


def _noresult_view_consistent(ok: bool, landed: str, view: str, count: str) -> bool:
    if landed != "none":
        # Swift skips the no-result view read after emitting a landing. If XCTest later fails,
        # the earlier landing is not a fresh observation of the failed round.
        return (view, count) == (("none", "none") if ok else ("unknown", "0"))
    if view == "unknown":
        return count == "0"
    return view != "none" and count not in ("0", "none")


def parse_records(text: str) -> tuple[list[Record], int]:
    """The records that match whole, and how many lines did not."""
    records: list[Record] = []
    bad = 0
    for raw in text.splitlines():
        if not raw.strip():
            continue
        match = RECORD.fullmatch(raw)
        if (
            not match
            or not 1 <= int(match["k"]) <= MAX_ROUNDS
            or not 1 <= int(match["seq"]) <= MAX_RECORDS
            or int(match["end"]) < int(match["start"])
            # A second open follows only a first that landed on sign-in.
            or (match["second"] != "none" and match["landed"] != "signin")
            or not _steps_consistent(match["landed"], {name: match[name] for name in STEPS})
            or not _controls_consistent(match["landed"], [match[name] for name in CONTROLS])
            # The row's offline time is there exactly when the round printed its line.
            or (match["row_online_after"] == "none") != (match["landed"] == "none")
            or not _other_view_consistent(match["landed"], match["other_view"], match["other_view_count"])
            or not _noresult_view_consistent(match["ok"] == "1", match["landed"], match["noresult_view"],
                                             match["noresult_view_count"])
            # The second open's start is there exactly when there was one, inside the round.
            or (match["second_from"] == "none") != (match["landed"] != "signin")
            or (match["second_from"] != "none"
                and not int(match["start"]) <= int(match["second_from"]) <= int(match["end"]))
        ):
            bad += 1
            continue
        records.append(Record(
            int(match["seq"]), int(match["k"]), match["arm"], match["landed"], match["second"],
            {name: match[name] for name in STEPS}, match["fresh"], match["stage"],
            int(match["start"]), int(match["end"]), match["ok"] == "1",
            None if match["second_from"] == "none" else int(match["second_from"]),
            match["row_online_after"], {name: match[name] for name in CONTROLS},
            match["other_view"], match["other_view_count"], match["noresult_view"], match["noresult_view_count"],
        ))
    return records[:MAX_RECORDS], min(bad, 999)


def signature(line: str) -> str:
    """The structure of a line: ASCII letter runs as `A<n>`, ASCII digit runs as `N<n>`, a space as
    `_`, the characters `.:;()+-` kept, everything else dropped."""
    parts: list[str] = []
    for match in re.finditer(r"[A-Za-z]+|[0-9]+|.", line, re.S):
        token = match.group(0)
        if token[0] in "0123456789":
            parts.append(f"N{len(token)}")
        elif "A" <= token[0] <= "Z" or "a" <= token[0] <= "z":
            parts.append(f"A{len(token)}")
        elif token == " ":
            parts.append("_")
        elif token in ".:;()+-":
            parts.append(token)
    return "".join(parts)[:SIGNATURE_LIMIT]


class AwaitingLog:
    """Counts only: the App-subsystem lines before the cut, the awaiting-keyword lines before and
    after it, and, when a keyword line came before the cut but no awaiting line matched, the
    signature of the first such line."""

    def __init__(self, app_lines: int, keyword_lines: int, keyword_after_cut: int, template_miss: bool,
                 miss_signature: str | None) -> None:
        self.app_lines, self.keyword_lines, self.keyword_after_cut = app_lines, keyword_lines, keyword_after_cut
        self.template_miss, self.miss_signature = template_miss, miss_signature


class LogFindings:
    def __init__(self, late: bool | None, ms: int | None, keyword_lines: int, template_matches: int,
                 path_first_load: str = "unknown", mode_seen: str = "unknown",
                 awaiting: dict[str, str] | None = None, awaiting_log: AwaitingLog | None = None,
                 cookies: CookieFindings | None = None) -> None:
        self.late, self.ms = late, ms
        self.cookies = cookies or CookieFindings({})
        self.keyword_lines, self.template_matches = keyword_lines, template_matches
        self.path_first_load, self.mode_seen = path_first_load, mode_seen
        self.awaiting, self.awaiting_log = awaiting, awaiting_log


class CookieFindings:
    """The first open's probe lines, per point the first one (``<0|1>:<0|1>:<n>``), and the first
    sign-in guard line, as ``(verified, repeated, ms)``."""

    def __init__(self, probes: dict[str, str], guard: tuple[str, str, int] | None = None) -> None:
        self.probes, self.guard = probes, guard


PROBE = re.compile(r"cookie probe point=(?P<point>signin|tap|before_first_load) b_has_avibe_session=(?P<s>[01]) "
                   r"b_has_sb_auth=(?P<sb>[01]) cp_cookies=(?P<n>[0-9]{1,2})")
GUARD = re.compile(r"sign_in guard verified=(?P<verified>true|false) repeated=(?P<repeated>true|false) "
                   r"ms=(?P<ms>[0-9]{1,4})")


def cookie_findings(templates: list[str]) -> CookieFindings:
    probes: dict[str, str] = {}
    guard = None
    for line in templates:
        if found := PROBE.fullmatch(line):
            probes.setdefault(found["point"], f"{found['s']}:{found['sb']}:{found['n']}")
        elif (found := GUARD.fullmatch(line)) and guard is None:
            guard = (found["verified"], found["repeated"], int(found["ms"]))
    return CookieFindings(probes, guard)


DEBUG_OPEN = re.compile(r"direct debug_open route_before_first_load=([01]) webkit_mode=([01])")
AWAITING = re.compile(
    r"runtime awaiting_user store_current=(?P<store_current>true|false) "
    r"b_has_avibe_session=(?P<b_has_avibe_session>true|false) b_has_sb_auth=(?P<b_has_sb_auth>true|false) "
    r"route_writes_during_open=(?P<route_writes>[0-9]{1,6}) late_route=(?P<late_route>true|false)"
)
# The awaiting line's printed fields, in order.
AWAITING_FIELDS = ("store_current", "b_has_avibe_session", "b_has_sb_auth", "route_writes", "late_route")


def analyze_log(text: str, awaiting_before: int | None = None) -> LogFindings:
    """Through the allowlisted templates only: the late route, and the round's FIRST debug_open line
    (the first open's route preparation: a route before the first load is ``direct``, none is
    ``webkit``) and the first open's awaiting_user line: the first one stamped before
    ``awaiting_before`` (epoch seconds, when the second open began), so a line only the second open
    wrote is not taken for the first's; the keyword and late-template counts; the counts that
    say why an awaiting line is missing (``AwaitingLog``); and the first open's probe and sign-in
    guard lines, cut the same way (``CookieFindings``)."""
    keyword = [line for line in text.splitlines() if KEYWORD in line]
    templates = host_evidence.template_lines(text, limit=None)
    late = [line for line in templates if line.startswith("direct late_route")]
    ms = None
    if late:
        found = re.fullmatch(r"direct late_route ms=([0-9]{1,9})", late[0])
        ms = int(found.group(1)) if found else None
    path, mode = "unknown", "unknown"
    opens = [found for found in map(DEBUG_OPEN.fullmatch, templates) if found]
    if opens:
        path = "direct" if opens[0].group(1) == "1" else "webkit"
        mode = "webkit" if opens[0].group(2) == "1" else "automatic"
    first_open = text
    cut = None
    if awaiting_before is not None:
        # `log show --style compact` stamps each line with the runner's local time, as `_local`
        # writes it; the same fixed-width form compares in time order.
        cut = _local(awaiting_before)
        first_open = "\n".join(line for line in text.splitlines() if line[:19] < cut)
    first_templates = host_evidence.template_lines(first_open, limit=None)
    awaiting = [found.groupdict() for found in map(AWAITING.fullmatch, first_templates) if found]
    return LogFindings(bool(late), ms, min(len(keyword), 999), min(len(late), 999), path, mode,
                       awaiting[0] if awaiting else None, _awaiting_log(text, first_open, cut, bool(awaiting)),
                       cookie_findings(first_templates))


def _is_awaiting_template(line: str) -> bool:
    return any(AWAITING.fullmatch(found) for found in host_evidence.template_lines(line, limit=None))


def _awaiting_log(text: str, first_open: str, cut: str | None, matched: bool) -> AwaitingLog:
    """App-subsystem lines are those `host_evidence.LINE` reads as the App's; a keyword line is a
    STAMPED line that contains one of `AWAITING_KEYWORDS` and that `LINE` does not read as another
    subsystem's, so a prefix the template's line form does not read still counts. A line with no
    stamp (a continuation line, whatever it starts with) is counted nowhere, neither as an App line
    nor as a keyword line on either side of the cut. After the cut means stamped at or after it, up
    to the round's end: the round does not record when the second open landed, so a line counted
    after the cut may be the first open's, written late, or one the second open wrote when it too
    landed on sign-in; `awaiting_keyword_after_cut > 0` alone does not tell which. The signature is
    of the first keyword line before the cut that is not an awaiting template line (one with
    `awaiting the user` first)."""

    def app_line(raw: str) -> bool:
        found = host_evidence.LINE.match(raw)
        return bool(found) and found.group("subsystem") == host_evidence.APP_SUBSYSTEM

    def keyword_line(raw: str) -> bool:
        found = host_evidence.LINE.match(raw)
        return (bool(STAMP.match(raw)) and any(word in raw for word in AWAITING_KEYWORDS)
                and (not found or found.group("subsystem") == host_evidence.APP_SUBSYSTEM))

    lines = first_open.splitlines()
    app_lines = sum(1 for raw in lines if app_line(raw))
    keyword = [raw for raw in lines if keyword_line(raw)]
    after = 0 if cut is None else sum(
        1 for raw in text.splitlines() if keyword_line(raw) and raw[:19] >= cut)
    miss = bool(keyword) and not matched
    miss_signature = None
    if miss:
        unmatched = [raw for raw in keyword if not _is_awaiting_template(raw)]
        preferred = [raw for raw in unmatched if AWAITING_KEYWORDS[0] in raw] or unmatched
        miss_signature = signature(preferred[0]) if preferred else None
    return AwaitingLog(min(app_lines, 9999), min(len(keyword), 999), min(after, 999), miss,
                       miss_signature)


# This is a counts-only allowlist. Use the existing whole-message templates for Logger notices
# and the exact phase names from AppModel.RuntimeOpenPhase for its ColdStart OSSignposter event.
# The timeout notice is a view, not a separate App log marker.
NORESULT_NOTICES = (
    ("awaiting-user", "RuntimeOpen", host_evidence.TEMPLATES["runtime awaiting_user"]),
    ("sign-in-guard", "SignInGuard", host_evidence.TEMPLATES["sign_in guard"]),
    ("direct-open", "DirectPath", host_evidence.TEMPLATES["direct debug_open"]),
    ("direct-late-route", "DirectPath", host_evidence.TEMPLATES["direct late_route"]),
)
OPEN_PHASE_MARKERS = {
    "preparingRoute": "open-preparing-route", "connecting": "open-connecting",
    "authenticating": "open-authenticating", "loadingPage": "open-loading-page",
    "showingCached": "open-showing-cached", "showingCachedLive": "open-showing-cached-live",
    "cachedUnreachable": "open-cached-unreachable", "cachedOffline": "open-cached-offline",
    "awaitingUser": "open-awaiting-user", "documentLoaded": "open-document-loaded", "failed": "open-failed",
}
OPEN_STAGE = re.compile(r"\[[^\]\r\n]+, event\] runtime open stage: ([A-Za-z]+)")


def noresult_app_log(text: str, start: int, end: int) -> tuple[str, int]:
    """Fixed marker counts and total stamped App entries, inclusive of the recorded end second."""
    counts = dict.fromkeys([*(token for token, _, _ in NORESULT_NOTICES), *OPEN_PHASE_MARKERS.values()], 0)
    lo, hi = _local(start), _local(end)
    lines = 0
    for raw in text.splitlines():
        entry = host_evidence.LINE.fullmatch(raw)
        if not entry or entry["subsystem"] != host_evidence.APP_SUBSYSTEM or not lo <= raw[:19] <= hi:
            continue
        lines += 1
        message = entry["message"].rstrip()
        if entry["type"] == "Sp" and entry["category"] == "ColdStart":
            stage = OPEN_STAGE.fullmatch(message)
            token = OPEN_PHASE_MARKERS.get(stage[1]) if stage else None
            if token is not None:
                counts[token] += 1
        elif entry["type"] != "Sp":
            for token, category, template in NORESULT_NOTICES:
                if entry["category"] == category and template.fullmatch(message):
                    counts[token] += 1
                    break
    return ";".join(f"{token}:{min(n, 9)}" for token, n in counts.items()), min(lines, 99)


def crash_reports(directory: Path, since: float, until: float) -> list[int]:
    """Modification times (integer epoch seconds) of the WebKit Networking crash reports written in
    [since, until]: modern names and any other name alike; no name is returned."""
    times: list[int] = []
    if directory.is_dir():
        for path in directory.glob("*WebKit.Networking*"):
            try:
                modified = path.stat().st_mtime
            except OSError:
                continue
            if since <= modified <= until:
                times.append(int(modified))
    return sorted(times)


def _names(path: Path) -> set[str]:
    """Read one exact basename per NUL-delimited `find -print0` entry, even with line breaks."""
    data = path.read_bytes()
    if data and not data.endswith(b"\0"):
        raise ValueError("incomplete report list")
    return {os.fsdecode(entry.rsplit(b"/", 1)[-1]) for entry in data.split(b"\0") if entry}


# Classify a basename without printing any of it. Networking matches its modern prefix first,
# then the legacy embedded name; the remaining processes are identified by prefix alone.
NETWORKING_REPORT = "WebKit.Networking"
NETWORKING_PREFIX = re.compile(r"(?:com\.apple\.)?WebKit\.Networking")
CRASH_KIND_RULES = (
    ("xctest-runner", re.compile(r"(xctest|xctrunner|testmanagerd|AvibeRealGate)")),
    ("avibe-app", re.compile(r"Avibe(?![A-Za-z0-9])")),
    ("webkit-webcontent", re.compile(r"(com\.apple\.)?WebKit\.WebContent")),
    ("webkit-gpu", re.compile(r"(com\.apple\.)?WebKit\.GPU")),
    ("simulator-system", re.compile(r"(com\.apple\.)?(CoreSimulator|launchd_sim|SpringBoard|backboardd|assertiond|Simulator)")),
)
# The closed vocabulary, in the order a round prints it.
CRASH_KINDS = ("avibe-app", "webkit-networking", "webkit-networking-legacy-name", "webkit-webcontent", "webkit-gpu",
               "xctest-runner", "simulator-system", "other")


def crash_kind(name: str) -> str | None:
    """The closed kind of a report name, `None` for a name that is not a report."""
    if not name or name.startswith("."):
        return None
    if NETWORKING_PREFIX.match(name):
        return "webkit-networking"
    if NETWORKING_REPORT in name:
        return "webkit-networking-legacy-name"
    for kind, rule in CRASH_KIND_RULES:
        if rule.match(name):
            return kind
    return "other"


class NewReports:
    def __init__(self, modern: int, legacy: int, offsets: list[int] | None, kinds: list[str] | None = None) -> None:
        self.modern, self.legacy, self.offsets = modern, legacy, offsets
        self.kinds = kinds or []


def new_reports(names_dir: Path, seq: int, crash_dir: Path, start: int) -> NewReports | None:
    """The crash reports present after round `seq` and not before it (the lists hold every report of
    the directory): of those whose name contains ``WebKit.Networking`` anywhere (as before the kinds), modern names (`host_evidence.CRASH_NAME`, matched
    whole) and others counted apart, each one's modification time as integer seconds after `start`
    (sorted); and the distinct kinds of all of them (`CRASH_KINDS`, in that order). `None` when a list
    is missing."""
    try:
        new = _names(names_dir / f"after-{seq}.txt") - _names(names_dir / f"before-{seq}.txt")
    except (OSError, ValueError):
        return None
    # A Networking report is still any name that contains the words anywhere (a prefixed
    # `ExcUserFault_...` one too); the legacy-name kind does not change these counters.
    networking = {name for name in new if NETWORKING_REPORT in name}
    modern = sum(1 for name in networking if host_evidence.CRASH_NAME.fullmatch(name))
    offsets: list[int] = []
    for name in networking:
        try:
            offsets.append(int((crash_dir / name).stat().st_mtime) - start)
        except OSError:
            continue
    seen = {crash_kind(name) for name in new}
    return NewReports(min(modern, 999), min(len(networking) - modern, 999), sorted(offsets),
                      [kind for kind in CRASH_KINDS if kind in seen])


def _local(epoch: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


def _run(command: list[str]) -> str:
    return subprocess.run(command, capture_output=True, text=True, timeout=90, check=True).stdout


def round_log(simulator: str, start: int, end: int, run: Callable[[list[str]], str] = _run,
              *, signposts: bool = False) -> str:
    """The App subsystem's unified log between the round's start and end (2 s either side)."""
    if not re.fullmatch(r"[0-9A-Fa-f-]{36}", simulator):
        raise ValueError
    return run([
        "xcrun", "simctl", "spawn", simulator, "log", "show", "--style", "compact",
        "--start", _local(start - 2), "--end", _local(end + 2),
        *(["--signpost"] if signposts else []),
        "--predicate", f'subsystem == "{host_evidence.APP_SUBSYSTEM}"',
    ])


def job_log(simulator: str, job_start: int, now: int, run: Callable[[list[str]], str] = _run) -> str:
    """The App subsystem's unified log over the whole job, by `--last` (no wall-clock conversion), to
    cross-check the per-round windows."""
    if not re.fullmatch(r"[0-9A-Fa-f-]{36}", simulator):
        raise ValueError
    return run([
        "xcrun", "simctl", "spawn", simulator, "log", "show", "--style", "compact",
        "--last", host_evidence.log_last_argument(max(now - job_start, 0) + 60),
        "--predicate", f'subsystem == "{host_evidence.APP_SUBSYSTEM}"',
    ])


# `log show --style compact` for WebKit's Networking process: the stamp and the process id only.
NETWORKING_LINE = re.compile(
    r"^(?P<stamp>[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2})\.[0-9]+(?:[+-][0-9]{4})? +\S+ +"
    r"com\.apple\.WebKit\.Networking\[(?P<pid>[0-9]{1,9}):[0-9a-fA-F]+\]"
)


class Networking:
    def __init__(self, pids: int, restart: bool, counts: dict[str, int]) -> None:
        self.pids, self.restart, self.counts = pids, restart, counts


def networking_log(simulator: str, start: int, end: int, run: Callable[[list[str]], str] = _run) -> str:
    """WebKit Networking's unified log (info and debug included) between `start` and `end` (2 s either
    side)."""
    if not re.fullmatch(r"[0-9A-Fa-f-]{36}", simulator):
        raise ValueError
    return run([
        "xcrun", "simctl", "spawn", simulator, "log", "show", "--style", "compact", "--info", "--debug",
        "--start", _local(start - 2), "--end", _local(end + 2),
        "--predicate", 'process == "com.apple.WebKit.Networking"',
    ])


def analyze_networking(text: str, after: int, until: int | None = None) -> Networking:
    """Over the lines stamped before `until` (epoch seconds: the second open's start; `None` keeps
    every line): distinct process ids; a restart is more than one id among those stamped at or after
    `after` (epoch seconds: the instance row seen online, after the sign-in); and how many lines
    contain each of `NETWORKING_WORDS`. Lines `NETWORKING_LINE` does not read are ignored."""
    cut = _local(after)
    stop = None if until is None else _local(until)
    pids: set[str] = set()
    later: set[str] = set()
    counts = {name: 0 for name, _ in NETWORKING_WORDS}
    for raw in text.splitlines():
        found = NETWORKING_LINE.match(raw)
        if not found or (stop is not None and found["stamp"] >= stop):
            continue
        pids.add(found["pid"])
        if found["stamp"] >= cut:
            later.add(found["pid"])
        for name, word in NETWORKING_WORDS:
            if word in raw:
                counts[name] += 1
    return Networking(min(len(pids), 999), len(later) > 1, {name: min(n, 9999) for name, n in counts.items()})


MARKS = re.compile(r"(?P<list_at>[0-9]{9,11}) (?P<tap_at>[0-9]{9,11}) (?P<landed_at>[0-9]{9,11})")
SAMPLE = re.compile(r"(?P<at>[0-9]{9,11}) (?P<mtime>[0-9]{9,11}|none) (?P<count>[0-9]{1,4})")
FILES = re.compile(r"files (?P<webkit>[0-9]{1,4}) (?P<other>[0-9]{1,4})")


def _lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[:5000]
    except OSError:
        return []


def round_marks(names_dir: Path, seq: int) -> tuple[int, int, int] | None:
    """The round test's (list_at, tap_at, landed_at), when its one line matched whole."""
    lines = [line for line in _lines(names_dir / f"marks-{seq}.txt") if line.strip()]
    found = MARKS.fullmatch(lines[0]) if len(lines) == 1 else None
    return (int(found["list_at"]), int(found["tap_at"]), int(found["landed_at"])) if found else None


def cookie_file(names_dir: Path, seq: int, marks: tuple[int, int, int] | None,
                start: int) -> tuple[str, str, str, str]:
    """(``cookie_file_mtime_offsets``, ``webkit_cookie_file_counts``, ``webkit_cookie_files``,
    ``other_cookie_files``): at each mark, the first sample taken at or after it (its newest mtime
    as seconds after `start`, ``none`` while there was no file, and its file count; ``unknown`` when
    no sample came after it), ``unknown`` throughout without marks or samples; and the end line's
    two counts, ``unknown`` without one."""
    samples: list[tuple[int, str, int]] = []
    webkit = other = "unknown"
    for line in _lines(names_dir / f"cookie-{seq}.txt"):
        if found := SAMPLE.fullmatch(line):
            samples.append((int(found["at"]), found["mtime"], min(int(found["count"]), 999)))
        elif found := FILES.fullmatch(line):
            webkit, other = str(min(int(found["webkit"]), 999)), str(min(int(found["other"]), 999))
    if marks is None or not samples:
        return "unknown", "unknown", webkit, other
    offsets, counts = [], []
    for mark in marks:
        after = [(mtime, count) for at, mtime, count in samples if at >= mark]
        if not after:
            offsets.append("unknown")
            counts.append("unknown")
            continue
        mtime, count = after[0]
        offsets.append("none" if mtime == "none" else str(min(max(int(mtime) - start, -99999), 99999)))
        counts.append(str(count))
    return ";".join(offsets), ";".join(counts), webkit, other


def _median(values: list[int]) -> str:
    if not values:
        return "none"
    ordered = sorted(values)
    return str(ordered[(len(ordered) - 1) // 2])


def _bool(value: bool | None) -> str:
    return "unknown" if value is None else str(value).lower()


def report(records: list[Record], bad: int, simulator: str, crash_dir: Path, names_dir: Path, job_start: int,
           now: int, run: Callable[[list[str]], str] = _run) -> None:
    if not records:
        out("no rounds recorded")
    windows: list[tuple[int, int]] = []
    totals = {arm: {"n": 0, "workbench": 0, "signin": 0, "other": 0, "no_result": 0, "late_route": 0,
                    "networking_crash": 0, "legacy_crash": 0, "crash_kinds_unknown": 0,
                    **{f"crash_kind_{kind}": 0 for kind in CRASH_KINDS}, "second_workbench": 0, "second_signin": 0, "second_other": 0,
                    "first_load_direct": 0, "first_load_webkit": 0, "awaiting_cookie_false": 0,
                    "awaiting_cookie_true": 0, "awaiting_absent": 0} for arm in ARMS}
    noresult_by_stage = {arm: dict.fromkeys(STAGES, 0) for arm in ARMS}
    noresult_by_view = {arm: dict.fromkeys(NORESULT_VIEWS, 0) for arm in ARMS}
    cookie_totals = {arm: {"guard_ms": [], "guard_verified": 0, "guard_failed": 0, "guard_repeated": 0,
                           "guard_none": 0, "networking_restart": 0,
                           **{f"probe_{point}_cookie_true": 0 for point in POINTS}}
                     for arm in ARMS}
    # One `log show` that times out means a wedged simulator: no further call is made, so the
    # report cannot run for (rounds + 1) x the per-call limit.
    log_wedged = False
    for record in records:
        windows.append((record.start, record.end + CRASH_GRACE_SECONDS))
        findings: LogFindings | None = None
        log_markers = log_lines = "unknown" if record.no_result else "none"
        if not log_wedged:
            try:
                text = round_log(simulator, record.start, record.end, run, signposts=record.no_result)
                if record.no_result:
                    log_markers, line_count = noresult_app_log(text, record.start, record.end)
                    log_lines = str(line_count)
                    # Keep the existing diagnostics' log input unchanged by signpost collection.
                    text = "\n".join(raw for raw in text.splitlines()
                                     if not ((entry := host_evidence.LINE.match(raw)) and entry["type"] == "Sp"))
                findings = analyze_log(text, record.second_from)
            except subprocess.TimeoutExpired:
                log_wedged = True
            except Exception:  # noqa: BLE001 - never print an exception text
                findings = None
        try:
            crashes = new_reports(names_dir, record.seq, crash_dir, record.start)
        except Exception:  # noqa: BLE001
            crashes = None
        late = findings.late if findings else None
        ms = str(findings.ms) if findings and findings.ms is not None else "none"
        if crashes is None:
            crash_text = "networking_crash_new=unknown legacy_new=unknown crash_offsets=unknown"
        else:
            offsets = ";".join(str(n) for n in crashes.offsets[:10]) or "none"
            crash_text = (f"networking_crash_new={crashes.modern} legacy_new={crashes.legacy} "
                          f"crash_offsets={offsets}")
        path = findings.path_first_load if findings else "unknown"
        mode = findings.mode_seen if findings else "unknown"
        steps = ""
        if record.landed == "signin":
            steps = "".join(f"{name}={record.steps[name]} " for name in STEPS)
        out(
            f"round={record.k} arm={record.arm} row_online_after={record.row_online_after} landed={record.landed} other_view={record.other_view} "
            f"other_view_count={record.other_view_count} second={record.second} {steps}"
            f"path_first_load={path} mode_seen={mode} late_route={_bool(late)} ms={ms} "
            f"{crash_text} fresh={record.fresh} test={'passed' if record.ok else 'failed'} "
            f"stage={record.stage} start={record.start} end={record.end}"
        )
        if findings is None:
            awaiting_state = "unknown"
            awaiting_text = " ".join(f"{name}=none" for name in AWAITING_FIELDS)
        elif findings.awaiting is None:
            awaiting_state = "absent"
            awaiting_text = " ".join(f"{name}=none" for name in AWAITING_FIELDS)
        else:
            awaiting_state = "present"
            awaiting_text = " ".join(f"{name}={findings.awaiting[name]}" for name in AWAITING_FIELDS)
        out(f"awaiting round={record.k} arm={record.arm} awaiting_line={awaiting_state} {awaiting_text}")
        if record.landed == "signin":
            out(f"controls round={record.k} arm={record.arm} "
                + " ".join(f"{name}={record.controls[name]}" for name in CONTROLS))
            window = min(max((record.second_from or record.end) - record.start, 0), 9999)
            head = f"awaiting_log round={record.k} arm={record.arm} log_window_s={window}"
            if findings is None or findings.awaiting_log is None:
                out(f"{head} unified log unavailable")
            else:
                log = findings.awaiting_log
                out(f"{head} app_log_lines_in_window={log.app_lines} awaiting_keyword_lines={log.keyword_lines} "
                    f"awaiting_keyword_after_cut={log.keyword_after_cut} "
                    f"awaiting_template_miss={str(log.template_miss).lower()} signature={log.miss_signature or 'none'}")
        if findings is None:
            out(f"shape round={record.k} arm={record.arm} unified log unavailable")
        else:
            out(f"shape round={record.k} arm={record.arm} keyword_lines={findings.keyword_lines} "
                f"template_matches={findings.template_matches}")
        cookies = findings.cookies if findings else None
        marks = round_marks(names_dir, record.seq)
        networking: Networking | None = None
        if not log_wedged:
            try:
                after = marks[0] if marks else record.start
                # The first open's part of the round: up to the second open's start, when there was one,
                # and for a sign-in landing up to when the sign-in was first seen.
                until = record.second_from or record.end
                cut = record.second_from
                if record.landed == "signin" and marks and marks[2] < until:
                    cut = until = marks[2]
                networking = analyze_networking(networking_log(simulator, record.start, until, run), after, cut)
            except subprocess.TimeoutExpired:
                log_wedged = True
            except Exception:  # noqa: BLE001 - never print an exception text
                networking = None
        try:
            mtimes, counts, webkit, other = cookie_file(names_dir, record.seq, marks, record.start)
        except Exception:  # noqa: BLE001
            mtimes, counts, webkit, other = "unknown", "unknown", "unknown", "unknown"
        if cookies is None:
            probe_text = " ".join(f"probe_{name}=unknown" for name in ("signin", "tap", "first_load"))
            guard_text = "unknown"
        else:
            probe_text = " ".join(f"probe_{name}={cookies.probes.get(point, 'none')}"
                                  for name, point in zip(("signin", "tap", "first_load"), POINTS))
            guard_text = ":".join(map(str, cookies.guard)) if cookies.guard else "none"
        if networking is None:
            networking_text = ("networking_pids=unknown networking_restart=unknown "
                               + " ".join(f"{name}=unknown" for name, _ in NETWORKING_WORDS))
        else:
            networking_text = (f"networking_pids={networking.pids} networking_restart={_bool(networking.restart)} "
                               + " ".join(f"{name}={networking.counts[name]}" for name, _ in NETWORKING_WORDS))
        out(f"cookies round={record.k} arm={record.arm} {probe_text} sign_in_guard={guard_text} "
            f"{networking_text} cookie_file_mtime_offsets={mtimes} webkit_cookie_file_counts={counts} "
            f"webkit_cookie_files={webkit} other_cookie_files={other}")
        out(f"crashes round={record.k} arm={record.arm} crash_kinds="
            + ("unknown" if crashes is None else ";".join(crashes.kinds) or "none"))
        out(f"noresult round={record.k} arm={record.arm} noresult_view={record.noresult_view} "
            f"noresult_view_count={record.noresult_view_count} noresult_app_log={log_markers} "
            f"noresult_app_log_lines={log_lines}")
        cookie_total = cookie_totals[record.arm]
        if cookies is not None:
            for point in POINTS:
                if cookies.probes.get(point, "").startswith("1:"):
                    cookie_total[f"probe_{point}_cookie_true"] += 1
            if cookies.guard is None:
                cookie_total["guard_none"] += 1
            else:
                verified, repeated, guard_ms = cookies.guard
                cookie_total["guard_ms"].append(guard_ms)
                cookie_total["guard_verified" if verified == "true" else "guard_failed"] += 1
                cookie_total["guard_repeated"] += 1 if repeated == "true" else 0
        if networking is not None and networking.restart:
            cookie_total["networking_restart"] += 1
        total = totals[record.arm]
        if record.no_result:
            total["no_result"] += 1
            noresult_by_stage[record.arm][record.stage] += 1
            noresult_by_view[record.arm][record.noresult_view] += 1
        else:
            total["n"] += 1
            total[record.landed] += 1
        total["late_route"] += 1 if late else 0
        if not record.no_result and record.landed == "signin":
            if record.second in SECOND:
                total[f"second_{record.second}"] += 1
            if awaiting_state == "absent":
                total["awaiting_absent"] += 1
            elif awaiting_state == "present":
                total[f"awaiting_cookie_{findings.awaiting['b_has_avibe_session']}"] += 1
        if path in ("direct", "webkit"):
            total[f"first_load_{path}"] += 1
        # A round counts as a crash round by the name's own meaning: a modern-named report is
        # `networking_crash`; one with only another name is `legacy_crash`.
        if crashes is None:
            total["crash_kinds_unknown"] += 1
        else:
            for kind in crashes.kinds:
                total[f"crash_kind_{kind}"] += 1
        if crashes and crashes.modern:
            total["networking_crash"] += 1
        elif crashes and crashes.legacy:
            total["legacy_crash"] += 1
    try:
        if log_wedged:
            raise ValueError
        whole = analyze_log(job_log(simulator, job_start, now, run))
        out(f"shape job keyword_lines={whole.keyword_lines} template_matches={whole.template_matches}")
    except Exception:  # noqa: BLE001
        out("shape job unified log unavailable")
    for arm in ARMS:
        t = totals[arm]
        out(f"arm={arm} n={t['n']} signin={t['signin']} workbench={t['workbench']} other={t['other']} "
            f"late_route={t['late_route']} networking_crash={t['networking_crash']} legacy_crash={t['legacy_crash']} no_result={t['no_result']} "
            f"second_workbench={t['second_workbench']} second_signin={t['second_signin']} "
            f"second_other={t['second_other']} first_load_direct={t['first_load_direct']} "
            f"first_load_webkit={t['first_load_webkit']} awaiting_cookie_false={t['awaiting_cookie_false']} "
            f"awaiting_cookie_true={t['awaiting_cookie_true']} awaiting_absent={t['awaiting_absent']}")
        out(f"crash_kinds arm={arm} " + " ".join(f"{kind}={t[f'crash_kind_{kind}']}" for kind in CRASH_KINDS)
            + f" unknown={t['crash_kinds_unknown']}")
        by_stage = ";".join(f"{stage}:{n}" for stage, n in noresult_by_stage[arm].items())
        by_view = ";".join(f"{view}:{n}" for view, n in noresult_by_view[arm].items())
        out(f"noresult arm={arm} by_stage={by_stage} by_view={by_view}")
        c = cookie_totals[arm]
        worst = str(max(c["guard_ms"])) if c["guard_ms"] else "none"
        # The target: at most one sign-in landing in eight measured rounds.
        met = t["n"] > 0 and t["signin"] * 8 <= t["n"]
        out(f"cookies arm={arm} n={t['n']} signin={t['signin']} workbench={t['workbench']} "
            f"guard_ms_median={_median(c['guard_ms'])} guard_ms_worst={worst} guard_verified={c['guard_verified']} "
            f"guard_failed={c['guard_failed']} guard_repeated={c['guard_repeated']} guard_none={c['guard_none']} "
            + " ".join(f"probe_{point}_cookie_true={c[f'probe_{point}_cookie_true']}" for point in POINTS)
            + f" networking_restart={c['networking_restart']} met={str(met).lower()}")
    try:
        outside = [t for t in crash_reports(crash_dir, job_start, now)
                   if not any(lo <= t <= hi for lo, hi in windows)]
        out(f"crash_outside_rounds={len(outside)}")
    except Exception:  # noqa: BLE001
        out("crash_outside_rounds=unknown")
    if bad:
        out(f"unmatched record lines={bad}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    sub = parser.add_subparsers(dest="command")
    plan = sub.add_parser("plan", add_help=False)
    plan.add_argument("--rounds", required=True)
    rep = sub.add_parser("report", add_help=False)
    rep.add_argument("--records", required=True)
    rep.add_argument("--names", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        out("usage: plan --rounds N | report --records FILE --names DIR")
        return 2
    if args.command == "plan":
        # The only command that may fail: an out-of-range input stops the run before anything else.
        if not re.fullmatch(r"[0-9]{1,2}", args.rounds or "") or not 1 <= int(args.rounds) <= MAX_ROUNDS:
            out(f"rounds must be an integer 1..{MAX_ROUNDS}")
            return 2
        for k, arm in round_order(int(args.rounds)):
            print(f"{k} {arm}")
        return 0
    if args.command == "report":
        try:
            text = Path(args.records).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        try:
            records, bad = parse_records(text)
            now = int(time.time())
            try:
                job_start = int(os.environ.get("JOB_START_EPOCH", ""))
            except ValueError:
                job_start = now - 3 * 3600
            crash_dir = Path(os.environ.get("CRASH_REPORT_DIR") or Path.home() / "Library/Logs/DiagnosticReports")
            report(records, bad, os.environ.get("SIMULATOR_ID", ""), crash_dir, Path(args.names), job_start, now)
        except Exception:  # noqa: BLE001 - never print an exception text
            out("report unavailable")
        return 0
    out("usage: plan --rounds N | report --records FILE --names DIR")
    return 2


if __name__ == "__main__":
    sys.exit(main())
