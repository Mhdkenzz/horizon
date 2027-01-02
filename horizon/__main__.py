"""Run the Horizon server or its CLI."""

import os
import sys
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def single_server(database):
    try:
        import fcntl
    except ImportError:
        yield
        return
    if str(database) == ":memory:":
        yield
        return
    database = database.expanduser().resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    with database.with_name(database.name + ".lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Horizon is already serving this database.") from None
        yield


def serve(port=8787):
    import uvicorn
    from . import fence
    from .api import create_app, state_root
    # Before anything starts that could run a command. Port 0 is any free one, which nobody knows yet.
    fence.PORTS.update({port} - {0})
    try:
        database = Path(os.environ.get("HORIZON_DB", state_root() / "dev-v1.sqlite3"))
        with single_server(database):
            uvicorn.run(create_app(db_path=database), host="127.0.0.1", port=port)
    finally:
        fence.PORTS.clear()  # An app that starts later in this process has a port of its own.


def main():
    if len(sys.argv) == 1:
        serve()
        return 0
    from .cli import main as cli
    return cli()


if __name__ == "__main__":
    raise SystemExit(main())
