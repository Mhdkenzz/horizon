import asyncio

import httpx
import pytest

from horizon import web
from horizon.coding import CodingTools
from horizon.runtime import _tool_schemas
from horizon.tools import Toolbox

SEARCH_HTML = """<html><body>
<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa&amp;rut=x">Example <b>A</b></a>
<a class="result__snippet" href="x">Snippet &amp; text</a></div>
<div class="result"><a class="result__a" href="https://duckduckgo.com/y.js?ad=1">Ad</a></div>
<div class="result"><a class="result__a" href="https://example.org/b">B</a>
<a class="result__snippet">Second</a></div></body></html>"""

PAGE = """<html><head><title> Hello  World </title><style>p{}</style></head><body>
<nav>MENU</nav><script>evil()</script><h1>Heading</h1><p>Some <b>text</b> here.</p></body></html>"""

PUBLIC = {"example.com": "93.184.216.34", "example.org": "93.184.216.35", "html.duckduckgo.com": "52.142.124.215",
          "evil.test.example": "10.0.0.5"}


@pytest.fixture(autouse=True)
def net(monkeypatch):
    async def resolve(host, port):
        return [PUBLIC[host]]
    monkeypatch.setattr(web, "_resolve", resolve)
    yield
    monkeypatch.setattr(web, "_transport", None)


def mock(handler, monkeypatch):
    monkeypatch.setattr(web, "_transport", httpx.MockTransport(handler))


def test_search_parsing(monkeypatch):
    seen = {}

    def handler(request):
        seen["body"] = request.content.decode()
        return httpx.Response(200, text=SEARCH_HTML)
    mock(handler, monkeypatch)
    result = asyncio.run(web.http_search("hello world", 5))
    assert "q=hello+world" in seen["body"]
    assert [r["url"] for r in result["results"]] == ["https://example.com/a", "https://example.org/b"]
    assert result["results"][0]["title"] == "Example A"
    assert result["results"][0]["snippet"] == "Snippet & text"
    assert result["untrusted_web_content"] is True
    assert len(asyncio.run(web.http_search("x", 1))["results"]) == 1


def test_fetch_extracts_text(monkeypatch):
    mock(lambda r: httpx.Response(200, text=PAGE, headers={"content-type": "text/html"}), monkeypatch)
    result = asyncio.run(web.http_fetch("https://example.com/"))
    assert result["title"] == "Hello World"
    assert result["text"] == "Heading\n\nSome text here."
    assert result["untrusted_web_content"] is True
    short = asyncio.run(web.http_fetch("https://example.com/", 7))
    assert short["text"] == "Heading" and short["truncated"] is True


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://10.1.2.3/x", "http://169.254.169.254/latest/meta-data",
                                 "http://[::1]/", "http://localhost/", "http://evil.test.example/",
                                 "file:///etc/passwd", "ftp://example.com/"])
def test_fetch_blocks_private_and_non_http(url, monkeypatch):
    def handler(request):
        raise AssertionError("request must not be sent")
    mock(handler, monkeypatch)
    with pytest.raises(ValueError):
        asyncio.run(web.http_fetch(url))


def test_redirect_to_private_blocked_and_public_redirect_followed(monkeypatch):
    def handler(request):
        if request.url.host == "example.com":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/"})
        if request.url.host == "example.org":
            return httpx.Response(301, headers={"location": "https://example.com/ok"})
        raise AssertionError("private host contacted")
    mock(handler, monkeypatch)
    with pytest.raises(ValueError):
        asyncio.run(web.http_fetch("https://example.com/"))

    def handler2(request):
        if request.url.path == "/ok":
            return httpx.Response(200, text="fine", headers={"content-type": "text/plain"})
        return httpx.Response(301, headers={"location": "https://example.com/ok"})
    mock(handler2, monkeypatch)
    assert asyncio.run(web.http_fetch("https://example.org/"))["text"] == "fine"


def test_size_cap(monkeypatch):
    monkeypatch.setattr(web, "MAX_DOWNLOAD_BYTES", 1000)
    big = "<p>" + "a" * 50_000 + "</p>"
    mock(lambda r: httpx.Response(200, text=big, headers={"content-type": "text/html"}), monkeypatch)

    async def run():
        url, resp, body, truncated = await web._get("https://example.com/", max_bytes=1000)
        return body, truncated
    body, truncated = asyncio.run(run())
    assert len(body) == 1000 and truncated


def test_binary_and_http_errors(monkeypatch):
    mock(lambda r: httpx.Response(200, content=b"\x00", headers={"content-type": "image/png"}), monkeypatch)
    assert "Unsupported" in asyncio.run(web.http_fetch("https://example.com/"))["error"]
    mock(lambda r: httpx.Response(404, text="no"), monkeypatch)
    assert "404" in asyncio.run(web.http_fetch("https://example.com/"))["error"]


def test_tools_available_in_chat_coding_and_readonly(tmp_path, monkeypatch):
    from horizon.ledger import MUTATING_TOOLS
    assert not {"web_search", "web_fetch"} & MUTATING_TOOLS
    chat = Toolbox(tmp_path)
    for writable in (True, False):
        names = {s["function"]["name"] for s in _tool_schemas(chat, writable=writable)}
        assert {"web_search", "web_fetch"} <= names
    coding = CodingTools(tmp_path, [])
    assert {"web_search", "web_fetch"} <= {s["function"]["name"] for s in coding.schemas()}
    mock(lambda r: httpx.Response(200, text=PAGE, headers={"content-type": "text/html"}), monkeypatch)
    result = asyncio.run(coding.execute("web_fetch", {"url": "https://example.com/"}))
    assert result["title"] == "Hello World"


def test_web_search_falls_back_to_http_without_browser(tmp_path, monkeypatch):
    import horizon.tools as tools
    monkeypatch.setattr(tools, "browser_available", lambda: False)
    mock(lambda r: httpx.Response(200, text=SEARCH_HTML), monkeypatch)
    result = asyncio.run(Toolbox(tmp_path).execute("web_search", {"query": "x"}))
    assert result["results"][0]["url"] == "https://example.com/a"


def test_web_search_prefers_browser_then_falls_back(tmp_path, monkeypatch):
    import horizon.tools as tools
    monkeypatch.setattr(tools, "browser_available", lambda: True)
    box = Toolbox(tmp_path)

    async def ok(query, n=5):
        return {"results": [{"url": "https://b.example/"}]}
    monkeypatch.setattr(box, "_browser_search", ok)
    assert asyncio.run(box.execute("web_search", {"query": "x"}))["results"][0]["url"] == "https://b.example/"

    async def boom(query, n=5):
        raise RuntimeError("no chromium")
    monkeypatch.setattr(box, "_browser_search", boom)
    mock(lambda r: httpx.Response(200, text=SEARCH_HTML), monkeypatch)
    assert asyncio.run(box.execute("web_search", {"query": "x"}))["results"][0]["url"] == "https://example.com/a"
