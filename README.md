# Outpost

Outpost aims to let one developer hand off a coding task in the repository's
devcontainer and get a GitHub draft pull request back for review. Start with
the [roadmap](docs/product/roadmap.md) for the trial and first local milestone.

## Start here

1. Read the [shared rules](AGENTS.md) and [product brief](docs/product/vision.md).
2. Use the [docs index](docs/README.md) to find the relevant spec or design.
3. [Describe your change](CONTRIBUTING.md) and how to check it before editing.

## Check a change

Run from the repository root with Git, Make and Ruby 2.6 or newer. No gems
need to be installed. Install [actionlint](https://github.com/rhysd/actionlint)
to lint workflows locally too. Stage new files first so the checks can see them.

```sh
make check
```

This checks local Markdown paths, GitHub YAML, workflows and the required issue fields.
To include the same title check as CI, pass a proposed title.

```sh
PR_TITLE='docs: clarify the first user task' make check
```

See [repository controls](docs/engineering/repo-hygiene.md) for coverage and
limitations. Report security issues [privately](SECURITY.md).

[MIT license](LICENSE)
