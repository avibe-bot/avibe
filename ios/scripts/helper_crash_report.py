#!/usr/bin/env python3
"""Print a closed summary of a crash report to the public log.

Used by always-run steps of ``ios-real-instance-gate.yml`` and ``ios-health-recording.yml``. The one
argument names the process and must be one of ``PROCESSES``; with none it is the Health seed helper.

* ``AvibeHealthSeedHelper`` (lines prefixed ``[crash-report] ``): the newest
  ``AvibeHealthSeedHelper*.ips`` in ``~/Library/Logs/DiagnosticReports`` written inside the job window
  (``EVIDENCE_WINDOW_SECONDS``).
* ``com.apple.WebKit.Networking`` (lines prefixed ``[networking-crash] ``): the newest report whose name
  matches ``host_evidence.CRASH_NAME`` whole (the modern ``.ips`` shape) inside the same window. A
  legacy or other name is never read (``host_evidence.py`` only counts it). This mode imports
  ``host_evidence.py`` from the directory of this script, so the workflow copies both side by side.

``ios-review-rehearsal.yml`` also uses the helper for the App, UI test runner, ``xctest`` and
``testmanagerd``. Those reports use exact modern filenames and a stricter value allowlist: unknown
images, symbols and exception/termination labels become ``-``, not sanitized free text.

Both print the same closed fields: process, exception type/signal/codes, termination namespace and
indicator, the faulting thread's first 12 frames as ``image+symbol``, and for the Networking process
the thread count plus ``proxy_in_any_thread`` and ``avibe_in_any_thread`` (true/false: does any thread's
first 12 frames mention a symbol containing ``proxy`` or an image whose name starts with ``Avibe``).
Every line is cut to the charset ``[A-Za-z0-9_.:+<>$ -]`` and 160 characters, at most 30 lines. A field
that carries a path, a ``key=value``, an e-mail, a host name (a fixed list of top-level domains), an IPv4
or an IPv6 address, or is longer than ``MAX_FIELD`` characters, prints as ``-``, and any
hex number of 5+ digits (an address, ASLR) prints as ``0x-``. No raw report text, no exception text.
Nothing is uploaded and the exit status is always 0. ``CRASH_REPORT_DIR`` is for tests only.
"""
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

PROCESS = "AvibeHealthSeedHelper"
NETWORKING_PROCESS = "com.apple.WebKit.Networking"
# The UI test product is AvibeRealGateUITests; Xcode appends -Runner to the test host executable.
REHEARSAL_PROCESSES = ("AvibeRealGateUITests-Runner", "Avibe", "xctest", "testmanagerd")
# process name -> line prefix; also the allowlist of the process argument and of the report's procName.
PROCESSES = {
    PROCESS: "[crash-report] ",
    NETWORKING_PROCESS: "[networking-crash] ",
    **{name: f"[crash-report] process={name} " for name in REHEARSAL_PROCESSES},
}

# A charset alone would pass an alphanumeric demo password as a symbol or indicator. At the
# rehearsal's public boundary only fixed diagnostic vocabulary may leave an untrusted report.
EXCEPTIONS = frozenset("EXC_BAD_ACCESS EXC_BAD_INSTRUCTION EXC_ARITHMETIC EXC_BREAKPOINT EXC_CRASH "
                       "EXC_RESOURCE EXC_GUARD EXC_CORPSE_NOTIFY EXC_SOFTWARE EXC_SYSCALL EXC_EMULATION".split())
# Darwin's signal numbers, not the Python host's (local tests may run on Linux).
SIGNALS = dict(enumerate(
    ("SIGHUP SIGINT SIGQUIT SIGILL SIGTRAP SIGABRT SIGEMT SIGFPE SIGKILL SIGBUS SIGSEGV SIGSYS SIGPIPE SIGALRM "
     "SIGTERM SIGURG SIGSTOP SIGTSTP SIGCONT SIGCHLD SIGTTIN SIGTTOU SIGIO SIGXCPU SIGXFSZ SIGVTALRM SIGPROF "
     "SIGWINCH SIGINFO SIGUSR1 SIGUSR2").split(), 1,
))
NAMESPACES = frozenset("SIGNAL DYLD CODESIGNING LIBSYSTEM TCC SPRINGBOARD FRONTBOARD RUNNINGBOARD "
                       "WATCHDOG JETSAM ASSERTION LIBXPC".split())
INDICATORS = frozenset({"Abort trap: 6", "Trace trap: 5", "Killed: 9", "Bus error: 10",
                        "Segmentation fault: 11", "Terminated: 15", "WATCHDOG", "JETSAM"})
IMAGES = frozenset((*REHEARSAL_PROCESSES, "Avibe.debug.dylib", "AvibeRealGateUITests", "XCTest",
                    "XCTestCore", "XCTAutomationSupport", "CoreSimulator", "CoreSimulatorBridge",
                    "UIKitCore", "Foundation", "CoreFoundation", "dyld", "dyld_sim", "libswiftCore.dylib",
                    "libdispatch.dylib", "libsystem_kernel.dylib", "libsystem_pthread.dylib", "libsystem_c.dylib",
                    "libobjc.A.dylib", "libxpc.dylib"))
SYMBOLS = frozenset({"__pthread_kill", "pthread_kill", "abort", "abort_with_payload", "__abort_with_payload",
                     "objc_exception_throw", "__exceptionPreprocess", "_assertionFailure", "swift_unexpectedError",
                     "_dispatch_assert_queue_fail", "_dispatch_client_callout", "__DISPATCH_WAIT_FOR_QUEUE__",
                     "XCTMain", "-[XCTestDriver runTestsAndReturnError:]", "-[XCUIApplication launch]",
                     "UIApplicationMain", "CFRunLoopRunSpecific", "__CFRunLoopRun", "mach_msg2_trap",
                     "start", "start_sim", "_dyld_start", "main"})
MODERN_SUFFIX = re.compile(r"-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{6}(?:-[0-9]{1,6})?\.ips")
UNSAFE = re.compile(r"[^A-Za-z0-9_.:+<>$ -]")

ADDRESS = re.compile(r"0[xX][0-9a-fA-F]{5,}")
# A bare hex run (an address without 0x, a hash): alphanumeric, so the charset alone would let it through.
BARE_HEX = re.compile(r"(?<![A-Za-z0-9])[0-9a-fA-F]{8,}(?![A-Za-z0-9])")
# A field carrying any of these is not a symbol or an image name: a key=value (a cookie), a query, an
# e-mail, a host name or an IP address. It prints as "-", not as the field with the characters stripped.
SENSITIVE = re.compile(
    r"[=?%~;'\"`]"
    r"|[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+\.[A-Za-z]"
    r"|(?i:[A-Za-z0-9-]+\.(?:[A-Za-z0-9-]+\.)*(?:bot|com|net|org|io|ai|co|me|cloud|local|internal|lan|test|example|invalid|localhost)(?![A-Za-z0-9_-]|\.[A-Za-z0-9]))"
    r"|(?<![0-9])[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?![0-9])"
    # IPv6: a whole token of only hex digits and colons with at least two colons, letters-only addresses
    # (`fdab::abcd`) included. A C++ scope made only of the letters a-f (`add::bad`) prints as "-" too: the
    # cost of that false positive is one symbol, the cost of a missed address is a leak.
    r"|(?<![A-Za-z0-9_:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,8}(?![A-Za-z0-9_:])"
)

MAX_LINES = 30
MAX_FRAMES = 12
MAX_COUNT = 9999
MAX_FIELD = 1024  # longer is dropped before any regex runs: bounds the time per field
MAX_REPORT_BYTES = 16 * 1024 * 1024


def mask(text):
    return BARE_HEX.sub("0x-", ADDRESS.sub("0x-", text))


def clean(value):
    text = str(value)
    # Anything that looks like a path or an identity is dropped whole (printed as "-"), not just stripped.
    if len(text) > MAX_FIELD or "/" in text or "\\" in text or SENSITIVE.search(text):
        return "-"
    # A long hex number is an address (ASLR) and never printed; masked before and after the strip so a
    # number split by a stripped character cannot slip through.
    text = UNSAFE.sub("", mask(text).replace(",", " "))
    # Looked at again after the strip: a stripped character inside a host name cannot hide it.
    if SENSITIVE.search(text):
        return "-"
    return mask(text)[:160]


def line_of(prefix, line):
    return prefix + mask(UNSAFE.sub("", line))[:160]


def report_names(root, process, now, window):
    """Paths of the process's reports inside the window, newest first."""
    if process == PROCESS:
        pattern, accepts = process + "*.ips", lambda name: True
    elif process in REHEARSAL_PROCESSES:
        pattern = process + "-*.ips"
        accepts = lambda name: MODERN_SUFFIX.fullmatch(name[len(process):]) is not None
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from host_evidence import CRASH_NAME

        pattern, accepts = "*WebKit.Networking*", lambda name: CRASH_NAME.fullmatch(name) is not None
    found = []
    if root.is_dir():
        for path in root.glob(pattern):
            try:
                info = path.lstat()
            except OSError:
                continue
            # A regular file only: a symlink (to /dev/zero) or a FIFO is never opened.
            if not stat.S_ISREG(info.st_mode):
                continue
            modified = info.st_mtime
            if now - window <= modified <= now and accepts(path.name):
                found.append((modified, str(path)))
    found.sort(reverse=True)
    return [Path(path) for _, path in found]


def _number(text):
    # A huge integer literal is quadratic to parse; no field printed here needs one.
    return 0 if len(text) > 18 else float(text) if any(c in text for c in ".eE") else int(text)


def parse_body(text):
    try:
        return json.loads(text.split("\n", 1)[1], parse_int=_number, parse_float=_number)
    except (IndexError, ValueError):
        return json.loads(text, parse_int=_number, parse_float=_number)


def frame_parts(frame, images):
    """(image name, symbol) of a frame as raw text, "-" when absent."""
    if not isinstance(frame, dict):
        return "-", "-"
    image_index = frame.get("imageIndex")
    image = "-"
    if isinstance(image_index, int) and 0 <= image_index < len(images) and isinstance(images[image_index], dict):
        image = images[image_index].get("name", "-")
    return str(image), str(frame.get("symbol", "-"))


def selected(value, allowed):
    return clean(value) if isinstance(value, str) and value in allowed else "-"


def rehearsal_codes(value):
    # Standard small Mach code plus a subcode/address. Keep zero but mask every nonzero subcode.
    if isinstance(value, str) and (match := re.fullmatch(r"0x0{0,15}([0-9a-fA-F]), 0x([0-9a-fA-F]{1,16})", value)):
        return "0x%s 0x%s" % (match[1].lower(), "-" if int(match[2], 16) else "0")
    return "-"


def summarize(body, process):
    """The closed lines (no prefix) of one parsed report body of ``process``."""
    if not isinstance(body, dict) or body.get("procName") != process:
        return ["other process"]
    exception = body.get("exception") if isinstance(body.get("exception"), dict) else {}
    termination = body.get("termination") if isinstance(body.get("termination"), dict) else {}
    rehearsal = process in REHEARSAL_PROCESSES
    if rehearsal:
        samples = (
            selected(exception.get("type"), EXCEPTIONS), selected(exception.get("signal"), SIGNALS.values()),
            rehearsal_codes(exception.get("codes")), selected(termination.get("namespace"), NAMESPACES),
            selected(termination.get("indicator"), INDICATORS),
        )
    else:
        samples = tuple(clean(section.get(key, "-")) for section, key in (
            (exception, "type"), (exception, "signal"), (exception, "codes"),
            (termination, "namespace"), (termination, "indicator"),
        ))
    kind, signal, codes, namespace, indicator = samples
    lines = [] if rehearsal else ["process " + process]
    lines.extend((
        f"exception type: {kind} signal: {signal}",
        f"exception codes: {codes}",
        f"termination namespace: {namespace} indicator: {indicator}",
    ))
    threads = [t for t in body.get("threads") or [] if isinstance(t, dict)] if isinstance(body.get("threads"), list) else []
    images = body.get("usedImages") if isinstance(body.get("usedImages"), list) else []
    if process == NETWORKING_PROCESS:
        proxy = avibe = False
        for thread in threads:
            for frame in (thread.get("frames") if isinstance(thread.get("frames"), list) else [])[:MAX_FRAMES]:
                image, symbol = frame_parts(frame, images)
                proxy = proxy or "proxy" in symbol.lower()
                avibe = avibe or image.startswith("Avibe")
        lines.append("threads: %d" % min(len(threads), MAX_COUNT))
        lines.append("proxy_in_any_thread: %s" % ("true" if proxy else "false"))
        lines.append("avibe_in_any_thread: %s" % ("true" if avibe else "false"))
    index = body.get("faultingThread")
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(threads):
        index = next((i for i, t in enumerate(threads) if t.get("triggered")), None)
    frames = (threads[index].get("frames") if isinstance(threads[index].get("frames"), list) else []) if index is not None else []
    for number, frame in enumerate(frames[:MAX_FRAMES]):
        image, symbol = frame_parts(frame, images)
        if rehearsal:
            image, symbol = selected(image, IMAGES), selected(symbol, SYMBOLS)
        else:
            image, symbol = clean(image), clean(symbol)
        lines.append(f"frame {number} {image}+{symbol}")
    return lines


def report_lines(root, process, now, window):
    """Every closed line (no prefix) for ``process``: the newest report's summary, or none/unreadable."""
    try:
        reports = report_names(root, process, now, window)
        if not reports:
            return ["none"]
        with open(reports[0], "rb", opener=open_regular) as handle:
            if not now - window <= os.fstat(handle.fileno()).st_mtime <= now:
                return ["unreadable"]
            raw = handle.read(MAX_REPORT_BYTES + 1)
        if len(raw) > MAX_REPORT_BYTES:
            return ["unreadable"]
        return summarize(parse_body(raw.decode("utf-8", errors="replace")), process)
    except Exception:
        return ["unreadable"]


def open_regular(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    if stat.S_ISREG(os.fstat(fd).st_mode):
        return fd
    os.close(fd)
    raise OSError("not a regular file")


def simulator_booted(simulator_id):
    """A pre-cleanup snapshot; the inventory itself never leaves this process."""
    try:
        result = subprocess.run(
            ["/usr/bin/xcrun", "simctl", "list", "devices", "--json"], timeout=5, check=True,
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE,
        )
        for devices in json.loads(result.stdout)["devices"].values():
            for device in devices:
                if device.get("udid") == simulator_id:
                    state = device.get("state")
                    if state == "Booted":
                        return "true"
                    if state in ("Shutdown", "Booting", "Shutting Down", "Creating", "Deleting"):
                        return "false"
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return "unknown"


def rehearsal_state(path):
    # The receipt is private but not trusted to be text. Accept exactly two closed tokens and EOF.
    try:
        with open(path, "rb", opener=open_regular) as handle:
            receipt = handle.read(32)
    except OSError:
        receipt = b""
    match = re.fullmatch(rb"(true|false|unknown) (-|0|[1-9][0-9]{0,2})\n", receipt)
    prefix = "[crash-report] simulator_booted="
    if not match:
        return prefix + "unknown xcodebuild=not_observed"
    state, status = match.groups()
    line = prefix + state.decode("ascii")
    if status == b"-" or int(status) > 255:
        return line + " xcodebuild=not_observed"
    code = int(status)
    # Bash wait cannot distinguish a signal from an explicit exit with the same value.
    return line + (f" wait_signal={SIGNALS[code - 128]}" if code - 128 in SIGNALS else f" exit={code}")


def main(argv):
    process = argv[1] if len(argv) > 1 else PROCESS
    if process == "simulator-booted" and len(argv) == 3:
        print(simulator_booted(argv[2]))
        return 0
    root = Path(os.environ.get("CRASH_REPORT_DIR") or Path.home() / "Library/Logs/DiagnosticReports")
    try:
        window = int(os.environ.get("EVIDENCE_WINDOW_SECONDS", ""))
    except ValueError:
        window = 0 if process == "rehearsal" else 3600
    if process == "rehearsal" and len(argv) == 3:
        print(rehearsal_state(argv[2]))
        if window <= 0:
            print("[crash-report] window unavailable")
            return 0
        now = time.time()
        any_report = False
        for name in REHEARSAL_PROCESSES:
            lines = report_lines(root, name, now, window)
            if lines != ["none"]:
                any_report = True
                for line in lines[:MAX_LINES]:
                    print(line_of(PROCESSES[name], line))
        if not any_report:
            print("[crash-report] none")
        return 0
    if process not in PROCESSES:
        print(line_of("[crash-report] ", "process not allowed"))
        return 0
    prefix = PROCESSES[process]
    for line in report_lines(root, process, time.time(), window)[:MAX_LINES]:
        print(line_of(prefix, line))
    return 0


def run(argv):
    """``main`` that never raises: an escaped exception prints the process's own fixed ``unreadable`` line."""
    try:
        return main(argv)
    except Exception:
        print(PROCESSES.get(argv[1] if len(argv) > 1 else PROCESS, "[crash-report] ") + "unreadable")
        return 0


if __name__ == "__main__":
    raise SystemExit(run(sys.argv))
