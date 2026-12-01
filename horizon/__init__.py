"""Horizon local agent workspace."""

from .store import Store
from .tools import Toolbox


def create_app(*args, **kwargs):
    """Import the optional HTTP layer only when the application is requested."""
    from .api import create_app as _create_app
    return _create_app(*args, **kwargs)


__all__ = ["Store", "Toolbox", "create_app"]
