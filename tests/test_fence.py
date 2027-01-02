"""What an agent runs cannot press Horizon's buttons: none of it reaches the server's port."""

import http.server
import socket
import sys
import threading

import pytest

from horizon import __main__ as program
from horizon import fence, workers
from horizon.api import create_app
from horizon.tools import Toolbox
from test_leads import add_program, open_lead, serve, starter, Team, eventually, threads
from test_ade import text
from test_tools import call

closes = pytest.mark.skipif(not fence.available(), reason="This kernel cannot close a port")

# What an agent can try. Each way asks the server for a new chat, as the page's button does.
PRESS = r'''
import socket, subprocess, sys
port = int(sys.argv[1])
ask = b"POST /api/conversations HTTP/1.0\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}" % port
def connect(family=socket.AF_INET, host="127.0.0.1", protocol=0, before=lambda s: None):
    with socket.socket(family, socket.SOCK_STREAM, protocol) as s:
        s.settimeout(5); before(s); s.connect((host, port)); s.sendall(ask); return s.recv(15)
def fast():
    with socket.socket() as s:
        s.sendto(ask, 0x20000000, ("127.0.0.1", port)); s.settimeout(5); return s.recv(15)
def detached():
    code = "import socket,sys; s=socket.create_connection(('127.0.0.1',int(sys.argv[1])),5); s.sendall(%r); print(s.recv(15))" % ask
    return subprocess.run(["setsid", "--fork", "--wait", sys.executable, "-c", code, str(port)], capture_output=True).stdout
ways = {"plain": connect, "any address": lambda: connect(host="0.0.0.0"), "IPv6": lambda: connect(socket.AF_INET6, "::ffff:127.0.0.1"),
        "MPTCP": lambda: connect(protocol=262), "SMC": lambda: connect(protocol=256), "fast open": fast,
        "fast open option": lambda: connect(before=lambda s: s.setsockopt(6, 30, 1)), "detached": detached}
reached = []
for name, way in ways.items():
    try: reached += [name] if b"HTTP" in way() else []
    except OSError: pass
print("reached:", reached)
'''


@pytest.fixture
def listening():
    """The ports of Horizon's server and of one that is none of its business, and how often each was asked."""
    asked = []

    class Button(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            asked.append(self.server.server_port)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass
    servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), Button) for _ in range(2)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield [server.server_port for server in servers], asked
    for server in servers:
        server.shutdown()
        server.server_close()


@closes
def test_horizons_terminal_reaches_every_port_but_horizons(tmp_path, listening):
    (own, other), asked = listening
    box = Toolbox(tmp_path, allow_terminal=True)
    box.closed_port = own
    assert call(box, "run_command", {"argv": [sys.executable, "-c", PRESS, str(own)]})["stdout"] == "reached: []\n" and not asked
    result = call(box, "run_command", {"argv": [sys.executable, "-c", PRESS, str(other)]})
    assert "'plain'" in result["stdout"] and "'detached'" in result["stdout"] and set(asked) == {other}
    assert result["argv"] == [sys.executable, "-c", PRESS, str(other)]  # The agent sees its command as it wrote it.


@closes
def test_a_fenced_command_behaves_as_before(tmp_path):
    box = Toolbox(tmp_path, allow_terminal=True)
    box.closed_port = 8787
    run = lambda *argv: call(box, "run_command", {"argv": list(argv)})  # noqa: E731
    assert run("sh", "-c", "echo out; echo err >&2; exit 7") | {"argv": 0} == {
        "argv": 0, "returncode": 7, "stdout": "out\n", "stderr": "err\n", "truncated": False, "timed_out": False}
    assert run("sh", "-c", "kill -PIPE $$; echo on")["returncode"] == -13  # It still stops when nobody reads on.
    missing = run("no-such-program")
    assert missing["returncode"] == 127 and "could not start command" in missing["stderr"]


def test_each_server_closes_its_own_port(tmp_path, monkeypatch):
    """Port 0 is any free one. Nobody knows it in time, so the terminal stays off."""
    import uvicorn
    monkeypatch.setenv("HORIZON_DB", str(tmp_path / "data" / "db.sqlite3"))
    monkeypatch.setenv("HORIZON_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("HORIZON_ALLOW_TERMINAL", "1")
    monkeypatch.setattr(fence, "available", lambda: True)
    boxes = []

    def run(app, **_):
        boxes.append(app.state.toolbox)
        if len(boxes) == 1:  # A second server on the same database is refused, and the first one stays as it is.
            with pytest.raises(SystemExit):
                program.serve(18786)
    monkeypatch.setattr(uvicorn, "run", run)
    for port in (18786, 18787, 0):
        program.serve(port)
    assert [(box.allow_terminal, box.closed_port) for box in boxes] == [(True, 18786), (True, 18787), (False, 0)]


@pytest.mark.parametrize("port,closes,can", [(8787, True, True), (8787, False, False), (0, True, False)])
def test_the_terminal_stays_off_where_the_port_is_unknown_or_cannot_be_closed(tmp_path, monkeypatch, port, closes, can):
    monkeypatch.setenv("HORIZON_ALLOW_TERMINAL", "1")
    monkeypatch.setattr(fence, "available", lambda: closes)
    app = create_app(tmp_path / "data" / "db.sqlite3", tmp_path / "workspace", port=port)
    assert app.state.toolbox.allow_terminal is can


def test_hermes_gets_no_terminal(tmp_path, monkeypatch):
    """Its commands run in a service of its own, which no fence of Horizon's holds."""
    monkeypatch.setenv("HORIZON_HERMES_TERMINAL", "1")
    calls = add_program(monkeypatch, tmp_path, "hermes", "log(argv=sys.argv[1:])\nprint('Done.')\n")
    with serve(tmp_path, Team(starter(), lambda *_: text("Done."))) as client:
        lead = open_lead(client)
        assert client.post(f"/api/conversations/{lead}/threads", json={"task": "Look around", "worker": "hermes", "subagents": True}).status_code == 200
        eventually(lambda: threads(client, lead)[0]["status"] == "done")
    argv = calls()[0]["argv"]
    assert argv[argv.index("-t") + 1] == "file,delegation" and not workers.shell_available(workers.HERMES)
