# Outpost

Outpost is a self-hosted coding runner. The goal is to send a task from your
phone, close your laptop and review a draft pull request on GitHub. The design
gives each task a temporary machine running the repository's own environment.
You decide what to merge.

The [offline task engine](docs/spec/tasks.md) saves tasks locally. You can
submit, inspect and cancel them. A [Docker check](docs/spec/docker.md) exercises a disposable
worker. The [Git handoff](docs/spec/bundles.md) tests proposed commits in
disposable repositories. Run `uv run --extra core pytest -q tests/test_bundles.py tests/test_bundle_limits.py`
with Git installed to check accepted and refused bundles. See the
[isolation check](docs/spec/bundles.md) for the real Docker run.
Autonomous coding and draft publication remain on the [roadmap](docs/product/roadmap.md).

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

## Set the daily budget

Set a limit before a core can claim tasks. This example sets a shared limit
of 200 USD cents for the database, then shows usage for the current UTC day.

```sh
uv run --locked --extra core outpost budget --db "$db" --set-cents 200
uv run --locked --extra core outpost budget --db "$db"
```

Usage includes pending reservations. Changing the limit retains today's
charges. See the [spending rules](docs/spec/spending.md).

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
