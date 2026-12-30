# Outpost

Outpost is a self-hosted coding runner. The goal is to send a task from your
phone, close your laptop and review a draft pull request on GitHub. The design
gives each task a temporary machine running the repository's own environment.
You decide what to merge.

The [offline task engine](docs/spec/tasks.md) saves tasks locally. You can
submit, inspect and cancel them. A [running core](#return-a-draft-from-a-local-core)
can run a fixture task and return a draft link. A [Docker check](docs/spec/docker.md) exercises a disposable
worker. The [Git handoff](docs/spec/bundles.md) tests proposed commits in
disposable repositories. Run `uv run --extra core pytest -q tests/test_bundles.py tests/test_bundle_limits.py`
with Git installed to check accepted and refused bundles. See the
[isolation check](docs/spec/bundles.md) for the real Docker run.
The [live setup](docs/engineering/live-setup.md) lets the owner try one real
task on a disposable repository. No live run has happened yet. See the
[roadmap](docs/product/roadmap.md).

## Start here

1. Read the [shared rules](AGENTS.md) and [product brief](docs/product/vision.md).
2. Use the [docs index](docs/README.md) to find the relevant spec or design.
3. [Describe your change](CONTRIBUTING.md) and how to check it before editing.

## Run the CLI

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
run from the repository root. uv uses Python 3.12 and installs locked packages
on first use. The [CLI](docs/spec/cli.md)
works without a GitHub account, cloud project or model access.

```sh
uv run --locked outpost --version
uv run --locked outpost --help
```

## Try the local queue

Use a private directory outside your checkout. The database stores prompts
in plaintext. Read the prompt from standard input and specify the time limit
in seconds and the budget in USD cents. This example creates a fresh queue.

```sh
db="$(mktemp -d)/tasks.db"
printf '%s\n' 'Fix the checkout test' | uv run --locked --extra core outpost submit \
  team/repo --seconds 600 --budget-cents 50 --db "$db"
uv run --locked --extra core outpost status 1 --db "$db"
uv run --locked --extra core outpost cancel 1 --db "$db"
```

Expect `1 QUEUED team/repo` twice, then `1 CANCELLED team/repo`.
Reuse the same database path and the number from submit for later commands.
Only the trusted core API can claim work. No background worker starts here.
While a core serves this database, these commands exit 1. Use `--core` then.

## Set the daily budget

Set a limit before a core can claim tasks. This example sets a shared limit
of 200 USD cents for the database, then shows usage for the current UTC day.

```sh
uv run --locked --extra core outpost budget --db "$db" --set-cents 200
uv run --locked --extra core outpost budget --db "$db"
```

Usage includes pending reservations. Changing the limit retains today's
charges. See the [spending rules](docs/spec/spending.md).

## Return a draft from a local core

This demo runs a real local worker against a fake GitHub and a recorded
model. It makes no external calls and costs nothing. You need Docker, Git,
OpenSSL and three pinned images. Skip any pull that is already cached.

```sh
docker pull alpine@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f
docker pull mcr.microsoft.com/playwright@sha256:2f05f8a734509a7b3f26a912639488ee08f58a7b292d14d62271bcff9038768f
docker pull ghcr.io/anomalyco/opencode@sha256:d5863713d6f656a7901a7778ad3a955f206075e0c4a46494db8ba302d2571478
uv run --locked --extra core python scripts/local_core.py "$(mktemp -d)/core"
```

The core prints its address and owner token file. In a second terminal, set
them and submit the task. These commands do not need the `core` extra.

```sh
core=http://127.0.0.1:PORT
token=/path/to/owner-token
printf '%s\n' 'Fix answer.txt and run sh test.sh.' | uv run --locked outpost submit \
  tester/sample --seconds 300 --budget-cents 500 --core "$core" --token-file "$token" --wait
uv run --locked outpost status 1 --core "$core" --token-file "$token"
uv run --locked outpost cancel 1 --core "$core" --token-file "$token"
```

Submit prints `1 QUEUED tester/sample` on stderr. After about 10 seconds it
prints `1 SUCCEEDED tester/sample https://github.com/tester/sample/pull/8`.
The link is fake. Cancel then exits 1 because the task has ended.

Exchange [files](docs/spec/files.md) with a task of your own. Send while it is
queued or running. The repository's test reads `/inbox/input.bin` and writes
`/outbox/output.bin.ready`, which this demo's test does not do. Fetch it when
the task ends. No part of a local path may be a symbolic link, so on macOS use
`/private/tmp` instead of `/tmp`.

```sh
uv run --locked outpost send 1 input.bin --core "$core" --token-file "$token"
uv run --locked outpost files 1 --core "$core" --token-file "$token"
uv run --locked outpost fetch 1 output.bin result.bin --core "$core" --token-file "$token"
```

| Option | Meaning |
| --- | --- |
| `--core` | Address of the core on this computer, as `http://127.0.0.1:PORT` |
| `--token-file` | File with the owner token. Only you may have access (`chmod 600`) |
| `--seconds`, `--budget-cents` | Time limit once started, and model spend limit in USD cents |
| `--wait` | Wait for the result. Exit 0 only with a draft. Ctrl-C stops the wait, not the task |

Without `--wait`, submit returns at once. Run `status NUMBER --wait` later to
get the link. See the [CLI rules](docs/spec/cli.md) for errors. A core must be
stopped before you change its daily budget.

Open the core's address in Chrome or Firefox to use the
[control panel](docs/spec/mobile.md) instead. Paste the owner token to sign in.

## Try a real task

`outpost serve` connects the same core to GitHub and OpenRouter. It spends
money and opens real drafts, so it accepts only one disposable repository and
needs `--live`. Prepare the accounts with the [live setup](docs/engineering/live-setup.md).

```sh
uv run --locked --extra core outpost serve ~/outpost-live --live
```

While a task runs, the core keeps a Mac from going to sleep when idle. A closed
lid or an empty battery still stops the work.

Its settings name one of two workers: `disposable`, or `real` for
[work with packages and your own checks](docs/engineering/live-setup.md#use-the-real-worker).

Rehearse both first with the images above and the one for the real worker. This
only downloads packages from the public npm registry:

```sh
uv run --locked --extra core python scripts/rehearse_live.py
```

## Check your own repository

`outpost repo check` says whether a public repository is safe for Outpost and
prints each fix. It changes nothing. `outpost serve` does not accept such a
repository yet. Give the check a private folder with
[live.json and app.pem](docs/engineering/live-setup.md). Use another App than
`outpost serve`, unless both name the same repository. The
[check's rules](docs/spec/repo-check.md) list the settings it reads. Sign in to
the GitHub CLI as the repository's owner, then run:

```sh
uv run --locked --extra core outpost repo check OWNER/REPO --settings ~/outpost-check
```

## Check the local Docker worker

Use a local Docker daemon with a Unix socket. If the pinned image is
missing, fetch it once with the first command. The check itself never pulls.

```sh
docker pull alpine@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f
uv run --locked --extra core outpost docker-check
```

Expect `Docker check passed` after readiness, cancellation, refused token
reuse and container removal. The [probe](docs/spec/docker.md) creates a
temporary database. It has no access to your task queue and mounts no
checkout. It runs a fixed readiness command without an agent or model.

## Check a scripted repair

Use Git and the pinned image below for the optional coding check. The
image includes Python and Git. Skip the pull if it is already cached.

```sh
docker pull mcr.microsoft.com/playwright@sha256:2f05f8a734509a7b3f26a912639488ee08f58a7b292d14d62271bcff9038768f
uv run --locked --extra core outpost docker-check --code
```

The worker reproduces an addition bug, applies a fixed edit and reruns the
test. Expect `Repair verified` after the core validates the returned commit
and confirms container removal. The temporary queue stops at `SHIPPING`.
The check discards the repository and queue. It never publishes.

## Check a change

Use uv 0.11.33 (the CI version), Git, Make and Ruby 2.6 or newer. No gems
need to be installed. Install [actionlint](https://github.com/rhysd/actionlint)
to lint workflows locally too. Stage new files first so the checks can see them.

```sh
make check
```

This checks Python formatting, lint, strict types and tests, then builds a
source archive and wheel in `dist/`. It also checks local Markdown paths,
GitHub YAML, workflows and the required issue fields.
To include the same title check as CI, pass a proposed title.

```sh
PR_TITLE='docs: clarify the first user task' make check
```

See [repository controls](docs/engineering/repo-hygiene.md) for coverage and
limitations. Report security issues [privately](SECURITY.md).

[MIT license](LICENSE)
