"""Worker credentials. Call only inside the task's write transaction."""

from hashlib import sha256
from secrets import compare_digest, token_hex

from pydantic import SecretStr
from sqlmodel import Session

from outpost.db.queue import Credential

_TOKEN_BYTES = 32


class SessionDenied(Exception):
    """A worker must not learn whether the task or session exists."""

    def __init__(self) -> None:
        super().__init__("session access denied")


def _digest(token: str) -> bytes:
    return sha256(token.encode("ascii")).digest()


def issue(db: Session, number: int) -> SecretStr:
    token = token_hex(_TOKEN_BYTES)
    db.merge(Credential(number=number, digest=_digest(token)))
    return SecretStr(token)


def verify(db: Session, number: int, token: str) -> None:
    if type(token) is not str or len(token) != 2 * _TOKEN_BYTES or not token.isascii():
        raise SessionDenied
    credential = db.get(Credential, number)
    if credential is None or not compare_digest(credential.digest, _digest(token)):
        raise SessionDenied


def revoke(db: Session, number: int) -> None:
    credential = db.get(Credential, number)
    if credential is not None:
        db.delete(credential)
