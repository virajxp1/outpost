"""Run the installed Tailscale CLI for the core's one private Serve route."""

import subprocess
from collections.abc import Callable, Sequence

from outpost.features.access import ServeSpec

type Run = Callable[[Sequence[str]], None]


def _run(command: Sequence[str]) -> None:
    subprocess.run(command, check=True, capture_output=True, timeout=30)


class TailscaleCli:
    """Remove only the port that this object enabled, not the node's other routes."""

    def __init__(self, run: Run = _run) -> None:
        self._run = run
        self._port: int | None = None

    def enable(self, spec: ServeSpec) -> None:
        # Record the port first, since a failed command may have applied it.
        self._port = spec.https_port
        self._run(spec.arguments)

    def disable(self) -> None:
        if self._port is None:
            return
        self._run(("tailscale", "serve", f"--https={self._port}", "off"))
        self._port = None
