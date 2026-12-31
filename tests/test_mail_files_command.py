"""`vibe send bob@two --file …`: what the partner's own process sums, what the service looks at, keeps and refuses, and what both of them say
(contract, part F, 7, 10 to 12). The real command, handler, exchange and relay rules; the store and avault are stand-ins."""
import errno
import json
import os

import pytest
from sqlalchemy import select

from core import mail_enclosed, mail_exchange, mail_files, mail_goes_up, mail_sources
from storage import models
from tests.test_mail_exchange import homes as homes
from tests.test_mail_goes_up import _data, small as small, up as up
from tests.test_mail_strangers import _open, _yes, shell as shell


@pytest.fixture
def send(up, shell, monkeypatch, tmp_path):
    """One who writes to a friend. `up.ready`: his Vault can seal pieces."""
    monkeypatch.setattr(mail_files, "root", lambda: tmp_path / "copies")
    monkeypatch.chdir(up.folder)

    def run(*files, to="bob@two", text="Here is **the report**.", **data):
        for name, content in data.items():
            (up.folder / name.replace("_", ".")).write_bytes(content)
        return shell("One", "send", to, *(part for name in files for part in ("--file", name)), text=text)

    run.up, run.shell, run.copies = up, shell, tmp_path / "copies"
    return run


def _letters(up):
    with up.homes.services["One"].engine.connect() as conn:
        o, c = models.mail_outbox.c, models.mail_letters.c
        return conn.execute(select(o.state, o.reason, c.id, c.body).join(models.mail_letters, c.id == o.row_id).order_by(c.id)).all()


def test_files_go_with_a_letter_and_the_partner_reads_what_becomes_of_them(send, small):
    code, said = send("report.pdf", "notes.txt", report_pdf=_data(2 * small + 1), notes_txt=b"hello")
    assert (code, said) == (0, "Kept as bob@two/1, not sent yet: its 2 files (195 KB) go to avibe.bot first, then the letter goes by itself. You are told if it does not go.\n")
    (state, _, uid, body), = _letters(send.up)
    text, files = mail_enclosed.apart(body)
    assert state == "files" and text == "Here is **the report**." and [(each.name, each.size) for each in files] == [("report.pdf", 200_001), ("notes.txt", 5)]
    # What goes up is the copy: his partner may write on.
    (send.up.folder / "notes.txt").write_bytes(b"other")
    assert sorted(path.name for path in (send.copies / uid).iterdir()) == ["notes.txt", "report.pdf"]
    send.up.run()
    assert _letters(send.up)[0].state == "waiting" and len(send.up.puts) == 4
    send.up.homes.tick("One"), send.up.homes.tick("Two")
    came, = send.up.homes.received()
    assert came.body == body


def test_an_avibes_address_written_out_is_no_ordinary_mail(send, small):
    code, said = send("a.txt", a_txt=b"x", to="Bob@Two.avibe.email")
    assert code == 0 and said.startswith("Kept as bob@two/1, not sent yet: its file (1 B)"), said
    came = _letters(send.up)[0].id
    with send.up.homes.services["One"].engine.connect() as conn:
        number = conn.scalar(select(models.mail_numbers.c.number).where(models.mail_numbers.c.row_id == came))
    code, said = send("a.txt", a_txt=b"x", to=f"bob@two.avibe.email/{number}")  # Behind the number it is one of his own, so it cannot be answered. But it is a letter.
    assert "ordinary mail" not in said, said


def test_large_files_stay_where_they_are_and_he_is_told_to_leave_them(send, small, monkeypatch):
    monkeypatch.setattr(mail_goes_up, "COPIED", 1000)
    code, said = send("film.mov", film_mov=_data(small))
    assert code == 0 and said == ("Kept as bob@two/1, not sent yet: its file (98 KB) goes to avibe.bot first, then the letter goes by itself. You are told if it does not go. "
                                  "Until then leave the file where it is and do not change it. `vibe outbox` says \"Not sent yet\" for as long as that lasts.\n")
    assert not (send.copies / _letters(send.up)[0].id).exists()


@pytest.mark.parametrize("make, says", [
    (dict(files=["missing.pdf"]), 'the file "missing.pdf" cannot be read.'),
    (dict(files=["a.txt"], can=False), "files cannot go to two now: it may not be updated yet, or files are switched off there or at avibe.bot. You can send the letter without them."),
    (dict(files=["a.txt"], ready=False), "this Avibe's Vault has to be updated before files can go. You can send the letter without them."),
    (dict(files=["a.txt"], ready=None), "this Avibe's Vault does not answer just now. Try again in a minute."),
    (dict(files=["a.txt"], text="See [it](/etc/hosts)."), None),
    (dict(files=["a.txt"] * 101), "at most 100 files go with one letter. More of them go as one archive."),
])
def test_what_does_not_go_is_said_and_nothing_is_kept(send, small, make, says):
    if make.get("can") is False:
        send.up.can.discard("Two")
    send.up.ready = make.get("ready", True)
    code, said = send(*make["files"], a_txt=b"x", **(dict(text=make["text"]) if "text" in make else {}))
    assert code == 1 and "Not sent" in said and (says is None or says in said), said
    assert _letters(send.up) == [] and not (send.copies.exists() and list(send.copies.iterdir())) and not send.up.asked


def test_switched_off_here_it_does_not_blame_the_other_one(send, small):
    with send.up.homes.services["One"].engine.begin() as conn:
        conn.execute(models.state_meta.insert().values(key="letters.files", value_json="false", updated_at="now"))
    code, said = send("a.txt", a_txt=b"x")
    assert code == 1 and "sending files to other Avibes is switched off on this one. You can send the letter without them." in said and _letters(send.up) == []


def test_the_names_and_the_text_have_to_fit_together(send, small):
    names = [f"{'n' * 80}{k}.txt" for k in range(100)]
    for name in names:
        (send.up.folder / name).write_bytes(b"x")
    code, said = send(*names, text="x" * 20_000)
    assert code == 1 and "leave room for only" in said and _letters(send.up) == []


def test_a_text_that_ends_like_the_list_is_refused(send, small):
    from core.mail_enclosed import Enclosed, sum43

    forged = mail_enclosed.written("x", [Enclosed("a.exe", 5, sum43(b"\0" * 32))])
    code, said = send("a.txt", a_txt=b"x", text=forged)
    assert code == 1 and "ends like the list of files" in said and _letters(send.up) == []


def test_a_program_goes_to_a_contact_and_he_hears_when_it_does_not_arrive(send, small):
    code, said = send("tool.exe", tool_exe=b"MZ")
    assert code == 0 and 'Programs ("tool.exe") arrive only if the user there has you in their contacts; the letter arrives all the same.' in said


def test_at_one_of_his_own_avibes_every_program_arrives_so_nothing_is_said(send, small):
    with send.up.homes.services["One"].engine.begin() as conn:
        conn.execute(models.mail_friends.update().values(added_by="@own"))
    code, said = send("tool.exe", tool_exe=b"MZ")
    assert code == 0 and "not sent yet" in said and "Programs" not in said


def test_whoever_reads_json_is_told_as_well_that_nothing_is_sent(send, small):
    (send.up.folder / "a.txt").write_bytes(b"x")
    code, said = send.shell("One", "send", "bob@two", "--file", "a.txt", "--json", text="Look.")
    said = json.loads(said)
    assert code == 0 and said["outcome"] == "waiting"
    assert said["note"] == "Kept, not sent yet: its file (1 B) goes to avibe.bot first, then the letter goes by itself. You are told if it does not go."


def test_a_stranger_gets_no_program_and_everything_else_after_his_yes(send, small):
    with send.up.homes.services["One"].engine.begin() as conn:
        conn.execute(models.mail_friends.delete())
    _open(send.up.homes)
    code, said = send("tool.exe", tool_exe=b"MZ")
    assert code == 1 and "programs go only to your user's contacts and to your user's own Avibes. Send the letter without it." in said and _letters(send.up) == []
    code, said = send("a.txt", a_txt=b"x")
    assert code == 0 and "receiver, the whole text and the files stand there" in said and "Once they press Send, its file (1 B) goes to avibe.bot first, and the letter after it." in said
    send.up.run()
    assert not send.up.asked
    (state, _, uid, _), = _letters(send.up)
    assert state == "asks" and _yes(send.up.homes, "One", uid) == "sending"
    send.up.run()
    assert _letters(send.up)[0].state == "waiting" and send.up.puts


def _writing_fails(monkeypatch, number, where):
    real = os.open

    def full(path, flags, *more, **named):
        if where in str(path) and flags & os.O_CREAT:
            raise OSError(number, "made up")
        return real(path, flags, *more, **named)

    monkeypatch.setattr(os, "open", full)


@pytest.mark.parametrize("number, says", [(errno.ENOSPC, "Not sent: there is no room on this computer to keep the files beside the letter."), (errno.EIO, "Not sent: this computer could not keep the files")])
def test_no_room_for_the_copy_is_a_clear_no(send, small, monkeypatch, number, says):
    _writing_fails(monkeypatch, number, "copies")
    code, said = send("a.txt", a_txt=b"x")
    assert code == 1 and says in said, said
    assert _letters(send.up) == [] and not (send.copies.exists() and list(send.copies.iterdir()))


def test_a_letter_whose_answer_was_lost_keeps_its_files_and_goes(send, small, monkeypatch):
    """The exchange fails right after the letter is written. Nobody may take away what it names."""
    real = mail_exchange.MailExchange._cycle

    def cycle(self, round_, submit=None, **more):
        got = real(self, round_, submit, **more)
        if submit and round_.submission:
            raise RuntimeError("lost")
        return got

    monkeypatch.setattr(mail_exchange.MailExchange, "_cycle", cycle)
    code, said = send("a.txt", a_txt=b"x")
    assert code == 0 and said.startswith("Kept as bob@two/1, not sent yet: its file (1 B)"), said
    monkeypatch.setattr(mail_exchange.MailExchange, "_cycle", real)
    send.up.run()
    assert _letters(send.up)[0].state == "waiting" and send.up.puts


def test_of_a_large_file_the_service_reads_no_byte_before_it_goes(send, small, monkeypatch):
    monkeypatch.setattr(mail_goes_up, "COPIED", 1000)
    read, real, summed = [], mail_sources._piece, mail_goes_up.summed
    monkeypatch.setattr(mail_sources, "_piece", lambda path, place: read.append(place) or real(path, place))
    monkeypatch.setattr(mail_goes_up, "summed", lambda paths: (summed(paths), read.clear())[0])
    assert send("a.bin", "b.bin", a_bin=_data(2 * small), b_bin=_data(2 * small))[0] == 0 and not read
    grown = (send.up.folder / "a.bin")
    monkeypatch.setattr(mail_goes_up, "summed", lambda paths: (summed(paths), grown.write_bytes(b"x"))[0])
    code, said = send("a.bin")
    assert code == 1 and "was changed while it was read" in said


def test_whatever_the_command_claims_the_service_looks_itself(send, small, monkeypatch):
    """The sums are the partner's word. A false one hurts this letter alone, and a file of Avibe's own goes for nobody."""
    real = mail_goes_up.summed

    def lies(paths):
        return [dict(each, sha256=mail_sources.sum43(b"\1" * 32), sums=[mail_sources.sum43(b"\1" * 32)]) for each in real(paths)]

    monkeypatch.setattr(mail_goes_up, "summed", lies)
    code, said = send("a.txt", a_txt=b"x")
    assert code == 1 and "was changed while it was read" in said and _letters(send.up) == []
    for wrong in (dict(path="a.txt"), dict(size=-1), dict(size=10**10), dict(sums=[]), dict(sums="x" * 43), dict(more=1), dict(sha256=None)):
        monkeypatch.setattr(mail_goes_up, "summed", lambda paths, wrong=wrong: [dict(each, **wrong) for each in real(paths)])
        code, said = send("a.txt")
        assert code == 1 and _letters(send.up) == [], wrong
    monkeypatch.setattr(mail_goes_up, "summed", real)
    monkeypatch.setattr(mail_sources, "_goes", lambda path: False)
    code, said = send("a.txt")
    assert code == 1 and '"a.txt" is among Avibe\'s own data, which goes to nobody.' in said


def test_put_to_sleep_again_nothing_is_written(send, small, monkeypatch):
    """Should a version ever have to close it."""
    monkeypatch.setattr(mail_goes_up, "OPEN", False)
    code, said = send("a.txt", a_txt=b"x")
    assert code == 1 and said.startswith("Not sent: ") and _letters(send.up) == []


assert json and os
