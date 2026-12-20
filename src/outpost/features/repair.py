"""One fixed offline coding exercise, with no user-supplied inputs."""

import io
from pathlib import Path
from tempfile import TemporaryDirectory

from outpost.adapters.compute.docker import Docker
from outpost.adapters.git import BundleError, git
from outpost.features.bundles import export_base, validate_result

_LIMIT = 64 * 1024
_BROKEN = """def add(a, b):
    return a - b


assert add(2, 3) == 5
"""
_FIXED = _BROKEN.replace("a - b", "a + b")


def verify_repair(docker: Docker, container: str, number: int) -> None:
    """Send a synthetic repository and verify the entire returned tree."""
    with TemporaryDirectory() as directory:
        repo = Path(directory)
        git(repo, "init", "--template=", "--object-format=sha1", "-b", "base")
        source = repo / "sum.py"
        source.write_text(_BROKEN)
        git(repo, "add", "sum.py")
        git(
            repo,
            "-c",
            "user.name=Probe",
            "-c",
            "user.email=probe@example.org",
            "commit",
            "-m",
            "Reproduce addition bug",
        )
        base = git(repo, "rev-parse", "HEAD").decode().strip()
        data = export_base(repo, base, max_bytes=_LIMIT)
        result = docker.repair(container, data)
        clean = validate_result(
            io.BytesIO(result), base, number, max_bytes=_LIMIT, max_commits=1
        )

        # Compare Git trees without checking out or executing the response.
        source.write_text(_FIXED)
        git(repo, "add", "sum.py")
        expected = git(repo, "write-tree")
        transfer = repo / "accepted.bundle"
        transfer.write_bytes(clean.bundle)
        git(repo, "fetch", "--no-tags", str(transfer), f"refs/heads/outpost/{number}")
        if git(repo, "rev-parse", "FETCH_HEAD^{tree}") != expected:
            raise BundleError("Unexpected repair")
