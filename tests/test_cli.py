import subprocess
from importlib.metadata import version


# CLI-1
def test_installed_version() -> None:
    result = subprocess.run(
        ["outpost", "--version"], check=True, capture_output=True, text=True
    )
    assert result.stdout.strip() == f"outpost {version('outpost')}"


# CLI-2
def test_rejects_unknown_commands() -> None:
    result = subprocess.run(["outpost", "unknown"], capture_output=True, text=True)
    assert result.returncode == 2
    assert "unknown" in result.stderr
