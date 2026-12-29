"""avibe.bot behind a VPN that answers every name with an address of its own (Clash, Surge: 198.18.x.x), and behind a proxy.

A real TLS server stands for it. For this one host the address decides nothing and the certificate everything, so the counter-examples matter most:
whoever cannot show the certificate of this very name gets not a single byte of a request."""
import datetime
import ipaddress
import logging
import re
import socket
import ssl
import threading
import time
from types import SimpleNamespace

import certifi
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from core import mail_exchange, mail_relay
from core.mail_exchange import State
from tests.test_mail_exchange import _round_trip, homes as homes
from vibe import account_session_revoke, binding_health, binding_unbind, browser_account_transport, personal_claim_client, remote_access

NORMALIZE, SECRET = remote_access._normalize_pairing_backend_url, "device-secret-that-must-not-leak"
FAKE = ("198.18.0.23",), ("198.18.0.23", "fdfe:dcba:9876::17"), ("fdfe:dcba:9876::17",), ("127.0.0.1",), ("10.0.0.5",)


class Server:
    """Whatever is dialled ends here. ``heard``: what came after a handshake that the other side was content with."""

    def __init__(self, tmp_path, name="avibe.bot", trusted=True, silent=False):
        self.silent = silent
        key, subject, now = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]), datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
        pem = cert.public_bytes(serialization.Encoding.PEM)
        (tmp_path / "server.pem").write_bytes(pem + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        self.bundle = tmp_path / "trusted.pem"
        self.bundle.write_bytes(pem) if trusted else self.bundle.write_text(certifi.contents())
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(tmp_path / "server.pem")
        self.heard, self.asked, self.refused = [], [], 0
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                raw, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(raw,), daemon=True).start()

    def _answer(self, raw):
        raw.settimeout(5)
        try:
            first = raw.recv(1, socket.MSG_PEEK)
            if first == b"\x05":  # SOCKS 5: no sign-in, then where to. Only names are asked for.
                raw.recv(2 + raw.recv(2, socket.MSG_PEEK)[1])
                raw.sendall(b"\x05\x00")
                kind = raw.recv(5)
                assert kind[3] == 3
                self.asked.append(raw.recv(kind[4]).decode() + ":" + str(int.from_bytes(raw.recv(2), "big")))
                raw.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x01")
            elif first == b"C":
                head = b""
                while not head.endswith(b"\r\n\r\n"):
                    head += raw.recv(1)
                self.asked.append(head.split()[1].decode())
                raw.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            with self.context.wrap_socket(raw, server_side=True) as tls:
                head = b""
                while b"\r\n\r\n" not in head and (more := tls.recv(4096)):
                    head += more
                # To the end: whoever closes on words he has not read breaks the connection.
                asked = re.search(rb"content-length: (\d+)", head, re.I)
                while asked and len(head.partition(b"\r\n\r\n")[2]) < int(asked[1]) and (more := tls.recv(4096)):
                    head += more
                self.heard.append(head)
                if self.silent:
                    return
                tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
        except (OSError, ssl.SSLError):
            self.refused += 1


@pytest.fixture
def world(monkeypatch, tmp_path):
    """The addresses are made up; the sockets, the handshake and every caller's own code are real."""
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("requests.utils.get_environ_proxies", lambda url, no_proxy=None: dict(made.proxies))
    monkeypatch.setattr("vibe.system_secrets.resolve_remote_access", lambda config: (config.remote_access.vibe_cloud, SimpleNamespace(error=None, state="ready")))
    monkeypatch.setattr(binding_unbind, "valid_operation", lambda operation: True)
    made, connect = SimpleNamespace(proxies={}, dialled=[], servers=[]), socket.create_connection

    def serve(addresses=("198.18.0.23",), **more):
        server = Server(tmp_path, **more)
        made.servers.append(server)
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(server.bundle))
        monkeypatch.setattr(remote_access, "_resolve_pairing_backend_addresses", lambda host, port: tuple(map(ipaddress.ip_address, addresses)))

        def dial(address, *args, **kwargs):
            made.dialled.append(address[0])
            return connect(("127.0.0.1", server.port), *args, **kwargs)

        monkeypatch.setattr(socket, "create_connection", dial)
        return server

    made.serve = serve
    yield made
    for server in made.servers:
        server.listener.close()


def _config(url="https://avibe.bot"):
    cloud = SimpleNamespace(backend_url=url, instance_id="inst_1", instance_secret=SECRET, runtime_credentials=lambda: (url, "inst_1", SECRET))
    return SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=cloud))


def _letters(url="https://avibe.bot"):
    try:
        mail_relay.Relay((url, "inst_1", SECRET), lambda: None).get()
    except mail_relay.RelayError as exc:
        return exc


def _claim(url="https://avibe.bot"):
    personal_claim_client.ClaimsClient(url)._post("/start", {})


#: Everybody who dials through the one function, and what it says today when it may not: only the first pairing named a reason.
CALLERS = {
    "letters": (_letters, "/mail/key"),  # Silent, and its page said 「正在登记」 for ever.
    "a sign-out at avibe.bot": (lambda url="https://avibe.bot": account_session_revoke.dispatch((url, "inst_1", SECRET), "asr1_" + "r" * 43), "/account-sessions/revoke"),  # Silent.
    "whether it is still paired": (lambda url="https://avibe.bot": binding_health.read_revision(_config(url)), "/authorization-revision"),
    "the sign-in of a browser": (lambda url="https://avibe.bot": browser_account_transport.request(_config(url), "GET", "browser-channel-key"), "/browser-channel-key"),
    "to unbind": (lambda url="https://avibe.bot": binding_unbind.send_original(_config(url), "o" * 43, accepted=False), "/paired-instance/unbind"),
    "a personal claim": (_claim, "/api/v1/claims/start"),
    "the first pairing": (lambda url="https://avibe.bot": remote_access._json_request(url + "/api/v1/pairing/redeem", {"key": SECRET}, connection_target=NORMALIZE(url)[0]), "/pairing/redeem"),
}


def _call(who, *args):
    try:
        return CALLERS[who][0](*args)
    except Exception as exc:  # The answer `{}` is not what they hope for. That it was asked for is the point.
        return exc


@pytest.mark.parametrize("addresses", FAKE, ids=lambda found: "+".join(found))
@pytest.mark.parametrize("who", CALLERS)
def test_everybody_reaches_it_whatever_address_the_name_has(world, who, addresses):
    server = world.serve(addresses)
    _call(who)
    assert len(server.heard) == 1 and CALLERS[who][1].encode() in server.heard[0].split(b"\r\n")[0] and world.dialled == [addresses[0]]


@pytest.mark.parametrize("who", CALLERS)
def test_what_was_heard_is_never_said_again_at_the_next_address(world, who):
    """Its answer is lost, so it may have been done: a pairing key is used up by the first time, and the second would be told that it is invalid."""
    server = world.serve(FAKE[1], silent=True)
    _call(who)
    assert len(server.heard) == 1 and world.dialled == [FAKE[1][0]]


@pytest.mark.parametrize("proxy", ["http://127.0.0.1:7890", "socks5://127.0.0.1:7890", "socks5h://127.0.0.1"])
@pytest.mark.parametrize("who", CALLERS)
def test_a_proxy_is_given_the_name_and_nothing_is_resolved_here(world, who, proxy, monkeypatch):
    server = world.serve()
    world.proxies = {"all": proxy}
    monkeypatch.setattr(remote_access, "_resolve_pairing_backend_addresses", lambda *a: pytest.fail("resolved here"))
    monkeypatch.setattr(socket, "getaddrinfo", _only_local(socket.getaddrinfo))
    _call(who)
    assert server.asked == ["avibe.bot:443"] and len(server.heard) == 1


def _only_local(real):
    def look(host, *args, **kwargs):
        assert host in ("127.0.0.1", "localhost"), host
        return real(host, *args, **kwargs)
    return look


@pytest.mark.parametrize("proxy", [None, "http://127.0.0.1:7890", "socks5://127.0.0.1:7890"])
@pytest.mark.parametrize("more", [dict(trusted=False), dict(name="another.example")], ids=["signed by nobody we know", "good, but of another name"])
@pytest.mark.parametrize("who", CALLERS)
def test_whoever_is_not_avibe_bot_gets_not_a_byte(world, who, more, proxy):
    server = world.serve(("127.0.0.1",), **more)
    world.proxies = {"all": proxy} if proxy else {}
    _call(who)
    end = time.monotonic() + 2
    while not server.refused and time.monotonic() < end:
        time.sleep(.01)
    assert server.refused and not server.heard


@pytest.mark.parametrize("url", ["https://backend.example", "https://avibe.bot.evil.example", "https://www.avibe.bot", "https://avibe.bot:8443"])
@pytest.mark.parametrize("addresses", FAKE, ids=lambda found: "+".join(found))
def test_any_other_backend_is_still_dialled_at_public_addresses_only(world, url, addresses):
    server = world.serve(addresses)
    assert NORMALIZE(url) == (None, "pairing_backend_url_not_allowed")
    for who in CALLERS:
        if who != "the first pairing":
            _call(who, url)
    assert not server.heard and not world.dialled


def test_an_address_typed_in_is_no_name_of_ours():
    for url in ("https://198.18.0.23", "https://127.0.0.1", "http://avibe.bot"):
        assert NORMALIZE(url)[0] is None


@pytest.mark.parametrize("trouble, why", [
    (dict(trusted=False), "the certificate is not avibe.bot's"), (dict(addresses=()), "pairing_backend_unresolvable"), ("ftp://127.0.0.1:1", "unsupported_https_proxy_scheme"),
    ("socks5://127.0.0.1:1", "socks_proxy_unavailable")])
def test_why_it_was_not_reached_is_said_in_a_few_words(world, trouble, why, monkeypatch):
    world.serve(**(trouble if isinstance(trouble, dict) else {}))
    if isinstance(trouble, str):
        world.proxies = {"all": trouble}
        monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(ConnectionRefusedError()))
    no = _letters()
    assert no.code == mail_relay.Failure.NETWORK and no.why == why


def test_letters_go_both_ways_where_every_name_is_made_up(homes, monkeypatch):
    """The whole of it, with the real look at the address: registered, sent, fetched, answered. And without the exception for our own host, as in
    rc41: nothing goes, and now one line says why."""
    monkeypatch.setattr(remote_access, "_normalize_pairing_backend_url", NORMALIZE)
    monkeypatch.setattr(remote_access, "_resolve_pairing_backend_addresses", lambda host, port: (ipaddress.ip_address("198.18.0.23"),))
    monkeypatch.setattr(remote_access, "_OWN_BACKEND_HOSTS", {"backend.test"})
    _round_trip(homes)


def test_a_mailbox_that_cannot_be_registered_says_once_why(homes, monkeypatch, caplog):
    monkeypatch.setattr(remote_access, "_normalize_pairing_backend_url", NORMALIZE)
    monkeypatch.setattr(remote_access, "_resolve_pairing_backend_addresses", lambda host, port: (ipaddress.ip_address("198.18.0.23"),))
    caplog.set_level(logging.INFO, logger=mail_exchange.__name__)
    for _ in range(3):
        assert homes.tick("One") == State.RETRY
        homes.relay.advance(1000)
    said = [line for line in caplog.messages if line.startswith("Mail exchange waits")]
    assert said == ["Mail exchange waits: retrying (pairing_backend_url_not_allowed)"] and not homes.relay.calls
    monkeypatch.setattr(remote_access, "_OWN_BACKEND_HOSTS", {"backend.test"})
    assert homes.tick("One") == State.READY


def test_a_registered_mailbox_that_loses_its_way_says_so_once_too(homes, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=mail_exchange.__name__)
    assert homes.tick("One") == State.READY
    said = lambda: [line for line in caplog.messages if line.startswith("Mail exchange waits")]
    dial = mail_relay._dial
    monkeypatch.setattr(mail_relay, "_dial", lambda *a: (_ for _ in ()).throw(mail_relay.RelayError(mail_relay.Failure.NETWORK, why="ConnectionRefusedError")))
    for _ in range(4):
        homes.relay.advance(100)
        homes.tick("One")
    assert said() == ["Mail exchange waits: retrying (ConnectionRefusedError)"]
    monkeypatch.setattr(mail_relay, "_dial", dial)
    homes.relay.advance(3000)
    assert homes.tick("One") == State.READY and len(said()) == 1
