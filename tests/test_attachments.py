import http.client
import io
import json
import os
import socket
import subprocess
import threading
from datetime import date

import pytest

from tests.test_chat import TOKEN, fake_rpc_tau
from tests.test_cli import make_agent
from tlon import attachments, cli, folders, registry, server
from tlon.chat import Chats

DAY = date.today().isoformat()


@pytest.mark.parametrize("given, safe", [
    ("chart.png", "chart.png"),
    ("../../etc/passwd", "passwd"),
    ("..\\..\\boot.ini", "boot.ini"),
    ("/abs/path/x.txt", "x.txt"),
    ("..", "file"),
    (".", "file"),
    ("", "file"),
    (".env", "env"),
    ("...hidden.md", "hidden.md"),
    ("a\nb\x00c.txt", "a_b_c.txt"),
    ('what?:*"<>|.pdf', "what_______.pdf"),
    ("  spaced name .md ", "spaced name.md"),
    ("café.png", "café.png"),
])
def test_safe_names(given, safe):
    assert attachments.safe_name(given) == safe


def test_long_names_keep_their_suffix():
    name = attachments.safe_name("x" * 400 + ".png")
    assert name.endswith(".png") and len(name.encode()) <= attachments.MAX_NAME
    assert len(attachments.safe_name("é" * 300).encode()) <= attachments.MAX_NAME


def test_save_dedupes_and_ignores_itself_in_git(tmp_path):
    root = tmp_path / "agent"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    day = date(2026, 12, 4)
    first = attachments.save(root, "chart.png", io.BytesIO(b"png!"), 4, day=day)
    assert first == {"path": "attachments/2026-12-04/chart.png", "name": "chart.png", "size": 4,
                     "mime": "image/png", "kind": "image"}
    second = attachments.save(root, "chart.png", io.BytesIO(b"again"), 5, day=day)
    third = attachments.save(root, "sub/chart.png", io.BytesIO(b""), 0, day=day)
    assert second["path"] == "attachments/2026-12-04/chart-2.png" and second["size"] == 5
    assert third["path"] == "attachments/2026-12-04/chart-3.png" and third["size"] == 0
    assert (root / "attachments/2026-12-04/chart.png").read_bytes() == b"png!"
    notes = attachments.save(root, "notes", io.BytesIO(b"x"), 1, day=day)
    assert notes["mime"] == "application/octet-stream" and notes["kind"] == "file"
    git = subprocess.run(["git", "-C", str(root), "status", "--porcelain"], capture_output=True,
                         text=True, check=True)
    assert git.stdout == ""  # uploads aren't uncommitted files


def test_save_limits_and_incomplete_uploads(tmp_path):
    with pytest.raises(attachments.TooLarge):
        attachments.save(tmp_path, "big.bin", io.BytesIO(b"x" * 11), 11, limit=10)
    with pytest.raises(attachments.Incomplete):
        attachments.save(tmp_path, "cut.bin", io.BytesIO(b"abc"), 10)
    assert list((tmp_path / "attachments" / DAY).iterdir()) == []  # nothing half-written


def test_concurrent_saves_on_a_fresh_folder(tmp_path):
    # Several files dropped at once on an agent's first upload all make attachments/.
    for trial in range(30):
        root = tmp_path / f"agent{trial}"
        root.mkdir()
        start = threading.Barrier(4)
        results, errors = [], []

        def one(n, root=root, start=start, results=results, errors=errors):
            start.wait()
            try:
                results.append(attachments.save(root, f"f{n}.txt", io.BytesIO(b"x"), 1))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=one, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == [] and len(results) == 4
        assert (root / "attachments/.gitignore").read_text() == attachments.GITIGNORE


def test_save_adds_a_missing_gitignore_and_keeps_one_there(tmp_path):
    root = tmp_path / "agent"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "attachments").mkdir()  # made by the agent or the user, without .gitignore
    attachments.save(root, "a.txt", io.BytesIO(b"a"), 1)
    assert (root / "attachments/.gitignore").read_text() == attachments.GITIGNORE
    git = subprocess.run(["git", "-C", str(root), "status", "--porcelain"], capture_output=True,
                         text=True, check=True)
    assert git.stdout == ""
    (root / "attachments/.gitignore").write_text("mine\n*\n")
    attachments.save(root, "b.txt", io.BytesIO(b"b"), 1)
    assert (root / "attachments/.gitignore").read_text() == "mine\n*\n"  # never clobbered


def test_copy_stops_at_the_announced_size():
    out = io.BytesIO()
    assert attachments.copy(io.BytesIO(b"abcdef"), out, 4) == 4 and out.getvalue() == b"abcd"
    out = io.BytesIO()
    assert attachments.copy(io.BytesIO(b"ab"), out, 4) == 2 and out.getvalue() == b"ab"


def test_save_refuses_an_attachments_link_out_of_the_folder(tmp_path):
    root, elsewhere = tmp_path / "agent", tmp_path / "elsewhere"
    root.mkdir()
    elsewhere.mkdir()
    (root / "attachments").symlink_to(elsewhere)
    with pytest.raises(attachments.Outside):
        attachments.save(root, "a.txt", io.BytesIO(b"a"), 1)
    assert list(elsewhere.iterdir()) == []


def test_resolve_stays_in_the_folder(tmp_path):
    root = tmp_path / "agent"
    (root / "notes").mkdir(parents=True)
    (root / "notes" / "a.md").write_text("a")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]")
    (root / "sub" / ".git").mkdir(parents=True)  # a nested repository
    (root / "sub" / ".git" / "HEAD").write_text("ref: refs/heads/main")
    (tmp_path / "secret.txt").write_text("no")
    (root / "link.txt").symlink_to(tmp_path / "secret.txt")
    assert attachments.resolve(root, "notes/a.md") == (root / "notes/a.md").resolve()
    assert attachments.resolve(root, str(root / "notes/a.md")) == (root / "notes/a.md").resolve()
    for bad in ["../secret.txt", "notes/../../secret.txt", str(tmp_path / "secret.txt"),
                "link.txt", ".git/config", ".GIT/config", "sub/.Git/HEAD", "/etc/passwd"]:
        with pytest.raises(attachments.Outside):
            attachments.resolve(root, bad)
    # `~` is a name, not the home folder.
    for missing in ["", "nope.md", "notes", "a\x00b", "~/secret.txt", "~nosuchuser/x"]:
        with pytest.raises(FileNotFoundError):
            attachments.resolve(root, missing)


# Through the API


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    chats = Chats()
    srv = server.make_server(0, TOKEN, chats, max_upload=1000)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def call(method, path, body=None, headers=None, raw=False):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        sent = {"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {TOKEN}", **(headers or {})}
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=sent)
        res = conn.getresponse()
        data = res.read()
        conn.close()
        if raw:
            return res.status, data, res
        return res.status, json.loads(data) if data else None

    call.port = port
    yield call
    srv.shutdown()
    srv.server_close()
    chats.close_all()


def upload(api, name, data, agent="demo"):
    return api("POST", f"/api/v1/agents/{agent}/attachments?name={name}", data,
               {"Content-Type": "application/octet-stream"})


def test_upload_and_fetch(tmp_path, api):
    root = make_agent(tmp_path / "a")
    registry.add(root)
    assert api("GET", "/api/v1")[1]["max_upload_bytes"] == 1000

    code, data = upload(api, "chart%20one.png", b"\x89PNG")
    assert code == 201 and data == {"path": f"attachments/{DAY}/chart one.png",
                                    "name": "chart one.png", "size": 4, "mime": "image/png",
                                    "kind": "image"}
    assert upload(api, "chart%20one.png", b"x")[1]["path"] == f"attachments/{DAY}/chart one-2.png"
    # A name can't climb out: only its last part is kept.
    code, data = upload(api, "..%2F..%2F..%2Fescape.txt", b"x")
    assert code == 201 and data["path"] == f"attachments/{DAY}/escape.txt"
    assert not (tmp_path / "escape.txt").exists()

    code, body, res = api("GET", f"/api/v1/agents/demo/raw?path=attachments/{DAY}/chart%20one.png",
                          raw=True)
    assert code == 200 and body == b"\x89PNG"
    assert res.getheader("Content-Type") == "image/png"
    assert res.getheader("X-Content-Type-Options") == "nosniff"
    # <img src> can't send headers: the token works in the query too.
    conn = http.client.HTTPConnection("127.0.0.1", api.port, timeout=10)
    conn.request("GET", f"/api/v1/agents/demo/raw?path=MISSION.md&token={TOKEN}",
                 headers={"Host": f"127.0.0.1:{api.port}"})
    res = conn.getresponse()
    assert res.status == 200 and res.read() == b"mission"
    assert res.getheader("Content-Type") == "text/markdown"
    # Absolute paths inside the folder work (threads may show them).
    assert api("GET", f"/api/v1/agents/demo/raw?path={root.resolve()}/MISSION.md", raw=True)[1] \
        == b"mission"
    (root / "page.html").write_text("<script>alert(1)</script>")
    res = api("GET", "/api/v1/agents/demo/raw?path=page.html", raw=True)[2]
    assert res.getheader("Content-Security-Policy") == "sandbox"


def test_raw_sends_what_it_announced(tmp_path, api, monkeypatch):
    root = make_agent(tmp_path / "a")
    registry.add(root)
    log = root / "run.log"
    log.write_bytes(b"first\n")

    class Growing(io.BufferedReader):
        """The agent appends to the file after tlon read its size."""
        grown = False

        def read(self, n=-1):
            if not self.grown:
                self.grown = True
                with open(log, "ab") as out:
                    out.write(b"more\n" * 1000)
            return super().read(n)

    monkeypatch.setattr(server, "raw_file",
                        lambda agent, path: (Growing(io.FileIO(log, "rb")), log))
    with socket.create_connection(("127.0.0.1", api.port), timeout=10) as sock:
        sock.sendall(f"GET /api/v1/agents/demo/raw?path=run.log HTTP/1.1\r\n"
                     f"Host: 127.0.0.1:{api.port}\r\nAuthorization: Bearer {TOKEN}\r\n\r\n"
                     .encode())
        sent = b""
        while chunk := sock.recv(65536):  # everything, up to the server closing
            sent += chunk
    head, body = sent.split(b"\r\n\r\n", 1)
    length = next(int(line.split(b":")[1]) for line in head.split(b"\r\n")
                  if line.lower().startswith(b"content-length:"))
    assert body == b"first\n" and length == len(body)


def test_upload_errors(tmp_path, api):
    registry.add(make_agent(tmp_path / "a"))
    assert upload(api, "a.txt", b"x", agent="ghost")[0] == 404
    assert api("POST", "/api/v1/agents/demo/attachments", b"x")[0] == 400  # no name
    assert api("POST", "/api/v1/agents/demo/attachments?name=a.txt", b"x",
               {"Authorization": "Bearer nope"})[0] == 401
    code, data = upload(api, "big.bin", b"x" * 1001)
    assert code == 413 and "limit" in data["error"]
    assert upload(api, "edge.bin", b"x" * 1000)[0] == 201
    code, _ = api("POST", "/api/v1/agents/demo/attachments?name=a.txt",
                  None, {"Transfer-Encoding": "chunked"})
    assert code == 411
    assert api("POST", "/api/v1/agents/demo/attachments?name=a.txt", b"x",
               {"Content-Length": "-1"})[0] == 400

    # An upload cut short leaves nothing behind.
    sock = socket.create_connection(("127.0.0.1", api.port), timeout=10)
    sock.sendall(f"POST /api/v1/agents/demo/attachments?name=cut.bin HTTP/1.1\r\n"
                 f"Host: 127.0.0.1:{api.port}\r\nAuthorization: Bearer {TOKEN}\r\n"
                 f"Content-Length: 500\r\n\r\nonly a little".encode())
    sock.shutdown(socket.SHUT_WR)
    answer = sock.makefile("rb").read().decode()
    sock.close()
    assert answer.startswith("HTTP/1.0 400") and "stopped after 13 of 500" in answer
    assert not (tmp_path / "a" / "attachments" / DAY / "cut.bin").exists()


@pytest.mark.parametrize("path, code", [
    ("../secret.txt", 403),
    ("..%2Fsecret.txt", 403),
    ("attachments/../../secret.txt", 403),
    ("{tmp}/secret.txt", 403),
    ("/etc/passwd", 403),
    ("link.txt", 403),
    (".git/config", 403),
    (".GIT/config", 403),
    ("sub/.Git/HEAD", 403),
    ("../elsewhere/../a/MISSION.md", 403),
    ("nope.md", 404),
    ("", 404),
    ("attachments", 404),
    ("MISSION.md%00", 404),
    ("~nosuchuserzz/x", 404),
])
def test_raw_traversal(tmp_path, api, path, code):
    root = make_agent(tmp_path / "a")
    registry.add(root)
    (tmp_path / "secret.txt").write_text("secret")
    (root / "link.txt").symlink_to(tmp_path / "secret.txt")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]")
    (root / "sub" / ".git").mkdir(parents=True)  # a nested repository
    (root / "sub" / ".git" / "HEAD").write_text("ref: refs/heads/main")
    (root / "attachments").mkdir()
    status, body, _ = api("GET", "/api/v1/agents/demo/raw?path=" + path.format(tmp=tmp_path),
                          raw=True)
    assert status == code and body != b"secret"
    assert json.loads(body)["reason"] == {403: "outside", 404: "missing"}[code]
    assert api("GET", "/api/v1/agents/ghost/raw?path=MISSION.md") == (
        404, {"error": "unknown agent 'ghost'", "reason": "unknown_agent"})



def test_dir_lists_a_folder(tmp_path, api, monkeypatch):
    root = make_agent(tmp_path / "a")
    registry.add(root)
    (root / "drafts" / "post").mkdir(parents=True)
    (root / "drafts" / "post" / "README.md").write_text("# Post")
    (root / ".gitignore").write_text("x")
    (root / ".git").mkdir()
    code, data = api("GET", "/api/v1/agents/demo/dir?path=drafts/post")
    assert code == 200
    modified = data["entries"][0]["modified"]
    assert data == {"path": "drafts/post", "offset": 0, "total": 1, "truncated": False, "entries": [
        {"name": "README.md", "path": "drafts/post/README.md", "kind": "file", "bytes": 6,
         "modified": modified, "type": "text/markdown"}]}
    for query in ["?path=", ""]:
        code, data = api("GET", f"/api/v1/agents/demo/dir{query}")
        assert code == 200 and data["path"] == "" and data["truncated"] is False
        assert [e["name"] for e in data["entries"]] == [
            "drafts", ".gitignore", "agent.toml", "MISSION.md"]
    monkeypatch.setattr(folders, "LIMIT", 2)
    data = api("GET", "/api/v1/agents/demo/dir?path=")[1]
    assert [e["name"] for e in data["entries"]] == ["drafts", ".gitignore"]
    assert data["truncated"] is True


@pytest.mark.parametrize("path, code", [
    ("..", 403),
    ("..%2F..", 403),
    ("attachments/../..", 403),
    ("{tmp}", 403),
    ("/etc", 403),
    ("outdir", 403),
    (".git", 403),
    (".GIT", 403),
    ("sub/.Git", 403),
    ("../plain/../a", 403),
    ("../elsewhere/../a", 403),
    ("g", 403),
    ("nope", 404),
    ("MISSION.md", 404),
    ("loop", 404),
    ("a%00b", 404),
    ("~nosuchuserzz", 404),
])
def test_dir_traversal(tmp_path, api, path, code):
    root = make_agent(tmp_path / "a")
    registry.add(root)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "secret.txt").write_text("secret")
    (tmp_path / "plain").mkdir()
    (root / "outdir").symlink_to(tmp_path / "elsewhere")
    (root / ".git").mkdir()
    (root / "sub" / ".git").mkdir(parents=True)
    (root / "g").symlink_to(root / "sub" / ".git")
    (root / "loop").symlink_to("loop")
    (root / "attachments").mkdir()
    status, body, _ = api("GET", "/api/v1/agents/demo/dir?path=" + path.format(tmp=tmp_path),
                          raw=True)
    assert status == code and b"secret" not in body
    assert api("GET", "/api/v1/agents/ghost/dir?path=")[0] == 404


def test_dir_offset(tmp_path, api):
    registry.add(make_agent(tmp_path / "a"))
    data = api("GET", "/api/v1/agents/demo/dir?path=&offset=1")[1]
    assert data["offset"] == 1 and data["total"] == 2 and data["truncated"] is False
    assert [e["name"] for e in data["entries"]] == ["MISSION.md"]
    assert api("GET", "/api/v1/agents/demo/dir?offset=-1")[0] == 400


def test_raw_refuses_hard_links(tmp_path, api):
    """A hard link's open fd shows the name it was opened by: another name may be outside."""
    root = make_agent(tmp_path / "a")
    registry.add(root)
    (tmp_path / "id_rsa").write_text("-----BEGIN OPENSSH PRIVATE KEY-----")
    os.link(tmp_path / "id_rsa", root / "key.txt")
    code, data = api("GET", "/api/v1/agents/demo/raw?path=key.txt")
    assert code == 403 and data["reason"] == "linked"
    assert "hard links" in data["error"] and str(tmp_path) not in data["error"]
    assert api("GET", "/api/v1/agents/demo/raw?path=MISSION.md", raw=True)[1] == b"mission"


def test_dir_and_raw_errors_answer_without_real_paths(tmp_path, api, monkeypatch):
    root = make_agent(tmp_path / "a")
    registry.add(root)
    (root / "~").mkdir()
    (root / "~" / "x.md").write_text("tilde")
    assert api("GET", "/api/v1/agents/demo/raw?path=~/x.md", raw=True)[1] == b"tilde"
    (root / "locked").mkdir()
    (root / "locked.md").write_text("no")
    os.chmod(root / "locked", 0)
    os.chmod(root / "locked.md", 0)
    try:
        if os.access(root / "locked.md", os.R_OK):
            pytest.skip("running as a user that reads everything")
        code, data = api("GET", "/api/v1/agents/demo/dir?path=locked")
        assert code == 500 and data == {"error": "couldn't list 'locked'"}
        code, data = api("GET", "/api/v1/agents/demo/raw?path=locked.md")
        assert code == 500 and data == {"error": "couldn't read 'locked.md'",
                                        "reason": "unreadable"}
    finally:
        os.chmod(root / "locked", 0o755)
        os.chmod(root / "locked.md", 0o644)

    def broken(*args):
        raise RuntimeError(str(tmp_path))

    monkeypatch.setattr(folders, "listing", broken)
    monkeypatch.setattr(attachments, "open_file", broken)
    code, data = api("GET", "/api/v1/agents/demo/dir?path=")
    assert code == 500 and data == {"error": "tlon failed: RuntimeError"}
    code, data = api("GET", "/api/v1/agents/demo/raw?path=MISSION.md")
    assert code == 500 and data == {"error": "tlon failed: RuntimeError", "reason": "failed"}

def test_messages_carry_attachment_paths(tmp_path, monkeypatch, api):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    root = make_agent(tmp_path / "a")
    registry.add(root)
    path = upload(api, "chart.png", b"png")[1]["path"]
    (tmp_path / "outside.txt").write_text("x")
    cid = api("POST", "/api/v1/agents/demo/chats", {})[1]["chat_id"]
    said = []
    say = server.Chat.say
    monkeypatch.setattr(server.Chat, "say",
                        lambda chat, text, **kw: said.append(text) or say(chat, text, **kw))

    assert api("POST", f"/api/v1/chats/{cid}/messages",
               {"text": "What's this?", "attachments": [path]}) == (200, {"sent": "prompt"})
    assert said[-1] == f"What's this?\n\nAttached files:\n- {path}"
    # Files alone are a message too; absolute paths inside the folder become relative.
    api("POST", f"/api/v1/chats/{cid}/messages",
        {"attachments": [str(root.resolve() / "MISSION.md")]})
    assert said[-1] == "Attached files:\n- MISSION.md"
    assert len(said) == 2

    for bad in [["../outside.txt"], [str(tmp_path / "outside.txt")], ["nope.png"], "x", [1]]:
        code, data = api("POST", f"/api/v1/chats/{cid}/messages",
                         {"text": "hi", "attachments": bad})
        assert code == 400, bad
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "", "attachments": []})[0] == 400
    assert len(said) == 2


def test_serve_max_upload_option(monkeypatch):
    seen = {}
    monkeypatch.setattr(server, "serve", lambda port, max_upload, idle_limit: seen.update(
        port=port, max_upload=max_upload, idle_limit=idle_limit) or 0)
    assert cli.main(["serve", "--port", "0", "--max-upload", "5"]) == 0
    assert seen == {"port": 0, "max_upload": 5 * 1024 * 1024, "idle_limit": 30 * 60}
    assert cli.main(["serve", "--idle-limit", "0"]) == 0 and seen["idle_limit"] == 0
    assert cli.main(["serve", "--max-upload", "0"]) != 0
    assert cli.main(["serve", "--idle-limit", "-1"]) != 0

