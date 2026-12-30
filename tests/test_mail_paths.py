"""What the text of a mail says of files (mail contract, E15 and E16): a link leads to the web or to a file of this mail, and no path of this computer leaves it."""
import base64
import json
import os
import struct
from pathlib import Path
import time

import pytest

from core import mail_html, mail_paths
from core.mail import MailError
from storage import models
from tests.test_mail_exchange import homes as homes
from tests.test_mail_outside import post as post
from tests.test_mail_pages import _open
from tests.test_mail_send_cards import _ask, cards as cards
from tests.test_mail_sending import out as out
from tests.test_mail_strangers import shell as shell
from tests.test_mail_threads import WU

PNG = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 4, 3) + b"\x08\x02\0\0\0" + b"\0" * 8
HUGE = PNG.replace(struct.pack(">II", 4, 3), struct.pack(">II", 9000, 9000))
GIF = b"GIF89a" + struct.pack("<HHBBB", 4, 3, 0, 0, 0) + b"," + struct.pack("<HHHH", 0, 0, 4, 3) + b"\0" * 12


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A folder with files, in which the command is given, and a home beside it."""
    work, home = tmp_path / "work", tmp_path / "home"
    for name, data in {"a.pdf": b"x", "secret.pdf": b"x", "my files/my plan.pdf": b"x", "docs/report.pdf": b"x", "p.png": PNG, "q.png": GIF, "other/p.png": GIF}.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_bytes(data)
    home.mkdir()
    (work / "ln.pdf").symlink_to(work / "a.pdf")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(work)
    return work


def _settle(text, *files, folder, subject=""):
    enclosed = [mail_paths.Enclosed(Path(file).name, Path(file).name, str(file)) for file in files]
    return mail_paths.settle(mail_html.clean(text), subject, enclosed, str(folder))


# {W}: the folder of the command. The steward's 34 spellings and the gate deputy's 27 texts of 12-30, with what becomes of each.
GOES = {
    "in < >": ("see [plan](<{W}/my files/my plan.pdf>)", "see [plan](<my plan.pdf>)"), "relative": ("[r](docs/report.pdf)", "[r](report.pdf)"), "with ./": ("[r](./docs/report.pdf)", "[r](report.pdf)"), "its name": ("[r](a.pdf)", "[r](a.pdf)"),
    "%20": ("[r]({W}/my%20files/my%20plan.pdf)", "[r](<my plan.pdf>)"), "file://": ("[r](file://{W}/a.pdf)", "[r](a.pdf)"), "FILE://localhost": ("[r](FILE://localhost{W}/a.pdf)", "[r](a.pdf)"), "< file:// >": ("see <file://{W}/a.pdf>.", "see a.pdf."),
    "entity": ("[r](&#47;{V}/a.pdf)", "[r](a.pdf)"), "backslash": ("[r](\\/{V}/a.pdf)", "[r](a.pdf)"), "symlink": ("[r]({W}/ln.pdf)", "[r](a.pdf)"), "in a table": ("| f |\n|---|\n| ![x]({W}/p.png) |", "| f |\n|---|\n| ![x](p.png) |"),
    "in a quotation": ("> ![x\n> y]({W}/p.png)", "> ![x\n> y](p.png)"), "in a list": ("- a\n\n  - ![x]({W}/p.png)", "- a\n\n  - ![x](p.png)"), "over lines": ("[r](\n{W}/a.pdf\n)", "[r](\na.pdf\n)"), "a picture in a link": ("[![x]({W}/p.png)](https://a.example/)", "[![x](p.png)](https://a.example/)"),
    "in plain words": ("It is {W}/a.pdf, look.", "It is a.pdf, look."), "in plain words, at the end": ("It is {W}/a.pdf.", "It is a.pdf."), "in plain words, %20": ("It is {W}/my%20files/my%20plan.pdf", "It is my plan.pdf"), "between Chinese": ("文件在{W}/a.pdf的旁边", "文件在a.pdf的旁边"),
    "the words of a link": ("[{W}/a.pdf](a.pdf)", "[a.pdf](a.pdf)"), "in code": ("`{W}/secret.pdf`", "`{W}/secret.pdf`"), "behind the strokes of a block": ("```python {W}/secret.pdf\nx\n```",) * 2, "in a block of code": ("```\n[x]({W}/secret.pdf)\n```", "```\n[x]({W}/secret.pdf)\n```"), "indented": ("    [x]({W}/a.pdf)", "    [x]({W}/a.pdf)"),
    "the web": ("[x](https://a.example/) <https://a.example/b> <li@acme.example> [y](HTTPS://a.example) [z](mailto:li@acme.example)",) * 2, "a definition of the web": ("[x][r]\n\n[r]: https://a.example/",) * 2, "a footnote": ("x[^1]\n\n[^1]: Yes",) * 2, "a note": ("[重要]: 请在周五前回复\n[Note]: ~5 days, thanks!\n[1]: Smith 2020\n> [Alice]: hello",) * 2, "no words": ("![](docs/report.pdf) [](docs/report.pdf)", "![](report.pdf) [](report.pdf)"), "a word of an address": ("https://gitlab.example/tmp/x and /etc/hosts",) * 2,
}
REFUSED = {
    "not along": ("[r]({W}/secret.pdf)", "nowhere"), "a relative one": ("[r](docs/secret.pdf)", "nowhere"), "a name": ("[r](secret.pdf)", "nowhere"), "a space": ("[r]({W}/my files/my plan.pdf)", "no_link"), "a space in < >": ("[r](< {W}/secret.pdf>)", "nowhere"), "not closed": ("[r]({W}/secret.pdf", "no_link"),
    "a picture by a definition": ("![x][r]\n\n[r]: p.png", "no_link"), "a definition of ~": ("[x][r]\n\n[r]: ~/a.png", "nowhere"), "a reference": ("[x][r]\n\n[r]: {W}/secret.pdf", "nowhere"), "a shortcut": ("[r]\n\n[r]: {W}/secret.pdf", "nowhere"), "a footnote": ("x[^1]\n\n[^1]: {W}/secret.pdf", "nowhere"), "a link in a footnote": ("x[^1]\n\n[^1]: [y]({W}/secret.pdf)", "nowhere"), "< file:// >": ("<file://{W}/secret.pdf>", "nowhere"), "FILE://": ("[x](FILE://{W}/secret.pdf)", "nowhere"),
    "entity": ("[x](&#47;{V}/secret.pdf)", "nowhere"), "HTML": ('<a href="{W}/secret.pdf">x</a>', "folder"), "a picture of HTML": ('<img src="{W}/secret.pdf">', "folder"), "in HTML": ("<div>\n[x]({W}/secret.pdf)\n</div>", "nowhere"), "plain words": ("It lies in {W}/secret.pdf.", "folder"), "the folder alone": ("It lies in {W}.", "folder"),
    "another ending": ("{W}/a.pdf and {W}/a.pdf.bak", "folder"), "the words of a link": ("[{W}/secret.pdf](https://a.example)", "folder"), "a title": ('[x](https://a.example "{W}/secret.pdf")', "title"), "vscode": ("[x](vscode://file{W}/secret.pdf)", "nowhere"), "a page here": ("[x](http://127.0.0.1:5100/f?p={W}/secret.pdf)", "folder"),
    "a page here, encoded": ("[x](http://127.0.0.1:5100/f?p={Q}secret.pdf)", "folder"), "a link in the words of a picture": ("![[x]({W}/secret.pdf)](https://a.example/i.png)", "tangled"), "his home": ("see {H}/notes.txt", "folder"), "his home, in capitals": ("see {HU}/notes.txt", "folder"), "his home, with marks in it": ("see {M}/notes.txt", "folder"), "his home, with backslashes": ("see {B}/notes.txt", "folder"), "javascript": ("[x](javascript:alert(1))", "nowhere"), "nothing": ("[x]()", "nowhere"),
    "with a space before": ("[x](\u00a0{W}/secret.pdf)", "nowhere"), "Windows": ("[x](C:\\\\Users\\\\me\\\\a.png)", "nowhere"), "$HOME": ("[x]($HOME/a.png)", "nowhere"), "~": ("[x](~/a.png)", "nowhere"), "two slashes": ("[x](/{W}/secret.pdf)", "nowhere"), "one slash": ("[x](https:{W}/secret.pdf)", "folder"),
}


def _written(text, desk):
    from urllib.parse import quote

    home = os.path.expanduser("~")
    return text.format(W=desk, V=str(desk)[1:], Q=quote(str(desk) + "/", safe=""), H=home, HU=home.upper(), M=f"{home[:-2]}**{home[-2:]}**", B=home.replace("/", "\\/")) if "{" in text else text


@pytest.mark.parametrize("name", GOES)
def test_a_file_of_the_mail_is_called_by_its_name(desk, name):
    said, kept = (_written(text, desk) for text in GOES[name])
    settled = _settle(said, desk / "a.pdf", desk / "docs/report.pdf", desk / "my files/my plan.pdf", desk / "p.png", folder=desk)
    assert settled.text == kept
    assert bool(settled.code) == (str(desk) in kept)  # Only in code can a path have stayed, and the partner is told of it.
    assert set(mail_html.reads(settled.text)[0]) <= {"a.pdf", "report.pdf", "my plan.pdf", "p.png", "https://a.example/", "https://a.example/b", "mailto:li@acme.example", "HTTPS://a.example"}


@pytest.mark.parametrize("name", REFUSED)
def test_whatever_else_leads_to_this_computer_is_refused(desk, name):
    said, why = REFUSED[name]
    with pytest.raises(MailError) as refused:
        _settle(_written(said, desk), desk / "a.pdf", folder=desk)
    assert refused.value.code == "mentions" and why in {place["why"] for place in refused.value.details["places"]}, refused.value.details


def test_nothing_of_this_computer_is_touched_that_no_file_names(desk, monkeypatch):
    """A Mac can ask its user before a folder of his is looked into. And a folder that hangs is waited for once, not once for each place in the text."""
    asked, same = [], os.path.samefile
    monkeypatch.setattr(mail_paths.os.path, "samefile", lambda one, other: asked.append(one) or same(one, other))
    with pytest.raises(MailError):
        _settle("[a](/Volumes/away/secret.pdf) [b](~/Documents/b.pdf) [c](ln.pdf)", desk / "a.pdf", folder=desk)
    assert asked == [f"{desk}/ln.pdf"]
    reads = []
    monkeypatch.setattr(mail_paths, "read_folder_sync", lambda folder, look: reads.append(str(folder)) or (_ for _ in ()).throw(TimeoutError()))
    assert _settle(f"[r]({desk}/a.pdf) and [r]({desk}/docs/report.pdf)", desk / "a.pdf", desk / "docs/report.pdf", folder=desk).text == "[r](a.pdf) and [r](report.pdf)"
    assert reads == [str(desk)]


def test_on_windows_a_file_url_leads_to_its_drive(monkeypatch):
    monkeypatch.setattr(mail_paths.sys, "platform", "win32")
    assert [mail_paths._path(said) for said in ("file:///C:/Users/me/a.pdf", "file://localhost/C:/a.pdf", "C:/a.pdf", "a/b.pdf")] == ["C:/Users/me/a.pdf", "C:/a.pdf", "C:/a.pdf", "a/b.pdf"]
    monkeypatch.setattr(mail_paths.sys, "platform", "darwin")
    assert mail_paths._path("file:///C:/a.pdf") == "/C:/a.pdf"


def test_a_name_that_is_no_text_stops_nothing(desk):
    name = os.fsdecode(b"caf\xe9.pdf")
    assert mail_paths.settle("Hello.", "", [mail_paths.Enclosed("caf_.pdf", "caf_.pdf", str(desk / name))], str(desk)).text == "Hello."


def test_the_same_file_whichever_way_it_was_given(desk):
    home = Path(os.path.expanduser("~"))
    (home / "x.pdf").write_bytes(b"x")
    for given in (home / "x.pdf", Path(os.path.realpath(home / "x.pdf"))):
        for said in ("~/x.pdf", str(home / "x.pdf"), f"file://{home}/x.pdf"):
            assert _settle(f"[r]({said}) or {said}", given, folder=desk).text == "[r](x.pdf) or x.pdf"
    import unicodedata

    for form in ("NFC", "NFD"):  # A Mac hands out names with their accents apart.
        name, there = unicodedata.normalize("NFC", "Café 1.pdf"), unicodedata.normalize("NFD", "Café 1.pdf")
        said = unicodedata.normalize(form, f"{desk}/Café 1.pdf")
        assert mail_paths.settle(f"[r](<{said}>) or {said}", "", [mail_paths.Enclosed(name, name, str(desk / there))], str(desk)).text == f"[r](<{name}>) or {name}"


def test_the_longest_path_is_the_one_that_is_meant(desk):
    (desk / "my").write_bytes(b"x")
    assert _settle(f"{desk}/my files/my plan.pdf and {desk}/my.", desk / "my", desk / "my files/my plan.pdf", folder=desk).text == "my plan.pdf and my."


@pytest.mark.parametrize("text", ['![x]({W}/a.png "Our plan")', "[x]({W}/a.png 'Our plan')", "![x](<{W}/a.png>  (Our plan) )"])
def test_a_title_is_named_together_with_what_else_is_wrong(desk, text):
    """Three tries were needed when the first refusal named the missing file alone."""
    with pytest.raises(MailError) as refused:
        _settle(text.format(W=desk), folder=desk)
    assert [place["why"] for place in refused.value.details["places"]][:2] == ["title", "nowhere"]
    for fine in ('[x](https://a.example/b) "Our plan"', "[x](https://a.example/b) (Our plan)"):
        assert _settle(fine, folder=desk).text == fine


def test_a_file_is_meant_by_its_name_with_the_emoji_joined_or_not(desk):
    """What its user has put into the chat lies here under another name, and the mail calls it without the joiner."""
    files = [mail_paths.Enclosed("👩💻.png", "👩💻.png", str(desk / "7f3a.png"))]
    for said in ("👩\u200d💻.png", "👩💻.png"):
        assert mail_paths.settle(f"![x]({said})", "", files, str(desk)).text == "![x](👩💻.png)"


def test_of_two_files_that_differ_by_a_joiner_the_very_name_is_meant(desk):
    files = [mail_paths.Enclosed("👩💻.png", "👩💻.png", str(desk / name)) for name in ("👩💻.png", "👩\u200d💻.png")]
    assert mail_paths._leads("👩\u200d💻.png", files, str(desk)) == 1


def test_the_very_path_comes_before_a_name_that_only_looks_like_it(desk):
    (desk / "👩\u200d💻.png").write_bytes(PNG)
    (desk / "link.png").symlink_to(desk / "👩\u200d💻.png")
    upload = mail_paths.Enclosed("👩💻.png", "👩💻.png", str(desk / "7f3a.png"))
    link = mail_paths.Enclosed("link.png", "link.png", str(desk / "link.png"), os.path.realpath(desk / "link.png"))
    assert mail_paths._leads("👩\u200d💻.png", [upload, link], str(desk)) == 1
    assert mail_paths._leads("👩\u200d💻.png", [upload], str(desk / "elsewhere")) == 0


@pytest.mark.parametrize("text", ["[plan](my plan.pdf)", "[plan](/w/my plan.pdf)", "![[x](/w/s.pdf)](https://a.example/i.png)"])
def test_nobody_is_sent_past_its_user_with_a_file_that_was_not_given(out, desk, text):
    code, said = out.send(text)
    assert code == 1 and said.startswith("Not sent") and "need not be asked" not in said and not out.relay.amazon


def test_a_title_and_a_missing_file_stand_in_one_refusal(out, desk):
    code, said = out.send('![x](p.png "Our plan")')
    assert code == 1 and '"Our plan": a title of a link or a picture is not shown.' in said and "p.png: no file of this mail. Add --file" in said and not out.relay.amazon
    assert "need not be asked" not in said  # What goes along is its user's to say.
    code, said = out.send('![x](p.png "Our plan")', "--file", "p.png")
    assert code == 1 and said.rstrip().endswith("Mend the mail, not your user's file, and send it again with every --file; your user need not be asked.") and not out.relay.amazon


def test_a_name_that_two_files_have_is_not_chosen_between(desk):
    both = [mail_paths.Enclosed(name, "p.png", str(desk / path)) for name, path in (("p.png", "p.png"), ("p (2).png", "other/p.png"))]
    settle = lambda text: mail_paths.settle(text, "", both, str(desk))  # noqa: E731
    with pytest.raises(MailError) as refused:
        settle("![x](p.png)")
    assert [place["why"] for place in refused.value.details["places"]] == ["two"]
    assert settle(f"![x]({desk}/p.png) ![y]({desk}/other/p.png)").text == "![x](p.png) ![y](<p (2).png>)"
    alike = [mail_paths.Enclosed(name, "p.png", str(desk / path)) for name, path in (("p.png", "p.png"), ("p (2).png", "p\u200b.png"))]
    with pytest.raises(MailError) as refused:
        mail_paths.settle(f"![x]({desk}/p.png)", "", alike, str(desk))
    assert refused.value.details["places"][0]["why"] == "two"
    twice = [mail_paths.Enclosed(name, "p.png", str(desk / "p.png")) for name in ("p.png", "p (2).png")]
    assert mail_paths.settle(f"![x]({desk}/p.png)", "", twice, str(desk)).text == "![x](p.png)"


@pytest.mark.parametrize("folder, home, says, stays", [("/", "/root", "https://gitlab.example/root/x", True), ("/", "/root", "see /root/x", False), ("/", "/root", "file:///root/x", False), ("/", "/home/al", "see /home/alex/x", True), ("/", "/home/al", "see /home/al/x", False), ("/tmp", "/home/al", "https://a.example/tmp/x", True), ("/tmp", "/home/al", "in /tmp/x", False)])
def test_a_folder_of_one_level_is_no_word_of_an_address(tmp_path, monkeypatch, folder, home, says, stays):
    """On a server the home can be /root, and a command can be given in /."""
    monkeypatch.setenv("HOME", home)
    monkeypatch.setattr(mail_paths.paths, "get_state_dir", lambda: tmp_path)
    if stays:
        assert _settle(says, folder=folder).text == says
    else:
        with pytest.raises(MailError):
            _settle(says, folder=folder)


def test_every_place_is_named_at_once_and_the_subject_too(desk):
    with pytest.raises(MailError) as refused:
        _settle(f"[a](x.pdf) ![b](y.png) [c]({desk}/my files/z.pdf) and {desk}/w", folder=desk, subject=f"About {desk}/w")
    assert [(place["why"], place["what"]) for place in refused.value.details["places"]] == [
        ("nowhere", "x.pdf"), ("nowhere", "y.png"), ("no_link", f"[c]({desk}/my files/z.pdf)"), ("folder", f"{desk}/w"), ("subject", f"{desk}/w")]


@pytest.mark.parametrize("text", ["[a](" * 8000, "![a](x" * 5000, "[a](b) " * 4600, "[" * 8000 + "]" * 8000, "<file:///" * 3600, "](" * 16000, "/a/b " * 6500, "`" * 32000, "[x]: /a\n" * 4000], ids=range(9))
def test_no_text_holds_up_the_computer(desk, text):
    began = time.perf_counter()
    try:
        _settle(text, desk / "a.pdf", folder=desk)
    except MailError:
        pass
    assert time.perf_counter() - began < 8


# ---- from the command to avibe.bot

def _said(shell):
    return shell[1]


def test_it_is_written_with_paths_and_goes_out_with_names(out, desk):
    code, said = out.send(f"The plan:\n\n![Sunset]({desk}/p.png)\n\nand [the rest](docs/report.pdf).", "--file", "p.png", "--file", f"{desk}/docs/report.pdf")
    assert code == 0, said
    call, = out.relay.amazon
    assert call["text"] == "The plan:\n\n![Sunset](p.png)\n\nand [the rest](report.pdf)."
    assert call["html"] == '<p>The plan:</p><p>Sunset <img src="cid:1" alt="p.png"></p><p>and the rest (report.pdf).</p>'
    assert [(file["name"], file["type"]) for file in call["files"]] == [("p.png", "image/png"), ("report.pdf", "application/pdf")] and base64.b64decode(call["files"][0]["data"]) == PNG
    assert str(desk) not in json.dumps(call)


def test_a_refusal_keeps_nothing_and_says_how(out, desk):
    code, said = out.send(f"![Sunset]({desk}/p.png) and [plan]({desk}/my files/my plan.pdf)")
    assert code == 1 and "Not sent, and nothing is kept." in said and "p.png: no file of this mail. Add --file with its path" in said and "a path with spaces in < >" in said
    with out.homes.use("Two").engine.connect() as conn:
        assert not conn.execute(models.mail_sending.select()).all()
    from core import mail_files

    assert not mail_files.root().exists() or not list(mail_files.root().iterdir())
    code, said = out.send(f"![Sunset]({desk}/p.png) and [plan](<{desk}/my files/my plan.pdf>)", "--file", "p.png", "--file", "my files/my plan.pdf")
    assert code == 0 and out.relay.amazon[0]["text"] == "![Sunset](p.png) and [plan](<my plan.pdf>)"


def test_two_files_of_one_name_and_a_kind_that_the_bytes_tell(out, desk):
    (desk / "photo.jpg").write_bytes(GIF)
    out.send(f"![a]({desk}/p.png) ![b]({desk}/other/p.png)", "--file", "p.png", "--file", "other/p.png", "--file", "photo.jpg")
    call, = out.relay.amazon
    assert [(file["name"], file["type"]) for file in call["files"]] == [("p.png", "image/png"), ("p (2).png", "image/gif"), ("photo.jpg", "image/gif")]
    assert 'cid:1" alt="p.png"' in call["html"] and 'cid:2" alt="p (2).png"' in call["html"]


def test_what_goes_as_it_is_the_partner_is_told(out, desk):
    (desk / "photo.heic").write_bytes(b"\0\0\0\x18ftypheic" + b"\0" * 20)
    code, said = out.send(f"![Me]({desk}/photo.heic)\n\n```\ncat {desk}/secret.pdf\n```", "--file", "photo.heic")
    assert code == 0 and "photo.heic goes along as a file and is not shown in the text: only a readable PNG" in said and f"These lines go as they stand, with a path of this computer: cat {desk}/secret.pdf" in said
    assert "<img" not in out.relay.amazon[0]["html"]
    assert "These lines go as they stand" in out.send(f"`{desk}/secret.pdf`", to=WU)[1]  # On a card too: the partner reads it now, and can write it anew.


def test_a_picture_too_large_for_a_phone_is_a_file_for_both(out, cards, desk):
    """Else he would have to say yes to raw HTML: his card and the mail ask the very same of a picture."""
    (desk / "huge.png").write_bytes(HUGE)
    code, said = out.send("![Me](huge.png) and ![b](p.png)", "--file", "huge.png", "--file", "p.png", to=WU)
    letter, = _open(out.homes, cards[0][1])["letters"]
    assert code == 0 and "huge.png goes along as a file" in said and "p.png goes" not in said
    assert "cid:1" not in letter["html"] and 'cid:2" alt="p.png"' in letter["html"] and ["width" in file for file in letter["files"]] == [False, True]


@pytest.mark.parametrize("text, line", [("![a *b* c](p.png)", 1), ("Dear Li,\n\n01. one\n\n![a](p.png)", 3), ("| a |\n|---|\n| ![a](p.png) | 2 |", 3), ("| a |\n|---|\n| 1 | and I cancel |", 3)], ids=range(4))
def test_what_cannot_be_shown_does_not_go(out, desk, text, line):
    """To somebody in Contacts it would be out, with all its marks, before the partner hears of it."""
    code, said = out.send(text, "--file", "p.png")
    assert code == 1 and f"Not sent, and nothing is kept: this text cannot be shown formatted, from line {line} on. The usual causes:" in said and said.rstrip().endswith("Mend the mail, not your user's file, and send it again with every --file; your user need not be asked.") and not out.relay.amazon
    with out.homes.use("Two").engine.connect() as conn:
        assert not conn.execute(models.mail_sending.select()).all()
    from core import mail_files

    assert not mail_files.root().exists() or not list(mail_files.root().iterdir())


def test_too_much_for_one_mail_says_that_and_no_other_cause(out):
    code, said = out.send("```\n" + "[12:00] [INFO] x\n" * 600 + "```")
    assert code == 1 and "this is too much for the text of one mail" in said and "usual causes" not in said and not out.relay.amazon


def test_a_script_hears_what_goes_otherwise_than_written(out, desk):
    (desk / "photo.heic").write_bytes(b"\0\0\0\x18ftypheic" + b"\0" * 20)
    assert json.loads(out.send("![Me](photo.heic)", "--file", "photo.heic", "--json")[1])["note"].startswith("photo.heic goes along as a file")
    assert "note" not in json.loads(out.send("Hello.", "--json")[1])


def test_his_yes_is_for_which_picture_stands_where(out, cards, desk):
    out.send(f"![a]({desk}/p.png) ![b]({desk}/q.png)", "--file", "p.png", "--file", "q.png", to=WU)
    out.send(f"![a]({desk}/q.png) ![b]({desk}/p.png)", "--file", "p.png", "--file", "q.png", to=WU)
    one, two = (_open(out.homes, card[1])["letters"][0] for card in cards[:2])
    assert one["html"] != two["html"] and one["digest"].partition(":")[2] != two["digest"].partition(":")[2]
    assert [file["name"] for file in one["files"]] == ["p.png", "q.png"]  # Each is listed, also where it stands in the text.
    assert _ask(out, one["id"], status=409, digest=one["digest"].partition(":")[0] + ":" + two["digest"].partition(":")[2])["error"] == "changed"
    assert _ask(out, one["id"]) == dict(state="sending") and out.relay.amazon[0]["html"] == one["html"]
