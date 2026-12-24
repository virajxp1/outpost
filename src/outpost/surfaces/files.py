"""Binary upload and inert retrieval on separate authenticated listeners."""

import re
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from outpost.features.files import MAX_BYTES, Files, Full, Worker


def _length(request: Request) -> int:
    lengths = request.headers.getlist("content-length")
    if (
        len(lengths) != 1
        or not re.fullmatch("[0-9]{1,18}", lengths[0])
        or "transfer-encoding" in request.headers
    ):
        raise HTTPException(400)
    length = int(lengths[0])
    if length > MAX_BYTES:
        raise HTTPException(413)
    return length


def file_routes(
    app: FastAPI,
    root: str,
    files: Files,
    body: Callable[[Request, int], Awaitable[bytes]],
    authenticate: Callable[[Request], str | None],
) -> None:
    def authorize(request: Request, name: str | None = None) -> Worker:
        token = authenticate(request)
        if name is not None and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", name
        ):
            raise HTTPException(400)
        if token is None:
            return None
        return request.path_params["session"], token

    @app.get(root)
    def listing(
        number: int, request: Request, response: Response
    ) -> list[dict[str, str | int]]:
        response.headers["Cache-Control"] = "no-store"
        return files.listing(number, authorize(request))

    @app.put(root + "/{name}")
    async def upload(number: int, name: str, request: Request) -> Response:
        worker = authorize(request, name)
        if worker is not None:
            await run_in_threadpool(files.engine.check_worker, number, *worker)
        length = _length(request)
        data = await body(request, length)
        if len(data) != length:
            raise HTTPException(400)
        try:
            await run_in_threadpool(files.put, number, worker, name, data)
        except Full:
            raise HTTPException(413) from None
        return Response(status_code=201)

    @app.get(root + "/{name}")
    @app.get(root + "/{name}/text")
    def download(number: int, name: str, request: Request) -> Response:
        data = files.read(number, authorize(request, name), name)
        preview = request.scope["route"].path.endswith("/text")
        return Response(
            data,
            media_type="text/plain" if preview else "application/octet-stream",
            headers={
                "Content-Disposition": "inline"
                if preview
                else 'attachment; filename="download.bin"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; sandbox; frame-ancestors 'none'"
                ),
            },
        )
