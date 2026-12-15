"""Shared runtime exceptions."""


class RunBusyError(RuntimeError):
    """A conversation or coding task already has a run in progress."""
