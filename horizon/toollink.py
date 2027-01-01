"""Gives an outside agent program some of Horizon's tools for the length of one run.

``Tools`` is what a run may use: definitions like those Horizon's own models get, and one function that carries out
a call. The function belongs to the run, so it knows which agent is calling. Nothing here knows what the tools do.

A program reaches them in one of two ways:

- ``serve`` opens a private socket and gives the command of an MCP server that leads to it. A program that takes MCP
  servers for a single run, as Claude Code does, can call the tools in the middle of its work.
- ``manual`` and ``asked`` are for a program that takes MCP servers only from the owner's own settings, as Hermes
  does. It writes its calls at the end of a reply, Horizon carries them out, and the results are its next message.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from .runtime_support import _safe_error
from .runtime_tools import _validate_arguments

SERVER = "horizon"
NEWS = "new_messages"  # Where the answer of any tool can carry messages for the agent.
PROTOCOL = "2025-06-18"
MAX_MESSAGE = 4 * 1024 * 1024
# The block that ends a reply. A closing fence with text after it means that it does not.
_BLOCK = re.compile(r"```horizon[ \t]*\r?\n((?:(?!^[ \t]*```).)*)(?:^[ \t]*```)?\s*\Z", re.S | re.M)


@dataclass
class Tools:
    schemas: list[dict[str, Any]]
    call: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
    silent: frozenset[str] = frozenset()  # Tools whose success tells the agent nothing it has to act on.
    # What the agent has not read yet, for tools that bring messages. Hermes gets it before a run may end.
    news: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None
    limited: bool = True  # Whether Hermes may go on with results only a few times in one run.
    used: bool = False

    def tells(self, name: Any, result: dict[str, Any]) -> bool:
        """Whether an answer holds something that the agent has to act on."""
        return name not in self.silent or "error" in result or NEWS in result

    @property
    def names(self) -> list[str]:
        return [item["function"]["name"] for item in self.schemas]

    async def use(self, name: Any, arguments: Any) -> dict[str, Any]:
        """Carry out one call. Whatever is wrong with it is an answer to the agent, never an exception."""
        definition = next((item["function"] for item in self.schemas if item["function"]["name"] == name), None)
        if definition is None:
            return {"error": f"There is no tool {str(name)[:80]!r}. There are: {', '.join(self.names)}"}
        if not isinstance(arguments, dict):
            return {"error": "The arguments must be a JSON object"}
        if problem := _validate_arguments(arguments, definition["parameters"]):
            return {"error": problem}
        self.used = True
        try:
            return await self.call(name, arguments)
        except Exception as exc:
            return {"error": _safe_error(exc)}

    # MCP

    async def answer(self, message: Any) -> dict[str, Any] | None:
        """The reply to one MCP message, or None when it wants none."""
        if not isinstance(message, dict) or "id" not in message or not isinstance(message.get("method"), str):
            return None
        method, given = message["method"], message.get("params")
        given = given if isinstance(given, dict) else {}
        if method == "initialize":
            asked = given.get("protocolVersion")
            result: dict[str, Any] = {"protocolVersion": asked if isinstance(asked, str) else PROTOCOL,
                                      "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER, "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": item["function"]["name"], "description": item["function"]["description"],
                                 "inputSchema": item["function"]["parameters"]} for item in self.schemas]}
        elif method == "tools/call":
            done = await self.use(given.get("name"), given.get("arguments") or {})
            result = {"content": [{"type": "text", "text": json.dumps(done, ensure_ascii=False, default=str)}],
                      "isError": "error" in done}
        elif method == "ping":
            result = {}
        else:
            return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Method not found"}}
        return {"jsonrpc": "2.0", "id": message["id"], "result": result}

    @asynccontextmanager
    async def serve(self) -> AsyncIterator[dict[str, Any]]:
        """An MCP server for one run, as ``{"command", "args"}``. Its socket lies in a folder that only the owner can
        open, and is gone when the run is over."""
        folder = tempfile.mkdtemp(prefix="horizon-")  # Short, because a socket's path may have about 100 characters.
        talks: set[asyncio.Task] = set()

        async def talk(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.current_task()
            assert task is not None
            talks.add(task)
            try:
                async for line in reader:
                    try:
                        reply = await self.answer(json.loads(line))
                    except ValueError:
                        reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Not JSON"}}
                    if reply is not None:
                        writer.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
                        await writer.drain()
            except (OSError, ValueError, asyncio.CancelledError):  # It left, sent an endless line, or the run is over.
                pass
            finally:
                talks.discard(task)
                writer.close()

        try:
            path = f"{folder}/tools"
            server = await asyncio.start_unix_server(talk, path, limit=MAX_MESSAGE)
            try:
                yield {"command": sys.executable, "args": ["-I", str(Path(__file__).with_name("toolbridge.py")), path]}
            finally:
                server.close()
                for task in list(talks):
                    task.cancel()
                await asyncio.gather(*talks, return_exceptions=True)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    # In the text of a reply

    def manual(self) -> str:
        """What a program without MCP has to know to use the tools."""
        tools = "\n".join(json.dumps({key: item["function"][key] for key in ("name", "description", "parameters")},
                                     ensure_ascii=False) for item in self.schemas)
        return ("You have these tools of Horizon, besides any of your own:\n" + tools +
                "\n\nTo use them, end your reply with one block like this, with one call per line:\n"
                '```horizon\n{"tool": "NAME", "arguments": {}}\n```\n'
                "Horizon carries the calls out in that order when your reply ends, so end it there. If you are told to go on before "
                "you see their results, give the same reply again with its block. Nothing happens without the block, so never "
                "say that you did something without it. Before the block, say to the user in a sentence what you are doing. If a "
                "call fails or gives you something to read, that comes back as the next message. When you need no tool, leave "
                "the block out.")

    @staticmethod
    def asked(reply: str) -> tuple[str, list[tuple[Any, Any]]]:
        """A reply without its block, and the calls in the block as names and arguments."""
        start = reply.rfind("```horizon")
        found = _BLOCK.match(reply, start) if start >= 0 else None
        if found is None:
            return reply, []
        calls: list[tuple[Any, Any]] = []
        text, at, decoder = found[1].strip(), 0, json.JSONDecoder()
        while at < len(text):
            try:
                item, at = decoder.raw_decode(text, at)
            except ValueError:
                calls.append(("(a line that is not valid JSON)", None))
                break
            for call in item if isinstance(item, list) else [item]:
                call = call if isinstance(call, dict) else {}
                calls.append((call.get("tool"), call.get("arguments", {})))
            while at < len(text) and text[at] in " \t\r\n,":
                at += 1
        return reply[:start].rstrip(), calls
