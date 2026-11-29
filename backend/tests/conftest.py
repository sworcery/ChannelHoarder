import pytest

from app.services import failure_guard


@pytest.fixture(autouse=True)
def _fresh_failure_guard():
    """Failures recorded by one suite must never add up with another's to a hold."""
    failure_guard.reset_state()
    yield
    failure_guard.reset_state()
