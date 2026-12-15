# Outpost

Outpost is in product definition. The [roadmap](docs/product/roadmap.md)
starts with choosing the first user task and defining how to tell it worked.
There is no application to install or run yet.

## Start here

1. Read the [shared rules](AGENTS.md) and [product brief](docs/product/vision.md).
2. Use the [docs index](docs/README.md) to find the relevant spec or design.
3. [Describe your change](CONTRIBUTING.md) and how to check it before editing.

## Run the CLI

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
run from the repository root. uv uses Python 3.12 and installs locked packages
on first use. The [CLI](docs/spec/cli.md) prints help and version information.
It does not start tasks or contact any services.

```sh
uv run --locked outpost --version
uv run --locked outpost --help
```

## Check a change

Use uv, Git, Make and Ruby 2.6 or newer. No gems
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
