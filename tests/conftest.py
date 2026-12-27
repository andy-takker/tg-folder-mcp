from collections.abc import Iterator

import pytest
import structlog


@pytest.fixture(autouse=True)
def separate_logging() -> Iterator[None]:
    """A command run inside the test process must not leave its log format to the next test."""
    yield
    structlog.reset_defaults()
