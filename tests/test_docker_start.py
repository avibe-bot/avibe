"""The container start asks the same two questions `vibe start` asks (vibe/docker_start.py)."""
import pytest

from vibe import device_cutover_handoff as handoff, docker_start


def test_decide_prints_one_only_when_a_move_is_pending(monkeypatch, capsys):
    for pending, expected in ((True, "1"), (False, "0")):
        monkeypatch.setattr(handoff, "pending_file_move_before_ui", lambda pending=pending: pending)
        assert docker_start.main(["decide"]) == 0
        assert capsys.readouterr().out.strip() == expected


def test_wait_succeeds_only_when_the_service_finished_its_start(monkeypatch):
    waited = []
    monkeypatch.setattr(handoff, "service_ready_before_ui", lambda pid, **_: waited.append(pid) or pid)
    assert docker_start.main(["wait", "4242"]) == 0 and waited == [4242]

    def refuses(pid, **_):
        raise handoff.DeviceNotReady("Service did not complete its device storage handoff")

    monkeypatch.setattr(handoff, "service_ready_before_ui", refuses)
    assert docker_start.main(["wait", "4242"]) == 1


@pytest.mark.parametrize("argv", [[], ["wait"], ["wait", "x"], ["decide", "now"], ["other"]])
def test_anything_else_is_a_usage_error(argv, capsys):
    assert docker_start.main(argv) == 2 and "usage" in capsys.readouterr().err
