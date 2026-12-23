import pytest
from support import Clock
from support_validation import fake_validation_cli as fake_validation_cli
from support_validation import validation_cli as validation_cli


@pytest.fixture
def clock() -> Clock:
    return Clock()
