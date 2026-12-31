"""Files of a letter on his pages: a picture is drawn, everything else is saved, and only by whoever may open the letter."""
import io
import json
import random
import struct
from pathlib import Path

import pytest
from PIL import Image, ImageOps
from sqlalchemy import select

from core import mail_files, mail_outside
from storage import models
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_list import _all, _mixed, _opened
from tests.test_mail_outside import _change, _last, LETTERS, post as post
from tests.test_mail_quiet import _start
from tests.test_member_management_parity import management_http  # noqa: F401
from vibe import mail_friends
from vibe.authorization import instance_owner_context

c = models.mail_letters.c


def _image(kind, size=(320, 200), **options) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, "teal").save(out, kind, **options)
    return out.getvalue()


def _with(*files, **head) -> bytes:
    """A letter from the gateway with these files behind its text."""
    plain = _change(LETTERS["plain"], files=[dict(name=name, type=kind, size=len(data)) for name, kind, data in files], **head)
    return plain + b"".join(data for *_, data in files)


def _file(homes, token):
    engine = homes.use("Two").engine
    return mail_friends.request_friends(lambda: engine, instance_owner_context(), "file", dict(id=token))[0]


@pytest.mark.parametrize("data,seen", [
    (_image("PNG"), ("image/png", 320, 200)),
    (_image("GIF"), ("image/gif", 320, 200)),
    (_image("JPEG"), ("image/jpeg", 320, 200)),
    (_image("JPEG", progressive=True, exif=b"Exif\x00\x00" + b"x" * 60_000), ("image/jpeg", 320, 200)),
    (_image("WEBP"), ("image/webp", 320, 200)),
    (_image("WEBP", lossless=True), ("image/webp", 320, 200)),
    (_image("WEBP", exif=b"Exif\x00\x00"), ("image/webp", 320, 200)),
    (_image("BMP"), None), (_image("TIFF"), None),
    (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", None),
    (b"<html><script>alert(1)</script>", None), (b"%PDF-1.7", None), (b"", None),
    (b"\x89PNG\r\n\x1a\n" + b"\0" * 4 + b"IHDR" + b"\0\0\xff\xff" * 2 + b"\0" * 9, None),  # 4 billion points
    (b"\x89PNG\r\n\x1a\n" + b"\0" * 4 + b"IHDR" + b"\0" * 20, None),
])
def test_a_picture_is_one_by_its_own_bytes(data, seen):
    assert mail_files.picture(io.BytesIO(data)) == seen


@pytest.mark.parametrize("order", ["II", "MM"])
@pytest.mark.parametrize("turn", range(10))
def test_a_phones_upright_photo_is_upright_here_too(turn, order):
    """The frame on the page is drawn from this, and the browser turns the photo by itself."""
    small, notes = ("<", b"II*\0") if order == "II" else (">", b"MM\0*")
    entries = [(0x010F, 2, 4, b"Us\0\0"), (0x0112, 3, 1, struct.pack(small + "HH", turn, 0))]
    exif = b"Exif\0\0" + notes + struct.pack(small + "IH", 8, 2) + b"".join(struct.pack(small + "HHI", *entry[:3]) + entry[3] for entry in entries) + b"\0" * 4
    photo = _image("JPEG", (320, 200), exif=exif)
    with Image.open(io.BytesIO(photo)) as whole:
        assert mail_files.picture(io.BytesIO(photo)) == ("image/jpeg", *ImageOps.exif_transpose(whole).size)
    assert mail_files.picture(io.BytesIO(photo))[1:] == ((200, 320) if 5 <= turn <= 8 else (320, 200))
    for cut in range(6, len(exif), 3):  # Broken notes turn nothing, and cost the picture nothing.
        assert mail_files.picture(io.BytesIO(_image("JPEG", (320, 200), exif=exif[:cut])))[1:] in ((320, 200), (200, 320))


def _hidden(lead: bytes) -> bytes:
    """A JPEG whose large frame a decoder finds, and which a reader that takes `lead` for a segment jumps over to a small one."""
    def frame(width, height):
        return b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    data = b"\xff\xd8" + lead + frame(23_000, 23_000) + b"\xff\xdb" + struct.pack(">H", 67) + b"\0" + b"\x01" * 64 + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00" + b"\0" * 64
    land = 4 + int.from_bytes(data[4:6], "big")
    return data[:land].ljust(land, b"\0") + frame(40, 30) + b"\0" * 30


@pytest.mark.parametrize("data", [
    *(_hidden(lead) for lead in (b"\xff\xd0", b"\xff\x01", b"\xff\x00", b"\xff")),
    b"GIF89a" + struct.pack("<HHBBB", 1, 1, 0x80, 0, 0) + b"\0\0\0\xff\xff\xff\x2c" + struct.pack("<HHHHB", 0, 0, 23_000, 23_000, 0) + b"\x02\x02\x44\x01\0\x3b" + b"\0" * 20,
], ids=["jpeg-d0", "jpeg-01", "jpeg-00", "jpeg-fill", "gif-frame"])
def test_a_picture_that_is_small_for_us_and_huge_for_a_browser_is_no_picture(data):
    """Drawn, it would take the page down each time he opens the letter."""
    assert mail_files.picture(io.BytesIO(data)) is None


def _animated() -> bytes:
    out, frames = io.BytesIO(), [Image.new("P", (64, 48), n) for n in range(3)]
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], loop=0, comment=b"c" * 700)
    return out.getvalue()


@pytest.mark.filterwarnings("ignore")
def test_whatever_a_stranger_breaks_no_decoder_finds_more_than_we_said(monkeypatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", None)
    small = (64, 48)
    whole = [_image("PNG", small), _image("GIF", small), _animated(), _image("JPEG", small), _image("JPEG", small, progressive=True, exif=b"Exif\0\0" + b"x" * 3000),
             _image("WEBP", small), _image("WEBP", small, lossless=True), _image("WEBP", small, exif=b"Exif\0\0")]
    assert all(mail_files.picture(io.BytesIO(data))[1:] == small for data in whole)
    dice, seen = random.Random(6694), 0
    for _ in range(6000):
        broken, reach = bytearray(dice.choice(whole)), dice.choice([40, 80, 800])
        for _ in range(dice.randint(1, 5)):
            at, act = dice.randrange(min(len(broken), reach)), dice.random()
            if act < .5:
                broken[at] = dice.choice([0, 0xFF, 0xD0, 0xC0, 0xC2, 1, 0x2C, 0x21, dice.randrange(256)])
            elif act < .75:
                broken[at:at] = bytes([dice.choice([0xFF, 0, 0xD0, 1, dice.randrange(256)])]) * dice.randint(1, 2)
            else:
                del broken[at]
        if dice.random() < .2:
            del broken[dice.randrange(len(broken) + 1):]
        ours = mail_files.picture(io.BytesIO(bytes(broken)))
        if not ours:
            continue
        seen += 1
        try:
            theirs = Image.open(io.BytesIO(bytes(broken))).size
        except Exception:
            continue
        assert theirs[0] * theirs[1] <= ours[1] * ours[2] <= mail_files.PIXELS, bytes(broken[:80])
    assert seen > 1000


def test_a_page_learns_which_files_are_pictures_and_never_where_they_lie(homes, post):  # noqa: F811
    post(_with(("a.png", "image/png", _image("PNG")), ("b.png", "image/png", b"<html>"), ("c.bin", "application/x", _image("JPEG", (40, 30)))))
    uid = _last(homes).id
    letter = _opened(homes, uid, "strangers", None, "bob")
    assert letter["files"] == [
        dict(name="a.png", size=letter["files"][0]["size"], id=f"letter_{uid}_0", width=320, height=200),
        dict(name="b.png", size=6, id=f"letter_{uid}_1"),
        dict(name="c.bin", size=letter["files"][2]["size"], id=f"letter_{uid}_2", width=40, height=30)]
    assert str(mail_files.root()) not in json.dumps(letter)
    mail_files.place(uid, dict(path="b.png")).unlink()
    assert _opened(homes, uid, "strangers", None, "bob")["files"][1] == dict(name="b.png", size=6)


def test_whoever_is_shown_the_letter_gets_its_files_and_nobody_else(homes, post):  # noqa: F811
    """The list's own rule: one mail of each kind goes out of his sight in each way there is, and its file with it."""
    _mixed(homes, post)
    for n in range(4):
        homes.relay.advance(1)
        post(**{"from": f"other{n}@else.example"})
    engine = homes.use("Two").engine
    with engine.begin() as conn:
        everything = list(conn.scalars(select(c.id).order_by(c.date)))
        mails = dict(conn.execute(select(c.id, c.outside).where(c.outside.is_not(None))).all())
        for uid, old in mails.items():
            files, _ = mail_files.save(uid, [mail_outside.File("a.txt", "text/plain", uid.encode())], "")
            conn.execute(models.mail_letters.update().where(c.id == uid).values(outside=json.dumps(json.loads(old) | dict(files=files))))

    def check():
        shown = {row["id"] for box in ("all", "junk") for row in _all(homes, box=box)}
        found = {uid: _file(homes, f"letter_{uid}_0").get("path") for uid in everything}
        assert {uid for uid, path in found.items() if path} == shown & mails.keys()
        assert all(Path(path).read_text() == uid for uid, path in found.items() if path)
        return shown & mails.keys()

    assert check() == mails.keys() and len(mails) == 7 < len(everything)
    refs, work = models.mail_peer_refs, models.mail_friend_work
    person, *_, unpaired, late, gone = sorted(mails)
    for statement in (refs.delete().where(refs.c.row_id == unpaired), work.update().where(work.c.slot == late).values(due_at="2020-01-01T00:00:00+00:00"),
                      models.mail_letters.delete().where(c.id == gone), work.update().where(work.c.kind == "outside").values(kind="blocked")):
        before = check()
        with engine.begin() as conn:
            conn.execute(statement)
        assert len(check()) == len(before) - 1, statement
    assert person not in check()


@pytest.mark.parametrize("token", ["letter_{}_3", "letter_{}_03", "letter_{}_-1", "letter_{}_", "letter_{}", "{}", "letter_{}_0/..", "letter_" + "0" * 26 + "_0"])
def test_a_name_that_names_no_file_opens_none(homes, post, token):  # noqa: F811
    post("files")
    assert "path" not in _file(homes, token.format(_last(homes).id))


def test_a_row_that_names_another_place_leads_nowhere(homes, post, tmp_path):  # noqa: F811
    post("files")
    row = _last(homes)
    (tmp_path / "secret.txt").write_text("secret")
    facts = json.loads(row.outside)
    facts["files"][0]["path"] = str(tmp_path / "secret.txt")
    with homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_letters.update().where(c.id == row.id).values(outside=json.dumps(facts)))
    assert _file(homes, f"letter_{row.id}_0")["path"] == str(mail_files.root().resolve() / row.id / "secret.txt")
    assert "id" not in _opened(homes, row.id, "strangers", None, "bob")["files"][0]


@pytest.fixture
def folder(tmp_path):
    here = tmp_path / "L"
    here.mkdir()
    for name, data in {"a.png": _image("PNG"), "page.png": b"<html><script>alert(1)</script>", "x.svg": b"<svg/>", "song.mp3": b"ID3", "r\u00e9.pdf": b"%PDF"}.items():
        (here / name).write_bytes(data)
    return here.resolve()


@pytest.mark.parametrize("name,kind,inline", [
    ("a.png", "image/png", True), ("page.png", "application/octet-stream", False), ("x.svg", "application/octet-stream", False),
    ("song.mp3", "application/octet-stream", False), ("r\u00e9.pdf", "application/octet-stream", False)])
def test_only_a_picture_opens_everything_else_is_saved(management_http, monkeypatch, folder, name, kind, inline):  # noqa: F811
    asked = []
    monkeypatch.setattr(mail_friends, "request_friends", lambda engine, context, action, data: (asked.append((action, data)), ({"path": str(folder / name)}, 200))[1])
    url = "/api/media/letter_" + "0" * 26 + "_0"
    for query in ("", "?download=1"):
        answer = management_http("owner")("GET", url + query)
        head = answer.headers
        assert answer.status_code == 200 and answer.content == (folder / name).read_bytes()
        assert head["content-type"].split(";")[0] == kind and head["x-content-type-options"] == "nosniff"
        assert head["cache-control"] == "private, no-store"
        assert head["content-disposition"].startswith("inline" if inline and not query else "attachment")
    assert asked == [("file", {"id": url.rsplit("/", 1)[1]})] * 2


@pytest.mark.parametrize("role,source", [("viewer", None), ("owner", "organization_group")])
def test_nobody_but_who_manages_the_instance(management_http, monkeypatch, folder, role, source):  # noqa: F811
    monkeypatch.setattr(mail_friends, "request_friends", lambda *a: ({"path": str(folder / "a.png")}, 200))
    url = "/api/media/letter_" + "0" * 26 + "_0"
    assert management_http("owner")("GET", url).status_code == 200
    assert management_http("member")("GET", url).status_code == 200
    answer = management_http(role, access_source=source)("GET", url)
    assert answer.status_code in (403, 404) and b"PNG" not in answer.content
