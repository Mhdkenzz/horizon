"""Keeps the commands of agents away from Horizon's own port.

Horizon's page has no login, so the server cannot tell it from a command that an agent runs on the same computer. A
fenced command and everything it starts, also in the background, cannot connect to the server's port. The Linux kernel
sees to that (Landlock). Everything else, such as the internet and other local servers, stays as it was.

A fenced command also gains no rights, as with sudo, and runs no 32-bit programs.

It keeps commands from pressing Horizon's buttons. It is no sandbox: a terminal still has the owner's files, and what
runs outside of it, such as systemd or Docker, can do for it what it is asked to.

The command starts through this file as a plain script, so it imports nothing of Horizon.
"""

import ctypes
import functools
import os
import platform
import signal
import struct
import sys

PORTS: set[int] = set()  # Where this process serves Horizon.
_CREATE_RULESET, _ADD_RULE, _RESTRICT_SELF, _SECCOMP_MODE = 444, 445, 446, 22
_CONNECT = 2  # As an access right: to connect a TCP socket. As a kind of rule: one for a port.
# The architecture, then the numbers of socket, of sendto, sendmsg and sendmmsg with the place of their flags.
_CALLS = {"x86_64": (0xC000003E, 41, ((44, 3), (46, 2), (307, 3))), "aarch64": (0xC00000B7, 198, ((206, 3), (211, 2), (269, 3)))}


@functools.cache
def available() -> bool:
    """Whether this computer can do it. Landlock knows about TCP since Linux 6.7."""
    return (sys.platform == "linux" and platform.machine() in _CALLS
            and ctypes.CDLL(None).syscall(_CREATE_RULESET, None, ctypes.c_size_t(0), 1) >= 4)


def ready() -> bool:
    """Whether agents may have a terminal: it takes a port that is known, and a kernel that can close it."""
    return bool(PORTS) and available()


def fenced(argv: list[str]) -> list[str]:
    """The command that runs ``argv`` behind the fence."""
    return [sys.executable, "-IS", __file__, ",".join(map(str, sorted(PORTS))), *argv] if ready() else argv


def _filter() -> bytes:
    """A seccomp program against the ways to connect that Landlock does not see: MPTCP and SMC, which become plain TCP
    with a server that knows neither, io_uring, which opens sockets without a system call, data that is sent along with
    the connection (fast open), and the system calls of 32-bit programs."""
    machine, opens, sends = _CALLS[platform.machine()]
    load, equal, at_least, any_bit, end = 0x20, 0x15, 0x35, 0x45, 0x06
    allow, kill, refuse = 0x7FFF0000, 0x80000000, 0x00050000
    argument = lambda place: 16 + 8 * place  # noqa: E731  (Its lower half. Both machines keep that first.)
    program = [
        (load, 0, 0, 4), (equal, 1, 0, machine), (end, 0, 0, kill),
        (load, 0, 0, 0), (at_least, 0, 1, 0x40000000), (end, 0, 0, refuse | 38),
        (equal, 0, 1, 425), (end, 0, 0, refuse | 38),
        *(step for number, flags in sends for step in (
            (equal, 0, 4, number), (load, 0, 0, argument(flags)), (any_bit, 0, 1, 0x20000000), (end, 0, 0, refuse | 95), (end, 0, 0, allow))),
        (equal, 1, 0, opens), (end, 0, 0, allow),
        (load, 0, 0, argument(0)), (equal, 4, 0, 43),  # The family: SMC.
        (load, 0, 0, argument(2)), (equal, 2, 0, 256), (equal, 1, 0, 262), (end, 0, 0, allow),  # The protocol: SMC, MPTCP.
        (end, 0, 0, refuse | 93)]
    return b"".join(struct.pack("=HBBI", *step) for step in program)


def _close(ports: set[int]) -> None:
    """Fence this process in, for good. A rule can only allow, so every other port gets one."""
    libc = ctypes.CDLL(None, use_errno=True)

    def must(result: int) -> int:
        if result < 0:
            raise OSError(ctypes.get_errno(), "Could not keep this command away from Horizon's port")
        return result
    call, rule = libc.syscall, ctypes.create_string_buffer(16)
    ruleset = must(call(_CREATE_RULESET, struct.pack("=QQ", 0, _CONNECT), ctypes.c_size_t(16), 0))
    for port in range(65_536):
        if port not in ports:
            struct.pack_into("=QQ", rule, 0, _CONNECT, port)
            must(call(_ADD_RULE, ruleset, _CONNECT, rule, 0))
    must(libc.prctl(38, 1, 0, 0, 0))  # No new privileges, which the kernel asks for.
    must(call(_RESTRICT_SELF, ruleset, 0))
    os.close(ruleset)
    steps = ctypes.create_string_buffer(program := _filter(), len(program))
    must(libc.prctl(_SECCOMP_MODE, 2, struct.pack("@HP", len(program) // 8, ctypes.addressof(steps)), 0, 0))


if __name__ == "__main__":
    try:
        _close({int(port) for port in sys.argv[1].split(",")})
        for number in (signal.SIGPIPE, signal.SIGXFSZ):  # Python ignores them, and the command would too.
            signal.signal(number, signal.SIG_DFL)
        os.execvp(sys.argv[2], sys.argv[2:])
    except OSError as error:
        print(f"could not start command: {error}", file=sys.stderr)
        sys.exit(127)
