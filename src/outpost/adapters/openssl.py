"""One bounded OpenSSL subprocess wrapper for trusted adapters."""

import os
import subprocess


class OpenSslError(Exception):
    """OpenSSL failed or was unavailable. The message is fixed text."""


def run_openssl(
    args: list[str],
    *,
    input: bytes | None,
    timeout: float,
    error: str,
) -> bytes:
    path = os.environ.get("PATH")
    if not path:
        raise OpenSslError(error)
    try:
        return subprocess.run(
            ["openssl", *args],
            input=input,
            check=True,
            capture_output=True,
            timeout=timeout,
            env={"PATH": path},
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise OpenSslError(error) from None
