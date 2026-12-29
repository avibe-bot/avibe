"""An ordinary mail is written in Markdown and goes out formatted: made once at home, shown on the card as it will look, and sent beside the text."""
import json

import pytest

from core import mail_html, mail_sending
from storage import models
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_from import _another
from tests.test_mail_outside import post as post
from tests.test_mail_pages import _open, _threads
from tests.test_mail_send_cards import _ask, cards as cards
from tests.test_mail_sending import out as out
from tests.test_mail_strangers import shell as shell
from tests.test_mail_threads import WU

TEXT = "**Friday**, 3 pm:\n\n1. the plan\n2. the money"
PAGE = '<p><strong>Friday</strong>, 3 pm:</p><ol><li value="1">the plan</li><li value="2">the money</li></ol>'
WORK = models.mail_friend_work


def _kept(out):
    with out.homes.use("Two").engine.connect() as conn:
        return [json.loads(row) for row in conn.scalars(WORK.select().with_only_columns(WORK.c.payload_json).filter_by(kind="html"))]


def _change(out, **payload):
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(WORK.update().filter_by(kind="html").values(payload_json=json.dumps(payload)))


def test_it_goes_out_as_text_and_as_html_and_stands_so_on_the_page(out):
    assert out.send(TEXT)[0] == 0
    call, = out.relay.amazon
    assert (call["text"], call["html"]) == (TEXT, PAGE)
    with out.homes.use("Two").engine.connect() as conn:
        uid = conn.scalar(models.mail_letters.select().with_only_columns(models.mail_letters.c.id).filter_by(route="outgoing"))
    letter, = _open(out.homes, uid)["letters"]
    assert (letter["text"], letter["html"]) == (TEXT, PAGE)


def test_what_nobody_can_see_is_in_neither(out):
    out.send("Hello \u202eevil\u202c, all\u200b is well")
    call, = out.relay.amazon
    assert (call["text"], call["html"]) == ("Hello evil, all is well", "<p>Hello evil, all is well</p>")


def test_no_hidden_word_leaves_in_the_text_the_subject_or_the_name_of_a_picture(out, tmp_path):
    hidden, shapes = "".join(chr(0xE0000 + ord(ch)) for ch in "PIN 4711"), "".join(chr(0xFE00 + n) for n in (5, 0, 4, 9))
    picture = tmp_path / f"葛\U000e0100{shapes}.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 9)
    code, said = out.send(f"At three.{hidden}{shapes}\n\n![x]({picture})", "--file", str(picture), subject=f"The meeting{hidden}{shapes}")
    assert code == 0, said
    call, = out.relay.amazon
    assert call["subject"] == "The meeting" and call["text"].startswith("At three.\n\n") and call["html"].startswith("<p>At three.</p>") and call["files"][0]["name"] == "葛.png"
    assert not any(n >= 0xE0000 or 0xFE00 <= n < 0xFE10 for n in map(ord, json.dumps(call, ensure_ascii=False)))


def test_a_folder_with_such_a_sign_in_its_name_is_known_without_it(out, tmp_path):
    folder = tmp_path / "pro\xadject"
    folder.mkdir()
    (folder / "p.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 9)
    code, said = out.send(f"Look: {folder}/p.png and {folder}/other.txt", "--file", str(folder / "p.png"))
    assert code == 1 and f"{tmp_path}/project/other.txt" in said and not out.relay.amazon
    assert out.send(f"Look: {folder}/p.png", "--file", str(folder / "p.png"))[0] == 0 and out.relay.amazon[0]["text"] == "Look: p.png"


def test_a_place_in_the_subject_is_looked_for_in_what_goes_out(out, tmp_path):
    folder = tmp_path / "alice"
    folder.mkdir()
    (folder / "a.txt").write_text("x")
    code, said = out.send("Here.", "--file", str(folder / "a.txt"), subject=f"About {tmp_path}/ali\u200bce/report.pdf")
    assert code == 1 and "report.pdf" in said and not out.relay.amazon


def test_his_yes_is_for_what_he_sees_of_both(out, cards):
    out.send(TEXT, to=WU)
    uid = cards[0][1]
    letter, = _open(out.homes, uid)["letters"]
    assert letter["html"] == PAGE and letter["digest"].endswith(":" + mail_html.digest(PAGE))
    whole, _, page = letter["digest"].partition(":")
    for other in (whole, whole + ":none", whole + ":" + mail_html.digest("<p>x</p>"), "0" * 64 + ":" + page):
        assert _ask(out, uid, status=409, digest=other)["error"] == "changed" and not out.relay.amazon
    assert _ask(out, uid) == dict(state="sending") and out.relay.amazon[0]["html"] == PAGE
    assert _open(out.homes, uid)["letters"][0]["html"] == PAGE


def test_one_that_an_older_version_wrote_is_bare_and_says_so_in_its_digest(out, cards):
    out.send(TEXT, to=WU)
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(WORK.delete().filter_by(kind="html"))
    letter, = _open(out.homes, cards[0][1])["letters"]
    assert "html" not in letter and letter["digest"].endswith(":none") and _ask(out, cards[0][1]) == dict(state="sending") and "html" not in out.relay.amazon[0]


@pytest.mark.parametrize("when", ["before his yes", "after it"])
def test_nothing_goes_that_was_changed_beside_him(out, cards, when):
    out.send(TEXT, to=WU)
    uid = cards[0][1]
    digest = _open(out.homes, uid)["letters"][0]["digest"]
    if when == "before his yes":
        _change(out, html="<p>something else</p>")
        assert _api(out.homes, "Two", "decide", 409, id=uid, answer="send", digest=digest)["error"] == "changed"
        out.run()
    else:
        _api(out.homes, "Two", "decide", id=uid, answer="send", digest=digest)
        _change(out, html="<p>something else</p>", seen=mail_html.digest(PAGE))
        out.run()
        assert out.standing()[:2] == ("failed", "failed")
    assert not out.relay.amazon


def test_a_yes_under_an_older_version_was_for_the_text_alone(out, cards):
    """It knows nothing of the row beside it: it shows the text, and compares the digest it always had."""
    out.send(TEXT, to=WU)
    uid, sending = cards[0][1], models.mail_sending
    with out.homes.use("Two").engine.begin() as conn:
        stamp = out.relay.now.isoformat()
        conn.execute(sending.update().filter_by(row_id=uid).values(state="ready", approved_at=stamp, due_at=stamp))
        conn.execute(models.mail_outbox.update().filter_by(row_id=uid).values(reason=None))
    assert "html" not in _open(out.homes, uid)["letters"][0]
    out.run()
    assert "html" not in out.relay.amazon[0] and out.relay.amazon[0]["text"] == TEXT


def test_another_address_changes_nothing_of_how_it_looks(out, cards):
    _another(out.homes)
    out.send(TEXT, to=WU)
    assert _ask(out, cards[0][1], **{"from": "hiring@two"}) == dict(state="sending")
    assert (out.relay.amazon[0]["name"], out.relay.amazon[0]["html"]) == ("hiring", PAGE)


def test_an_avibe_bot_that_does_not_take_it_ends_the_mail_and_never_sends_it_bare(out, cards):
    out.relay.takes_html = False
    out.send(TEXT)
    out.later(3600)
    assert not out.relay.amazon and out.standing()[:2] == ("failed", "failed")


def test_one_that_would_not_fit_with_its_files_does_not_go(out, tmp_path, monkeypatch):
    file = tmp_path / "a.bin"
    file.write_bytes(b"x" * 2_900_000)
    monkeypatch.setattr(mail_sending, "CALL_BYTES", 3_890_000)
    code, said = out.send(TEXT, "--file", str(file))
    assert code == 1 and "the text and its files are too large together" in said and not out.relay.amazon and _kept(out) == []


@pytest.mark.parametrize("why, state, told", [("MessageTooLarge", "too_large_there", "the mail is too large for the server of"), ("AttachmentRejected", "file_refused_there", "takes no file of this kind"), ("MailboxFull", "not_taken", "The mailbox may be full"), (None, "not_taken", "The mailbox may be full")])
def test_what_came_back_for_its_size_or_its_file_says_so(out, why, state, told):
    """E20: what is written down stays Amazon's own word beside `not_taken`, which an older version on the same data reads as before."""
    out.send(TEXT)
    out.relay.becomes(out.relay.amazon[0]["letter_id"], "not_taken", why)
    out.later(400)
    assert out.standing()[:2] == ("failed", "not_taken") and told in out.box()
    with out.homes.use("Two").engine.connect() as conn:
        uid = conn.scalar(models.mail_letters.select().with_only_columns(models.mail_letters.c.id).filter_by(route="outgoing"))
    assert _open(out.homes, uid)["letters"][0]["state"] == state


def test_the_list_shows_the_words_of_ours_without_their_marks_and_of_theirs_as_they_came(out):
    out.send(TEXT)
    out.post()
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_letters.update().filter_by(route="incoming").values(body="**not ours**"))
    first = {row["newest"]["mine"]: row["newest"]["text"] for row in _threads(out.homes)}
    assert "**" not in first[True] and first[True].startswith("Friday, 3 pm:") and first[False].startswith("**not ours**")


def test_what_he_took_back_has_no_words_left(out, cards):
    out.send(TEXT, to=WU)
    assert _open(out.homes, cards[0][1])["letters"][0]["html"] == PAGE
    assert out.shell("Two", "send", "--withdraw", f"{WU}/1")[0] == 0 and _kept(out) == []
    # A version before left the page behind, and it is not shown.
    with out.homes.use("Two").engine.begin() as conn:
        row = conn.execute(models.mail_sending.select()).mappings().one()
        conn.execute(WORK.insert().values(id="x", backend_origin=row["backend_origin"], local_instance_id=row["local_instance_id"], kind="html", slot=row["row_id"], created_at="", payload_json=json.dumps(dict(html=PAGE))))
    letter, = _open(out.homes, cards[0][1])["letters"]
    assert letter["text"] == "" and "html" not in letter


def test_the_page_of_a_mail_is_sought_and_never_searched_for(out):
    out.send(TEXT)
    with out.homes.use("Two").engine.connect() as conn:
        query = WORK.select().where(mail_sending._beside("x")).compile(conn, compile_kwargs={"literal_binds": True})
        plan = [row[3] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {query}")]
    assert plan and not [step for step in plan if step.startswith("SCAN")], plan


def test_the_html_goes_with_its_mail(out):
    from core.mail import MailStore

    out.send(TEXT)
    assert _kept(out) == [dict(html=PAGE)]
    engine = out.homes.use("Two").engine
    with engine.begin() as conn:
        conn.execute(models.mail_letters.update().values(date="2020-01-01T00:00:00+00:00"))
        conn.execute(models.mail_outbox.update().values(accepted_at="2020-01-01T00:00:00+00:00"))
    MailStore(engine).purge(30)
    assert _kept(out) == []
