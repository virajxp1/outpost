"""Call the Compute Engine v1 API as the core VM's own service account."""

import json
from collections.abc import Callable, Mapping
from http.client import HTTPException, HTTPSConnection
from time import monotonic, sleep
from typing import Protocol, cast
from urllib.parse import quote, urlencode

from outpost.adapters.compute.gce import AmbiguousCreate, GceError
from outpost.kernel.compute import Machine
from outpost.kernel.retry import persist

HOST = "compute.googleapis.com"
OPERATION_SECONDS = 180
READ_SECONDS = 20
_LIMIT = 16 << 20
_MAX_PAGES = 100


class Connection(Protocol):
    """The part of HTTPSConnection that one call needs."""

    def request(
        self, method: str, url: str, body: bytes | None, headers: Mapping[str, str]
    ) -> None: ...
    def getresponse(self) -> "Reply": ...
    def close(self) -> None: ...


class Reply(Protocol):
    @property
    def status(self) -> int: ...
    def read(self, amt: int, /) -> bytes: ...


class ApiError(GceError):
    """The API answered with an error. Keeps the code, never the message."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(f"Compute Engine returned {status} {reason}".strip())
        self.status = status


def _connect() -> Connection:
    return cast(Connection, HTTPSConnection(HOST, timeout=30))


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise GceError("malformed Compute Engine reply")
    return cast(dict[str, object], value)


def _objects(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise GceError("malformed Compute Engine reply")
    return [_object(item) for item in cast(list[object], value)]


def published_key(items: object) -> str | None:
    """Pick the SSH host key from a guest's published attributes."""
    for item in _objects(items):
        value = item.get("value")
        if item.get("key") == "ssh-ed25519" and isinstance(value, str):
            return value
    return None


def _reason(error: object, key: str) -> str:
    """Return the first machine-readable reason, such as QUOTA_EXCEEDED."""
    try:
        reason = _objects(_object(error).get("errors"))[0].get(key)
    except (GceError, IndexError):
        return ""
    return reason if isinstance(reason, str) and reason.isascii() else ""


class ComputeApi:
    """Bounded calls for the instances in one project and zone."""

    def __init__(
        self,
        token: Callable[[], str],
        *,
        connect: Callable[[], Connection] = _connect,
        clock: Callable[[], float] = monotonic,
        pause: Callable[[float], None] = sleep,
    ) -> None:
        self._token = token
        self._connect = connect
        self._clock = clock
        self._pause = pause

    def _call(
        self, method: str, path: str, body: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        """Repeat a read. A repeated create or delete could act twice."""
        return persist(
            lambda: self._send(method, path, body),
            seconds=READ_SECONDS if method == "GET" else 0,
            every=5,
            passing=lambda error: (
                method == "GET"
                and (
                    isinstance(error, OSError)
                    or (isinstance(error, ApiError) and error.status >= 500)
                )
            ),
            clock=self._clock,
            pause=self._pause,
        )

    def _send(
        self, method: str, path: str, body: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        headers = {
            "Authorization": f"Bearer {self._token()}",
            "Content-Type": "application/json",
        }
        data = None if body is None else json.dumps(body).encode()
        client = self._connect()
        try:
            client.request(method, f"/compute/v1/{path}", data, headers)
            reply = client.getresponse()
            raw = reply.read(_LIMIT + 1)
        except HTTPException:
            raise OSError("Compute Engine connection failed") from None
        finally:
            client.close()
        try:
            parsed: object = json.loads(raw) if len(raw) <= _LIMIT else None
        except ValueError:
            parsed = None
        if reply.status != 200:
            error = cast(dict[str, object], parsed) if isinstance(parsed, dict) else {}
            raise ApiError(reply.status, _reason(error.get("error"), "reason"))
        return _object(parsed)

    @staticmethod
    def _instances(project: str, zone: str, name: str = "") -> str:
        path = f"projects/{quote(project)}/zones/{quote(zone)}/instances"
        return f"{path}/{quote(name, safe='')}" if name else path

    def _wait(self, project: str, zone: str, operation: dict[str, object]) -> None:
        name = operation.get("name")
        if not isinstance(name, str) or not name:
            raise GceError("malformed Compute Engine operation")
        path = f"projects/{project}/zones/{zone}/operations/{quote(name, safe='')}"
        deadline = self._clock() + OPERATION_SECONDS
        while operation.get("status") != "DONE":
            if self._clock() >= deadline:
                raise OSError("Compute Engine operation did not finish")
            self._pause(2)
            operation = self._call("GET", path)
        if operation.get("error") is not None:
            status = operation.get("httpErrorStatusCode")
            raise ApiError(
                status if isinstance(status, int) else 0,
                _reason(operation["error"], "code"),
            )

    def get(self, project: str, zone: str, name: str) -> dict[str, object] | None:
        try:
            return self._call("GET", self._instances(project, zone, name))
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def insert(
        self, project: str, zone: str, name: str, body: Mapping[str, object]
    ) -> dict[str, object]:
        try:
            operation = self._call("POST", self._instances(project, zone), body)
        except ApiError as error:
            # 409 means that an earlier request already used this name.
            if error.status == 409 or error.status >= 500:
                raise AmbiguousCreate("instance may already exist") from None
            raise
        except (OSError, GceError):
            raise AmbiguousCreate("lost create reply") from None
        # From here on the provider has accepted the request.
        try:
            self._wait(project, zone, operation)
            row = self.get(project, zone, name)
        except (OSError, GceError) as error:
            raise AmbiguousCreate(f"create unconfirmed: {error}") from None
        if row is None:
            raise AmbiguousCreate("created instance is not visible")
        return row

    def list(self, project: str, zone: str) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        query = {"maxResults": "500"}
        for _ in range(_MAX_PAGES):
            path = self._instances(project, zone)
            page = self._call("GET", f"{path}?{urlencode(query)}")
            rows += _objects(page.get("items", []))
            token = page.get("nextPageToken")
            if not token:
                return rows
            query["pageToken"] = str(token)
        raise GceError("too many instance pages")

    def delete(self, project: str, zone: str, name: str) -> None:
        try:
            operation = self._call("DELETE", self._instances(project, zone, name))
            self._wait(project, zone, operation)
        except ApiError as error:
            if error.status != 404:
                raise
        if self.get(project, zone, name) is not None:
            raise GceError("instance still exists")

    def console(self, project: str, zone: str, name: str) -> str:
        """The serial console, which works even if the guest never opened SSH."""
        reply = self._call("GET", f"{self._instances(project, zone, name)}/serialPort")
        return str(reply.get("contents", ""))

    def host_key(self, project: str, zone: str, name: str) -> str | None:
        """The key the guest published through its own metadata server."""
        path = self._instances(project, zone, name)
        try:
            reply = self._call(
                "GET", f"{path}/getGuestAttributes?queryPath=hostkeys%2F"
            )
        except ApiError as error:
            if error.status == 404:
                return None  # The guest has not published one yet.
            raise
        return published_key(_object(reply.get("queryValue", {})).get("items", []))


class Delivery(Protocol):
    def deliver(self, machine: Machine, command: str, payload: bytes) -> None: ...


class GceLive:
    """The live transport for Gce: the API for machines, SSH for the job."""

    def __init__(self, api: ComputeApi, ssh: Delivery) -> None:
        self._api = api
        self._ssh = ssh

    def insert_instance(
        self, project: str, zone: str, name: str, body: Mapping[str, object]
    ) -> object:
        return self._api.insert(project, zone, name, body)

    def list_instances(self, project: str, zone: str) -> object:
        return self._api.list(project, zone)

    def delete_instance(self, project: str, zone: str, name: str) -> None:
        self._api.delete(project, zone, name)

    def bootstrap(self, machine: Machine, runtime: str, payload: bytes) -> None:
        self._ssh.deliver(machine, runtime, payload)
