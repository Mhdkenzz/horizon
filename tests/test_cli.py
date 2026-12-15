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


class RecordingClient:
    def __init__(self):
        self.calls = []

    def call(self, method, path, payload=None, **query):
        self.calls.append((method, path, payload))
        return {}


def _agent_set(*argv):
    from horizon.cli import dispatch, parser
    client = RecordingClient()
    dispatch(client, parser().parse_args(["agent", "set", "reviewer", *argv]))
    return client.calls[0][2]


def test_agent_set_can_make_an_agent_writable_again_and_clear_fields():
    assert _agent_set("--no-allow-writes") == {"allow_writes": False}
    assert _agent_set("--read-only") == {"allow_writes": False}
    assert _agent_set("--allow-writes") == {"allow_writes": True}
    assert _agent_set("--model", "m") == {"model": "m"}  # Omitted: the API keeps the stored value.
    assert _agent_set("--clear", "instructions", "--clear", "sources") == {"instructions": None, "sources": None}
    with pytest.raises(ValueError):
        _agent_set("--read-only", "--allow-writes")
