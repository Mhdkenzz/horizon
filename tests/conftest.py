import pytest


@pytest.fixture(autouse=True)
def _auto_memory_off_by_default(monkeypatch):
    # Existing tests count provider calls; auto-memory tests opt in with Runtime(auto_memory=True).
    monkeypatch.setenv("HORIZON_AUTO_MEMORY", "0")
    monkeypatch.setenv("HORIZON_POST_TASK_CHECK", "0")
    monkeypatch.setenv("HORIZON_EMBED", "0")
