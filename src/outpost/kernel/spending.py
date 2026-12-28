"""Fixed spending limits. The owner's own budgets can only lower them."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SpendingLimits:
    calls: int
    task_cents: int
    daily_cents: int
    request_bytes: int
    output_tokens: int
    # The provider charges more for the whole request from 100,000 tokens. A token
    # is at least one byte. The gap leaves room for tokens the provider adds.
    long_request_bytes: int
    long_price_factor: int

    def price_factor(self, size: int) -> int:
        """How many times the base price a request of this many bytes may cost."""
        return self.long_price_factor if size > self.long_request_bytes else 1


# Approved by the owner for real repositories. The long price is that of
# anthropic/claude-haiku-5.5: https://openrouter.ai/anthropic/claude-haiku-5.5
REAL_REPOSITORY = SpendingLimits(
    calls=40,
    task_cents=50,
    daily_cents=200,
    request_bytes=192 << 10,
    output_tokens=4096,
    long_request_bytes=98_000,
    long_price_factor=5,
)
