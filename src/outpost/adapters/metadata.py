"""The Compute Engine metadata server, reachable only from its own VM."""

import json
from collections.abc import Callable
from http.client import HTTPConnection, HTTPException
from time import monotonic, sleep

from outpost.kernel.retry import persist

ADDRESS = "169.254.169.254"
_ROOT = "/computeMetadata/v1/instance/"
_LIMIT = 64 << 10


def call(
    path: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    address: str = ADDRESS,
    port: int = 80,
) -> bytes:
    client = HTTPConnection(address, port, timeout=5)
    try:
        client.request(method, _ROOT + path, body, {"Metadata-Flavor": "Google"})
        reply = client.getresponse()
        data = reply.read(_LIMIT + 1)
    except HTTPException:
        raise OSError("invalid metadata reply") from None
    finally:
        client.close()
    if reply.status != 200 or len(data) > _LIMIT:
        raise OSError(f"metadata {path} returned {reply.status}")
    return data


def patient(
    action: Callable[..., bytes] = call,
    *,
    seconds: float = 60,
    clock: Callable[[], float] = monotonic,
    pause: Callable[[float], None] = sleep,
) -> Callable[..., bytes]:
    """The server can refuse calls for a while, during boot or maintenance."""

    def attempt(path: str, **options: object) -> bytes:
        return persist(
            lambda: action(path, **options),
            seconds=seconds,
            every=2,
            passing=lambda error: isinstance(error, OSError),
            clock=clock,
            pause=pause,
        )

    return attempt


_brief = patient(seconds=15)


class AccessToken:
    """The VM's own short-lived token. Never log or store it."""

    def __init__(
        self,
        read: Callable[[str], bytes] = _brief,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._read = read
        self._clock = clock
        self._value = ""
        self._until = 0.0

    def __call__(self) -> str:
        if self._clock() >= self._until:
            asked = self._clock()
            try:
                reply = json.loads(self._read("service-accounts/default/token"))
                value, seconds = reply["access_token"], reply["expires_in"]
            except (ValueError, KeyError, TypeError):
                raise OSError("invalid access token reply") from None
            if type(value) is not str or type(seconds) is not int:
                raise OSError("invalid access token reply")
            # Google refreshes its cached token five minutes before expiry.
            self._value = value
            self._until = asked + max(0, seconds - 300)
        return self._value
