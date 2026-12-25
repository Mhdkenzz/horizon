"""Names that lead chats and the team chat share with the runtime and the ledger, which cannot import those modules."""

START, MESSAGE, READ, STOP = "start_thread", "message_thread", "read_thread", "stop_thread"
LEAD_TOOLS = (START, MESSAGE, READ, STOP)
TELL, READ_ROOM = "message_agent", "read_team_chat"
ROOM_TOOLS = (TELL, READ_ROOM)

CLAUDE, HERMES = "claude-code", "hermes"  # The outside programs, named where a run has its model provider.
