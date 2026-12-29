# Repository controls

## Checks before merge

[Real Docker](../../.github/workflows/docker.yml) runs separately on pull
request open, reopen and new commits. Metadata edits only rerun Repository
checks. A newer Docker run cancels the previous run for that pull request.

The job uses a disposable GitHub-hosted Ubuntu Arm64 VM and pulls the three
public images pinned by the Docker adapter. It shares no cache between runs.
The Docker checks remove their own resources and GitHub discards the VM after
the job, including on cancellation or timeout (15 minutes). Docker failure fails
the job. See the run summary for the failed command and its last 20 lines.
A second job runs the same checks after replacing Docker with Ubuntu's
`docker.io` package, which the cloud image installs. A third job runs
[check_image.py](../../scripts/check_image.py) with a 20-minute limit. It builds
the cloud image in an Ubuntu container and boots it as a core and as a worker.
Its log shows the failure, and the script lists what it does not cover. It is
only for GitHub-hosted runners, because it changes kernel settings of its host
and leaves its container, volumes, image and loop device for GitHub to discard
with the VM. It refuses to run outside GitHub Actions, but cannot tell a
self-hosted runner apart. Ubuntu's packages change, so rerun this job before a
paid run, on a pull request that is up to date with `main`. An older one tests
its own old code.

To reproduce on Arm64 with Docker 28 or newer, pull the
[images](../../README.md) and run the checks in order. The model and GitHub
transports are fixtures. No service credentials are needed.

```sh
uv run --locked --extra core python scripts/check_local.py
uv run --locked --extra core python scripts/check_worker.py
uv run --locked --extra core python scripts/check_devcontainer.py
uv run --locked --extra core python scripts/check_workspace.py
```

[GitHub Actions](../../.github/workflows/check.yml) splits
[`make check`](../../Makefile) into static checks and four pytest jobs, and
adds the panel browser check. Each runner executes its shard serially.
Repository checks requires all six jobs to succeed. It runs on every pull
request, including edits to the title or description.

The local [test runner](../../scripts/check_tests.py) runs two groups of independent
modules concurrently, then runs everything else serially. The cap applies per
checkout. Leave tests that need real clocks, ports, signals or Docker in the
serial group. New modules run there by default. With `OUTPOST_REAL_DOCKER=1`,
the entire suite runs serially. Any failing group fails the check.

Each process gets its own temporary directory and pytest cache. The runner
removes both after the process exits. Direct pytest runs keep failed test
directories for debugging. To compare with a serial run after `make check`,
use `uv run --no-sync pytest -q src tests`.

The [checker](../../scripts/check.rb)
covers the following cases.

- Inline Markdown links to local files and directories must resolve to tracked
  paths. Check anchors, reference links and external sites during review.
- GitHub YAML must parse. Both issue forms must require all four spec fields.
  Bug reports also require reproduction steps. Review the rendered forms for
  layout and meaning.
- A proposed title must have a lowercase type, optional scope, optional
  breaking-change marker and a description, such as `fix(parser): handle blank lines`.
- [Change specs](../../scripts/check_spec.rb) use the [template](../../.github/pull_request_template.md)
  headings and evidence table. Fill in What, Why and Out of scope. Give every
  criterion a result in the second column. Escape literal table pipes with
  a backslash. To check a draft locally, run `PR_BODY_FILE=path/to/draft.md make check`.
  The same script checks that every local link target exists, that every
  requirement's verification cell links test files that each mention its ID
  anywhere in the file, and that each test named in a `docs/spec/` verification
  link exists in the linked test file. It parses Markdown (including code
  blocks, comments and reference links) and reuses the project's already-locked
  `markdown-it-py` dependency.
  [Tests](../../scripts/test_check_spec.rb) cover valid and drifted spec links.
- In CI, `pytest` fails when any test is skipped, xfailed, xpassed or a module
  is skipped at collection, unless its pytest node id is listed with a one-line
  reason in [`tests/ci_skip_policy.py`](../../tests/ci_skip_policy.py). The root
  [`conftest.py`](../../conftest.py) loads that plugin for every test directory.
  Local runs keep pytest's normal behavior.
  [Tests](../../tests/test_ci_skip_policy.py) cover the test-integrity policy.
- The [panel browser check](../../scripts/check_mobile.py) runs in its own job with
  the Chrome of the runner image. `make check` leaves it out because it needs a
  browser.
- Workflow files must pass [actionlint](https://github.com/rhysd/actionlint)
  (expressions, contexts and job syntax). `make check` skips this step locally
  when actionlint isn't installed, and CI requires the checksum-verified binary.
- [Workflow policy](../../scripts/check_workflows.rb) enforces Outpost's
  [GATE-4 and GATE-6 rules](test-repository.md) on its own workflows:
  least-privilege `permissions`, full-SHA action pins, no `pull_request_target`
  or `workflow_run` triggers, no secrets in `pull_request` jobs, a job timeout
  and workflow concurrency. [Tests](../../scripts/test_check_workflows.rb)
  cover each rule.

These checks cover the repository. Reviewers still verify the evidence for
each acceptance criterion. A requirement ID alone cannot prove test coverage.

## GitHub settings

| Control | Policy |
| --- | --- |
| [Rules for main](https://github.com/virajxp1/outpost/rules?ref=refs%2Fheads%2Fmain) | Require a pull request, resolved conversations and passing **Repository checks** on an up-to-date branch. Block force pushes and deletion. |
| [Ownership](../../.github/CODEOWNERS) | Route reviews to the maintainer. With one maintainer, no second approval is required. |
| Merging | Squash using the title and description. Delete merged branches automatically. |
| [Actions security](https://docs.github.com/en/actions/reference/security/secure-use) | Pin actions to full commit SHAs. The check gets read-only access to repository contents and no persistent Git credentials. |
| Vulnerabilities | Enable secret scanning, push protection, CodeQL default setup, Dependabot alerts and security updates. Use [private reporting](../../SECURITY.md). |

[Dependabot](../../.github/dependabot.yml) checks Actions weekly. It waits 7 days
after each release and groups the updates into one PR. Only Dependabot's
own PRs use its generated description. Their scope is dependency updates for
maintenance or security. Check that the diff is limited to the named packages
and their lock or pin changes, then verify CI. Review behavior changes separately.

When changing
a required job name, run the new job successfully before switching the
[required check](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks).
Keep the old job until the rule points to the new one.
