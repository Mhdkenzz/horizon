from types import SimpleNamespace

import pytest

from horizon.cli import send


class BoundConversationClient:
    def __init__(self):
        self.calls = []

    def selected(self, requested=None):
        return requested or "conversation-id"

    def call(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == "GET" and path == "conversations/conversation-id":
            return {"conversation": {"id": "conversation-id", "agents": ["reviewer"]}}
        raise AssertionError(f"Unexpected request: {method} {path}")


def test_cli_coding_start_rejects_bound_conversation_before_task_creation():
    client = BoundConversationClient()
    args = SimpleNamespace(
        message="Make a code change", new=False, thread="conversation-id", agent=None,
        provider=None, model=None, criteria=None, budgets=None, read_only=False,
        repository="repository-id", verify=None, wait=False,
    )

    with pytest.raises(ValueError, match="select or create an unbound coding conversation"):
        send(client, args, "coding")

    assert client.calls == [("GET", "conversations/conversation-id", None)]
