#!/usr/bin/env python3
"""Validate the dispatch, check synthetic XCTest evidence, and publish closed step records."""

from __future__ import annotations

import base64
from datetime import datetime
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import plistlib
import re
import runpy
import secrets
import shutil
import stat
import sys
from typing import BinaryIO, Iterator, NamedTuple
from xml.parsers.expat import ExpatError
import zlib

try:
    from compression import zstd
except ImportError:
    zstd = None

STEPS = (
    "signin_password", "list_instance", "open_instance", "open_conversation",
    "send_message", "agent_reply", "voice_consent", "account_and_data", "privacy_policy",
    "delete_account_entry",
)
FAILURES = {
    "signin_password": "config not_hittable not_signed_in password_field_not_focused",
    "list_instance": "not_found",
    "open_instance": "not_hittable wrong_landing",
    "open_conversation": "new_conversation_unavailable",
    "send_message": "not_hittable no_bubble",
    "agent_reply": "no_reply",
    "voice_consent": "wrong_landing",
    "account_and_data": "not_hittable not_found",
    "privacy_policy": "not_hittable not_found",
    "delete_account_entry": "not_found",
}
PREFIX = b"[rehearsal] "
RECEIPT = PREFIX + b"synthetic_input=received"
EXPECTED_FAILURE = PREFIX + b"synthetic_case=expected_failure"
LINE = re.compile(
    rb"\[rehearsal\] step=(" + b"|".join(step.encode("ascii") for step in STEPS)
    + rb") result=(passed|failed|skipped) ms=(0|[1-9][0-9]{0,5}) "
    rb"detail=(ok|config|not_hittable|not_signed_in|password_field_not_focused|not_found|wrong_landing|no_bubble|no_reply|"
    rb"new_conversation_unavailable|unavailable|consent_state_unproven|consent_granted|"
    rb"after_failure|test_issue)"
)
VOICE_STEP = "voice_transcribe"
VOICE_LINE = re.compile(
    rb"\[rehearsal\] step=voice_transcribe result=(passed|failed|skipped) "
    rb"http=(0|[1-5][0-9]{2}) chars=(0|[1-9][0-9]{0,2}) words_match=(true|false) ms=(0|[1-9][0-9]{0,5}) "
    rb"detail=(ok|consent_not_granted|asr_unavailable|missing_password|signin_failed|interaction_required|"
    rb"oidc|instance_not_listed|rate_limited|http_error|network|protocol|timeout|audio_failed|empty_transcript|"
    rb"words_mismatch|internal)"
)
LINE_LIMIT = 256
MAX_LOG = 32 * 1024 * 1024
PREFLIGHT_TEST = "ReviewRehearsalUITests/testPasswordPreflight()"
SECURE_TYPING = re.compile(r"Type .+ into (?:\"[^\"\r\n]+\" )?SecureTextField")


def allowed_origin(value: str) -> bool:
    # No URL normalization: reject credentials, port, other hosts, paths, escapes and whitespace.
    return value in ("https://demo-app.avibe.bot", "https://demo-app.avibe.bot/")


def private_lines(stream: BinaryIO) -> Iterator[bytes]:
    """Read LF-delimited private records; do not treat control bytes as separators."""
    total = 0
    while raw := stream.readline(LINE_LIMIT + 1):
        total += len(raw)
        candidate = raw.startswith(PREFIX)
        if len(raw) > LINE_LIMIT and not raw.endswith(b"\n"):
            # Drain overlong physical lines without considering any continuation a candidate.
            while raw and not raw.endswith(b"\n") and total <= MAX_LOG:
                raw = stream.readline(LINE_LIMIT + 1)
                total += len(raw)
            if candidate:
                yield b""
        elif candidate:
            yield raw.removesuffix(b"\n") if raw.endswith(b"\n") else b""
        if total > MAX_LOG:
            raise ValueError


def read_steps(stream: BinaryIO) -> list[tuple[str, int, str]]:
    records = []
    failed = False
    for raw in private_lines(stream):
        match = LINE.fullmatch(raw)
        if match is None or len(records) >= len(STEPS):
            break
        step, result, ms, detail = (field.decode("ascii") for field in match.groups())
        if step != STEPS[len(records)]:
            break
        if failed:
            valid = (result, detail) == ("skipped", "after_failure")
        elif result == "passed":
            valid = detail == "ok"
        elif result == "failed":
            valid = detail == "test_issue" or detail in FAILURES[step].split()
        else:
            valid = step == "voice_consent" and detail in ("unavailable", "consent_state_unproven", "consent_granted")
        if not valid:
            break
        failed |= result == "failed"
        records.append((result, int(ms), detail))
    else:
        return records
    # A duplicate or unexpected candidate following a complete passing report invalidates it.
    if len(records) == len(STEPS) and not failed:
        records.pop()
    return records


def read_voice(log: Path, preflight: str, status: str) -> tuple[str, int, int, str, int, str]:
    def failure(detail):
        return "failed", 0, 0, "false", 0, detail

    if preflight != "success":
        return failure("preflight_blocked")
    try:
        with log.open("rb") as stream:
            raw = stream.read(LINE_LIMIT + 1)
        match = VOICE_LINE.fullmatch(raw[:-1]) if raw.endswith(b"\n") else None
        if not match:
            return failure("missing_evidence")
        result, http, chars, words, ms, detail = (field.decode("ascii") for field in match.groups())
        http, chars, ms = int(http), int(chars), int(ms)
        success = 200 <= http < 300
        if result == "passed":
            valid = detail == "ok" and success and words == "true" and chars >= 13
        elif result == "skipped":
            valid = detail == "consent_not_granted" and (success or http == 403) and words == "false" and chars == 0
        elif words != "false":
            valid = False
        elif detail == "words_mismatch":
            valid = success and chars > 0
        else:
            valid = chars == 0 and (
                (detail in {"network", "timeout", "audio_failed", "missing_password", "internal"} and http == 0)
                or (detail == "empty_transcript" and (success or http == 422))
                or (detail in {"asr_unavailable", "instance_not_listed"} and success)
                or (detail == "rate_limited" and http == 429)
                or (detail == "interaction_required" and http in {200, 302, 303, 307, 308, 403})
                or (detail in {"signin_failed", "oidc", "http_error"} and http >= 100)
                or detail == "protocol"
            )
        if (not valid or status not in {"success", "failure"}
                or (status == "failure" and result != "failed")):
            return failure("missing_evidence")
        return result, http, chars, words, ms, detail
    except OSError:
        return failure("missing_evidence")


def report(directory: Path, preflight: str, voice_status: str, status: str, password_scan: str) -> int:
    voice, http, chars, words, ms, detail = read_voice(directory / "voice.log", preflight, voice_status)
    print(f"[rehearsal] step={VOICE_STEP} result={voice} http={http} chars={chars} "
          f"words_match={words} ms={ms} detail={detail}", flush=True)
    records = []
    diagnostic = "missing_evidence"
    if preflight == "success" and voice_status == "success" and password_scan == "false":
        try:
            with (directory / "safe-rehearsal.log").open("rb") as stream:
                records = read_steps(stream)
        except (OSError, ValueError):
            pass
        if status != "passed":
            diagnostic = "test_error"
            if len(records) == len(STEPS) and all(result != "failed" for result, _, _ in records):
                records.pop()  # A runner failure after the last line must not yield a green run.
    ui_failure = "none"
    ui_blocked = preflight != "success" or voice_status != "success"
    if password_scan != "false" and not ui_blocked:
        diagnostic = "password_scan_blocked"
    for index, step in enumerate(STEPS):
        if ui_blocked or ui_failure != "none":
            result, ms, detail = "skipped", 0, "after_failure"
        elif index < len(records):
            result, ms, detail = records[index]
        else:
            result, ms, detail = "failed", 0, diagnostic
        if result == "failed":
            ui_failure = step
        print(f"[rehearsal] step={step} result={result} ms={ms} detail={detail}", flush=True)
    failed_step = VOICE_STEP if voice == "failed" else ui_failure
    overall = "passed" if failed_step == "none" else "failed"
    print(f"[rehearsal] overall={overall} failed_step={failed_step}", flush=True)
    return int(failed_step != "none")


def password_patterns(secret: str) -> tuple[bytes, ...]:
    return tuple(secret.encode(codec) for codec in ("utf-8", "utf-16-le", "utf-16-be"))


FILE_LIMIT = 64 * 1024 * 1024
BUNDLE_LIMIT = 512 * 1024 * 1024
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
UNSUPPORTED_ARCHIVES = (b"PK\x03\x04", b"PK\x05\x06", b"BZh", b"\xfd7zXZ\0", b"\x04\x22\x4d\x18", b"bvx2")
OBJECT_HASH = re.compile(r"0~[a-zA-Z0-9_-]{86}==")
# Structured types understood by this reader. Unknown types stop the gate
# rather than silently treating a new object grammar as an exported file.
CAS_TYPES = frozenset("""
ActionAbstractTestSummary ActionDeviceRecord ActionPlatformRecord ActionRecord ActionResult
ActionRunDestinationRecord ActionSDKRecord ActionTestSummaryIdentifiableObject Array IssueSummary
ActionTestActivitySummary ActionTestAttachment ActionTestFailureSummary ActionTestIssueSummary ActionTestMetadata
ActionTestPlanRunSummaries ActionTestPlanRunSummary ActionTestSummary ActionTestSummaryGroup ActionTestableSummary
ActionsInvocationMetadata ActionsInvocationRecord ActivityLogCommandInvocationSection ActivityLogMajorSection
ActivityLogMessage ActivityLogSection ActivityLogUnitTestSection Bool CodeCoverageInfo Date DocumentLocation Double
EntityIdentifier Int Reference ResultIssueSummaries ResultMetrics SourceCodeContext SourceCodeFrame
SourceCodeLocation SourceCodeSymbolInfo String TestFailureIssueSummary TestIssueSummary TypeDefinition
""".split())
# Xcode exports these untyped references as the indicated CAS entry kind, not as
# arbitrary structured objects. Directory manifests describe their own children.
EXPORT_FIELDS = {
    ("CodeCoverageInfo", "archiveRef"): "directory",
    ("CodeCoverageInfo", "reportRef"): "file",
    ("ActionResult", "diagnosticsRef"): "directory",
    ("ActionTestAttachment", "payloadRef"): "file",
}
TYPED_FIELDS = {
    ("ActionsInvocationRecord", "metadataRef"): "ActionsInvocationMetadata",
    ("ActionResult", "logRef"): "ActivityLogSection",
    ("ActionResult", "testsRef"): "ActionTestPlanRunSummaries",
    ("ActionTestMetadata", "summaryRef"): "ActionTestSummary",
}


def compression_kind(data: bytes) -> str | None:
    if data.startswith(ZSTD_MAGIC) or len(data) >= 4 and data[0] & 0xF0 == 0x50 and data[1:4] == b"*M\x18":
        return "zstd"
    if data.startswith(b"\x1f\x8b"):
        return "gzip"
    if len(data) >= 2 and data[0] & 0x0F == 8 and data[0] <= 0x78 and int.from_bytes(data[:2], "big") % 31 == 0:
        return "zlib"
    if data.startswith(UNSUPPORTED_ARCHIVES):
        raise ValueError
    return None


def decompressed(data: bytes, kind: str, budget: list[int]) -> bytes:
    """Decode whole frames, including concatenated frames; never accept truncation or trailing junk."""
    chunks = bytearray()
    while data:
        capacity = min(FILE_LIMIT - len(chunks), budget[0])
        if capacity <= 0 or compression_kind(data) != kind:
            raise ValueError
        if kind == "zstd":
            if zstd is None:
                raise ValueError
            decoder = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 26})
            try:
                chunk = decoder.decompress(data, capacity + 1)
            except zstd.ZstdError:
                raise ValueError from None
        else:
            decoder = zlib.decompressobj(31 if kind == "gzip" else 15)
            chunk = decoder.decompress(data, capacity + 1)
        if not decoder.eof or len(chunk) > capacity:
            raise ValueError
        chunks.extend(chunk)
        budget[0] -= len(chunk)
        data = decoder.unused_data
    return bytes(chunks)


def unpack_and_scan(data, secret, patterns, budget):
    """Return the innermost bytes, or None on a hit at any layer."""
    for depth in range(4):
        if any(pattern in data for pattern in patterns):
            return None
        kind = compression_kind(data)
        if kind is None:
            return None if scan_decoded_strings(data, secret) else data
        if depth == 3:
            raise ValueError("Too many compression layers")
        data = decompressed(data, kind, budget)
    raise ValueError("Unreachable compression depth")


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate serialized field")
    return fields


class UniquePlistFields(dict):
    def __setitem__(self, key, value):
        if key in self:
            raise ValueError("Duplicate plist field")
        super().__setitem__(key, value)


def scan_decoded_strings(data, secret) -> bool:
    stripped = data.lstrip()
    if stripped.startswith((b"{", b"[")) and not stripped.startswith((b"[S", b"[T")):
        # Use the ordinary parser only for detection; the manifest below has
        # its own strict validation. JSON exports can contain escaped secrets.
        try:
            value = json.loads(data, object_pairs_hook=unique_fields)
        except json.JSONDecodeError:
            pass  # A raw text export may start with a bracket; its bytes were scanned.
        else:
            return any(secret in item for item in json_strings(value))
    elif data.startswith(b"bplist00") or stripped.startswith(b"<?xml"):
        try:
            value = plistlib.loads(data, dict_type=UniquePlistFields)
        except plistlib.InvalidFileException:
            if data.startswith(b"bplist00") or b"<plist" in stripped[:256]:
                raise
        else:
            return any(secret in item for item in json_strings(value))
    return False


def read_for_scan(path: Path, budget: list[int]) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > min(FILE_LIMIT, budget[0]):
        raise ValueError
    with path.open("rb") as stream:
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size:
        raise ValueError
    budget[0] -= len(data)
    return data


def result_paths(bundle: Path) -> list[Path]:
    if not bundle.is_dir() or bundle.is_symlink():
        raise ValueError
    paths = []
    for root, directories, files in os.walk(bundle, onerror=raise_walk_error):
        if any((Path(root) / name).is_symlink() for name in directories):
            raise ValueError
        paths.extend(Path(root) / name for name in files)
        if len(paths) > 10_000:
            raise ValueError
    return paths


@lru_cache(maxsize=1)
def cas_parsers():
    # The workflow copies this stdlib-only helper from its own trusted Git
    # revision. Use a fixed sibling path even under Python's isolated mode.
    try:
        module = runpy.run_path(str(Path(__file__).with_name("xctest_stall_retry.py")))
        return module["parse_xcresult_cas_object"], module["parse_xcresult_cas_refs"]
    except (ImportError, KeyError, SyntaxError) as error:
        raise ValueError("Unavailable CAS reader") from error


def object_id(value) -> str:
    if not isinstance(value, str) or not OBJECT_HASH.fullmatch(value):
        raise ValueError("Unknown CAS ID format")
    if base64.urlsafe_b64encode(base64.urlsafe_b64decode(value[2:])).decode("ascii") != value[2:]:
        raise ValueError("Noncanonical CAS ID")
    return value


def index_root(metadata) -> str:
    if (not isinstance(metadata, dict) or not isinstance(metadata.get("rootId"), dict)
            or set(metadata["rootId"]) != {"hash"} or metadata.get("version") != {"major": 3, "minor": 60}
            or metadata.get("storage") != {"backend": "fileBacked2", "compression": "standard"}
            or metadata.get("externalLocations") != []):
        raise ValueError("Unsupported xcresult store")
    return object_id(metadata["rootId"]["hash"])


def tagged(node, kind: str) -> bool:
    return isinstance(node, dict) and node.get("_type") == kind


def cas_string(node) -> str:
    if not tagged(node, "String") or set(node) != {"_type", "_v"} or not isinstance(node["_v"], str):
        raise ValueError("Invalid CAS string")
    return node["_v"]


def type_definition(node) -> str:
    if not tagged(node, "TypeDefinition") or set(node) - {"_type", "name", "supertype"}:
        raise ValueError("Invalid reference target type")
    kind = cas_string(node.get("name"))
    if kind not in CAS_TYPES:
        raise ValueError("Unknown reference target type")
    if "supertype" in node:
        type_definition(node["supertype"])
    return kind


def check_scalar(node, kind) -> None:
    if set(node) != {"_type", "_v"} or not isinstance(node["_v"], str):
        raise ValueError("Invalid CAS scalar")
    value = node["_v"]
    if kind == "Bool" and value not in {"true", "false"}:
        raise ValueError("Invalid CAS Bool")
    if kind == "Int" and not re.fullmatch(r"-?[0-9]+", value):
        raise ValueError("Invalid CAS Int")
    if kind == "Double" and not math.isfinite(float(value)):
        raise ValueError("Invalid CAS Double")
    if kind == "Date" and datetime.fromisoformat(value).tzinfo is None:
        raise ValueError("Invalid CAS Date")


def inline_edges(node, parent="", field=""):
    if isinstance(node, list):
        for item in node:
            yield from inline_edges(item, parent, field)
    elif isinstance(node, dict):
        kind = node["_type"]
        slot = (parent, field)
        if kind == "Reference":
            if set(node) - {"_type", "id", "targetType"}:
                raise ValueError("Unknown reference fields")
            if "targetType" in node:
                target = type_definition(node["targetType"])
                if slot in EXPORT_FIELDS or TYPED_FIELDS.get(slot, target) != target:
                    raise ValueError("Unexpected reference target type")
            else:
                target = EXPORT_FIELDS.get(slot)
                if target is None:
                    raise ValueError("Unknown untyped reference")
            yield object_id(cas_string(node.get("id"))), target
        else:
            if kind in {"String", "Bool", "Int", "Double", "Date"}:
                check_scalar(node, kind)
            elif kind == "TypeDefinition":
                type_definition(node)
            for key, value in node.items():
                if (kind, key) in TYPED_FIELDS or (kind, key) in EXPORT_FIELDS:
                    if not tagged(value, "Reference"):
                        raise ValueError("Expected CAS reference")
                yield from inline_edges(value, kind, key)


class CASObject(NamedTuple):
    kind: str
    edges: tuple[tuple[str, str], ...] = ()
    entries: tuple[str, ...] = ()


def checked_object(data, parse_object) -> CASObject:
    if data.startswith((b"[T", b"[S")):
        node = parse_object(data, known_types=CAS_TYPES)
        if not isinstance(node, dict):
            raise ValueError("Unexpected top-level CAS array")
        kind = node["_type"]
        if kind == "ActionsInvocationRecord":
            # A completed test run must describe both its tests and activity.
            actions = node.get("actions")
            if not tagged(node.get("metadataRef"), "Reference") or not isinstance(actions, list) or not actions:
                raise ValueError("Missing invocation records")
            for action in actions:
                if not tagged(action, "ActionRecord") or not tagged(action.get("actionResult"), "ActionResult"):
                    raise ValueError("Invalid action record")
                if not all(tagged(action["actionResult"].get(field), "Reference") for field in ("logRef", "testsRef")):
                    raise ValueError("Missing test result references")
        return CASObject(kind, tuple(inline_edges(node)))
    if data.lstrip().startswith(b"["):
        # An export directory has an ordered manifest, paired with refs (the
        # IDs aren't repeated inline). It never contains an inline subtree.
        manifest = json.loads(data, object_pairs_hook=unique_fields)
        entries = []
        names = set()
        for item in manifest:
            if (not isinstance(item, dict) or set(item) != {"type", "name"} or type(item["type"]) is not int
                    or item["type"] not in (1, 2) or not isinstance(item["name"], str)
                    or item["name"] in {"", ".", ".."} or "/" in item["name"] or "\0" in item["name"]
                    or item["name"] in names):
                raise ValueError("Invalid xcresult directory entry")
            names.add(item["name"])
            entries.append("file" if item["type"] == 1 else "directory")
        return CASObject("directory", entries=tuple(entries))
    # Raw export payloads have no CAS syntax. They are only allowed when an
    # actual typed parent or directory declares a file, with no outbound refs.
    return CASObject("file")


def check_closure(root, objects, sidecars) -> None:
    if set(objects) != set(sidecars):
        raise ValueError("Missing CAS data or refs")
    visited, active = set(), set()

    def visit(ident, expected):
        node = objects.get(ident)
        if node is None or node.kind != expected:
            raise ValueError("Missing CAS object or mismatched target kind")
        if ident in active:
            raise ValueError("CAS reference cycle")
        if ident in visited:
            return
        active.add(ident)
        refs = sidecars[ident]
        if node.kind == "directory":
            if len(refs) != len(node.entries):
                raise ValueError("Directory refs do not match its manifest")
            edges = zip(refs, node.entries)
        else:
            expected = {child for child, _ in node.edges}
            if len(refs) != len(expected) or set(refs) != expected:
                raise ValueError("Inline refs do not match the sidecar")
            edges = node.edges
        for child, kind in edges:
            visit(child, kind)
        active.remove(ident)
        visited.add(ident)

    visit(root, "ActionsInvocationRecord")
    if visited != set(objects):
        raise ValueError("Unreachable CAS objects")


SCAN_ERRORS = (OSError, ValueError, RecursionError, RuntimeError, EOFError,
               plistlib.InvalidFileException, ExpatError, zlib.error)


def scan_results(bundle: Path, secret: str, *extra: Path) -> str:
    """Return a closed verdict; no hit is clean only for a fully checked, supported store."""
    if not secret or len(secret) > 4096:
        return "unknown"
    budget = [BUNDLE_LIMIT]
    incomplete = zstd is None
    try:
        patterns = password_patterns(secret)
        paths = result_paths(bundle)
        parse_object, parse_refs = cas_parsers()
        index = bundle / "Info.plist"
        store = bundle / "Data"
        root = None
        objects, sidecars = {}, {}
        for path in (*extra, *paths):
            try:
                data = unpack_and_scan(read_for_scan(path, budget), secret, patterns, budget)
                if data is None:
                    return "true"
                if path == index:
                    root = index_root(plistlib.loads(data, dict_type=UniquePlistFields))
                elif path.is_relative_to(store):
                    prefix, _, ident = path.name.partition(".")
                    if path.parent != store or prefix not in {"data", "refs"}:
                        raise ValueError("Unexpected CAS path")
                    ident = object_id(ident)
                    if prefix == "refs":
                        sidecars[ident] = parse_refs(data)
                    else:
                        objects[ident] = checked_object(data, parse_object)
            except SCAN_ERRORS:
                incomplete = True
        check_closure(root, objects, sidecars)
    except SCAN_ERRORS:
        return "unknown"
    return "unknown" if incomplete else "false"


def json_strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from json_strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from json_strings(item)


def activity_titles(nodes: list) -> Iterator[str]:
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("title"), str):
            raise ValueError
        yield node["title"]
        children = node.get("childActivities", [])
        if not isinstance(children, list):
            raise ValueError
        yield from activity_titles(children)


def preflight(directory: Path, marker: str, status: str, expected: str) -> str:
    """Require the exact success or expected-failure receipt in the selected XCTest activity."""
    if not re.fullmatch(r"[!-~]{32,96}", marker) or expected not in {"passed", "failed"}:
        return "incomplete"
    raw = directory / "preflight.log"
    activities = directory / "preflight-activities.json"
    bundle = directory / "Preflight.xcresult"
    try:
        scan = scan_results(bundle, marker, raw, activities)
        if scan != "false":
            return "marker_found" if scan == "true" else "incomplete"
        if activities.stat().st_size > MAX_LOG:
            return "incomplete"
        with activities.open("rb") as stream:
            activity_report = json.load(stream)
        if not isinstance(activity_report, dict) or activity_report.get("testIdentifier") != PREFLIGHT_TEST:
            return "incomplete"
        runs = activity_report.get("testRuns")
        if not isinstance(runs, list) or len(runs) != 1 or not isinstance(runs[0], dict):
            return "incomplete"
        nodes = runs[0].get("activities")
        if not isinstance(nodes, list) or sum(bool(SECURE_TYPING.fullmatch(title)) for title in activity_titles(nodes)) != 1:
            return "incomplete"
        receipts = [RECEIPT, EXPECTED_FAILURE] if expected == "failed" else [RECEIPT]
        with raw.open("rb") as stream:
            received = list(private_lines(stream)) == receipts
        if status == expected and received:
            return "clean"
    except (OSError, ValueError, RecursionError, plistlib.InvalidFileException):
        pass
    return "incomplete"


def raise_walk_error(error: OSError) -> None:
    raise error


def configure_test_run(products: Path) -> None:
    """Use the same no-capture run config for both prebuilt XCTest invocations."""
    (runfile,) = products.glob("*.xctestrun")
    with runfile.open("rb") as stream:
        spec = plistlib.load(stream)
    if "TestConfigurations" in spec:
        (configuration,) = spec["TestConfigurations"]
        targets = configuration["TestTargets"]
    else:
        targets = [target for name, target in spec.items() if name != "__xctestrun_metadata__"]
    (target,) = targets
    if target.get("BlueprintName") != "AvibeRealGateUITests":
        raise ValueError
    target.update(SystemAttachmentLifetime="keepNever", UserAttachmentLifetime="keepNever",
                  PreferredScreenCaptureFormat="screenshots")
    # __TESTROOT__ still resolves to the original products directory.
    with (products / "ReviewRehearsal.xctestrun").open("xb") as stream:
        plistlib.dump(spec, stream)


def main(args: list[str]) -> int:
    if len(args) == 2 and args[0] == "configure-test-run":
        try:
            configure_test_run(Path(args[1]))
        except (KeyError, OSError, TypeError, ValueError, plistlib.InvalidFileException):
            return 1
        return 0
    if args == ["allow-dispatch-origin"]:
        try:
            with open(os.environ["GITHUB_EVENT_PATH"], "rb") as stream:
                value = json.load(stream)["inputs"]["instance_url"]
            return int(not isinstance(value, str) or not allowed_origin(value))
        except (KeyError, OSError, TypeError, ValueError):
            return 1
    if len(args) == 6 and args[0] == "report":
        return report(Path(args[1]), *args[2:])
    if args == ["decoder"]:
        return int(zstd is None)
    if args == ["synthetic-password"]:
        print("Aa9!_-" + secrets.token_urlsafe(27))
        return 0
    if len(args) == 4 and args[0] == "preflight":
        marker = os.environ.pop("REHEARSAL_SYNTHETIC_PASSWORD", "")
        result = preflight(Path(args[1]), marker, args[2], args[3])
        print(result, flush=True)
        return int(result != "clean")
    if len(args) == 2 and args[0] == "positive-control":
        marker = os.environ.pop("REHEARSAL_SYNTHETIC_PASSWORD", "")
        bundle = Path(args[1])
        if not marker or zstd is None:
            return 1
        control = bundle / "synthetic-control"
        owned_control = False
        try:
            control.mkdir(mode=0o700)
            owned_control = True
            path = control / "probe"
            for encode, compressed in ((bytes, False), (zlib.compress, True),
                                       (lambda data: zlib.compress(data, wbits=31), True), (zstd.compress, True)):
                for pattern in password_patterns(marker):
                    middle = len(pattern) // 2
                    # Give Zstandard repetition to encode; a short input alone
                    # may become a raw frame, falsely proving the decoder works.
                    primer = (pattern[:middle] + b"\0@@\0" + pattern[middle:] + b"\0!!\0") * 50
                    encoded = encode(primer + pattern + primer)
                    if compressed and any(value in encoded for value in password_patterns(marker)):
                        return 1
                    path.write_bytes(encoded)
                    if scan_results(bundle, marker) != "true":
                        return 1
            return 0
        except Exception:
            return 1
        finally:
            if owned_control:
                shutil.rmtree(control, ignore_errors=True)
    if len(args) == 2 and args[0] == "scan-password":
        password = os.environ.pop("TEST_RUNNER_REHEARSAL_PASSWORD", "")
        directory = Path(args[1])
        raw = directory / "raw-rehearsal.log"
        result = "unknown"
        try:
            result = scan_results(directory / "Rehearsal.xcresult", password, raw)
            if result == "false":
                # Only the reconstructed records may outlive the credential step.
                with raw.open("rb") as stream:
                    records = read_steps(stream)
                with (directory / "safe-rehearsal.log").open("x", encoding="ascii") as output:
                    for step, (verdict, ms, detail) in zip(STEPS, records):
                        output.write(f"[rehearsal] step={step} result={verdict} ms={ms} detail={detail}\n")
        except Exception:
            result = "unknown"
        print(result, flush=True)
        return int(result != "false")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
