"""Ship's Hold: run with ``python -m pytest services/ship-hold``."""

import asyncio
import hashlib
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
pytest.importorskip("asyncssh")
from starlette.testclient import TestClient  # noqa: E402

import hold as H  # noqa: E402

KEY = "k" * 40


@pytest.fixture()
def c(tmp_path, monkeypatch):
    for k, v in {"HOLD_DATA": str(tmp_path), "HOLD_SERVICE_KEY": KEY, "HOLD_PUBLIC_URL": "http://testserver",
                 "HOLD_FREE_RESERVE_MB": "0"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("HOLD_SFTP_PUBLIC_PORT", raising=False)
    import server
    with TestClient(server.app) as client:
        yield client


def A(agent="claude-dev"):
    return {"Authorization": f"Bearer {KEY}", "X-Agent": agent}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def begin(c, data, agent="claude-dev", **kw):
    return c.post("/api/uploads", headers=A(agent), json={"name": "data.bin", "size": len(data), "sha256": sha(data), **kw})


def send(c, data, agent="claude-dev", **kw):
    r = begin(c, data, agent, **kw)
    assert r.status_code == 201, r.text
    r = r.json()
    size = r["chunkSize"]
    for n in reversed(r["missing"]):                                                    # any order
        assert c.put(f"{r['url']}/{n}", content=data[(n - 1) * size:n * size]).status_code == 200
    done = c.post(f"{r['url']}/done")
    assert done.status_code == 200, done.text
    return done.json()["file"]


def find(c, q="", agent="claude-dev", **kw):
    return [f["name"] for f in c.get("/api/files", headers=A(agent), params={"q": q, **kw}).json()["files"]]


def test_big_file_in_chunks_resumes_and_comes_back_in_ranges(c):
    data = os.urandom(23 * H.MB + 5)
    r = begin(c, data, chunkSize=10 * H.MB).json()
    assert r["status"] == "send" and r["chunks"] == 3 and r["missing"] == [1, 2, 3]
    part = data[10 * H.MB:20 * H.MB]
    assert c.put(f"{r['url']}/2", content=part, headers={"X-Chunk-SHA256": sha(part)}).json()["missing"] == [1, 3]
    assert c.post(f"{r['url']}/done").status_code == 409
    again = begin(c, data, chunkSize=10 * H.MB).json()                                   # a new session goes on
    assert again["missing"] == [1, 3]
    c.put(f"{again['url']}/1", content=data[:10 * H.MB]), c.put(f"{again['url']}/3", content=data[20 * H.MB:])
    f = c.post(f"{again['url']}/done").json()["file"]
    assert f["ref"] == f"hold:{sha(data)}" and f["size"] == len(data)
    url = c.post(f"/api/files/{f['ref']}/link", headers=A("grokdocs")).json()["url"]
    a = c.get(url, headers={"Range": f"bytes=0-{12 * H.MB - 1}"})
    b = c.get(url, headers={"Range": f"bytes={12 * H.MB}-"})
    assert a.status_code == b.status_code == 206 and a.content + b.content == data
    assert c.get(url).content == data
    assert c.get(url, headers={"If-None-Match": a.headers["etag"]}).status_code == 304
    assert c.get(url, headers={"Range": f"bytes={len(data)}-"}).status_code == 416
    assert c.head(url).headers["content-length"] == str(len(data))


def test_a_known_file_is_never_sent_twice(c):
    data = b"catalogue" * 1000
    send(c, data, name="catalogue.csv")
    r = begin(c, data, "grokdocs", name="copy.csv")
    assert r.status_code == 200 and r.json()["status"] == "here" and r.json()["file"]["owner"] == "grokdocs"
    s = c.get("/api/stats", headers=A()).json()
    assert s["files"] == 1 and s["savedUploadBytes"] == len(data)
    assert find(c) == ["copy.csv", "catalogue.csv"]                                      # both names lead to the one copy
    send(c, b"other", name="other.txt")
    r = c.post("/api/uploads", headers=A(), json={"name": "x.csv", "size": len(data)}).json()   # without a hash it is sent,
    c.put(f"{r['url']}/1", content=data), c.post(f"{r['url']}/done")                     # but still kept once
    assert c.get("/api/stats", headers=A()).json()["files"] == 2


def test_private_files_stay_private(c):
    data = b"draft contract" * 50
    f = send(c, data, name="contract.pdf", access="private", readers=["grokkapitan"])
    assert find(c, agent="grokdocs") == [] and find(c, agent="grokkapitan") == ["contract.pdf"]
    for path in (f["ref"], f["id"]):
        assert c.get(f"/api/files/{path}", headers=A("grokdocs")).status_code == 404
        assert c.post(f"/api/files/{path}/link", headers=A("grokdocs")).status_code == 404
    r = begin(c, data, "grokdocs")
    assert r.status_code == 201 and r.json()["status"] == "send"                         # not told that it exists
    url = c.post(f"/api/files/{f['ref']}/link", headers=A("grokkapitan")).json()["url"]
    begin(c, data, name="contract.pdf", access="private")                                # the reader is taken off again
    assert c.get(url).status_code == 404


def test_search_by_name_wildcard_tag_owner_and_hash(c):
    a = send(c, b"1", name="Brno map 2026.pdf", tags=["maps"], note="from the archive")
    send(c, b"2", name="prague.csv", agent="grokdocs")
    assert find(c, "brno MAP") == ["Brno map 2026.pdf"] and find(c, "*.csv") == ["prague.csv"]
    assert find(c, "archive") == ["Brno map 2026.pdf"] and find(c, tag="maps") == ["Brno map 2026.pdf"]
    assert find(c, owner="grokdocs") == ["prague.csv"] and find(c, a["ref"][:17]) == ["Brno map 2026.pdf"]
    assert find(c, "nothing") == [] and len(find(c, limit=1)) == 1


@pytest.mark.parametrize("name", [".env", "server.pem", "id_rsa", "vault-unseal.txt", "a/b", "..", "", "x\ny", "n" * 201, 5, None])
def test_bad_names(c, name):
    assert begin(c, b"x", name=name).status_code in (400, 422)


@pytest.mark.parametrize("bad", [{"size": -1}, {"size": "5"}, {"size": True}, {"chunkSize": 5 * H.MB}, {"chunkSize": 101 * H.MB},
                                 {"sha256": "x"}, {"access": "public"}, {"readers": "a"}, {"tags": ["a b"]}, {"note": 5}, {"pinned": 1}])
def test_bad_announcements(c, bad):
    assert begin(c, b"x", **bad).status_code == 400


def test_keys_damage_and_wrong_content_are_refused(c):
    secret = b"text " * 100 + b"ghp_" + b"a1" * 20
    r = begin(c, secret).json()
    c.put(f"{r['url']}/1", content=secret)
    assert c.post(f"{r['url']}/done").status_code == 422 and find(c) == []
    r = begin(c, b"hello").json()
    assert c.put(f"{r['url']}/1", content=b"hell").status_code == 400
    assert c.put(f"{r['url']}/1", content=b"hello!").status_code == 400
    assert c.put(f"{r['url']}/2", content=b"hello").status_code == 400
    assert c.put(f"{r['url']}/1", content=b"hexxo", headers={"X-Chunk-SHA256": sha(b"hello")}).status_code == 422
    c.put(f"{r['url']}/1", content=b"hexxo")
    assert c.post(f"{r['url']}/done").status_code == 422
    send(c, b"notes on task-management-and-planning-of-the-crew", name="notes.txt")       # "task-..." is not a key
    assert list((Path(os.environ["HOLD_DATA"]) / "uploads").iterdir()) == []


def test_only_the_gateway_and_valid_passes(c):
    assert c.get("/api/files").status_code == 401
    assert c.get("/api/files", headers={**A(), "Authorization": "Bearer " + "x" * 40}).status_code == 401
    assert c.get("/api/files", headers={**A(), "X-Agent": "Bad Agent"}).status_code == 400
    f = send(c, b"data")
    url = c.post(f"/api/files/{f['ref']}/link", headers=A()).json()["url"]
    assert c.get(url.replace("/d/", "/u/")).status_code == 404 and c.get("/d/nope/x").status_code == 404
    from server import app
    with app.state.hold.tx() as db:
        assert url.split("/")[4] not in str([tuple(r) for r in db.execute("SELECT * FROM passes")])
        db.execute("UPDATE passes SET expires=?", (time.time() - 1,))
    assert c.get(url).status_code == 404


def test_remove_quota_and_expiry(c):
    from server import app
    h = app.state.hold
    f = send(c, b"mine", name="a.txt")
    begin(c, b"mine", "grokdocs", name="b.txt")
    assert c.delete(f"/api/files/{f['ref']}", headers=A("outsider")).status_code == 404
    assert c.delete(f"/api/files/{f['ref']}", headers=A()).json()["freedBytes"] == 0       # still in grokdocs' entry
    assert c.delete(f"/api/files/{f['ref']}", headers=A("grokdocs")).json()["freedBytes"] == 4
    assert not h.blob(f["ref"][5:]).exists()
    h.quota = 10
    assert begin(c, b"x" * 11).status_code == 507
    h.quota, h.max_file = 10 ** 9, 5
    assert begin(c, b"x" * 11).status_code == 413
    h.max_file = 10 ** 9
    send(c, b"old", name="old.txt"), send(c, b"kept", name="kept.txt", pinned=True)
    with h.tx() as db:
        db.execute("UPDATE entries SET used=1")
    assert h.sweep()["expired"] == 1 and find(c) == ["kept.txt"]


def test_empty_file(c):
    f = send(c, b"", name="empty")
    assert c.get(c.post(f"/api/files/{f['id']}/link", headers=A()).json()["url"]).content == b""


def test_sftp_same_files_same_rules(tmp_path, monkeypatch):
    import asyncssh
    import sftp
    monkeypatch.setenv("HOLD_FREE_RESERVE_MB", "0")
    h = H.Hold(tmp_path / "hold")
    big = os.urandom(3 * H.MB)
    (tmp_path / "big.bin").write_bytes(big)
    (tmp_path / "bad.txt").write_bytes(b"AKIA" + b"ABCDEFGHIJKLMNOP")

    async def run():
        srv, host_key = await sftp.start(h, 0)
        port = srv.sockets[0].getsockname()[1]
        assert host_key.startswith("ssh-ed25519 ")

        def login(user, password):
            return asyncssh.connect("127.0.0.1", port, username=user, password=password, known_hosts=None, client_keys=None)
        token, _ = h.issue("sftp", "grokdocs", "", 600)
        for user, password in (("grokdocs", "wrong"), ("claude-dev", token)):
            with pytest.raises(asyncssh.PermissionDenied):
                await login(user, password)
        async with login("grokdocs", token) as conn:
            async with conn.start_sftp_client() as s:
                assert sorted(n for n in await s.listdir("/") if n[0] != ".") == ["shared", "upload"]
                await s.put(tmp_path / "big.bin", "/upload/big.bin")
                assert "big.bin" in await s.listdir("/shared")
                await s.get("/shared/big.bin", tmp_path / "back.bin")
                assert (tmp_path / "back.bin").read_bytes() == big
                for bad in (s.put(tmp_path / "bad.txt", "/upload/bad.txt"), s.put(tmp_path / "big.bin", "/shared/x"),
                            s.put(tmp_path / "big.bin", "/upload/../../etc/x"), s.put(tmp_path / "big.bin", "/upload/.env"),
                            s.remove("/shared/big.bin"), s.rename("/shared/big.bin", "/shared/y"), s.mkdir("/new"),
                            s.get("/../../etc/passwd", tmp_path / "p"), s.symlink("/etc/passwd", "/upload/l"),
                            s.listdir("/etc"), s.readlink("/shared/big.bin")):
                    with pytest.raises(asyncssh.SFTPError):
                        await bad
            with pytest.raises(asyncssh.Error):
                await conn.run("id", check=True)
        spec = H.clean_spec({"name": "secret plan.txt", "access": "private"})
        (tmp_path / "t").write_bytes(b"plan")
        h.store("claude-dev", tmp_path / "t", sha(b"plan"), 4, spec)
        async with login("grokdocs", token) as conn:
            async with conn.start_sftp_client() as s:
                assert "secret plan.txt" not in await s.listdir("/shared")
        srv.close()
    asyncio.run(run())
    assert [f["name"] for f in h.search("grokdocs")] == ["big.bin"] and list((h.root / "uploads").iterdir()) == []


@pytest.mark.parametrize("how", ["abort", "leave", "close"])
def test_a_broken_sftp_upload_is_not_kept(tmp_path, monkeypatch, how):
    import asyncssh
    import sftp
    monkeypatch.setenv("HOLD_FREE_RESERVE_MB", "0")
    h = H.Hold(tmp_path)

    async def run():
        srv, _ = await sftp.start(h, 0)
        token, _ = h.issue("sftp", "grokdocs", "", 600)
        conn = await asyncssh.connect("127.0.0.1", srv.sockets[0].getsockname()[1], username="grokdocs", password=token,
                                      known_hosts=None, client_keys=None)
        s = await conn.start_sftp_client()
        f = await s.open("/upload/half.bin", "wb")
        await f.write(b"x" * 1000)
        if how == "abort":
            conn.abort()
        elif how == "leave":
            s.exit()
        else:
            conn.close()
        await asyncio.sleep(0.5)
        srv.close()
    asyncio.run(run())
    assert h.search("grokdocs") == [] and [p for p in (tmp_path / "uploads").iterdir()] == []


# --- found by the independent test of 19 Dec ---

def test_a_late_chunk_cannot_change_a_checked_file(c):
    h, data = c.app.state.hold, os.urandom(12 * H.MB)
    r = begin(c, data).json()
    c.put(f"{r['url']}/1", content=data[:10 * H.MB]), c.put(f"{r['url']}/2", content=data[10 * H.MB:])
    uid = h.db.execute("SELECT id FROM uploads").fetchone()["id"]
    with h.chunk(uid, 1):                                                                # somebody sends chunk 1 again, slowly
        assert c.post(f"{r['url']}/done").status_code == 409
    assert c.get(r["url"]).json()["missing"] == [1]                                      # he gave up: it is missing again
    assert c.put(f"{r['url']}/1", content=b"x").status_code == 400
    c.put(f"{r['url']}/1", content=data[:10 * H.MB])
    h.finishing.add(uid)
    assert c.put(f"{r['url']}/1", content=data[:10 * H.MB]).status_code == 409
    assert c.post(f"{r['url']}/done").status_code == 409
    h.finishing.clear()
    f = c.post(f"{r['url']}/done").json()["file"]
    assert c.put(f"{r['url']}/1", content=data[:10 * H.MB]).status_code == 404 and not h.writing and not h.finishing
    assert sha(h.blob(f["ref"][5:]).read_bytes()) == sha(data)


def test_the_race_over_a_real_connection(tmp_path, monkeypatch):
    import http.client
    import socket
    import threading

    import uvicorn
    for k, v in {"HOLD_DATA": str(tmp_path), "HOLD_SERVICE_KEY": KEY, "HOLD_FREE_RESERVE_MB": "0"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("HOLD_SFTP_PUBLIC_PORT", raising=False)
    import server
    srv = uvicorn.Server(uvicorn.Config(server.app, port=0, log_level="error"))
    thread = threading.Thread(target=srv.run)
    thread.start()
    while not srv.started:
        time.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]

    def call(method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        conn.request(method, path, body, headers or {})
        r = conn.getresponse()
        return r.status, r.read()
    try:
        import json
        data = os.urandom(12 * H.MB)
        _, raw = call("POST", "/api/uploads", json.dumps({"name": "a.bin", "size": len(data), "sha256": sha(data)}), A())
        path = "/u/" + json.loads(raw)["url"].rsplit("/", 1)[1]
        assert call("PUT", f"{path}/1", data[:10 * H.MB])[0] == 200 and call("PUT", f"{path}/2", data[10 * H.MB:])[0] == 200
        with socket.create_connection(("127.0.0.1", port)) as s:
            s.sendall(f"PUT {path}/1 HTTP/1.1\r\nHost: x\r\nContent-Length: {10 * H.MB}\r\n\r\n".encode() + b"e" * 1024)
            time.sleep(0.5)
            assert call("POST", f"{path}/done")[0] == 409
        time.sleep(0.5)
        assert call("POST", f"{path}/done")[0] == 409                                    # chunk 1 is missing again
        assert call("PUT", f"{path}/1", data[:10 * H.MB])[0] == 200 and call("POST", f"{path}/done")[0] == 200
        assert sha((tmp_path / "blobs" / sha(data)[:2] / sha(data)).read_bytes()) == sha(data)
    finally:
        srv.should_exit = True
        thread.join()


def test_anothers_private_use_shows_nowhere(c):
    data = os.urandom(1000)
    mine = send(c, data, "claude-dev", access="private")
    other = send(c, data, "grokdocs")
    c.get(c.post(f"/api/files/{mine['id']}/link", headers=A()).json()["url"])
    seen = lambda who, f: c.get(f"/api/files/{f['id']}", headers=A(who)).json()  # noqa: E731
    assert seen("claude-dev", mine)["downloads"] == 1 and seen("grokdocs", other)["downloads"] == 0
    h = c.app.state.hold
    h.db.execute("UPDATE entries SET used=1 WHERE id=?", (other["id"],))
    assert h.sweep() == {"expired": 1, "freedBytes": 0, "staleUploads": 0}               # the private one is still in use
    assert h.blob(sha(data)).exists()


def test_odd_limits(c):
    for limit in ("²", "-1", "9" * 30, "x", "0"):
        assert c.get("/api/files", headers=A(), params={"limit": limit}).status_code == 200
