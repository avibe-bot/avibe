"""Failure detection for the parent reading a native owner's published boundary."""
import errno
from pathlib import Path

import pytest

from tests.fixtures import control_files


def test_wait_for_file_rejects_a_parseable_prefix(tmp_path, monkeypatch):
    # Advance the slow writer only between polls: even a valid integer can be a partial PID.
    path = tmp_path / "child.pid"
    with path.open("w", encoding="utf-8") as writer:
        chunks = iter(["12", "34\n"])

        def write_next_chunk(seconds):
            writer.write(next(chunks))
            writer.flush()

        monkeypatch.setattr(control_files, "sleep", write_next_chunk)
        assert control_files.wait_for_file(path) == "1234"


def test_wait_for_file_rejects_an_unfinished_record_at_the_deadline(tmp_path):
    path = tmp_path / "stop.probe"
    path.write_text("busy", encoding="utf-8")
    with pytest.raises(AssertionError, match="stop.probe"):
        control_files.wait_for_file(path, timeout=0)


@pytest.mark.parametrize("case", [
    "transient", "native_sharing", "persistent", "near_deadline", "owner_exited", "not_windows", "unrelated_winerror",
])
def test_owner_witness_read_denial(tmp_path, monkeypatch, case):
    path = tmp_path / "boundary.json"
    control_files.publish(path, "witness")
    denied = PermissionError(errno.EACCES, "Permission denied", str(path))
    if case in {"native_sharing", "unrelated_winerror"}:
        denied.winerror = 32 if case == "native_sharing" else 1
    read_text = Path.read_text
    reads = 0

    def read(self, **kwargs):
        nonlocal reads
        assert self == path
        reads += 1
        if case in {"transient", "native_sharing"} and reads == 2:
            return read_text(self, **kwargs)
        raise denied

    elapsed = 0.0
    deadline = 0.015 if case == "near_deadline" else 60.0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds
        assert 0 < seconds and elapsed <= min(2.0, deadline)

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(control_files, "platform", "linux" if case == "not_windows" else "win32")
    monkeypatch.setattr(control_files, "monotonic", lambda: elapsed)
    monkeypatch.setattr(control_files, "sleep", sleep)

    def poll():
        return 0 if case == "owner_exited" else None

    def wait():
        return control_files.wait_for_owner_witness(path, deadline=deadline, poll=poll)

    if case in {"transient", "native_sharing"}:
        assert wait() == "witness\n"
        assert reads == 2
    else:
        with pytest.raises(PermissionError) as caught:
            wait()
        assert caught.value is denied  # preserve errno and the original filename
        if case in {"not_windows", "owner_exited", "unrelated_winerror"}:
            assert reads == 1
        else:
            assert reads > 1 and elapsed > 0
