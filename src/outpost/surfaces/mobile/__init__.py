"""The owner's control panel. A signed cookie stands in for the bearer secret.

The browser never keeps the secret. After sign-in the panel holds a cookie that
scripts cannot read, and this module calls the owner API with the secret.
"""

import asyncio
import json
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest, digest
from pathlib import Path
from secrets import token_hex
from time import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException, Request, Response

from outpost.kernel.files import FILE_NAME, MAX_BYTES
from outpost.kernel.routes import JSON_LIMIT
from outpost.kernel.validation import TASK_NUMBER_PATTERN
from outpost.surfaces.files import INERT_HEADERS

STATIC = Path(__file__).parent / "static"
COOKIE = "__Host-outpost"
SESSION_SECONDS = 7 * 86400
MAX_WRITES = 256
_FORM_LIMIT = 8192
_HOME = "/panel/"
_SIGN_IN = "/panel/sign-in"
_ERROR = "<!--error-->"
_REFUSED = '<p class="danger" role="alert">That is not the owner token.</p>'
_TYPES = {
    ".css": "text/css",
    ".html": "text/html",
    ".js": "text/javascript",
    ".svg": "image/svg+xml",
}
_PRIVATE = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
}
_PAGE = _PRIVATE | {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; "
    "style-src 'self'; img-src 'self'; connect-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'; "
    "require-trusted-types-for 'script'; trusted-types 'none'",
    "Cross-Origin-Opener-Policy": "same-origin",
    # "no-referrer" would turn the Origin of the sign-in form into "null".
    "Referrer-Policy": "same-origin",
}
_DATA = _PRIVATE | INERT_HEADERS
_TASK = f"tasks/{TASK_NUMBER_PATTERN}"
_FILE = f"{_TASK}/files/{FILE_NAME}"
# Everything the panel may ask of the owner API. Live session access is not here.
_ALLOWED = {
    "GET": re.compile(
        rf"tasks|repositories|spend/today|{_TASK}/(?:events|files)|{_FILE}(?:/text)?"
    ),
    "POST": re.compile(rf"tasks|{_TASK}/(?:cancel|extend|continue)"),
    "PUT": re.compile(_FILE),
}
_WRITE_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")

type Body = Callable[[Request, int], Awaitable[bytes]]
type Guard = Callable[[Request], None]


@dataclass(frozen=True)
class _Sessions:
    """Stateless, so a core restart keeps the phone signed in.

    A new owner token ends every session.
    """

    key: str

    def _mark(self, purpose: str, value: str) -> str:
        return digest(self.key.encode(), f"{purpose}:{value}".encode(), sha256).hex()

    def create(self) -> str:
        value = f"{int(time()) + SESSION_SECONDS}.{token_hex(16)}"
        return f"{value}.{self._mark('panel-session', value)}"

    def valid(self, session: str) -> bool:
        value, _, mark = session.rpartition(".")
        if not compare_digest(
            mark.encode(), self._mark("panel-session", value).encode()
        ):
            return False
        return time() < int(value.partition(".")[0])

    def csrf(self, session: str) -> str:
        return self._mark("panel-csrf", session)

    def owner(self, token: str) -> bool:
        return compare_digest(token.encode(), self.key.encode())


@dataclass(frozen=True)
class _Reply:
    status: int
    body: bytes
    headers: dict[str, str]

    def response(self) -> Response:
        return Response(self.body, self.status, self.headers | _DATA)


def _same_origin(request: Request) -> None:
    """Serve keeps the Host the browser used, so Origin must name that host."""
    origins = request.headers.getlist("origin")
    host = request.headers.get("host")
    try:
        named = [urlsplit(origin).netloc for origin in origins]
    except ValueError:
        named = []
    if not host or named != [host]:
        raise HTTPException(403)


async def _call(
    app: FastAPI, key: str, request: Request, path: str, body: bytes
) -> _Reply:
    """Run one owner API request in this process with the bearer secret."""
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": request.method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": request.scope["query_string"],
        "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1"),
            (b"authorization", f"Bearer {key}".encode()),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": request.scope["client"],
        "server": request.scope["server"],
    }
    pending = [body]
    status = 503
    headers: dict[str, str] = {}
    data = bytearray()

    async def receive() -> MutableMapping[str, Any]:
        if pending:
            return {
                "type": "http.request",
                "body": pending.pop(),
                "more_body": False,
            }
        await asyncio.Event().wait()  # This caller never disconnects.
        raise AssertionError

    async def send(message: MutableMapping[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
            for name, value in message["headers"]:
                if name.lower() in (b"content-type", b"content-disposition"):
                    headers[name.decode().lower()] = value.decode()
        else:
            data.extend(message.get("body", b""))

    await app(scope, receive, send)
    return _Reply(status, bytes(data), headers)


class _Writes:
    """Run each write once and remember its result for a phone that lost it.

    Results last for this process. After a restart no write is still running,
    so the panel can rely on the task list and events instead.
    """

    def __init__(self) -> None:
        self._results: OrderedDict[str, _Reply | None] = OrderedDict()
        self._requests: dict[str, bytes] = {}
        self._running: set[asyncio.Task[_Reply]] = set()

    async def run(
        self, item: str, request: bytes, call: Callable[[], Awaitable[_Reply]]
    ) -> Response:
        if item in self._results:
            if self._requests[item] != request:
                return _json({"earlier": True}, 409)
            known = self._results[item]
            return known.response() if known else _running()
        self._results[item] = None
        self._requests[item] = request

        async def finish() -> _Reply:
            try:
                reply = await call()
            except BaseException:
                self._forget(item)
                raise
            self._results[item] = reply
            self._trim()
            return reply

        task = asyncio.create_task(finish())
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        # A phone that disconnects must not cancel a write halfway.
        return (await asyncio.shield(task)).response()

    def _trim(self) -> None:
        done = [item for item, reply in self._results.items() if reply]
        for item in done[: max(0, len(done) - MAX_WRITES)]:
            self._forget(item)

    def _forget(self, item: str) -> None:
        del self._results[item], self._requests[item]

    def result(self, item: str) -> Response:
        if item not in self._results:
            raise HTTPException(404)
        reply = self._results[item]
        if reply is None:
            return _running()
        try:
            body: object = json.loads(reply.body)
        except ValueError:
            body = None
        return _json({"status": reply.status, "body": body})


def _json(value: object, status: int = 200) -> Response:
    return Response(json.dumps(value), status, _DATA, "application/json")


def _running() -> Response:
    return _json({"running": True}, 202)


def _redirect(path: str) -> Response:
    return Response(status_code=303, headers=_PAGE | {"Location": path})


def _form_token(data: bytes) -> str:
    try:
        values = parse_qs(data.decode("ascii"), errors="strict").get("token", [])
    except ValueError:
        return ""
    return values[0].strip() if len(values) == 1 else ""


def _pages(app: FastAPI, sessions: _Sessions, body: Body, guard: Guard) -> None:
    files = {
        path.name: path.read_text("utf-8")
        for path in STATIC.iterdir()
        if path.suffix in _TYPES
    }

    def page(name: str, status: int = 200, error: str = "") -> Response:
        return Response(
            files[name].replace(_ERROR, error),
            status,
            _PAGE,
            _TYPES[Path(name).suffix],
        )

    _sign_in_routes(app, sessions, body, guard, page)

    @app.get("/")
    @app.get("/panel")
    def root(request: Request) -> Response:
        guard(request)
        return _redirect(_HOME)

    @app.get(_HOME)
    def home(request: Request) -> Response:
        guard(request)
        if _session(request, sessions) is None:
            return _redirect(_SIGN_IN)
        return page("index.html")

    @app.get("/panel/{name}")
    def asset(name: str, request: Request) -> Response:
        guard(request)
        if name not in files or name.endswith(".html"):
            raise HTTPException(404)
        return page(name)


def _sign_in_routes(
    app: FastAPI,
    sessions: _Sessions,
    body: Body,
    guard: Guard,
    page: Callable[..., Response],
) -> None:
    @app.get(_SIGN_IN)
    def form(request: Request) -> Response:
        guard(request)
        return page("sign-in.html")

    @app.post(_SIGN_IN)
    async def sign_in(request: Request) -> Response:
        guard(request)
        _same_origin(request)
        if not sessions.owner(_form_token(await body(request, _FORM_LIMIT))):
            return page("sign-in.html", 401, _REFUSED)
        reply = _redirect(_HOME)
        _set_cookie(reply, sessions.create(), SESSION_SECONDS)
        return reply

    @app.post("/panel/sign-out")
    def sign_out(request: Request) -> Response:
        guard(request)
        _same_origin(request)
        reply = _redirect(_SIGN_IN)
        _set_cookie(reply, "", 0)
        return reply


def _set_cookie(reply: Response, value: str, seconds: int) -> None:
    reply.set_cookie(
        COOKIE, value, max_age=seconds, secure=True, httponly=True, samesite="strict"
    )


def _session(request: Request, sessions: _Sessions) -> str | None:
    session = request.cookies.get(COOKIE, "")
    return session if sessions.valid(session) else None


def _checked_write(request: Request, path: str, csrf: str) -> str:
    """Refuse a write another site could have sent. Return its ID."""
    _same_origin(request)
    presented = request.headers.get("x-outpost-csrf", "")
    if not compare_digest(presented.encode(), csrf.encode()):
        raise HTTPException(403)
    if not _ALLOWED[request.method].fullmatch(path):
        raise HTTPException(404)
    item = request.headers.get("x-outpost-write", "")
    if not _WRITE_ID.fullmatch(item):
        raise HTTPException(400)
    return item


def _private_replies(app: FastAPI) -> None:
    @app.middleware("http")
    async def private_replies(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Cover refusals too, which carry no headers of their own."""
        reply = await call_next(request)
        if request.url.path.startswith(_HOME):
            for name, value in _DATA.items():
                reply.headers.setdefault(name, value)
        return reply


def mobile_routes(app: FastAPI, key: str, body: Body, guard: Guard) -> None:
    """Add the panel to the owner listener. guard refuses a foreign identity."""
    sessions = _Sessions(key)
    writes = _Writes()
    _pages(app, sessions, body, guard)
    _private_replies(app)

    def signed_in(request: Request) -> str:
        guard(request)
        session = _session(request, sessions)
        if session is None:
            raise HTTPException(401)
        return session

    @app.get("/panel/api/session")
    def session(request: Request) -> Response:
        return _json({"csrf": sessions.csrf(signed_in(request))})

    @app.get("/panel/api/writes/{item}")
    async def write_result(item: str, request: Request) -> Response:
        signed_in(request)
        return writes.result(item)

    @app.get("/panel/api/{path:path}")
    async def read(path: str, request: Request) -> Response:
        signed_in(request)
        if not _ALLOWED["GET"].fullmatch(path):
            raise HTTPException(404)
        return (await _call(app, key, request, f"/{path}", b"")).response()

    @app.post("/panel/api/{path:path}")
    @app.put("/panel/api/{path:path}")
    async def write(path: str, request: Request) -> Response:
        session = signed_in(request)
        item = _checked_write(request, path, sessions.csrf(session))
        limit = MAX_BYTES if request.method == "PUT" else JSON_LIMIT
        data = await body(request, limit)
        mark = sha256(f"{request.method} {path}\n".encode() + data).digest()
        return await writes.run(
            item, mark, lambda: _call(app, key, request, f"/{path}", data)
        )
