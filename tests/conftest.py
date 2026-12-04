import logging

import pytest


@pytest.fixture
def restore_logging():
    """For tests that configure logging: close the files and undo the changes."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    root.handlers = []
    yield
    for handler in root.handlers:
        handler.close()
    root.handlers, root.level = handlers, level


@pytest.fixture(autouse=True)
def no_local_overrides(monkeypatch):
    """Tests must not depend on variables set on this PC."""
    import os
    for name in [name for name in os.environ if name.startswith("AIYT_")]:
        monkeypatch.delenv(name, raising=False)
    # the real .env on this PC holds real client secrets; tests must never read it
    monkeypatch.setenv("AIYT_SKIP_ENV_FILE", "1")
