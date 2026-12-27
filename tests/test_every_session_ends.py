"""The end of a Turn, for a Session that is no partner: the very same scenes, in its own chat, by its own id."""
import pytest

from storage import topic_list_setting, turn_speech
from tests import test_closing_slip as scenes
from tests.test_closing_slip import (  # noqa: F401
    slip, test_a_fault_of_ours_beside_the_line_is_no_failure_of_the_turn, test_a_restart_after_the_work_was_done_ends_the_turn,
    test_a_slip_beside_a_command_is_no_step_and_is_not_lost, test_his_message_beside_the_line_is_new_work,
    test_killed_at_any_write_nothing_is_lost_and_nothing_counts_twice, test_what_becomes_of_that_one_request_is_no_failure,
    test_words_that_reached_nobody_come_back_once,
)
from tests.test_vibey_agent import _SCOPES, _insert_session, engine, published, session, speech_partner  # noqa: F401

SID = "sesordinary01"


@pytest.fixture(autouse=True)
def an_ordinary_session(engine, speech_partner, monkeypatch):  # noqa: F811
    with engine.begin() as conn:
        _insert_session(conn, SID, _SCOPES["avibe"])
        topic_list_setting.update_settings(conn, {"enabled": True})
        turn_speech.set_every_session(conn, True)
    monkeypatch.setattr(scenes, "SID", SID)
