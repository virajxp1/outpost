"""Serve one queue as its only writer."""

from collections.abc import Callable, Mapping
from concurrent.futures import Future
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from threading import Event

from pydantic import SecretStr

from outpost.adapters.github import GitHubApp
from outpost.adapters.openrouter import OpenRouter
from outpost.app import Core
from outpost.db.lock import core_lock
from outpost.features.access import AccessCleanupError, PrivateAccess, cancel_task
from outpost.features.dependencies import Dependencies
from outpost.features.files import DEFAULT_LIMITS, FileLimits
from outpost.features.gateway import Route
from outpost.features.owner_check import Status
from outpost.features.reconciliation import CloudSetup
from outpost.features.repositories import RepositoryPolicy
from outpost.features.runner import Compute
from outpost.listeners import serve, startup
from outpost.surfaces.discord import Discord, DiscordConfig, transport


def run_core(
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
    address: str,
    cert: Path,
    key: Path,
    stop: Event,
    owner_port: int,
    worker_port: int,
    started: Future[tuple[int, int]] | None = None,
    locked: bool = False,
    discord: DiscordConfig | None = None,
    owner_check: Callable[[], Status] | None = None,
    dependencies: Dependencies | None = None,
    before_task: Callable[[], None] = lambda: None,
) -> None:
    """Take the queue before restart recovery and keep it until both ports close."""
    lock = nullcontext() if locked else core_lock(path)
    try:
        with startup(started), lock:
            core = Core(
                path,
                owner_token,
                policy,
                github,
                compute,
                routes,
                file_limits=file_limits,
                chat_routes=chat_routes,
                access=access,
                stop=stop,
                owner_check=owner_check,
                dependencies=dependencies,
                before_task=before_task,
            )
            serve(
                core.owner,
                core.worker,
                core.runner,
                address,
                cert,
                key,
                stop,
                owner_port,
                worker_port,
                started,
                Discord(
                    core.runner.engine,
                    discord.owner,
                    discord.channel,
                    policy.repository,
                    transport(discord.token.get_secret_value()),
                    partial(cancel_task, core.runner.engine, access),
                    time_limit_seconds=discord.time_limit_seconds,
                    budget_cents=discord.budget_cents,
                )
                if discord
                else None,
            )
    except BaseException as error:
        if access is not None:
            try:
                access.close()
            except AccessCleanupError as cleanup:
                error.add_note(f"Access cleanup incomplete: {cleanup}")
        raise
    else:
        if access is not None:
            access.close()
