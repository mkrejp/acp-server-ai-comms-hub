"""Ship's Hold: the crew's shared file store. One copy of every file, found by name or content hash.

This module is the store itself (files on disk, catalogue in SQLite). ``server.py`` puts HTTPS on it, ``sftp.py`` SFTP.

* A file is kept once, under its SHA-256. Sending something that is already here costs no transfer.
* A catalogue entry says who brought it, under which name, and who may see it: ``crew`` (everybody on board) or
  ``private`` (the owner and the agents he names). Whether a private file exists is never told to anybody else.
* Keys and credentials do not belong here: such names and contents are refused.
* Uploads come in chunks and can be resumed. Files nobody used for ``HOLD_KEEP_DAYS`` are removed unless pinned.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

MB = 1024 * 1024
MIN_CHUNK, MAX_CHUNK = 10 * MB, 100 * MB
AGENT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SHA = re.compile(r"^[0-9a-f]{64}$")
REFUSED_NAMES = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.kdbx", "id_rsa*", "id_ed25519*", "id_ecdsa*", "*.ppk",
                 ".netrc", ".pgpass", "credentials.json", "*unseal*", "*.asc.key")
SECRETS = re.compile(
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|acph_[A-Za-z0-9_\-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"
    rb"|(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{20,}|xai-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|hvs\.[A-Za-z0-9_\-]{20,}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS blobs (sha TEXT PRIMARY KEY, size INTEGER NOT NULL, added REAL NOT NULL,
    downloads INTEGER NOT NULL DEFAULT 0, saved INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS entries (id TEXT PRIMARY KEY, sha TEXT NOT NULL REFERENCES blobs(sha), name TEXT NOT NULL,
    owner TEXT NOT NULL, access TEXT NOT NULL, readers TEXT NOT NULL, tags TEXT NOT NULL, note TEXT NOT NULL,
    added REAL NOT NULL, pinned INTEGER NOT NULL DEFAULT 0, used REAL NOT NULL, downloads INTEGER NOT NULL DEFAULT 0,
    UNIQUE(owner, sha, name));
CREATE INDEX IF NOT EXISTS entries_sha ON entries(sha);
CREATE INDEX IF NOT EXISTS entries_added ON entries(added);
CREATE TABLE IF NOT EXISTS uploads (id TEXT PRIMARY KEY, owner TEXT NOT NULL, spec TEXT NOT NULL, size INTEGER NOT NULL,
    chunk INTEGER NOT NULL, have TEXT NOT NULL, touched REAL NOT NULL);
CREATE TABLE IF NOT EXISTS passes (hash TEXT PRIMARY KEY, kind TEXT NOT NULL, agent TEXT NOT NULL, target TEXT NOT NULL,
    expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS log (at REAL NOT NULL, agent TEXT NOT NULL, what TEXT NOT NULL, sha TEXT, name TEXT, bytes INTEGER);
"""


class HoldError(Exception):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(text)
        self.status, self.text = status, text


def _env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def clean_name(value: Any) -> str:
    """One plain file name: no folders, no control characters, nothing that looks like a key file."""
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > 200:
        raise HoldError(400, "name must be a file name of at most 200 bytes")
    name = value.strip()
    if name in (".", "..") or any(c in '/\\\0' or not c.isprintable() for c in name):
        raise HoldError(400, "name must be a plain file name without folders")
    if any(fnmatch.fnmatch(name.lower(), p) for p in REFUSED_NAMES):
        raise HoldError(422, "Keys and credentials do not belong in the Hold")
    return name


def clean_spec(data: Any) -> dict:
    """What an upload or entry says about itself."""
    if not isinstance(data, dict):
        raise HoldError(400, "Send a JSON object")
    spec = {"name": clean_name(data.get("name")), "access": data.get("access", "crew"), "pinned": data.get("pinned", False)}
    if spec["access"] not in ("crew", "private") or type(spec["pinned"]) is not bool:
        raise HoldError(400, "access is crew or private, pinned is true or false")
    for key, limit in (("readers", 50), ("tags", 20)):
        rows = data.get(key) or []
        if not isinstance(rows, list) or len(rows) > limit or any(
                not isinstance(r, str) or not AGENT.match(r.lower()) for r in rows):
            raise HoldError(400, f"{key} must be a list of at most {limit} short words")
        spec[key] = sorted({r.lower() for r in rows})
    note = data.get("note") or ""
    if not isinstance(note, str) or len(note) > 300 or SECRETS.search(note.encode()):
        raise HoldError(400, "note must be a short text")
    spec["note"] = note.strip()
    sha = data.get("sha256")
    if sha is not None and (not isinstance(sha, str) or not SHA.match(sha)):
        raise HoldError(400, "sha256 must be 64 lowercase hex characters")
    spec["sha256"] = sha
    return spec


class Hold:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.max_file = _env("HOLD_MAX_FILE_MB", 5120) * MB
        self.quota = _env("HOLD_QUOTA_MB", 40960) * MB
        self.reserve = _env("HOLD_FREE_RESERVE_MB", 10240) * MB
        self.keep = _env("HOLD_KEEP_DAYS", 30) * 86400
        for d in ("blobs", "uploads"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        # One process runs the Hold, so this is enough to keep a chunk from changing a file that was already checked.
        self.writing: dict[str, int] = {}
        self.finishing: set[str] = set()
        self.db = sqlite3.connect(self.root / "hold.sqlite3", check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("PRAGMA journal_mode=WAL;" + SCHEMA)

    @contextmanager
    def tx(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def blob(self, sha: str) -> Path:
        return self.root / "blobs" / sha[:2] / sha

    def _log(self, agent: str, what: str, sha: str | None = None, name: str | None = None, size: int | None = None) -> None:
        self.db.execute("INSERT INTO log VALUES (?,?,?,?,?,?)", (time.time(), agent, what, sha, name, size))

    # --- catalogue -------------------------------------------------------------------------

    @staticmethod
    def _may(e: sqlite3.Row, agent: str) -> bool:
        return e["access"] == "crew" or agent == e["owner"] or agent in json.loads(e["readers"])

    def _show(self, e: sqlite3.Row) -> dict:
        b = self.db.execute("SELECT * FROM blobs WHERE sha=?", (e["sha"],)).fetchone()
        return {"ref": f"hold:{e['sha']}", "id": e["id"], "name": e["name"], "size": b["size"], "owner": e["owner"],
                "access": e["access"], "readers": json.loads(e["readers"]), "tags": json.loads(e["tags"]), "note": e["note"],
                "added": int(e["added"]), "lastUsed": int(e["used"]), "downloads": e["downloads"], "pinned": bool(e["pinned"])}

    def search(self, agent: str, q: str = "", *, owner: str = "", tag: str = "", limit: int = 50) -> list[dict]:
        """Newest first. ``q`` matches part of the name, note or tag, or a wildcard (``*.csv``), or the start of a hash."""
        q, out = q.strip().lower()[:200], []
        with self.lock:
            for e in self.db.execute("SELECT * FROM entries ORDER BY added DESC, rowid DESC"):
                if not self._may(e, agent) or (owner and e["owner"] != owner) or (tag and tag not in json.loads(e["tags"])):
                    continue
                if q:
                    name = e["name"].lower()
                    hit = fnmatch.fnmatch(name, q) if any(c in q for c in "*?") else all(
                        w in f"{name} {e['note'].lower()} {e['tags']}" for w in q.split())
                    if not hit and not (len(q) >= 8 and e["sha"].startswith(q.removeprefix("hold:"))):
                        continue
                out.append(self._show(e))
                if len(out) >= max(1, min(limit, 200)):
                    break
        return out

    def _seen(self, agent: str, sha: str) -> sqlite3.Row | None:
        rows = self.db.execute("SELECT * FROM entries WHERE sha=? ORDER BY added", (sha,)).fetchall()
        return next((e for e in rows if self._may(e, agent)), None)

    def get(self, agent: str, ref: str) -> dict:
        """By hash, ``hold:`` ref or entry id. A file the agent may not see answers exactly like one that is not there."""
        ref = ref.removeprefix("hold:")
        with self.lock:
            if SHA.match(ref):
                e = self._seen(agent, ref)
            else:
                e = self.db.execute("SELECT * FROM entries WHERE id=?", (ref,)).fetchone()
                e = e if e and self._may(e, agent) else None
            if not e:
                raise HoldError(404, "No such file here")
            return self._show(e)

    def _enter(self, agent: str, sha: str, spec: dict) -> dict:
        """Add or renew the caller's catalogue entry (inside a transaction)."""
        now = time.time()
        self.db.execute(
            "INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?,0) ON CONFLICT(owner, sha, name) DO UPDATE SET access=excluded.access, "
            "readers=excluded.readers, tags=excluded.tags, note=excluded.note, added=excluded.added, pinned=excluded.pinned, "
            "used=excluded.used",
            (secrets.token_hex(6), sha, spec["name"], agent, spec["access"], json.dumps(spec["readers"]), json.dumps(spec["tags"]),
             spec["note"], now, int(spec["pinned"]), now))
        return self._show(self.db.execute("SELECT * FROM entries WHERE owner=? AND sha=? AND name=?",
                                          (agent, sha, spec["name"])).fetchone())

    def remove(self, agent: str, ref: str) -> dict:
        """Take the caller's own entry out; the file goes when nobody else has it in the catalogue."""
        ref = ref.removeprefix("hold:")
        with self.tx() as db:
            rows = db.execute("SELECT * FROM entries WHERE (sha=? OR id=?) AND owner=?", (ref, ref, agent)).fetchall()
            if not rows:
                raise HoldError(404, "You have no such file here")
            for e in rows:
                db.execute("DELETE FROM entries WHERE id=?", (e["id"],))
                self._log(agent, "removed", e["sha"], e["name"])
            gone = self._drop_unlisted()
        return {"removed": len(rows), "freedBytes": gone}

    def _drop_unlisted(self) -> int:
        freed = 0
        for b in self.db.execute("SELECT * FROM blobs WHERE sha NOT IN (SELECT sha FROM entries)").fetchall():
            self.db.execute("DELETE FROM blobs WHERE sha=?", (b["sha"],))
            self.blob(b["sha"]).unlink(missing_ok=True)
            freed += b["size"]
        return freed

    # --- uploads -------------------------------------------------------------------------------

    def _room(self, size: int) -> None:
        used = self.db.execute("SELECT COALESCE(SUM(size),0) FROM blobs").fetchone()[0]
        coming = self.db.execute("SELECT COALESCE(SUM(size),0) FROM uploads").fetchone()[0]
        if size > self.max_file:
            raise HoldError(413, f"A file may have at most {self.max_file // MB} MB")
        if used + coming + size > self.quota or shutil.disk_usage(self.root).free - size < self.reserve:
            raise HoldError(507, "The Hold is full; ask the officer in charge")

    def begin(self, agent: str, data: Any) -> dict:
        """Announce a file. Already here: it is entered in the catalogue at once and nothing needs to be sent."""
        spec = clean_spec(data)
        size, chunk = data.get("size"), data.get("chunkSize", MIN_CHUNK)
        if type(size) is not int or size < 0:
            raise HoldError(400, "size must be the file's size in bytes")
        if type(chunk) is not int or not MIN_CHUNK <= chunk <= MAX_CHUNK:
            raise HoldError(400, f"chunkSize must be {MIN_CHUNK} to {MAX_CHUNK} bytes (10 to 100 MB)")
        with self.tx() as db:
            known = self._seen(agent, spec["sha256"]) if spec["sha256"] else None
            if known:
                if self._show(known)["size"] != size:
                    raise HoldError(409, "That hash belongs to a file of another size")
                db.execute("UPDATE blobs SET saved=saved+? WHERE sha=?", (size, spec["sha256"]))
                self._log(agent, "already here", spec["sha256"], spec["name"], size)
                return {"status": "here", "file": self._enter(agent, spec["sha256"], spec)}
            if spec["sha256"]:  # the same agent started this one before: go on where it stopped
                for u in db.execute("SELECT * FROM uploads WHERE owner=?", (agent,)).fetchall():
                    if json.loads(u["spec"])["sha256"] == spec["sha256"] and u["size"] == size and u["chunk"] == chunk:
                        db.execute("UPDATE uploads SET spec=?, touched=? WHERE id=?", (json.dumps(spec), time.time(), u["id"]))
                        return self._progress(u["id"])
            self._room(size)
            uid = secrets.token_hex(12)
            with open(self.root / "uploads" / uid, "wb") as f:
                f.truncate(size)
            db.execute("INSERT INTO uploads VALUES (?,?,?,?,?,?,?)", (uid, agent, json.dumps(spec), size, chunk, "[]", time.time()))
            return self._progress(uid)

    def _upload(self, uid: str) -> sqlite3.Row:
        u = self.db.execute("SELECT * FROM uploads WHERE id=?", (uid,)).fetchone()
        if not u:
            raise HoldError(404, "This upload is finished or gone; start again")
        return u

    def _progress(self, uid: str) -> dict:
        u = self._upload(uid)
        count = -(-u["size"] // u["chunk"])
        have = set(json.loads(u["have"]))
        return {"status": "send", "upload": uid, "size": u["size"], "chunkSize": u["chunk"], "chunks": count,
                "missing": [n for n in range(1, count + 1) if n not in have]}

    def progress(self, uid: str) -> dict:
        with self.lock:
            return self._progress(uid)

    @contextmanager
    def chunk(self, uid: str, n: int):
        """Where chunk ``n`` goes, as (start, size), for as long as it is being written. The file cannot be finished
        meanwhile, and a chunk that is sent again counts as missing until it is complete."""
        with self.tx() as db:
            u = self._upload(uid)
            start = (n - 1) * u["chunk"]
            if n < 1 or start >= u["size"]:
                raise HoldError(400, "No such chunk")
            if uid in self.finishing:
                raise HoldError(409, "This upload is being finished")
            have = [x for x in json.loads(u["have"]) if x != n]
            db.execute("UPDATE uploads SET have=? WHERE id=?", (json.dumps(have), uid))
            self.writing[uid] = self.writing.get(uid, 0) + 1
        try:
            yield start, min(u["chunk"], u["size"] - start)
        finally:
            with self.lock:
                self.writing[uid] -= 1
                if not self.writing[uid]:
                    del self.writing[uid]

    def chunk_done(self, uid: str, n: int) -> dict:
        with self.tx() as db:
            have = sorted({*json.loads(self._upload(uid)["have"]), n})
            db.execute("UPDATE uploads SET have=?, touched=? WHERE id=?", (json.dumps(have), time.time(), uid))
            return self._progress(uid)

    def finish(self, uid: str) -> dict:
        """Check the whole file and enter it. Slow for big files: run it in a thread."""
        with self.lock:
            missing = self._progress(uid)["missing"]
            if uid in self.finishing or uid in self.writing:
                raise HoldError(409, "Chunks are still arriving or the upload is being finished; ask again in a moment")
            if missing:
                raise HoldError(409, "Chunks are missing: " + ", ".join(map(str, missing[:20])))
            u = dict(self._upload(uid))
            self.finishing.add(uid)
        try:
            return self._finish(uid, u)
        finally:
            with self.lock:
                self.finishing.discard(uid)

    def _finish(self, uid: str, u: dict) -> dict:
        path = self.root / "uploads" / uid
        spec = json.loads(u["spec"])
        try:
            sha = self.inspect(path)
            if spec["sha256"] and sha != spec["sha256"]:
                raise HoldError(422, "The content does not match sha256; send it again")
        except HoldError:
            self.drop_upload(uid)
            raise
        return self.store(u["owner"], path, sha, u["size"], spec, uid)

    def drop_upload(self, uid: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM uploads WHERE id=?", (uid,))
        (self.root / "uploads" / uid).unlink(missing_ok=True)

    @staticmethod
    def inspect(path: Path) -> str:
        """SHA-256 of the file; refuses content with keys in it."""
        h, tail = hashlib.sha256(), b""
        with open(path, "rb") as f:
            while block := f.read(4 * MB):
                h.update(block)
                if SECRETS.search(tail + block):
                    raise HoldError(422, "The file contains a key or credential; remove it first")
                tail = block[-200:]
        return h.hexdigest()

    def store(self, agent: str, path: Path, sha: str, size: int, spec: dict, uid: str | None = None) -> dict:
        with self.tx() as db:
            if uid:
                self._upload(uid)  # finished twice at the same time: the second one stops here
                db.execute("DELETE FROM uploads WHERE id=?", (uid,))
            if db.execute("SELECT 1 FROM blobs WHERE sha=?", (sha,)).fetchone():
                path.unlink()
            else:
                self.blob(sha).parent.mkdir(exist_ok=True)
                os.chmod(path, 0o440)
                os.replace(path, self.blob(sha))
                now = time.time()
                db.execute("INSERT INTO blobs(sha, size, added) VALUES (?,?,?)", (sha, size, now))
            self._log(agent, "uploaded", sha, spec["name"], size)
            return {"status": "stored", "file": self._enter(agent, sha, spec)}

    # --- downloads and passes ---------------------------------------------------------------------

    def used(self, agent: str, file: dict) -> None:
        """Counted on the entry the agent came through, so that another's entry of the same content tells nothing about it."""
        sha = file["ref"].removeprefix("hold:")
        with self.tx() as db:
            db.execute("UPDATE entries SET used=?, downloads=downloads+1 WHERE id=?", (time.time(), file["id"]))
            db.execute("UPDATE blobs SET downloads=downloads+1 WHERE sha=?", (sha,))
            self._log(agent, "downloaded", sha, file["name"], file["size"])

    def issue(self, kind: str, agent: str, target: str, seconds: int) -> tuple[str, int]:
        """A short-lived pass. Only its hash is kept."""
        token, expires = secrets.token_urlsafe(32), int(time.time()) + seconds
        with self.tx() as db:
            db.execute("DELETE FROM passes WHERE expires<?", (time.time(),))
            db.execute("INSERT INTO passes VALUES (?,?,?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), kind, agent, target, expires))
        return token, expires

    def check(self, kind: str, token: str) -> sqlite3.Row:
        with self.lock:
            p = self.db.execute("SELECT * FROM passes WHERE hash=? AND kind=?",
                                (hashlib.sha256(token.encode()).hexdigest(), kind)).fetchone()
        if not p or p["expires"] < time.time():
            raise HoldError(404, "This link has expired; ask for a new one")
        return p

    # --- housekeeping -------------------------------------------------------------------------------

    def sweep(self) -> dict:
        """Remove files nobody used for a long time, uploads left for two days, and the old log."""
        now = time.time()
        with self.tx() as db:
            old = db.execute("SELECT * FROM entries WHERE used<? AND pinned=0", (now - self.keep,)).fetchall()
            for e in old:
                db.execute("DELETE FROM entries WHERE id=?", (e["id"],))
                self._log("hold", "expired", e["sha"], e["name"])
            freed = self._drop_unlisted()
            stale = db.execute("SELECT id FROM uploads WHERE touched<?", (now - 2 * 86400,)).fetchall()
            db.execute("DELETE FROM uploads WHERE touched<?", (now - 2 * 86400,))
            db.execute("DELETE FROM log WHERE at<?", (now - 180 * 86400,))
            live = {r["id"] for r in db.execute("SELECT id FROM uploads")}
            for f in (self.root / "uploads").iterdir():  # also what a crash left behind
                if f.name not in live and (f.name in {s["id"] for s in stale} or f.stat().st_mtime < now - 2 * 86400):
                    f.unlink(missing_ok=True)
        return {"expired": len(old), "freedBytes": freed, "staleUploads": len(stale)}

    def stats(self) -> dict:
        with self.lock:
            b = self.db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(size),0) AS size, COALESCE(SUM(saved),0) AS saved, "
                                "COALESCE(SUM(downloads),0) AS d FROM blobs").fetchone()
        return {"files": b["n"], "bytes": b["size"], "quotaBytes": self.quota, "savedUploadBytes": b["saved"], "downloads": b["d"],
                "freeDiskBytes": shutil.disk_usage(self.root).free, "keepDays": self.keep // 86400}
