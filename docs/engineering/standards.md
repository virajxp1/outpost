# Code standards

Use tools and CI for rules that can be checked automatically. Apply these
judgments during design and review.

## Correctness

- Validate input at system boundaries. Use types and constraints that keep
  invalid states out of the rest of the system.
- Handle failures explicitly. Give callers enough information to recover
  without exposing private data. Never silently discard errors.

## Tests

- Test through public interfaces. Each [requirement](../spec/README.md)
  needs a test that fails if its behavior breaks. Include the requirement ID
  in the test name or a comment.
- Cover relevant limits and failure paths. For a bug, keep the test that
  reproduces it as a regression check.
- Control time, randomness and external dependencies where they affect results.
  Investigate flaky tests and fix the cause. A passing retry alone proves
  nothing about the original failure.

## Design and readability

- Build only what the spec needs. Give each module one clear responsibility.
- Follow existing patterns. Explain any departure and its trade-offs in the PR.
- Use names from the [product vocabulary](../product/vision.md). Explain
  non-obvious constraints in comments. Delete dead code.

## Dependencies and access

- Justify each new dependency in the PR. Check maintenance and license
  compatibility. Commit the ecosystem's lockfile when supported.
- Grant tokens, services and automation only the permissions they need.
  Keep credentials out of source, logs, fixtures and review evidence.
