# Private Discord control

The [core](cloud.md) has no public ingress, so Discord cannot call it. The
core polls [channel messages](https://docs.discord.com/developers/resources/message)
over outbound HTTPS every five seconds instead.

| Option | Why it was or was not chosen |
| --- | --- |
| [HTTP interactions](https://docs.discord.com/developers/interactions/overview) | Need a public endpoint that verifies Ed25519 signatures. Rejected to keep the core private. |
| [Gateway](https://docs.discord.com/developers/events/gateway) interactions | Need no endpoint or Message Content access. They do need a WebSocket dependency, heartbeats, session resume and a reply within three seconds. |
| Polling (chosen) | Uses the standard library. A failed poll is repeated from the same message ID, so a short outage loses no command. Costs up to five seconds of delay and Message Content access. |

There is no inbound request to verify. Authenticity comes from Discord's TLS
certificate and the bot token on each call. Only that response supplies user
and channel IDs.

## Run the approved live check

Before you start, you need a Discord server you manage and the private folder
from the [live setup](live-setup.md). The check talks only to Discord. It uses a
temporary queue, synthetic Git work and a fake validator.

1. Create an application in the [developer portal](https://discord.com/developers/applications).
   On its Bot page, reset the token and copy it. Paste it after running this,
   then press Return:

   ```sh
   (umask 077; read -rs t; printf '%s\n' "$t" > ~/outpost-live/discord-token)
   ```

2. Create an empty private text channel. Only you and the bot may be members.
   Enable Developer Mode under Advanced in Discord, then copy the channel ID.
3. Run the check. It finds your user ID and offers to enable Message Content
   Intent:

   ```sh
   uv run --locked --extra core python scripts/check_discord.py \
     ~/outpost-live --live
   ```

4. Open the invite link it prints and add the bot to your server. Add the bot
   to the private channel. The link asks only for View Channel, Send Messages
   and Read Message History.
5. Enter the channel ID. The script refuses a channel that
   everyone can view and asks about any other role or member its permissions
   let in. It cannot detect administrators or the server owner, who can view
   every channel.
6. Within five minutes send `!start first` from your phone. Copy
   `!cancel NUMBER` from the receipt into a new message. Expect a reply that
   says the request was cancelled.
7. When the terminal confirms the cancellation, send `!start second`. Close
   Discord on every other device, because an open app can hold back phone
   notifications. Lock your phone, then press Return in the terminal. Expect one
   reply with a synthetic link.
8. Say whether the locked phone showed a notification for that reply. Expect
   `PASS` and the `discord` setting for `live.json`.

The messages stay in the channel. You can repeat the check without deleting them.

## Turn it on

Discord is off unless `live.json` has a `discord` setting:

```json
"discord": {
  "owner": "YOUR_USER_ID",
  "channel": "CHANNEL_ID"
}
```

Keep the quotes around both IDs. Each Discord task gets 120 seconds and 10 cents
with the disposable worker, and 45 minutes and 50 cents with the
[real worker](live-setup.md#use-the-real-worker). To change that, add
`time_limit_seconds` or `budget_cents`, for example 600 seconds for the disposable
worker. The real worker allows at most 3600 seconds and 50 cents. The budget,
including the default, cannot exceed `daily_cents`. The token stays in `discord-token`, never in
`live.json` or on the command line. Then start `outpost serve` as in the [live setup](live-setup.md#live-task). To
turn Discord off, remove the setting. Use one bot per queue. The listener shares
the core lock, repository policy, dispatch checks and access revocation.

Wait for the listening marker after each startup. If you see two, only messages
after the second count. Messages sent before it are skipped, so an old command
cannot start spending after a restart. Send a cancellation again if the core
restarted. Send [commands](../spec/discord.md) as new messages. Discord can see
them, so keep secrets out of prompts.

- **Receipts.** A receipt identifies the request before it is queued. Discord
  checks nonces for only a few minutes, so a crash can leave an orphan receipt.
- **Results.** Each task ends with one new reply that mentions you: the draft
  link, or that it failed, expired, was lost or was cancelled. Discord does
  not document that an edit notifies anyone. A mention does, unless your
  [own settings](https://docs.discord.com/developers/resources/message#allowed-mentions-object)
  silence it or the [Discord app is open](https://support.discord.com/hc/en-us/articles/218892547)
  on that phone. A task continued through the owner API delivers there instead.
- **Failures.** A failed task may still have opened a draft that the core could not
  verify. Check GitHub before you send the work again.
- **Stopped core.** Nothing is sent while the core is off, including after its
  23 hours. Stop it before you merge a draft, because a moved default branch
  [stops GitHub access](live-setup.md#live-task). The next start with the same
  owner and channel sends waiting results.
- **Duplicates.** The nonce covers a retry within minutes. After that the core
  looks for its reply in the channel before it posts. A second reply is still
  possible if you delete the first before the core records it, if you switch to
  another bot at that moment or if Discord accepts a request long after it timed
  out.
- **Waiting requests.** A request gets a receipt before its repository is checked.
  It stays queued while the installation is stopped or a safeguard fails. Use
  `outpost status NUMBER`. If the core no longer serves that repository, the
  task ends and the reply says why.
- **Ignored messages.** The core logs the ID of each owner message that is not a
  valid command and of each cancellation it refuses. A
  message without text is a file on its own, or Message Content Intent is off.
- **Denied access.** After a refused token, lost permission or deleted channel the
  core logs `Discord control is off` with the cause and keeps running without
  Discord. Fix the cause, then restart the core. Discord can return empty lists
  after Read Message History is revoked. The core then sees no commands and logs
  nothing until it has a result to send. When the result search returns no
  messages, the core checks read access using its listening marker or the task
  receipt. If both were deleted, it posts a history check without a mention.
- **Rate limits.** The bot respects [Retry-After](https://docs.discord.com/developers/topics/rate-limits).
- **Bursts.** Discord returns at most 100 messages per page and does not document
  which ones when more are waiting. Keep the channel for commands only.
- **Untrusted text.** No prompt, error or worker text is sent back, except the name of a file the
  core refused, with unusual characters escaped. Only your own
  ID is in `allowed_mentions`, and link previews are off.
