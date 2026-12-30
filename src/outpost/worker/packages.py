"""Install npm packages in a container without a network.

The core supplies the files, and npm checks each hash again. A small server inside
the container answers npm on the loopback interface. No code of a package runs.
"""

import json
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from hashlib import sha512
from math import inf
from time import monotonic
from typing import cast

from outpost.adapters.compute.devcontainer import Snapshot, Worker
from outpost.adapters.compute.docker import DockerError
from outpost.kernel.stops import Stop, Stopped
from outpost.worker.repository import Base

type Request = Callable[[str, bytes], bytes]
type Launch = Callable[[Snapshot], AbstractContextManager[Worker]]
# With the base and the download, these fit in the 30 minutes that a task may start.
TRANSFER_SECONDS = 300
INSTALL_SECONDS = 420
_FOLDER = "/tmp/packages"
_PORT = 4873
_FEED = f"mkdir {_FOLDER} && tar -xf - -C {_FOLDER}"
_SERVER = f"""
const {{ createServer }} = require('node:http');
const fs = require('node:fs');
const files = new Map(Object.entries(JSON.parse(fs.readFileSync('list.json'))));
createServer((request, response) => {{
  const name = request.method === 'GET' ? files.get(request.url) : undefined;
  if (!name) return response.writeHead(404).end();
  response.writeHead(200, {{ 'content-length': fs.statSync(name).size }});
  fs.createReadStream(name).pipe(response);
}}).listen({_PORT}, '127.0.0.1', () => fs.writeFileSync('ready', ''));
"""
# npm can succeed without an install. Its lockfile says what must be there. npm may
# leave out optional and peer packages.
_CHECK = """
const fs = require('node:fs');
const { packages } = JSON.parse(fs.readFileSync('package-lock.json'));
const missing = Object.entries(packages).some(([path, entry]) => path
  && !entry.optional && !entry.devOptional && !entry.peer && !fs.existsSync(path));
process.exit(missing ? 1 : 0);
"""
# The repository's .npmrc still applies, but a flag overrides it. Without the later
# flags it could name a program to run as Git, make npm report success without an
# install, hide the reason of a failure, let npm install in a folder above this one, or
# leave out the programs that npm scripts call.
_NPM = f"""npm ci --ignore-scripts --registry=http://127.0.0.1:{_PORT}/ \\
    --replace-registry-host=always --include=dev --no-audit --no-fund \\
    --git=/bin/false --dry-run=false --package-lock-only=false --prefix=. \\
    --usage=false --install-strategy=hoisted --bin-links=true \\
    --no-update-notifier --fetch-retries=0 --loglevel=warn --logs-max=0 \\
    --color=false --heading=npm --cache={_FOLDER}/cache \\
    --userconfig={_FOLDER}/user.npmrc --globalconfig={_FOLDER}/global.npmrc"""
_INSTALL = f"""
cd {_FOLDER} || exit 1
node serve.js </dev/null >/dev/null 2>&1 &
server=$!
tries=0
until [ -e ready ]; do
    tries=$((tries + 1))
    [ "$tries" -le 100 ] || exit 1
    sleep 0.1
done
code=OK
for folder; do
    if ! log=$(cd "/workspace/$folder" && {_NPM} 2>&1 </dev/null); then
        code=$(printf '%s\\n' "$log" | sed -n 's/^npm error code //p' | head -n 1)
        break
    fi
    # npm only warns about a file that it could not write in full.
    case $log in
        *'TAR_ENTRY_ERROR ENOSPC'*) code=ENOSPC; break ;;
        *TAR_ENTRY_ERROR*) code=TAR_ENTRY_ERROR; break ;;
    esac
    if ! (cd "/workspace/$folder" && node {_FOLDER}/check.js) >/dev/null 2>&1; then
        code=INCOMPLETE
        break
    fi
done
kill "$server"
cd / && rm -rf {_FOLDER} || exit 1
printf '%s' "$code"
"""
# npm asks for a file that is not listed only if package.json names other packages.
_REASONS = {
    b"EUSAGE": Stop.LOCKFILE,
    b"E404": Stop.LOCKFILE,
    b"ENOSPC": Stop.SPACE,
}


@contextmanager
def prepared(
    launch: Launch,
    snapshot: Snapshot,
    request: Request,
    files: Mapping[str, str],
    folders: Sequence[str],
    end: float = inf,
) -> Generator[Worker]:
    """Start a container with these files and packages. None of the code has run yet."""
    with launch(snapshot) as worker:
        if folders:
            install(worker, request, files, folders, end)
        yield worker


def require_installable(base: Base, folders: Sequence[str]) -> None:
    """Refuse a base that npm cannot install, or whose own files it would replace."""
    files = {name for name, _, _ in base.snapshot.files}
    names = files | base.links
    for folder in folders:
        inside = "" if folder == "." else f"{folder}/"
        target = f"{inside}node_modules"
        if any(name == target or name.startswith(f"{target}/") for name in names):
            raise Stopped(Stop.TRACKED)
        if f"{inside}package.json" not in files:
            raise Stopped(Stop.LOCKFILE)


def listed(request: Request) -> dict[str, str]:
    """Let the core download the files, and return the hash of each path."""
    # The first contact gives the task time for a long download.
    request("heartbeat", b"")
    try:
        return cast(dict[str, str], json.loads(request("packages", b"")))
    except PermissionError:
        raise  # The core has ended the task with its own reason.
    except (OSError, ValueError):
        raise Stopped(Stop.DOWNLOAD) from None


def install(
    worker: Worker,
    request: Request,
    files: Mapping[str, str],
    folders: Sequence[str],
    end: float = inf,
) -> None:
    """Call this before any code of the repository runs in the container.

    Give up at `end` on the monotonic clock, if that comes before the usual limits.
    """

    def most(seconds: float) -> float:
        return max(0.1, min(seconds, end - monotonic()))

    reason = Stop.SPACE  # The likely fault while the files arrive.
    try:
        worker.feed(
            ("sh", "-c", _FEED), _contents(request, files), most(TRANSFER_SECONDS)
        )
        reason = Stop.INSTALL
        command = ("sh", "-c", _INSTALL, "install", *folders)
        code = worker.run(command, seconds=most(INSTALL_SECONDS))
    except TimeoutError:
        raise Stopped(Stop.DOWNLOAD) from None
    except DockerError:
        worker.run(("true",))  # Raise again if the container itself is gone.
        raise Stopped(reason) from None
    if code != b"OK":
        raise Stopped(_REASONS.get(code, Stop.INSTALL))


def _contents(
    request: Request, files: Mapping[str, str]
) -> Generator[tuple[str, bytes]]:
    yield "serve.js", _SERVER.encode()
    yield "check.js", _CHECK.encode()
    yield "list.json", json.dumps(files).encode()
    for digest in dict.fromkeys(files.values()):
        try:
            data = request(f"packages/{digest}", b"")
        except PermissionError:
            raise
        except OSError:
            raise Stopped(Stop.DOWNLOAD) from None
        if sha512(data).hexdigest() != digest:
            raise Stopped(Stop.DOWNLOAD)
        yield digest, data
