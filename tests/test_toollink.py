"""The link that gives an outside program some of Horizon's tools for one run."""
import asyncio
import json
import os
import stat

from horizon.coding import schema
from horizon.toollink import Tools


def tools(call=None):
    async def echo(name, arguments):
        return {"did": name, **arguments}
    return Tools([schema("greet", "Say hello", {"name": {"type": "string"}}, ["name"])], call or echo)


async def connect(server):
    return await asyncio.create_subprocess_exec(server["command"], *server["args"], stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, limit=2**20)


async def ask(process, text):
    process.stdin.write(text.encode() + b"\n")
    await process.stdin.drain()
    return json.loads(await asyncio.wait_for(process.stdout.readline(), 10))


def test_each_run_has_a_private_link_that_ends_with_it():
    async def check():
        async with tools().serve() as one, tools().serve() as two:
            folder = os.path.dirname(one["args"][-1])
            assert one["args"][-1] != two["args"][-1] and stat.S_IMODE(os.stat(folder).st_mode) == 0o700
            process = await connect(one)
            answer = await ask(process, json.dumps({"id": 1, "method": "tools/call", "params": {"name": "greet", "arguments": {"name": "é" * 90_000}}}))
            assert json.loads(answer["result"]["content"][0]["text"]) == {"did": "greet", "name": "é" * 90_000}
        assert await asyncio.wait_for(process.wait(), 10) == 0
        assert not os.path.exists(folder)
        late = await connect(one)
        assert await asyncio.wait_for(late.wait(), 10) == 1
    asyncio.run(check())


def test_the_link_answers_what_it_does_not_know():
    async def fail(name, arguments):
        raise ValueError("No luck")

    async def check():
        async with tools(fail).serve() as server:
            process = await connect(server)
            assert (await ask(process, "nonsense"))["error"]["code"] == -32700
            assert (await ask(process, '{"id": 1, "method": "server/discover"}'))["error"]["code"] == -32601
            process.stdin.write(b'{"method": "notifications/initialized"}\n')  # Gets no answer.
            for given in ({}, {"name": "greet"}, {"name": "greet", "arguments": {"name": "x"}}, {"name": "other"}):
                answer = await ask(process, json.dumps({"id": 2, "method": "tools/call", "params": given}))
                assert answer["result"]["isError"] is True and answer["id"] == 2
            process.stdin.close()
            await asyncio.wait_for(process.wait(), 10)
    asyncio.run(check())


def test_calls_are_read_from_the_end_of_a_reply():
    block = '```horizon\n{"tool": "a", "arguments": {"x": "```"}}\n{"tool": "b"}\n```'
    assert Tools.asked("Hello.\n\n" + block + "\n") == ("Hello.", [("a", {"x": "```"}), ("b", {})])
    assert Tools.asked('```horizon\n[{"tool": "a"},\n {"tool": "b"}]\n```') == ("", [("a", {}), ("b", {})])
    assert Tools.asked('Hi\n```horizon\n{"tool": "a"')[1] == [("(a line that is not valid JSON)", None)]
    for plain in ("Hello.", block + "\nand more text", "```json\n{}\n```"):
        assert Tools.asked(plain) == (plain, [])
