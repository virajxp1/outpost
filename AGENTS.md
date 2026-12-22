# Working on Outpost

These rules apply to people and agents. Keep provider-specific files as pointers
to this file, so the rules cannot drift apart. Put mechanical checks in
`make check`, so contributors and CI run the same ones.

## Start with the outcome

Read the [vision](docs/product/vision.md) before a non-trivial change. Use the
[roadmap](docs/product/roadmap.md) for priorities and the
[architecture overview](docs/architecture/overview.md) for system boundaries.
Examples and open questions are not settled, so do not infer product
requirements from them.

Before editing, specify the observable change, the problem it solves, testable
acceptance criteria and what stays out of scope. Use an issue and carry the
spec into the PR. For a small standalone change, draft the PR description
first and skip the issue. Clarify criteria that have no clear pass condition.

## Deliver one verifiable change

- Branch from `main`. Follow the [workflow](docs/engineering/workflow.md)
  and [code standards](docs/engineering/standards.md).
- For product behavior changes, update the [living spec](docs/spec/README.md)
  and add tests that fail without the change. Update affected docs together.
- Run `make check` before pushing. Map every criterion to evidence in the PR.
  State any gaps. Fix failing checks without skipping or weakening them, because a
  bypassed check hides the fault it guards against.
- Use a Conventional Commits title. Explain why the change is needed, including
  new dependencies, trade-offs and assumptions. Wait for green CI before merge.
- Never commit secrets, credentials, local configuration or private briefs. The
  repository is public, and Git history keeps what a later commit deletes.

## Keep one current source for each fact

Edit docs in place. Remove shipped roadmap items in the change that ships them.
Keep current constraints and rationale beside the design. Use Git, issues and
review discussions to understand earlier decisions. Do not add progress logs,
changelogs, decision archives, versioned copies or commented-out implementations:
they go stale and compete with the current source.

If context is missing, check the docs, code and history. Ask before making a
hard-to-reverse choice. For reversible choices, use judgment and state the
assumption in the PR.
