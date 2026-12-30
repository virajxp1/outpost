"""One queue with disjoint owner and worker HTTP surfaces."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from functools import partial
from io import BytesIO, FileIO
from pathlib import Path
from secrets import compare_digest
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event, Lock

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import Field, SecretStr, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from outpost.adapters.git import ChangeRefused
from outpost.adapters.github import (
    GitHubApp,
    InspectionUnavailable,
    RepositoryDenied,
    RepositoryPaused,
    TaskDenied,
)
from outpost.adapters.npm import PackageRefused
from outpost.adapters.openrouter import OpenRouter
from outpost.features import activity
from outpost.features.access import (
    AccessDenied,
    AccessRequest,
    PrivateAccess,
    cancel_task,
    claims_identity,
)
from outpost.features.bundles import (
    MAX_BASE_BYTES,
    BundleError,
    export_base,
)
from outpost.features.dependencies import Dependencies, PackageFile
from outpost.features.files import DEFAULT_LIMITS, FileLimits, Files
from outpost.features.gateway import Gateway, ModelRefused, Route
from outpost.features.handoff import Assignment, Work
from outpost.features.installation import Installation
from outpost.features.owner_check import Status, when
from outpost.features.public_gate import PublicGate
from outpost.features.publication import FOREIGN_REPOSITORY, Publisher
from outpost.features.reconciliation import CloudSetup
from outpost.features.repositories import RepositoryNotAllowed, RepositoryPolicy
from outpost.features.runner import Compute, Runner
from outpost.features.tasks import SessionDenied, TaskEngine, TaskNotFound
from outpost.kernel.owner import owner_key
from outpost.kernel.routes import JSON_LIMIT, TASK_PREFIX
from outpost.kernel.tasks import (
    ACTIVE_STATES,
    Extension,
    Signal,
    State,
    TaskConflict,
    TaskRefused,
    TaskRequest,
    TaskView,
    owner_reason,
)
from outpost.surfaces.files import INERT_HEADERS, file_routes
from outpost.surfaces.mobile import mobile_routes

RECEIVE_SECONDS = 30
# A worker sends four of these calls, each once. The rest is room to send each three
# times after lost replies, as it already does with its short reports.
_COSTLY_CALLS = 12


def _bearer(request: Request) -> str:
    values = request.headers.getlist("authorization")
    if (
        len(values) != 1
        or not values[0].startswith("Bearer ")
        or not values[0].isascii()
    ):
        raise HTTPException(401)
    return values[0][7:]


async def _receive(request: Request, target: FileIO | BytesIO, limit: int) -> None:
    if request.query_params:
        raise HTTPException(400)
    try:
        async with asyncio.timeout(RECEIVE_SECONDS):
            async for chunk in request.stream():
                limit -= len(chunk)
                if limit < 0:
                    raise HTTPException(413)
                if target.write(chunk) != len(chunk):
                    raise OSError
    except TimeoutError:
        raise HTTPException(408) from None
    except ClientDisconnect:
        raise HTTPException(400) from None


async def _body(request: Request, limit: int) -> bytes:
    with BytesIO() as data:
        await _receive(request, data, limit)
        return data.getvalue()


def _surface(access: PrivateAccess | None = None) -> FastAPI:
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
        if access is not None:
            await run_in_threadpool(access.reap)
        return Response(status_code=401)

    @app.exception_handler(AccessDenied)
    @app.exception_handler(RepositoryDenied)
    @app.exception_handler(ModelRefused)
    @app.exception_handler(PackageRefused)
    async def refused(request: Request, exc: Exception) -> Response:
        return Response(status_code=403)

    @app.exception_handler(TaskNotFound)
    async def missing(request: Request, exc: Exception) -> Response:
        return Response(status_code=404)

    @app.exception_handler(BundleError)
    async def invalid(request: Request, exc: Exception) -> Response:
        return Response(status_code=422)

    @app.exception_handler(TaskConflict)
    async def conflict(request: Request, exc: Exception) -> Response:
        return Response(status_code=409)

    return app


class _CostlyCalls:
    """Limit the calls that make the core contact GitHub or start a container.

    The count is in memory, so a restarted core starts again from zero.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._used: dict[str, int] = {}
        self._running: set[str] = set()

    @contextmanager
    def one(self, session: str) -> Generator[None]:
        """Call this only for a checked worker. Being told to wait is not counted."""
        with self._lock:
            if session in self._running:
                raise HTTPException(503)  # Trying again later can work.
            used = self._used.get(session, 0)
            if used >= _COSTLY_CALLS:
                raise HTTPException(429)  # Trying again cannot.
            self._used[session] = used + 1
            self._running.add(session)
        try:
            yield
        finally:
            with self._lock:
                self._running.discard(session)

    def forget(self, session: str) -> None:
        with self._lock:
            self._used.pop(session, None)


def _admission(
    approve: Callable[[TaskRequest], str], before_task: Callable[[], None]
) -> Callable[[TaskRequest], str | None]:
    def admit(task: TaskRequest) -> str | None:
        before_task()
        try:
            return approve(task)
        except InspectionUnavailable:
            # Let the engine pace the retry and the runner log it.
            raise OSError("Inspection unavailable") from None
        except RepositoryNotAllowed:
            raise TaskRefused(FOREIGN_REPOSITORY) from None
        except (RepositoryPaused, TaskDenied) as error:
            raise TaskRefused(owner_reason(str(error))) from None
        except RepositoryDenied:
            return None

    return admit


@dataclass(frozen=True)
class _Backend:
    """Every delivery goes through the core's publisher and its shared stop."""

    compute: Compute
    publisher: Publisher
    dependencies: Dependencies | None = None
    costly: _CostlyCalls = field(default_factory=_CostlyCalls)

    @property
    def deadline_seconds(self) -> int | None:
        return self.compute.deadline_seconds

    @property
    def checks(self) -> tuple[str, ...]:
        return self.compute.checks

    def launch(
        self, assignment: Assignment, request: TaskRequest, token: SecretStr
    ) -> None:
        self.compute.launch(assignment, request, token)

    def exited(self, session_id: str) -> bool:
        return self.compute.exited(session_id)

    def stop_calls(self, session_id: str) -> dict[int, int]:
        return self.compute.stop_calls(session_id)

    def delete(self, session_id: str) -> None:
        if self.dependencies is not None:
            self.dependencies.release(session_id)
        self.costly.forget(session_id)
        self.compute.delete(session_id)

    def recover(self, work: Work) -> None:
        self.publisher.recover(work)

    def publish(self, work: Work) -> str | None:
        return self.publisher.publish(work)


def _peer(request: Request) -> str:
    return request.client.host if request.client is not None else ""


def _worker_identity_guard(app: FastAPI) -> None:
    @app.middleware("http")
    async def reject_worker_identity(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if claims_identity(request.headers):
            return Response(status_code=403)
        return await call_next(request)


class Core:
    def __init__(
        self,
        path: Path,
        owner_token: SecretStr,
        policy: RepositoryPolicy,
        github: GitHubApp,
        compute: Compute | CloudSetup,
        routes: Mapping[str, Route],
        *,
        file_limits: FileLimits = DEFAULT_LIMITS,
        chat_routes: Mapping[str, OpenRouter] | None = None,
        access: PrivateAccess | None = None,
        stop: Event | None = None,
        owner_check: Callable[[], Status] | None = None,
        dependencies: Dependencies | None = None,
        before_task: Callable[[], None] = lambda: None,
    ) -> None:
        """Set `stop` to end calls that wait for GitHub when the core stops.

        `before_task` runs before each task starts, also a continued one. It raises
        TaskRefused if the task cannot run, or OSError to try again later.
        """
        key = owner_key(owner_token)
        path = path.resolve()
        self.owner = _surface()
        self.worker = _surface(access)
        _worker_identity_guard(self.worker)

        installation = Installation(path, github)

        def approve(task: TaskRequest) -> str:
            with installation.access() as app:
                return policy.check(app, policy.owner, task.repository).tip

        def continuation_base(number: int) -> tuple[str, str | None]:
            before_task()
            return self.publisher.continuation_base(number)

        engine = TaskEngine(
            path,
            capacity=1,
            admit=_admission(approve, before_task),
            continue_base=continuation_base,
        )
        if access is not None:
            access.bind(engine)
        self.access = access
        self.publisher = Publisher(engine, policy, installation)
        reconciler = None
        if isinstance(compute, CloudSetup):
            compute, reconciler = compute.compose(engine)
        backend = _Backend(compute, self.publisher, dependencies)
        files = Files(engine, file_limits)

        def sweep() -> None:
            if access is not None:
                access.reap()
            files.reap()

        self.runner = Runner(
            engine,
            backend,
            reconciler=reconciler,
            after_sweep=sweep,
        )
        gate = PublicGate(engine, installation, policy.repository, stop or Event())
        gateway = Gateway(
            engine, routes, chat_routes=chat_routes, gate=gate, stop=gate.stop
        )

        _index_routes(self.owner, engine, key, policy.repository)
        _standing_route(self.owner, key, policy.repository, installation, owner_check)
        _owner_routes(self.owner, engine, key, approve, access)

        file_routes(
            self.owner,
            "/tasks/{number:int}/files",
            files,
            _body,
            lambda request: _owner_only(request, key),
        )
        mobile_routes(
            self.owner, key, _body, lambda request: _panel_guard(request, access)
        )
        file_routes(self.worker, TASK_PREFIX + "files", files, _body, _bearer)
        prefix = TASK_PREFIX

        _activity_routes(self.owner, self.worker, files, key)

        costly = backend.costly
        _base_routes(
            self.worker, engine, policy, installation, path.parent, dependencies, costly
        )
        _worker_posts(self.worker, engine, gateway, prefix, costly, access)


def _base_routes(
    app: FastAPI,
    engine: TaskEngine,
    policy: RepositoryPolicy,
    installation: Installation,
    folder: Path,
    dependencies: Dependencies | None,
    costly: _CostlyCalls,
) -> None:
    @contextmanager
    def mirrored(
        number: int, session: str, token: str
    ) -> Generator[tuple[Path, str, str]]:
        """Fetch the history of a checked worker's task, with its two commits.

        The second one is the first task's commit on the default branch.
        """
        assigned = engine.assignment(number)
        if assigned is None or assigned.repository != policy.repository:
            raise SessionDenied
        first = engine.assignment(assigned.root)
        if first is None:
            raise SessionDenied
        with TemporaryDirectory(dir=folder) as root:
            try:
                with installation.access() as github:
                    mirror = policy.prepare(
                        github,
                        policy.owner,
                        assigned.repository,
                        Path(root),
                        assigned.base,
                        continuation=(assigned.ref, first.base)
                        if assigned.continued
                        else None,
                    )
            except (RepositoryPaused, TaskDenied) as error:
                # The task cannot start, so end it now and say why.
                reason = owner_reason(str(error))
                engine.refuse_active(number, session, token, reason)
                raise
            yield mirror.path, assigned.base, first.base

    @app.get(TASK_PREFIX + "base")
    def base(number: int, session: str, request: Request) -> Response:
        token = _bearer(request)
        engine.check_worker(number, session, token)
        with (
            costly.one(session),
            mirrored(number, session, token) as (path, assigned, _),
        ):
            data = export_base(path, assigned, max_bytes=MAX_BASE_BYTES)
        engine.check_worker(number, session, token)
        return _bytes(data)

    if dependencies is not None:
        _package_routes(app, engine, dependencies, mirrored, costly)


def _bytes(data: bytes) -> Response:
    return Response(
        data,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


# How much of a package waits for a slow worker.
_PART = 1 << 20


class _PackageReply(Response):
    """Send a file in parts, and count it as open until the worker has read it."""

    def __init__(self, file: PackageFile) -> None:
        super().__init__(headers={"Cache-Control": "no-store"})
        self._file = file
        self.headers["Content-Length"] = str(len(file.data))
        self.headers["Content-Type"] = "application/octet-stream"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        start = {"type": "http.response.start", "status": 200}
        part = {"type": "http.response.body", "more_body": True}
        try:
            await send(start | {"headers": self.raw_headers})
            for at in range(0, len(self._file.data), _PART):
                await send(part | {"body": self._file.data[at : at + _PART]})
            await send(part | {"body": b"", "more_body": False})
        finally:
            self._file.done()


def _package_routes(
    app: FastAPI,
    engine: TaskEngine,
    dependencies: Dependencies,
    mirrored: Callable[[int, str, str], AbstractContextManager[tuple[Path, str, str]]],
    costly: _CostlyCalls,
) -> None:
    @app.get(TASK_PREFIX + "packages")
    def packages(number: int, session: str, request: Request) -> dict[str, str]:
        """Download what the lockfiles pin. This can take ten minutes."""
        token = _bearer(request)
        check = partial(engine.check_worker, number, session, token)
        check()
        if (known := dependencies.listing(session)) is not None:
            return known
        try:
            with costly.one(session):
                with mirrored(number, session, token) as commits:
                    chosen = dependencies.select(*commits)
                return dependencies.hold(session, chosen, check)
        except PackageRefused as error:
            # A retry cannot help, so end the task now and say why.
            engine.refuse_active(number, session, token, owner_reason(str(error)))
            raise

    @app.get(TASK_PREFIX + "packages/{digest}")
    def package(number: int, session: str, digest: str, request: Request) -> Response:
        token = _bearer(request)
        engine.check_worker(number, session, token)
        file = dependencies.read(session, digest)
        try:
            engine.check_worker(number, session, token)
        except BaseException:
            file.done()
            raise
        return _PackageReply(file)


def _activity_routes(owner: FastAPI, listener: FastAPI, files: Files, key: str) -> None:
    @owner.get("/tasks/{number:int}/activity")
    def reports(number: int, request: Request, response: Response) -> dict[str, object]:
        _owner_only(request, key)
        response.headers.update(INERT_HEADERS)
        return activity.feed(files, number)

    @listener.post(TASK_PREFIX + "activity")
    async def report(number: int, session: str, request: Request) -> Response:
        token = _bearer(request)
        worker = session, token

        def authorize() -> None:
            with files.engine.activity_access(number, worker):
                pass

        await run_in_threadpool(authorize)
        data = await _body(request, activity.MAX_BODY)
        try:
            entry = activity.parse(data, token)
        except (ValueError, RecursionError):
            raise HTTPException(400) from None
        await run_in_threadpool(activity.append, files, number, worker, entry)
        return Response(status_code=200)


def _owner_only(request: Request, key: str) -> None:
    if not compare_digest(_bearer(request), key):
        raise HTTPException(401)


def _trusted_boundary(app: FastAPI, access: PrivateAccess) -> None:
    @app.middleware("http")
    async def trusted_owner_boundary(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if claims_identity(request.headers):
            try:
                request.state.owner = access.verify(
                    request.headers, peer=_peer(request), surface="owner"
                )
            except AccessDenied:
                return Response(status_code=403)
        return await call_next(request)


def _boundary_owner(request: Request, access: PrivateAccess) -> str:
    owner: object = getattr(request.state, "owner", None)
    if type(owner) is str:
        return owner
    verified = access.verify(request.headers, peer=_peer(request), surface="owner")
    request.state.owner = verified
    return verified


def _panel_guard(request: Request, access: PrivateAccess | None) -> None:
    """A browser reaches a private core only through its owner-only route."""
    if access is not None:
        _boundary_owner(request, access)


def _access_routes(
    app: FastAPI, key: str, access: PrivateAccess, engine: TaskEngine
) -> None:
    @app.get("/tasks/{number:int}/access/session")
    def active_session(number: int, request: Request) -> dict[str, str]:
        _boundary_owner(request, access)
        _owner_only(request, key)
        task = engine.get(number)
        if task.state not in ACTIVE_STATES or task.session_id is None:
            raise TaskConflict("no active session")
        return {"session": task.session_id}

    @app.post("/tasks/{number:int}/sessions/{session}/access", status_code=201)
    async def open_access(
        number: int, session: str, request: Request
    ) -> dict[str, object]:
        owner = _boundary_owner(request, access)
        _owner_only(request, key)
        try:
            payload = AccessRequest.model_validate_json(
                await _body(request, JSON_LIMIT)
            )
        except ValidationError:
            raise HTTPException(422) from None
        grant = await run_in_threadpool(
            access.open_verified,
            owner,
            number=number,
            session=session,
            request=payload,
        )
        return {
            "connection": grant.connection,
            "kind": grant.kind.value,
            "port": grant.port,
        }

    @app.get("/tasks/{number:int}/sessions/{session}/access/{connection}")
    def check_access(
        number: int, session: str, connection: str, request: Request
    ) -> dict[str, bool]:
        owner = _boundary_owner(request, access)
        _owner_only(request, key)
        access.check_verified(
            owner,
            number=number,
            session=session,
            connection=connection,
        )
        return {"connected": True}

    @app.delete(
        "/tasks/{number:int}/sessions/{session}/access/{connection}",
        status_code=204,
    )
    def close_access(
        number: int, session: str, connection: str, request: Request
    ) -> Response:
        owner = _boundary_owner(request, access)
        _owner_only(request, key)
        access.disconnect_verified(
            owner,
            number=number,
            session=session,
            connection=connection,
        )
        return Response(status_code=204)


def _index_routes(app: FastAPI, engine: TaskEngine, key: str, repository: str) -> None:
    @app.get("/tasks")
    def tasks(
        request: Request, before: int | None = None, limit: int = 25
    ) -> dict[str, object]:
        _owner_only(request, key)
        if not 1 <= limit <= 100 or (before is not None and not 0 < before < 2**63):
            raise HTTPException(422)
        return engine.task_page(before, limit, repository)

    @app.get("/spend/today")
    def today(request: Request) -> dict[str, object]:
        _owner_only(request, key)
        day, limit, used = engine.today()
        return dict(day=day, limit_cents=limit, used_cents=used)

    @app.get("/repositories")
    def repositories(request: Request) -> dict[str, list[str]]:
        _owner_only(request, key)
        return {"repositories": [repository]}


def _standing_route(
    app: FastAPI,
    key: str,
    repository: str,
    installation: Installation,
    owner_check: Callable[[], Status] | None,
) -> None:
    @app.get("/repositories/status")
    def standing(request: Request) -> dict[str, object]:
        """Say why the repository is paused and how long the owner's check counts."""
        _owner_only(request, key)
        status = owner_check() if owner_check else Status(None, None)
        paused = status.problem or installation.pause_after(status.checked_at)
        return {
            "repository": repository,
            "stopped": installation.stopped,
            "paused": owner_reason(paused) if paused else None,
            "checked_until": when(status.until) if status.until else None,
        }


def _event_routes(app: FastAPI, engine: TaskEngine, key: str) -> None:
    @app.get("/tasks/{number:int}/events")
    def updates(number: int, request: Request, after: int = 0) -> dict[str, object]:
        _owner_only(request, key)
        if not 0 <= after < 2**63:
            raise HTTPException(422)
        rows, spent = engine.updates(number, after)
        return {"events": [row.model_dump() for row in rows], "spent_cents": spent}

    @app.get("/tasks/{number:int}/delivery")
    def pending(number: int, request: Request) -> dict[str, str]:
        _owner_only(request, key)
        if number < 2**63 and (item := engine.inbox.pending(number, "owner")):
            return item
        raise TaskNotFound

    @app.post("/tasks/{number:int}/delivery/{item}")
    def acknowledge(number: int, item: str, request: Request) -> Response:
        _owner_only(request, key)
        if number >= 2**63 or not engine.inbox.ack(number, "owner", item):
            raise TaskNotFound
        return Response(status_code=204)


def _continuation_route(app: FastAPI, engine: TaskEngine, key: str) -> None:
    @app.post("/tasks/{number:int}/continue", status_code=201)
    async def continue_task(number: int, request: Request) -> dict[str, int]:
        _owner_only(request, key)
        try:
            body = _Continuation.model_validate_json(await _body(request, JSON_LIMIT))
            task = TaskRequest.model_validate(body.model_dump(exclude={"context"}))
        except ValidationError:
            raise HTTPException(422) from None
        try:
            queued = await run_in_threadpool(
                engine.continue_task, number, task, context=body.context, origin="owner"
            )
        except TaskConflict as error:
            raise HTTPException(409, str(error)) from None
        except OSError:
            raise HTTPException(
                503,
                "Cannot check the branch or the model key now. No task was created. "
                "Try again later.",
            ) from None
        return {"number": queued.number}


class _Continuation(TaskRequest):
    context: str = Field(min_length=1, repr=False)


def _owner_routes(
    app: FastAPI,
    engine: TaskEngine,
    key: str,
    approve: Callable[[TaskRequest], str],
    access: PrivateAccess | None = None,
) -> None:
    if access is not None:
        _trusted_boundary(app, access)

    @app.get("/tasks/{number:int}")
    def status(number: int, request: Request) -> TaskView:
        _owner_only(request, key)
        return engine.view(number)

    _event_routes(app, engine, key)

    @app.post("/tasks/{number:int}/extend")
    async def extend(number: int, request: Request) -> TaskView:
        _owner_only(request, key)
        try:
            change = Extension.model_validate_json(await _body(request, JSON_LIMIT))
        except ValidationError:
            raise HTTPException(422) from None
        task = await run_in_threadpool(engine.extend, number, change.seconds)
        return task.view

    @app.post("/tasks/{number:int}/cancel")
    def cancel(number: int, request: Request) -> TaskView:
        _owner_only(request, key)
        return cancel_task(engine, access, number).view

    if access is not None:
        _access_routes(app, key, access, engine)

    _continuation_route(app, engine, key)

    @app.post("/tasks", status_code=201)
    async def submit(request: Request) -> dict[str, int]:
        _owner_only(request, key)
        try:
            task = TaskRequest.model_validate_json(await _body(request, JSON_LIMIT))
        except ValidationError:
            raise HTTPException(422) from None
        try:
            await run_in_threadpool(approve, task)
        except (RepositoryPaused, TaskDenied) as error:
            raise HTTPException(409, owner_reason(str(error))) from None
        queued = await run_in_threadpool(engine.submit, task, origin="owner")
        return {"number": queued.number}


def _model_payload(data: bytes) -> object:
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise HTTPException(422) from None


def _report(
    engine: TaskEngine, action: str, number: int, session: str, token: str, data: bytes
) -> State:
    """Handle the short messages of a worker about its own task."""
    if action == "log":
        return engine.worker_log(number, session, token, data)
    if action not in ("stop", "checked"):
        return engine.worker_contact(number, session, token, Signal[action.upper()])
    report = engine.worker_stopped if action == "stop" else engine.record_checked
    try:
        return report(number, session, token, data)
    except ValueError:  # Not a fixed reason or a commit, so nothing changed.
        raise HTTPException(422) from None


def _worker_posts(
    app: FastAPI,
    engine: TaskEngine,
    gateway: Gateway,
    prefix: str,
    costly: _CostlyCalls,
    access: PrivateAccess | None = None,
) -> None:
    async def reap() -> None:
        if access is not None:
            await run_in_threadpool(access.reap)

    @app.post(prefix + "{action}")
    async def dispatch(
        number: int, session: str, action: str, request: Request
    ) -> dict[str, str]:
        try:
            limits = {
                "log": 1024,
                "stop": 1024,
                "checked": 40,
                "ready": 0,
                "heartbeat": 0,
                "model": gateway.request_bytes,
                "checkpoint": MAX_BASE_BYTES,
                "result": MAX_BASE_BYTES,
            }
            if action not in limits:
                raise HTTPException(404)
            token = _bearer(request)
            args = (number, session, token)
            await run_in_threadpool(engine.check_worker, *args)
            if action in ("checkpoint", "result"):
                save = (
                    engine.save_checkpoint
                    if action == "checkpoint"
                    else engine.accept_work
                )
                with costly.one(session), TemporaryFile(buffering=0) as stream:
                    await _receive(request, stream, limits[action])
                    stream.seek(0)
                    task = await run_in_threadpool(
                        save,
                        *args,
                        stream,
                        max_bytes=MAX_BASE_BYTES,
                        max_commits=1,
                    )
                    if action == "result":
                        await reap()
                    return {"state": task.state}
            data = await _body(request, limits[action])
            if action == "model":
                payload = _model_payload(data)
                text = await run_in_threadpool(gateway.complete, *args, payload)
                return {"text": text}
            state = await run_in_threadpool(_report, engine, action, *args, data)
            if state not in ACTIVE_STATES:
                await reap()
            return {"state": state}
        except (TaskConflict, ModelRefused, ChangeRefused):
            await reap()
            raise
