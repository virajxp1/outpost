from pathlib import Path

import pytest
from budget_cases import BUDGET_CASES
from support import core
from test_gateway import REQUEST, start

from outpost.features.canary import Provider, check_budget, check_statuses
from outpost.features.gateway import Gateway, ModelRefused
from outpost.kernel.tasks import Signal


# CANARY-1
@pytest.mark.parametrize("limit,daily,calls", BUDGET_CASES)
def test_budget(tmp_path: Path, limit: int, daily: int, calls: int) -> None:
    engine = core(tmp_path / "q", 1)
    engine.set_daily_budget(daily)
    access = start(engine, limit)
    engine.worker_contact(*access, Signal.READY)
    provider = Provider()
    gateway = Gateway(engine, provider.routes())
    try:
        gateway.complete(*access, REQUEST)
        status = 200
    except ModelRefused:
        status = 403
    check_budget(engine, provider, status, calls)
    with pytest.raises(AssertionError):
        check_budget(engine, provider, status, 1 - calls)


# CANARY-2
@pytest.mark.parametrize("actual", [{}, {"protected": 503}, {"protected": 200}])
def test_missing_or_wrong_refusal(actual: dict[str, int]) -> None:
    with pytest.raises(AssertionError, match="protected"):
        check_statuses(actual, {"protected": 422})
