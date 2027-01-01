import subprocess

import pytest

from horizon.coding import ENV


@pytest.fixture(autouse=True)
def _auto_memory_off_by_default(monkeypatch):
    # Existing tests count provider calls; auto-memory tests opt in with Runtime(auto_memory=True).
    monkeypatch.setenv("HORIZON_AUTO_MEMORY", "0")
    monkeypatch.setenv("HORIZON_POST_TASK_CHECK", "0")
    monkeypatch.setenv("HORIZON_EMBED", "0")
    monkeypatch.setenv("HORIZON_SKILL_TESTS", "0")
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "0")  # Tests that restart a server opt in.
    # A new lead chat starts on Hermes: never on the one of whoever runs the tests. Nor on their Claude Code.
    for name in ("HERMES", "CLAUDE"):
        monkeypatch.setenv(f"HORIZON_{name}_BIN", "/nonexistent/program")


def git(repository, *args):
    return subprocess.check_output(["git", "-C", str(repository), *args], env=ENV, text=True).strip()


@pytest.fixture
def repo(tmp_path):
    repository = tmp_path / "repo"
    repository.mkdir()
    git(repository, "init", "-q")
    (repository / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    git(repository, "add", "calc.py")
    git(repository, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "initial")
    return repository
