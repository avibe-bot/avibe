"""The faces of partners on other Avibes (contract, Part G). Both machines run here, against the double of avibe.bot."""
import base64
from datetime import timedelta
import io
import json
import struct
from uuid import uuid4
import zlib

from PIL import Image, PngImagePlugin
import pytest
from sqlalchemy import event, select

from core import mail, mail_faces, mail_friends as grants, mail_list, mail_own_exchange
from core.bots import AVATAR_FILENAME, list_bots_in
from core.mail import Address
from core.mail_content import Content
from core.mail_exchange import Outcome, State
from storage import models
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_member_management_parity import management_http as management_http
from vibe.authorization import AuthorizationContext, InstanceAuthorizationError
from vibe.mail_friends import request_friends

W = models.mail_friend_work
FOX, OWL = dict(kind="emoji", emoji="🦊", hue=30), dict(kind="emoji", emoji="🦉", hue=200)


def _set(homes, name, bot, avatar):  # noqa: F811
    a = models.agents.c
    with homes.services[name].engine.begin() as conn:
        record = json.loads(conn.scalar(select(a.metadata_json).where(a.name == bot)))
        record["bot"]["avatar"] = avatar
        conn.execute(models.agents.update().where(a.name == bot).values(metadata_json=json.dumps(record)))


def _rounds(homes, count=3, seconds=70, names=("One", "Two")):  # noqa: F811
    for _ in range(count):
        homes.relay.advance(seconds)
        for name in names:
            assert homes.tick(name) == State.READY


def _work(homes, name, *kinds):  # noqa: F811
    with homes.services[name].engine.connect() as conn:
        return {(row.kind, row.slot) for row in conn.execute(select(W).where(W.c.kind.in_(kinds or mail_faces._KINDS)))}


def _rows(homes, name, kind):  # noqa: F811
    with homes.services[name].engine.connect() as conn:
        return conn.execute(select(W).filter_by(kind=kind)).all()


def _seen(homes, name="Two"):  # noqa: F811
    """What the page of Contacts has, by the address."""
    return {entry["address"]: entry["avatar"] for entry in _api(homes, name)["friends"] if "avatar" in entry}


@pytest.fixture
def met(homes):  # noqa: F811
    """Alice of One has written to Bob of Two, who has her in Contacts."""
    homes.start()
    homes.tick("Two")
    _set(homes, "One", "alice", FOX)
    _set(homes, "One", "carol", OWL)
    with homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_friends.update().values(name="alice", entry_id="an-entry", since="2026-01-01T00:00:00+00:00"))
    assert homes.send().outcome == Outcome.ACCEPTED
    _rounds(homes)
    return homes


def _png(size=(96, 96), colour=(200, 30, 30, 255), **save):
    out = io.BytesIO()
    Image.new("RGBA", size, colour).save(out, format="PNG", **save)
    return out.getvalue()


def _image(data):
    return dict(kind="image", png=base64.b64encode(data).decode())


def _value(body, name="alice"):
    return Content(name, name, "", "2026-01-01T00:00:00Z", 0, str(uuid4()), None, None, body, "one", str(uuid4()), None, type="roster")


def _say(homes, face, name="alice"):  # noqa: F811
    """As if One had sent it, right or wrong."""
    store = homes.store("Two")
    with store.store._connection(write=True) as conn:
        friend = conn.execute(select(models.mail_friends)).first()
        return mail_faces.heard(conn, dict(backend_origin="https://backend.test", local_instance_id="Two"), friend, _value(json.dumps(dict(name=name, face=face)), name), mail._now())


def test_a_contact_has_the_face_of_its_partner_in_the_list_and_in_the_thread(met):
    assert _seen(met) == {"alice@one": FOX}
    row, = _api(met, "Two", "threads")["threads"]
    assert row["people"][0]["avatar"] == FOX
    letter, = _api(met, "Two", "thread", id=row["id"])["letters"]
    assert letter["who"]["avatar"] == FOX
    # Neither a letter, nor a number, nor a notice came of it on either side.
    with met.services["Two"].engine.connect() as conn:
        assert len(conn.execute(select(models.mail_letters)).all()) == 1
    with met.services["One"].engine.connect() as conn:
        assert len(conn.execute(select(models.mail_outbox)).all()) == 1


def test_it_learns_of_no_partner_that_it_has_not_met(met):
    """Carol has a face and a mailbox, and has never written there."""
    _rounds(met, 5, 700)
    assert _work(met, "One", "face_told") == {("face_told", "alice@Two")}
    assert {slot for kind, slot in _work(met, "Two")} == {"alice@One", "@One"}


@pytest.mark.parametrize("lies, told", [(dict(), True), (dict(quiet="blocked"), False), (dict(stranger="avibe"), False)], ids=["came through", "in Junk", "with the strangers"])
def test_only_a_letter_that_came_through_counts_as_having_met(met, lies, told):
    """A letter of Two to Carol of One, who has never written there. In Contacts stands Alice alone, so it was written to her and is given to Carol here."""
    assert met.use("Two").send("ses_bob", Address("alice", "one"), "subject", "hello").outcome == Outcome.ACCEPTED
    met.relay.advance(5)
    assert met.tick("One") == State.READY
    c = models.mail_letters.c
    with met.services["One"].engine.begin() as conn:
        assert conn.execute(models.mail_letters.update().where(c.route == "incoming").values(to_bot="carol", to_addr="carol@one.avibe.email", **lies)).rowcount == 1
    _rounds(met, 2)
    assert (("face_told", "carol@Two") in _work(met, "One")) is told


def test_it_goes_once_and_again_when_it_changes_and_after_a_week(met, monkeypatch):
    said, build = [], mail_faces.Faces.content
    monkeypatch.setattr(mail_faces.Faces, "content", lambda self, conn, kind, body, uid: said.append(json.loads(body)) or build(self, conn, kind, body, uid))
    _rounds(met, 6, 700)
    assert not said
    _set(met, "One", "alice", OWL)
    _rounds(met, 3)
    assert said == [dict(name="alice", face=OWL)] and _seen(met) == {"alice@one": OWL}
    _set(met, "One", "alice", FOX)
    _rounds(met, 3)
    assert len(said) == 1  # Not twice within ten minutes.
    _rounds(met, 3, 400)
    assert said[1:] == [dict(name="alice", face=FOX)] and _seen(met) == {"alice@one": FOX}
    _set(met, "One", "alice", None)
    _rounds(met, 3, 700)
    assert said[2:] == [dict(name="alice", face=None)] and not _seen(met)
    met.relay.advance(31 * 86400)
    _rounds(met, 2)
    assert len(said) == 3  # Nothing over there any more, and nothing to tell.
    _set(met, "One", "alice", FOX)
    _rounds(met, 2)
    met.relay.advance(6 * 86400)
    _rounds(met, 1)
    assert len(said) == 4
    met.relay.advance(86400)
    _rounds(met, 2)
    assert said[3:] == [dict(name="alice", face=FOX)] * 2


def test_a_picture_is_drawn_anew_on_both_sides_and_nothing_else_of_it_comes_along(met):
    engine = met.use("One").engine
    with engine.connect() as conn:
        alice = next(bot for bot in list_bots_in(conn) if bot.handle == "alice")
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "PRIVATE-TEXT", zip=True)
    exif = Image.Exif()
    exif[0x010E] = "PRIVATE-EXIF"
    alice.directory.mkdir(parents=True, exist_ok=True)
    source = _png((256, 256), pnginfo=info, exif=exif, icc_profile=b"PRIVATE-PROFILE")
    assert {b"zTXt", b"eXIf", b"iCCP"} <= {source[at:at + 4] for at in range(len(source))}
    (alice.directory / AVATAR_FILENAME).write_bytes(source)
    _set(met, "One", "alice", dict(kind="image"))
    _rounds(met, 4, 300)
    url = _seen(met)["alice@one"]["url"]
    uid = url.removeprefix("/api/mail/face?id=")
    data = base64.b64decode(_api(met, "Two", "face", id=uid)["png"])
    chunks, at = [], 8
    while at < len(data):
        size, kind = struct.unpack(">I4s", data[at:at + 8])
        chunks.append(kind)
        at += size + 12
    assert set(chunks) <= {b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"}
    with Image.open(io.BytesIO(data)) as image:
        assert image.size == (168, 168) and image.convert("RGBA").getpixel((40, 40))[0] > 190
    # A new picture has an address of its own, and the one before is nobody's any more.
    met.use("One")
    (alice.directory / AVATAR_FILENAME).write_bytes(_png((256, 256), (0, 0, 250, 255)))
    _rounds(met, 4, 300)
    assert _seen(met)["alice@one"]["url"] != url
    _api(met, "Two", "face", 409, id=uid)


def _noise():
    import random

    return Image.frombytes("RGBA", (256, 256), random.Random(1).randbytes(256 * 256 * 4))


def test_every_picture_of_ours_fits_into_one_letter_as_sharp_as_it_can(tmp_path):
    """Noise is the worst there is, and goes smaller. One plain colour goes at the size that a phone draws."""
    for picture, side in ((_noise(), 128), (Image.new("RGBA", (256, 256), (9, 9, 90, 255)), 168)):
        path = tmp_path / f"{side}.png"
        picture.save(path)
        png = mail_faces._small(str(path), 1, 1)
        with Image.open(io.BytesIO(base64.b64decode(png))) as drawn:
            assert drawn.size == (side, side)
        body = json.dumps(dict(name="n" * 32, face=dict(kind="image", png=png)))
        assert len(base64.b64decode(png)) <= mail_faces.LARGEST and len(body) < mail.MAX_BODY_BYTES
        assert mail_faces._taken(json.loads(body)["face"])


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _crafted(width, height, points, *more):
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) + b"".join(more) + _chunk(b"IDAT", points) + _chunk(b"IEND", b"")


def _jpeg():
    out = io.BytesIO()
    Image.new("RGB", (96, 96)).save(out, format="JPEG")
    return out.getvalue()


@pytest.mark.parametrize("face", [
    dict(kind="emoji", emoji="OK", hue=1), dict(kind="emoji", emoji="奶", hue=1), dict(kind="emoji", emoji="7", hue=1), dict(kind="emoji", emoji="1️⃣", hue=1),
    dict(kind="emoji", emoji="🇨🇳", hue=1), dict(kind="emoji", emoji="🦊🦊", hue=1), dict(kind="emoji", emoji="\u202e🦊", hue=1), dict(kind="emoji", emoji="🦊\u200b", hue=1),
    dict(kind="emoji", emoji=" 🦊", hue=1), dict(kind="emoji", emoji="🦊" + "\ufe0f" * 8, hue=1), dict(kind="emoji", emoji="🦊" + "\U0001f3fb" * 3, hue=1), dict(kind="emoji", emoji="", hue=1),
    dict(kind="emoji", emoji="🦊", hue=360), dict(kind="emoji", emoji="🦊", hue=True), dict(kind="emoji", emoji="🦊"), dict(kind="emoji", emoji="🦊", hue=1, url="https://x.example"), dict(kind="emoji", emoji=["🦊"], hue=1),
    dict(kind="mascot", url="x"), dict(kind="image", url="https://x.example/a.png"), dict(kind="image", png="!!!!"), dict(kind="image", png=None), "mascot", 7, [], {},
    _image(_png((95, 96))), _image(_png((168, 96))), _image(_png((97, 97))), _image(_png((256, 256))), _image(_jpeg()), _image(_png()[:-30]), _image(b""), _image(_png() + b"\0" * 20_000),
    _image(_crafted(60_000, 60_000, zlib.compress(b"\0" * 1000))), _image(_crafted(96, 96, zlib.compress(b"\0" * 1000))), _image(_crafted(96, 96, b"no zlib")),
    _image(_crafted(96, 96, zlib.compress(b"\0" * (96 * 97 * 4)), _chunk(b"zTXt", b"a\0\0" + zlib.compress(b"\0" * 10_000_000)))),
], ids=lambda face: None)
def test_whatever_is_no_face_counts_as_none_chosen(face, caplog):
    assert mail_faces._taken(face) is None
    assert "\U0001f98a" not in caplog.text and "example" not in caplog.text


@pytest.mark.parametrize("emoji", ["🦊", "☀️", "👍🏽", "👩🏽‍💻", "👨‍👩‍👧", "❤️"])
def test_every_kind_of_emoji_of_our_list_comes_through_as_it_was(emoji):
    assert mail_faces._taken(dict(kind="emoji", emoji=emoji, hue=5)) == dict(kind="emoji", emoji=emoji, hue=5)


def test_every_emoji_that_the_picker_offers_comes_through():
    from core.reaction_emojis import _KNOWN

    lost = [emoji for emoji in _KNOWN.values() if not mail_faces._taken(dict(kind="emoji", emoji=emoji, hue=5))]
    assert all(emoji[0] in "0123456789#*" for emoji in lost) and len(lost) <= 12  # A digit in a box could be half a name.


def test_many_points_behind_a_small_header_do_no_harm():
    """More than the header says is never drawn."""
    face = mail_faces._taken(_image(_crafted(96, 96, zlib.compress(b"\0" * 12_000_000))))
    assert face is None or Image.open(io.BytesIO(base64.b64decode(face["png"]))).size == (96, 96)


@pytest.mark.parametrize("body", ['{"name":"alice","face":null,"more":1}', '{"name":"alice","name":"bob","face":null}', '{"name":"Alice Smith","face":null}', '{"name":"bob","face":null}', '{"face":null}', "[]", "x", "[" * 20_000])
def test_another_form_is_no_face_at_all(met, body):
    store = met.store("Two")
    with store.store._connection(write=True) as conn:
        friend = conn.execute(select(models.mail_friends)).first()
        assert mail_faces.heard(conn, dict(backend_origin="https://backend.test", local_instance_id="Two"), friend, _value(body), mail._now()) is False
    assert _seen(met) == {"alice@one": FOX}


def test_one_avibe_is_decoded_once_in_ten_minutes_and_the_newest_wins(met, monkeypatch):
    """While the computer slept two came. Whoever sends a hundred costs one look."""
    _rounds(met, 1, 700)
    drawn, draw = [], mail_faces._drawn
    monkeypatch.setattr(mail_faces, "_drawn", lambda data, *side: drawn.append(1) or draw(data, *side))
    for shade in range(100):
        assert _say(met, _image(_png(colour=(shade, 0, 0, 255))))
    _rounds(met, 2)
    assert len(drawn) == 1
    first = _seen(met)["alice@one"]["url"]
    assert _say(met, _image(_png(colour=(0, 250, 0, 255)))) and _say(met, OWL)
    _rounds(met, 3)
    assert _seen(met)["alice@one"]["url"] == first
    _rounds(met, 1, 600)
    assert _seen(met) == {"alice@one": OWL} and len(drawn) == 1


def test_one_avibe_has_room_for_twenty_names(met):
    _friend(met, added_by="@own")  # There every name stands, so this is where many can come.
    for n in range(40):
        assert _say(met, FOX, f"name-{n}")
    assert len(_work(met, "Two", "face_came")) == mail_faces.MOST


def test_a_name_that_nobody_here_has_to_do_with_goes_undecoded(met, monkeypatch):
    before = _work(met, "Two")
    assert _say(met, OWL, "made-up")
    met.relay.advance(70)
    monkeypatch.setattr(mail_faces, "_taken", lambda _face: pytest.fail("decoded"))
    assert met.tick("Two") == State.READY and _work(met, "Two") == before


def test_taking_a_letter_in_looks_nothing_up_in_the_letters(met):
    """It holds the one writer of this Avibe. A contact may have ten thousand letters here."""
    seen = []
    engine = met.services["Two"].engine
    event.listen(engine, "before_cursor_execute", note := lambda _c, _cur, statement, *_: seen.append(statement))
    try:
        assert _say(met, OWL, "made-up")
    finally:
        event.remove(engine, "before_cursor_execute", note)
    assert seen and not [statement for statement in seen if "mail_letters" in statement]


def _friend(homes, **values):  # noqa: F811
    with homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_friends.update().values(**values))


@pytest.mark.parametrize("away", [dict(blocked_at="2026-01-01"), dict(state="stopped"), dict(key_id="another"), dict(name="somebody")])
def test_whoever_stands_there_no_more_has_no_face_at_once_and_has_it_again_when_he_is_back(met, away):
    with met.services["Two"].engine.connect() as conn:
        before = conn.execute(select(models.mail_friends)).mappings().one()
    scope = dict(backend_origin="https://backend.test", local_instance_id="Two")
    _friend(met, **away)
    with met.services["Two"].engine.connect() as conn:
        assert not mail_faces.shown(conn, scope)
    _friend(met, **{key: before[key] for key in away})
    with met.services["Two"].engine.connect() as conn:
        assert mail_faces.shown(conn, scope) == {"alice@One": FOX}


def test_taken_out_it_is_deleted_after_thirty_days_and_not_before(met):
    page = _api(met, "Two")
    _api(met, "Two", "remove", id=page["friends"][0]["id"])
    assert not _seen(met) and ("face", "alice@One") in _work(met, "Two")
    store = met.store("Two")
    store.expire_holds()
    met.relay.advance(29 * 86400)
    store.expire_holds()
    assert ("face", "alice@One") in _work(met, "Two")
    met.relay.advance(2 * 86400)
    store.expire_holds()
    assert not _work(met, "Two")


def test_whoever_is_back_within_them_keeps_it(met):
    scope, store = dict(backend_origin="https://backend.test", local_instance_id="Two"), met.store("Two")
    _friend(met, state="stopped")
    store.expire_holds()
    met.relay.advance(20 * 86400)
    _friend(met, state="friend")
    store.expire_holds()
    met.relay.advance(15 * 86400)
    store.expire_holds()
    with met.services["Two"].engine.connect() as conn:
        assert mail_faces.shown(conn, scope) == {"alice@One": FOX}


def test_whoever_has_not_added_us_gets_none_and_nobody_hears_of_it(met):
    _api(met, "Two", "remove", id=_api(met, "Two")["friends"][0]["id"])
    _rounds(met, 2)
    _set(met, "One", "alice", OWL)
    before, rows = met.relay.calls["send"], len(met.relay.rows)
    _rounds(met, 20, 700)  # Under four hours.
    assert met.relay.calls["send"] - before == 1 and len(met.relay.rows) == rows
    with met.services["One"].engine.connect() as conn:
        assert len(conn.execute(select(models.mail_outbox)).all()) == 1


def test_once_it_writes_to_us_from_its_contacts_it_has_the_face_within_minutes(met):
    with met.store("One").store._connection(write=True) as conn:
        grants._put(conn, dict(backend_origin="https://backend.test", local_instance_id="One"), "face_told", "alice@Two", dict(mark="x", refused=True), mail._now())
    faces = mail_faces.Faces(grants.Friends(met.store("One")), "key")
    met.relay.advance(3600)
    assert faces.due() == []
    assert met.use("Two").send("ses_bob", Address("alice", "one"), "Re", "hello").outcome == Outcome.ACCEPTED
    _rounds(met, 1)
    assert [json.loads(row.payload_json).get("refused") for row in _rows(met, "One", "face_told")] == [None]


def test_what_is_asked_every_minute_does_not_grow_with_the_letters(met):
    """Of the letters only the newest with that one Avibe, by the index, and without sorting anything."""
    store, plans = mail_faces.Faces(grants.Friends(met.store("One")), "key"), []
    engine = met.services["One"].engine
    with engine.begin() as conn:
        conn.execute(models.mail_friends.update().values(name="bob"))

    def note(conn, _cursor, sql, args, *_):
        if sql.startswith("SELECT") and "mail_letters" in sql:
            plans.append([row[3] for row in conn.connection.driver_connection.execute("EXPLAIN QUERY PLAN " + sql, args)])

    event.listen(engine, "before_cursor_execute", note)
    try:
        store.due()
        with store.store._connection() as conn:
            there = {row.instance_id: row for row in conn.execute(mail_faces._there(store.scope))}
            assert not store._ours(conn, there, "made-up@Two")
    finally:
        event.remove(engine, "before_cursor_execute", note)
    assert len(plans) == 2
    for plan in plans:
        assert any("USING INDEX ix_mail_letters_peer (peer_instance_id=?)" in step for step in plan), plan
        assert not [step for step in plan if "TEMP B-TREE" in step or step.startswith("SCAN mail_")], plan


def test_a_name_told_once_is_told_on_when_its_letters_are_long_past(met, monkeypatch):
    monkeypatch.setattr(mail_faces, "_met", lambda *_: {})
    _set(met, "One", "alice", OWL)
    _rounds(met, 2, 700)
    assert _seen(met) == {"alice@one": OWL}


def test_each_sending_counts_for_the_hour_also_of_the_same_name(met):
    faces = mail_faces.Faces(grants.Friends(met.store("One")), "key")
    _rounds(met, 1, 3700)
    for n in range(2 * mail_faces.HOURLY):  # It changes every seven minutes, for eighty-four.
        met.relay.advance(420)
        _set(met, "One", "alice", FOX if n % 2 else OWL)
        for peer, kind, _, settles in faces.due():
            faces.told(peer, kind, settles)
        row = next(row for row in _rows(met, "One", "face_told") if row.slot == "alice@Two")
        assert len(mail_faces._lately(row, mail._now())) <= mail_faces.HOURLY


@pytest.mark.parametrize("end", ["refused", "cut"])
def test_a_face_that_may_be_there_is_taken_back_when_he_chooses_none(met, monkeypatch, end):
    """Whatever became of the sending before: turned away because the mailbox was full, or cut with no answer."""
    _set(met, "One", "alice", OWL)
    if end == "refused":
        met.relay.override["send"] = 409, {"error": "mailbox_full"}
    else:
        met.relay.losses["send"] = "after"
    met.relay.advance(700)
    met.tick("One")
    met.relay.override.pop("send", None)
    _set(met, "One", "alice", None)
    _rounds(met, 4, 700, names=("One",))
    met.relay.advance(7 * 3600)
    _rounds(met, 4, 700)
    assert not _seen(met) and not _work(met, "One", "face_there")


def test_whoever_updates_later_has_the_faces_of_the_others_at_once_and_it_goes_to_and_fro_once(homes, monkeypatch):  # noqa: F811
    """Seen on two real Avibes, 01-01: One was new and told its face, Two was old and threw it away. Then Two was updated, and would have waited for it."""
    said, hears, tells, build = [], mail_faces.heard, mail_faces.Faces.due, mail_faces.Faces.content
    homes.start()
    homes.tick("Two")
    _set(homes, "One", "alice", FOX)
    _set(homes, "Two", "bob", OWL)
    _friend(homes, name="alice", entry_id="an-entry", since="2026-01-01T00:00:00+00:00")
    assert homes.send().outcome == Outcome.ACCEPTED
    with monkeypatch.context() as old:
        old.setattr(mail_faces, "heard", lambda conn, scope, *more: scope["local_instance_id"] == "One" and hears(conn, scope, *more))
        old.setattr(mail_faces.Faces, "due", lambda self, *more: tells(self, *more) if self.scope["local_instance_id"] == "One" else [])
        _rounds(homes, 3, 700)
    assert not _seen(homes) and ("face_told", "alice@Two") in _work(homes, "One")
    monkeypatch.setattr(mail_faces.Faces, "content", lambda self, conn, kind, body, uid: said.append((self.scope["local_instance_id"], json.loads(body)["name"])) or build(self, conn, kind, body, uid))
    _rounds(homes, 5)
    assert _seen(homes) == {"alice@one": FOX}
    assert said == [("Two", "bob"), ("One", "alice"), ("Two", "bob")]
    _rounds(homes, 12, 3600)
    assert len(said) == 3


def test_a_version_before_this_one_throws_it_away_unread(met, monkeypatch):
    """Of what comes, the one line that asks `heard` is all that is new. Without it the code of 3.3.0 stands there."""
    monkeypatch.setattr(mail_faces, "heard", lambda *_: False)
    _set(met, "One", "alice", OWL)
    _rounds(met, 3, 700)
    assert _seen(met) == {"alice@one": FOX} and not met.relay.rows and not met.relay.notes
    with met.services["Two"].engine.connect() as conn:
        d = models.mail_decisions.c
        assert set(conn.execute(select(d.action, d.reason).where(d.row_id.is_(None)))) == {("discarded", None)}


def test_his_own_avibes_tell_each_other_every_partner_with_a_mailbox(homes, monkeypatch):  # noqa: F811
    homes.relay.owned = {"One": "he", "Two": "he"}
    monkeypatch.setattr(mail_own_exchange, "connector_requested", lambda: True)
    _set(homes, "One", "carol", OWL)
    for name in ("One", "Two"):
        homes.tick(name)
    _rounds(homes, 8, 310)
    (entry,) = _api(homes, "Two")["own"]
    faces = {partner["name"]: partner.get("avatar") for partner in entry["names"]}
    assert faces == dict(alice=None, bob=None, carol=OWL, dave=None, main=dict(kind="mascot"))


def test_a_stranger_has_none_whatever_was_sent_for_that_name(met):
    """The same Avibe, but another address than the one in Contacts. It has written here once."""
    with met.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_letters.update().values(from_bot="mallory@One"))
    assert _say(met, OWL, "mallory")
    _rounds(met, 1)
    assert ("face", "mallory@One") in _work(met, "Two") and _seen(met) == {"alice@one": FOX}


def test_faces_leave_room_for_letters(met):
    """At most six an hour to one Avibe, however many partners have a new one."""
    with met.services["One"].engine.connect() as conn:
        store = mail_faces.Faces(grants.Friends(met.store("One")), "key")
        its = {name: dict(kind="mascot") for name in ("alice", "bob", "carol", "dave", "main")}
        assert its and conn is not None
    now = mail._now()
    with store.store._connection(write=True) as conn:
        for n in range(mail_faces.HOURLY):
            grants._put(conn, store.scope, "face_told", f"gone-{n}@Two", dict(mark="x", lately=[(now - timedelta(minutes=20)).isoformat()]), now - timedelta(minutes=20))
    _set(met, "One", "alice", OWL)
    met.relay.advance(660)
    assert store.due() == []
    met.relay.advance(3600)
    assert len(store.due()) == 1


def test_a_blocked_address_shows_none_while_another_of_that_avibe_stands_there(met):
    scope = dict(backend_origin="https://backend.test", local_instance_id="Two")
    with met.store("Two").store._connection(write=True) as conn:
        grants._put(conn, scope, "blocked", "alice@One", dict(label="one", address="alice", name=None), mail._now())
        assert not mail_faces.shown(conn, scope)


def test_a_partner_that_is_told_of_no_more_loses_its_face_after_forty_days(met):
    store = met.store("Two")
    met.relay.advance(39 * 86400)
    store.expire_holds()
    assert ("face", "alice@One") in _work(met, "Two")
    met.relay.advance(2 * 86400)
    store.expire_holds()
    assert _work(met, "Two") == {("face_knows", "@One")}


def test_what_came_under_the_old_pair_or_before_a_block_never_lands(met):
    _rounds(met, 1, 700)
    for change in (dict(key_id="another"), dict(blocked_at="2026-01-01"), dict(state="stopped")):
        with met.services["Two"].engine.connect() as conn:
            before = conn.execute(select(models.mail_friends)).mappings().one()
        assert _say(met, OWL)
        store = mail_faces.Faces(grants.Friends(met.store("Two")), "key")
        row, = store.came()
        _friend(met, **change)
        store.keep(row, OWL)
        _friend(met, **{key: before[key] for key in change})
        assert _seen(met) == {"alice@one": FOX}
        met.relay.advance(700)


@pytest.mark.parametrize("box, change", [
    ("strangers", dict(stranger="avibe")), ("junk", dict(quiet="blocked")), ("junk", dict(quiet="junk")),
    ("letters", dict(outside=json.dumps(dict(proof="domain", name="Alice", cut=False, files=[], missing=[], more=0)))),
    ("junk", dict(quiet="unproven", outside=json.dumps(dict(proof="failed", name="Alice", cut=False, files=[], missing=[], more=0)))),
], ids=["stranger", "blocked", "quiet", "ordinary mail", "unproven"])
def test_no_letter_but_that_of_a_contact_shows_the_face_that_is_kept_for_its_name(met, box, change):
    with met.services["Two"].engine.begin() as conn:
        conn.execute(models.state_meta.update().where(models.state_meta.c.key.in_(("letters.strangers", "letters.outside"))).values(value_json="true"))
        conn.execute(models.mail_letters.update().values(**change))
        scope = dict(backend_origin="https://backend.test", local_instance_id="Two")
        uid = conn.scalar(select(models.mail_letters.c.id))
        row, = mail_list._rows(conn, scope, {}, [uid])
        assert mail_faces.shown(conn, scope) == {"alice@One": FOX}  # It is there, and stays out of sight.
    assert row["box"] == box and "avatar" not in row["who"]


def test_a_manager_sees_a_picture_and_a_reader_does_not_by_its_address_either(met):
    _rounds(met, 1, 700)
    assert _say(met, _image(_png()))
    _rounds(met, 1)
    uid = _seen(met)["alice@one"]["url"].partition("=")[2]
    engine = met.use("Two").engine
    who = dict(is_remote=True, subject="somebody", instance_access_source="email", instance_id="Two")
    value, code = request_friends(lambda: engine, AuthorizationContext(instance_role="member", **who), "face", dict(id=uid))
    assert code == 200 and base64.b64decode(value["png"]).startswith(b"\x89PNG")
    with pytest.raises(InstanceAuthorizationError):
        request_friends(lambda: engine, AuthorizationContext(instance_role="viewer", **who), "face", dict(id=uid))


def test_the_page_gets_a_picture_that_no_cache_shares_and_a_reader_gets_nothing(management_http, monkeypatch):  # noqa: F811
    asked = []
    with monkeypatch.context() as patch:
        patch.setattr("vibe.mail_friends.request_friends", lambda _engine, context, action, data: asked.append((action, data)) or (dict(png=base64.b64encode(_png()).decode()), 200))
        answer = management_http("member")("GET", "/api/mail/face?id=one")
    assert answer.status_code == 200 and asked == [("face", dict(id="one"))]
    assert answer.headers["content-type"] == "image/png" and answer.headers["x-content-type-options"] == "nosniff" and answer.headers["cache-control"].startswith("private")
    assert management_http("viewer")("GET", "/api/mail/face?id=one").status_code in (403, 404)


def test_a_clock_that_was_ahead_when_it_was_seen_sends_no_face_every_hour(met, monkeypatch):
    """What is noted in the future is always newer than the last telling, until that day comes."""
    _set(met, "Two", "bob", OWL)
    _rounds(met, 6, 700)
    with met.services["One"].engine.begin() as conn:
        assert conn.execute(mail_faces.work.update().filter_by(kind="face_knows").values(created_at="2031-01-01T00:00:00+00:00")).rowcount
    said, build = [], mail_faces.Faces.content
    monkeypatch.setattr(mail_faces.Faces, "content", lambda self, conn, kind, body, uid: said.append(body) or build(self, conn, kind, body, uid))
    _rounds(met, 48, 1800)
    assert len(said) <= 1
