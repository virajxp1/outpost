# Offline model gateway

The trusted core builds a [Gateway](../../src/outpost/features/gateway.py)
from the local engine and the owner's model routes. A route binds a model
to a local token counter, a sender, a maximum output size, prices and a
zero-retention declaration. No routes or prices are installed by default.
Run the canary with `uv run --locked --extra core pytest -q tests/test_gateway.py tests/test_openrouter.py`.

| ID | Behavior | Verification |
| --- | --- | --- |
| GATE-1 | For text routes accept only `model`, a nonblank `prompt` and positive integer `max_output_tokens` within the configured limit. Preserve whitespace and Unicode exactly for counting and delivery. Reject unknown models, extra fields, worker pricing or routing overrides and routes without zero retention before charging or sending. | [test_policy](../../tests/test_gateway.py), [test_exact_prompt](../../tests/test_gateway.py) |
| GATE-2 | Check [session access](sessions.md) before estimation. Recheck the credential and deadlines in the reservation transaction. Never send without a committed reservation. When a request cannot fit, [expire the task](spending.md) and revoke access. Model requests do not count as heartbeats. | [test_session_guards](../../tests/test_gateway.py), [test_revoked_during_estimate](../../tests/test_gateway.py), [test_timeout_during_estimate](../../tests/test_gateway.py), [test_last_budget](../../tests/test_gateway.py) |
| GATE-3 | Use positive integer rates in cents per million tokens. Multiply each rate by its count (estimated input and maximum output), add the two products and round up once to whole cents. Reject invalid counts, rates and charges outside 1 through 2,147,483,647. | [test_round_once](../../tests/test_gateway.py), [test_invalid_estimate](../../tests/test_gateway.py), [test_reserve_then_settle](../../tests/test_gateway.py) |
| GATE-4 | Call the sender outside the database transaction. Validate its text and reported whole cents. Settle even after closure. Recheck access before returning text. On interruption or an invalid result propagate the error to the core and leave the reservation outstanding. | [test_reserve_then_settle](../../tests/test_gateway.py), [test_late_completion_still_settles](../../tests/test_gateway.py), [test_interruption_keeps_charge](../../tests/test_gateway.py) |
| GATE-5 | For chat routes require the [OpenCode subset](../architecture/opencode.md), exact owner-pinned tools (only advertised edit or shell calls in history and replies) and a nonblank provider. Count the entire validated JSON request on every turn. Apply GATE-2 and GATE-3 before sending with only that provider, no fallback, denied data collection and zero data retention. | [test_edit_only](../../tests/test_openrouter.py), [test_chat_trace](../../tests/test_chat.py), [test_chat_refuses_changes](../../tests/test_chat.py), [test_trace](../../tests/test_openrouter.py), [test_refusals](../../tests/test_openrouter.py), [test_budget](../../tests/test_openrouter.py) |
| GATE-6 | Buffer chat events until final usage and DONE. Round nonnegative USD cost up to cents. Signal cancellation on session loss, settle complete late replies once and withhold them. Withhold errors, unsupported tool calls and malformed deltas even when valid charges settle. Keep interrupted or invalid charges reserved without retry. | [test_unsafe_reply_is_charged_but_withheld](../../tests/test_openrouter.py), [test_reported_cost](../../tests/test_router_cost.py), [test_abort_and_late_usage](../../tests/test_openrouter.py), [test_interrupted_transport](../../tests/test_openrouter.py), [test_invalid_cost](../../tests/test_openrouter.py) |

The in-process entry point is `Gateway.complete(number, session_id, token, payload)`.
A denied session or refused model request returns no text. Each call is a new
attempt. An adapter must not retry an interrupted call automatically.
The canary uses local fake senders. It cannot verify a provider's retention,
billing or live cancellation behavior.
