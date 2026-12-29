"""Owner requests to a running core. Needs no server dependencies."""

import re
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from time import monotonic, sleep

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from outpost.kernel.files import MAX_BYTES, listing, valid_name
from outpost.kernel.owner import owner_key
from outpost.kernel.tasks import (
    FINAL,
    MAX_ROWID,
    Extension,
    Repository,
    State,
    TaskRequest,
    TaskView,
)
from outpost.private import private_read

_URL = re.compile(r"http://127\.0\.0\.1:([0-9]{1,5})/?")
_MAX_REPLY = 65536
_REQUEST_SECONDS = 60
_POLL_SECONDS = 1
_OUTAGE_SECONDS = 60
_REFUSED = {
    401: "The core refused the owner token.",
    403: "Repository denied, or its safeguards cannot be checked now.",
    404: "Task not found.",
    413: "Task too large.",
    422: "The core rejected the task.",
}


class ServiceError(Exception):
    """A fixed message that never quotes the reply."""


class Unavailable(ServiceError):
    """The core gave no answer. The request may still have taken effect."""


class Conflict(ServiceError):
    """The task's current state forbids the request."""


class _Submitted(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    number: int = Field(ge=1, le=MAX_ROWID)


class Standing(BaseModel):
    """Whether the core may use its repository now."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    repository: Repository
    stopped: bool
    paused: str | None = Field(pattern=r"^[ -~]{1,200}$")
    checked_until: str | None = Field(pattern=r"^[0-9: UTC-]{1,30}$")


def read_token(path: Path) -> SecretStr:
    """Raise ValueError unless only the file's owner can read a valid secret."""
    try:
        token = SecretStr(private_read(path, 4096).decode("ascii").removesuffix("\n"))
        owner_key(token)
    except (OSError, ValueError):
        raise ValueError(
            "Expected a file only you can access, with the owner token"
        ) from None
    return token


class Client:
    def __init__(self, url: str, token: SecretStr) -> None:
        match = _URL.fullmatch(url)
        if match is None or not 0 < int(match[1]) < 65536:
            raise ValueError("Expected http://127.0.0.1:PORT")
        self._port = int(match[1])
        self._token = token

    def _call(
        self, method: str, path: str, body: str | bytes = "", *, limit: int = _MAX_REPLY
    ) -> bytes:
        # http.client ignores proxy settings and never follows a redirect.
        client = HTTPConnection("127.0.0.1", self._port, timeout=_REQUEST_SECONDS)
        try:
            client.request(
                method,
                path,
                body.encode() if isinstance(body, str) else body,
                {"Authorization": f"Bearer {self._token.get_secret_value()}"},
            )
            reply = client.getresponse()
            length = reply.length
            data = reply.read(limit + 1)
            if reply.status in (200, 201) and (
                len(data) > limit or (length is not None and length != len(data))
            ):
                raise ServiceError("Unexpected reply. Incomplete or oversized body.")
        except (OSError, HTTPException):
            raise Unavailable("The core is unavailable.") from None
        finally:
            client.close()
        if reply.status == 503:
            raise Unavailable("The core is unavailable.")
        if "/files" in path:
            self._check_file_reply(method, reply.status, length)
        if reply.status == 409:
            raise Conflict("The task state forbids this.")
        if reply.status in _REFUSED:
            raise ServiceError(_REFUSED[reply.status])
        if reply.status not in (200, 201):
            raise ServiceError("Unexpected reply from the core.")
        return data

    @staticmethod
    def _check_file_reply(method: str, status: int, length: int | None) -> None:
        refused = {
            400: "Invalid file request.",
            404: "Task or file not found.",
            409: "File already exists or task no longer accepts files.",
            413: "File exceeds 1 MiB.",
            507: "File storage quota reached.",
        }
        if status in refused:
            raise ServiceError(refused[status])
        if 200 <= status < 300 and (
            status != (201 if method == "PUT" else 200) or length is None
        ):
            raise ServiceError("Unexpected file reply.")

    def _file_path(self, number: int, name: str) -> str:
        if self._token.get_secret_value() in name:
            raise ServiceError("Refusing a name containing the owner token.")
        if not valid_name(name):
            raise ServiceError(
                "Invalid file name. Use 1–96 ASCII letters, digits, dots, "
                "underscores or hyphens, starting with a letter or digit."
            )
        return f"/tasks/{number}/files/{name}"

    def send(self, number: int, name: str, data: bytes) -> None:
        if self._token.get_secret_value().encode() in data:
            raise ServiceError("Refusing to upload the owner token.")
        if len(data) > MAX_BYTES:
            raise ServiceError("File exceeds 1 MiB.")
        try:
            self._call("PUT", self._file_path(number, name), data)
        except Unavailable:
            raise Unavailable(
                "Upload outcome unknown. Retrying cannot overwrite an existing file."
            ) from None

    def files(self, number: int) -> dict[str, int]:
        try:
            entries = listing(self._call("GET", f"/tasks/{number}/files"))
            for name in entries:
                self._file_path(number, name)
            return entries
        except (ValueError, RecursionError):
            raise ServiceError("Invalid file list.") from None

    def fetch(self, number: int, name: str) -> bytes:
        return self._call("GET", self._file_path(number, name), limit=MAX_BYTES)

    def _view(self, method: str, path: str, number: int, body: str = "") -> TaskView:
        data = self._call(method, path, body)
        try:
            view = TaskView.model_validate_json(data)
        except ValidationError:
            view = None
        if view is None or view.number != number:
            raise ServiceError("Unexpected reply from the core.")
        return view

    def submit(self, request: TaskRequest) -> TaskView:
        """Never repeat a submission. The core could run and bill it twice."""
        try:
            data = self._call("POST", "/tasks", request.model_dump_json())
        except Unavailable:
            raise Unavailable(
                "The core is unavailable. The task may have been queued. "
                "Check status for the next task number before you submit again."
            ) from None
        except Conflict:
            raise ServiceError(
                "Not queued. The repository is paused. See outpost repo status."
            ) from None
        try:
            number = _Submitted.model_validate_json(data).number
        except ValidationError:
            raise ServiceError("Unexpected reply from the core.") from None
        return TaskView(
            number=number,
            state=State.QUEUED,
            repository=request.repository,
            draft_url=None,
        )

    def standing(self) -> Standing:
        try:
            return Standing.model_validate_json(
                self._call("GET", "/repositories/status")
            )
        except ValidationError:
            raise ServiceError("Unexpected reply from the core.") from None

    def status(self, number: int) -> TaskView:
        return self._view("GET", f"/tasks/{number}", number)

    def extend(self, number: int, seconds: int) -> TaskView:
        try:
            return self._view(
                "POST",
                f"/tasks/{number}/extend",
                number,
                Extension(seconds=seconds).model_dump_json(),
            )
        except Unavailable:
            raise Unavailable(
                "Extension outcome unknown. Check task events before retrying."
            ) from None

    def cancel(self, number: int) -> TaskView:
        try:
            return self._view("POST", f"/tasks/{number}/cancel", number)
        except Conflict:
            state = self.status(number).state
        raise Conflict(f"Task {number} is {state} and cannot be cancelled.")

    def wait(self, number: int, repository: str | None = None) -> TaskView:
        """Poll until the task ends. Ride out a core restart."""
        contact = monotonic()
        while True:
            try:
                view = self.status(number)
                contact = monotonic()
            except Unavailable:
                if monotonic() - contact >= _OUTAGE_SECONDS:
                    raise
            else:
                if repository not in (None, view.repository):
                    raise ServiceError("Unexpected reply from the core.")
                if view.state in FINAL:
                    return view
            sleep(_POLL_SECONDS)
