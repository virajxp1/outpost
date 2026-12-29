"""The fields the repository check reads from GitHub. A missing one refuses."""

import binascii
from base64 import b64decode
from hashlib import sha1, sha256
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, RootModel, ValidationError

from outpost.adapters.github_reads import Unreadable


class Reply(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", hide_input_in_errors=True)


class Account(Reply):
    id: int
    login: str
    type: str


class RepositoryId(Reply):
    id: int


class Repository(RepositoryId):
    full_name: str
    private: bool
    visibility: str
    archived: bool
    disabled: bool
    fork: bool
    default_branch: str
    owner: Account


class Commit(Reply):
    sha: str


class Branch(Reply):
    name: str
    commit: Commit


class Ref(Reply):
    ref: str
    object: Commit


class Pull(Reply):
    head: Commit


class Commits(RootModel[list[Commit]]): ...


class Pulls(RootModel[list[Pull]]): ...


class RulesetRow(Reply):
    id: int
    name: str


class Rule(Reply):
    type: str
    parameters: dict[str, Any] | None = None


class Actor(Reply):
    actor_type: str
    actor_id: int | None = None
    bypass_mode: str


class Ruleset(RulesetRow):
    target: str
    enforcement: str
    conditions: dict[str, Any]
    rules: list[Rule]
    # Each is shown to some callers only, so its absence is handled by name.
    bypass_actors: list[Actor] | None = None
    current_user_can_bypass: str | None = None
    # Whether an edit to the hidden bypass list changes this is not proven.
    updated_at: str | None = None


class BranchRule(Reply):
    ruleset_id: int


class Installation(Reply):
    app_id: int
    account: Account
    suspended_at: str | None
    repository_selection: str
    permissions: dict[str, str]


class Entry(Reply):
    path: str
    mode: str
    type: str
    sha: str
    size: int | None = None


Entries = list[Entry]


class Tree(Reply):
    sha: str
    truncated: bool
    tree: Entries


class Blob(Reply):
    content: str
    encoding: Literal["base64"]

    def data(self, sha: str, path: str) -> bytes:
        """Decode the file and prove that all of it arrived."""
        try:
            data = b64decode(self.content.replace("\n", ""), validate=True)
        except binascii.Error:
            data = b""
        # A repository names its objects with either hash.
        name = sha256() if len(sha) == 64 else sha1(usedforsecurity=False)
        name.update(b"blob %d\0" % len(data) + data)
        if name.hexdigest() != sha:
            raise Unreadable(f"Cannot read {path} (incomplete)")
        return data


class Counted[M: BaseModel](Reply):
    total_count: int

    @property
    def rows(self) -> list[M]:
        raise NotImplementedError


class Secret(Reply):
    name: str


class Secrets(Counted[Secret]):
    secrets: list[Secret]

    @property
    def rows(self) -> list[Secret]:
        return self.secrets


class Runners(Counted[RepositoryId]):
    runners: list[RepositoryId]

    @property
    def rows(self) -> list[RepositoryId]:
        return self.runners


class BranchPolicy(Reply):
    custom_branch_policies: bool


class Environment(Reply):
    name: str
    deployment_branch_policy: BranchPolicy | None = None  # Unrestricted.


class Environments(Counted[Environment]):
    environments: list[Environment]

    @property
    def rows(self) -> list[Environment]:
        return self.environments


class Policy(Reply):
    name: str
    type: str


class Policies(Counted[Policy]):
    branch_policies: list[Policy]

    @property
    def rows(self) -> list[Policy]:
        return self.branch_policies


class App(Reply):
    id: int
    slug: str


class CheckSuite(Reply):
    app: App | None


class CheckSuites(Counted[CheckSuite]):
    check_suites: list[CheckSuite]

    @property
    def rows(self) -> list[CheckSuite]:
        return self.check_suites


class Status(Reply):
    creator: Account | None


class Deployment(Status):
    id: int
    # GitHub publishes this field as optional.
    performed_via_github_app: App | None = None


class Deployments(RootModel[list[Deployment]]): ...


class DeployKey(Reply):
    id: int
    title: str
    read_only: bool


class Invitation(Reply):
    id: int
    invitee: Account | None
    permissions: str
    expired: bool = False  # GitHub's schema does not require it.


class Hook(Reply):
    id: int
    active: bool


def parse[M: BaseModel](model: type[M], reply: object, path: str) -> M:
    try:
        return model.model_validate(reply)
    except ValidationError as error:
        names = {".".join(map(str, item["loc"])) for item in error.errors()}
    raise Unreadable(f"Cannot read {path} (no valid {', '.join(sorted(names)[:3])})")


def parse_rows[M: BaseModel](model: type[M], reply: object, path: str) -> list[M]:
    if not isinstance(reply, list):
        raise Unreadable(f"Cannot read {path} (not a list)")
    return [parse(model, item, path) for item in cast(list[object], reply)]
