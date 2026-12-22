"""The owner bearer secret shared by the core and its command-line client."""

from pydantic import SecretStr


def owner_key(owner_token: SecretStr) -> str:
    key = owner_token.get_secret_value()
    if len(key) < 32 or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("Expected a private owner bearer secret")
    return key
