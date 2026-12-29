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
   Add no workflows, secrets, environments or collaborators.
2. Protect the default branch and
   [record the evidence](test-repository.md#check-the-settings-with-a-script).
   Record it again before step 5 and before step 6.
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
3. Delete `recorded.json`, `before_install.json` and `handoff.json` and
   [record them again](test-repository.md#check-the-settings-with-a-script),
   because they list the App's permissions too.

## Live task

Run this only after both checks above pass.

1. Start Docker and pull the three images listed in the
   [README](../../README.md#return-a-draft-from-a-local-core).
2. Save the settings as `~/outpost-live/live.json` with your own repository
   and IDs. Prices are US cents per million tokens. The daily limit is in cents:

   ```json
   {
     "repository": "OWNER/REPO",
     "app_id": 123,
     "installation_id": 456,
     "model": "anthropic/claude-haiku-5.5",
     "provider": "amazon-bedrock",
     "input_price": 10,
     "output_price": 50,
     "daily_cents": 20
   }
   ```

   To change how long [task files](../spec/files.md) stay or how much space
   they use, add
   `"files": {"retention_days": 7, "total_bytes": 67108864}`. These are the
   defaults.

   The [repository check](../spec/repo-check.md) uses the same App and folder
   for this repository and adds the optional `repo_check` setting. To check
   another repository, make a separate App and a separate folder such as
   `~/outpost-check`, because the live core stops if its App reaches two.

   To start tasks from your phone, complete the
   [Discord setup](discord.md) and add the `discord` setting it prints.

3. Delete `handoff.json` and
   [record it again](test-repository.md#check-the-settings-with-a-script).
   The core refuses a record over an hour old.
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

Stop the core with Ctrl-C before you merge a draft, change the repository's
settings or push to it. A change that the gate files do not list stops GitHub
access until you repeat the setup. Create the OpenRouter key shortly before
the start, because tasks fail once it has expired. The core stops after 23
hours. To run it again:

1. Close or merge the draft and delete its `outpost/` branch. The gate script
   accepts only the default branch.
2. If you closed it, delete `handoff.json` and record that file again. If you
   merged it, the default branch moved, so delete and record all three files.

Keep the folder as long as you use the repository, because it numbers the
branches. If a run stops GitHub access, uninstall the App, find the cause,
record all three gate files again and install the App again. Then put the new
installation ID in `live.json` and delete `tasks.db.installation-stop`.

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
