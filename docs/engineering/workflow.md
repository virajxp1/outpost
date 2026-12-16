# From a proposal to `main`

## Define the change first

Open a **Change** or **Bug** issue. For a small, standalone change, you can
draft the [PR description](../../.github/pull_request_template.md) before editing
and skip the issue. Follow the [security policy](../../SECURITY.md) for
vulnerabilities.

| Spec field | What a reviewer needs |
| --- | --- |
| What | The outcome a user or contributor can observe |
| Why | The problem, who it affects and how to reproduce it for a bug |
| Acceptance criteria | A check with a clear pass or fail result for each outcome |
| Out of scope | The limits of the change and what should stay the same |

Resolve unclear criteria before starting. For changes across components,
include the approach, risks and verification plan in the issue.

## Make one focused change

Branch from `main`. Keep each change [small enough to review on its own](https://google.github.io/eng-practices/review/developer/small-cls.html).
Include the tests and any affected docs in the same PR.

- For a product behavior change, update the [living spec](../spec/README.md)
  and add a test that fails without the change. For a bug, reproduce the
  failure before applying the fix.
- For a design change, update the [architecture overview](../architecture/overview.md).
- If the plan changes, edit the [roadmap](../product/roadmap.md) in place.
  Remove items in the PR that ships them.

## Verify and review

1. Run the [local checks](../../README.md) before pushing. Also check each
   acceptance criterion, including any manual checks the change needs.
2. Use a [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/)
   title such as `docs: explain how to verify a change`. Fill in the template
   and link the issue when one exists. [Check the draft](repo-hygiene.md) locally.
3. Pair each criterion with a named test or reproducible check and its result.
   For example, for a corrected link, give the starting page, the link text
   and the page that opened. Record any gaps or failures.
4. Review against the spec and [code standards](standards.md). Resolve review
   threads and fix failures. Squash-merge once the criteria are verified and
   CI passes.
