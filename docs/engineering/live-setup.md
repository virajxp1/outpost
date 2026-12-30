# Set up the live checks

These steps prepare one paid model request, one GitHub draft on a throwaway
repository and then one real task that uses both. Do them in this order. You
need an arm64 computer, such as a Mac with Apple silicon, with uv, Git, Docker,
OpenSSL and the [GitHub CLI](https://cli.github.com/). Sign in to it with
`gh auth login` as the owner of the test repository. Run every command from
your Outpost checkout. The [live spec](../spec/live.md) says what each check
does.

Keep every secret in one private folder outside any Git checkout:

```sh
mkdir -m 700 ~/outpost-live
```

## Model check

1. Open [OpenRouter privacy settings](https://openrouter.ai/settings/privacy).
   Turn on zero data retention for every model group. For Safety Retention
   choose **ZDR only**. Without it, OpenRouter
   [still allows providers that keep prompts to detect abuse](https://openrouter.ai/docs/guides/features/zdr).
2. Open [Credits](https://openrouter.ai/settings/credits). Add the smallest
   amount and leave auto top-up off. The balance is the most you can lose.
   Add no provider keys of your own, because a key limit
   [ignores their spend](https://openrouter.ai/docs/guides/overview/auth/management-api-keys).
3. Open [Keys](https://openrouter.ai/keys) and create a key named
   `outpost-live`. Set the credit limit to **$1**, no reset, and an expiry of
   **one day**. Copy the key. OpenRouter shows it once.
4. Save it. Paste the key after running this, then press Return:

   ```sh
   (umask 077; read -rs k; printf '%s\n' "$k" > ~/outpost-live/router-key)
   ```

5. Run the check once. It costs a fraction of a cent:

   ```sh
   uv run --locked python scripts/live_smoke.py model --live \
     --key-file ~/outpost-live/router-key --out ~/outpost-live/reply.sse
   ```

   The script refuses a key with wider limits. A $1 key for one day is the
   safe choice, because a leaked key can spend its whole limit. To use a wider
   key anyway, add `--accept-key-limits` here, to the live task check and to
   `outpost serve`. It prints the key's limits and relaxes nothing else.

6. Read `reply.sse` before sharing it. It should hold only the test edit.

The script uses `anthropic/claude-haiku-5.5` on `amazon-bedrock` with reasoning off. On
2026-12-22 the [zero-retention list](https://openrouter.ai/api/v1/endpoints/zdr)
showed it without safety retention at $0.10 per million input tokens and
$0.50 per million output tokens. The script checks the list again and the
request refuses a higher price.

## GitHub check

1. Create a **public** repository with the four [example files](#example-files)
   and nothing else. Protected branches on GitHub Free
   [need a public repository](https://docs.github.com/en/rest/branches/branch-protection).
   Add no workflows, secrets, environments or collaborators. Only the
   [real worker](#files-for-the-real-worker) comes with a workflow, which you add
   later.
2. Protect the default branch. In the repository open **Settings**,
   **Branches**, **Add classic branch protection rule**. Enter the default
   branch name. Turn on **Require a pull request before merging**, **Require
   approvals** with 1, **Dismiss stale pull request approvals when new commits
   are pushed** and **Do not allow bypassing the above settings**. Leave force
   pushes and deletions off. Click **Create**. Only this smoke check needs the
   rule. The core requires two [rulesets](#prepare-the-sandbox) instead. Then
   go through the
   [checklist](test-repository.md#what-you-confirm-yourself).
3. Create the App. Click your picture, then **Settings**, **Developer
   settings**, **GitHub Apps**, **New GitHub App**.
   - Enter any name and your repository's address as the homepage.
   - Under Webhook, clear **Active**.
   - Under Repository permissions set **Contents** and **Pull requests** to
     **Read & write**. Set **Checks**, **Commit statuses** and
     **Deployments** to **Read-only**. Metadata becomes read-only by itself.
     Set no others.
   - Choose **Only on this account**, then **Create GitHub App**.
4. Note the **App ID** on the App's page. Then open **Credentials**, **Key
   pairs** and click
   [**New key**](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/managing-private-keys-for-github-apps).
   Move the download and protect it:

   ```sh
   mv ~/Downloads/YOUR-APP*.pem ~/outpost-live/app.pem
   chmod 600 ~/outpost-live/app.pem
   ```

5. On the App's page click **Install App**, then **Install**. Choose **Only
   select repositories** and pick the test repository. The number at the end
   of the next page's address is the installation ID.
6. Run the check:

   ```sh
   uv run --locked python scripts/live_smoke.py github --live \
     --repo OWNER/REPO --app-id APP_ID --installation-id INSTALLATION_ID \
     --private-key-file ~/outpost-live/app.pem
   ```

### Update an App with the old permissions

An App made before the three read-only permissions were needed gets a message
that names them, and the core does not start. Stop an older version of the core
first, because it leaves a lasting stop when it sees the new permissions.

1. On the App's page open **Permissions & events**. Set **Checks**, **Commit
   statuses** and **Deployments** to **Read-only**. Save.
2. Open [your installations](https://github.com/settings/installations), then
   the App, and accept the new permissions.

## Live task

Run this only after both checks above pass. The core serves only
`virajxp1/outpost-sandbox` ([LIVE-9](../spec/live.md#live-core)).

1. Start Docker and pull the three images listed in the
   [README](../../README.md#return-a-draft-from-a-local-core).
2. Save the settings as `~/outpost-live/live.json` with the repository and
   your App's IDs. `repository_id` is GitHub's number for the repository:
   `gh api repos/OWNER/REPO --jq .id` prints it. Prices are US cents per million tokens. The daily limit is in cents:

   ```json
   {
     "repository": "OWNER/REPO",
     "app_id": 123,
     "installation_id": 456,
     "model": "anthropic/claude-haiku-5.5",
     "provider": "amazon-bedrock",
     "input_price": 10,
     "output_price": 50,
     "daily_cents": 20,
     "worker": "disposable",
     "repo_check": {"repository_id": 789}
   }
   ```

   `worker` has no default. The core refuses to start without it. These steps use
   the disposable worker. The [real worker](#use-the-real-worker) needs more
   settings.

   To change how long [task files](../spec/files.md) stay or how much space
   they use, add
   `"files": {"retention_days": 7, "total_bytes": 67108864}`. These are the
   defaults.

   The [repository check](../spec/repo-check.md) uses the same App and folder
   for this repository. To check another repository, make a separate App and a separate folder such as
   `~/outpost-check`, because the live core stops if its App reaches two.

   To start tasks from your phone, complete the
   [Discord setup](discord.md) and add the `discord` setting it prints.

3. [Check the repository](#prepare-the-sandbox) until it says `READY`.
4. Run the check. It submits one task, verifies the draft and removes it:

   ```sh
   uv run --locked --extra core python scripts/check_live_cli.py \
     ~/outpost-live --live
   ```

To keep a draft for review, serve the folder instead. Leave it running and
submit from a second terminal with the options it prints:

```sh
uv run --locked --extra core outpost serve ~/outpost-live --live
printf '%s\n' 'Fix lib/add.sh' | uv run --locked outpost submit OWNER/REPO \
  --seconds 600 --budget-cents 10 --wait --core URL --token-file FILE
```

You can merge drafts, push and work on other branches while the core runs.
Create the OpenRouter key shortly before the start. The core checks it before each
task and refuses the task once the key has expired or has wider limits. The core stops after 23 hours. Start it again with the same
command.

While a task runs, the core keeps a Mac from going to sleep when idle. A closed
lid or an empty battery still stops the work.

To see whether the core may work on the repository, and until when, run

```sh
uv run --locked outpost repo status --core URL --token-file FILE
```

- `PAUSED` names the reason, as of the last use of GitHub. Correct it there,
  then run the repository check again. Finished work waits for up to seven days and goes on by itself.
- `STOPPED` means the App reached more than agreed. Uninstall the App, find
  the cause and install it again. Then put the new installation ID in
  `live.json`, check the repository and delete `tasks.db.installation-stop`.

Keep the folder as long as you use the repository, because it numbers the
branches.

### Prepare the sandbox

Do this once for `virajxp1/outpost-sandbox`, with the core stopped:

1. Add `"repo_check": {"repository_id": 1507786477}` to
   `~/outpost-live/live.json`.
2. Run the check:

   ```sh
   uv run --locked --extra core outpost repo check virajxp1/outpost-sandbox \
     --settings ~/outpost-live
   ```

3. It refuses and prints one command for each missing ruleset,
   `outpost-branches` and `outpost-tags`. Run both commands. They create the
   rulesets as you, and exempt only repository admins.
4. Correct anything else it names. Repeat step 2 until it says `READY` and
   prints until when the core accepts the result.
5. Delete `recorded.json`, `before_install.json` and `handoff.json` if you have
   them. Nothing reads them any more.

**Every day of use:** repeat step 2. The result counts for 24 hours. The core
warns two hours before that ends. You can run the check while the core works,
and it takes effect at once. Restart the core after a change to `live.json`.

Run the check again after you change a ruleset, the default branch, a secret,
an environment, a runner, a webhook or who has access. The core cannot see most
of these by itself, so it learns of them only at your next check. Turn off
auto-merge on every open pull request before you loosen a ruleset, because a
waiting one could then merge.

### Use the real worker

The real worker installs npm packages, lets the agent work over many turns and
runs your checks ([LIVE-11](../spec/live.md#live-core)). It too serves only
`virajxp1/outpost-sandbox`. The files that it needs do not fit the limits of the
disposable worker, so the live task check above no longer works after step 1.

1. Merge the [files for the real worker](#files-for-the-real-worker) into the
   default branch as yourself.
2. Stop the core. Pull the image for the agent and the checks, in addition to the
   three from the README:

   ```sh
   docker pull node@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400
   ```

3. Create a new OpenRouter key with a credit limit of **$2**, a **daily** reset and
   an expiry **within 90 days**. Save it as in the
   [model check](#model-check) and delete the old key. The real worker refuses any
   other key, and `--accept-key-limits` too.
4. Change `~/outpost-live/live.json`. Keep the other settings:

   ```json
   {
     "model": "anthropic/claude-haiku-5.5",
     "provider": "amazon-bedrock",
     "input_price": 10,
     "output_price": 50,
     "daily_cents": 200,
     "worker": "real",
     "environment": {
       "image": "node-22-alpine",
       "folders": ["."],
       "checks": ["npx --no-install tsc --noEmit index.ts"],
       "check_seconds": 300
     }
   }
   ```

   The model and both prices must be these. `daily_cents` may be lower. `folders`
   names up to five folders that hold a `package-lock.json`. `checks` are one to
   five commands. They appear in public drafts, so put no secret in them. Every
   check must pass on the default branch, or each task ends before the agent
   starts. If `discord` has `time_limit_seconds` or `budget_cents`, remove both, so
   that a Discord task gets 45 minutes and 50 cents. An earlier setup set 10
   minutes and 10 cents, which is too little here.
5. [Check the repository](#prepare-the-sandbox) until it says `READY`.
6. Serve the folder and submit a task from a second terminal:

   ```sh
   uv run --locked --extra core outpost serve ~/outpost-live --live
   printf '%s\n' 'Set the price in index.ts to 2' | uv run --locked outpost submit \
     virajxp1/outpost-sandbox --seconds 2700 --budget-cents 50 --wait \
     --core URL --token-file FILE
   ```

7. Read the draft. It names the checks and the commit. `outpost status NUMBER`
   gives the reason if the task failed.

To go back to the disposable worker, set `worker` to `disposable`, remove
`environment` and bring back a $1 key and the [example files](#example-files).

### Files for the real worker

`package.json`

```json
{"name": "outpost-sandbox", "private": true, "devDependencies": {"typescript": "5.9.3"}}
```

`package-lock.json`: run `npm install --package-lock-only` beside `package.json`
and commit the result. Every package must come from the public npm registry with
a SHA-512 hash.

`index.ts`

```ts
export const price: number = 1
```

`.gitignore`

```text
node_modules
```

`.github/workflows/check.yml`

```yaml
on: [push, pull_request]
permissions:
  contents: read
jobs:
  check:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          persist-credentials: false
      - run: npm ci --ignore-scripts
      - run: npx --no-install tsc --noEmit index.ts
```

The [workflow rules](../spec/workflows.md) allow no secrets, no write access and
no environment in a workflow that a push or a draft can start.

### Example files

`.devcontainer.json`

```json
{"image": "alpine@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f"}
```

`README.md`

```text
Adds two numbers.
```

`lib/add.sh`

```sh
echo $(($1 - $2))
```

`test.sh`

```sh
[ "$(sh lib/add.sh 3 1)" = 4 ] && printf PASS
```

`test.sh` must exit 1 before the fix and print only `PASS` after it. The
[worker spec](../spec/worker.md) lists the other limits.

## Clean up

1. Delete the key on the [Keys](https://openrouter.ai/keys) page.
2. In GitHub open **Settings**, **Applications**, **Installed GitHub Apps**,
   **Configure**. Click **Uninstall**. Do this at once if a check fails.
3. Delete the App's private key, the `~/outpost-live` folder and, when you
   are done testing, the repository.
