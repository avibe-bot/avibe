"""Large files of an ordinary mail: from the sealed pieces at avibe.bot to a file beside the letter."""
import asyncio
import base64
import hashlib
import json
import os
import random
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from core import mail, mail_fetch, mail_files, mail_outside, mail_quiet
from core.mail_exchange import State
from core.mail_outside import parse_outside, parse_piece
from core.mail_relay import Failure, RelayError
from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor
from storage import models
from tests.mail_relay_double import run_sync, uid
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_outside import KEY, LETTERS, _change, _contact, _last, post as post
from tests.test_mail_strangers import _rows, _wakes, shell as shell
from vibe import mail_custody as custody

PLACE = "00112233445566ff"
c = models.mail_letters.c


def _b64(data: bytes) -> str:
    return custody.encode_field(data)


@pytest.fixture
def lane(homes, monkeypatch):  # noqa: F811
    """The second lane of Two's service, driven by hand. A piece is a thousand bytes here."""
    monkeypatch.setattr(mail_outside, "PIECE", 1000)
    work = SimpleNamespace(engine=None, service=None, stopped=False, beside=[], supervisor=SimpleNamespace(run_sync=run_sync))

    def run(steps=50):
        work.service = homes.use("Two")
        work.engine = files.engine = work.service.engine
        for done in range(steps):
            items, more = files.scan(limit=8, occupied=frozenset(), cursor=None)
            assert not more
            if not items:
                return done
            asyncio.run(files.process(items[0]))
        return steps

    files = mail_fetch.LargeFiles(work)
    files.run, files.work = run, work
    return files


@pytest.fixture
def large(homes, post):  # noqa: F811
    """What the gateway does with a mail whose files do not fit: the pieces first, then the letter that names them."""
    def leave(*files, sender="li@acme.example", change=None, bad=(), left_at=None, **head):
        letter_id, later = uid(), []
        for n, (name, data) in enumerate(files):
            digest = _b64(hashlib.sha256(data).digest())
            pieces = [data[at:at + mail_outside.PIECE] for at in range(0, len(data), mail_outside.PIECE)]
            ids = [uid() for _ in pieces]
            for k, (piece, bytes_) in enumerate(zip(ids, pieces)):
                inner = json.dumps(dict(v=1, type="piece", letter=letter_id, file=digest, piece=k)).encode()
                content = len(inner).to_bytes(4, "big") + inner + bytes_
                sealed = _b64(os.urandom(4144))
                result = dict(status="opened", kind=2, sender_id="smtp.avibe.email", sender_seal_key=None, sender_sign_key=KEY, sender_key_id=KEY,
                              content=_b64(content))
                if (n, k) in bad:
                    result = change(result, content)
                homes.pipes.letters[sealed] = homes.relay.keys["Two"].key_id, piece, result
                homes.relay.pieces["Two", PLACE, piece] = sealed
            later.append(dict(name=name, type="image/jpeg", size=len(data), sha256=digest, pieces=ids))
        left = (left_at or homes.relay.now).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        post(letter_id=letter_id, later=later, place=PLACE, left_at=left, **{"from": sender}, **head)
        return _last(homes)

    return leave


def _facts(homes, uid):  # noqa: F811
    with homes.use("Two").engine.connect() as conn:
        return json.loads(conn.scalar(select(c.outside).where(c.id == uid)))


def _states(homes, uid):  # noqa: F811
    with homes.use("Two").engine.connect() as conn:
        return [item["state"] for item in mail_fetch.states(conn, uid, _facts(homes, uid))]


def _works(homes):  # noqa: F811
    with homes.use("Two").engine.connect() as conn:
        return conn.scalars(select(models.mail_friend_work.c.slot).filter_by(kind="fetch")).all()


def _data(size, seed=1):
    return random.Random(seed).randbytes(size)


def test_what_avibe_bot_makes_of_a_real_mail_becomes_its_files(homes, post, lane, monkeypatch):  # noqa: F811
    """`fixtures/mail_large.json` was written by avibe-backend's own code (lib/mail/outside/letter.ts): both halves meet here, at full size."""
    monkeypatch.setattr(mail_outside, "PIECE", 983_040)
    made = json.loads((Path(__file__).parent / "fixtures/mail_large.json").read_text())
    files = [bytes((i * f["step"] + (i >> 8)) & 255 for i in range(f["size"])) for f in made["files"]]
    assert [hashlib.sha256(data).hexdigest() for data in files] == [f["sha256"] for f in made["files"]]
    _contact(homes, "li@acme.example")
    for piece in made["pieces"]:
        sealed, at = _b64(os.urandom(4144)), piece["at"]
        homes.pipes.letters[sealed] = homes.relay.keys["Two"].key_id, piece["id"], dict(
            status="opened", kind=2, sender_id="smtp.avibe.email", sender_seal_key=None, sender_sign_key=KEY, sender_key_id=KEY,
            content=_b64(base64.b64decode(piece["head"]) + files[piece["file"]][at:at + piece["length"]]))
        homes.relay.pieces["Two", PLACE, piece["id"]] = sealed
    post(base64.b64decode(made["letter"]), letter_id=made["letter_id"])
    row = _last(homes)
    assert _wakes(homes, "Two") and _states(homes, row.id) == ["coming", "coming"] and lane.run() == len(made["pieces"]) == 5
    kept = {f["name"]: Path(f["path"]).read_bytes() for f in _facts(homes, row.id)["files"]}
    assert list(kept) == ["small.png", "scan.pdf", "照片 1.jpg"] and [kept["scan.pdf"], kept["照片 1.jpg"]] == files and not homes.relay.pieces


def test_from_somebody_he_knows_they_come_by_themselves_after_the_letter_has_woken(homes, post, large, lane):  # noqa: F811
    _contact(homes, "li@acme.example")
    photo, second = _data(3500), _data(1000, 2)
    row = large(("IMG_1.jpg", photo), ("b.jpg", second))
    assert _wakes(homes, "Two") and _facts(homes, row.id)["files"] == [] and _states(homes, row.id) == ["coming", "coming"]
    assert homes.relay.calls["strangers/piece"] == 0  # The letter was there before anything was asked for.
    for step, here in ((1, 1000), (2, 3000)):  # How far it is, for the page. Of 3500.
        lane.run(step)
        with homes.use("Two").engine.connect() as conn:
            assert [item["here"] for item in mail_fetch.states(conn, row.id, _facts(homes, row.id))] == [here, 0]
    assert lane.run() == 2 and homes.relay.calls["strangers/piece"] == 5
    facts = _facts(homes, row.id)
    assert "later" not in facts and [(f["name"], f["size"], Path(f["path"]).read_bytes()) for f in facts["files"]] == [
        ("IMG_1.jpg", 3500, photo), ("b.jpg", 1000, second)]
    assert not homes.relay.pieces and not _works(homes)
    assert sorted(p.name for p in (mail_files.root() / row.id).iterdir()) == ["IMG_1.jpg", "b.jpg"]
    if os.name != "nt":
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in (mail_files.root() / row.id).iterdir())


@pytest.mark.asyncio
async def test_the_service_fetches_one_piece_after_the_other_without_being_called_again(homes, post, large, lane):  # noqa: F811
    _contact(homes, "li@acme.example")
    row = large(("IMG_1.jpg", _data(3500)), ("b.jpg", _data(1000, 2)))
    lane.run(0)
    supervisor = lane.work.supervisor = RuntimeWorkSupervisor(reconcile_interval=3600)
    supervisor.register(RuntimeWorkLane.MAIL_FILES, lane)
    try:
        await supervisor.activate()
        for _ in range(200):
            if not await asyncio.to_thread(_works, homes):
                break
            await asyncio.sleep(0.05)
    finally:
        await supervisor.stop()
    assert homes.relay.calls["strangers/piece"] == 5 and [f["name"] for f in _facts(homes, row.id)["files"]] == ["IMG_1.jpg", "b.jpg"]


@pytest.mark.parametrize("head", [{}, {"proof": "failed"}, {"spam": "fail"}, {"name": "nobody"}])
def test_from_anybody_else_nothing_comes_before_somebody_asks(homes, post, large, lane, head):  # noqa: F811
    row = large(("a.jpg", _data(1500)), sender="x@other.example", **head)
    assert lane.run() == 0 and homes.relay.calls["strangers/piece"] == 0 and _states(homes, row.id) == ["waits"]
    answer = _api(homes, "Two", "fetch", id=row.id, n="0")
    assert answer["later"][0]["state"] == "coming"
    assert lane.run() == 2 and "later" not in _facts(homes, row.id)


def test_he_asks_for_one_file_of_a_letter_that_he_may_open_and_no_other(homes, post, large, lane):  # noqa: F811
    row = large(("a.jpg", _data(500)), ("b.jpg", _data(500, 2)), sender="x@other.example")
    assert _api(homes, "Two", "fetch", id=row.id, n="1")["later"][0]["state"] == "waits"
    lane.run()
    facts = _facts(homes, row.id)
    assert [f["name"] for f in facts["files"]] == ["b.jpg"] and [i["name"] for i in facts["later"]["files"]] == ["a.jpg"]
    page = _api(homes, "Two", "stranger", id=row.id)
    assert page["later"] == [dict(n=0, name="a.jpg", size=500, state="waits")] and page["later_until"].startswith("2")
    assert "pieces" not in json.dumps(page) and PLACE not in json.dumps(page)
    for wrong in (dict(id=row.id, n="10"), dict(id=row.id, n="x"), dict(id=row.id), dict(id=row.id, n="0", more="x")):
        assert _api(homes, "Two", "fetch", 422, **wrong) == dict(error="invalid_request")
    assert _api(homes, "Two", "fetch", 409, id="nothing", n="0") == dict(error="changed")
    assert _api(homes, "Two", "fetch", id=row.id, n="7")["later"] == page["later"] and lane.run() == 0
    with homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_peer_refs.delete().where(models.mail_peer_refs.c.row_id == row.id))
    assert _api(homes, "Two", "fetch", 409, id=row.id, n="0") == dict(error="changed")


def test_a_restart_goes_on_where_it_was(homes, post, large, lane):  # noqa: F811
    _contact(homes, "li@acme.example")
    data = _data(4200)
    row = large(("a.bin", data))
    assert lane.run(2) == 2
    beside = mail_files.root() / row.id / ".coming-0"
    assert beside.read_bytes() == data[:2000]
    with open(beside, "ab") as file:
        file.write(b"half a pie")  # The machine went off in the middle of a write.
    homes.relay.losses["strangers/piece"] = "after"
    assert lane.run() == 1  # Not reached: later, by itself.
    homes.relay.advance(60)
    assert lane.run() == 3 and Path(_facts(homes, row.id)["files"][0]["path"]).read_bytes() == data
    assert homes.relay.calls["strangers/piece"] == 6


def test_a_file_that_is_not_the_promised_one_is_never_kept(homes, post, large, lane):  # noqa: F811
    _contact(homes, "li@acme.example")
    data = _data(2500)
    row = large(("a.bin", data))
    lane.run(2)
    beside = mail_files.root() / row.id / ".coming-0"
    beside.write_bytes(b"x" * 2000)
    for _ in range(3):
        homes.relay.advance(60)
        lane.run()
        if "later" not in _facts(homes, row.id):
            break
    assert Path(_facts(homes, row.id)["files"][0]["path"]).read_bytes() == data


def _swap(**changes):
    return lambda result, content: result | {k: v(content) if callable(v) else v for k, v in changes.items()}


@pytest.mark.parametrize("change", [
    lambda result, content: dict(status="rejected"),
    _swap(sender_sign_key=_b64(b"x" * 32)),
    _swap(kind=1, sender_id="One", sender_seal_key=KEY),
    _swap(content=lambda content: _b64(content + b"x")), _swap(content=lambda content: _b64(content[:-1])),
    _swap(content=lambda content: _b64(content.replace(b'"piece": 1', b'"piece": 0'))),
    _swap(content=lambda content: _b64(content.replace(b'"file": "', b'"file": "x'))),
    _swap(content=lambda content: _b64(content.replace(b'"v": 1', b'"v": 1.0'))),
    _swap(content=lambda content: _b64(LETTERS["plain"])),
], ids=["key-gone", "other-seal", "from-an-avibe", "longer", "shorter", "other-piece", "other-file", "float", "a-letter"])
def test_a_wrong_piece_is_tried_again_and_then_given_up_and_said(homes, post, large, lane, change):  # noqa: F811
    _contact(homes, "li@acme.example")
    row = large(("a.bin", _data(1700)), ("b.bin", _data(300, 2)), change=change, bad={(0, 1)})
    lane.run()
    assert _states(homes, row.id) == ["coming"]  # A fault on the way would be over next time, and the other file did not wait.
    assert (mail_files.root() / row.id / ".coming-0").stat().st_size == 1000  # And what was right is not asked for again.
    for _ in range(4):
        homes.relay.advance(60)
        lane.run()
    facts = _facts(homes, row.id)
    assert _states(homes, row.id) == ["gone"] and [f["name"] for f in facts["files"]] == ["b.bin"] and not _works(homes)
    assert [p.name for p in (mail_files.root() / row.id).iterdir()] == ["b.bin"]


def test_what_is_gone_there_is_said_at_once(homes, post, large, lane):  # noqa: F811
    _contact(homes, "li@acme.example")
    row = large(("a.bin", _data(1700)))
    homes.relay.pieces.clear()
    assert lane.run() == 1 and _states(homes, row.id) == ["gone"] and not _works(homes)


def test_an_avibe_bot_that_knows_no_pieces_is_no_loss(homes, post, large, lane):  # noqa: F811
    _contact(homes, "li@acme.example")
    row = large(("a.bin", _data(700)))
    homes.relay.override["strangers/piece"] = 404, {"error": "not_found"}
    assert lane.run() == 1 and _states(homes, row.id) == ["coming"]
    homes.relay.override.clear()
    homes.relay.advance(600)
    assert lane.run() == 1 and "later" not in _facts(homes, row.id)


def test_after_six_days_nothing_is_offered_any_more(homes, post, large, lane):  # noqa: F811
    row = large(("a.bin", _data(1700)), sender="x@other.example")
    _api(homes, "Two", "fetch", id=row.id, n="0")
    lane.run(1)
    homes.relay.advance(6 * 86400)
    assert _states(homes, row.id) == ["gone"] and lane.run() == 1 and not _works(homes)
    assert list((mail_files.root() / row.id).iterdir()) == [] and homes.relay.calls["strangers/piece"] == 1
    assert _api(homes, "Two", "fetch", id=row.id, n="0")["later"][0]["state"] == "gone" and not _works(homes)


def test_while_the_exchange_is_not_ready_nothing_is_tried_and_nothing_lost(homes, post, large, lane):  # noqa: F811
    _contact(homes, "li@acme.example")
    row = large(("a.bin", _data(700)))
    homes.use("Two").state = State.KEYCHAIN
    assert lane.run() == 0 and homes.relay.calls["strangers/piece"] == 0
    homes.use("Two").state = State.READY
    assert lane.run() == 1 and "later" not in _facts(homes, row.id)


def test_a_deleted_letter_ends_its_files(homes, post, large, lane):  # noqa: F811
    row = large(("a.bin", _data(1700)), sender="x@other.example")
    _api(homes, "Two", "fetch", id=row.id, n="0")
    lane.run(1)
    with homes.use("Two").engine.begin() as conn:
        mail_quiet._delete(conn, [row.id])
    assert lane.run() == 1 and not _works(homes) and homes.relay.calls["strangers/piece"] == 1


def test_a_known_address_cannot_fill_the_disk_in_a_day(homes, post, large, lane, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mail_fetch, "PER_DAY", 2500)
    _contact(homes, "li@acme.example")
    first, second = large(("a.bin", _data(2000))), large(("b.bin", _data(600)), ("c.bin", _data(400)))
    assert _states(homes, first.id) == ["coming"] and _states(homes, second.id) == ["waits", "coming"]
    homes.relay.advance(86401)
    assert _states(homes, large(("d.bin", _data(2000))).id) == ["coming"]


def test_a_letter_he_hands_over_brings_its_files(homes, post, large, lane):  # noqa: F811
    row = large(("a.bin", _data(700)), sender="x@other.example", spam="fail")
    assert _states(homes, row.id) == ["waits"]
    _api(homes, "Two", "hand_over", id=row.id)
    assert _states(homes, row.id) == ["coming"] and lane.run() == 1


def test_off_costs_nothing(homes, post, large, lane):  # noqa: F811
    _contact(homes, "li@acme.example")
    large(("a.bin", _data(700)))
    with homes.use("Two").engine.begin() as conn:
        conn.execute(models.state_meta.update().filter_by(key="letters.outside").values(value_json="false"))
    assert lane.run() == 0 and _works(homes)  # The row away: nothing runs, nothing is lost.


def test_the_partner_is_told_and_brings_them(homes, shell, post, large, lane, monkeypatch):  # noqa: F811
    row = large(("photo 1.jpg", _data(1500)), sender="x@other.example")
    said = shell("Two", "inbox", "read")[1]
    number = said.split("/")[1].split(",")[0]
    assert 'files that are not here:\n  "photo 1.jpg"  1.5 KB  waits at avibe.bot\n' in said and f"`vibe inbox fetch {number}` brings what still waits, and shows how far the rest is. They can be had until " in said
    monkeypatch.setattr("vibe.cli_box._WAIT_SECONDS", 0)
    code, said = shell("Two", "inbox", "fetch", number)
    assert code == 75 and "on its way" in said and said.endswith("Not all of them yet.\n")
    lane.run()
    code, said = shell("Two", "inbox", "fetch", f"x@other.example/{number}")
    path = _facts(homes, row.id)["files"][0]["path"]
    assert code == 0 and said == f'files, as the sender named them; nobody has checked what is in them:\n  "photo 1.jpg"  1.5 KB  {path}\n'
    assert "files that are not here" not in shell("Two", "inbox", "read", number)[1]
    assert shell("Two", "inbox", "fetch", "999")[0] == 1


def test_a_fetched_file_pushes_no_other_letter_out(homes, post, large, lane, monkeypatch):  # noqa: F811
    """What somebody asked for goes with its letter. Counted against the box, five photos would empty it of everything else."""
    trims = []
    monkeypatch.setattr(mail_quiet, "trim", lambda conn, real=mail_quiet.trim: (trims.append(1), real(conn))[1])
    small = [large(("a.bin", _data(100)), sender=f"x{n}@other.example", spam="fail").id for n in range(6)]
    row = large(("photo.jpg", _data(3000)), sender="y@other.example", spam="fail")
    _api(homes, "Two", "fetch", id=row.id, n="0")
    lane.run()
    engine = homes.use("Two").engine
    with engine.begin() as conn:
        facts = _facts(homes, row.id)
        assert len(facts["files"]) == 1 and facts["disk"] == 0
        conn.execute(models.mail_letters.update().where(c.id == row.id).values(outside=json.dumps(dict(facts, files=[dict(facts["files"][0], size=120 << 20)]))))
        mail_quiet.trim(conn)
    assert {row.id, *small} <= {r.id for r in _rows(homes, "Two")}


def test_the_days_count_from_when_the_pieces_were_left_there(homes, post, large, lane):  # noqa: F811
    now = homes.relay.now
    row = large(("a.bin", _data(700)), sender="x@other.example", left_at=now - timedelta(days=5))
    assert _api(homes, "Two", "stranger", id=row.id)["later_until"][:10] == (now + timedelta(days=1)).isoformat()[:10]
    assert _states(homes, large(("b.bin", _data(700)), sender="x@other.example", left_at=now - timedelta(days=6, hours=1)).id) == ["gone"]
    ahead = large(("c.bin", _data(700)), sender="x@other.example", left_at=now + timedelta(days=30))
    assert _facts(homes, ahead.id)["later"]["until"][:10] == (homes.relay.now + timedelta(days=6)).isoformat()[:10]


def test_a_file_that_never_works_does_not_hold_up_the_others(homes, post, large, lane, monkeypatch):  # noqa: F811
    _contact(homes, "li@acme.example")
    row = large(("a.bin", _data(1500)), ("b.bin", _data(1500, 2)), ("c.bin", _data(500, 3)))
    first = _facts(homes, row.id)["later"]["files"][0]["pieces"][1]
    real = mail_fetch.LargeFiles._fetched

    def fetched(self, later, item, piece):
        if item["pieces"][piece] == first:
            raise OSError
        return real(self, later, item, piece)

    monkeypatch.setattr(mail_fetch.LargeFiles, "_fetched", fetched)
    lane.run()
    assert [f["name"] for f in _facts(homes, row.id)["files"]] == ["b.bin", "c.bin"] and _states(homes, row.id) == ["coming"]


def test_a_clock_that_was_set_back_stops_nothing(homes, post, large, lane):  # noqa: F811
    _contact(homes, "li@acme.example")
    homes.relay.override["strangers/piece"] = 503, {"error": "unavailable"}
    row = large(("a.bin", _data(700)))
    lane.run()
    homes.relay.override.clear()
    homes.relay.advance(-3 * 86400)
    assert lane.run() == 1 and "later" not in _facts(homes, row.id)


@pytest.mark.parametrize("asked,first", [(3600, 3600), (99999, 3600), (1, 30)])
def test_what_avibe_bot_asks_for_is_waited_and_not_asked_again_at_once(homes, post, large, lane, monkeypatch, asked, first):  # noqa: F811
    _contact(homes, "li@acme.example")
    row = large(("a.bin", _data(700)))

    def fetched(*args):
        raise RelayError(Failure.LIMIT, retry_after=asked)

    with monkeypatch.context() as patch:
        patch.setattr(mail_fetch.LargeFiles, "_fetched", fetched)
        assert lane.run() == 1
        homes.relay.advance(first - 1)
        assert lane.run() == 0
    homes.relay.advance(1)
    assert lane.run() == 1 and "later" not in _facts(homes, row.id)


def test_with_every_mailbox_closed_nothing_is_promised(homes, shell, post, large, lane):  # noqa: F811
    row = large(("a.bin", _data(700)), sender="x@other.example")
    _api(homes, "Two", "fetch", id=row.id, n="0")
    with homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_names.update().values(closed_at="2026-01-01"))
    assert _states(homes, row.id) == ["waits"]
    assert _api(homes, "Two", "fetch", 409, id=row.id, n="0") == dict(error="no_own_mailbox")
    code, said = shell("Two", "inbox", "fetch", "1")
    assert code == 1 and said == "You have no mailbox, so no letter can come. Your user can open one on your card.\n"


def test_a_late_file_never_takes_the_place_of_another(tmp_path, monkeypatch):
    """Also on a disk that takes two spellings for one name and gives back another than it was given."""
    real = os.open
    monkeypatch.setattr(mail_files.os, "open", lambda path, *a: real(Path(path).with_name(Path(path).name.replace("\u00fc", "ue")), *a))
    (tmp_path / "Buero.pdf").write_bytes(b"first")
    (tmp_path / ".coming-0").write_bytes(b"second")
    place = mail_files.join("A", "B\u00fcro.pdf", tmp_path / ".coming-0")
    assert place.name == "B\u00fcro-2.pdf" and (tmp_path / "Buero.pdf").read_bytes() == b"first" and place.read_bytes() == b"second"


def test_when_the_row_cannot_be_written_the_file_goes_back_and_is_not_fetched_again(homes, post, large, lane, monkeypatch):  # noqa: F811
    _contact(homes, "li@acme.example")
    data = _data(2500)
    row = large(("a.bin", data))
    lane.run(2)
    real, broken = mail.transaction, [True]

    @contextmanager
    def transaction(engine, **options):
        with real(engine, **options) as conn:
            yield conn
            if broken and (mail_files.root() / row.id / "a.bin").exists():
                broken.clear()
                raise OSError("disk full")

    monkeypatch.setattr(mail, "transaction", transaction)
    lane.run(1)
    assert [p.name for p in (mail_files.root() / row.id).iterdir()] == [".coming-0"] and not broken
    homes.relay.advance(60)
    assert lane.run() == 1
    assert [(p.name, p.read_bytes()) for p in (mail_files.root() / row.id).iterdir()] == [("a.bin", data)]


GOOD = dict(name="a", type="image/png", size=2000, sha256="A" * 43, pieces=[uid(), uid()])
TWICE = uid()


AT = "2026-12-26T01:02:03.004Z"


@pytest.mark.parametrize("change", [
    dict(later=[]), dict(later={}), dict(later=""), dict(later=None), dict(place=None), dict(place="x" * 16), dict(place=PLACE[:15]), dict(place=7),
    dict(left_at=None), dict(left_at="2026-12-26"), dict(left_at="2026-13-26T01:02:03Z"), dict(left_at=7), dict(later=[None]), dict(later=[GOOD, GOOD]),
    *(dict(later=[GOOD | wrong]) for wrong in (
        dict(size=2001), dict(size=1000), dict(size=0, pieces=[]), dict(size=True), dict(pieces=[TWICE, TWICE]), dict(pieces=[uid(), "../../x"]), dict(pieces="ab"),
        dict(pieces=[uid(), uid().upper()]), dict(sha256="A" * 42), dict(sha256=None), dict(type="png"), dict(more=1), dict(name=7))),
    dict(later=[dict(GOOD, size=100, pieces=[uid()]) for _ in range(11)])])
def test_a_letter_that_promises_nonsense_is_dropped(change, monkeypatch):
    monkeypatch.setattr(mail_outside, "PIECE", 1000)
    good = dict(later=[GOOD], place=PLACE, left_at=AT)
    assert parse_outside(_change(LETTERS["plain"], **good)).later == (GOOD,) and parse_outside(LETTERS["plain"]).later == ()
    with pytest.raises((ValueError, TypeError)):
        parse_outside(_change(LETTERS["plain"], **(good | change)))
    for field in good:
        with pytest.raises(ValueError):
            parse_outside(_change(LETTERS["plain"], **{k: v for k, v in good.items() if k != field}))


def test_a_file_without_a_name_that_can_be_shown_has_one(monkeypatch):
    monkeypatch.setattr(mail_outside, "PIECE", 1000)
    nameless = parse_outside(_change(LETTERS["plain"], later=[GOOD | dict(name="\u202e")], place=PLACE, left_at=AT, missing=[dict(name="\u200b", size=1)]))
    assert nameless.later[0]["name"] == nameless.missing[0][0] == "file"


def test_all_large_files_together_have_one_bound():
    def item(size):
        return dict(GOOD, size=size, pieces=[uid() for _ in range(-(-size // mail_outside.PIECE))])
    assert parse_outside(_change(LETTERS["files"], later=[item(mail_outside.LARGE)], place=PLACE, left_at=AT)).later[0]["size"] == 25_165_824
    for wrong in ([item(mail_outside.LARGE + 1)], [item(mail_outside.LARGE), item(1)]):
        with pytest.raises(ValueError):
            parse_outside(_change(LETTERS["plain"], later=wrong, place=PLACE, left_at=AT))


def test_a_piece_is_no_letter_and_a_letter_no_piece(homes, post, large, lane):  # noqa: F811
    letter = uid()
    head = json.dumps(dict(v=1, type="piece", letter=letter, file="A" * 43, piece=0)).encode()
    piece = len(head).to_bytes(4, "big") + head + b"x"
    assert parse_piece(piece, letter, "A" * 43, 0, 1) == b"x"
    with pytest.raises(ValueError):
        parse_outside(piece)
    before = len(_rows(homes, "Two"))
    post(piece)
    assert len(_rows(homes, "Two")) == before and not homes.relay.strangers
    own = uid()
    post(letter_id=own, later=[GOOD | dict(pieces=[own, uid()])], place=PLACE, left_at=AT)
    assert len(_rows(homes, "Two")) == before
