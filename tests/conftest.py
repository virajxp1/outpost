import pytest
from support import Clock


@pytest.fixture
def clock() -> Clock:
    return Clock()
