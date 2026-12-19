"""Pure XCTest catalog, execution, and xcresult helpers shared by iOS gates."""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from ios.scripts.show_home_fixture import show_home_env

SCHEMES = {"AvibeTests": "Avibe", "AvibeSheetFixtureTests": "AvibeSheetFixture"}
MASTER_INTEROP = "AvibeTests/DirectIrohInteropTests"


@contextmanager
def fixture_env(required, env, temp):
    with show_home_env(required, env, temp) as home_env:
        with sharing_fixture_env(required, home_env, temp) as child_env:
            yield child_env


@contextmanager
def sharing_fixture_env(required, env, temp):
    child_env = dict(env)
    if any(s.startswith("AvibeTests/NativeScreenCaptureTests/") for s in required):
        child_env["TEST_RUNNER_AVIBE_NATIVE_CAPTURES"] = "1"
    if not any(s.startswith("AvibeTests/ShowShareForegroundTests/") for s in required):
        yield child_env
        return
    # The repository fixture owns two disposable loopback listeners. Wait for its
    # own readiness record, not a fixed port or a process-wide environment value.
    with tempfile.TemporaryDirectory(dir=temp) as directory:
        report = Path(directory) / "ready.json"
        proc = subprocess.Popen(["node", "ios/scripts/show_share_foreground.mjs", "--report-file", str(report)])
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    ready = json.loads(report.read_text())
                except (FileNotFoundError, json.JSONDecodeError):
                    time.sleep(0.1)
                    continue
                if ready.get("pid") != proc.pid or not re.fullmatch(
                    r"http://127\.0\.0\.1:[1-9]\d{0,4}", ready.get("url", "")
                ):
                    raise ValueError("Invalid Show foreground fixture readiness")
                child_env["TEST_RUNNER_AVIBE_I1_FOREGROUND_ORIGIN"] = ready["url"]
                break
            else:
                raise RuntimeError("Show foreground fixture did not become ready")
            yield child_env
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def enumeration(report, target):
    if report.get("errors") != [] or len(report.get("values", [])) != 1:
        raise ValueError("Invalid XCTest enumeration")
    (config,) = report["values"]

    def ids(key):
        result = set()
        for row in config[key]:
            identifier = row["identifier"].removesuffix("()")
            if identifier.split("/")[0] != target or len(identifier.split("/")) != 3:
                raise ValueError(f"Unexpected {target} test identity: {identifier}")
            if identifier in result:
                raise ValueError(f"Duplicate enumerated XCTest: {identifier}")
            result.add(identifier)
        return result

    enabled, disabled = ids("enabledTests"), ids("disabledTests")
    if not enabled or enabled & disabled:
        raise ValueError(f"Missing or ambiguous enumeration for {target}")
    return enabled, disabled


# Only diagnostics from this enumeration process (or its own errors array),
# never test identifiers, earlier build output or later execution failures.
ENUM_HOST_DEATH = re.compile(
    r"Mach error -308 - \(ipc/mig\) server died|"
    r"\b(?:test runner(?: process)?|test host(?: process)?) (?:crashed|died|exited unexpectedly)\b|"
    r"\blost connection to (?:the )?test (?:runner|host)\b",
    re.I,
)


# Match explicit fatal records, not words like "Finished with error" in the
# launch report above. Apply the same cause policy to these and catalog.errors.
ENUM_FATAL_LINE = re.compile(r"^\s*(?:xcodebuild:\s*)?(?:fatal\s+)?error:\s*(.*)$", re.I)


def enumerate_tests(common, target, temp):
    for attempt in (1, 2):
        with tempfile.TemporaryDirectory(dir=temp) as directory:
            catalog = Path(directory) / "catalog.json"
            cmd = [
                *common,
                "test-without-building",
                "-enumerate-tests",
                "-test-enumeration-style",
                "flat",
                "-test-enumeration-format",
                "json",
                "-test-enumeration-output-path",
                str(catalog),
            ]
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            print(proc.stdout, end="", flush=True)
            # A catalog with entries must stand on its own. Never turn an
            # identity/schema/configuration failure into an infrastructure retry.
            report = json.loads(catalog.read_text()) if catalog.is_file() else None
            errors = report.get("errors") if isinstance(report, dict) else None
            if errors:
                print(
                    f"{target} enumeration attempt {attempt}: catalog errors: {json.dumps(errors)[:1200]}", flush=True
                )
            if catalog.is_file() and not (isinstance(report, dict) and isinstance(errors, list)):
                raise ValueError(f"{target} enumeration attempt {attempt}: malformed catalog")
            values = report.get("values", []) if report is not None else []
            if values != []:
                result = enumeration(report, target)
                proc.check_returncode()
                return result

            # No catalog, or explicitly no values: only known discovery errors
            # are compatible with a host crash. A separate error vetoes recovery.
            diagnostic = proc.stdout
            fatal_messages = [match[1] for line in proc.stdout.splitlines() if (match := ENUM_FATAL_LINE.match(line))]
            for error in [*(errors or []), *fatal_messages]:
                if not isinstance(error, str) or not (
                    ENUM_HOST_DEATH.fullmatch(error.strip().rstrip(".")) or error == "Unable to enumerate"
                ):
                    raise ValueError(
                        f"{target} enumeration attempt {attempt}: independent or unknown fatal diagnostic: {str(error)[:300]}"
                    )
                diagnostic += "\n" + error
            signature = ENUM_HOST_DEATH.search(diagnostic)
            if attempt == 2 or not signature:
                proc.check_returncode()
                raise ValueError(f"{target} enumeration attempt {attempt}: no valid catalog")
            note = f'{target}: enumeration host failure ({signature[0]}); retrying enumeration once before tests.'
            print(note, flush=True)
            with (temp / 'native-enumeration-retry.txt').open('a') as evidence:
                print(note, file=evidence)


def verify_assigned(outcomes, assigned, required, stalled):
    """Classify terminal receipts for a shard, or for both shards of a target.

    A zero-exit driver may report an incidental skip or expected failure. The
    exit-65 stall policy admits only Passed/Skipped beside nominated failures;
    required (including isolated retries) must pass unless awaiting recovery.
    None of these non-passing outcomes is positive evidence.
    """
    if outcomes.keys() != assigned or not (required | stalled) <= assigned:
        raise ValueError('Result and assigned methods differ')
    for method, result in outcomes.items():
        if method in stalled:
            allowed = ('Failed',)
        elif method in required:
            allowed = ('Passed',)
        elif stalled:
            allowed = ('Passed', 'Skipped')
        else:
            allowed = ('Passed', 'Skipped', 'Expected Failure')
        if result not in allowed:
            raise ValueError(f'{method}: {result!r} not allowed; expected {allowed}')


def verify(report, target, required, *, stalled=frozenset(), isolated=False, assigned=None):
    """Target, test identity and outcome must all come from the same result bundle."""
    cases = defaultdict(list)

    def visit(node, bundle=None):
        kind = node["nodeType"]
        if kind in ("Unit test bundle", "UI test bundle"):
            bundle = node["name"]
        if kind == "Test Case" and (isolated or stalled or assigned is not None) and bundle != target:
            raise ValueError(f"Unexpected XCTest bundle: {bundle}")
        if kind == "Test Case" and bundle == target:
            identifier = node["nodeIdentifier"].removesuffix("()")
            cases[f"{target}/{identifier}"].append(node.get("result"))
        for child in node.get("children", []):
            visit(child, bundle)

    for node in report["testNodes"]:
        visit(node)
    if assigned is not None or isolated:
        if any(len(results) != 1 for results in cases.values()):
            raise ValueError('Duplicate XCTest receipt')
        outcomes = {method: results[0] for method, results in cases.items()}
        verify_assigned(outcomes, required if isolated else assigned, required, stalled)
        return outcomes
    # The unsharded selector still relies on xcodebuild's overall exit status
    # and checks its named contracts. It has no exact assignment inventory.
    if stalled:
        # A log can nominate a retry, never excuse an absent receipt or a
        # second failure. Broad selections can include unrelated opt-in skips.
        other = {s for s, outcomes in cases.items() if outcomes not in (["Passed"], ["Skipped"])}
        if other != stalled or any(cases[s] != ["Failed"] for s in stalled):
            raise ValueError(f"xcresult failures do not match the simulator stall: {sorted(other)}")
    elif not any("Passed" in results for results in cases.values()):
        raise ValueError(f"No passing {target} cases in xcresult")
    missing = sorted(s for s in required - stalled if cases.get(s) != ["Passed"])
    if missing:
        raise ValueError(f"Missing, skipped, duplicate or failed required XCTest: {missing}")
    return {method: results[0] for method, results in cases.items() if len(results) == 1}


def run_logged(command, env, log):
    """Persist the entire stream, independently of the runner console."""
    with log.open('wb') as saved, subprocess.Popen(
        command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    ) as child:
        with child.stdout as output:
            shutil.copyfileobj(output, saved)
        code = child.wait()
        saved.flush()
        os.fsync(saved.fileno())
    # Only replay after the producer and evidence file are finished. The native
    # runner is POSIX. A slow or closed Actions console must not delay the
    # verdict indefinitely, nor be mistaken for a failed write to the log.
    if os.name == 'posix':
        with log.open('rb') as source:
            try:
                subprocess.run(['cat'], stdin=source, timeout=2, check=False)
            except subprocess.TimeoutExpired:
                pass
    return subprocess.CompletedProcess(command, code)
