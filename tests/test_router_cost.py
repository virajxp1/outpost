from decimal import Decimal

import pytest

from outpost.adapters.openrouter import reported_cents


# GATE-6
def test_reported_cost() -> None:
    assert reported_cents(Decimal("0.010000000000000000000000000001")) == 2
    assert reported_cents(Decimal("0.01")) == 1
    for invalid in (True, "1", -1, Decimal("NaN"), Decimal("1e99")):
        with pytest.raises(ValueError):
            reported_cents(invalid)
