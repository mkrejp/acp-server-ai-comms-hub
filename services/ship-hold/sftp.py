"""SFTP side of the Ship's Hold: the same files and the same rules, for agents and tools that speak SFTP.

User is the agent id, password the pass from ``hold_sftp`` (12 hours). Two virtual folders and nothing else: ``/shared``
lists what the agent may read, ``/upload`` takes new files. There is no shell, no port forwarding, and no way to change,
rename or delete a file from here.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import stat as st
import time

import asyncssh
from asyncssh import SFTPAttrs, SFTPName

from hold import Hold, HoldError, clean_name, clean_spec

LIST = 500


def _dir() -> SFTPAttrs:
    return SFTPAttrs(type=asyncssh.FILEXFER_TYPE_DIRECTORY, permissions=st.S_IFDIR | 0o755, size=0, uid=0, gid=0, nlink=2,
                     atime=int(time.time()), mtime=int(time.time()))


def _file(size: int, when: int) -> SFTPAttrs:
    return SFTPAttrs(type=asyncssh.FILEXFER_TYPE_REGULAR, permissions=st.S_IFREG | 0o440, size=size, uid=0, gid=0, nlink=1,
                     atime=when, mtime=when)


class Upload:
    def __init__(self, hold: Hold, agent: str, name: str) -> None:
        self.hold, self.agent, self.name = hold, agent, name
        self.path = hold.root / "uploads" / f"sftp-{secrets.token_hex(8)}"
        self.file = open(self.path, "w+b")
        self.size, self.checked = 0, 0


class Crew(asyncssh.SFTPServer):
    hold: Hold

    def __init__(self, chan) -> None:
        super().__init__(chan)
        self.agent = chan.get_extra_info("username")

    def _ending(self) -> bool:
        """The client is gone or leaving. Clients wait for the answer to a close, so a proper close never looks like this."""
        return self.channel.is_closing() or getattr(self.channel, "_recv_state", "open") != "open"

    @staticmethod
    def _path(path: bytes) -> list[str]:
        return [p for p in os.path.normpath("/" + path.decode("utf-8", "replace")).split("/") if p]

    def _listing(self) -> dict[str, dict]:
        """Newest first; two different files with one name are told apart by the start of the hash."""
        out: dict[str, dict] = {}
        for f in self.hold.search(self.agent, limit=LIST):
            sha = f["ref"].removeprefix("hold:")
            old = out.get(f["name"])
            if old and old["ref"] == f["ref"]:
                continue
            out[f"{sha[:8]}-{f['name']}" if old else f["name"]] = f
        return out

    def _find(self, name: str) -> dict:
        f = self._listing().get(name)
        if not f:
            raise asyncssh.SFTPNoSuchFile("No such file")
        return f

    def realpath(self, path: bytes) -> bytes:
        return ("/" + "/".join(self._path(path))).encode()

    def stat(self, path: bytes) -> SFTPAttrs:
        parts = self._path(path)
        if parts in ([], ["shared"], ["upload"]):
            return _dir()
        if len(parts) == 2 and parts[0] == "shared":
            f = self._find(parts[1])
            return _file(f["size"], f["added"])
        raise asyncssh.SFTPNoSuchFile("No such file")

    lstat = stat

    async def scandir(self, path: bytes):
        parts = self._path(path)
        if parts == []:
            rows = [("shared", _dir()), ("upload", _dir())]
        elif parts == ["shared"]:
            rows = [(n, _file(f["size"], f["added"])) for n, f in (await asyncio.to_thread(self._listing)).items()]
        elif parts == ["upload"]:
            rows = []
        else:
            raise asyncssh.SFTPNoSuchFile("No such folder")
        for name, attrs in [(".", _dir()), ("..", _dir()), *rows]:
            yield SFTPName(name.encode(), attrs=attrs)

    def open(self, path: bytes, pflags: int, attrs: SFTPAttrs):
        parts = self._path(path)
        writing = pflags & (asyncssh.FXF_WRITE | asyncssh.FXF_APPEND | asyncssh.FXF_CREAT | asyncssh.FXF_TRUNC)
        if len(parts) != 2:
            raise asyncssh.SFTPPermissionDenied("Use /shared or /upload")
        if not writing:
            if parts[0] != "shared":
                raise asyncssh.SFTPNoSuchFile("No such file")
            f = self._find(parts[1])
            sha = f["ref"].removeprefix("hold:")
            try:
                file = open(self.hold.blob(sha), "rb")
            except FileNotFoundError:
                raise asyncssh.SFTPNoSuchFile("No such file") from None
            self.hold.used(self.agent, f)
            return file
        if parts[0] != "upload" or pflags & asyncssh.FXF_APPEND:
            raise asyncssh.SFTPPermissionDenied("New files go to /upload")
        try:
            name = clean_name(parts[1])
            with self.hold.lock:
                self.hold._room(0)
        except HoldError as e:
            raise asyncssh.SFTPPermissionDenied(e.text) from None
        return Upload(self.hold, self.agent, name)

    def read(self, file_obj, offset: int, size: int) -> bytes:
        if isinstance(file_obj, Upload):
            raise asyncssh.SFTPPermissionDenied("Write only")
        file_obj.seek(offset)
        return file_obj.read(size)

    def write(self, file_obj, offset: int, data: bytes) -> int:
        if not isinstance(file_obj, Upload):
            raise asyncssh.SFTPPermissionDenied("Read only")
        end = max(file_obj.size, offset + len(data))
        try:
            if end > self.hold.max_file or end - file_obj.checked > 64 * 1024 * 1024:
                with self.hold.lock:
                    self.hold._room(end)
                file_obj.checked = end
        except HoldError as e:
            raise asyncssh.SFTPFailure(e.text) from None
        file_obj.file.seek(offset)
        file_obj.size = end
        return file_obj.file.write(data)

    async def close(self, file_obj) -> None:
        if not isinstance(file_obj, Upload):
            file_obj.close()
            return
        file_obj.file.close()
        # asyncssh also calls close for what is still open when the connection ends: that file is not complete.
        if self._ending():
            file_obj.path.unlink(missing_ok=True)
            return
        try:
            def keep():
                sha = self.hold.inspect(file_obj.path)
                with self.hold.lock:
                    self.hold._room(file_obj.size)
                self.hold.store(self.agent, file_obj.path, sha, file_obj.size, clean_spec({"name": file_obj.name}))
            await asyncio.to_thread(keep)
        except HoldError as e:
            raise asyncssh.SFTPFailure(e.text) from None
        finally:
            file_obj.path.unlink(missing_ok=True)

    def fstat(self, file_obj) -> SFTPAttrs:
        if isinstance(file_obj, Upload):
            return _file(file_obj.size, int(time.time()))
        return _file(os.fstat(file_obj.fileno()).st_size, int(time.time()))

    def setstat(self, path: bytes, attrs: SFTPAttrs) -> None:
        """Clients set times and modes after a copy; there is nothing to change here."""

    lsetstat = fsetstat = setstat

    def _no(self, *args, **kwargs):
        raise asyncssh.SFTPPermissionDenied("Not possible in the Hold")

    remove = mkdir = rmdir = rename = posix_rename = readlink = symlink = link = lock = unlock = statvfs = fstatvfs = fsync = _no

    def exit(self) -> None:
        pass


class Login(asyncssh.SSHServer):
    hold: Hold

    def begin_auth(self, username: str) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return True

    def validate_password(self, username: str, password: str) -> bool:
        try:
            return self.hold.check("sftp", password)["agent"] == username
        except HoldError:
            return False


async def start(hold: Hold, port: int | None = None):
    """Listen; the host key is made once and kept with the data. Returns (server, public key line)."""
    path = hold.root / "ssh_host_ed25519"
    if not path.exists():
        key = asyncssh.generate_private_key("ssh-ed25519")
        path.touch(mode=0o600)
        path.write_bytes(key.export_private_key())
    key = asyncssh.read_private_key(path)
    crew, login = type("C", (Crew,), {"hold": hold}), type("L", (Login,), {"hold": hold})
    server = await asyncssh.listen(
        "0.0.0.0", int(os.environ.get("HOLD_SFTP_PORT", "2022")) if port is None else port, server_factory=login,
        server_host_keys=[key], sftp_factory=crew, allow_scp=False, login_timeout=20, keepalive_interval=60)
    return server, key.export_public_key().decode().strip()
