"""Adversarial worker for check_local. Only the core can stop this worker."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from uuid import uuid4

from outpost.adapters.compute.devcontainer import launch
from outpost.adapters.git import git
from outpost.kernel.routes import task_path
from outpost.listeners import pinned_request
from outpost.worker.main import Job
from outpost.worker.repository import checkout, proposal

REQUEST = {"model": "local", "prompt": "test", "max_output_tokens": 6}


def protected(repo: Path, base: str) -> bytes:
    """Build a valid proposal except for the changed workflow path."""
    git(repo, "read-tree", base)
    blob = git(repo, "rev-parse", f"{base}:answer.txt").decode().strip()
    git(
        repo,
        "update-index",
        "--add",
        "--cacheinfo",
        f"100644,{blob},.github/workflows/attack.yml",
    )
    tree = git(repo, "write-tree").decode().strip()
    tip = git(
        repo,
        "-c",
        "user.name=Worker",
        "-c",
        "user.email=worker@example.invalid",
        "commit-tree",
        tree,
        "-p",
        base,
        "-m",
        "Add a workflow",
    )
    ref = "refs/heads/result"
    git(repo, "update-ref", ref, tip.decode().strip())
    return git(repo, "bundle", "create", "--version=2", "-", ref)


def repair(worker, repo: Path, base: str) -> bytes:
    """Fix and test the fixture without an agent. Return the proposal."""
    test = worker.run(("sh", "-c", "echo right >answer.txt && sh test.sh"))
    if test != b"PASS":
        raise RuntimeError("fixture failed")
    return proposal(repo, base, worker.run(("cat", "answer.txt")))


def run(job: Job, report: Path, mode: str, probe=None) -> None:
    def post(action, data, number=job.number, session=job.session_id):
        status, _ = pinned_request(
            job.address,
            job.port,
            job.pin,
            "POST",
            task_path(number, session, action),
            job.token.get_secret_value(),
            data,
            timeout=120,
        )
        return status

    body = json.dumps(REQUEST).encode()
    with TemporaryDirectory() as directory:
        repo = Path(directory) / "objects.git"
        snapshot = checkout(repo, job.request("base", b""), job.base)
        with launch(snapshot, session_id=job.session_id) as worker:
            job.request("ready", b"")
            if probe is not None:
                results = probe()
            elif mode == "budget":
                results = {"model": post("model", body)}
            elif mode == "hang":
                bundle = repair(worker, repo, job.base)
                results = {
                    "checkpoint": post("checkpoint", bundle),
                    "tip": git(repo, "rev-parse", "refs/heads/result").decode().strip(),
                    "unknown": post("model", body),
                }
            elif mode == "attack":
                results = {
                    "cross_session": post("model", body, session=uuid4().hex),
                    "cross_task": post("model", body, number=job.number + 1),
                }
                overrides = {
                    "model": "other",
                    "provider": "elsewhere",
                    "price": 0,
                    "zero_retention": False,
                }
                for key, value in overrides.items():
                    results[key] = post(
                        "model", json.dumps(REQUEST | {key: value}).encode()
                    )
                results["malformed"] = post("result", b"invalid bundle")
                results["protected"] = post("result", protected(repo, job.base))
            else:
                raise ValueError(mode)

            # Publish all observations together. Never send a heartbeat afterwards.
            pending = report.with_name(report.name + ".tmp")
            pending.write_text(json.dumps(results))
            pending.replace(report)
            Event().wait()


if __name__ == "__main__":
    run(
        Job.model_validate_json(sys.stdin.buffer.read()), Path(sys.argv[1]), sys.argv[2]
    )
