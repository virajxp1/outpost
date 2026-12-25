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

Before you start, you need a Discord server you manage. The check talks only
to Discord. It uses a temporary queue, synthetic Git work and a fake validator.

1. Create an application in the [developer portal](https://discord.com/developers/applications).
   On its Bot page, reset the token and copy it. Keep it private.
2. Create an empty private text channel. Only you and the bot may be members.
   Enable Developer Mode under Advanced in Discord, then copy the channel ID.
3. Run `uv run --locked --extra core python scripts/check_discord.py --live`.
   Paste the token at the hidden prompt. The script finds your user ID and
   offers to enable Message Content Intent.
4. Open the invite link it prints and add the bot to your server. Add the bot
   to the private channel. The link asks only for View Channel, Send Messages
   and Read Message History.
5. Enter the channel ID. The script refuses a channel that
   everyone can view and asks about any other role or member its permissions
   let in. It cannot detect administrators or the server owner, who can view
   every channel.
6. Within five minutes send `!start first`. Copy `!cancel NUMBER` from the
   receipt into a new message.
7. When the terminal confirms the cancellation, send `!start second`. Expect
   one synthetic link on the second receipt and `PASS` in the terminal.

The messages stay in the channel. You can repeat the check without deleting them.

## Run on the core

Pass `discord=DiscordConfig(owner_id, channel_id, SecretStr(bot_token))`
to `outpost.service.run_core` using string IDs and
`outpost.surfaces.discord.DiscordConfig`. This Python option defaults off,
and no launcher or CLI command sets it yet.
Set `time_limit_seconds` and `budget_cents` there to change the limit for each
Discord task. Keep credentials in the core process. Use one bot per queue. The
listener shares the core lock, repository policy, dispatch checks and access
revocation.

Wait for the listening marker after each startup. If you see two, only messages
after the second count. Messages sent before it are
skipped, so an old command cannot start spending after a restart. Send a
cancellation again if the core restarted. Send [commands](../spec/discord.md)
as new messages. Discord can see them, so keep secrets out of prompts.

- **Receipts.** A receipt identifies the request before it is queued. Only the
  receipt bound at submission can receive the result. Discord checks nonces for
  only a few minutes, so a crash can leave an orphan receipt.
- **Results.** The link replaces the receipt text. An edit is safe to retry and
  keeps one link per task, but Discord may not notify you, so check the channel.
  A task continued through the owner API delivers there, not to Discord.
- **Other outcomes.** Only success and `!cancel` change a receipt. For a task that
  failed, expired or was cancelled elsewhere, use `outpost status NUMBER`. A
  request also gets a receipt if its repository is refused. It stays queued
  while the installation is stopped or a safeguard fails. If the core does not
  serve that repository, it ends as FAILED with a [reason](../spec/tasks.md).
- **Ignored messages.** The core logs the ID of each owner message that is not a
  valid command and of each cancellation it refuses. A
  message without text is a file on its own, or Message Content Intent is off.
- **Lost receipts.** If a receipt is deleted or you switch to another bot, the
  result stays pending. Read the link with `outpost status NUMBER`.
- **Denied access.** After a refused token, lost permission or deleted channel the
  core logs `Discord control is off` and keeps running without Discord. Fix the
  cause, then restart the core. Losing only Read Message History while the core
  runs is not logged, because Discord then returns an empty list. A restart
  detects it.
- **Rate limits.** The bot respects [Retry-After](https://docs.discord.com/developers/topics/rate-limits).
- **Bursts.** Discord returns at most 100 messages per poll and does not document
  which ones when more are waiting. Keep the channel for commands only.
- **Mentions.** Every create and edit sends `allowed_mentions` with an empty
  parse array. No prompt or worker text is sent back.
