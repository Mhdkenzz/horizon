"""Names that lead chats share with the runtime and the ledger, apart from leads.py because those cannot import it."""

START, MESSAGE, READ, STOP = "start_thread", "message_thread", "read_thread", "stop_thread"
LEAD_TOOLS = (START, MESSAGE, READ, STOP)

CLAUDE, HERMES = "claude-code", "hermes"  # The outside programs, named where a run has its model provider.
