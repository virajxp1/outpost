"""Owner commands. Load the optional core only for a local database."""

import logging
import signal
import sys
from collections.abc import Generator
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import TYPE_CHECKING, Annotated

import typer
from pydantic import ValidationError

from outpost.kernel.tasks import MAX_INT32, State, TaskConflict, TaskRequest, TaskView
from outpost.kernel.validation import slug_text
from outpost.surfaces.cli import files as local_files
from outpost.surfaces.cli.client import Client, ServiceError, read_token

if TYPE_CHECKING:
    from outpost.features.tasks import TaskEngine

app = typer.Typer(add_completion=False, pretty_exceptions_enable=False)
repo = typer.Typer(help="Check repositories before Outpost works on them.")
app.add_typer(repo, name="repo")
Database = Annotated[Path, typer.Option("--db", help="Path to a private SQLite file.")]
LocalDatabase = Annotated[
    Path | None,
    typer.Option("--db", help="Private SQLite file. Use while no core runs."),
]
CoreUrl = Annotated[
    str | None,
    typer.Option("--core", help="Running core, as http://127.0.0.1:PORT."),
]
TokenFile = Annotated[
    Path | None,
    typer.Option(help="Private file with the owner token. Required with --core."),
]
Wait = Annotated[
    bool,
    typer.Option("--wait", help="Wait for the draft. Requires --core."),
]


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context, version_flag: Annotated[bool, typer.Option("--version")] = False
) -> None:
    """Manage Outpost tasks in a local database or a running core."""
    if version_flag:
        typer.echo(f"outpost {version('outpost')}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())


@contextmanager
def _open(
    path: Path, *, create: bool = False, capacity: int | None = None
) -> Generator["TaskEngine", None, None]:
    try:
        from sqlalchemy.exc import SQLAlchemyError

        from outpost.db.lock import CoreRunning, owner_lock
        from outpost.features.tasks import TaskEngine, TaskNotFound
    except ModuleNotFoundError as error:
        typer.echo(
            "Local commands require outpost[core]. Use uv run --extra core.", err=True
        )
        raise typer.Exit(1) from error

    try:
        if not create and not path.is_file():
            raise TaskNotFound
        with owner_lock(path):
            yield TaskEngine(path, create=create, capacity=capacity)
    except CoreRunning:
        typer.echo("A core is using this database. Use --core instead.", err=True)
    except TaskNotFound:
        typer.echo("Task or database not found.", err=True)
    except TaskConflict as error:
        typer.echo(str(error), err=True)
    except (SQLAlchemyError, OSError, ValueError):
        typer.echo(
            "Cannot use task database. Check the file and permissions.", err=True
        )
    else:
        return
    raise typer.Exit(1)


def _show(task: TaskView, *, err: bool = False) -> None:
    result = f" {task.draft_url}" if task.draft_url else ""
    typer.echo(f"{task.number} {task.state} {task.repository}{result}", err=err)
    if task.reason:
        typer.echo(f"Reason: {task.reason}", err=True)


def _client(
    db: Path | None, core: str | None, token_file: Path | None, *, wait: bool = False
) -> Client | None:
    """Choose one queue. The core alone writes to the one it serves."""
    if (db is None) == (core is None):
        raise typer.BadParameter("Use either --db or --core")
    if core is None:
        if token_file is not None or wait:
            raise typer.BadParameter("--token-file and --wait require --core")
        return None
    if token_file is None:
        raise typer.BadParameter("--core requires --token-file")
    try:
        return Client(core, read_token(token_file))
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None


@contextmanager
def _service() -> Generator[None]:
    try:
        yield
    except ServiceError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


def _finish(client: Client, number: int, repository: str | None = None) -> None:
    """Exit 0 only with a draft, so a script can rely on the status alone."""
    task = client.wait(number, repository)
    _show(task)
    if task.state != State.SUCCEEDED:
        typer.echo("Task ended without a draft.", err=True)
        raise typer.Exit(1)


@app.command()
def submit(
    repository: str,
    seconds: Annotated[int, typer.Option(help="Time limit once started.")],
    budget_cents: Annotated[int, typer.Option(help="Model spend limit.")],
    db: LocalDatabase = None,
    core: CoreUrl = None,
    token_file: TokenFile = None,
    wait: Wait = False,
) -> None:
    """Queue a task for OWNER/REPO. Read its prompt from standard input."""
    client = _client(db, core, token_file, wait=wait)
    try:
        request = TaskRequest(
            repository=repository,
            prompt=sys.stdin.read(),
            time_limit_seconds=seconds,
            budget_cents=budget_cents,
        )
    except UnicodeDecodeError:
        raise typer.BadParameter("Prompt must be UTF-8 text") from None
    except ValidationError as error:
        fields = ", ".join(str(item["loc"][0]) for item in error.errors())
        raise typer.BadParameter(f"Check task fields: {fields}") from error
    if client is None:
        assert db is not None
        with _open(db, create=True) as engine:
            _show(engine.submit(request).view)
        return
    with _service():
        task = client.submit(request)
        _show(task, err=wait)
        if wait:
            _finish(client, task.number, task.repository)


@app.command()
def status(
    number: int,
    db: LocalDatabase = None,
    core: CoreUrl = None,
    token_file: TokenFile = None,
    wait: Wait = False,
) -> None:
    """Show the saved state and any draft link."""
    client = _client(db, core, token_file, wait=wait)
    if client is None:
        assert db is not None
        with _open(db) as engine:
            _show(engine.view(number))
        return
    with _service():
        if wait:
            _finish(client, number)
        else:
            _show(client.status(number))


@app.command()
def extend(
    number: int,
    seconds: Annotated[int, typer.Option(min=1, max=MAX_INT32)],
    db: LocalDatabase = None,
    core: CoreUrl = None,
    token_file: TokenFile = None,
) -> None:
    """Add seconds to an active task within its machine lifetime."""
    client = _client(db, core, token_file)
    if client is None:
        assert db is not None
        with _open(db) as engine:
            _show(engine.extend(number, seconds).view)
        return
    with _service():
        _show(client.extend(number, seconds))


@app.command()
def cancel(
    number: int,
    db: LocalDatabase = None,
    core: CoreUrl = None,
    token_file: TokenFile = None,
) -> None:
    """Cancel a queued or active task before shipping."""
    client = _client(db, core, token_file)
    if client is None:
        assert db is not None
        with _open(db) as engine:
            _show(engine.cancel(number).view)
        return
    with _service():
        _show(client.cancel(number))


def _remote(core: str, token_file: Path) -> Client:
    client = _client(None, core, token_file)
    assert client is not None
    return client


RequiredCore = Annotated[
    str, typer.Option("--core", help="Running core at http://127.0.0.1:PORT.")
]
RequiredToken = Annotated[
    Path, typer.Option("--token-file", help="Private owner token file.")
]


@app.command()
def send(
    number: int, path: Path, core: RequiredCore, token_file: RequiredToken
) -> None:
    """Send a regular file under its basename."""
    client = _remote(core, token_file)
    with _service():
        client.send(number, path.name, local_files.read(path))


@app.command()
def files(number: int, core: RequiredCore, token_file: RequiredToken) -> None:
    """List incoming names and byte counts."""
    with _service():
        for name, size in _remote(core, token_file).files(number).items():
            typer.echo(f"{name} {size}")


@app.command()
def fetch(
    number: int,
    name: str,
    destination: Path,
    core: RequiredCore,
    token_file: RequiredToken,
) -> None:
    """Download an incoming file to a new local path."""
    with _service():
        local_files.save(destination, _remote(core, token_file).fetch(number, name))


@app.command()
def budget(
    db: Database,
    set_cents: Annotated[
        int | None,
        typer.Option(min=1, max=MAX_INT32, help="Set the daily limit in USD cents."),
    ] = None,
) -> None:
    """Show the UTC daily limit and usage including pending reservations."""
    with _open(db, create=set_cents is not None) as engine:
        if set_cents is not None:
            engine.set_daily_budget(set_cents)
            typer.echo(f"UTC daily limit set to {set_cents} cents")
            return
        limit, used = engine.daily_usage()
        amount = "unset" if limit is None else f"{limit} cents"
        typer.echo(f"UTC daily limit {amount}, used {used} cents")


@app.command()
def docker_check(
    code: Annotated[
        bool,
        typer.Option(
            "--code", help="Test a scripted Python repair instead of cancellation."
        ),
    ] = False,
) -> None:
    """Check a local Docker worker in a disposable queue."""
    from outpost.adapters.compute.docker import Docker, DockerError
    from outpost.adapters.git import BundleError

    with TemporaryDirectory() as directory:
        path = Path(directory) / "probe.db"
        with _open(path, create=True, capacity=1) as engine:
            from outpost.features.probe import run_probe
            from outpost.features.sessions import SessionDenied

            engine.set_daily_budget(1)
            engine.submit_probe(
                TaskRequest(
                    repository="local/probe",
                    prompt="Fix addition in sum.py" if code else "Check worker contact",
                    budget_cents=1,
                    time_limit_seconds=120,
                )
            )
            try:
                if not run_probe(engine, Docker(), code=code):
                    raise DockerError("could not claim the probe task")
            except (BundleError, DockerError, SessionDenied) as error:
                typer.echo(
                    f"Docker check failed. {error}. "
                    "Check Git, the local daemon and pinned image.",
                    err=True,
                )
                raise typer.Exit(1) from error
    if code:
        typer.echo(
            "Docker check passed. Repair verified, container removed. "
            "Disposable task reached SHIPPING. Nothing published."
        )
        return
    typer.echo(
        "Docker check passed. Worker ready, task cancelled, "
        "access denied and container removed."
    )


@app.command()
def serve(
    directory: Annotated[Path, typer.Argument(help="Private folder with live.json.")],
    live: Annotated[
        bool, typer.Option("--live", help="Approve paid calls and real drafts.")
    ] = False,
    accept_key_limits: Annotated[
        bool,
        typer.Option(
            "--accept-key-limits",
            help="Allow a model key above $1, with a reset or a later expiry.",
        ),
    ] = False,
) -> None:
    """Run a core for the disposable test repository until Ctrl-C."""
    if not live:
        raise typer.BadParameter("Real calls need --live")
    try:
        from outpost import live as core
    except ModuleNotFoundError as error:
        typer.echo("serve requires outpost[core]. Use uv run --extra core.", err=True)
        raise typer.Exit(1) from error
    stop = Event()

    def halt(number: int, frame: object) -> None:
        stop.set()

    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, halt)
    logging.basicConfig()
    root = directory.resolve()

    def ready(url: str) -> None:
        typer.echo(f"--core {url} --token-file {root / core.OWNER_TOKEN}")

    def warn(text: str) -> None:
        typer.echo(text, err=True)

    try:
        limits = warn if accept_key_limits else None
        core.run(root, stop, ready, accept_limits=limits, notify=warn)
    except Exception as error:
        typer.echo(f"Core stopped. {core.explain(error)}", err=True)
        raise typer.Exit(1) from None


@repo.command("status")
def repo_status(core: RequiredCore, token_file: RequiredToken) -> None:
    """Show whether a running core may use its repository, and until when."""
    with _service():
        found = _remote(core, token_file).standing()
    if found.stopped:
        typer.echo(f"STOPPED {found.repository}. See the setup steps.")
    elif found.paused:
        typer.echo(f"PAUSED {found.repository}. {found.paused}")
    else:
        until = found.checked_until
        typer.echo(
            f"READY {found.repository}"
            + (f". The repository check counts until {until}." if until else "")
        )
    if found.stopped or found.paused:
        raise typer.Exit(1)


@repo.command("check")
def repo_check(
    repository: Annotated[str, typer.Argument(metavar="OWNER/REPO")],
    settings: Annotated[
        Path, typer.Option(help="Private folder with live.json and app.pem.")
    ],
) -> None:
    """Say whether a repository is ready. Changes nothing on GitHub.

    Saves the result in the folder if its core works on this repository.
    """
    try:
        from outpost import live as core
        from outpost.features.owner_check import when
        from outpost.features.repo_check import report
        from outpost.kernel.redaction import redact
    except ModuleNotFoundError as error:
        typer.echo(
            "repo check requires outpost[core]. Use uv run --extra core.", err=True
        )
        raise typer.Exit(1) from error
    if slug_text(repository) is None:
        raise typer.BadParameter("Name the repository as OWNER/REPO")
    try:
        result, until = core.check(settings.resolve(), repository)
    except Exception as error:
        typer.echo(f"Not checked. {core.explain(error)}", err=True)
        raise typer.Exit(1) from None
    for line in report(result):
        typer.echo(redact(line))
    if until is not None:
        typer.echo(f"\nThe core accepts this check until {when(until)}.")
    if not result.ready:
        raise typer.Exit(1)


def main() -> None:
    app()
