"""One queue with disjoint owner and worker HTTP surfaces."""

import json
import logging
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from secrets import compare_digest
from tempfile import TemporaryDirectory
from threading import Lock

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import SecretStr, ValidationError
from starlette.concurrency import run_in_threadpool

from outpost.adapters.github import GitHubApp, InstallationStop, RepositoryDenied
from outpost.adapters.openrouter import OpenRouter
from outpost.features.bundles import MAX_BASE_BYTES, BundleError, export_base
from outpost.features.gateway import Gateway, ModelRefused, Route
from outpost.features.repositories import RepositoryPolicy
from outpost.features.runner import Backend, Runner
from outpost.features.tasks import SessionDenied, TaskEngine
from outpost.kernel.tasks import Signal, TaskConflict, TaskRequest

_JSON_LIMIT = 65536


def _bearer(request: Request) -> str:
    values = request.headers.getlist("authorization")
    if (
        len(values) != 1
        or not values[0].startswith("Bearer ")
        or not values[0].isascii()
    ):
        raise HTTPException(401)
    return values[0][7:]


async def _body(request: Request, limit: int) -> bytes:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413)
        data.extend(chunk)
    if request.query_params:
        raise HTTPException(400)
    return bytes(data)


def _surface() -> FastAPI:
    app = FastAPI(openapi_url=None, redirect_slashes=False)

    @app.middleware("http")
    async def private_errors(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # Provider exceptions may embed the entire prompt. Never pass them
        # through to the server's traceback logger.
        try:
            return await call_next(request)
        except Exception:
            return Response(status_code=503)

    @app.exception_handler(SessionDenied)
    async def denied(request: Request, exc: Exception) -> Response:
        return Response(status_code=401)

    @app.exception_handler(RepositoryDenied)
    @app.exception_handler(ModelRefused)
    async def refused(request: Request, exc: Exception) -> Response:
        return Response(status_code=403)

    @app.exception_handler(BundleError)
    async def invalid(request: Request, exc: Exception) -> Response:
        return Response(status_code=422)

    @app.exception_handler(TaskConflict)
    async def conflict(request: Request, exc: Exception) -> Response:
        return Response(status_code=409)

    return app


class _Installation:
    """Serialize credential use and keep a policy stop across queue restarts."""

    def __init__(self, path: Path) -> None:
        self.marker = path.with_name(path.name + ".installation-stop")
        self.lock = Lock()
        self.stopped = False

    @contextmanager
    def access(self) -> Generator[None]:
        with self.lock:
            if self.stopped or self.marker.exists():
                raise RepositoryDenied
            try:
                yield
            except InstallationStop:
                self.stopped = True
                logging.getLogger(__name__).critical(
                    "Access stopped. Immediately suspend or uninstall the App"
                )
                self.marker.touch(mode=0o600)
                raise


class Core:
    def __init__(
        self,
        path: Path,
        owner_token: SecretStr,
        policy: RepositoryPolicy,
        github: GitHubApp,
        backend: Backend,
        routes: Mapping[str, Route],
        *,
        chat_routes: Mapping[str, OpenRouter] | None = None,
    ) -> None:
        key = _owner_key(owner_token)
        path = path.resolve()
        self.owner = _surface()
        self.worker = _surface()

        installation = _Installation(path)

        def approve(task: TaskRequest) -> str:
            with installation.access():
                return policy.check(github, policy.owner, task.repository).sha

        def admit(task: TaskRequest) -> str | None:
            try:
                return approve(task)
            except RepositoryDenied:
                return None

        engine = TaskEngine(path, capacity=1, admit=admit)
        self.runner = Runner(engine, backend)
        gateway = Gateway(engine, routes, chat_routes=chat_routes)

        @self.owner.post("/tasks", status_code=201)
        async def submit(request: Request) -> dict[str, int]:
            if not compare_digest(_bearer(request), key):
                raise HTTPException(401)
            try:
                task = TaskRequest.model_validate_json(
                    await _body(request, _JSON_LIMIT)
                )
            except ValidationError:
                raise HTTPException(422) from None
            await run_in_threadpool(approve, task)
            queued = await run_in_threadpool(engine.submit, task)
            return {"number": queued.number}

        prefix = "/tasks/{number:int}/{session}/"

        @self.worker.get(prefix + "base")
        def base(number: int, session: str, request: Request) -> Response:
            token = _bearer(request)
            engine.check_worker(number, session, token)
            assigned = engine.assignment(number)
            if assigned is None or assigned.repository != policy.repository:
                raise SessionDenied
            with TemporaryDirectory(dir=path.parent) as root:
                with installation.access():
                    mirror = policy.prepare(
                        github, policy.owner, assigned.repository, Path(root)
                    )
                if mirror.base.sha != assigned.base:
                    raise RepositoryDenied
                data = export_base(mirror.path, assigned.base, max_bytes=MAX_BASE_BYTES)
            engine.check_worker(number, session, token)
            return Response(
                data,
                media_type="application/octet-stream",
                headers={"Cache-Control": "no-store"},
            )

        _worker_posts(self.worker, engine, gateway, prefix)


def _worker_posts(
    app: FastAPI, engine: TaskEngine, gateway: Gateway, prefix: str
) -> None:
    @app.post(prefix + "{action}")
    async def dispatch(
        number: int, session: str, action: str, request: Request
    ) -> dict[str, str]:
        limits = {
            "ready": 0,
            "heartbeat": 0,
            "model": _JSON_LIMIT,
            "checkpoint": MAX_BASE_BYTES,
            "result": MAX_BASE_BYTES,
        }
        if action not in limits:
            raise HTTPException(404)
        token = _bearer(request)
        args = (number, session, token)
        await run_in_threadpool(engine.check_worker, *args)
        data = await _body(request, limits[action])
        if action == "model":
            try:
                payload: object = json.loads(data)
            except (ValueError, RecursionError):
                raise HTTPException(422) from None
            text = await run_in_threadpool(gateway.complete, *args, payload)
            return {"text": text}
        if action in ("ready", "heartbeat"):
            state = await run_in_threadpool(
                engine.worker_contact, *args, Signal[action.upper()]
            )
            return {"state": state}
        save = engine.save_checkpoint if action == "checkpoint" else engine.accept_work
        task = await run_in_threadpool(
            save, *args, BytesIO(data), max_bytes=MAX_BASE_BYTES, max_commits=64
        )
        return {"state": task.state}


def _owner_key(owner_token: SecretStr) -> str:
    key = owner_token.get_secret_value()
    if len(key) < 32 or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("Expected a private owner bearer secret")
    return key
