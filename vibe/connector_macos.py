"""Isolated child-side macOS Seatbelt launcher for stock cloudflared.

Invocation contract:
    sys.executable -I -S -B /absolute/vibe/connector_macos.py \
        <result_write_fd> <gate_read_fd> <ui_port> <stock_absolute> \
        tunnel --metrics 127.0.0.1:<metrics_port> --no-autoupdate run

Stdlib-only with zero import-time side effects and zero project imports.
Sets both inherited anonymous pipe descriptors non-inheritable and changes
directory to ``/`` before loading or applying the fixed Seatbelt profile.
Writes exactly one status byte to ``result_write_fd`` before exec:
  - ``b"A"``: policy applied and ``sandbox_check`` confirmed confined.
  - ``b"U"``: confinement locally provably unavailable (non-darwin, absent
              library/symbols while unconfined, or explicit native refusal
              while verified still unconfined).
Any invalid argument, pre-existing sandbox, or uncertain post-check exits
non-zero without writing a status byte and without executing the target.
After writing ``b"A"`` or ``b"U"``, waits for exactly ``b"G"`` on
``gate_read_fd`` before ``os.execv``; EOF or any other byte exits non-zero.
"""
from __future__ import annotations

import ctypes
import fcntl
import os
import stat
import sys

# Single-byte handshake protocol constants.
RESULT_APPLIED: bytes = b"A"
RESULT_UNAVAILABLE: bytes = b"U"
GATE_GO: bytes = b"G"

# Exit codes (never relied upon for stderr parsing; process emits no output).
EXIT_INVALID_ARGS: int = 2
EXIT_POLICY_UNCERTAIN: int = 3
EXIT_GATE_DENIED: int = 4
EXIT_EXEC_FAILED: int = 5
EXIT_INTERNAL: int = 6

# Exact absolute system library path (dyld shared cache; no search-path lookup).
LIBSYSTEM_PATH: str = "/usr/lib/libSystem.B.dylib"
SANDBOX_FLAGS_NONE: int = 0
SANDBOX_FILTER_NONE: int = 0
PARAM_STOCK_EXEC: str = "STOCK_EXEC"

# Fixed production SBPL profile:
# - Discovery uses the system resolver, direct DNS (including local resolvers)
#   and a DNS-over-TLS fallback. These are port grants, not peer restrictions.
# - No writable directory; file writes limited strictly to /dev/null.
# - Only STOCK_EXEC (passed out-of-band as a parameter) may be executed.
# - Loopback 7844 TCP/UDP denied after global 7844 allow; UI loopback TCP allow
#   comes last so a UI listener on 7844 remains reachable over loopback TCP while
#   loopback UDP 7844 stays denied.
PROFILE_TEMPLATE: str = (
    "(version 1)\n"
    "(allow default)\n"
    "(deny network*)\n"
    "(deny file-write*)\n"
    '(allow file-write* (literal "/dev/null"))\n'
    '(deny file-read* (subpath "/Users") (subpath "/Volumes") '
    '(subpath "/private/var/folders") (subpath "/private/var/db") '
    '(subpath "/private/var/root") (subpath "/private/tmp") '
    '(subpath "/private/var/tmp") (subpath "/private/var/log"))\n'
    "(allow file-read-metadata)\n"
    '(allow file-read* (subpath "/private/var/db/timezone") '
    '(subpath "/private/var/db/mds") '
    '(literal "/private/etc/resolv.conf") '
    '(literal "/private/etc/hosts") '
    '(literal "/private/var/run/resolv.conf"))\n'
    '(allow file-read* (literal (param "STOCK_EXEC")))\n'
    "(deny process-exec*)\n"
    '(allow process-exec* (literal (param "STOCK_EXEC")))\n'
    "(deny signal (target others))\n"
    "(deny appleevent-send)\n"
    "(deny job-creation)\n"
    '(allow network-outbound (control-name "com.apple.netsrc"))\n'
    '(allow network-outbound (literal "/private/var/run/mDNSResponder"))\n'
    '(allow network-outbound (remote udp "*:53") (remote tcp "*:53"))\n'
    '(allow network-outbound (remote tcp "*:853"))\n'
    '(deny network-outbound (remote tcp "localhost:853"))\n'
    '(allow network-outbound (remote tcp "*:7844") (remote udp "*:7844"))\n'
    '(deny network-outbound (remote tcp "localhost:7844") (remote udp "localhost:7844"))\n'
    '(allow network-outbound (remote tcp "localhost:{ui_port}"))\n'
    # DialEdge binds an ephemeral source on a selected interface. Seatbelt
    # rejects port zero, so this also permits fixed binds, not other listeners.
    '(allow network-bind (local tcp "*:*"))\n'
    '(allow network-inbound (local tcp "localhost:{metrics_port}"))\n'
    '(allow network-bind (local udp "*:*"))\n'
    '(allow network-inbound (local udp "*:*"))\n'
)

_EXPECTED_ARGC: int = 10
_METRICS_PREFIX: str = "127.0.0.1:"
_O_ACCMODE: int = getattr(os, "O_ACCMODE", os.O_RDONLY | os.O_WRONLY | os.O_RDWR)


def _parse_canonical_uint(text: str) -> int | None:
    if not isinstance(text, str) or not text or text[0] == "0":
        return None
    if not text.isascii() or not text.isdigit():
        return None
    return int(text)


def _parse_port(text: str) -> int | None:
    value = _parse_canonical_uint(text)
    if value is None or value < 1 or value > 65535:
        return None
    return value


def _is_valid_port_int(value: object) -> bool:
    return type(value) is int and 1 <= value <= 65535


def _validate_pipe_fd(fd: int, *, writable: bool) -> bool:
    if type(fd) is not int or fd < 3:
        return False
    try:
        st = os.fstat(fd)
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    except OSError:
        return False
    if not stat.S_ISFIFO(st.st_mode):
        return False
    access_mode = flags & _O_ACCMODE
    if writable:
        return access_mode in (os.O_WRONLY, os.O_RDWR)
    return access_mode in (os.O_RDONLY, os.O_RDWR)


def _validate_stock_exec(path: str) -> tuple[str, bytes] | None:
    if not isinstance(path, str) or not path:
        return None
    if "\x00" in path or "\n" in path or "\r" in path:
        return None
    if not os.path.isabs(path) or path.startswith("-"):
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if (st.st_mode & 0o111) == 0:
        return None
    resolved = os.path.realpath(path)
    if resolved != path or not os.access(resolved, os.X_OK):
        return None
    try:
        encoded = os.fsencode(resolved)
    except UnicodeEncodeError:
        return None
    if b"\x00" in encoded:
        return None
    return resolved, encoded


def parse_argv(argv: list[str]) -> tuple[int, int, int, int, str, bytes, list[str]] | None:
    """Validate the exact CLI contract and return parsed components or None."""
    if len(argv) != _EXPECTED_ARGC:
        return None

    result_fd = _parse_canonical_uint(argv[1])
    gate_fd = _parse_canonical_uint(argv[2])
    ui_port = _parse_port(argv[3])
    stock_raw = argv[4]

    if result_fd is None or gate_fd is None or ui_port is None:
        return None
    if result_fd < 3 or gate_fd < 3 or result_fd == gate_fd:
        return None

    if argv[5] != "tunnel" or argv[6] != "--metrics" or argv[8] != "--no-autoupdate" or argv[9] != "run":
        return None

    metrics_arg = argv[7]
    if not isinstance(metrics_arg, str) or not metrics_arg.startswith(_METRICS_PREFIX):
        return None
    metrics_port = _parse_port(metrics_arg[len(_METRICS_PREFIX) :])
    if metrics_port is None or metrics_port == ui_port:
        return None

    if not (_validate_pipe_fd(result_fd, writable=True) and _validate_pipe_fd(gate_fd, writable=False)):
        return None

    validated_exec = _validate_stock_exec(stock_raw)
    if validated_exec is None:
        return None
    stock_exec, stock_exec_bytes = validated_exec

    stock_argv = [
        stock_exec,
        "tunnel",
        "--metrics",
        f"{_METRICS_PREFIX}{metrics_port}",
        "--no-autoupdate",
        "run",
    ]
    return result_fd, gate_fd, ui_port, metrics_port, stock_exec, stock_exec_bytes, stock_argv


def render_profile(ui_port: int, metrics_port: int) -> bytes:
    """Render the fixed production SBPL profile with strictly typed numeric ports."""
    if not (_is_valid_port_int(ui_port) and _is_valid_port_int(metrics_port)):
        raise ValueError("invalid port")
    if metrics_port == ui_port:
        raise ValueError("metrics port collides with ui port")
    return PROFILE_TEMPLATE.format(ui_port=ui_port, metrics_port=metrics_port).encode("ascii")


def _load_libsystem():
    try:
        return ctypes.CDLL(LIBSYSTEM_PATH, use_errno=False)
    except FileNotFoundError:
        return None


def _bind_sandbox_check(lib):
    try:
        check_fn = lib.sandbox_check
    except AttributeError:
        return None
    # int sandbox_check(pid_t pid, const char *operation, int type, ...);
    # Invoked with operation=NULL, type=SANDBOX_FILTER_NONE and zero variadic args.
    check_fn.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
    check_fn.restype = ctypes.c_int
    return check_fn


def _bind_sandbox_init(lib):
    try:
        init_with_params = lib.sandbox_init_with_parameters
        free_error = lib.sandbox_free_error
    except AttributeError:
        return None
    # int sandbox_init_with_parameters(
    #     const char *profile, uint64_t flags, const char *const parameters[], char **errorbuf);
    init_with_params.argtypes = (
        ctypes.c_char_p,
        ctypes.c_uint64,
        ctypes.POINTER(ctypes.c_char_p),
        ctypes.POINTER(ctypes.c_void_p),
    )
    init_with_params.restype = ctypes.c_int
    # void sandbox_free_error(char *errorbuf);
    free_error.argtypes = (ctypes.c_void_p,)
    free_error.restype = None
    return init_with_params, free_error


def apply_policy(stock_exec_bytes: bytes, ui_port: int, metrics_port: int) -> bytes | None:
    """Apply macOS Seatbelt confinement.

    Returns:
      - ``b"A"``: policy applied and post-check confirmed confined.
      - ``b"U"``: confinement locally provably unavailable (and still unconfined).
      - ``None``: pre-existing sandbox or uncertain state (caller must abort).
    """
    if sys.platform != "darwin":
        return RESULT_UNAVAILABLE

    lib = _load_libsystem()
    if lib is None:
        return RESULT_UNAVAILABLE

    check_fn = _bind_sandbox_check(lib)
    if check_fn is None:
        return RESULT_UNAVAILABLE

    pid = os.getpid()
    pre_state = check_fn(pid, None, SANDBOX_FILTER_NONE)
    if pre_state != 0:
        return None

    init_pair = _bind_sandbox_init(lib)
    if init_pair is None:
        return RESULT_UNAVAILABLE
    init_with_params, free_error = init_pair

    profile_bytes = render_profile(ui_port, metrics_port)
    param_key = PARAM_STOCK_EXEC.encode("ascii")
    params_array = (ctypes.c_char_p * 3)(param_key, stock_exec_bytes, None)

    err_ptr = ctypes.c_void_p(0)
    rc = init_with_params(profile_bytes, SANDBOX_FLAGS_NONE, params_array, ctypes.byref(err_ptr))
    if err_ptr.value:
        free_error(err_ptr)

    post_state = check_fn(pid, None, SANDBOX_FILTER_NONE)
    if rc == 0:
        return RESULT_APPLIED if post_state == 1 else None
    return RESULT_UNAVAILABLE if post_state == 0 else None


def _write_one_byte(fd: int, data: bytes) -> bool:
    if len(data) != 1:
        return False
    while True:
        try:
            written = os.write(fd, data)
            return written == 1
        except InterruptedError:
            continue
        except OSError:
            return False


def _read_one_byte(fd: int) -> bytes | None:
    while True:
        try:
            chunk = os.read(fd, 2)
            return chunk if len(chunk) == 1 else None
        except InterruptedError:
            continue
        except OSError:
            return None


def run(argv: list[str]) -> int:
    """Validate contract, apply policy, complete parent handshake, and execv stock."""
    parsed = parse_argv(argv)
    if parsed is None:
        return EXIT_INVALID_ARGS
    result_fd, gate_fd, ui_port, metrics_port, stock_exec, stock_exec_bytes, stock_argv = parsed

    try:
        os.set_inheritable(result_fd, False)
        os.set_inheritable(gate_fd, False)
        os.chdir("/")
    except OSError:
        return EXIT_POLICY_UNCERTAIN

    status = apply_policy(stock_exec_bytes, ui_port, metrics_port)
    if status not in (RESULT_APPLIED, RESULT_UNAVAILABLE):
        return EXIT_POLICY_UNCERTAIN

    if not _write_one_byte(result_fd, status):
        return EXIT_GATE_DENIED

    gate = _read_one_byte(gate_fd)
    if gate != GATE_GO:
        return EXIT_GATE_DENIED

    try:
        os.execv(stock_exec, stock_argv)
    except OSError:
        return EXIT_EXEC_FAILED
    return EXIT_EXEC_FAILED


def _main() -> None:
    try:
        code = run(sys.argv)
    except BaseException:
        code = EXIT_INTERNAL
    os._exit(code)


if __name__ == "__main__":
    _main()
