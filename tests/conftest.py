import os

# Keep isolated pytest runs independent of a live Redis server by default.
os.environ.setdefault("RATE_LIMIT_STORAGE_URI", "memory://")

import pytest  # noqa: E402

from app.core.rate_limiter import limiter  # noqa: E402


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    """Ensure rate-limit counters are isolated between tests."""
    limiter.reset()
    yield
    limiter.reset()
