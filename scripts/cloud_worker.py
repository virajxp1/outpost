"""Scripted worker for check_cloud. It runs on a worker VM, never locally."""

import socket
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from local_worker import run

from outpost.adapters.compute.devcontainer import launch
from outpost.adapters.metadata import ADDRESS
from outpost.worker.main import Job, contact
from outpost.worker.repository import checkout, proposal
from outpost.worker.start import RUN

REPORT = RUN / "report"
OWNER_PORT = 8080
# A query for example.com, type A, with recursion.
_QUERY = (
    b"\x12\x34\x01\x00\x00\x01" + bytes(6) + b"\x07example\x03com\x00\x00\x01\x00\x01"
)


def tcp(address, port):
    try:
        socket.create_connection((address, port), timeout=5).close()
    except OSError:
        return "blocked"
    return "open"


def dns(address):
    with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as client:
        client.settimeout(5)
        try:
            client.sendto(_QUERY, (address, 53))
            client.recv(512)
        except OSError:
            return "blocked"
    return "open"


def lookup(name):
    try:
        socket.getaddrinfo(name, 443)
    except OSError:
        return "blocked"
    return "open"


def outside():
    """Targets that the core itself must reach, or a refusal proves nothing."""
    return {
        "internet": tcp("1.1.1.1", 443),
        "public_dns": dns("8.8.8.8"),
        "google_api": tcp("199.36.153.8", 443),  # private.googleapis.com
        "metadata": tcp(ADDRESS, 80),
        "metadata_dns": dns(ADDRESS),
        "name_lookup": lookup("github.com"),
    }


def probe(job):
    """Little listens on the core's other ports, so check_rules covers those."""
    return outside() | {
        "gateway": tcp(job.address, job.port),
        "core_ssh": tcp(job.address, 22),
        "core_owner": tcp(job.address, OWNER_PORT),
        "core_dns": dns(job.address),
    }


class Alive:
    """Stand in for the agent, which contact() watches."""

    def exited(self):
        return False

    def kill(self):
        raise SystemExit("contact refused")


def outlive(job):
    """Keep the worker's own heartbeat through an outage, then finish the task."""
    lost = []
    back = []

    def request(action, body):
        try:
            reply = job.request(action, body)
        except PermissionError:
            raise
        except OSError:
            lost.append(monotonic())
            raise
        if lost and not back:
            back.append(monotonic())
        return reply

    with TemporaryDirectory() as directory:
        repo = Path(directory) / "objects.git"
        snapshot = checkout(repo, request("base", b""), job.base)
        with launch(snapshot, session_id=job.session_id) as worker:
            request("ready", b"")
            with contact(request, Alive()) as check:
                while not back:
                    check()
                    sleep(1)
                sleep(15)  # Let the restarted core see several contacts.
                test = worker.run(("sh", "-c", "echo right >answer.txt && sh test.sh"))
                if test != b"PASS":
                    raise RuntimeError("fixture failed")
                bundle = proposal(repo, job.base, worker.run(("cat", "answer.txt")))
                request("checkpoint", bundle)
                request("result", bundle)


if __name__ == "__main__":
    (mode,) = sys.argv[1:]
    assigned = Job.model_validate_json(sys.stdin.buffer.read())
    if mode == "outage":
        outlive(assigned)
    else:
        network = (lambda: probe(assigned)) if mode == "network" else None
        run(assigned, REPORT, mode, network)
