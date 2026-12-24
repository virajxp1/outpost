# Private Discord control

The [core](cloud.md) has no public ingress. Discord's
[HTTP interactions](https://docs.discord.com/developers/interactions/overview)
require an accessible endpoint with Ed25519 verification over timestamp and
raw body. Instead, poll [channel messages](https://docs.discord.com/developers/resources/message)
over outbound HTTPS every five seconds. The client verifies Discord's TLS
certificate, presents the bot token and never follows redirects. Only the
authenticated response supplies user and channel IDs. No interaction endpoint,
public listener or signature bypass is installed. This trades latency and
Message Content access for a simple private connection.

## Set up a dedicated bot

1. Create a Discord application in the [developer portal](https://discord.com/developers/applications).
   On Bot enable Message Content Intent. Keep its token private.
2. Install the bot in your test server using the bot scope. Restrict it to
   one empty private text channel with View Channel, Read Message History
   and Send Messages. Restrict channel membership to the owner and bot.
   Discord can see commands and links. Keep secrets out of prompts.
3. Enable Developer Mode under Advanced in Discord. Copy your user ID and
   the channel ID. Use numeric IDs, never names.

## Approved live check

1. After approval run `uv run --locked --extra core python scripts/check_discord.py --live`.
   Enter both IDs and the token at the hidden token prompt.
2. Within five minutes send `!start first` as a new message. Copy the
   receipt's `!cancel NUMBER` into a new message.
3. Wait for cancellation confirmation in the terminal and send `!start second`.
   Expect one synthetic link on the second receipt. The script checks
   history after two delivery passes. Delete test messages before repeating.

Only Discord is live. The checker uses a temporary queue, synthetic Git
work and a fake validator. It leaves the Discord messages in place.

## Run on the core

Pass `discord=DiscordConfig(owner_id, channel_id, SecretStr(bot_token))`
to `outpost.service.run_core` using string IDs and
`outpost.surfaces.discord.DiscordConfig`. This Python option defaults off.
Keep credentials in the core process. Use one bot per queue. The listener
shares the core lock, repository policy, dispatch checks and access revocation.
A fatal listener error stops the service. Check permissions before restarting.

Wait for the listening marker after each startup. Messages sent while offline
are skipped. Send [commands](../spec/discord.md) as new messages. A receipt
identifies the request before queue insertion and does not promise admission.
The receipt nonce limits duplicate creation during short retries. Discord
checks nonces for only a few minutes. A crash can leave an orphan receipt.
Only the receipt bound at submission can receive the result. Keep it and the
same bot, owner and channel until delivery. Deleted receipts leave items pending.
The bot respects [Retry-After](https://docs.discord.com/developers/topics/rate-limits)
and sends `allowed_mentions` with an empty parse array on creates and edits.
