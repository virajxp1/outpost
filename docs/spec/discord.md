# Discord owner commands

Use the [private channel setup](../engineering/discord.md) to control the
core's configured repository.

| ID | Behavior | Verification |
| --- | --- | --- |
| DISCORD-1 | Read only authenticated Discord API responses over HTTPS. Accept only original, unedited ordinary messages by the configured human user in the configured channel. Ignore bots, webhooks, replies and other users. Refuse authorization failures. | [test_auth](../../tests/test_discord.py), [test_controls](../../tests/test_discord.py) |
| DISCORD-2 | After the listening marker, accept `!start PROMPT` with 1–1500 trimmed characters, 120 seconds and 10 cents. Queue at most once per owner/channel/message across retries. Accept `!cancel START_MESSAGE_ID` only for earlier starts in that scope, subject to normal task transitions. A failed receipt does not block independent cancellations. | [test_controls](../../tests/test_discord.py), [test_session](../../tests/test_discord.py), [test_cancel_during_outage](../../tests/test_discord.py), [test_racing_receipts](../../tests/test_discord.py) |
| DISCORD-3 | Persist the receipt with the origin. For each successful inbox item edit only that receipt to the verified draft URL, suppress all mentions and acknowledge its ID only after a matching response. Isolate individual edit failures. Retry the same edit after ambiguous failure or restart. Never route by worker text or expose the item through owner HTTP delivery. | [test_independent_edits](../../tests/test_discord.py), [test_result](../../tests/test_discord.py) |
