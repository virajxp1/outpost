"""Offline owner commands. Load the optional core only for local tasks."""

import sys
from collections.abc import Generator
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Annotated

import typer
from pydantic import ValidationError

from outpost.kernel.tasks import MAX_INT32, TaskConflict, TaskRequest

if TYPE_CHECKING:
    from outpost.db.queue import Task
    from outpost.features.tasks import TaskEngine

app = typer.Typer(add_completion=False, pretty_exceptions_enable=False)
Database = Annotated[Path, typer.Option("--db", help="Path to a private SQLite file.")]


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context, version_flag: Annotated[bool, typer.Option("--version")] = False
) -> None:
    """Manage local Outpost tasks."""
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

        from outpost.features.tasks import TaskEngine, TaskNotFound
    except ModuleNotFoundError as error:
        typer.echo(
            "Local commands require outpost[core]. Use uv run --extra core.", err=True
        )
        raise typer.Exit(1) from error

    try:
        if not create and not path.is_file():
            raise TaskNotFound
        yield TaskEngine(path, create=create, capacity=capacity)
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


def _show(task: "Task") -> None:
    result = f" {task.draft_url}" if task.draft_url else ""
    typer.echo(f"{task.number} {task.state} {task.request.repository}{result}")


@app.command()
def submit(
    repository: str,
    db: Database,
    seconds: Annotated[int, typer.Option()],
    budget_cents: Annotated[int, typer.Option()],
) -> None:
    """Queue a task for OWNER/REPO. Read its prompt from standard input."""
    try:
        request = TaskRequest(
            repository=repository,
            prompt=sys.stdin.read(),
            time_limit_seconds=seconds,
            budget_cents=budget_cents,
        )
    except ValidationError as error:
        fields = ", ".join(str(item["loc"][0]) for item in error.errors())
        raise typer.BadParameter(f"Check task fields: {fields}") from error
    with _open(db, create=True) as engine:
        _show(engine.submit(request))


@app.command()
def status(number: int, db: Database) -> None:
    """Show the saved state and any draft link."""
    with _open(db) as engine:
        _show(engine.get(number))


@app.command()
def cancel(number: int, db: Database) -> None:
    """Cancel a queued or active task before shipping."""
    with _open(db) as engine:
        _show(engine.cancel(number))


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


def main() -> None:
    app()
