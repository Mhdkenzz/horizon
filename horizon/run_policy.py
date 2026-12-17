"""Choose one execution policy before planning or advertising workflow tools."""

from enum import Enum, auto


class RunPolicy(Enum):
    CONVERSATION = auto()
    APPROVED_CHECKLIST = auto()
    CODING = auto()

    @classmethod
    def for_run(cls, mode, task_id, config):
        if mode in {"agent_room", "room"} or config.get("agent_profiles"):
            return cls.CONVERSATION
        if mode == "coding" or task_id:
            return cls.CODING
        if config.get("criteria"):
            return cls.APPROVED_CHECKLIST
        return cls.CONVERSATION

    @property
    def checklist(self):
        return self is not RunPolicy.CONVERSATION

    @property
    def verification(self):
        return self is RunPolicy.CODING