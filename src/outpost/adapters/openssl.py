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
    try:
        return subprocess.run(
            ["openssl", *args],
            input=input,
            check=True,
            capture_output=True,
            timeout=timeout,
            env={"PATH": os.environ.get("PATH", os.defpath)},
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise OpenSslError(error) from None
