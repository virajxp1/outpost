"""Run independent offline modules in two groups, then the isolated suite."""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

# Opt in by module. New tests outside these modules run alone by default.
# Keep real timers, ports, signals and Docker out of both groups.
GROUPS = (
    "ancestry bundles change_rules continuation github_live github_tokens "
    "handoff owner_events owner_index opencode_contract repositories router_cost "
    "live_policy router_stream "
    "sessions task_queue task_rules upgrades",
    "chat ci_skip_policy cli extension live_worker lockfile publication "
    "public_gate repo_check runner "
    "session_races spending task_lifecycle task_races worker_repository",
)


def run(args: list[str]) -> int:
    with TemporaryDirectory(prefix="outpost-tests-") as root:
        command = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--basetemp",
            str(Path(root) / "pytest"),
            "-o",
            f"cache_dir={root}/cache",
            *args,
        ]
        return subprocess.run(command, env=dict(os.environ, TMPDIR=root)).returncode


def main() -> int:
    started = monotonic()
    isolated = ["src", "tests"]
    results: list[int] = []
    if os.getenv("OUTPOST_REAL_DOCKER") != "1":
        groups = [
            [f"tests/test_{name}.py" for name in names.split()] for names in GROUPS
        ]
        paths = [path for group in groups for path in group]
        if len(paths) != len(set(paths)):
            raise ValueError("A parallel test module is listed twice")
        isolated.extend(f"--ignore={path}" for path in paths)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results.extend(pool.map(run, groups))
    print("Running isolated tests", flush=True)
    results.append(run(isolated))
    print(f"Test wall time: {monotonic() - started:.2f}s")
    return int(any(results))


if __name__ == "__main__":
    sys.exit(main())
