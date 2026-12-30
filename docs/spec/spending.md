# Spending ledger

The trusted core uses [TaskEngine](../../src/outpost/features/tasks.py) to
reserve model cost before forwarding a request. The ledger is part of the
[local task engine](tasks.md) database, and so is the daily budget the owner
sets. Every operation reads the budget inside its transaction, so each
process enforces the latest value.

| ID | Behavior | Verification |
| --- | --- | --- |
| SPEND-1 | `reserve(number, session_id, cents)` accepts whole cents from 1 through 2,147,483,647 for the matching STARTING or RUNNING session and returns a reservation ID. Refuse invalid cents or a missing daily budget (possible only for a task claimed before a migration) with ValueError before reading the task, and a mismatched session or inactive task with TaskConflict. A reservation that exactly fits the task budget and the UTC day budget succeeds. If a timeout is due, apply it as in TASK-9 and return None without reserving. | [test_task_limit_exact_fit_and_over_by_one](../../tests/test_spending.py), [test_daily_limit_spans_tasks](../../tests/test_spending.py), [test_reserve_rejects_bad_input](../../tests/test_spending.py), [test_inactive_task_conflicts](../../tests/test_spending.py), [test_due_timeout_expires_without_reserving](../../tests/test_spending.py), [test_silent_session_is_lost_without_reserving](../../tests/test_spending.py), [test_ledger_persists_and_v2_database_migrates](../../tests/test_spending.py) |
| SPEND-2 | If the task total plus the request exceeds the task budget, or the total for all tasks on the current UTC day plus the request exceeds the daily budget, record nothing, close the task as EXPIRED in the same transaction, release its slot and return None. Competing reservations never exceed the daily budget. While the day's total has reached the daily budget, claim starts no task. | [test_refusal_expires_and_frees_slot](../../tests/test_spending.py), [test_competing_reservations_never_exceed_daily_budget](../../tests/test_spending.py), [test_claim_waits_while_daily_budget_is_spent](../../tests/test_spending.py) |
| SPEND-3 | `settle(reservation_id, cents)` records the reported cost, 0 through 2,147,483,647, even when it exceeds the reservation or the task has closed. A task left over its budget stays active until its next reservation is refused. Settling lower releases headroom. Repeating the same value is harmless. A different value raises ReservationConflict. An unknown ID raises ReservationNotFound. An unsettled reservation keeps counting at its reserved amount. | [test_settle_lower_releases_headroom](../../tests/test_spending.py), [test_settle_records_higher_cost_and_survives_close](../../tests/test_spending.py), [test_settle_repeat_and_conflict](../../tests/test_spending.py), [test_unsettled_reservation_keeps_counting](../../tests/test_spending.py) |
| SPEND-4 | Charge the UTC day when the core reserves the cost, even just before midnight. A later settlement adjusts that same day. `spent(number)` returns a task's total charge and `spent_today()` the current UTC day's total. At UTC midnight the daily total restarts while task totals remain. Persist the ledger and daily budget across reopen and migrate version 2 databases without losing tasks or setting a budget. | [test_day_rolls_over_at_utc_midnight](../../tests/test_spending.py), [test_ledger_persists_and_v2_database_migrates](../../tests/test_spending.py) |
| SPEND-5 | `set_daily_budget(cents)` replaces the daily budget, 1 through 2,147,483,647, for every process using the file. Invalid values raise ValueError. The new value applies to the current UTC day's total from the next claim or reservation. `daily_budget()` returns the value or None. Claiming requires a daily budget, so every started session can spend or be refused. | [test_owner_changes_daily_budget_for_every_process](../../tests/test_spending.py), [test_reserve_rejects_bad_input](../../tests/test_spending.py) |

## Limits for real repositories

[Fixed limits](../../src/outpost/kernel/spending.py) for
[work in a real repository](real-repositories.md). The owner selects them
with the [real worker](live.md#live-core). The disposable worker keeps its smaller budget, output, key and [worker](worker.md) limits.

| ID | Behavior | Verification |
| --- | --- | --- |
| LIMIT-1 | With these limits a task gets at most 40 model calls and 50 cents, and all tasks together 200 cents per UTC day. The owner's own budgets can lower these amounts but never raise them. A call over a limit is not sent and expires the task as in SPEND-2. | [test_approved_amounts, test_forty_calls, test_task_limit_beats_a_larger_budget, test_smaller_owner_limits_still_apply, test_daily_limit](../../tests/test_spending_limits.py) |
| LIMIT-2 | Count every byte of the request as an input token, even if a counter reports fewer. Over 98,000 bytes, reserve five times the base price for input and output, and let the provider charge no more than that price. | [test_higher_price, test_price_uses_bytes_not_a_low_count, test_chat_price_matches_its_ceiling](../../tests/test_spending_limits.py) |
| LIMIT-3 | Refuse a request over 192 KiB or over 4,096 output tokens without a charge. The task stays active. | [test_request_limits](../../tests/test_spending_limits.py) |
| LIMIT-4 | Requests sent at once cannot pass a limit together. A lost reply keeps its reserved price and still counts as a call. | [test_requests_at_once, test_calls_at_once, test_lost_reply_keeps_its_price_and_its_call](../../tests/test_spending_limits.py) |
| LIMIT-5 | Without these limits, keep one price and the existing budgets. | [test_disposable_repository_keeps_one_price](../../tests/test_spending_limits.py) |
| LIMIT-6 | For a real repository require a key limited to $2 with a daily reset and an expiry within 90 days. The disposable repository keeps [SMOKE-3](live.md). | [test_real_key](../../tests/test_spending_limits.py) |

Claude Haiku 5.5 costs [five times more](https://platform.claude.com/docs/en/models/haiku-5-5/overview)
for the whole request from 100,000 input tokens. A token is at least one byte,
so a request of 98,000 bytes stays below that. The gap leaves room for tokens
the provider adds. The largest request reserves 11 cents, so 39 calls settled
at one cent and one full reservation are exactly 50 cents. The real
worker therefore serves only this model at this base price (LIVE-11). Check the
price again before adding another model, because the factor is fixed.
