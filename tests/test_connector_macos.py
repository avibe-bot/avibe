"""Focused synthetic unit tests for vibe.connector_macos."""
from __future__ import annotations

import ctypes
import errno
import os
from pathlib import Path
import subprocess
import sys

import pytest

pytest.importorskip('fcntl')  # Child-side descriptor validation is POSIX-only.
from vibe import connector_macos  # noqa: E402


def _make_fake_stock(tmp_path: Path, name: str = "cloudflared") -> Path:
    binary = tmp_path / name
    binary.write_bytes(b"#!/bin/sh\nexit 0\n")
    os.chmod(binary, 0o755)
    return Path(os.path.realpath(binary))


def _make_pipes() -> tuple[int, int, int, int]:
    res_r, res_w = os.pipe()
    gate_r, gate_w = os.pipe()
    os.set_blocking(res_r, False)
    os.set_blocking(gate_r, False)
    return res_r, res_w, gate_r, gate_w


def _close_fds(*fds: int) -> None:
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


def _valid_argv(
    res_w: int,
    gate_r: int,
    stock: Path,
    *,
    ui_port: int = 8765,
    metrics_port: int = 51234,
) -> list[str]:
    return [
        "/abs/vibe/connector_macos.py",
        str(res_w),
        str(gate_r),
        str(ui_port),
        str(stock),
        "tunnel",
        "--metrics",
        f"127.0.0.1:{metrics_port}",
        "--no-autoupdate",
        "run",
    ]


class _CallableSymbol:
    """Callable stub accepting ctypes argtypes/restype attribute assignment."""

    def __init__(self, fn) -> None:
        self._fn = fn
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self._fn(*args)


class _FakeSandboxLib:
    """Synthetic ctypes-compatible Seatbelt library stub (no real OS calls)."""

    def __init__(
        self,
        *,
        check_returns: list[int],
        init_rc: int = 0,
        err_ptr_value: int = 0,
        has_check: bool = True,
        has_init: bool = True,
        has_free: bool = True,
        events: list[str] | None = None,
    ) -> None:
        self._check_returns = list(check_returns)
        self._init_rc = init_rc
        self._err_ptr_value = err_ptr_value
        self.events = events if events is not None else []
        self.check_calls: list[tuple[int, object, int]] = []
        self.init_calls: list[tuple[bytes, int, list[bytes | None]]] = []
        self.freed_ptrs: list[int] = []

        if has_check:
            self.sandbox_check = _CallableSymbol(self._sandbox_check)
        if has_init:
            self.sandbox_init_with_parameters = _CallableSymbol(self._sandbox_init_with_parameters)
        if has_free:
            self.sandbox_free_error = _CallableSymbol(self._sandbox_free_error)

    def _sandbox_check(self, pid: int, op: object, filter_type: int) -> int:
        self.events.append("sandbox_check")
        self.check_calls.append((pid, op, filter_type))
        return self._check_returns.pop(0)

    def _sandbox_init_with_parameters(self, profile: bytes, flags: int, params_array, err_ptr_ref) -> int:
        self.events.append("sandbox_init_with_parameters")
        params = [params_array[i] for i in range(len(params_array))]
        self.init_calls.append((profile, flags, params))
        if self._err_ptr_value:
            err_ptr_ref._obj.value = self._err_ptr_value
        return self._init_rc

    def _sandbox_free_error(self, err_ptr) -> None:
        self.events.append("sandbox_free_error")
        self.freed_ptrs.append(int(err_ptr.value or 0))


def test_profile_contract_and_ui_7844_ordering():
    profile_std = connector_macos.render_profile(8765, 51234).decode("ascii")
    assert '(allow file-write* (literal "/dev/null"))' in profile_std
    assert '(allow file-read* (literal (param "STOCK_EXEC")))' in profile_std
    assert '(allow process-exec* (literal (param "STOCK_EXEC")))' in profile_std
    assert "WORK_DIR" not in profile_std
    assert "process-fork" not in profile_std
    assert ":443" not in profile_std
    # RA-TQ-029: a source-bound dial needs bind (including ephemeral TCP).
    # Binding is not listening. Native parsing and dials need a separate Mac run.
    assert [line for line in profile_std.splitlines() if '(local tcp ' in line] == [
        '(allow network-bind (local tcp "*:*"))',
        '(allow network-inbound (local tcp "localhost:51234"))',
    ]
    assert [line for line in profile_std.splitlines() if '(remote ' in line] == [
        '(allow network-outbound (remote udp "*:53") (remote tcp "*:53"))',
        '(allow network-outbound (remote tcp "*:853"))',
        '(deny network-outbound (remote tcp "localhost:853"))',
        '(allow network-outbound (remote tcp "*:7844") (remote udp "*:7844"))',
        '(deny network-outbound (remote tcp "localhost:7844") (remote udp "localhost:7844"))',
        '(allow network-outbound (remote tcp "localhost:8765"))',
    ]
    assert '(allow network-outbound (literal "/private/var/run/mDNSResponder"))' in profile_std

    for port in (53, 853, 7844):
        rules = connector_macos.render_profile(port, 51234).decode('ascii').splitlines()
        assert [line for line in rules if '(remote ' in line][-1] == (
            f'(allow network-outbound (remote tcp "localhost:{port}"))'
        )

    with pytest.raises(ValueError):
        connector_macos.render_profile(8765, 8765)
    with pytest.raises(ValueError):
        connector_macos.render_profile(True, 51234)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        connector_macos.render_profile(0, 51234)
    with pytest.raises(ValueError):
        connector_macos.render_profile(8765, 65536)


def test_parse_argv_rejects_invalid_shapes_tokens_collisions_and_bad_fds(tmp_path):
    stock = _make_fake_stock(tmp_path)
    symlink_stock = tmp_path / "cloudflared-link"
    symlink_stock.symlink_to(stock)
    non_exec = tmp_path / "not-exec"
    non_exec.write_bytes(b"data")
    os.chmod(non_exec, 0o644)
    reg_file = tmp_path / "regular.txt"
    reg_file.write_bytes(b"x")
    reg_fd = os.open(reg_file, os.O_RDWR)
    res_r, res_w, gate_r, gate_w = _make_pipes()
    try:
        valid = _valid_argv(res_w, gate_r, stock)
        assert connector_macos.parse_argv(valid) is not None
        assert connector_macos.parse_argv(_valid_argv(res_w, gate_r, stock, ui_port=7844, metrics_port=51234)) is not None

        # Metrics collision with UI refused.
        assert connector_macos.parse_argv(_valid_argv(res_w, gate_r, stock, ui_port=8765, metrics_port=8765)) is None
        # Token or extra arg refused.
        assert connector_macos.parse_argv([*valid, "--token", "secret"]) is None
        assert connector_macos.parse_argv(valid[:-1]) is None
        # Swapped/wrong literals refused.
        bad_metrics_host = list(valid)
        bad_metrics_host[7] = "0.0.0.0:51234"
        assert connector_macos.parse_argv(bad_metrics_host) is None
        bad_leading_zero = list(valid)
        bad_leading_zero[3] = "08765"
        assert connector_macos.parse_argv(bad_leading_zero) is None
        # Bad FD numbers, swapped pipe direction, duplicate FD, regular file FD.
        assert connector_macos.parse_argv(_valid_argv(1, gate_r, stock)) is None
        assert connector_macos.parse_argv(_valid_argv(res_w, 0, stock)) is None
        assert connector_macos.parse_argv(_valid_argv(res_w, res_w, stock)) is None
        assert connector_macos.parse_argv(_valid_argv(res_r, gate_r, stock)) is None
        assert connector_macos.parse_argv(_valid_argv(res_w, gate_w, stock)) is None
        assert connector_macos.parse_argv(_valid_argv(reg_fd, gate_r, stock)) is None
        # Bad stock binary paths (symlink, non-exec, directory, relative).
        assert connector_macos.parse_argv(_valid_argv(res_w, gate_r, symlink_stock)) is None
        assert connector_macos.parse_argv(_valid_argv(res_w, gate_r, non_exec)) is None
        assert connector_macos.parse_argv(_valid_argv(res_w, gate_r, tmp_path)) is None
        rel_argv = list(valid)
        rel_argv[4] = "cloudflared"
        assert connector_macos.parse_argv(rel_argv) is None
    finally:
        _close_fds(res_r, res_w, gate_r, gate_w, reg_fd)


def test_run_applied_sets_cloexec_and_chdir_before_policy_then_execv(tmp_path, monkeypatch):
    stock = _make_fake_stock(tmp_path)
    res_r, res_w, gate_r, gate_w = _make_pipes()
    events: list[str] = []
    exec_calls: list[tuple[str, list[str]]] = []
    fake_lib = _FakeSandboxLib(check_returns=[0, 1], init_rc=0, events=events)

    orig_set_inheritable = os.set_inheritable

    def _tracked_set_inheritable(fd: int, inheritable: bool) -> None:
        events.append(f"set_inheritable:{fd}:{inheritable}")
        orig_set_inheritable(fd, inheritable)

    def _tracked_chdir(target: str) -> None:
        events.append(f"chdir:{target}")

    def _fake_execv(path: str, args: list[str]) -> None:
        events.append("execv")
        exec_calls.append((path, list(args)))
        raise _ExecIntercepted()

    class _ExecIntercepted(BaseException):
        pass

    monkeypatch.setattr(connector_macos.sys, "platform", "darwin")
    monkeypatch.setattr(connector_macos, "_load_libsystem", lambda: fake_lib)
    monkeypatch.setattr(connector_macos.os, "set_inheritable", _tracked_set_inheritable)
    monkeypatch.setattr(connector_macos.os, "chdir", _tracked_chdir)
    monkeypatch.setattr(connector_macos.os, "execv", _fake_execv)

    try:
        os.set_inheritable(res_w, True)
        os.set_inheritable(gate_r, True)
        os.write(gate_w, b"G")
        argv = _valid_argv(res_w, gate_r, stock, ui_port=8765, metrics_port=51234)
        with pytest.raises(_ExecIntercepted):
            connector_macos.run(argv)

        assert os.get_inheritable(res_w) is False
        assert os.get_inheritable(gate_r) is False
        assert os.read(res_r, 8) == b"A"
        assert events.index(f"set_inheritable:{res_w}:False") < events.index("sandbox_init_with_parameters")
        assert events.index(f"set_inheritable:{gate_r}:False") < events.index("sandbox_init_with_parameters")
        assert events.index("chdir:/") < events.index("sandbox_init_with_parameters")
        assert events.index("sandbox_init_with_parameters") < events.index("execv")

        assert len(fake_lib.check_calls) == 2
        assert fake_lib.check_calls == [(os.getpid(), None, 0), (os.getpid(), None, 0)]
        assert fake_lib.sandbox_check.argtypes == (ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
        assert fake_lib.sandbox_check.restype is ctypes.c_int
        assert fake_lib.sandbox_init_with_parameters.argtypes == (
            ctypes.c_char_p,
            ctypes.c_uint64,
            ctypes.POINTER(ctypes.c_char_p),
            ctypes.POINTER(ctypes.c_void_p),
        )
        assert fake_lib.sandbox_init_with_parameters.restype is ctypes.c_int
        assert fake_lib.sandbox_free_error.argtypes == (ctypes.c_void_p,)
        assert fake_lib.sandbox_free_error.restype is None
        assert len(fake_lib.init_calls) == 1
        profile, flags, params = fake_lib.init_calls[0]
        assert flags == 0
        assert params == [b"STOCK_EXEC", os.fsencode(str(stock)), None]
        assert b'(allow network-outbound (remote tcp "localhost:8765"))' in profile
        assert b'(allow network-inbound (local tcp "localhost:51234"))' in profile
        assert b'(allow network-outbound (remote udp "*:53") (remote tcp "*:53"))' in profile
        assert b'(allow network-outbound (remote tcp "*:853"))' in profile

        assert exec_calls == [
            (
                str(stock),
                [str(stock), "tunnel", "--metrics", "127.0.0.1:51234", "--no-autoupdate", "run"],
            )
        ]
    finally:
        _close_fds(res_r, res_w, gate_r, gate_w)


@pytest.mark.parametrize(
    "case",
    [
        "non_darwin",
        "missing_lib",
        "missing_check_symbol",
        "missing_init_symbol",
        "missing_free_symbol",
        "native_refusal_verified_unconfined",
    ],
)
@pytest.mark.parametrize("send_go", [True, False])
def test_run_provably_unavailable_emits_U_and_obeys_gate(tmp_path, monkeypatch, case, send_go):
    stock = _make_fake_stock(tmp_path)
    res_r, res_w, gate_r, gate_w = _make_pipes()
    exec_calls: list[tuple[str, list[str]]] = []
    fake_lib = None

    if case == "non_darwin":
        monkeypatch.setattr(connector_macos.sys, "platform", "linux")
    else:
        monkeypatch.setattr(connector_macos.sys, "platform", "darwin")
        if case == "missing_lib":
            monkeypatch.setattr(connector_macos, "_load_libsystem", lambda: None)
        elif case == "missing_check_symbol":
            fake_lib = _FakeSandboxLib(check_returns=[], has_check=False)
            monkeypatch.setattr(connector_macos, "_load_libsystem", lambda: fake_lib)
        elif case == "missing_init_symbol":
            fake_lib = _FakeSandboxLib(check_returns=[0], has_init=False)
            monkeypatch.setattr(connector_macos, "_load_libsystem", lambda: fake_lib)
        elif case == "missing_free_symbol":
            fake_lib = _FakeSandboxLib(check_returns=[0], has_free=False)
            monkeypatch.setattr(connector_macos, "_load_libsystem", lambda: fake_lib)
        elif case == "native_refusal_verified_unconfined":
            fake_lib = _FakeSandboxLib(check_returns=[0, 0], init_rc=-1, err_ptr_value=0x1234)
            monkeypatch.setattr(connector_macos, "_load_libsystem", lambda: fake_lib)

    monkeypatch.setattr(connector_macos.os, "chdir", lambda _p: None)
    monkeypatch.setattr(connector_macos.os, "execv", lambda p, a: exec_calls.append((p, list(a))))

    try:
        if send_go:
            os.write(gate_w, b"G")
        else:
            os.close(gate_w)
            gate_w = -1

        rc = connector_macos.run(_valid_argv(res_w, gate_r, stock))
        assert os.read(res_r, 8) == b"U"
        if fake_lib is not None and case == "native_refusal_verified_unconfined":
            assert fake_lib.freed_ptrs == [0x1234]

        if send_go:
            assert len(exec_calls) == 1
        else:
            assert exec_calls == []
            assert rc == connector_macos.EXIT_GATE_DENIED
    finally:
        _close_fds(res_r, res_w, gate_r, gate_w)


@pytest.mark.parametrize(
    "check_returns,init_rc,err_ptr",
    [
        ([1], 0, 0),            # pre-existing sandbox: must refuse without init or U
        ([-1], 0, 0),           # pre-check error: uncertain
        ([0, 0], 0, 0),         # init rc==0 but post_check==0: uncertain
        ([0, -1], 0, 0),        # init rc==0 but post_check<0: uncertain
        ([0, 1], -1, 0x5678),   # native refusal but post_check==1 (not verified unconfined!)
        ([0, -1], -1, 0x5678),  # native refusal but post_check<0 (uncertain!)
    ],
)
def test_run_uncertain_or_preexisting_sandbox_never_writes_or_execs(tmp_path, monkeypatch, check_returns, init_rc, err_ptr):
    stock = _make_fake_stock(tmp_path)
    res_r, res_w, gate_r, gate_w = _make_pipes()
    exec_calls: list[tuple[str, list[str]]] = []
    fake_lib = _FakeSandboxLib(check_returns=check_returns, init_rc=init_rc, err_ptr_value=err_ptr)

    monkeypatch.setattr(connector_macos.sys, "platform", "darwin")
    monkeypatch.setattr(connector_macos, "_load_libsystem", lambda: fake_lib)
    monkeypatch.setattr(connector_macos.os, "chdir", lambda _p: None)
    monkeypatch.setattr(connector_macos.os, "execv", lambda p, a: exec_calls.append((p, list(a))))

    try:
        os.write(gate_w, b"G")
        rc = connector_macos.run(_valid_argv(res_w, gate_r, stock))
        os.close(res_w)
        res_w = -1
        assert rc == connector_macos.EXIT_POLICY_UNCERTAIN
        assert os.read(res_r, 8) == b""
        assert exec_calls == []
        if err_ptr:
            assert fake_lib.freed_ptrs == [err_ptr]
        if check_returns[0] != 0:
            assert fake_lib.init_calls == []
    finally:
        _close_fds(res_r, res_w, gate_r, gate_w)


@pytest.mark.parametrize("gate_bytes", [b"", b"N", b"g", b"\n", b"GG"])
def test_run_after_A_does_not_exec_unless_exact_G(tmp_path, monkeypatch, gate_bytes):
    stock = _make_fake_stock(tmp_path)
    res_r, res_w, gate_r, gate_w = _make_pipes()
    exec_calls: list[tuple[str, list[str]]] = []
    fake_lib = _FakeSandboxLib(check_returns=[0, 1], init_rc=0)

    monkeypatch.setattr(connector_macos.sys, "platform", "darwin")
    monkeypatch.setattr(connector_macos, "_load_libsystem", lambda: fake_lib)
    monkeypatch.setattr(connector_macos.os, "chdir", lambda _p: None)
    monkeypatch.setattr(connector_macos.os, "execv", lambda p, a: exec_calls.append((p, list(a))))

    try:
        if gate_bytes:
            os.write(gate_w, gate_bytes)
        os.close(gate_w)
        gate_w = -1
        rc = connector_macos.run(_valid_argv(res_w, gate_r, stock))
        assert os.read(res_r, 8) == b"A"
        assert rc == connector_macos.EXIT_GATE_DENIED
        assert exec_calls == []
    finally:
        _close_fds(res_r, res_w, gate_r, gate_w)


def test_run_handles_chdir_write_and_execv_failures_without_fallback(tmp_path, monkeypatch):
    stock = _make_fake_stock(tmp_path)
    res_r, res_w, gate_r, gate_w = _make_pipes()
    exec_calls: list[tuple[str, list[str]]] = []
    fake_lib = _FakeSandboxLib(check_returns=[0, 1], init_rc=0)

    monkeypatch.setattr(connector_macos.sys, "platform", "darwin")
    monkeypatch.setattr(connector_macos, "_load_libsystem", lambda: fake_lib)
    monkeypatch.setattr(connector_macos.os, "execv", lambda p, a: exec_calls.append((p, list(a))))

    try:
        # 1. chdir failure stops before policy.
        monkeypatch.setattr(connector_macos.os, "chdir", lambda _p: (_ for _ in ()).throw(OSError(errno.EACCES, "nope")))
        assert connector_macos.run(_valid_argv(res_w, gate_r, stock)) == connector_macos.EXIT_POLICY_UNCERTAIN
        assert fake_lib.init_calls == []
        assert exec_calls == []

        # 2. result_fd write failure (parent closed read end) stops before exec.
        monkeypatch.setattr(connector_macos.os, "chdir", lambda _p: None)
        os.close(res_r)
        res_r = -1
        fake_lib_2 = _FakeSandboxLib(check_returns=[0, 1], init_rc=0)
        monkeypatch.setattr(connector_macos, "_load_libsystem", lambda: fake_lib_2)
        os.write(gate_w, b"G")
        assert connector_macos.run(_valid_argv(res_w, gate_r, stock)) == connector_macos.EXIT_GATE_DENIED
        assert exec_calls == []
    finally:
        _close_fds(res_r, res_w, gate_r, gate_w)

    # 3. execv OSError returns EXIT_EXEC_FAILED cleanly.
    res_r2, res_w2, gate_r2, gate_w2 = _make_pipes()
    try:
        fake_lib_3 = _FakeSandboxLib(check_returns=[0, 1], init_rc=0)
        monkeypatch.setattr(connector_macos, "_load_libsystem", lambda: fake_lib_3)
        monkeypatch.setattr(
            connector_macos.os,
            "execv",
            lambda _p, _a: (_ for _ in ()).throw(OSError(errno.ENOEXEC, "bad exec")),
        )
        os.write(gate_w2, b"G")
        rc = connector_macos.run(_valid_argv(res_w2, gate_r2, stock))
        assert os.read(res_r2, 8) == b"A"
        assert rc == connector_macos.EXIT_EXEC_FAILED
    finally:
        _close_fds(res_r2, res_w2, gate_r2, gate_w2)


def test_loading_error_is_not_an_unsupported_mechanism(monkeypatch):
    def failed(*args, **kwargs):
        raise OSError(errno.EMFILE, 'no descriptors')

    monkeypatch.setattr(connector_macos.sys, 'platform', 'darwin')
    monkeypatch.setattr(ctypes, 'CDLL', failed)
    with pytest.raises(OSError):
        connector_macos.apply_policy(b'/unused', 5013, 5151)


def test_isolated_subprocess_invalid_cli_exits_silently_without_output(tmp_path):
    """Verify sys.executable -I -S -B runs standalone with zero project imports and zero stderr/stdout on failure."""
    script_path = Path(os.path.realpath(connector_macos.__file__))
    stock = _make_fake_stock(tmp_path)
    res_r, res_w, gate_r, gate_w = _make_pipes()
    clean_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "LANG": "C",
        "LC_ALL": "C",
    }
    try:
        # Invalid metrics==ui collision: exits nonzero BEFORE touching Seatbelt, zero output, zero pipe bytes.
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                str(script_path),
                str(res_w),
                str(gate_r),
                "8765",
                str(stock),
                "tunnel",
                "--metrics",
                "127.0.0.1:8765",
                "--no-autoupdate",
                "run",
            ],
            env=clean_env,
            pass_fds=(res_w, gate_r),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5.0,
        )
        os.close(res_w)
        res_w = -1
        assert proc.returncode == connector_macos.EXIT_INVALID_ARGS
        assert proc.stdout == b""
        assert proc.stderr == b""
        assert os.read(res_r, 8) == b""
    finally:
        _close_fds(res_r, res_w, gate_r, gate_w)
