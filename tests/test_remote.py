"""Remote access: the TLS listener for paired phones, who gets in, and what they can't do.
Every address is this machine's own loopback, and every home a temporary one."""

import base64
import contextlib
import hashlib
import http.client
import json
import os
import shlex
import signal
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest

from tests.test_chat import fake_rpc_tau
from tests.test_cli import make_agent
from tests.test_databases import database
from tlon import apps, cli, gateway, registry, remote, runs, server
from tlon.chat import Chats

TOKEN = "loopback-token"
IFCONFIG = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
\tinet6 ::1 prefixlen 128
\tinet6 fe80::1%lo0 prefixlen 64 scopeid 0x1
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet6 fe80::10:abcd%en0 prefixlen 64 secured scopeid 0xb
\tinet6 2001:db8::1 prefixlen 64 autoconf secured
\tinet6 2001:db8::2 prefixlen 64 autoconf temporary
\tinet 192.168.1.20 netmask 0xffffff00 broadcast 192.168.1.255
\tinet 169.254.3.4 netmask 0xffff0000 broadcast 169.254.255.255
utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280
\tinet 100.101.102.103 --> 100.101.102.103 netmask 0xffffffff
"""


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def until(check, timeout: float = 10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if found := check():
            return found
        time.sleep(0.02)
    raise AssertionError("it didn't happen in time")


def tls(port: int, host: str = "127.0.0.1", **limits) -> ssl.SSLSocket:
    """A connection as the phone makes it: it checks the certificate itself, by its hash."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    for name, value in limits.items():
        setattr(context, name, value)
    return context.wrap_socket(socket.create_connection((host, port), timeout=10))


def send(port: int, method: str, path: str, token: str | None = None, body=None,
         headers: dict | None = None, host: str = "127.0.0.1"):
    """One request over TLS: its status, JSON and headers."""
    conn = http.client.HTTPConnection(host, port)
    conn.sock = tls(port, host)
    given = {**({"Authorization": f"Bearer {token}"} if token else {}),
             **({"Content-Type": "application/json"} if body is not None else {}),
             **(headers or {})}
    conn.request(method, path, None if body is None else json.dumps(body), given)
    answer = conn.getresponse()
    raw = answer.read()
    conn.close()
    return answer.status, (json.loads(raw) if raw else None), answer.headers


@pytest.fixture(autouse=True)
def here(monkeypatch):
    """A machine with a made-up name and addresses, and no waiting for wrong tokens."""
    monkeypatch.setattr(remote, "machine_name", lambda: "my-mac")
    monkeypatch.setattr(remote, "_local_name", lambda: "my-mac.local")
    monkeypatch.setattr(remote, "_interfaces", lambda: IFCONFIG)
    monkeypatch.setattr(gateway, "FIRST_DELAY_S", 0.0)


class Mac:
    """A running tlon serve, asked over loopback."""

    def __init__(self, chats=None):
        self.srv = server.make_server(0, TOKEN, chats)
        threading.Thread(target=self.srv.serve_forever, args=(0.05,), daemon=True).start()
        self.loopback = self.srv.server_address[1]
        self.gateway = self.srv.RequestHandlerClass.gateway
        self.port = free_port()

    def __call__(self, method, path, body=None, token=TOKEN, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.loopback, timeout=30)
        conn.request(method, f"/api/v1{path}", None if body is None else json.dumps(body),
                     {**({"Authorization": f"Bearer {token}"} if token else {}),
                      **({"Content-Type": "application/json"} if body is not None else {}),
                      **(headers or {})})
        answer = conn.getresponse()
        return answer.status, json.loads(answer.read())

    def turn_on(self) -> None:
        code, data = self("PUT", "/remote", {"on": True, "port": self.port})
        assert code == 200 and data["listening"], data

    def pair(self, name="Test phone") -> tuple[str, str]:
        """A new device's id and token."""
        code = self("POST", "/remote/pair")[1]["code"]
        status, data, _ = send(self.port, "POST", "/api/v1/pair",
                               body={"code": code, "name": name})
        assert status == 200, data
        return data["device"]["id"], data["token"]

    def close(self) -> None:
        self.gateway.close()
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.RequestHandlerClass.app_servers.stop_all()


@pytest.fixture
def mac():
    running = Mac()
    yield running
    running.close()


@pytest.fixture
def on(mac):
    mac.turn_on()
    return mac


# Off by default


def test_off_by_default_and_nothing_listens(mac):
    mac.gateway.start()
    assert mac("GET", "/remote") == (200, {
        "on": False, "port": 7443, "local": False, "phone_port": None, "phone_addresses": [],
        "listening": False, "error": None, "name": "my-mac",
        "addresses": [], "fingerprint": None, "devices": []})
    assert mac.gateway.listener is None
    assert not remote.folder().exists()  # not even a certificate
    assert mac("POST", "/remote/pair") == (409, {
        "error": "remote access is off: turn it on first", "reason": "off"})


def test_loopback_is_unchanged(on):
    _, token = on.pair()
    assert on("GET", "")[0] == 200
    assert on("GET", f"?token={TOKEN}", token=None)[0] == 200  # EventSource needs it there
    assert on("GET", "", token=token) == (401, {"error": "missing or wrong token"})
    assert on("GET", "", headers={"Origin": "https://example.com"})[0] == 200
    assert on("POST", "/pair", {"code": "x"}) == (404, {"error": "not found"})
    assert on("GET", "/agents/demo/apps/x/tunnel")[0] == 404
    assert on.srv.server_address[0] == "127.0.0.1"
    conn = http.client.HTTPConnection("127.0.0.1", on.loopback, timeout=10)
    conn.request("GET", "/api/v1", headers={"Host": "my-mac.local",
                                            "Authorization": f"Bearer {TOKEN}"})
    assert conn.getresponse().status == 403


def test_remote_routes_want_the_token_in_the_header(on):
    for method, path in (("GET", "/remote"), ("POST", "/remote/pair"), ("GET", "/remote/pair")):
        assert on(method, f"{path}?token={TOKEN}", token=None) == (
            401, {"error": "send the token in the Authorization header"})
    assert on("GET", "/remote", token=None)[0] == 401


# On, off and the port


def test_on_and_off(mac):
    mac.turn_on()
    _, token = mac.pair()
    code, data = mac("GET", "/remote")
    assert data["on"] and data["listening"] and data["port"] == mac.port
    assert data["addresses"] == ["my-mac.local", "192.168.1.20", "100.101.102.103",
                                 "2001:db8::1"]
    pin = data["fingerprint"]
    assert send(mac.port, "GET", "/api/v1", token)[0] == 200

    code, data = mac("PUT", "/remote", {"on": False})
    assert code == 200 and not data["on"] and not data["listening"]
    assert data["port"] == mac.port and len(data["devices"]) == 1  # kept for next time
    with pytest.raises(ConnectionRefusedError):
        tls(mac.port)

    code, data = mac("PUT", "/remote", {"on": True})
    assert data["port"] == mac.port and data["fingerprint"] == pin
    assert send(mac.port, "GET", "/api/v1", token)[0] == 200


@pytest.mark.parametrize("options", [{"family": socket.AF_INET6, "dualstack_ipv6": True}, {}])
def test_a_taken_port_changes_nothing(mac, options):
    with socket.create_server(("", 0), **options) as other:
        code, data = mac("PUT", "/remote", {"on": True, "port": other.getsockname()[1]})
        assert code == 409 and data["reason"] == "port"
        assert "can't listen on port" in data["error"]
    assert mac("GET", "/remote")[1]["on"] is False
    mac.turn_on()
    other_port = free_port()
    assert mac("PUT", "/remote", {"port": other_port})[1]["port"] == other_port
    with pytest.raises(ConnectionRefusedError):
        tls(mac.port)
    tls(other_port).close()


@pytest.mark.parametrize("body", [{"on": "yes"}, {"port": 0}, {"port": 70000}, {"port": True},
                                  {"port": "7443"}, {"on": True, "host": "x"},
                                  {"on": True, "local": "yes"}, {"phone_port": 0},
                                  {"phone_addresses": "a.example"}, {"phone_addresses": [5]},
                                  {"phone_addresses": ["a.example:7443"]},
                                  {"phone_addresses": ["100.101.102"]},
                                  {"phone_addresses": ["[fd00::1]"]},
                                  {"phone_addresses": ["fe80::1%en0"]},
                                  {"phone_addresses": [f"a{n}.example" for n in range(9)]}])
def test_bad_settings(mac, body):
    code, data = mac("PUT", "/remote", body)
    assert code == 400 and data["reason"] == "bad_args"
    assert mac.gateway.listener is None


def test_a_running_server_follows_the_files(mac, monkeypatch):
    """`tlon remote` writes them itself when it finds no server; another may be running."""
    monkeypatch.setattr(gateway, "TICK_S", 0.05)
    mac.gateway.start()
    remote.save_config(on=True, port=mac.port)
    until(lambda: mac.gateway.listener)
    device, token = mac.pair()
    with tls(mac.port) as stream:
        stream.sendall(f"GET /api/v1/status HTTP/1.0\r\nAuthorization: Bearer {token}\r\n"
                       .encode())  # no end yet: a stranger's still
        assert remote.Devices().remove(device)
        assert send(mac.port, "GET", "/api/v1", token)[0] == 401
    remote.save_config(local=True)
    until(lambda: mac.gateway.listener and mac.gateway.listener.local)
    remote.save_config(on=False)
    until(lambda: mac.gateway.listener is None)


def test_a_port_taken_at_the_start_is_tried_again(mac, monkeypatch):
    monkeypatch.setattr(gateway, "TICK_S", 0.05)
    monkeypatch.setattr(gateway, "RETRY_S", 0.1)
    remote.save_config(on=True, port=mac.port)
    with socket.create_server(("", mac.port), family=socket.AF_INET6, dualstack_ipv6=True):
        mac.gateway.start()
        until(lambda: mac.gateway.error)
        data = mac("GET", "/remote")[1]
        assert data["on"] and not data["listening"] and "can't listen" in data["error"]
        assert mac("POST", "/remote/pair")[0] == 409
    until(lambda: mac.gateway.listener)
    assert mac("GET", "/remote")[1]["error"] is None


# Behind a forwarder, such as `tailscale serve`


OTHERS = "100.101.102.103"  # Tailscale's, in IFCONFIG


@pytest.fixture
def forwarded(on):
    code, data = on("PUT", "/remote", {"local": True})
    assert code == 200 and data["local"] and data["listening"], data
    return on


def test_local_listens_on_this_machine_only(forwarded):
    assert forwarded.gateway.listener.server_address == ("127.0.0.1", forwarded.port)
    _, token = forwarded.pair()
    assert send(forwarded.port, "GET", "/api/v1", token)[0] == 200
    if socket.has_ipv6:
        with pytest.raises(OSError):
            tls(forwarded.port, "::1")
    data = forwarded("PUT", "/remote", {"local": False})[1]
    assert data["listening"] and not data["local"]
    assert forwarded.gateway.listener.server_address[0] in ("::", "0.0.0.0")
    assert send(forwarded.port, "GET", "/api/v1", token)[0] == 200


def paired_with(mac) -> dict:
    """What a new QR code says."""
    return parse_qs(urlparse(mac("POST", "/remote/pair")[1]["text"]).query)


def test_a_local_code_has_only_what_a_forwarder_answers(forwarded):
    text = paired_with(forwarded)
    assert text["a"] == [OTHERS] and text["p"] == [str(forwarded.port)]
    data = forwarded("PUT", "/remote", {"phone_port": 7443})[1]
    assert (data["port"], data["phone_port"], data["addresses"]) == (
        forwarded.port, 7443, [OTHERS])
    assert paired_with(forwarded)["p"] == ["7443"]


def test_your_own_addresses_and_back(on):
    given = ["my-mac.example.ts.net", "fd7a:115c:a1e0::1", "my-mac.example.ts.net"]
    data = on("PUT", "/remote", {"phone_port": 7443, "phone_addresses": given})[1]
    assert data["phone_addresses"] == data["addresses"] == given[:2]
    text = paired_with(on)
    assert text["a"] == given[:2] and text["p"] == ["7443"]
    on("PUT", "/remote", {"on": False})
    assert on("PUT", "/remote", {"on": True})[1]["addresses"] == given[:2]  # they're kept
    data = on("PUT", "/remote", {"phone_port": None, "phone_addresses": None})[1]
    assert data["phone_port"] is None and data["phone_addresses"] == []
    assert data["addresses"][0] == "my-mac.local"
    assert paired_with(on)["p"] == [str(on.port)]


def test_changing_what_phones_are_told_ends_no_connection(on):
    _, token = on.pair()
    with tls(on.port) as open_one:
        until(lambda: on.gateway._connections)
        on("PUT", "/remote", {"phone_port": 7443})
        open_one.sendall(f"GET /api/v1 HTTP/1.0\r\nAuthorization: Bearer {token}\r\n\r\n"
                         .encode())
        assert b"200" in open_one.recv(4096)


def test_no_address_means_no_code(forwarded, monkeypatch):
    monkeypatch.setattr(remote, "_interfaces", lambda: "\tinet 192.168.1.20 netmask 0x0\n")
    assert forwarded("GET", "/remote")[1]["addresses"] == []
    code, data = forwarded("POST", "/remote/pair")
    assert code == 409 and data["reason"] == "no_address" and "Tailscale" in data["error"]
    assert forwarded("GET", "/remote/pair")[1]["state"] == "none"


def test_a_port_held_on_another_address(mac, monkeypatch):
    """What `tailscale serve` does on macOS: the port is free on 127.0.0.1 alone."""
    bind = gateway.Listener.server_bind

    def held(self):
        if not self.local:
            raise OSError(gateway.errno.EADDRINUSE, "Address already in use")
        bind(self)

    monkeypatch.setattr(gateway.Listener, "server_bind", held)
    code, data = mac("PUT", "/remote", {"on": True, "port": mac.port})
    assert code == 409 and "tlon remote on --local" in data["error"]
    assert mac("PUT", "/remote", {"on": True, "port": mac.port, "local": True})[0] == 200
    _, token = mac.pair()
    code, data = mac("PUT", "/remote", {"local": False})  # and it goes on as it was
    assert code == 409 and data["reason"] == "port"
    data = mac("GET", "/remote")[1]
    assert data["local"] and data["listening"] and data["error"] is None
    assert send(mac.port, "GET", "/api/v1", token)[0] == 200


@pytest.mark.parametrize("host", ["", "127.0.0.1"])
def test_local_wants_the_port_to_itself(mac, host):
    with socket.create_server((host, 0)) as other:
        port = other.getsockname()[1]
        code, data = mac("PUT", "/remote", {"on": True, "port": port, "local": True})
        assert code == 409 and data["reason"] == "port" and "--local" not in data["error"]


def test_settings_from_before_and_odd_ones():
    file = remote._private_folder() / "config.json"
    file.write_text('{"on": true, "port": 7444}')
    assert remote.config() == {"on": True, "port": 7444, "local": False, "phone_port": None,
                               "phone_addresses": []}
    file.write_text('{"on": true, "local": "yes", "phone_port": "x", "phone_addresses": [1]}')
    assert remote.config() == {"on": True, "port": 7443, "local": True, "phone_port": None,
                               "phone_addresses": []}


def test_strangers_through_the_forwarder_lock_nobody_out(forwarded, monkeypatch):
    """Everyone has the address 127.0.0.1 there: one's failures and connections mustn't cost
    another's phone more than a stranger elsewhere could."""
    _, token = forwarded.pair()
    for _ in range(20):
        forwarded.gateway.failures.delay("127.0.0.1")
    monkeypatch.setattr(gateway, "FIRST_DELAY_S", 5)
    start = time.monotonic()
    assert send(forwarded.port, "GET", "/api/v1", token)[0] == 200
    forwarded.pair("Another phone")
    assert time.monotonic() - start < 3

    monkeypatch.setattr(gateway, "STRANGERS_EACH", 2)
    monkeypatch.setattr(gateway, "STRANGERS", 5)
    until(lambda: not forwarded.gateway._connections)
    crowd = [Fake(forwarded, "127.0.0.1") for _ in range(5)]
    assert not any(f.connection.gone.is_set() for f in crowd)  # no limit for the address...
    assert send(forwarded.port, "GET", "/api/v1", token)[0] == 200
    assert [f.connection.gone.is_set() for f in crowd] == [True] + [False] * 4  # ...but in all
    for fake in crowd:
        forwarded.gateway.left(fake)


# The certificate and TLS


def test_the_certificate_is_made_once_and_kept_private(on):
    cert, key = remote.folder() / "cert.pem", remote.folder() / "key.pem"
    before = cert.read_bytes(), key.read_bytes()
    assert remote.certificate() == (cert, key)
    assert (cert.read_bytes(), key.read_bytes()) == before
    on.pair()
    assert stat.S_IMODE(remote.folder().stat().st_mode) == 0o700
    for file in remote.folder().iterdir():
        assert stat.S_IMODE(file.stat().st_mode) & 0o077 == 0 or file.name == "lock", file
    assert not remote.folder().is_relative_to(os.environ["TLON_HOME"])
    with tls(on.port) as conn:
        der = conn.getpeercert(binary_form=True)
        assert conn.version() == "TLSv1.3"
    pin = base64.urlsafe_b64encode(hashlib.sha256(der).digest()).decode().rstrip("=")
    assert on("GET", "/remote")[1]["fingerprint"] == pin
    text = subprocess.run(["openssl", "x509", "-noout", "-text", "-in", str(cert)],
                          capture_output=True, text=True).stdout
    assert "prime256v1" in text and "CN=tlon" in text.replace(" = ", "=")
    assert "my-mac" not in text  # anyone can read it


def test_older_tls_and_plain_http_get_nothing(on):
    with pytest.raises(ssl.SSLError):
        tls(on.port, maximum_version=ssl.TLSVersion.TLSv1_2)
    with socket.create_connection(("127.0.0.1", on.port), timeout=10) as plain:
        plain.sendall(b"GET /api/v1 HTTP/1.0\r\n\r\n")
        got = b""
        with contextlib.suppress(ConnectionResetError):
            while more := plain.recv(4096):
                got += more
        assert b"HTTP" not in got and b"tlon" not in got


@pytest.mark.skipif(not socket.has_ipv6, reason="no IPv6")
def test_ipv6(on):
    _, token = on.pair()
    assert send(on.port, "GET", "/api/v1", token, host="::1")[0] == 200


def test_another_tlon_home_has_its_own_devices(monkeypatch, tmp_path):
    mine = remote.folder()
    assert mine.name.startswith("remote@") and mine.parent.name == "tlon"
    monkeypatch.setenv("TLON_HOME", str(tmp_path / "other"))
    assert remote.folder() != mine
    monkeypatch.delenv("TLON_HOME")
    assert remote.folder() == tmp_path / "user" / ".local/share/tlon/remote"


# Who gets in


def test_tokens(on):
    device, token = on.pair()
    status, data, headers = send(on.port, "GET", "/api/v1", token)
    assert status == 200 and data["name"] == "tlon"
    refused = {"error": "missing or wrong token; send it in the Authorization header",
               "reason": "token"}
    for wrong in (None, "nope", TOKEN, token[:-1], token + "x", "é"):
        assert send(on.port, "GET", "/api/v1", wrong)[:2] == (401, refused), wrong
    # Never in the URL, not even next to a good one: it would be in someone's history.
    assert send(on.port, "GET", f"/api/v1?token={token}")[:2] == (401, refused)
    assert send(on.port, "GET", f"/api/v1?token={token}", token)[:2] == (401, refused)
    # Without a token nothing says what's there, or what isn't.
    for path in ("/", "/api/v1/nope", "/api/v1/remote", "/api/v1/agents/x/apps/y/tunnel"):
        assert send(on.port, "GET", path)[:2] == (401, refused)
    assert send(on.port, "POST", "/api/v1/agents", "nope", {"name": "x"})[0] == 401
    assert on("DELETE", f"/remote/devices/{device}") == (200, {})
    assert send(on.port, "GET", "/api/v1", token)[:2] == (401, refused)
    assert on("DELETE", f"/remote/devices/{device}") == (404, {
        "error": "no paired device has that id", "reason": "unknown_device"})


def test_only_a_hash_of_the_token_is_kept(on):
    device, token = on.pair()
    assert len(base64.urlsafe_b64decode(token + "=")) == 32
    kept = remote.devices_file().read_text()
    assert token not in kept and hashlib.sha256(token.encode()).hexdigest() in kept
    listed = on("GET", "/remote")[1]["devices"]
    assert listed == [{"id": device, "name": "Test phone", "connected": False,
                       "paired_at": listed[0]["paired_at"], "last_seen": listed[0]["last_seen"]}]


def test_an_unreadable_list_of_devices_lets_nobody_in(on):
    _, token = on.pair()
    remote.devices_file().write_text("{")
    status, data, _ = send(on.port, "GET", "/api/v1", token)
    assert status == 503 and data["reason"] == "failed"
    code = on("POST", "/remote/pair")[1]["code"]
    assert send(on.port, "POST", "/api/v1/pair", body={"code": code, "name": "x"})[0] == 502
    assert remote.devices_file().read_text() == "{"  # and isn't written over


def test_web_pages_are_refused(on):
    _, token = on.pair()
    refused = {"error": "web pages can't use remote access", "reason": "origin"}
    for origin in ("https://example.com", "null", ""):
        status, data, headers = send(on.port, "GET", "/api/v1", token,
                                     headers={"Origin": origin})
        assert (status, data) == (403, refused)
        assert not [h for h in headers if h.lower().startswith("access-control")]
    assert send(on.port, "OPTIONS", "/api/v1", headers={"Origin": "x"})[0] == 403
    assert send(on.port, "OPTIONS", "/api/v1", token)[0] == 405
    code = on("POST", "/remote/pair")[1]["code"]
    assert send(on.port, "POST", "/api/v1/pair", body={"code": code, "name": "x"},
                headers={"Origin": "https://example.com"})[:2] == (403, refused)
    assert on("GET", "/remote/pair")[1]["state"] == "waiting"
    _, _, headers = send(on.port, "GET", "/api/v1", token)
    assert not [h for h in headers if h.lower().startswith("access-control")]
    assert headers["Server"].strip() == "tlon"  # and not which Python


@pytest.mark.parametrize("method, path", [
    ("GET", "/remote"), ("PUT", "/remote"), ("POST", "/remote/pair"), ("GET", "/remote/pair"),
    ("DELETE", "/remote/devices/abc"), ("GET", "/remote/anything"), ("GET", "/%72emote"),
    ("GET", "//remote/"), ("GET", "/backups/key"), ("PUT", "/backups/key"),
    ("POST", "/backups/key"), ("GET", "/backups/%6bey"),
    ("POST", "/agents/demo/data"), ("POST", "/agents/demo/data/"),
    ("POST", "/agents/demo/data/test"), ("POST", "/agents/demo/data/reader"),
    ("PUT", "/agents/demo/data/crm"), ("DELETE", "/agents/demo/data/crm"),
    ("POST", "//agents///demo//data//test//"), ("POST", "/agents/demo/%64ata/%74est"),
    ("POST", "/agents/demo/data/test?x=1"), ("POST", "/agents/demo/data;x"),
    ("PUT", "/%61gents/demo/data/crm/"), ("DELETE", "/agents/d%65mo//data/a%2Fb"),
    ("PUT", "/agents/demo/data/test"), ("DELETE", "/agents/demo/data/reader")])
def test_mac_only(on, method, path):
    _, token = on.pair()
    status, data, _ = send(on.port, method, f"/api/v1{path}", token,
                           None if method in ("GET", "DELETE") else {"on": False})
    assert (status, data) == (403, {"error": "this can only be done on the computer itself",
                                    "reason": "mac_only"})
    assert on.gateway.listener


def test_a_phone_uses_databases_even_one_called_test(on, tmp_path):
    _, token = on.pair()
    root = make_agent(tmp_path / "demo", 'name = "demo"\n')
    registry.add(root)
    for name in ("test", "reader"):
        database(root / "data" / f"{name}.db", "CREATE TABLE t (n); INSERT INTO t VALUES (7);")

    def ask(method, path, body=None):
        return send(on.port, method, f"/api/v1/agents/demo/data{path}", token, body)[:2]

    assert [d["id"] for d in ask("GET", "")[1]["databases"]] == ["reader", "test"]
    for name in ("test", "reader"):
        assert ask("GET", f"/{name}/tables")[1]["tables"][0]["name"] == "t"
        assert ask("GET", f"/{name}/rows?table=t")[1]["rows"] == [[7]]
        assert ask("POST", f"/{name}/query", {"sql": "SELECT n FROM t"})[1]["rows"] == [[7]]
        assert ask("POST", f"//{name}/query/", {"sql": "SELECT n FROM t"})[0] == 200
        # Allowed too: it gets as far as finding out that this one is a file.
        assert ask("POST", f"/{name}/check", {})[1]["reason"] == "not_remote"


def test_a_phone_marks_a_conversation_done(on, tmp_path):
    _, token = on.pair()
    registry.add(make_agent(tmp_path / "demo", 'name = "demo"\n'))
    runs.start("r1", agent="demo", harness="tau", session_id="s1", mode="chat", via="api",
               sent=True)
    runs.end("r1", 0)

    def ask(method, path, body=None):
        return send(on.port, method, f"/api/v1{path}", token, body)[:2]

    assert ask("GET", "/agents/demo/threads")[1][0]["state"] == "turn"
    status, data = ask("PATCH", "/threads/s1", {"done": True})
    assert (status, data["state"]) == (200, "done")
    assert ask("GET", "/agents/demo/threads")[1][0]["state"] == "done"
    assert ask("PATCH", "/threads/s1", {"done": False})[1]["state"] == "turn"


def test_wrong_tokens_wait_longer_each_time(monkeypatch):
    monkeypatch.setattr(gateway, "FIRST_DELAY_S", 0.25)
    failures = gateway.Failures()
    assert [failures.delay("a") for _ in range(7)] == [0.25, 0.5, 1, 2, 4, 5, 5]
    assert failures.delay("b") == 0.25
    monkeypatch.setattr(gateway, "FORGET_S", -1)
    assert failures.delay("a") == 0.25
    monkeypatch.setattr(gateway, "ADDRESSES", 10)
    for n in range(50):
        failures.delay(str(n))
    assert len(failures._found) <= 10 + 2
    assert gateway.address_of("::ffff:192.0.2.1") == "192.0.2.1"
    assert gateway.address_of("2001:db8::1") == gateway.address_of("2001:db8::ffff")


def test_a_wrong_token_waits_and_a_right_one_never(on, monkeypatch):
    _, token = on.pair()
    monkeypatch.setattr(gateway, "FIRST_DELAY_S", 0.6)
    start = time.monotonic()
    assert send(on.port, "GET", "/api/v1", "nope")[0] == 401
    assert time.monotonic() - start >= 0.6
    monkeypatch.setattr(gateway, "FIRST_DELAY_S", 5)
    waiting = tls(on.port)  # its answer is 5 s away
    waiting.sendall(b"GET /api/v1 HTTP/1.0\r\n\r\n")
    start = time.monotonic()
    assert send(on.port, "GET", "/api/v1", token)[0] == 200
    assert time.monotonic() - start < 3


# Pairing


def test_pairing_and_its_exact_json(on):
    assert send(on.port, "POST", "/api/v1/pair", body={"code": "x", "name": "x"})[:2] == (404, {
        "error": "no pairing code is active; show a new one", "reason": "not_pairing"})
    assert on("GET", "/remote/pair") == (200, {"state": "none", "expires_at": None,
                                               "device": None})
    status, shown = on("POST", "/remote/pair")
    assert status == 200 and set(shown) == {"code", "expires_at", "text"}
    pin = on("GET", "/remote")[1]["fingerprint"]
    assert shown["text"] == (f"tlon://pair?v=1&n=my-mac&p={on.port}&a=my-mac.local"
                             "&a=192.168.1.20&a=100.101.102.103&a=2001%3Adb8%3A%3A1"
                             f"&f={pin}&c={shown['code']}")
    assert on("GET", "/remote/pair") == (200, {
        "state": "waiting", "expires_at": shown["expires_at"], "device": None})

    status, data, _ = send(on.port, "POST", "/api/v1/pair",
                           body={"code": shown["code"], "name": "  Test\n phone\x07 "})
    at = data["device"]["paired_at"]
    assert (status, data) == (200, {
        "device": {"id": data["device"]["id"], "name": "Test phone", "paired_at": at,
                   "last_seen": at},
        "token": data["token"],
        "machine": {"name": "my-mac", "version": server.__version__}})
    assert on("GET", "/remote/pair") == (200, {"state": "paired", "expires_at": None,
                                               "device": data["device"]})
    assert send(on.port, "GET", "/api/v1", data["token"])[0] == 200
    # It works once.
    assert send(on.port, "POST", "/api/v1/pair",
                body={"code": shown["code"], "name": "Another"})[0] == 404
    assert len(on("GET", "/remote")[1]["devices"]) == 1


def test_the_text_escapes_what_it_holds():
    text = remote.qr_text("Kitchen & co", 7443, ["a.local", "fd00::1"], "p_-n", "c_-d")
    assert text == "tlon://pair?v=1&n=Kitchen%20%26%20co&p=7443&a=a.local&a=fd00%3A%3A1&f=p_-n&c=c_-d"
    assert parse_qs(urlparse(text).query)["a"] == ["a.local", "fd00::1"]


def test_a_code_expires(on, monkeypatch):
    monkeypatch.setattr(remote, "CODE_S", 0.2)
    code = on("POST", "/remote/pair")[1]["code"]
    until(lambda: on("GET", "/remote/pair")[1]["state"] == "expired")
    assert send(on.port, "POST", "/api/v1/pair", body={"code": code, "name": "x"})[0] == 404
    assert on("GET", "/remote")[1]["devices"] == []


def test_five_wrong_tries_end_a_code(on):
    code = on("POST", "/remote/pair")[1]["code"]
    for _ in range(5):
        assert send(on.port, "POST", "/api/v1/pair", body={"code": "wrong", "name": "x"})[:2] \
            == (403, {"error": "that pairing code isn't right", "reason": "wrong_code"})
    assert send(on.port, "POST", "/api/v1/pair", body={"code": code, "name": "x"})[0] == 404
    assert on("GET", "/remote/pair")[1]["state"] == "expired"


def test_a_code_is_cancelled_replaced_or_ended_by_off(on):
    first = on("POST", "/remote/pair")[1]["code"]
    second = on("POST", "/remote/pair")[1]["code"]
    assert send(on.port, "POST", "/api/v1/pair", body={"code": first, "name": "x"})[0] == 403
    assert on("DELETE", "/remote/pair") == (200, {})
    assert send(on.port, "POST", "/api/v1/pair", body={"code": second, "name": "x"})[0] == 404
    on("POST", "/remote/pair")
    on("PUT", "/remote", {"on": False})
    assert on("GET", "/remote/pair")[1]["state"] == "none"


def test_two_phones_cant_use_one_code(on):
    code = on("POST", "/remote/pair")[1]["code"]
    found = []
    phones = [threading.Thread(target=lambda: found.append(
        send(on.port, "POST", "/api/v1/pair", body={"code": code, "name": "x"})[0]))
        for _ in range(8)]
    for phone in phones:
        phone.start()
    for phone in phones:
        phone.join()
    assert sorted(found) == [200] + [404] * 7


@pytest.mark.parametrize("body", [{}, {"code": 5}, {"code": "x", "name": 5},
                                  {"code": "x", "name": "n" * 5000}])
def test_a_bad_pairing_request_isnt_a_try(on, body):
    on("POST", "/remote/pair")
    status, data, _ = send(on.port, "POST", "/api/v1/pair", body=body)
    assert (status, data) == (400, {"error": "send the `code` and a `name` as JSON",
                                    "reason": "bad_args"})
    assert on.gateway.pairing._tries == 0


# Strangers


def test_a_stalled_handshake_blocks_nobody(on):
    _, token = on.pair()
    stalled = [socket.create_connection(("127.0.0.1", on.port)) for _ in range(10)]
    stalled[0].sendall(b"\x16\x03\x01\x02\x00\x01")  # the start of a hello
    start = time.monotonic()
    assert send(on.port, "GET", "/api/v1", token)[0] == 200
    assert time.monotonic() - start < 3
    for sock in stalled:
        sock.close()


def ended(sock: socket.socket, timeout: float = 10) -> bool:
    sock.settimeout(timeout)
    try:
        while sock.recv(4096):
            pass
    except TimeoutError:
        return False
    except OSError:
        pass
    return True


def test_strangers_are_let_go(on, monkeypatch):
    monkeypatch.setattr(gateway, "STRANGER_S", 0.3)
    monkeypatch.setattr(gateway, "TICK_S", 0.05)
    silent = socket.create_connection(("127.0.0.1", on.port))
    slow = tls(on.port)
    slow.sendall(b"GET /api/v1 HTTP/1.1\r\nX-Slow: ")
    assert ended(silent) and ended(slow)


def test_a_new_connection_takes_the_oldest_strangers_place(on, monkeypatch):
    monkeypatch.setattr(gateway, "STRANGERS", 3)
    _, token = on.pair()
    until(lambda: not on.gateway._connections)
    held = []
    for n in range(3):
        held.append(socket.create_connection(("127.0.0.1", on.port)))
        until(lambda count=n + 1: len(on.gateway._connections) == count)
    assert send(on.port, "GET", "/api/v1", token)[0] == 200
    assert ended(held[0]) and not ended(held[2], 0.2)


def test_a_connection_counts_until_its_closed(on):
    """One that got its answer and never says goodbye still holds a thread and a socket."""
    rude = tls(on.port)
    rude.sendall(b"x\r\n\r\n")
    assert b"400" in rude.recv(4096)
    time.sleep(0.2)
    assert len(on.gateway._connections) == 1
    until(lambda: not on.gateway._connections)


class Fake:
    """Stands in for a socket, to count connections from other addresses."""

    def __init__(self, on, host):
        on.gateway.arrived(self, host)
        self.connection = on.gateway._connections[self]
        self.connection.drop = self.connection.gone.set


def test_a_crowded_ipv6_network_makes_room_at_the_crowder(on, monkeypatch):
    monkeypatch.setattr(gateway, "STRANGERS_EACH", 4)
    monkeypatch.setattr(gateway, "STRANGERS", 6)
    phone = Fake(on, "2001:db8::1")  # the oldest, and alone at its address
    crowd = [Fake(on, "2001:db8::bad") for _ in range(5)]
    assert [c.connection.gone.is_set() for c in crowd] == [True, True, False, False, False]
    elsewhere = [Fake(on, "192.0.2.1"), Fake(on, "192.0.2.2"), Fake(on, "192.0.2.3")]
    assert crowd[2].connection.gone.is_set()  # six in all: again, the one with the most
    assert not any(f.connection.gone.is_set() for f in (phone, *elsewhere))
    for fake in (phone, *crowd, *elsewhere):
        on.gateway.left(fake)


def test_endless_headers_are_cut_off(on):
    conn = tls(on.port)
    with contextlib.suppress(OSError):
        conn.sendall(b"GET /api/v1 HTTP/1.1\r\n" + (b"X-A: " + b"a" * 1000 + b"\r\n") * 90)
    conn.settimeout(10)
    got = b""
    with contextlib.suppress(OSError):
        got = conn.recv(100)
    assert got == b""


def test_a_device_has_a_limit_too(on, monkeypatch):
    monkeypatch.setattr(gateway, "DEVICE_CONNECTIONS", 0)
    _, token = on.pair()
    status, data, _ = send(on.port, "GET", "/api/v1", token)
    assert status == 429 and data["reason"] == "too_many"


# Event streams


@pytest.fixture
def chatting(tmp_path, monkeypatch):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    chats = Chats()
    running = Mac(chats)
    running.turn_on()
    yield running
    running.close()
    chats.close_all()


def events(mac, token: str, chat_id: str) -> tuple[ssl.SSLSocket, http.client.HTTPResponse]:
    sock = tls(mac.port)
    sock.sendall(f"GET /api/v1/chats/{chat_id}/events HTTP/1.1\r\nHost: x\r\n"
                 f"Authorization: Bearer {token}\r\n\r\n".encode())
    answer = http.client.HTTPResponse(sock)
    answer.begin()
    return sock, answer


def next_event(answer) -> dict:
    while line := answer.readline():
        if line.startswith(b"data: "):
            return json.loads(line[6:])
    raise AssertionError("the stream ended")


def test_events_come_as_they_happen_and_end_with_the_device(chatting):
    device, token = chatting.pair()
    other, other_token = chatting.pair("Other")
    # The same chats on both sides: opened here, followed and answered from the phone.
    chat_id = chatting("POST", "/agents/demo/chats", {})[1]["chat_id"]
    sock, answer = events(chatting, token, chat_id)
    _, theirs = events(chatting, other_token, chat_id)
    assert answer.status == 200
    assert answer.getheader("Content-Type") == "text/event-stream"
    status, _, _ = send(chatting.port, "POST", f"/api/v1/chats/{chat_id}/messages", token,
                        {"text": "hi"})
    assert status == 200
    said = []
    while (event := next_event(answer))["type"] != "busy" or event["busy"]:
        said += [step["text"] for step in event.get("steps", ())]
    assert said[-1] == "Hello!"
    listed = {d["id"]: d["connected"] for d in chatting("GET", "/remote")[1]["devices"]}
    assert listed == {device: True, other: True}

    start = time.monotonic()
    assert chatting("DELETE", f"/remote/devices/{device}")[0] == 200
    with contextlib.suppress(OSError):
        while answer.read1(4096):
            pass
    assert time.monotonic() - start < 3  # its next ping would be 15 s away
    chatting("POST", f"/chats/{chat_id}/messages", {"text": "again"})
    done = 0  # the other device's stream goes on, through both answers
    while done < 2:
        event = next_event(theirs)
        done += event["type"] == "busy" and not event["busy"]


def test_a_device_removed_by_another_process_loses_its_stream(chatting, monkeypatch):
    monkeypatch.setattr(gateway, "TICK_S", 0.05)
    device, token = chatting.pair()
    chat_id = chatting("POST", "/agents/demo/chats", {})[1]["chat_id"]
    sock, answer = events(chatting, token, chat_id)
    assert remote.Devices().remove(device)
    assert ended(sock)


def test_off_ends_streams(chatting):
    _, token = chatting.pair()
    chat_id = chatting("POST", "/agents/demo/chats", {})[1]["chat_id"]
    sock, _ = events(chatting, token, chat_id)
    chatting("PUT", "/remote", {"on": False})
    assert ended(sock)


# Server apps

APP = '''
import os, socket, threading

def talk(conn):
    """Answer each line in capitals, unasked lines first, like a WebSocket's two ways."""
    conn.sendall(b"welcome\\n")
    for line in conn.makefile("rb"):
        if line == b"big\\n":
            conn.sendall(b"x" * 3_000_000 + b"\\n")
        elif line == b"refuse\\n":
            conn.sendall(b"no\\n")
            break
        elif line == b"bye\\n":
            break
        else:
            conn.sendall(line.upper())
    conn.shutdown(socket.SHUT_WR)
    conn.close()

server = socket.create_server(("127.0.0.1", int(os.environ["PORT"])))
while True:
    threading.Thread(target=talk, args=(server.accept()[0],), daemon=True).start()
'''


@pytest.fixture
def with_app(on, tmp_path):
    root = tmp_path / "a"
    root.mkdir()
    (root / "app.py").write_text(APP)
    command = f"{shlex.quote(sys.executable)} app.py"
    (root / "agent.toml").write_text(
        f'name = "demo"\n[apps.live]\nserver = {json.dumps(command)}\n'
        f'[apps.idle]\nserver = {json.dumps(command)}\n[apps.page]\npage = "x.html"\n')
    registry.add(root, push=False)
    assert on("POST", "/agents/demo/apps/live/start", {})[1]["status"] == "running"
    return on


def tunnel(mac, token: str, early: bytes = b"") -> tuple[ssl.SSLSocket, object]:
    sock = tls(mac.port)
    sock.sendall(b"GET /api/v1/agents/demo/apps/live/tunnel HTTP/1.1\r\nHost: x\r\n"
                 b"Connection: Upgrade\r\nUpgrade: tlon-tunnel\r\n"
                 b"Authorization: Bearer " + token.encode() + b"\r\n\r\n" + early)
    stream = sock.makefile("rb")
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        head += stream.readline()
    assert head == (b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\n"
                    b"Upgrade: tlon-tunnel\r\n\r\n")
    return sock, stream


def test_a_tunnel_goes_both_ways(with_app):
    _, token = with_app.pair()
    sock, stream = tunnel(with_app, token, early=b"early\n")
    assert stream.readline() == b"welcome\n" and stream.readline() == b"EARLY\n"
    for word in (b"one\n", b"two\n"):
        sock.sendall(word)
        assert stream.readline() == word.upper()
    sock.sendall(b"big\n")
    time.sleep(0.3)  # a slow reader: it waits, and nothing is lost
    assert len(stream.readline()) == 3_000_001
    sock.sendall(b"y" * 2_000_000 + b"\n")
    assert stream.readline() == b"Y" * 2_000_000 + b"\n"
    sock.sendall(b"bye\n")
    assert stream.read() == b""


def test_a_tunnel_passes_on_an_answer_given_before_the_end(with_app):
    """An app may refuse an upload and close without reading it all."""
    _, token = with_app.pair()
    for _ in range(5):
        sock, stream = tunnel(with_app, token, early=b"refuse\n")
        with contextlib.suppress(OSError):
            sock.sendall(b"y" * 200_000)
        assert stream.readline() == b"welcome\n"
        assert stream.readline() == b"no\n"


def test_a_tunnel_ends_with_its_device_and_its_app(with_app):
    device, token = with_app.pair()
    sock, stream = tunnel(with_app, token)
    assert stream.readline() == b"welcome\n"
    with_app("DELETE", f"/remote/devices/{device}")
    assert ended(sock)
    _, token = with_app.pair()
    sock, stream = tunnel(with_app, token)
    assert stream.readline() == b"welcome\n"
    with_app("POST", "/agents/demo/apps/live/stop", {})
    assert ended(sock)


@pytest.mark.parametrize("app, headers, expected", [
    ("live", {}, (426, "upgrade")),
    ("live", {"Upgrade": "websocket"}, (426, "upgrade")),
    ("idle", {"Upgrade": "tlon-tunnel"}, (409, "not_running")),
    ("page", {"Upgrade": "tlon-tunnel"}, (400, "not_server")),
    ("nope", {"Upgrade": "tlon-tunnel"}, (404, "unknown_app")),
    ("8080", {"Upgrade": "tlon-tunnel"}, (404, "unknown_app")),
])
def test_a_tunnel_only_to_a_declared_running_app(with_app, app, headers, expected):
    _, token = with_app.pair()
    status, data, _ = send(with_app.port, "GET",
                           f"/api/v1/agents/demo/apps/{app}/tunnel?port=22", token,
                           headers={"Connection": "Upgrade", **headers})
    assert (status, data["reason"]) == expected and set(data) == {"error", "reason"}


def test_an_app_no_longer_declared_has_no_tunnel(with_app, tmp_path):
    _, token = with_app.pair()
    (tmp_path / "a" / "agent.toml").write_text('name = "demo"\n')
    status, data, _ = send(with_app.port, "GET", "/api/v1/agents/demo/apps/live/tunnel", token,
                           headers={"Connection": "Upgrade", "Upgrade": "tlon-tunnel"})
    assert (status, data["reason"]) == (404, "unknown_app")


def test_app_ports_are_only_for_running_apps(with_app):
    servers = with_app.srv.RequestHandlerClass.app_servers
    agent = server._agent("demo")
    assert servers.port(agent, "live") == servers.item(agent, "live")["port"]
    with pytest.raises(apps.Refused):
        servers.port(agent, "idle")


# Files


def test_uploads_and_downloads(with_app):
    _, token = with_app.pair()
    data = os.urandom(300_000)
    sock = tls(with_app.port)
    sock.sendall(b"POST /api/v1/agents/demo/attachments?name=a.bin HTTP/1.1\r\n"
                 b"Authorization: Bearer " + token.encode()
                 + f"\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
    answer = http.client.HTTPResponse(sock)
    answer.begin()
    saved = json.loads(answer.read())
    assert answer.status == 201
    sock = tls(with_app.port)
    sock.sendall(f"GET /api/v1/agents/demo/raw?path={saved['path']} HTTP/1.1\r\n"
                 f"Authorization: Bearer {token}\r\n\r\n".encode())
    answer = http.client.HTTPResponse(sock)
    answer.begin()
    assert answer.read() == data


# The command line, against a real `tlon serve`


@pytest.fixture
def serving(tmp_path):
    out, err = tmp_path / "serve.out", tmp_path / "serve.err"
    with out.open("w") as o, err.open("w") as e:
        proc = subprocess.Popen([sys.executable, "-m", "tlon.cli", "serve", "--port", "0"],
                                stdout=o, stderr=e)
    until(lambda: "\n" in out.read_text())
    yield err
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(20) == 0


def run(capsys, *args) -> tuple[int, str, str]:
    code = cli.main(["remote", *args])
    got = capsys.readouterr()
    return code, got.out, got.err


def test_the_commands_with_a_server_and_nothing_secret_in_its_log(serving, capsys, tmp_path):
    port = free_port()
    code, out, _ = run(capsys, "status")
    assert code == 0 and out == ("remote access is off; turn it on with `tlon remote on`\n"
                                 "0 paired devices\n")
    code, out, _ = run(capsys, "on", "--port", str(port))
    assert code == 0 and out.startswith(f"remote access is on, port {port}\n")
    shown = json.loads(run(capsys, "pair", "--json")[1])
    assert send(port, "POST", "/api/v1/pair", body={"code": "wrong", "name": "x"})[0] == 403
    status, data, _ = send(port, "POST", "/api/v1/pair",
                           body={"code": shown["code"], "name": "Test phone"})
    assert status == 200
    token = data["token"]
    assert send(port, "GET", "/api/v1/status", token)[0] == 200
    send(port, "GET", f"/api/v1?token={token}")
    with socket.create_connection(("127.0.0.1", port)) as plain:
        plain.sendall(token.encode())
    code, out, err = run(capsys, "pair")  # not a terminal: the text alone, for a QR encoder
    assert code == 0 and out.startswith("tlon://pair?v=1&") and out.count("\n") == 1
    text = out.strip()
    assert "tlon://" not in err

    code, out, _ = run(capsys, "devices")
    device = data["device"]["id"]
    assert code == 0 and device in out and "Test phone" in out and token not in out
    status_json = json.loads(run(capsys, "status", "--json")[1])
    assert status_json["serving"] and status_json["listening"]
    assert run(capsys, "remove", "nope")[0] == 1
    assert run(capsys, "remove", device)[:2] == (0, f"removed {device}: it can't connect any "
                                                    "more\n")
    assert send(port, "GET", "/api/v1/status", token)[0] == 401
    assert run(capsys, "off")[0] == 0
    with pytest.raises(ConnectionRefusedError):
        tls(port)

    # Nothing secret in what the server wrote, nor in any file of either folder.
    code = parse_qs(urlparse(text).query)["c"][0]
    secrets = [token, shown["code"], code, "tlon://pair"]
    files = [serving, *(p for root in (tmp_path / "home", tmp_path / "user")
                        for p in root.rglob("*") if p.is_file())]
    assert remote.devices_file() in files
    for file in files:
        held = file.read_text(errors="replace")
        assert not [s for s in secrets if s in held], file


@pytest.mark.parametrize("ends, code, said", [
    ("paired", 0, "paired with Test phone"), ("expired", 1, "run `tlon remote pair` for a new"),
    ("ctrl-c", 130, "cancelled")])
def test_pair_in_a_terminal_waits_for_the_phone(monkeypatch, capsys, ends, code, said):
    asked = []

    def ask(method, path, body=None):
        asked.append((method, path))
        if method == "POST":
            return {"code": "c", "expires_at": "", "text": "tlon://pair?c=c"}
        if len(asked) < 4:
            return {"state": "waiting"}
        if ends == "ctrl-c" and method == "GET":
            raise KeyboardInterrupt
        return {"state": ends, "device": {"name": "Test phone"}}

    monkeypatch.setattr(remote, "ask", ask)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
    got, out, err = run(capsys, "pair")
    assert got == code and out == "tlon://pair?c=c\n" and said in err
    assert (asked[-1] == ("DELETE", "/remote/pair")) == (ends == "ctrl-c")


def test_the_commands_without_a_server(capsys):
    port = free_port()
    code, out, _ = run(capsys, "on", "--port", str(port))
    assert code == 0 and "it starts with `tlon serve`" in out
    assert remote.config() == {"on": True, "port": port, "local": False, "phone_port": None,
                               "phone_addresses": []}
    code, out, _ = run(capsys, "status")
    assert "but nothing is listening: `tlon serve` isn't running" in out
    code, _, err = run(capsys, "pair")
    assert code == 1 and "isn't running" in err
    device, _ = remote.Devices().add("Test phone")
    assert device["id"] in run(capsys, "devices")[1]
    assert run(capsys, "remove", device["id"])[0] == 0
    assert run(capsys, "remove", device["id"])[0] == 1
    assert run(capsys, "devices")[1].startswith("no paired devices")
    assert run(capsys, "off")[0] == 0
    assert not remote.config()["on"] and remote.config()["port"] == port
    assert run(capsys, "on", "--port", "0")[0] == 1


def test_the_commands_for_tailscale(capsys, monkeypatch):
    out = run(capsys, "on", "--port", "7444", "--local", "--phone-port", "7443",
              "--phone-address", "a.example", "--phone-address", "100.64.0.1")[1]
    assert out.startswith("remote access is on, port 7444 on this machine only, 7443 for phones; ")
    assert ("\nlet phones reach it through Tailscale: tailscale serve --bg --tcp=7443 "
            "tcp://127.0.0.1:7444\n") in out
    kept = {"port": 7444, "local": True, "phone_port": 7443,
            "phone_addresses": ["a.example", "100.64.0.1"]}
    assert remote.config() == {"on": True, **kept}
    assert run(capsys, "off")[0] == 0 and remote.config() == {"on": False, **kept}
    assert "tailscale serve" in run(capsys, "on")[1]
    assert run(capsys, "on", "--phone-address", "a b")[0] == 1
    out = run(capsys, "on", "--no-local", "--phone-port", "auto", "--phone-address", "auto")[1]
    assert out.startswith("remote access is on, port 7444; ") and "tailscale" not in out
    assert remote.config() == {"on": True, "port": 7444, "local": False, "phone_port": None,
                               "phone_addresses": []}

    monkeypatch.setattr(remote, "ask", lambda *args: {
        "on": True, "port": 7443, "local": True, "phone_port": None, "listening": True,
        "addresses": [], "devices": []})
    assert run(capsys, "status")[1].startswith(
        "remote access is on, port 7443 on this machine only: no address for phones; is "
        "Tailscale running?\n")


def test_an_older_server_says_so(monkeypatch, capsys):
    srv = server.make_server(0, TOKEN)
    monkeypatch.setattr(srv.RequestHandlerClass, "_remote", lambda self, rest: self._send(
        404, {"error": "not found"}))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    file = server.info_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps({"url": f"http://127.0.0.1:{srv.server_address[1]}/api/v1",
                                "token": TOKEN, "pid": os.getpid()}))
    code, _, err = run(capsys, "status")
    assert code == 1 and "older version: restart it" in err
    srv.shutdown()
    srv.server_close()


def test_linux_addresses():
    text = ("1: lo    inet 127.0.0.1/8 scope host lo\n"
            "2: eth0    inet 192.0.2.7/24 brd 192.0.2.255 scope global eth0\n"
            "2: eth0    inet6 2001:db8::7/64 scope global dynamic\n"
            "2: eth0    inet6 2001:db8::8/64 scope global temporary dynamic\n"
            "2: eth0    inet6 fe80::1/64 scope link\n")
    assert remote._reachable(text) == ["192.0.2.7", "2001:db8::7"]
