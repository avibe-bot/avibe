"""One sealed piece on its way into the store, and what avibe.bot says about the files of a letter (contract, part F, 16 to 18).

A real TLS server stands for the store, under its own name and behind an address that says nothing. Not shown here: what the real one does with the
length and the condition that stand in an address. That was tried by hand on 12-30."""
import json
import socket
import threading
import time

import pytest

from core import mail_relay, mail_store
from core.mail_relay import Failure, NoFiles, RelayError, RelayStop
from core.mail_store import Answer
from tests.test_mail_exchange import homes as homes
from tests.test_own_backend_reached import world as world

HOST = "0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com"
ADDRESS = f"https://{HOST}/files/0b6e/{'c' * 32}/3?X-Amz-Expires=600&X-Amz-SignedHeaders=content-length%3Bhost%3Bif-none-match&X-Amz-Signature=5ec7e7"
SEALED = bytes(range(256)) * 1024  # Four blocks.


def put(address, sealed, stop):
    """The answer. What broke is in ``put.why``, and never where."""
    said = mail_store.put(address, sealed, stop)
    put.why = said.why
    assert "r2.cloudflare" not in said.why and "Signature" not in said.why
    return said.answer


def _says(monkeypatch, server, answer, *, after=len(SEALED)):
    """The store takes so many bytes, then says this and hangs up. None: it says nothing and holds the line."""
    held = []

    def talk(raw):
        try:
            with server.context.wrap_socket(raw, server_side=True) as tls:
                tls.settimeout(5)
                got = b""
                while b"\r\n\r\n" not in got or len(got.partition(b"\r\n\r\n")[2]) < after:
                    more = tls.recv(65_536)
                    if not more:
                        break
                    got += more
                server.heard.append(got)
                if answer is None:
                    held.append(tls.recv(1))
                elif answer:
                    tls.sendall(f"HTTP/1.1 {answer}\r\nContent-Length: 0\r\n\r\n".encode())
        except OSError:
            pass

    monkeypatch.setattr(server, "_answer", talk)
    return held


def test_a_piece_goes_whole_and_once_with_the_condition(world, monkeypatch):
    server = world.serve(name=HOST)
    _says(monkeypatch, server, "200 OK")
    assert put(ADDRESS, SEALED, RelayStop()) == Answer.ASK
    (said,), (head, _, body) = server.heard, server.heard[0].partition(b"\r\n\r\n")
    line, *fields = head.decode().split("\r\n")
    assert line == f"PUT {ADDRESS.partition(HOST)[2]} HTTP/1.1" and body == SEALED
    assert sorted(field.lower() for field in fields if not field.startswith("Accept-Encoding")) == sorted([
        f"host: {HOST}", f"content-length: {len(SEALED)}", "if-none-match: *", "connection: close"])


@pytest.mark.parametrize("answer, means", [("412 Precondition Failed", Answer.ASK), ("403 Forbidden", Answer.NOT_NOW), ("401 Unauthorized", Answer.NOT_NOW), ("500 Oh", Answer.UNKNOWN), ("503 Slow Down", Answer.UNKNOWN),
                                           ("307 Elsewhere\r\nLocation: https://evil.example/", Answer.UNKNOWN), ("", Answer.UNKNOWN), ("no answer at all", Answer.UNKNOWN)])
def test_only_a_clear_answer_is_one(world, monkeypatch, answer, means):
    server = world.serve(name=HOST)
    _says(monkeypatch, server, answer)
    assert put(ADDRESS, SEALED, RelayStop()) == means and len(server.heard) == 1
    assert put.why == (f"the store says {answer[:3]}" if answer[:3].isdigit() else f"broken line: {'RemoteDisconnected' if not answer else 'BadStatusLine'}")


def test_a_line_that_is_cut_before_all_is_read_says_nothing(world, monkeypatch):
    """What the real store did on a place that is taken: it answers and hangs up on somebody who still talks."""
    server = world.serve(name=HOST)
    _says(monkeypatch, server, "", after=1000)
    assert put(ADDRESS, SEALED * 40, RelayStop()) == Answer.UNKNOWN


def test_a_store_that_stands_still_is_left_in_time(world, monkeypatch):
    monkeypatch.setattr(mail_store, "_STILL", .3)
    server = world.serve(name=HOST)
    _says(monkeypatch, server, None)
    began = time.monotonic()
    assert put(ADDRESS, SEALED, RelayStop()) == Answer.UNKNOWN and time.monotonic() - began < 4


def test_who_stops_waits_for_no_store(world, monkeypatch):
    server, stop = world.serve(name=HOST), RelayStop()
    _says(monkeypatch, server, None)
    threading.Timer(.3, stop.set).start()
    began = time.monotonic()
    assert put(ADDRESS, SEALED, stop) == Answer.UNKNOWN and time.monotonic() - began < 4
    assert put(ADDRESS, SEALED, stop) == Answer.UNKNOWN and len(world.dialled) == 1


@pytest.mark.parametrize("clock, means", [("monotonic", Answer.TOO_SLOW), ("time", Answer.UNKNOWN)])
def test_a_slow_line_is_told_from_a_computer_that_slept(world, monkeypatch, clock, means):
    server, real, body = world.serve(name=HOST), getattr(time, clock), mail_store._Body
    _says(monkeypatch, server, "200 OK")

    class Later(body):
        def read(self, size=-1):
            if len(self.left) < len(SEALED):
                monkeypatch.setattr(mail_store.time, clock, lambda: real() + 3001)
            try:
                return super().read(size)
            finally:
                monkeypatch.setattr(mail_store.time, clock, real)

    monkeypatch.setattr(mail_store, "_Body", Later)
    assert put(ADDRESS, SEALED, RelayStop()) == means


def _gives(monkeypatch, server, status="200 OK", body=SEALED, *, length=None, wait=None):
    def talk(raw):
        try:
            with server.context.wrap_socket(raw, server_side=True) as tls:
                tls.settimeout(5)
                got = b""
                while b"\r\n\r\n" not in got:
                    got += tls.recv(65_536)
                server.heard.append(got)
                tls.sendall(f"HTTP/1.1 {status}\r\nContent-Length: {len(body) if length is None else length}\r\n\r\n".encode() + body)
                if wait:
                    tls.recv(1)
        except OSError:
            pass

    monkeypatch.setattr(server, "_answer", talk)


def test_a_piece_comes_whole_or_not_at_all(world, monkeypatch):
    server = world.serve(name=HOST)
    _gives(monkeypatch, server)
    assert mail_store.get(ADDRESS, len(SEALED), RelayStop()) == SEALED
    line, *fields = server.heard[0].decode().split("\r\n")
    assert line == f"GET {ADDRESS.partition(HOST)[2]} HTTP/1.1" and sorted(each for each in fields if each) == sorted([f"Host: {HOST}", "Accept-Encoding: identity", "Connection: close"])
    for length in (len(SEALED) - 1, len(SEALED) + 1, 0):
        assert mail_store.get(ADDRESS, length, RelayStop()) == (Answer.UNKNOWN, "a piece of another length")
    _gives(monkeypatch, server, length=len(SEALED) + 9)  # Cut before its end.
    assert mail_store.get(ADDRESS, len(SEALED) + 9, RelayStop()).answer == Answer.UNKNOWN


@pytest.mark.parametrize("status, means", [("403 Forbidden", Answer.NOT_NOW), ("401 Unauthorized", Answer.NOT_NOW), ("404 Not Found", Answer.UNKNOWN), ("206 Partial Content", Answer.UNKNOWN),
                                           ("302 Elsewhere\r\nLocation: https://evil.example/", Answer.UNKNOWN)])
def test_whatever_else_the_store_gives_is_no_piece(world, monkeypatch, status, means):
    server = world.serve(name=HOST)
    _gives(monkeypatch, server, status)
    assert mail_store.get(ADDRESS, len(SEALED), RelayStop()) == (means, f"the store says {status[:3]}") and len(server.heard) == 1


def test_a_store_that_never_ends_is_left_in_time(world, monkeypatch):
    monkeypatch.setattr(mail_store, "_STILL", .3)
    server = world.serve(name=HOST)
    _gives(monkeypatch, server, length=10 * len(SEALED), wait=True)
    began = time.monotonic()
    assert mail_store.get(ADDRESS, 10 * len(SEALED), RelayStop()).answer == Answer.UNKNOWN and time.monotonic() - began < 4


def test_a_line_that_crawls_is_left_by_who_has_no_patience_and_comes_to_its_end_for_who_has(world, monkeypatch):
    server = world.serve(name=HOST)

    def talk(raw):
        try:
            with server.context.wrap_socket(raw, server_side=True) as tls:
                while b"\r\n\r\n" not in tls.recv(65_536):
                    pass
                tls.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {len(SEALED)}\r\n\r\n".encode() + SEALED[:-20])
                for n in range(20):  # Something comes all the time, so it never stands still.
                    time.sleep(.05)
                    tls.sendall(SEALED[-20 + n:][:1])
        except OSError:
            pass

    monkeypatch.setattr(server, "_answer", talk)
    began = time.monotonic()
    assert mail_store.get(ADDRESS, len(SEALED), RelayStop(), patience=.2) == (Answer.TOO_SLOW, "a line that crawls") and time.monotonic() - began < .9
    assert mail_store.get(ADDRESS, len(SEALED), RelayStop()) == SEALED == mail_store.get(ADDRESS, len(SEALED), RelayStop(), patience=30)


@pytest.mark.parametrize("address", [
    ADDRESS.replace("https", "http"), ADDRESS.replace(HOST, HOST + ":8443"), ADDRESS.replace(HOST, "x@" + HOST), ADDRESS.replace(HOST, "evil.example"),
    ADDRESS.replace(HOST, HOST + ".evil.example"), ADDRESS.replace(HOST, "harbor.avibe.bot"), ADDRESS.replace(HOST, HOST[1:]), ADDRESS.replace("/3?", "/3 HTTP/1.1\r\nX: y\r\n?"),
    ADDRESS + "#x", ADDRESS + "\n", ADDRESS.partition("?")[0], ADDRESS + "a" * 2048, ""])
def test_no_other_address_is_dialled(world, address):
    world.serve(name=HOST)
    assert put(address, SEALED, RelayStop()) == Answer.NO_WAY and not world.dialled


@pytest.mark.parametrize("more", [dict(trusted=False), dict(name="another.example"), dict(name="avibe.bot")])
@pytest.mark.parametrize("proxy", [None, "http://127.0.0.1:7890"])
def test_whoever_is_not_the_store_gets_not_a_byte(world, more, proxy):
    server = world.serve(("127.0.0.1",), **dict(dict(name=HOST), **more))
    world.proxies = {"all": proxy} if proxy else {}
    assert put(ADDRESS, SEALED, RelayStop()) == Answer.UNKNOWN and not server.heard and put.why.startswith("no line: ")


@pytest.mark.parametrize("proxy", ["http://127.0.0.1:7890", "socks5://127.0.0.1:7890"])
@pytest.mark.parametrize("host", [HOST, "files.avibe.bot"])
def test_a_proxy_is_given_the_name(world, monkeypatch, proxy, host):
    from vibe import remote_access

    server = world.serve(name=host)
    world.proxies = {"all": proxy}
    monkeypatch.setattr(remote_access, "_resolve_pairing_backend_addresses", lambda *a: pytest.fail("resolved here"))
    assert put(ADDRESS.replace(HOST, host), SEALED, RelayStop()) == Answer.ASK
    assert server.asked == [host + ":443"] and server.heard[0].endswith(SEALED)


def test_no_address_stands_in_a_log_or_an_error(world, monkeypatch, caplog):
    caplog.set_level(0)
    world.serve(name=HOST)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(OSError(ADDRESS)))
    assert put(ADDRESS, SEALED, RelayStop()) == Answer.UNKNOWN
    assert "Signature" not in caplog.text and "r2.cloudflare" not in caplog.text


# What avibe.bot says.

PLACE, OTHER = "a" * 32, "b" * 32


@pytest.fixture
def relay(homes):  # noqa: F811
    from tests.mail_relay_double import uid

    homes.tick("One"), homes.tick("Two")
    made = mail_relay.Relay(("https://backend.test", "One", homes.relay.devices["One"]), lambda: None)
    made.server, made.number = homes.relay, uid()
    return made


def _answers(relay, action, status, body):
    relay.server.override[action] = status, body


def test_places_addresses_and_the_word_that_all_is_there(relay):
    peer, (key, number) = relay.server.keys["Two"], ("k" * 43, relay.number)
    _answers(relay, "files/begin", 200, {"places": [PLACE, OTHER]})
    assert relay.begin_files(key, peer, number, [65_584, 16_842_800]) == [PLACE, OTHER]
    _answers(relay, "files/put", 200, {"pieces": [{"piece": 2, "there": True}, {"piece": 0, "url": ADDRESS}]})
    assert relay.put_files(key, PLACE, [2, 0]) == {2: None, 0: ADDRESS}
    _answers(relay, "files/whole", 200, {"whole": True})
    _answers(relay, "files/drop", 200, {"dropped": True})
    assert relay.whole_files(key, number) is relay.drop_files(key, number) is None


@pytest.mark.parametrize("status, body, word, more", [
    (404, {"error": "no_mailbox"}, "no_mailbox", {}), (409, {"error": "takes_no_files"}, "takes_no_files", {}), (409, {"error": "key_changed"}, "key_changed", {}),
    (409, {"error": "receiver_full"}, "receiver_full", {}), (429, {"error": "day_full"}, "day_full", dict(retry_after=73)),
    (409, {"error": "files_missing", "missing": [[0, 3], [7, 0]]}, "files_missing", dict(missing=((0, 3), (7, 0))))])
def test_a_clear_no_is_told_by_its_word(relay, status, body, word, more):
    _answers(relay, "files/whole", status, body)
    with pytest.raises(NoFiles) as no:
        relay.whole_files("k" * 43, relay.number)
    assert no.value.word == word and all(getattr(no.value, name) == value for name, value in more.items())


@pytest.mark.parametrize("status, body, code", [
    (404, {"error": "not_found"}, Failure.ABSENT), (404, b"<html>", Failure.ABSENT), (429, {"error": "rate_limited"}, Failure.LIMIT), (503, {"error": "unavailable"}, Failure.UNAVAILABLE),
    (409, {"error": "rebind_required"}, Failure.REBIND), (409, {"error": "a word of tomorrow"}, Failure.PROTOCOL), (409, {"error": "files_missing"}, Failure.PROTOCOL),
    (409, {"error": "files_missing", "missing": [[0, -1]]}, Failure.PROTOCOL), (404, {"error": "day_full"}, Failure.ABSENT), (200, {"whole": 1}, Failure.PROTOCOL)])
def test_everything_else_is_no_word_about_the_files(relay, status, body, code):
    _answers(relay, "files/whole", status, body)
    with pytest.raises(RelayError) as no:
        relay.whole_files("k" * 43, relay.number)
    assert no.value.code == code


@pytest.mark.parametrize("action, body", [
    ("files/begin", {"places": [PLACE]}), ("files/begin", {"places": [PLACE, PLACE]}), ("files/begin", {"places": [PLACE, "../x"]}), ("files/begin", {"places": [PLACE, None]}),
    ("files/put", {"pieces": [{"piece": 0, "url": ADDRESS}]}), ("files/put", {"pieces": [{"piece": 1, "there": True}, {"piece": 0, "there": True}]}),
    ("files/put", {"pieces": [{"piece": 0, "there": False}, {"piece": 1, "there": True}]}), ("files/put", {"pieces": [{"piece": 0, "url": 7}, {"piece": 1, "there": True}]}),
    ("files/put", {"pieces": [{"piece": 0, "url": ADDRESS, "there": True}, {"piece": 1, "there": True}]}), ("files/put", {"pieces": "ab"})])
def test_an_answer_to_something_else_is_none(relay, action, body):
    _answers(relay, action, 200, body)
    with pytest.raises(RelayError) as no:
        relay.begin_files("k" * 43, relay.server.keys["Two"], relay.number, [65_584, 65_584]) if action == "files/begin" else relay.put_files("k" * 43, PLACE, [0, 1])
    assert no.value.code == Failure.PROTOCOL


def test_only_who_can_take_files_says_so_and_hears_it(relay, monkeypatch):
    heads, entry = [], dict(instance_id="Two", label="two", **{name: getattr(relay.server.keys["Two"], name) for name in ("seal_key", "sign_key", "key_id")})
    monkeypatch.setattr(relay.server, "dispatch", lambda name, action, body: (200, dict(entry, **({"can": ["tomorrow", "files"]} if heads[-1] else {}))))
    from tests import mail_relay_double as double

    real = double.Connection.request
    monkeypatch.setattr(double.Connection, "request", lambda self, method, path, data, headers: (heads.append(headers.pop("X-Avibe-Mail-Can", None)), real(self, method, path, data, headers))[1])
    assert relay.lookup_files(instance_id="Two") == (relay.server.keys["Two"], False) and heads == [None]
    relay.takes_files = True
    assert relay.lookup_files(instance_id="Two") == (relay.server.keys["Two"], True) and heads[-1] == "files"
    assert relay.lookup_entry(instance_id="Two") == (relay.server.keys["Two"], None)
    for wrong in ("files", [1], ["x"] * 17):
        monkeypatch.setattr(relay.server, "dispatch", lambda name, action, body: (200, dict(entry, can=wrong)))
        with pytest.raises(RelayError):
            relay.lookup_files(instance_id="Two")


def test_the_addresses_to_fetch_by_and_the_word_that_it_is_here(relay):
    _answers(relay, "files/get", 200, {"pieces": [{"piece": 3, "url": ADDRESS}]})
    assert relay.get_files("k" * 43, "Two", relay.number, 0, [3]) == {3: ADDRESS}
    _answers(relay, "files/done", 200, {"done": True})
    assert relay.done_files("k" * 43, "Two", relay.number, 0) is None
    _answers(relay, "files/get", 404, {"error": "gone"})
    with pytest.raises(NoFiles, match="gone"):
        relay.get_files("k" * 43, "Two", relay.number, 0, [3])
    for wrong in ([{"piece": 2, "url": ADDRESS}], [{"piece": 3, "there": True}], []):
        _answers(relay, "files/get", 200, {"pieces": wrong})
        with pytest.raises(RelayError):
            relay.get_files("k" * 43, "Two", relay.number, 0, [3])


def test_the_longest_letter_fits_into_the_call(relay):
    _answers(relay, "files/begin", 200, {"places": [f"{n:032x}" for n in range(100)]})
    assert len(relay.begin_files("k" * 43, relay.server.keys["Two"], relay.number, [2_014_400_000] * 100)) == 100
    assert len(json.dumps([2_014_400_000] * 100)) < 4096


def test_a_piece_on_a_slow_line_gives_a_sign_of_life_and_a_sign_breaks_nothing(monkeypatch):
    now, told = [0.0], []
    monkeypatch.setattr(mail_store.time, "monotonic", lambda: now[0])

    def tell():
        told.append(now[0])
        raise OSError("the disk is full")

    body = mail_store._Body(b"x" * 10 * mail_store._BLOCK, mail_store._Clock(), mail_store.signs(tell))
    while body.read():
        now[0] += 25
    assert told == [75.0, 150.0, 225.0]
