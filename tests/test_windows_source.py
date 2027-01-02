"""Windows one-shot source boundary. Synthetic files and process identities only."""
from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tarfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from core import windows_source_process as observer


@pytest.mark.parametrize("code", ["pipe_untrusted", "session_unavailable"])
def test_windows_refusal_renders_its_own_catalog_entry(code):
    from storage.vault_service import SourceError
    from vibe import i18n

    refusal = SourceError(code)
    assert refusal.code == code and refusal.message_key == "vault.onepassword." + code
    for language in ("en", "zh"):
        catalog = Path(i18n.__file__).with_name(language + ".json")
        expected = json.loads(catalog.read_text(encoding="utf-8"))["vault"]["onepassword"][code]
        assert i18n.t(refusal.message_key, language, **refusal.message_args) == expected
        if language == "en":
            assert str(refusal) == expected


@pytest.mark.parametrize("status, output", [(0, b'{"file":null,"sha256":null}'), (64, b"usage")])
def test_windows_capability_remembers_no_helper_only_for_that_binary(monkeypatch, tmp_path, status, output):
    from types import SimpleNamespace
    from vibe import api, windows_source as wire

    # Two page loads must verify twice but start a CLI-only build just once.
    launch = SimpleNamespace(exec_path=str(tmp_path / "avault.exe"), target="windows-x64", sha256="a" * 64)
    verify = Mock(return_value=launch)
    probe = Mock(return_value=SimpleNamespace(returncode=status, stdout=output))
    monkeypatch.setattr(api, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(wire, "os", api.os)
    monkeypatch.setattr(api, "_prepare_verified_avault_launch", verify)
    monkeypatch.setattr(api, "_avault_subprocess_env", lambda path: {})
    monkeypatch.setattr(wire.subprocess, "run", probe)
    assert not api.avault_supports_onepassword()
    assert not api.avault_supports_onepassword()
    assert verify.call_count == 2 and probe.call_count == 1

    # Same path, new digest: probe again. An interrupted probe is not a report.
    launch.sha256 = "b" * 64
    probe.side_effect = [OSError(), probe.return_value]
    assert not api.avault_supports_onepassword()
    assert not api.avault_supports_onepassword()
    assert probe.call_count == 3


@pytest.mark.parametrize("missing", [(), (0,), (1,), (2,), (0, 1, 2)])
def test_windows_run_spawn_refusal_closes_both_pipes_without_retry(monkeypatch, missing):
    # The installed test exercises normal delivery. A refusal during CreateProcess
    # must neither leak an inheritable endpoint nor retry on the old stdin wire.
    import errno
    import sys
    from types import SimpleNamespace

    from storage.vault_service import SourceError
    from vibe import api, windows_source as wire

    endpoints = []
    make_pipe = wire.pipe

    def observed_pipe():
        pair = make_pipe()
        endpoints.extend(pair)
        return pair

    def stream_stat(fd):
        # A private pipe could already occupy this slot after the first pipe().
        if not endpoints and fd in missing:
            raise OSError(errno.EBADF, "no stream")
        return object()

    refused = Mock(side_effect=OSError())
    handles = Mock()
    monkeypatch.setattr(wire, "os", SimpleNamespace(**{**vars(os), "fstat": stream_stat,
                                                       "set_handle_inheritable": handles}))
    monkeypatch.setattr(wire, "pipe", observed_pipe)
    monkeypatch.setattr(api, "_avault_subprocess_env", lambda *a, **kw: {})
    monkeypatch.setattr(wire.subprocess, "STARTUPINFO", SimpleNamespace, raising=False)
    monkeypatch.setattr(wire.subprocess, "Popen", refused)
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=lambda fd: fd))
    launch = SimpleNamespace(exec_path="avault.exe", resolved_source_path="avault.exe")
    with pytest.raises(SourceError):
        wire.exchange(SimpleNamespace(launch=launch), {"type": "deliver.run"})
    refused.assert_called_once()
    args, options = refused.call_args
    assert args[0] == ["avault.exe", "source", "exchange", "--run-stdio"]
    for fd, key in enumerate(("stdin", "stdout", "stderr")):
        assert options[key] == (wire.subprocess.DEVNULL if fd in missing else fd)
    inherited = options["startupinfo"].lpAttributeList["handle_list"]
    assert len(set(inherited)) == 2 and options["close_fds"]
    assert options["env"] == {"AVAULT_SOURCE_REQUEST": str(inherited[0]), "AVAULT_SOURCE_RESULT": str(inherited[1])}
    assert [call.args for call in handles.call_args_list] == [(h, True) for h in inherited]
    assert len(endpoints) == 4 and all(f.closed for f in endpoints)


@pytest.mark.parametrize("identity", ["different", "unreadable", "gone", "missing", "alias", "expected"])
def test_observe_only_the_reported_image_through_the_open_handle(monkeypatch, tmp_path, identity):
    # A launcher relinquishes its process handle before returning the PID.
    # Neither a recycled PID nor failed observation can turn into permission to kill.
    kernel = Mock(spec=["OpenProcess", "QueryFullProcessImageNameW", "WaitForSingleObject", "CloseHandle"])
    kernel.OpenProcess.return_value = 456
    image = tmp_path / "avault-op-0123456789ab.exe"
    actual = image
    if identity != "missing":
        image.write_bytes(b"synthetic")
    if identity == "different":
        actual = image.with_name("other.exe")
        actual.write_bytes(image.read_bytes())
    elif identity == "alias":
        actual = image.with_name("alias.exe")
        os.link(image, actual)

    def query(handle, flags, path, size):
        assert handle == 456
        path.value = str(actual)
        return identity != "unreadable"

    kernel.QueryFullProcessImageNameW.side_effect = query
    kernel.WaitForSingleObject.return_value = 0 if identity == "gone" else 258
    monkeypatch.setattr(observer, "_kernel", lambda: kernel)
    if identity in ("expected", "alias"):
        process = observer.HelperProcess(123, image)
        assert not process.exited()
        kernel.WaitForSingleObject.return_value = 0
        assert process.exited(5000)
        kernel.WaitForSingleObject.assert_called_with(456, 5000)
        process.close()
    else:
        with pytest.raises(OSError):
            observer.HelperProcess(123, image)
    kernel.OpenProcess.assert_called_once_with(0x101000, False, 123)
    kernel.CloseHandle.assert_called_once_with(456)


@pytest.mark.parametrize("extra", [None, "other.dll", "avault-op-ffffffffffff.exe"])
def test_windows_archive_extracts_just_the_pair(tmp_path, extra):
    from vibe import api

    # Unlike the older CLI-only packaging, a pair has an exact two-file layout.
    helper = "avault-op-0123456789ab.exe"
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as members:
        for name in ["avault.exe", helper] + ([extra] if extra else []):
            member = tarfile.TarInfo(name)
            member.size = len(name)
            members.addfile(member, io.BytesIO(name.encode()))
    target = tmp_path / "avault.exe"
    if extra:
        with pytest.raises(ValueError):
            api._extract_avault_binary(archive.getvalue(), target, target.name)
        assert not list(tmp_path.iterdir())
    else:
        sibling = api._extract_avault_binary(archive.getvalue(), target, target.name)
        assert sibling == tmp_path / helper and sibling.read_bytes() == helper.encode()
        assert target.read_bytes() == b"avault.exe"


@pytest.mark.skipif(os.name != "nt", reason="Windows private generation ACLs and file sharing")
def test_windows_native_stage_checks_full_hash_and_never_replaces_a_running_generation(monkeypatch, tmp_path):
    from core import avault_verification as av

    # No candidate is run. Simulate a verified CLI's keyless report; exercise
    # the real owner/DACL, read-only, link-count and immutable generation checks.
    target = av.avault_platform_target()[0]
    content = b"synthetic windows executable"
    digest = hashlib.sha256(content).hexdigest()
    table = av._DigestTable({"0.1.24": {target: (digest, len(content))}},
                            {target: {digest: ("0.1.24", len(content))}},
                            {target: frozenset({len(content)})}, ("0.1.24",))
    monkeypatch.setattr(av, "_load_digest_table", lambda: table)
    cli = tmp_path / "avault.exe"
    cli.write_bytes(content)
    launch = av.prepare_verified_avault_launch(configured_path=str(cli))
    expected = b"offline test peer"
    pin = hashlib.sha256(expected).hexdigest()
    name = f"avault-op-{pin[:12]}.exe"
    source = cli.with_name(name)
    source.write_bytes(expected)
    wrong = pin[:12] + ("0" if pin[12] != "0" else "1") + pin[13:]
    with pytest.raises(av.AvaultStagingError):
        av.stage_windows_source_helper(launch, name=name, sha256=wrong)
    assert not (Path(launch.exec_dir) / name).exists()
    staged = av.stage_windows_source_helper(launch, name=name, sha256=pin)
    assert staged.read_bytes() == expected and not staged.stat().st_mode & stat.S_IWRITE
    hashes = Mock(wraps=av._hash_open_fd_bounded)
    monkeypatch.setattr(av, "_hash_open_fd_bounded", hashes)
    with staged.open("rb") as running:
        source.write_bytes(b"replacement")
        assert av.stage_windows_source_helper(launch, name=name, sha256=pin) == staged
        # Still hash the CLI; do not reread the unchanged helper under the lock.
        assert [call.args[1] for call in hashes.call_args_list] == [len(content)]
        assert running.read() == expected
        with pytest.raises(av.AvaultStagingError):
            av.stage_windows_source_helper(launch, name=name, sha256=wrong)
    extra = staged.with_name("other.dll")
    extra.write_bytes(b"unexpected")
    with pytest.raises(av.AvaultStagingError):
        av.stage_windows_source_helper(launch, name=name, sha256=pin)
    extra.unlink()
    stamp = staged.stat().st_mtime_ns
    staged.chmod(stat.S_IWRITE)
    with pytest.raises(av.AvaultStagingError):
        av.stage_windows_source_helper(launch, name=name, sha256=pin)
    staged.write_bytes(b"x" * len(expected))
    os.utime(staged, ns=(stamp, stamp))
    staged.chmod(stat.S_IREAD)
    try:
        with pytest.raises(av.AvaultStagingError):
            av.stage_windows_source_helper(launch, name=name, sha256=pin)
    finally:
        staged.chmod(stat.S_IWRITE)


@pytest.mark.skipif(os.name != "nt", reason="Windows process identity")
def test_windows_native_reject_live_unrelated_pid(tmp_path: Path):
    import sys

    # QueryFullProcessImageNameW returns the ordinary path, not the extended one.
    alias = Path("\\\\?\\" + str(Path(sys._base_executable).resolve()))
    process = observer.HelperProcess(os.getpid(), alias)
    try:
        assert not process.exited()
    finally:
        process.close()
    other = tmp_path / "avault-op-0123456789ab.exe"
    other.touch()
    with pytest.raises(OSError, match="identity unavailable"):
        observer.HelperProcess(os.getpid(), other)
