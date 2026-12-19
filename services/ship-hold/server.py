"""HTTPS side of the Ship's Hold.

Two doors. ``/api/*`` is for the MCP gateway only: it presents ``HOLD_SERVICE_KEY`` and names the agent it already
authenticated in ``X-Agent``. ``/u/*`` and ``/d/*`` are for the agents: the pass in the address, good for one upload or one
file and a few hours, is all they need. So no agent gets a new key, and file data never passes through MCP.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import re
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from hold import AGENT, MB, Hold, HoldError

UPLOAD_HOURS, LINK_HOURS, SFTP_HOURS = 24, 6, 12
NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def base() -> str:
    return os.environ.get("HOLD_PUBLIC_URL", "http://localhost:8080").rstrip("/")


def api(fn):
    async def run(request: Request):
        try:
            return await fn(request)
        except HoldError as e:
            return JSONResponse({"error": e.text}, status_code=e.status, headers=NO_STORE)
    return run


def caller(request: Request) -> str:
    key = os.environ.get("HOLD_SERVICE_KEY", "")
    given = request.headers.get("authorization", "").removeprefix("Bearer ")
    if len(key) < 32 or not hmac.compare_digest(given.encode(), key.encode()):
        raise HoldError(401, "The gateway's key is required")
    agent = request.headers.get("x-agent", "").lower()
    if not AGENT.match(agent):
        raise HoldError(400, "X-Agent must name the agent")
    return agent


async def body(request: Request) -> dict:
    raw = b""
    async for part in request.stream():
        raw += part
        if len(raw) > 64 * 1024:
            raise HoldError(413, "Too much text")
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        raise HoldError(400, "Send a JSON object") from None
    if not isinstance(data, dict):
        raise HoldError(400, "Send a JSON object")
    return data


def hold(request: Request) -> Hold:
    return request.app.state.hold


def ok(data: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers=NO_STORE)


@api
async def files(request: Request):
    who, p = caller(request), request.query_params
    limit = p.get("limit", "50")
    rows = await run_in_threadpool(lambda: hold(request).search(
        who, p.get("q", ""), owner=p.get("owner", ""), tag=p.get("tag", ""), limit=int(limit) if re.fullmatch("[0-9]{1,4}", limit) else 50))
    return ok({"files": rows})


@api
async def one(request: Request):
    who, ref = caller(request), request.path_params["ref"]
    if request.method == "DELETE":
        return ok(await run_in_threadpool(hold(request).remove, who, ref))
    return ok(await run_in_threadpool(hold(request).get, who, ref))


def _send(h: Hold, who: str, state: dict) -> dict:
    """Progress of an upload plus a fresh address to send the missing chunks to."""
    token, expires = h.issue("up", who, state["upload"], UPLOAD_HOURS * 3600)
    return {**{k: v for k, v in state.items() if k != "upload"}, "url": f"{base()}/u/{token}", "expires": expires,
            "how": "PUT <url>/<number> for every missing chunk (body: the bytes; X-Chunk-SHA256 optional), GET <url> shows what is "
                   "missing, POST <url>/done finishes. Chunks may go in any order and in parallel."}


@api
async def begin(request: Request):
    who, data, h = caller(request), await body(request), hold(request)

    def run() -> dict:
        state = h.begin(who, data)
        return state if state["status"] == "here" else _send(h, who, state)
    out = await run_in_threadpool(run)
    return ok(out, 200 if out["status"] == "here" else 201)


@api
async def link(request: Request):
    who, h = caller(request), hold(request)

    def run() -> dict:
        f = h.get(who, request.path_params["ref"])
        token, expires = h.issue("down", who, f["id"], LINK_HOURS * 3600)
        return {"file": f, "url": f"{base()}/d/{token}/{quote(f['name'])}", "expires": expires,
                "how": "GET with Range: bytes=<from>-<to> for chunks of any size. Keep the file under its sha256 and check there first."}
    return ok(await run_in_threadpool(run))


@api
async def sftp_pass(request: Request):
    who, port = caller(request), os.environ.get("HOLD_SFTP_PUBLIC_PORT", "")
    if not port:
        raise HoldError(404, "SFTP is not switched on")
    token, expires = await run_in_threadpool(hold(request).issue, "sftp", who, "", SFTP_HOURS * 3600)
    return ok({"host": os.environ.get("HOLD_SFTP_HOST", ""), "port": int(port), "user": who, "password": token, "expires": expires,
               "hostKey": getattr(request.app.state, "host_key", None),
               "folders": {"/shared": "everything you may read", "/upload": "put files here; they appear in /shared"}})


@api
async def stats(request: Request):
    caller(request)
    return ok(await run_in_threadpool(hold(request).stats))


# --- with a pass ------------------------------------------------------------------------------

@api
async def up_state(request: Request):
    h = hold(request)
    p = await run_in_threadpool(h.check, "up", request.path_params["token"])
    state = await run_in_threadpool(h.progress, p["target"])
    return ok({k: v for k, v in state.items() if k != "upload"})


@api
async def up_chunk(request: Request):
    h, n = hold(request), request.path_params["n"]
    p = await run_in_threadpool(h.check, "up", request.path_params["token"])
    with h.chunk(p["target"], n) as (start, size):
        await _receive(request, h, p["target"], n, start, size)
        state = await run_in_threadpool(h.chunk_done, p["target"], n)
    return ok({k: v for k, v in state.items() if k != "upload"})


async def _receive(request: Request, h: Hold, uid: str, n: int, start: int, size: int) -> None:
    length = request.headers.get("content-length")
    if length is not None and length != str(size):
        raise HoldError(400, f"Chunk {n} must have {size} bytes")
    path, got, digest = h.root / "uploads" / uid, 0, hashlib.sha256()
    with open(path, "r+b") as f:
        f.seek(start)
        async for part in request.stream():
            got += len(part)
            if got > size:
                raise HoldError(400, f"Chunk {n} must have {size} bytes")
            digest.update(part)
            await run_in_threadpool(f.write, part)
    if got != size:
        raise HoldError(400, f"Chunk {n} must have {size} bytes, {got} came")
    want = request.headers.get("x-chunk-sha256")
    if want and want.lower() != digest.hexdigest():
        raise HoldError(422, f"Chunk {n} arrived damaged; send it again")


@api
async def up_done(request: Request):
    h = hold(request)
    p = await run_in_threadpool(h.check, "up", request.path_params["token"])
    return ok(await run_in_threadpool(h.finish, p["target"]))


RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


@api
async def down(request: Request):
    h = hold(request)
    p = await run_in_threadpool(h.check, "down", request.path_params["token"])
    f = await run_in_threadpool(h.get, p["agent"], p["target"])  # checked again: access may have changed since
    sha, size = f["ref"].removeprefix("hold:"), f["size"]
    etag = f'"{sha}"'
    head = {"ETag": etag, "Accept-Ranges": "bytes", "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff", "Content-Disposition": f"attachment; filename*=UTF-8''{quote(f['name'])}"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=head)
    start, end, status = 0, size - 1, 200
    m = RANGE.match(request.headers.get("range", "")) if request.headers.get("if-range", etag) == etag else None
    if m and (m[1] or m[2]):
        start = int(m[1]) if m[1] else max(0, size - int(m[2]))
        end = min(int(m[2]), size - 1) if m[1] and m[2] else size - 1
        if start > end or start >= size:
            return Response(status_code=416, headers={**head, "Content-Range": f"bytes */{size}"})
        status, head["Content-Range"] = 206, f"bytes {start}-{end}/{size}"
    head["Content-Length"] = str(max(0, end - start + 1))
    if request.method == "HEAD":
        return Response(status_code=status, headers=head)
    try:  # opened before the answer starts: the housekeeping may take the file away meanwhile
        src = open(h.blob(sha), "rb")
    except FileNotFoundError:
        raise HoldError(404, "No such file here") from None
    if start == 0:
        await run_in_threadpool(h.used, p["agent"], f)

    async def stream():
        left = end - start + 1
        with src:
            src.seek(start)
            while left > 0 and (block := await run_in_threadpool(src.read, min(MB, left))):
                left -= len(block)
                yield block
    return StreamingResponse(stream(), status_code=status, headers=head, media_type="application/octet-stream")


async def health(request: Request):
    return JSONResponse({"ok": True})


@contextlib.asynccontextmanager
async def lifespan(app: Starlette):
    app.state.hold = Hold(os.environ.get("HOLD_DATA", "/data"))
    server = None
    if os.environ.get("HOLD_SFTP_PUBLIC_PORT"):
        import sftp
        server, app.state.host_key = await sftp.start(app.state.hold)

    async def janitor():
        while True:
            with contextlib.suppress(Exception):
                await run_in_threadpool(app.state.hold.sweep)
            await asyncio.sleep(6 * 3600)
    task = asyncio.create_task(janitor())
    try:
        yield
    finally:
        task.cancel()
        if server:
            server.close()


app = Starlette(lifespan=lifespan, routes=[
    Route("/healthz", health),
    Route("/api/files", files),
    Route("/api/files/{ref}", one, methods=["GET", "DELETE"]),
    Route("/api/files/{ref}/link", link, methods=["POST"]),
    Route("/api/uploads", begin, methods=["POST"]),
    Route("/api/sftp", sftp_pass, methods=["POST"]),
    Route("/api/stats", stats),
    Route("/u/{token}", up_state),
    Route("/u/{token}/done", up_done, methods=["POST"]),
    Route("/u/{token}/{n:int}", up_chunk, methods=["PUT"]),
    Route("/d/{token}/{name}", down, methods=["GET", "HEAD"]),
])
