"""Joins a program's standard input and output to one of Horizon's tool links. See toollink.py.

It runs as a plain script, started by the program itself, so it imports nothing of Horizon.
"""

import os
import socket
import sys
import threading
from contextlib import suppress


def main(path: str) -> None:
    link = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    link.connect(path)

    def send() -> None:
        try:
            while data := os.read(0, 65_536):  # Not sys.stdin, whose lock would crash the exit below.
                link.sendall(data)
        except OSError:
            pass
        finally:
            with suppress(OSError):
                link.shutdown(socket.SHUT_WR)

    threading.Thread(target=send, daemon=True).start()
    while data := link.recv(65_536):
        while data:
            data = data[os.write(1, data):]


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except OSError:  # The run is over, or the program is gone.
        sys.exit(1)
