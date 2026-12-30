"""One core for real work on the sandbox repository, with one of two workers.

This process holds both service credentials. Workers never receive them.
"""

import json
import os
import secrets
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from contextlib import closing, nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from typing import Annotated, Any, Literal, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import ErrorDetails

from outpost.adapters.compute.docker import REAL as CONTAINER
from outpost.adapters.compute.docker import DockerError, require_images
from outpost.adapters.github import RepositoryDenied
from outpost.adapters.github_live import installation, refuse_outpost
from outpost.adapters.github_reads import AppAccess, OwnerView, read_as_owner
from outpost.adapters.openrouter import OpenRouter
from outpost.adapters.openrouter_live import (
    REAL_KEY,
    KeyRejected,
    KeyRule,
    LiveRouter,
    check_key,
    check_route,
)
from outpost.db.lock import CoreRunning, core_lock
from outpost.features.dependencies import Dependencies
from outpost.features.files import DEFAULT_LIMITS, FileLimits
from outpost.features.identity import IdentityDenied, create_gateway_identity
from outpost.features.installation import stop_marker
from outpost.features.keep_awake import KeepAwake
from outpost.features.live_policy import LiveRules
from outpost.features.local import LocalCompute
from outpost.features.owner_check import (
    CheckRunning,
    OwnerCheck,
    Status,
    Subject,
    discard_check,
    record_check,
    when,
)
from outpost.features.packages import PackageCache
from outpost.features.repo_check import Approvals, Result, check_repository
from outpost.features.repositories import RepositoryPolicy
from outpost.features.runner import Compute
from outpost.features.tasks import TaskEngine
from outpost.kernel.chat import unique_fields
from outpost.kernel.images import Environment
from outpost.kernel.layout import DATABASE
from outpost.kernel.redaction import redact as _redact
from outpost.kernel.spending import REAL_REPOSITORY, SpendingLimits
from outpost.kernel.tasks import MAX_INT32, Repository, TaskRefused, owner_reason
from outpost.kernel.validation import slug_text
from outpost.private import (
    private_directory,
    private_regular,
    replace_private_file,
)
from outpost.service import run_core
from outpost.surfaces.cli.client import read_token
from outpost.surfaces.discord import (
    DEFAULT_CENTS,
    DEFAULT_SECONDS,
    ID,
    DiscordConfig,
)
from outpost.worker.real import TOOLS as REAL_TOOLS
from outpost.worker.tools import TOOLS

QUEUE = DATABASE
OWNER_TOKEN = "owner-token"
APP_KEY = "app.pem"
DISCORD_TOKEN = "discord-token"
PACKAGES = "packages"
_LOCAL = "127.0.0.1"
_WARN_SECONDS = 2 * 3600
# The worker listener's certificate lasts one day. Stop before it expires.
_RUN_SECONDS = 23 * 3600
# How often to confirm zero retention, and how long to work without an answer.
_ROUTE_SECONDS = 3600
_ROUTE_RETRY_SECONDS = 60
_ROUTE_GRACE_SECONDS = 600
# How long one check of the key may hold up the queue.
_KEY_SECONDS = 20
# No reply, or one that is cut or malformed. A plain ValueError is a real refusal.
_NO_ANSWER = (OSError, json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError)
Amount = Annotated[int, Field(gt=0, le=MAX_INT32)]


class SetupError(Exception):
    """A fixed message for the owner. Never includes file contents."""


@dataclass(frozen=True)
class Profile:
    """What the worker, the model route and the key must agree on."""

    tools: str
    output_tokens: int
    real_repository: bool = False
    limits: SpendingLimits | None = None
    key: KeyRule | None = None
    # The model and its base price in cents, on which the limits rest.
    model: str | None = None
    prices: tuple[int, int] | None = None
    # For a Discord task, unless the owner sets others.
    task_seconds: int = DEFAULT_SECONDS
    task_cents: int = DEFAULT_CENTS
    # The container ends then, so a longer task could never use its time.
    most_seconds: int | None = None

    def __post_init__(self) -> None:
        if self.real_repository and (self.limits is None or self.key is None):
            raise SetupError("A real repository needs its spending limits and key rule")


DISPOSABLE = Profile(TOOLS, 1024)
REAL = Profile(
    REAL_TOOLS,
    REAL_REPOSITORY.output_tokens,
    True,
    REAL_REPOSITORY,
    REAL_KEY,
    "anthropic/claude-haiku-5.5",
    (10, 50),
    45 * 60,
    REAL_REPOSITORY.task_cents,
    CONTAINER.seconds,
)
WORKERS: dict[str, Profile] = {"disposable": DISPOSABLE, "real": REAL}
# Every repository that a core may work on, by name and by GitHub's own ID, with the
# workers that the owner may choose for it. Another one needs the owner's approval.
SERVED = {("virajxp1/outpost-sandbox", 1507786477): WORKERS}


class DiscordSettings(BaseModel):
    """The bot token stays in its own file. Limits apply to each Discord task."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    owner: ID
    channel: ID
    time_limit_seconds: Amount | None = None  # The worker's profile has defaults.
    budget_cents: Amount | None = None


class Settings(BaseModel):
    """Prices are USD cents per million tokens. The daily limit is USD cents."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    repository: Repository
    app_id: int = Field(gt=0)
    installation_id: int = Field(gt=0)
    model: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    input_price: Amount
    output_price: Amount
    daily_cents: Amount
    files: FileLimits = DEFAULT_LIMITS
    discord: DiscordSettings | None = None
    repo_check: Approvals | None = None
    # Required to serve, but not to check a repository. Never guess it.
    worker: Literal["disposable", "real"] | None = None
    environment: Environment | None = None  # Only for the real worker.

    @field_validator("environment", mode="before")
    @classmethod
    def lists(cls, value: object) -> object:
        """JSON has no tuples, and strict fields accept no list for one."""
        if not isinstance(value, dict):
            return value
        fields = cast(dict[str, object], value)
        return {
            name: tuple(cast(list[object], item)) if isinstance(item, list) else item
            for name, item in fields.items()
        }

    @field_validator("model")
    @classmethod
    def model_slug(cls, value: str) -> str:
        parsed = slug_text(value, segments=2)
        if parsed is None:
            raise ValueError("invalid model")
        return parsed

    @field_validator("provider")
    @classmethod
    def provider_slug(cls, value: str) -> str:
        parsed = slug_text(value, segments=None)
        if parsed is None:
            raise ValueError("invalid provider")
        return parsed

    @model_validator(mode="after")
    def disposable(self) -> Self:
        refuse_outpost(self.repository)
        return self

    def subject(self, approvals: Approvals) -> Subject:
        return Subject(
            self.repository,
            approvals.repository_id,
            self.app_id,
            self.installation_id,
            approvals,
        )


def _field(item: ErrorDetails) -> str:
    """Name a wrong setting. The environment's own rules never quote a value."""
    name = ".".join(map(str, item["loc"]))
    if item["type"] == "value_error" and item["loc"][:1] == ("environment",):
        return f"{name} ({item['msg'].removeprefix('Value error, ')})"
    if item["type"] == "literal_error":  # Lists only the values that we accept.
        return f"{name} ({item['msg']})"
    return name


def explain(error: BaseException) -> str:
    """Name the cause with fixed text and field names, never values."""
    match error:
        case (
            SetupError()
            | RepositoryDenied()
            | CoreRunning()
            | CheckRunning()
            | DockerError()
        ):
            return _redact(str(error))
        case ValidationError():
            fields = {_field(item) for item in error.errors()}
            return f"Check live.json: {', '.join(sorted(fields)) or 'repository'}"
        case FileNotFoundError() if error.filename:
            return f"Missing {Path(os.fsdecode(error.filename)).name}"
        case OSError() if error.errno is None and error.args:
            return _redact(str(error))  # Adapters raise these with fixed text.
        case ValueError() if type(error) is ValueError:
            return _redact(str(error))
        case _:
            return type(error).__name__


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
    except ValueError:
        raise SetupError(f"{path.name} is not valid JSON") from None


def load(root: Path) -> Settings:
    if not private_directory(root):
        raise SetupError(f"Only you may have access to {root.name} (chmod 700)")
    return Settings.model_validate(_json(root / "live.json"))


def check(root: Path, repository: str) -> tuple[Result, float | None]:
    """Check one repository against the core's settings. Change nothing on GitHub.

    Save the result if the core works on this repository. Return the time until
    which it counts.
    """
    config = load(root)
    _key(root / APP_KEY)
    app = AppAccess(config.installation_id, config.app_id, root / APP_KEY)
    owner = OwnerView(read_as_owner)
    look = partial(
        check_repository,
        repository,
        config.repository,
        config.repo_check,
        owner,
        app,
    )
    if repository != config.repository:
        return look(), None
    if config.repo_check is None:
        discard_check(root)  # The settings no longer confirm the repository.
        return look(), None
    return record_check(root, config.subject(config.repo_check), look)


def _secret(path: Path) -> SecretStr:
    path.lstat()  # Report a missing file by name.
    try:
        return read_token(path)
    except ValueError:
        raise SetupError(
            f"{path.name} must hold one secret and be readable only by you (chmod 600)"
        ) from None


def _discord(root: Path, config: Settings, profile: Profile) -> DiscordConfig | None:
    wanted = config.discord
    if wanted is None:
        return None
    cents = wanted.budget_cents or profile.task_cents
    if profile.limits is not None and cents > (most := profile.limits.task_cents):
        raise SetupError(
            f"Check live.json: discord.budget_cents must be at most {most}"
        )
    if cents > config.daily_cents:
        raise SetupError("Check live.json: discord.budget_cents exceeds daily_cents")
    seconds = wanted.time_limit_seconds or profile.task_seconds
    if profile.most_seconds is not None and seconds > profile.most_seconds:
        raise SetupError(
            "Check live.json: discord.time_limit_seconds must be at most "
            f"{profile.most_seconds}"
        )
    return DiscordConfig(
        wanted.owner,
        wanted.channel,
        _secret(root / DISCORD_TOKEN),
        seconds,
        cents,
    )


def _key(path: Path) -> None:
    try:
        private_regular(path)
    except FileNotFoundError:
        raise SetupError(f"Missing {path.name}") from None
    except PermissionError:
        raise SetupError(
            f"{path.name} must be a regular file readable only by you (chmod 600)"
        ) from None


def _owner(root: Path) -> SecretStr:
    path = root / OWNER_TOKEN
    if path.is_symlink():
        return _secret(path)
    if path.exists():
        try:
            return _secret(path)
        except SetupError:
            if path.is_dir():
                raise
            path.unlink()
    replace_private_file(path, (secrets.token_hex(32) + "\n").encode())
    return _secret(path)


def _packages(root: Path) -> PackageCache:
    try:
        return PackageCache(root / PACKAGES)
    except PermissionError:
        raise SetupError(
            f"Only you may have access to {PACKAGES} and its folders (chmod 700)"
        ) from None


def _certificate(folder: Path) -> tuple[Path, Path, str]:
    """Create the worker listener's identity for this run and return its pin."""
    try:
        identity = create_gateway_identity(folder / "identity", days=1)
    except IdentityDenied as error:
        raise SetupError(str(error)) from None
    return identity.cert, identity.key, identity.pin


def _route(
    key: SecretStr,
    config: Settings,
    accept_limits: Callable[[str], None] | None,
    profile: Profile,
) -> OpenRouter:
    if profile.real_repository and accept_limits is not None:
        raise SetupError("A real repository cannot use a key with other limits")
    check_key(key, accept_limits, rule=profile.key)
    check_route(key, config.model, config.provider)
    prices = (config.input_price, config.output_price)
    return OpenRouter(
        config.provider,
        True,
        profile.tools,
        profile.output_tokens,
        *prices,
        # A token is at least one byte, so this never undercounts the text.
        lambda data: len(data.encode()),
        LiveRouter(key, *prices),
        profile.limits,
    )


def _bounded(ask: Callable[[Event], None], stop: Event) -> None:
    """Ask on another thread, because nothing can interrupt a connect.

    A stalled call stays behind and ends as soon as it has connected.
    """
    answer, abort = Future[None](), Event()

    def run() -> None:
        try:
            answer.set_result(ask(abort))
        except Exception as error:
            answer.set_exception(error)

    Thread(target=run, daemon=True).start()
    deadline = monotonic() + _KEY_SECONDS
    try:
        while not answer.done():
            if stop.wait(0.05) or monotonic() > deadline:
                raise TimeoutError
        answer.result()
    finally:
        abort.set()


def _key_check(
    key: SecretStr, rule: KeyRule | None, *, accepted: bool, stop: Event
) -> Callable[[], None]:
    """Repeat the start's check of the key, because its owner can change it."""

    def accept(_: str) -> None: ...

    def ask(abort: Event) -> None:
        check_key(key, accept if accepted else None, rule=rule, abort=abort)

    def check() -> None:
        try:
            _bounded(ask, stop)
        except KeyRejected as error:
            raise TaskRefused(str(error)) from None
        except _NO_ANSWER:
            raise OSError("OpenRouter could not confirm the key's limits") from None
        except ValueError as error:
            raise TaskRefused(owner_reason(str(error))) from None

    return check


def _served(config: Settings) -> tuple[Subject, Profile]:
    """Refuse any other repository. GitHub's reply must show the same ID."""
    if config.repo_check is None:
        raise SetupError(
            "Set repo_check.repository_id in live.json. See the setup steps"
        )
    subject = config.subject(config.repo_check)
    workers = SERVED.get((subject.repository, subject.repository_id))
    if workers is None:
        names = " or ".join(f"{name} with ID {number}" for name, number in SERVED)
        raise SetupError(
            f"Outpost works only on {names}. Correct repository "
            "and repo_check.repository_id in live.json"
        )
    return subject, _worker(config, workers)


def _worker(config: Settings, workers: Mapping[str, Profile]) -> Profile:
    """Take the worker that the owner names. Never derive it from other settings."""
    if config.worker is None:
        raise SetupError(
            'Set worker in live.json to "disposable" or "real". See the setup steps'
        )
    profile = workers.get(config.worker)
    if profile is None:
        raise SetupError(f"{config.repository} cannot use worker {config.worker}")
    if profile.real_repository and config.environment is None:
        raise SetupError("Check live.json: worker is real, so add environment")
    if not profile.real_repository and config.environment is not None:
        raise SetupError("Check live.json: worker is disposable, so remove environment")
    # The higher price of a long request is a fixed multiple of this one.
    if profile.model is not None and config.model != profile.model:
        raise SetupError(f"Check live.json: model must be {profile.model}")
    prices = (config.input_price, config.output_price)
    if profile.prices is not None and prices != profile.prices:
        wanted = "input_price must be {} and output_price {}".format(*profile.prices)
        raise SetupError(f"Check live.json: {wanted}")
    limits = profile.limits
    if limits is not None and config.daily_cents > limits.daily_cents:
        raise SetupError(
            f"Check live.json: daily_cents must be at most {limits.daily_cents}"
        )
    return profile


class _Notices:
    """Tell the owner before the saved check ends, and when it does."""

    def __init__(self, owner_check: OwnerCheck, notify: Callable[[str], None]) -> None:
        self._check = owner_check
        self._notify = notify
        self._told: tuple[str, object] | None = None

    def __call__(self) -> None:
        status = self._check.status()
        if status.problem is not None:
            news, text = ("paused", status.problem), f"Paused. {status.problem}"
        else:
            assert status.until is not None
            soon = status.until - time.time() < _WARN_SECONDS
            # The end moves by moments with the clock, so compare whole minutes.
            news = ("soon" if soon else "counts", round(status.until / 60))
            text = f"The repository check counts until {when(status.until)}"
            text += ". Run it again before then" if soon else ""
        if news != self._told:
            self._told = news
            self._notify(text)


def _serve_until(
    stop: Event,
    checked: float,
    confirm: Callable[[], None],
    tick: Callable[[], None] = lambda: None,
) -> None:
    """Return at either end. Raise once the provider may retain prompts.

    Pass the time of the first check of the route.
    """
    # Compare clock times, since a wait pauses while a laptop sleeps.
    due, failing = checked + _ROUTE_SECONDS, None
    while not stop.wait(1) and (now := time.time()) < checked + _RUN_SECONDS:
        tick()
        if now < due:
            continue
        try:
            confirm()
        except _NO_ANSWER:
            failing = now if failing is None else failing
            if now - failing >= _ROUTE_GRACE_SECONDS:
                raise SetupError(
                    "OpenRouter could not confirm zero retention. Check the key and "
                    "the connection, then start again"
                ) from None
            due = now + _ROUTE_RETRY_SECONDS
        else:
            due, failing = now + _ROUTE_SECONDS, None


def run(
    root: Path,
    stop: Event,
    ready: Callable[[str], None],
    *,
    accept_limits: Callable[[str], None] | None = None,
    locked: bool = False,
    commands: bool = True,
    notify: Callable[[str], None] = lambda _: None,
) -> None:
    """Serve until stop is set. Call ready with the owner URL once it answers.

    notify gets each change of how long the owner's check counts.

    accept_limits is the owner's override in check_key. Without commands, check
    the Discord settings but take no work from the channel.
    """
    config = load(root)
    subject, profile = _served(config)
    _key(root / APP_KEY)
    discord = _discord(root, config, profile)
    require_images(*([config.environment.image] if config.environment else []))
    path = root / QUEUE
    if stop.is_set():
        raise SetupError("Stopped before starting")
    if stop_marker(path).exists():
        raise SetupError("An earlier run stopped GitHub access. See the setup steps")
    # Hold the queue before any service call, so a second core cannot race us.
    lock = nullcontext() if locked else core_lock(path)
    with lock:
        _run_locked(
            root,
            config,
            subject,
            profile,
            path,
            stop,
            ready,
            accept_limits,
            discord if commands else None,
            notify,
        )


def _start_core(
    path: Path,
    owner: SecretStr,
    policy: RepositoryPolicy,
    github: Any,
    backend: Compute,
    route: OpenRouter,
    cert: Path,
    key: Path,
    stop: Event,
    started: Future[tuple[int, int]],
    model: str,
    files: FileLimits,
    discord: DiscordConfig | None,
    owner_check: Callable[[], Status],
    dependencies: Dependencies | None,
    before_task: Callable[[], None],
) -> Future[None]:
    core: Future[None] = Future()

    def serve_core() -> None:
        if not core.set_running_or_notify_cancel():
            return
        try:
            run_core(
                path,
                owner,
                policy,
                github,
                backend,
                {},
                file_limits=files,
                chat_routes={model: route},
                address=_LOCAL,
                cert=cert,
                key=key,
                stop=stop,
                owner_port=0,
                worker_port=0,
                started=started,
                locked=True,
                discord=discord,
                owner_check=owner_check,
                dependencies=dependencies,
                before_task=before_task,
            )
        except BaseException as error:
            core.set_exception(error)
        else:
            core.set_result(None)

    Thread(target=serve_core, daemon=True).start()
    return core


def _wait_core(core: Future[None]) -> None:
    try:
        core.result(timeout=30)
    except TimeoutError:
        raise SetupError("The core did not stop in time") from None


def _run_locked(
    root: Path,
    config: Settings,
    subject: Subject,
    profile: Profile,
    path: Path,
    stop: Event,
    ready: Callable[[str], None],
    accept_limits: Callable[[str], None] | None,
    discord: DiscordConfig | None,
    notify: Callable[[str], None],
) -> None:
    if stop.is_set():
        raise SetupError("Stopped before starting")
    owner_check = OwnerCheck(root, subject, clock=lambda: time.time())
    if (problem := owner_check.status().problem) is not None:
        raise SetupError(problem)
    name, number = subject.repository, subject.repository_id
    policy = RepositoryPolicy(name.split("/")[0], name, number)
    owner = _owner(root)
    checked = time.time()
    environment = config.environment
    # The core and the worker must agree on the folders, so take both from here.
    dependencies = (
        Dependencies(_packages(root), environment.folders) if environment else None
    )
    # Read once, so that the core uses exactly the key that it checked.
    router_key = _secret(root / "router-key")
    route = _route(router_key, config, accept_limits, profile)
    if stop.is_set():
        raise SetupError("Stopped before starting")
    TaskEngine(path).set_daily_budget(config.daily_cents)
    app = (config.installation_id, config.app_id, root / APP_KEY, name, number)
    rules = LiveRules(subject, owner_check, stop)
    started: Future[tuple[int, int]] = Future()
    # Order matters: stop the core, then its workers, then GitHub access.
    with TemporaryDirectory() as folder, installation(*app, rules) as github:
        if stop.is_set():
            raise SetupError("Stopped before starting")
        cert, key, pin = _certificate(Path(folder))
        backend = KeepAwake(
            LocalCompute(
                lambda: (_LOCAL, started.result()[1]),
                pin,
                live_model=config.model,
                real_repository=profile.real_repository,
                environment=environment,
            )
        )
        notices = _Notices(owner_check, notify)

        def tick() -> None:
            backend.check()
            notices()

        with closing(backend):
            core = _start_core(
                path,
                owner,
                policy,
                github,
                backend,
                route,
                cert,
                key,
                stop,
                started,
                config.model,
                config.files,
                discord,
                owner_check.status,
                dependencies,
                _key_check(
                    router_key,
                    profile.key,
                    accepted=accept_limits is not None,
                    stop=stop,
                ),
            )
            try:
                try:
                    port = started.result(timeout=30)[0]
                except TimeoutError:
                    raise SetupError("The core did not start in time") from None
                ready(f"http://{_LOCAL}:{port}")
                _serve_until(
                    stop,
                    checked,
                    partial(
                        check_route, router_key, config.model, config.provider, stop
                    ),
                    tick,
                )
                expired = not stop.is_set()
            finally:
                stop.set()
                _wait_core(core)
    if expired:
        raise SetupError("Stopped before the worker certificate expired. Start again")
